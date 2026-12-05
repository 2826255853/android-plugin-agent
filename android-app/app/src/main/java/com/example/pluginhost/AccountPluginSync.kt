package com.example.pluginhost

import android.annotation.SuppressLint
import android.content.Context
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import org.json.JSONObject
import java.io.File
import java.io.IOException
import kotlin.coroutines.coroutineContext

internal const val PLUGIN_SYNC_PATH = "/v1/plugin-sync"
private val SHA256 = Regex("[a-f0-9]{64}")

internal data class SyncedPlugin(
    val id: String,
    val revision: Long,
    val version: String?,
    val manifestSha256: String?,
    val packageSha256: String?,
    val sizeBytes: Int,
) {
    companion object {
        fun parse(value: JSONObject): SyncedPlugin {
            val id = value.getString("id")
            val revision = value.getLong("revision")
            require(LocalPluginStore.isPluginId(id) && revision in 1..999_999_999_999_999_999L)
            if (value.isNull("version")) {
                require(value.isNull("manifestSha256") && value.isNull("packageSha256") && value.isNull("sizeBytes"))
                return SyncedPlugin(id, revision, null, null, null, 0)
            }
            val version = value.getString("version")
            require(version.length <= 128)
            LocalPluginStore.stableVersion(version)
            val manifest = value.getString("manifestSha256")
            val archive = value.getString("packageSha256")
            val size = value.getInt("sizeBytes")
            require(SHA256.matches(manifest) && SHA256.matches(archive) && size.toLong() in 1..LocalPluginStore.MAX_SYNC_BYTES)
            return SyncedPlugin(id, revision, version, manifest, archive, size)
        }
    }
}

/** Reconciles installed resources with a single receiver account while the host is in the foreground. */
@SuppressLint("ApplySharedPref") // Persist a change before sending it so an interrupted response can be reconciled.
internal class AccountPluginSync(context: Context, private val plugins: LocalPluginStore) {
    private val prefs = context.getSharedPreferences("account_plugin_sync", Context.MODE_PRIVATE)
    private val cache = context.cacheDir
    private val pairingStore = DesktopPairingStore(context)
    private val client = DesktopMessageClient()

    private companion object {
        val reconciliation = Mutex()
    }

    private data class Checkpoint(val revision: Long, val manifest: String?) {
        fun encode() = "$revision:${manifest.orEmpty()}"
    }

    private fun read(key: String): Checkpoint? = prefs.getString(key, null)?.let {
        Checkpoint(it.substringBefore(':').toLong(), it.substringAfter(':').ifEmpty { null })
    }

