package com.example.pluginhost

import android.content.Context
import android.net.ConnectivityManager
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import org.json.JSONObject

internal enum class DesktopServiceStatus(val label: String) {
    CHECKING("正在连接电脑"), CONNECTED("电脑已连接"), OFFLINE("手机未联网"),
    UNREACHABLE("电脑连接中断"), UNAVAILABLE("电脑服务异常"), PAIRING_REQUIRED("需要重新配对"),
}

internal data class DesktopWorkshopStatus(
    val service: DesktopServiceStatus = DesktopServiceStatus.CHECKING,
    val health: DesktopWorkshopHealth? = null,
)

/** Process-scoped to serialize queue work across Activity recreation. */
internal class DesktopConversationSession private constructor(context: Context) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val store = DesktopConversationStore(context)
    private val candidateStore = DesktopCandidateStore(context, LocalPluginStore.applicationStore(context))
    private val pairingStore = DesktopPairingStore(context)
    private val client = DesktopMessageClient()
    private val workLock = Mutex()
    private val connectivity = context.getSystemService(ConnectivityManager::class.java)
    private var started = false
    private var candidateExpiry: Job? = null
    private var acknowledgedThrough = emptyMap<String, Int>()

    var projects by mutableStateOf<List<DesktopProject>>(emptyList())
        private set
    var project by mutableStateOf<DesktopProject?>(null)
        private set
    var messages by mutableStateOf<List<QueuedMessage>>(emptyList())
        private set
    var dialogueHeads by mutableStateOf<Map<String, JSONObject>>(emptyMap())
        private set
    var dialogueReplies by mutableStateOf<Map<String, List<DesktopDialogueReply>>>(emptyMap())
        private set
    var taskStatuses by mutableStateOf<Map<String, DesktopTaskProgress>>(emptyMap())
        private set
    var rejectedDialogues by mutableStateOf<Set<String>>(emptySet())
        private set
    var dialogueNotice by mutableStateOf<String?>(null)
        private set
    var candidates by mutableStateOf<List<DesktopCandidate>>(emptyList())
        private set
    var pendingCandidates by mutableStateOf<Map<DesktopProject, DesktopCandidate>>(emptyMap())
        private set
    var candidateNotice by mutableStateOf<String?>(null)
        private set
    var downloadingCandidate by mutableStateOf<String?>(null)
        private set
    var importingCandidate by mutableStateOf<String?>(null)
        private set
    var link by mutableStateOf<DesktopLink?>(null)
        private set
    var device by mutableStateOf<DesktopDevice?>(null)
        private set
    var busy by mutableStateOf(false)
        private set
    var pairing by mutableStateOf(false)
        private set
    var sendingId by mutableStateOf<String?>(null)
        private set
    var connection by mutableStateOf<String?>(null)
        private set
    var testedEndpoint by mutableStateOf<DesktopEndpoint?>(null)
        private set
    var notice by mutableStateOf<String?>(null)
        private set

    fun start() {
        work {
            if (!started) {
                projects = io { store.projects() }
                device = io { pairingStore.device() }
                link = io {
                    val pairing = pairingStore.read()
                    candidateStore.reconcilePairing(pairing)
                    pairing?.link
                }
                scheduleCandidateExpiry()
                started = true
                if (drain(includeRetries = false)) return@work
            }
            val current = link ?: return@work
            if (current.blockedReason == null) verifyLink(current, current.endpoint)
        }
    }

    fun testConnection(address: String, fingerprint: String) = work {
        testedEndpoint = null
        val endpoint = DesktopEndpoint.parse(address, fingerprint)
        io {
            requireNetwork(endpoint)
            client.verifyServer(endpoint)
        }
        testedEndpoint = endpoint
    }

    fun pair(address: String, fingerprint: String, username: String, password: String, register: Boolean) = work {
        testedEndpoint = null
        val identity = device ?: return@work
        val endpoint = DesktopEndpoint.parse(address, fingerprint)
        if (!username.matches(Regex("[A-Za-z0-9_]{3,32}"))) throw DesktopFailure("ACCOUNT_USERNAME")
        if (password.length !in 8..128) throw DesktopFailure("ACCOUNT_PASSWORD")
        pairing = true
        try {
            val newLink = DesktopLink(endpoint)
            io {
                requireNetwork(endpoint)
                val credential = client.pair(endpoint, identity, username, password, register)
                val pairing = DesktopPairing(newLink, credential)
                pairingStore.save(pairing)
                candidateStore.reconcilePairing(pairing)
            }
            pendingCandidates = emptyMap()
            link = newLink
            connection = "CONNECTED"
            scheduleCandidateExpiry()
        } finally {
            pairing = false
        }
        drain(includeRetries = true)
        syncCandidates()
    }

    fun updateAddress(address: String) = work {
        val current = link ?: return@work
        if (current.blockedReason != null) return@work
        val endpoint = DesktopEndpoint.parse(address, current.endpoint.fingerprint)
        if (verifyLink(current, endpoint)) {
            drain(includeRetries = true)
            syncCandidates()
        }
    }

    fun openProject(selected: DesktopProject) = work {
        selectProject(selected)
        syncCandidates()
    }

    fun deleteProject(selected: DesktopProject) = work {
        io { candidateStore.deleteProject(selected.id) }
        io { store.deleteProject(selected.id) }
        projects = projects.filterNot { it.id == selected.id }
        pendingCandidates = pendingCandidates.filterKeys { it.id != selected.id }
        if (project?.id == selected.id) closeProject()
    }

    private suspend fun selectProject(selected: DesktopProject) {
        messages = io { store.messages(selected.id) }
        dialogueHeads = io { store.dialogueHeads(selected.id) }
        dialogueReplies = io { store.dialogueReplies(selected.id) }
        rejectedDialogues = io { store.rejectedDialogues(selected.id) }
        taskStatuses = emptyMap()
        acknowledgedThrough = emptyMap()
        dialogueNotice = null
        candidates = emptyList()
        candidateNotice = null
        project = selected
        loadCandidates(selected)
    }

    fun closeProject() {
        project = null
        messages = emptyList()
        dialogueHeads = emptyMap()
        dialogueReplies = emptyMap()
        taskStatuses = emptyMap()
        acknowledgedThrough = emptyMap()
        rejectedDialogues = emptySet()
        dialogueNotice = null
        candidates = emptyList()
        candidateNotice = null
    }

    fun createProject(name: String, firstMessage: String? = null, modelProvider: String? = null, onSaved: () -> Unit) = work {
        val endpoint = link?.endpoint ?: return@work
        val title = name.trim()
        if (title.isEmpty() || title.length > 64) throw DesktopFailure("PROJECT_NAME")
        firstMessage?.let(::validateBody)
        val created = io { store.createProject(title, endpoint.fingerprint, firstMessage, modelProvider) }
        projects = listOf(created) + projects
        messages = emptyList()
        dialogueHeads = emptyMap()
        dialogueReplies = emptyMap()
        taskStatuses = emptyMap()
        acknowledgedThrough = emptyMap()
        rejectedDialogues = emptySet()
        dialogueNotice = null
        candidates = emptyList()
        candidateNotice = null
        project = created
        onSaved()
        if (firstMessage != null) {
            refreshMessages()
            drain(includeRetries = false)
        }
        syncCandidates()
    }

    fun enqueue(body: String, onSaved: () -> Unit) = work {
        val selected = project ?: return@work
        validateBody(body)
        io { store.enqueue(selected.id, body) }
        onSaved()
        refreshMessages()
        drain(includeRetries = false)
    }

    private fun validateBody(body: String) {
        if (body.isBlank() || body.codePointCount(0, body.length) > MessageProtocol.MAX_BODY_CHARS ||
            !Charsets.UTF_8.newEncoder().canEncode(body)
        ) throw DesktopFailure("MESSAGE_BODY")
    }

    fun retry() = work {
        if (!drain(includeRetries = true)) notice = "NO_RETRYABLE_MESSAGES"
    }

    fun refreshDialogue() = work { syncDialogue() }

    suspend fun pollWorkshopStatus(current: DesktopLink, onStatus: (DesktopWorkshopStatus) -> Unit) {
        while (link == current) {
            val status = try {
                val health = io {
                    requireNetwork(current.endpoint)
                    client.workshopHealth(current.endpoint, credential())
                }
                DesktopWorkshopStatus(DesktopServiceStatus.CONNECTED, health)
            } catch (failure: DesktopFailure) {
                val service = when {
                    failure.pairingLost -> DesktopServiceStatus.PAIRING_REQUIRED
                    failure.code == "DESKTOP_OFFLINE" -> DesktopServiceStatus.OFFLINE
                    failure.code in setOf("INTERNAL_ERROR", "DESKTOP_RESPONSE") -> DesktopServiceStatus.UNAVAILABLE
                    else -> DesktopServiceStatus.UNREACHABLE
                }
                DesktopWorkshopStatus(service)
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                DesktopWorkshopStatus(DesktopServiceStatus.UNAVAILABLE)
            }
            if (link != current) return
            onStatus(status)
            delay(DIALOGUE_POLL_MS)
        }
    }

    suspend fun pollDialogue(selected: DesktopProject, onSynced: (Boolean) -> Unit) {
        var interval = DIALOGUE_POLL_MS
        while (project == selected) {
            workLock.withLock {
                if (project != selected) return
                try {
                    syncDialogue(automatic = true)
                } catch (cancelled: CancellationException) {
                    throw cancelled
                } catch (_: Exception) {
                    if (project == selected) dialogueNotice = "CONVERSATION_STORAGE"
                }
            }
            if (project == selected) onSynced(dialogueNotice == null)
            interval = if (dialogueNotice == null) DIALOGUE_POLL_MS else (interval * 2).coerceAtMost(30_000L)
            delay(interval)
        }
    }

    fun refreshCandidates() = work { syncCandidates() }

    suspend fun pollCandidates(fingerprint: String) {
        var interval = CANDIDATE_POLL_MS
        while (link?.endpoint?.fingerprint == fingerprint && link?.blockedReason == null) {
            var retry = false
            val linkedProjects = projects.filter { it.fingerprint == fingerprint }
            for (selected in linkedProjects.sortedBy { it != project }) {
                val synced = workLock.withLock {
                    if (busy) true else syncCandidates(selected, automatic = true)
                }
                if (!synced) {
                    retry = true
                    break
                }
            }
            interval = if (retry) (interval * 2).coerceAtMost(30_000L) else CANDIDATE_POLL_MS
            delay(interval)
        }
    }

    fun reviewOfferedCandidate(selected: DesktopProject, candidate: DesktopCandidate, onOpened: () -> Unit) = work {
        if (link?.endpoint?.fingerprint != selected.fingerprint || link?.blockedReason != null) return@work
        if (project != selected) selectProject(selected)
        if (project != selected) return@work
        onOpened()
        if (candidates.any { it.key == candidate.key && it.downloadable }) downloadCandidate(selected, candidate)
        if (project == selected) verifyCandidate(selected, candidate)
    }

    fun downloadCandidate(candidate: DesktopCandidate) = work {
        project?.let { downloadCandidate(it, candidate) }
    }

    private suspend fun downloadCandidate(selected: DesktopProject, candidate: DesktopCandidate) {
        val current = link ?: return
        val identity = device ?: return
        if (current.blockedReason != null || selected.fingerprint != current.endpoint.fingerprint ||
            candidates.none { it.key == candidate.key && it.downloadable }
        ) return
        downloadingCandidate = candidate.key
        candidateNotice = null
        try {
            val credential = io { candidateCredential(candidate) }
            val context = DeliveryProtocol.Scope(selected.fingerprint, identity.id, credential.id, selected.id)
            var staged = io {
                requireNetwork(current.endpoint)
                val receipt = client.lookupCandidate(current.endpoint, credential, context, candidate.id)
                candidateStore.observe(receipt)
                candidateStore.reconcile(candidate.key)
            }
            while (staged.downloadable) {
                staged = io {
                    val prepared = candidateStore.prepareSegment(candidate.key)
                    val length = DesktopCandidateStore.segmentLength(prepared)
                    val bytes = client.downloadCandidateSegment(current.endpoint, credential, prepared.receipt,
                        prepared.offset, length, requireNotNull(prepared.requestId))
                    candidateStore.commitSegment(prepared, bytes)
                }
                loadCandidates(selected)
            }
        } catch (failure: DesktopFailure) {
            handleCandidateFailure(current, selected, candidate, failure)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            io { candidateStore.interrupt(candidate.key) }
            if (project == selected) candidateNotice = "CANDIDATE_STORAGE"
        } finally {
            downloadingCandidate = null
            scheduleCandidateExpiry()
            loadCandidates(selected)
        }
    }

    fun verifyCandidate(candidate: DesktopCandidate) = work {
        project?.let { verifyCandidate(it, candidate) }
    }

    private suspend fun verifyCandidate(selected: DesktopProject, candidate: DesktopCandidate) {
        if (candidates.none { it.key == candidate.key && it.state == "transferred" }) return
        candidateNotice = null
        try {
            io { candidateStore.verify(candidate.key) }
        } catch (failure: DesktopFailure) {
            if (project == selected) candidateNotice = failure.code
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            if (project == selected) candidateNotice = "CANDIDATE_STORAGE"
        } finally {
            scheduleCandidateExpiry()
            loadCandidates(selected)
        }
    }

    fun importCandidate(candidate: DesktopCandidate) = work {
        val selected = project ?: return@work
        val current = link ?: return@work
        val identity = device ?: return@work
        if (current.blockedReason != null || selected.fingerprint != current.endpoint.fingerprint ||
            candidates.none { it.key == candidate.key && it.state == "verified" }
        ) return@work
        importingCandidate = candidate.key
        candidateNotice = null
        try {
            io {
                if (candidateStore.canImport(candidate.key)) {
                    val credential = candidateCredential(candidate)
                    val context = DeliveryProtocol.Scope(selected.fingerprint, identity.id, credential.id, selected.id)
                    requireNetwork(current.endpoint)
                    val receipt = client.lookupCandidate(current.endpoint, credential, context, candidate.id)
                    candidateStore.observe(receipt)
                    candidateStore.importCandidate(candidate.key) {
                        if (DialogueProtocol.micros(credential.expiresAt) <= System.currentTimeMillis() * 1000) {
                            throw DesktopFailure("PAIRING_EXPIRED")
                        }
                    }
                }
            }
        } catch (failure: DesktopFailure) {
            handleCandidateFailure(current, selected, candidate, failure, downloading = false)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            if (project == selected) candidateNotice = "CANDIDATE_STORAGE"
        } finally {
            importingCandidate = null
            scheduleCandidateExpiry()
            loadCandidates(selected)
        }
    }

    fun cancelCandidate(candidate: DesktopCandidate) {
        val selected = project ?: return
        if (importingCandidate == candidate.key) return
        if (candidates.none { it.key == candidate.key && it.pending }) return
        scope.launch {
            try {
                io { candidateStore.finish(candidate.key, "cancel") }
                loadCandidates(selected)
                if (project == selected) candidateNotice = null
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                if (project == selected) candidateNotice = "CANDIDATE_STORAGE"
            } finally {
                scheduleCandidateExpiry()
            }
        }
    }

    private fun candidateCredential(candidate: DesktopCandidate): DesktopCredential = credential().also {
        if (it.id != candidate.credentialId) throw DesktopFailure("DELIVERY_BINDING_MISMATCH")
    }

    private suspend fun syncCandidates(selected: DesktopProject? = project, automatic: Boolean = false): Boolean {
        selected ?: return true
        val identity = device ?: return true
        val current = link ?: return true
        if (current.endpoint.fingerprint != selected.fingerprint || current.blockedReason != null) return true
        if (!automatic && project == selected) candidateNotice = null
        try {
            val credential = io { credential() }
            val context = DeliveryProtocol.Scope(selected.fingerprint, identity.id, credential.id, selected.id)
            val missing = io {
                requireNetwork(current.endpoint)
                val local = candidateStore.list(selected.id).filter {
                    it.pending && it.fingerprint == context.sourceFingerprint && it.credentialId == context.credentialId
                }.associateBy { it.id }.toMutableMap()
                var after = ""
                do {
                    val page = client.queryCandidates(current.endpoint, credential, context, after)
                    val receipts = page.getJSONArray("receipts")
                    for (index in 0 until receipts.length()) {
                        val observed = candidateStore.observe(receipts.getJSONObject(index))
                        after = observed.id
                        local.remove(observed.id)
                    }
                } while (page.getBoolean("hasMore"))
                local.values.toList()
            }
            // An omitted entry can be a pagination race. Require the direct lookup result.
            for (candidate in missing) {
                try {
                    io { candidateStore.observe(client.lookupCandidate(current.endpoint, credential, context, candidate.id)) }
                } catch (failure: DesktopFailure) {
                    handleCandidateFailure(current, selected, candidate, failure, downloading = false)
                    if (failure.pairingLost) return false
                }
            }
            return true
        } catch (failure: DesktopFailure) {
            if (failure.pairingLost) blockPairing(current, failure.code)
            if (!automatic && project == selected) candidateNotice = failure.code
            return false
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            if (!automatic && project == selected) candidateNotice = "CANDIDATE_STORAGE"
            return false
        } finally {
            scheduleCandidateExpiry()
            loadCandidates(selected)
        }
    }

    private suspend fun handleCandidateFailure(
        current: DesktopLink,
        selected: DesktopProject,
        candidate: DesktopCandidate,
        failure: DesktopFailure,
        downloading: Boolean = true,
    ) {
        if (failure.pairingLost) blockPairing(current, failure.code)
        val state = io {
            when (failure.code) {
                "DELIVERY_EXPIRED" -> candidateStore.finish(candidate.key, "expire")
                "DELIVERY_REVOKED" -> candidateStore.finish(candidate.key, "revoke")
                else -> if ((downloading && failure.code != "RATE_LIMITED") || failure.retryAfterSeconds > 0) {
                    candidateStore.interrupt(candidate.key, failure.retryAfterSeconds)
                }
            }
            candidateStore.find(candidate.key)?.state
        }
        if (project == selected && state != "cancelled" &&
            !(state in setOf("expired", "revoked") && failure.code == "INVALID_STATE")
        ) candidateNotice = failure.code
    }

    private suspend fun loadCandidates(selected: DesktopProject) {
        val updated = io { candidateStore.list(selected.id) }.sortedWith(
            compareByDescending<DesktopCandidate> { it.pending }.thenByDescending { it.receipt.getString("offeredAt") },
        )
        if (project == selected) candidates = updated
        val current = link
        val pending = updated.firstOrNull { it.pending && it.fingerprint == selected.fingerprint }
        if (pending != null && current?.endpoint?.fingerprint == selected.fingerprint && current.blockedReason == null) {
            pendingCandidates = pendingCandidates + (selected to pending)
        } else {
            pendingCandidates = pendingCandidates - selected
        }
    }

    private fun scheduleCandidateExpiry() {
        candidateExpiry?.cancel()
        candidateExpiry = scope.launch {
            try {
                while (true) {
                    val next = io { candidateStore.sweep() }
                    for (selected in pendingCandidates.keys + listOfNotNull(project)) loadCandidates(selected)
                    if (next == null) break
                    delay((next - System.currentTimeMillis()).coerceIn(1, 60_000))
                }
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                candidateNotice = "CANDIDATE_STORAGE"
            }
        }
    }

    fun submitDialogue(message: QueuedMessage, head: JSONObject, type: String, text: String? = null) = work {
        val selected = project ?: return@work
        val current = link ?: return@work
        if (message.delivery != Delivery.RECEIVED || selected.id != message.projectId ||
            current.endpoint.fingerprint != selected.fingerprint || current.blockedReason != null
        ) throw DesktopFailure("INVALID_STATE")
        if (type in setOf("phone.answer", "phone.revise") && text.isNullOrBlank()) {
            throw DesktopFailure("MESSAGE_BODY")
        }
        val event = io { store.queueDialogueSubmission(message, type, head, text) }
        try {
            io {
                requireNetwork(current.endpoint)
                client.submitDialogue(current.endpoint, credential(), event)
                store.acceptDialogueSubmission(message.id, event.getString("eventId"))
            }
        } catch (failure: DesktopFailure) {
            if (!failure.retryable) {
                io { store.discardDialogueSubmission(message.id, event.getString("eventId")) }
            }
            if (failure.code in dialogueRefreshErrors) {
                syncDialogue()
                if (project == selected) dialogueNotice = failure.code
                return@work
            }
            throw failure
        }
        syncDialogue()
    }

    private suspend fun syncDialogue(automatic: Boolean = false) {
        val selected = project ?: return
        val identity = device ?: return
        val current = link ?: return
        if (current.endpoint.fingerprint != selected.fingerprint || current.blockedReason != null) return
        val localHeads = dialogueHeads
        val acknowledgements = acknowledgedThrough.toMutableMap()
        val statuses = taskStatuses.toMutableMap()
        val received = messages.filter { message ->
            if (message.delivery != Delivery.RECEIVED) return@filter false
            val head = localHeads[message.id]
            val settled = when (head?.optString("state")) {
                "cancelled" -> true
                "confirmed" -> statuses[message.id]?.status in setOf(DesktopTaskStatus.BUILT, DesktopTaskStatus.CANCELLED)
                else -> head?.optString("type") == "desktop.error" && head.optString("code") != "MODEL_TIMEOUT"
            }
            !automatic || !settled || acknowledgements[message.id] != head?.getInt("sequence")
        }
        if (received.isEmpty()) {
            dialogueNotice = null
            return
        }
        val coroutine = currentCoroutineContext()
        try {
            val refreshFailure = io {
                requireNetwork(current.endpoint)
                val credential = credential()
                var failureCode: String? = null
                for (message in received) {
                    coroutine.ensureActive()
                    try {
                        val pending = store.pendingDialogueSubmission(message.id)
                        if (pending != null) {
                            try {
                                client.submitDialogue(current.endpoint, credential, pending)
                                store.acceptDialogueSubmission(message.id, pending.getString("eventId"))
                            } catch (failure: DesktopFailure) {
                                if (!failure.retryable) {
                                    store.discardDialogueSubmission(message.id, pending.getString("eventId"))
                                }
                                if (failure.code !in dialogueRefreshErrors) throw failure
                                failureCode = failure.code
                            }
                        }
                        var through = localHeads[message.id]?.getInt("sequence") ?: 0
                        do {
                            coroutine.ensureActive()
                            val page = client.pullDialogue(current.endpoint, identity, credential, selected.id, message.id, through)
                            through = store.applyDialoguePage(message, page.events)
                            page.taskProgress?.let { statuses[message.id] = it }
                        } while (page.events.getBoolean("hasMore"))
                        coroutine.ensureActive()
                        if (through > (acknowledgements[message.id] ?: 0)) {
                            client.acknowledgeDialogue(current.endpoint, identity, credential, selected.id, message.id, through)
                            acknowledgements[message.id] = through
                        }
                    } catch (failure: DesktopFailure) {
                        if (failure.code !in dialogueCursorErrors) throw failure
                        if (!automatic || failure.code != "SESSION_NOT_FOUND") failureCode = failureCode ?: failure.code
                    }
                }
                failureCode
            }
            connection = "CONNECTED"
            if (project == selected) dialogueNotice = refreshFailure
        } catch (failure: DesktopFailure) {
            if (failure.pairingLost) blockPairing(current, failure.code)
            if (project == selected) dialogueNotice = failure.code
        } finally {
            val updated = io { store.dialogueHeads(selected.id) }
            val changed = updated.size != localHeads.size || updated.any { (id, event) ->
                event.getString("eventId") != localHeads[id]?.getString("eventId")
            }
            val replies = if (changed) io { store.dialogueReplies(selected.id) } else null
            val rejected = io { store.rejectedDialogues(selected.id) }
            if (project == selected) {
                dialogueHeads = updated.mapValues { (id, event) ->
                    localHeads[id]?.takeIf { it.getString("eventId") == event.getString("eventId") } ?: event
                }
                if (replies != null) dialogueReplies = replies
                rejectedDialogues = rejected
                acknowledgedThrough = acknowledgements
                taskStatuses = statuses
            }
        }
    }

    private suspend fun drain(includeRetries: Boolean): Boolean {
        val identity = device ?: return false
        val current = link ?: return false
        if (current.blockedReason != null) return false
        var attempted = false
        while (true) {
            val message = io { store.next(current.endpoint.fingerprint, includeRetries) } ?: return attempted
            attempted = true
            sendingId = message.id
            try {
                val receipt = io {
                    if (System.currentTimeMillis() - message.createdAt > MESSAGE_RETRY_WINDOW_MS) {
                        throw DesktopFailure("RETRY_WINDOW_EXPIRED")
                    }
                    val credential = credential()
                    requireNetwork(current.endpoint)
                    client.send(current.endpoint, identity, credential, message)
                }
                io { store.received(message.id, receipt) }
                connection = "CONNECTED"
            } catch (failure: DesktopFailure) {
                val pairingLost = failure.pairingLost
                val canRetry = failure.retryable || pairingLost ||
                    failure.code in setOf("SERVER_IDENTITY_MISMATCH", "TLS_UNAVAILABLE")
                if (pairingLost) blockPairing(current, failure.code)
                io { store.failed(message.id, failure, canRetry) }
                if (canRetry) {
                    connection = failure.code
                    return attempted
                }
            } finally {
                sendingId = null
                refreshMessages()
            }
        }
    }

    private suspend fun verifyLink(current: DesktopLink, endpoint: DesktopEndpoint): Boolean {
        val identity = device ?: return false
        val updated = DesktopLink(endpoint)
        try {
            io {
                val credential = credential()
                requireNetwork(endpoint)
                client.checkPairing(endpoint, identity, credential)
                if (updated != current) pairingStore.save(DesktopPairing(updated, credential))
            }
            link = updated
            connection = "CONNECTED"
            return true
        } catch (failure: DesktopFailure) {
            if (failure.pairingLost) blockPairing(current, failure.code)
            if (updated == current || failure.pairingLost) connection = failure.code
            else notice = failure.code
            return false
        }
    }

    private suspend fun blockPairing(current: DesktopLink, reason: String) {
        val blocked = current.copy(blockedReason = reason)
        io {
            val pairing = DesktopPairing(blocked, null)
            pairingStore.save(pairing)
            candidateStore.reconcilePairing(pairing)
        }
        pendingCandidates = emptyMap()
        link = blocked
        scheduleCandidateExpiry()
    }

    private fun credential() = pairingStore.read()?.credential ?: throw DesktopFailure("PAIRING_REQUIRED")

    private fun requireNetwork(endpoint: DesktopEndpoint) {
        if (endpoint.host != "127.0.0.1" && connectivity.activeNetwork == null) {
            throw DesktopFailure("DESKTOP_OFFLINE", retryable = true)
        }
    }

    private suspend fun refreshMessages() {
        val selected = project ?: return
        val updated = io { store.messages(selected.id) }
        if (project == selected) messages = updated
    }

    private fun work(action: suspend () -> Unit) {
        if (busy) return
        busy = true
        notice = null
        scope.launch {
            try {
                workLock.withLock { action() }
            } catch (failure: DesktopFailure) {
                notice = failure.code
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                // Exception details can contain message or credential material.
                notice = "CONVERSATION_STORAGE"
            } finally {
                busy = false
            }
        }
    }

    private suspend fun <T> io(action: () -> T): T = withContext(Dispatchers.IO) { action() }

    companion object {
        private var singleton: DesktopConversationSession? = null

        fun forApp(context: Context): DesktopConversationSession =
            singleton ?: DesktopConversationSession(context.applicationContext).also { singleton = it }
    }
}

