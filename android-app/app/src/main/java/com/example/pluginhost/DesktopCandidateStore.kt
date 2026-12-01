package com.example.pluginhost

import android.content.ContentValues
import android.content.Context
import android.database.Cursor
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.io.RandomAccessFile
import java.util.UUID

internal data class DesktopCandidate(
    val key: String,
    val receipt: JSONObject,
    val state: String,
    val offset: Long,
    val requestId: String?,
    val retryAt: Long,
) {
    val id get() = receipt.getString("deliveryId")
    val fingerprint get() = receipt.getString("sourceFingerprint")
    val credentialId get() = receipt.getString("credentialId")
    val size get() = receipt.getLong("sizeBytes")
    val expiresAt get() = DialogueProtocol.micros(receipt.getString("expiresAt"))
    val pending get() = state in setOf("offered", "interrupted", "transferred")
}

/** Serializes file and database mutations, including expiry while a request is in flight. */
internal class DesktopCandidateStore(context: Context) : SQLiteOpenHelper(
    context, File(context.noBackupFilesDir, "desktop-candidates.db").absolutePath, null, 1,
) {
    private val directory = File(context.noBackupFilesDir, "desktop-candidate-packages")

    override fun onConfigure(db: SQLiteDatabase) {
        db.setForeignKeyConstraintsEnabled(true)
        db.execSQL("PRAGMA synchronous=FULL")
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE candidates (
                key TEXT PRIMARY KEY, project_id TEXT NOT NULL, receipt TEXT NOT NULL, state TEXT NOT NULL,
                byte_offset INTEGER NOT NULL DEFAULT 0, request_id TEXT, retry_at INTEGER NOT NULL DEFAULT 0
            )
            """.trimIndent(),
        )
        db.execSQL("CREATE INDEX candidates_project ON candidates(project_id)")
        db.execSQL(
            """
            CREATE TABLE candidate_events (
                candidate_key TEXT NOT NULL REFERENCES candidates(key), event_id TEXT NOT NULL, action TEXT NOT NULL,
                PRIMARY KEY (candidate_key, event_id)
            )
            """.trimIndent(),
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) = Unit

    @Synchronized
    fun list(projectId: String): List<DesktopCandidate> = rows("project_id = ?", arrayOf(projectId))

    @Synchronized
    fun find(key: String): DesktopCandidate? = rows("key = ?", arrayOf(key)).singleOrNull()

    @Synchronized
    fun observe(receipt: JSONObject): DesktopCandidate {
        // Exclude the digest from the row key so a changed receipt cannot create a second row.
        val identity = listOf("sourceFingerprint", "deviceId", "credentialId", "projectId", "deliveryId")
        val key = MessageProtocol.sha256Hex(identity.joinToString(":") { receipt.getString(it) }.toByteArray())
        find(key)?.let { current ->
            if (!DeliveryProtocol.sameReceipt(current.receipt, receipt)) throw DesktopFailure("DELIVERY_BINDING_MISMATCH")
            return current
        }
        val event = newEvent("observe")
        val current = DesktopCandidate(key, receipt, DeliveryProtocol.nextState("unseen", event), 0, null, 0)
        transaction { db ->
            db.insertOrThrow("candidates", null, current.values().apply {
                put("key", key)
                put("project_id", receipt.getString("projectId"))
                put("receipt", receipt.toString())
            })
            db.insertOrThrow("candidate_events", null, event.values(key))
        }
        return current
    }

    @Synchronized
    fun reconcile(key: String): DesktopCandidate {
        val current = ready(key)
        val file = packageFile(current)
        val length = file.length()
        if (length == current.offset) return current
        if (length < current.offset && current.state == "transferred") throw DesktopFailure("CANDIDATE_STORAGE")
        // A write can survive a crash before its SQLite commit. Never resume from such a tail.
        if (length > current.offset) {
            truncate(file, current.offset)
            return current
        }
        // A missing or shortened file is not evidence of any surviving complete segment.
        truncate(file, 0)
        return save(current.copy(offset = 0, requestId = null, retryAt = 0))
    }

    @Synchronized
    fun prepareSegment(key: String): DesktopCandidate {
        val current = ready(key)
        check(current.state == "offered" || current.state == "interrupted")
        if (current.retryAt > System.currentTimeMillis()) throw DesktopFailure("RATE_LIMITED")
        val prepared = current.copy(requestId = current.requestId ?: UUID.randomUUID().toString(), retryAt = 0)
        return if (current.state == "interrupted") transition(prepared, "resume") else save(prepared)
    }

    @Synchronized
    fun commitSegment(prepared: DesktopCandidate, bytes: ByteArray): DesktopCandidate {
        val current = ready(prepared.key)
        val length = segmentLength(current)
        check(current.state == "offered" && current.offset == prepared.offset && current.requestId != null &&
            current.requestId == prepared.requestId && bytes.size == length)
        val file = packageFile(current)
        if (!directory.isDirectory && !directory.mkdirs()) throw IOException()
        RandomAccessFile(file, "rw").use {
            if (it.length() != current.offset) throw IOException()
            it.seek(current.offset)
            it.write(bytes)
            it.fd.sync()
        }
        val updated = current.copy(offset = current.offset + length, requestId = null)
        return if (updated.offset == updated.size) transition(updated, "receive_all") else save(updated)
    }

    @Synchronized
    fun interrupt(key: String, retryAfterSeconds: Int = 0) {
        val current = find(key) ?: return
        if (current.state == "offered") {
            transition(current.copy(retryAt = System.currentTimeMillis() + retryAfterSeconds * 1000L), "disconnect")
        } else if (current.state == "interrupted" && retryAfterSeconds > 0) {
            save(current.copy(retryAt = System.currentTimeMillis() + retryAfterSeconds * 1000L))
        }
    }

    @Synchronized
    fun finish(key: String, action: String) {
        val current = find(key) ?: return
        if (current.pending) {
            transition(current.copy(offset = 0, requestId = null, retryAt = 0), action)
            remove(packageFile(current))
        }
    }

    @Synchronized
    fun reconcilePairing(pairing: DesktopPairing?) {
        val fingerprint = pairing?.link?.endpoint?.fingerprint
        for (current in pendingRows()) {
            if (current.fingerprint != fingerprint || current.credentialId != pairing?.credential?.id) {
                val action = when {
                    current.fingerprint != fingerprint -> "cancel"
                    pairing.link.blockedReason == "PAIRING_EXPIRED" -> "expire"
                    pairing.link.blockedReason != null -> "revoke"
                    else -> "cancel"
                }
                finish(current.key, action)
            }
        }
    }

    @Synchronized
    fun sweep(): Long? {
        var next: Long? = null
        val keep = mutableSetOf<String>()
        for (current in pendingRows()) {
            if (current.expiresAt <= System.currentTimeMillis() * 1000) {
                finish(current.key, "expire")
            } else {
                keep.add(packageFile(current).name)
                next = minOf(next ?: current.expiresAt, current.expiresAt)
            }
        }
        // A crash after the terminal state commit can leave a file to remove.
        directory.listFiles()?.filter { it.name !in keep }?.forEach(::remove)
        return next?.let { (it + 999) / 1000 }
    }

    private fun ready(key: String): DesktopCandidate {
        val current = find(key)?.takeIf { it.pending } ?: throw DesktopFailure("INVALID_STATE")
        if (current.expiresAt <= System.currentTimeMillis() * 1000) {
            finish(key, "expire")
            throw DesktopFailure("DELIVERY_EXPIRED")
        }
        return current
    }

    private fun pendingRows() = rows("state IN ('offered', 'interrupted', 'transferred')")

    private fun rows(where: String, args: Array<String>? = null): List<DesktopCandidate> =
        readableDatabase.query("candidates", null, where, args, null, null, "key").use { cursor ->
            buildList { while (cursor.moveToNext()) add(cursor.candidate()) }
        }

    private fun Cursor.candidate() = DesktopCandidate(
        getString(getColumnIndexOrThrow("key")), JSONObject(getString(getColumnIndexOrThrow("receipt"))),
        getString(getColumnIndexOrThrow("state")), getLong(getColumnIndexOrThrow("byte_offset")),
        getString(getColumnIndexOrThrow("request_id")), getLong(getColumnIndexOrThrow("retry_at")),
    )

    private fun save(current: DesktopCandidate): DesktopCandidate {
        check(writableDatabase.update("candidates", current.values(), "key = ?", arrayOf(current.key)) == 1)
        return current
    }

    private fun transition(current: DesktopCandidate, action: String): DesktopCandidate {
        val event = newEvent(action)
        val updated = current.copy(state = DeliveryProtocol.nextState(current.state, event))
        transaction { db ->
            db.insertOrThrow("candidate_events", null, event.values(current.key))
            save(updated)
        }
        return updated
    }

    private fun transaction(action: (SQLiteDatabase) -> Unit) {
        val db = writableDatabase
        db.beginTransaction()
        try {
            action(db)
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
    }

    private fun DesktopCandidate.values() = ContentValues().apply {
        put("state", state)
        put("byte_offset", offset)
        put("request_id", requestId)
        put("retry_at", retryAt)
    }

    private fun newEvent(action: String) = DeliveryProtocol.StateEvent(UUID.randomUUID().toString(), "android", action)

    private fun DeliveryProtocol.StateEvent.values(key: String) = ContentValues().apply {
        put("candidate_key", key)
        put("event_id", eventId)
        put("action", action)
    }

    private fun packageFile(current: DesktopCandidate) =
        File(directory, "${current.key}-${current.receipt.getString("packageSha256")}.part")

    private fun truncate(file: File, length: Long) {
        if (file.exists()) RandomAccessFile(file, "rw").use {
            it.setLength(length)
            it.fd.sync()
        }
    }

    private fun remove(file: File) {
        if (file.exists() && !file.delete()) throw IOException()
    }

    companion object {
        fun segmentLength(current: DesktopCandidate): Int =
            minOf(DeliveryProtocol.MAX_SEGMENT_BYTES.toLong(), current.size - current.offset).toInt()
    }
}
