package com.example.pluginhost

import android.content.ContentValues
import android.content.Context
import android.database.Cursor
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import org.json.JSONObject
import java.io.File
import java.util.UUID

internal data class DesktopProject(val id: String, val name: String, val fingerprint: String)

internal data class DesktopDialogueReply(val eventId: String, val text: String)

internal enum class Delivery { QUEUED, RETRYABLE, RECEIVED, REJECTED }

internal data class QueuedMessage(
    val id: String,
    val projectId: String,
    val sequence: Int,
    val body: String,
    val createdAt: Long,
    val delivery: Delivery,
    val detail: String?,
    val receipt: DesktopReceipt?,
    val modelProvider: String?,
)

internal class DesktopConversationStore(context: Context, name: String = "desktop-conversations.db") :
    SQLiteOpenHelper(context, File(context.noBackupFilesDir, name).absolutePath, null, 5) {

    override fun onConfigure(db: SQLiteDatabase) {
        db.setForeignKeyConstraintsEnabled(true)
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                fingerprint TEXT NOT NULL
            )
            """.trimIndent(),
        )
        db.execSQL(
            """
            CREATE TABLE messages (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id),
                sequence INTEGER NOT NULL CHECK (sequence BETWEEN 1 AND 2147483647),
                body TEXT NOT NULL,
                model_provider TEXT,
                created_at INTEGER NOT NULL,
                delivery TEXT NOT NULL,
                detail TEXT,
                retry_at INTEGER NOT NULL DEFAULT 0,
                receipt_id TEXT,
                received_at TEXT,
                UNIQUE (project_id, sequence)
            )
            """.trimIndent(),
        )
        createDialogueTable(db)
        createDialogueSubmissionsTable(db)
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        if (oldVersion < 2) createDialogueTable(db)
        if (oldVersion < 3) createDialogueSubmissionsTable(db)
        else if (oldVersion < 4) db.execSQL("ALTER TABLE dialogue_submissions ADD COLUMN accepted_type TEXT")
        if (oldVersion < 5) db.execSQL("ALTER TABLE messages ADD COLUMN model_provider TEXT")
    }

    private fun createDialogueTable(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS dialogue_events (
                session_id TEXT NOT NULL REFERENCES messages(id),
                sequence INTEGER NOT NULL CHECK (sequence BETWEEN 1 AND 2147483647),
                event_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (session_id, sequence),
                UNIQUE (session_id, event_id)
            )
            """.trimIndent(),
        )
    }

    private fun createDialogueSubmissionsTable(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS dialogue_submissions (
                session_id TEXT PRIMARY KEY REFERENCES messages(id),
                sequence INTEGER NOT NULL DEFAULT 0 CHECK (sequence BETWEEN 0 AND 2147483647),
                pending_payload TEXT,
                accepted_type TEXT
            )
            """.trimIndent(),
        )
    }

    fun queueDialogueSubmission(message: QueuedMessage, type: String, head: JSONObject, text: String?): JSONObject {
        val db = writableDatabase
        db.beginTransaction()
        try {
            val current = db.rawQuery(
                "SELECT sequence, pending_payload FROM dialogue_submissions WHERE session_id = ?",
                arrayOf(message.id),
            ).use { if (it.moveToFirst()) it.getInt(0) to (if (it.isNull(1)) null else it.getString(1)) else 0 to null }
            val needsText = type in setOf("phone.answer", "phone.revise")
            current.second?.let { payload ->
                val pending = JSONObject(payload)
                if (pending.getString("type") != type || pending.getString("inReplyTo") != head.getString("eventId") ||
                    (needsText && pending.getString("text") != text?.trim())
                ) throw DesktopFailure("DIALOGUE_PENDING")
                return pending
            }
            if (current.first == Int.MAX_VALUE) throw DesktopFailure("EVENT_SEQUENCE_CONFLICT")
            val sequence = current.first + 1
            val event = JSONObject()
                .put("dialogueVersion", 1)
                .put("deviceId", head.getString("deviceId"))
                .put("projectId", message.projectId)
                .put("sessionId", message.id)
                .put("type", type)
                .put("eventId", UUID.randomUUID().toString())
                .put("sequence", sequence)
                .put("createdAt", messageTimestamp())
                .put("messageId", message.id)
                .put("inReplyTo", head.getString("eventId"))
            if (type in setOf("phone.answer", "phone.revise", "phone.confirm", "phone.reject")) {
                event.put("specVersion", head.getInt("specVersion"))
                    .put("specSha256", head.getString("specSha256"))
            }
            if (needsText) event.put("text", text?.trim().orEmpty())
            DialogueProtocol.parse(event.toString())
            db.insertWithOnConflict("dialogue_submissions", null, ContentValues().apply {
                put("session_id", message.id)
                put("sequence", sequence)
                put("pending_payload", event.toString())
            }, SQLiteDatabase.CONFLICT_REPLACE)
            db.setTransactionSuccessful()
            return event
        } finally {
            db.endTransaction()
        }
    }

    fun pendingDialogueSubmission(sessionId: String): JSONObject? = readableDatabase.rawQuery(
        "SELECT pending_payload FROM dialogue_submissions WHERE session_id = ? AND pending_payload IS NOT NULL",
        arrayOf(sessionId),
    ).use { if (it.moveToFirst()) JSONObject(it.getString(0)) else null }

    fun acceptDialogueSubmission(sessionId: String, eventId: String) {
        val db = writableDatabase
        val pending = pendingDialogueSubmission(sessionId) ?: return
        if (pending.optString("eventId") != eventId) return
        db.execSQL("UPDATE dialogue_submissions SET pending_payload = NULL, accepted_type = ? WHERE session_id = ? AND pending_payload = ?",
            arrayOf(pending.getString("type"), sessionId, pending.toString()))
    }

    fun rejectedDialogues(projectId: String): Set<String> = readableDatabase.rawQuery(
        "SELECT s.session_id FROM dialogue_submissions s JOIN messages m ON m.id = s.session_id " +
            "WHERE m.project_id = ? AND s.accepted_type = 'phone.reject'",
        arrayOf(projectId),
    ).use { cursor -> buildSet { while (cursor.moveToNext()) add(cursor.getString(0)) } }

    fun discardDialogueSubmission(sessionId: String, eventId: String) {
        val db = writableDatabase
        val pending = pendingDialogueSubmission(sessionId) ?: return
        if (pending.optString("eventId") != eventId) return
        db.execSQL(
            "UPDATE dialogue_submissions SET sequence = sequence - 1, pending_payload = NULL " +
                "WHERE session_id = ? AND sequence = ? AND pending_payload = ?",
            arrayOf(sessionId, pending.optInt("sequence"), pending.toString()),
        )
    }

    fun projects(): List<DesktopProject> = readableDatabase.rawQuery(
        "SELECT id, name, fingerprint FROM projects ORDER BY rowid DESC", null,
    ).use { cursor ->
        buildList {
            while (cursor.moveToNext()) add(DesktopProject(cursor.getString(0), cursor.getString(1), cursor.getString(2)))
        }
    }

    fun deleteProject(projectId: String) {
        val db = writableDatabase
        db.beginTransaction()
        try {
            val sessions = "(SELECT id FROM messages WHERE project_id = ?)"
            db.delete("dialogue_events", "session_id IN $sessions", arrayOf(projectId))
            db.delete("dialogue_submissions", "session_id IN $sessions", arrayOf(projectId))
            db.delete("messages", "project_id = ?", arrayOf(projectId))
            check(db.delete("projects", "id = ?", arrayOf(projectId)) == 1)
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
    }

    fun createProject(name: String, fingerprint: String, firstMessage: String? = null, modelProvider: String? = null): DesktopProject {
        val project = DesktopProject("project-${UUID.randomUUID()}", name, fingerprint)
        val db = writableDatabase
        db.beginTransaction()
        try {
            db.insertOrThrow("projects", null, ContentValues().apply {
                put("id", project.id)
                put("name", project.name)
                put("fingerprint", project.fingerprint)
            })
            firstMessage?.let { insertMessage(db, project.id, 1, it, modelProvider) }
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
        return project
    }

    fun enqueue(projectId: String, body: String) {
        val db = writableDatabase
        db.beginTransaction()
        try {
            val sequence = db.rawQuery(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM messages WHERE project_id = ?", arrayOf(projectId),
            ).use { check(it.moveToFirst()); it.getLong(0) }
            insertMessage(db, projectId, sequence, body)
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
    }

    private fun insertMessage(db: SQLiteDatabase, projectId: String, sequence: Long, body: String, modelProvider: String? = null) {
        db.insertOrThrow("messages", null, ContentValues().apply {
            put("id", UUID.randomUUID().toString())
            put("project_id", projectId)
            put("sequence", sequence)
            put("body", body)
            if (modelProvider != null) put("model_provider", modelProvider)
            put("created_at", System.currentTimeMillis())
            put("delivery", Delivery.QUEUED.name)
        })
    }

    fun messages(projectId: String): List<QueuedMessage> = readableDatabase.rawQuery(
        "SELECT $MESSAGE_COLUMNS FROM messages WHERE project_id = ? ORDER BY sequence", arrayOf(projectId),
    ).use { cursor ->
        buildList { while (cursor.moveToNext()) add(cursor.message()) }
    }

    fun dialogueHeads(projectId: String): Map<String, JSONObject> = readableDatabase.rawQuery(
        """
        SELECT e.session_id, e.payload
        FROM dialogue_events e JOIN messages m ON m.id = e.session_id
        WHERE m.project_id = ? AND e.sequence = (
            SELECT MAX(sequence) FROM dialogue_events WHERE session_id = e.session_id
        )
        """.trimIndent(), arrayOf(projectId),
    ).use { cursor ->
        buildMap {
            while (cursor.moveToNext()) put(cursor.getString(0), DialogueProtocol.parse(cursor.getString(1)))
        }
    }

    fun dialogueReplies(projectId: String): Map<String, List<DesktopDialogueReply>> = readableDatabase.rawQuery(
        """
        SELECT e.session_id, e.payload
        FROM messages m JOIN dialogue_events e ON e.session_id = m.id
        WHERE m.project_id = ?
        ORDER BY e.session_id, e.sequence
        """.trimIndent(), arrayOf(projectId),
    ).use { cursor ->
        val replies = mutableMapOf<String, MutableList<DesktopDialogueReply>>()
        var previousReview: String? = null
        var previousSession: String? = null
        while (cursor.moveToNext()) {
            val sessionId = cursor.getString(0)
            val event = JSONObject(cursor.getString(1))
            val review = event.optString("summary").takeIf { event.getString("type") == "desktop.review" }
            val text = when (event.getString("type")) {
                "desktop.question" -> event.optJSONArray("questions")?.let { questions ->
                    buildString {
                        for (index in 0 until questions.length()) {
                            val item = questions.getJSONObject(index)
                            if (isNotEmpty()) append("\n\n")
                            append(item.getString("prompt"))
                            val options = item.getJSONArray("options")
                            for (optionIndex in 0 until options.length()) {
                                append("\n${optionIndex + 1}. ${options.getString(optionIndex)}")
                                if (optionIndex == 0) append("（Agent 建议）")
                            }
                        }
                    }
                } ?: event.getString("question")
                "desktop.review" -> review.takeUnless { sessionId == previousSession && it == previousReview }
                else -> null
            }
            if (text != null) {
                replies.getOrPut(sessionId) { mutableListOf() }.add(DesktopDialogueReply(event.getString("eventId"), text))
            }
            // Extending a review's validity emits another event for the same reply.
            previousSession = sessionId
            previousReview = review
        }
        replies
    }

    fun applyDialoguePage(message: QueuedMessage, page: JSONObject): Int {
        val db = writableDatabase
        db.beginTransaction()
        try {
            var through = db.rawQuery(
                "SELECT COALESCE(MAX(sequence), 0) FROM dialogue_events WHERE session_id = ?", arrayOf(message.id),
            ).use { check(it.moveToFirst()); it.getInt(0) }
            if (page.getString("sessionId") != message.id || page.getString("projectId") != message.projectId ||
                page.getInt("after") > through
            ) throw DesktopFailure("DESKTOP_RESPONSE")
            val events = page.getJSONArray("events")
            for (index in 0 until events.length()) {
                val event = events.getJSONObject(index)
                if (event.getString("messageId") != message.id) throw DesktopFailure("DESKTOP_RESPONSE")
                val sequence = event.getInt("sequence")
                val payload = event.toString()
                if (sequence <= through) {
                    val previous = db.rawQuery(
                        "SELECT payload FROM dialogue_events WHERE session_id = ? AND sequence = ?",
                        arrayOf(message.id, sequence.toString()),
                    ).use { if (it.moveToFirst()) JSONObject(it.getString(0)) else null }
                    val keys = event.keys().asSequence().toSet()
                    if (previous == null || previous.keys().asSequence().toSet() != keys ||
                        keys.any { previous.opt(it) != event.opt(it) }
                    ) throw DesktopFailure("DESKTOP_RESPONSE")
                    continue
                }
                if (sequence != through + 1) throw DesktopFailure("DESKTOP_RESPONSE")
                val inserted = db.insertWithOnConflict("dialogue_events", null, ContentValues().apply {
                    put("session_id", message.id)
                    put("sequence", sequence)
                    put("event_id", event.getString("eventId"))
                    put("payload", payload)
                }, SQLiteDatabase.CONFLICT_IGNORE)
                if (inserted == -1L) throw DesktopFailure("DESKTOP_RESPONSE")
                through = sequence
            }
            db.setTransactionSuccessful()
            return through
        } finally {
            db.endTransaction()
        }
    }

    fun next(fingerprint: String, includeRetries: Boolean): QueuedMessage? {
        val condition = if (includeRetries) "delivery IN ('QUEUED', 'RETRYABLE')" else "delivery = 'QUEUED'"
        return readableDatabase.rawQuery(
            """
            SELECT $MESSAGE_COLUMNS FROM messages
            WHERE project_id IN (SELECT id FROM projects WHERE fingerprint = ?)
            AND $condition AND retry_at <= ?
            ORDER BY rowid LIMIT 1
            """.trimIndent(),
            arrayOf(fingerprint, System.currentTimeMillis().toString()),
        ).use { if (it.moveToFirst()) it.message() else null }
    }

    fun received(id: String, receipt: DesktopReceipt) {
        update(id, ContentValues().apply {
            put("delivery", Delivery.RECEIVED.name)
            put("receipt_id", receipt.id)
            put("received_at", receipt.receivedAt)
            putNull("detail")
            put("retry_at", 0)
        })
    }

    fun failed(id: String, failure: DesktopFailure, retryable: Boolean) {
        update(id, ContentValues().apply {
            put("delivery", if (retryable) Delivery.RETRYABLE.name else Delivery.REJECTED.name)
            put("detail", failure.code)
            put("retry_at", System.currentTimeMillis() + failure.retryAfterSeconds * 1000L)
        })
    }

    private fun update(id: String, values: ContentValues) {
        check(writableDatabase.update("messages", values, "id = ? AND delivery != 'RECEIVED'", arrayOf(id)) == 1)
    }

    private fun Cursor.message() = QueuedMessage(
        getString(0), getString(1), getInt(2), getString(3), getLong(4), Delivery.valueOf(getString(5)), getString(6),
        getString(7)?.let { DesktopReceipt(it, getString(8)) },
        if (columnCount > 9 && !isNull(9)) getString(9) else null,
    )

    private companion object {
        const val MESSAGE_COLUMNS = "id, project_id, sequence, body, created_at, delivery, detail, receipt_id, received_at, model_provider"
    }
}