private val DesktopFailure.pairingLost: Boolean
    get() = code in setOf("DEVICE_REVOKED", "AUTH_REQUIRED", "PAIRING_REQUIRED", "PAIRING_EXPIRED")

private val dialogueRefreshErrors = setOf("STALE_EVENT", "EXPIRED_EVENT", "SPEC_MISMATCH", "INVALID_STATE")
private val dialogueCursorErrors = setOf("SESSION_NOT_FOUND", "INVALID_CURSOR", "CURSOR_EXPIRED")
private const val DIALOGUE_POLL_MS = 3_000L
private const val CANDIDATE_POLL_MS = 5_000L

internal fun candidateFailureText(code: String, developerMode: Boolean) = when (code) {
    "DELIVERY_EXPIRED" -> "候选包已过期。"
    "DELIVERY_REVOKED" -> "电脑已撤销候选包。"
    "DELIVERY_NOT_FOUND" -> "电脑当前找不到此候选包。"
    "DELIVERY_BINDING_MISMATCH" -> if (developerMode) "候选回执与配对、项目或原回执不一致。"
        else "此插件包与当前项目或电脑不匹配，请刷新列表后重试。"
    "DELIVERY_RANGE_INVALID" -> if (developerMode) "电脑拒绝了候选包的字节范围。"
        else "电脑无法继续提供这个下载，请刷新列表后重试。"
    "CANDIDATE_STORAGE" -> if (developerMode) "无法读取或保存候选包暂存。" else "手机无法读取或保存插件包。"
    "DESKTOP_INTERRUPTED", "DESKTOP_TIMEOUT" -> "候选包传输中断，可续传。"
    "INTERNAL_ERROR", "RATE_LIMITED" -> "电脑暂时无法提供候选包，请稍后重试。"
    else -> desktopFailureText(code, developerMode)
}