    suspend fun reconcile(apply: suspend (String, () -> Unit) -> Boolean): String = reconciliation.withLock {
        try {
            val pairing = pairingStore.read()
            if (pairing?.credential == null) return@withLock "登录电脑账号后自动同步插件"
            reconcile(pairing, apply)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (failure: DesktopFailure) {
            when (failure.code) {
                "PLUGIN_SYNC_UNAVAILABLE" -> "电脑接收服务需要更新才能同步插件"
                "PAIRING_REQUIRED", "PAIRING_EXPIRED", "AUTH_REQUIRED", "DEVICE_REVOKED" -> "请重新登录电脑账号以同步插件"
                else -> "插件同步暂不可用，将自动重试"
            }
        } catch (_: Exception) {
            "插件同步暂不可用，将自动重试"
        }
    }

    private suspend fun reconcile(pairing: DesktopPairing, apply: suspend (String, () -> Unit) -> Boolean): String {
        val catalog = client.pluginCatalog(pairing)
        val account = catalog.getString("accountId")
        require(SHA256.matches(account))
        val entries = catalog.getJSONArray("plugins")
        require(entries.length() <= 256)
        val remote = (0 until entries.length()).map { SyncedPlugin.parse(entries.getJSONObject(it)) }.associateBy { it.id }
        require(remote.size == entries.length())
        ensurePairing(pairing)
        val local = plugins.syncInventory().associateBy { it.id }
        var issues = 0
        var retry = false
        for (id in (local.keys + remote.keys).sorted()) {
            coroutineContext.ensureActive()
            val owner = prefs.getString("owner:$id", null)
            if (owner != null && owner != account) {
                if (remote[id]?.version != null || local[id] != null) issues++
                continue
            }
            try {
                if (!reconcilePlugin(pairing, account, id, local[id], remote[id], apply)) retry = true
            } catch (failure: LocalPluginStore.ImportFailure) {
                if (failure.code == "INSTALLATION_CHANGED") retry = true else issues++
            } catch (failure: DesktopFailure) {
                when (failure.code) {
                    "PLUGIN_SYNC_CONFLICT" -> retry = true
                    "PLUGIN_SYNC_LIMIT", "PLUGIN_SYNC_PACKAGE_INVALID" -> issues++
                    else -> throw failure
                }
            }
        }
        return when {
            issues > 0 -> "${issues} 个插件暂无法同步，将自动重试"
            retry -> "插件同步待完成"
            else -> "插件已同步"
        }
    }

    private suspend fun reconcilePlugin(
        pairing: DesktopPairing,
        account: String,
        id: String,
        local: LocalPluginStore.Installed?,
        remote: SyncedPlugin?,
        apply: suspend (String, () -> Unit) -> Boolean,
    ): Boolean {
        val key = "$account:$id"
        val pendingKey = "pending:$key"
        val hash = local?.manifestSha256
        val pending = read(pendingKey)
        if (pending != null && remote != null && remote.revision > pending.revision &&
            pending.manifest == remote.manifestSha256
        ) {
            checkpoint(account, remote)
        }
        if (remote != null && hash == remote.manifestSha256) {
            checkpoint(account, remote)
            return true
        }
        val previous = read(key)
        val action = when {
            local == null && previous?.manifest != null && previous.revision == remote?.revision -> "remove"
            local == null || previous?.manifest == hash -> null
            remote == null -> "install"
            remote.version == null && previous?.revision == remote.revision -> "install"
            remote.version == null -> null
            LocalPluginStore.compareVersions(local.version, remote.version) > 0 -> "install"
            LocalPluginStore.compareVersions(local.version, remote.version) < 0 && previous?.revision == remote.revision -> "rollback"
            else -> null
        }
        if (action != null) {
            val archive = local?.let(plugins::syncArchive) ?: ByteArray(0)
            val revision = remote?.revision ?: 0
            ensurePairing(pairing)
            val editor = prefs.edit().putString(pendingKey, Checkpoint(revision, hash).encode())
            if (local != null) editor.putString("owner:$id", account)
            persist(editor)
            val result = SyncedPlugin.parse(client.changeSyncedPlugin(pairing, id, revision, action, archive))
            require(result.id == id && result.version == local?.version &&
                result.manifestSha256 == hash && result.revision >= revision)
            checkpoint(account, result)
            return true
        }
        if (remote == null) return true
        if (remote.version == null) {
            return apply(id) {
                ensurePairing(pairing)
                plugins.removeSynced(checkNotNull(local))
                checkpoint(account, remote)
            }
        }
        return apply(id) {
            ensurePairing(pairing)
            val archive = client.downloadSyncedPlugin(pairing, remote)
            ensurePairing(pairing)
            val file = File.createTempFile("synced-plugin-", ".zip", cache)
            try {
                file.writeBytes(archive)
                persist(prefs.edit().putString("owner:$id", account))
                plugins.installSynced(file, remote, hash)
                checkpoint(account, remote)
            } finally {
                file.delete()
            }
        }
    }

    private fun checkpoint(account: String, remote: SyncedPlugin) {
        val key = "$account:${remote.id}"
        val current = Checkpoint(remote.revision, remote.manifestSha256)
        if (read(key) == current && !prefs.contains("pending:$key")) return
        val editor = prefs.edit().putString(key, current.encode()).remove("pending:$key")
        if (remote.version != null) editor.putString("owner:${remote.id}", account)
        persist(editor)
    }

    private fun ensurePairing(pairing: DesktopPairing) {
        val current = pairingStore.read()
        if (current?.credential?.id != pairing.credential?.id) throw DesktopFailure("PAIRING_REQUIRED")
    }

    private fun persist(editor: android.content.SharedPreferences.Editor) {
        if (!editor.commit()) throw IOException("Could not persist plugin sync state")
    }
}
