package com.example.pluginhost

import android.content.ContentValues
import android.content.Context
import android.database.Cursor
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.io.RandomAccessFile
import java.security.MessageDigest
import java.util.UUID

internal data class DesktopCandidate(
    val key: String,
    val receipt: JSONObject,
    val state: String,
    val offset: Long,
    val requestId: String?,
    val retryAt: Long,
    val capabilities: List<String>? = null,
    val rejectionReason: String? = null,
    val importError: String? = null,
) {
    val id get() = receipt.getString("deliveryId")
    val fingerprint get() = receipt.getString("sourceFingerprint")
    val credentialId get() = receipt.getString("credentialId")
    val size get() = receipt.getLong("sizeBytes")
    val expiresAt get() = DialogueProtocol.micros(receipt.getString("expiresAt"))
    val downloadable get() = state == "offered" || state == "interrupted"
    val resumable get() = downloadable && (state == "interrupted" || requestId != null || offset > 0)
    val pending get() = downloadable || state == "transferred" || state == "verified"
    val deliveryInstall get() = LocalPluginStore.DeliveryInstall(key, receipt.getString("packageSha256"))
}

/** Serializes file and database mutations, including expiry while a request is in flight. */
internal class DesktopCandidateStore(context: Context, private val plugins: LocalPluginStore) : SQLiteOpenHelper(
    context, File(context.noBackupFilesDir, "desktop-candidates.db").absolutePath, null, 3,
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
                byte_offset INTEGER NOT NULL DEFAULT 0, request_id TEXT, retry_at INTEGER NOT NULL DEFAULT 0,
                capabilities TEXT, rejection_reason TEXT, import_error TEXT
            )
            """.trimIndent(),
        )
        db.execSQL("CREATE INDEX candidates_project ON candidates(project_id)")
        db.execSQL(
            """
            CREATE TABLE candidate_events (
                candidate_key TEXT NOT NULL REFERENCES candidates(key), event_id TEXT NOT NULL, action TEXT NOT NULL,
                reason TEXT,
                PRIMARY KEY (candidate_key, event_id)
            )
            """.trimIndent(),
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        if (oldVersion < 2) {
            db.execSQL("ALTER TABLE candidates ADD COLUMN capabilities TEXT")
            db.execSQL("ALTER TABLE candidates ADD COLUMN rejection_reason TEXT")
            db.execSQL("ALTER TABLE candidate_events ADD COLUMN reason TEXT")
        }
        if (oldVersion < 3) db.execSQL("ALTER TABLE candidates ADD COLUMN import_error TEXT")
    }

    @Synchronized
    fun list(projectId: String): List<DesktopCandidate> =
        rows("project_id = ?", arrayOf(projectId)).map(::recoverImport)

    @Synchronized
    fun deleteProject(projectId: String) {
        val current = rows("project_id = ?", arrayOf(projectId))
        current.forEach { remove(packageFile(it)) }
        transaction { db ->
            db.delete("candidate_events", "candidate_key IN (SELECT key FROM candidates WHERE project_id = ?)", arrayOf(projectId))
            db.delete("candidates", "project_id = ?", arrayOf(projectId))
        }
    }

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
        if (length < current.offset && !current.downloadable) throw DesktopFailure("CANDIDATE_STORAGE")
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
        check(current.downloadable)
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
    fun verify(key: String) {
        val current = ready(key)
        if (current.state != "transferred") throw DesktopFailure("INVALID_STATE")
        val file = packageFile(current)
        if (current.offset != current.size || !matchesArchive(file, current)) {
            finish(key, "reject", "package_hash_mismatch")
            return
        }
        val parsed = try {
            plugins.inspectPackage(file)
        } catch (failure: LocalPluginStore.ImportFailure) {
            val reason = if (failure.code == "INCOMPATIBLE_HOST_API") "incompatible_host_api" else "invalid_package"
            finish(key, "reject", reason)
            return
        } catch (_: IOException) {
            finish(key, "reject", "invalid_package")
            return
        } catch (_: JSONException) {
            finish(key, "reject", "invalid_package")
            return
        }
        val receipt = current.receipt
        val api = receipt.getJSONObject("hostApi")
        if (parsed.id != receipt.getString("pluginId") || parsed.name != receipt.getString("pluginName") ||
            parsed.version != receipt.getString("pluginVersion") || parsed.manifestSha256 != receipt.getString("manifestSha256") ||
            parsed.minHostApi != api.getString("min") || parsed.maxHostApi != api.getString("max")
        ) {
            finish(key, "reject", "plugin_identity_mismatch")
            return
        }
        transition(ready(key).copy(capabilities = parsed.capabilities.sorted()), "verify")
    }

    @Synchronized
    fun canImport(key: String): Boolean {
        val current = find(key)?.let(::recoverImport) ?: return false
        return current.state == "verified"
    }

    @Synchronized
    fun importCandidate(key: String, checkPairingExpiry: () -> Unit) {
        if (!canImport(key)) return
        val current = ready(key)
        val file = packageFile(current)
        try {
            if (current.offset != current.size || !matchesArchive(file, current)) {
                throw LocalPluginStore.ImportFailure("DELIVERY_ARCHIVE_CHANGED")
            }
            plugins.installDelivery(file, current.deliveryInstall) {
                if (current.expiresAt <= System.currentTimeMillis() * 1000) {
                    throw DesktopFailure("DELIVERY_EXPIRED")
                }
                checkPairingExpiry()
            }
        } catch (failure: LocalPluginStore.ImportFailure) {
            complete(current.copy(importError = failure.code), "reject", "import_failed")
            return
        }
        recoverImport(current)
    }

    private fun recoverImport(current: DesktopCandidate): DesktopCandidate =
        if (current.state == "verified" && plugins.hasCommittedDelivery(current.deliveryInstall)) {
            complete(current, "commit_import")
        } else current

    private fun matchesArchive(file: File, current: DesktopCandidate): Boolean {
        if (!file.isFile || file.length() != current.size) return false
        val digest = MessageDigest.getInstance("SHA-256")
        var size = 0L
        file.inputStream().use { input ->
            val buffer = ByteArray(16 * 1024)
            while (true) {
                val count = input.read(buffer)
                if (count < 0) break
                size += count
                if (size > current.size) return false
                digest.update(buffer, 0, count)
            }
        }
        return size == current.size &&
            digest.digest().joinToString("") { "%02x".format(it) } == current.receipt.getString("packageSha256")
    }

    @Synchronized
    fun finish(key: String, action: String, reason: String? = null) {
        val current = find(key)?.let(::recoverImport) ?: return
        if (current.pending) complete(current, action, reason)
    }

    private fun complete(current: DesktopCandidate, action: String, reason: String? = null): DesktopCandidate {
        val result = transition(current.copy(offset = 0, requestId = null, retryAt = 0, capabilities = null,
            rejectionReason = reason), action, reason)
        remove(packageFile(current))
        return result
    }

    @Synchronized
    fun reconcilePairing(pairing: DesktopPairing?) {
        val fingerprint = pairing?.link?.endpoint?.fingerprint
        for (current in pendingRows().map(::recoverImport).filter { it.pending }) {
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
        for (current in pendingRows().map(::recoverImport).filter { it.pending }) {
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

    private fun pendingRows() = rows("state IN ('offered', 'interrupted', 'transferred', 'verified')")

    private fun rows(where: String, args: Array<String>? = null): List<DesktopCandidate> =
        readableDatabase.query("candidates", null, where, args, null, null, "key").use { cursor ->
            buildList { while (cursor.moveToNext()) add(cursor.candidate()) }
        }

    private fun Cursor.candidate() = DesktopCandidate(
        getString(getColumnIndexOrThrow("key")), JSONObject(getString(getColumnIndexOrThrow("receipt"))),
        getString(getColumnIndexOrThrow("state")), getLong(getColumnIndexOrThrow("byte_offset")),
        getString(getColumnIndexOrThrow("request_id")), getLong(getColumnIndexOrThrow("retry_at")),
        getString(getColumnIndexOrThrow("capabilities"))?.let { encoded ->
            val entries = JSONArray(encoded)
            List(entries.length(), entries::getString)
        },
        getString(getColumnIndexOrThrow("rejection_reason")),
        getString(getColumnIndexOrThrow("import_error")),
    )

    private fun save(current: DesktopCandidate): DesktopCandidate {
        check(writableDatabase.update("candidates", current.values(), "key = ?", arrayOf(current.key)) == 1)
        return current
    }

    private fun transition(current: DesktopCandidate, action: String, reason: String? = null): DesktopCandidate {
        val event = newEvent(action, reason)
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
        put("capabilities", capabilities?.let { JSONArray(it).toString() })
        put("rejection_reason", rejectionReason)
        put("import_error", importError)
    }

    private fun newEvent(action: String, reason: String? = null) =
        DeliveryProtocol.StateEvent(UUID.randomUUID().toString(), "android", action, reason)

    private fun DeliveryProtocol.StateEvent.values(key: String) = ContentValues().apply {
        put("candidate_key", key)
        put("event_id", eventId)
        put("action", action)
        put("reason", reason)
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