internal fun desktopFailureText(code: String, developerMode: Boolean): String {
    if (!developerMode) {
        when (code) {
            "DESKTOP_ADDRESS" -> return "请输入电脑上显示的完整连接地址。"
            "DESKTOP_FINGERPRINT" -> return "请输入电脑上显示的完整证书指纹。"
            "ACCOUNT_EXISTS" -> return "此电脑已有账号，请切换到登录。"
            "ACCOUNT_NOT_FOUND" -> return "电脑上还没有账号，请注册首个账号。"
            "ACCOUNT_INVALID" -> return "用户名或密码不正确。"
            "PAIRING_EXPIRED" -> return "配对已过期，请重新配对。"
            "AUTH_REQUIRED" -> return "电脑拒绝了本次连接，请重新配对。"
            "TLS_UNAVAILABLE" -> return "当前系统版本无法与电脑建立安全连接。"
            "DESKTOP_TLS" -> return "无法安全连接电脑，请核对电脑端显示的连接信息。"
            "DESKTOP_UNREACHABLE" -> return "无法连接电脑，请检查手机和电脑是否在同一局域网，以及电脑端接收服务是否已启动。"
            "MESSAGE_ID_CONFLICT", "MESSAGE_SEQUENCE_CONFLICT" -> return "此消息与电脑保存的记录冲突，请重新发送。"
            "SESSION_NOT_FOUND" -> return "电脑暂时没有这段对话的更新，请稍后刷新。"
            "STALE_EVENT", "SPEC_MISMATCH", "INVALID_STATE" -> return "内容已更新，请刷新对话后重新查看。"
            "EXPIRED_EVENT" -> return "本次确认或提问已过期，请刷新对话后再提交。"
            "DIALOGUE_PENDING" -> return "上一项操作尚未提交，请刷新对话后重试。"
            "MODEL_INVALID_OUTPUT", "MODEL_OUTPUT_TOO_LARGE" -> return "暂时无法整理出插件方案，请简化需求后重新发送。"
            "MODEL_AUTH_FAILED", "MODEL_CONFIG_INVALID" -> return "电脑端生成服务的设置有误，请检查后重新发送。"
            "MODEL_REQUEST_CONFLICT" -> return "本次请求与电脑端的对话记录冲突，请刷新对话后再发送。"
        }
    }
    return detailedDesktopFailureText(code)
}

private fun detailedDesktopFailureText(code: String) = when (code) {
    "NO_RETRYABLE_MESSAGES" -> "当前没有可重试的消息，请核对配对状态或稍后再试。"
    "CONVERSATION_STORAGE" -> "无法读取或保存会话或配对数据，请重试。"
    "DESKTOP_ADDRESS" -> "请输入 HTTPS 地址、局域网 IPv4 和端口。"
    "DESKTOP_FINGERPRINT" -> "请输入电脑显示的 64 位证书指纹。"
    "ACCOUNT_USERNAME" -> "用户名需为 3 至 32 位英文字母、数字或下划线。"
    "ACCOUNT_PASSWORD" -> "密码长度需为 8 至 128 个字符。"
    "ACCOUNT_EXISTS" -> "此电脑已有账号，请切换到登录。"
    "ACCOUNT_NOT_FOUND" -> "电脑上还没有账号，请注册首个账号。"
    "ACCOUNT_INVALID" -> "用户名或密码不正确。"
    "PAIRING_REJECTED" -> "电脑拒绝了配对申请。"
    "PAIRING_EXPIRED" -> "配对申请或凭据已过期。"
    "PAIRING_RATE_LIMITED" -> "配对请求过多，请一分钟后重试。"
    "PAIRING_REQUIRED" -> "配对码无效或需要重新配对。"
    "AUTH_REQUIRED" -> "电脑已拒绝配对凭据，请重新配对。"
    "DEVICE_REVOKED" -> "配对已撤销，请重新配对。"
    "SERVER_IDENTITY_MISMATCH" -> "电脑证书指纹不匹配，请在电脑上重新核对。"
    "TLS_UNAVAILABLE" -> "当前 Android 系统不支持所需的 TLS 1.3。"
    "DESKTOP_TLS" -> "无法建立 TLS 1.3 连接，请核对电脑服务和证书。"
    "DESKTOP_OFFLINE" -> "手机当前离线，联网后可重试。"
    "DESKTOP_UNREACHABLE" -> "无法连接电脑，请检查网络和接收服务。"
    "DESKTOP_TIMEOUT" -> "连接或等待电脑响应超时。"
    "DESKTOP_INTERRUPTED" -> "与电脑的连接中断，可重试原消息。"
    "DESKTOP_RESPONSE" -> "电脑响应无法核验。"
    "RETRY_WINDOW_EXPIRED" -> "已超过 24 小时重试期限。"
    "MESSAGE_ID_CONFLICT", "MESSAGE_SEQUENCE_CONFLICT" -> "电脑已保存同一消息 ID 或序号的其他内容。"
    "PAYLOAD_TOO_LARGE", "INVALID_REQUEST" -> "电脑拒绝了消息大小或格式。"
    "RATE_LIMITED" -> "发送过于频繁，请稍后重试。"
    "INTERNAL_ERROR" -> "电脑接收服务暂时无法保存消息。"
    "SESSION_NOT_FOUND" -> "电脑尚未提供此规格会话，请稍后刷新。"
    "STALE_EVENT", "SPEC_MISMATCH", "INVALID_STATE" -> "审阅内容或会话状态已变化，请刷新规格会话并重新审阅。"
    "EXPIRED_EVENT" -> "本次审阅或问题已过期，请刷新规格会话后再提交。"
    "DIALOGUE_PENDING" -> "上一项操作仍待提交，请刷新规格会话以重试。"
    "CURSOR_EXPIRED", "INVALID_CURSOR" -> "电脑会话记录与本机进度不一致。"
    "MODEL_USAGE_UNCERTAIN" -> "模型调用结果待核对。请在电脑核对用量后，手动发送新消息继续。"
    "MODEL_BUDGET_EXHAUSTED" -> "项目剩余模型预算不足。请在电脑核对用量和预算后，再发送新消息。"
    "MODEL_INPUT_TOO_LARGE" -> "需求超过模型输入上限，请缩短需求后发送新消息。"
    "MODEL_INVALID_OUTPUT" -> "模型返回的规格格式无效，请简化需求后发送新消息。"
    "MODEL_OUTPUT_TOO_LARGE" -> "模型返回的规格超过大小上限，请缩小需求范围后发送新消息。"
    "MODEL_TIMEOUT" -> "模型响应超时，本次可能已计费。可点击「重试请求」在这里继续，重试会使用项目剩余预算。"
    "MODEL_UNAVAILABLE" -> "模型服务暂时不可用，可能已计费。请在电脑核对用量和连接后决定是否发送新消息。"
    "MODEL_AUTH_FAILED", "MODEL_CONFIG_INVALID" -> "模型认证或配置失败，请在电脑核对模型和凭据后发送新消息。"
    "MODEL_RATE_LIMITED", "MODEL_BUSY" -> "模型当前繁忙，请稍后手动发送新消息。"
    "MODEL_ROUND_LIMIT" -> "本次会话已达模型轮数上限，请整理需求后发送新消息。"
    "MODEL_CANCELLED" -> "模型调用已中止。请在电脑核对用量后决定是否发送新消息。"
    "MODEL_REQUEST_CONFLICT" -> "模型请求或会话上下文冲突，请刷新规格会话后发送新消息。"
    "PROJECT_NAME" -> "请输入 1 至 64 个字符的项目名称。"
    "MESSAGE_BODY" -> "请输入消息，最多 12,000 个字符。"
    else -> "电脑拒绝了请求。"
}
