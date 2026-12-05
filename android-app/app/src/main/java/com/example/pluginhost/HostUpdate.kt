package com.example.pluginhost

import android.content.Context
import android.content.pm.PackageInfo
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.content.FileProvider
import androidx.core.content.pm.PackageInfoCompat
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import org.json.JSONException
import org.json.JSONObject
import java.io.File
import java.security.MessageDigest

internal const val HOST_UPDATE_SEGMENT = 512 * 1024
private const val MAX_HOST_APK = 64 * 1024 * 1024
private val hostVersion = Regex("(0|[1-9][0-9]{0,8})\\.(0|[1-9][0-9]{0,8})\\.(0|[1-9][0-9]{0,8})")

class HostUpdateFileProvider : FileProvider()

internal data class HostUpdate(
    val packageName: String,
    val versionName: String,
    val versionCode: Long,
    val sizeBytes: Int,
    val sha256: String,
) {
    fun isNewerThan(current: PackageInfo): Boolean = versionCode > PackageInfoCompat.getLongVersionCode(current)

    fun isNewerPatch(current: PackageInfo): Boolean {
        val installed = hostVersion.matchEntire(current.versionName.orEmpty()) ?: return false
        val offered = hostVersion.matchEntire(versionName) ?: return false
        return packageName == current.packageName && isNewerThan(current) &&
            installed.groupValues.subList(1, 3) == offered.groupValues.subList(1, 3) &&
            offered.groupValues[3].toInt() > installed.groupValues[3].toInt()
    }

    companion object {
        fun parse(json: String): HostUpdate? {
            try {
                val response = JSONObject(json)
                if (response.length() != 1 || !response.has("update")) invalidUpdate()
                if (response.isNull("update")) return null
                val update = response.getJSONObject("update")
                val packageName = update.get("packageName") as? String ?: invalidUpdate()
                val versionName = update.get("versionName") as? String ?: invalidUpdate()
                val code = update.get("versionCode") as? Int ?: invalidUpdate()
                val size = update.get("sizeBytes") as? Int ?: invalidUpdate()
                val digest = update.get("sha256") as? String ?: invalidUpdate()
                if (update.length() != 5 || !hostVersion.matches(versionName) ||
                    code !in 1..2_100_000_000 || size !in 1..MAX_HOST_APK || !digest.matches(Regex("[a-f0-9]{64}"))
                ) invalidUpdate()
                return HostUpdate(packageName, versionName, code.toLong(), size, digest)
            } catch (_: JSONException) {
                invalidUpdate()
            }
        }

        private fun invalidUpdate(): Nothing = throw DesktopFailure("DESKTOP_RESPONSE")
    }
}

internal class HostUpdater(private val context: Context) {
    private val client = DesktopMessageClient()
    private val pairings = DesktopPairingStore(context)
    private val packages = context.packageManager
    private val signingFlag = if (Build.VERSION.SDK_INT >= 28) PackageManager.GET_SIGNING_CERTIFICATES
        else @Suppress("DEPRECATION") PackageManager.GET_SIGNATURES
    val cache = File(context.cacheDir, "host-updates")

    @Suppress("DEPRECATION")
    val installed: PackageInfo get() = packages.getPackageInfo(context.packageName, signingFlag)

    fun check(): HostUpdate? = client.hostUpdate(activePairing())

    @Suppress("DEPRECATION")
    suspend fun download(update: HostUpdate, destination: File, reportProgress: (Int) -> Unit) {
        val current = installed
        val pairing = activePairing()
        if (!update.isNewerPatch(current) || client.hostUpdate(pairing) != update) changed()
        val digest = MessageDigest.getInstance("SHA-256")
        cache.mkdirs()
        cache.listFiles()?.filter { System.currentTimeMillis() - it.lastModified() > 86_400_000 }?.forEach { it.delete() }
        destination.outputStream().use { output ->
            var offset = 0
            while (offset < update.sizeBytes) {
                currentCoroutineContext().ensureActive()
                val segment = client.hostUpdateSegment(pairing, update, offset)
                output.write(segment)
                digest.update(segment)
                offset += segment.size
                reportProgress((offset * 100L / update.sizeBytes).toInt())
            }
        }
        if (digest.digest().joinToString("") { "%02x".format(it) } != update.sha256) {
            throw DesktopFailure("HOST_UPDATE_HASH")
        }
        val archive = packages.getPackageArchiveInfo(destination.absolutePath, signingFlag)
            ?: throw DesktopFailure("HOST_UPDATE_APK")
        if (archive.packageName != update.packageName ||
            archive.versionName != update.versionName || PackageInfoCompat.getLongVersionCode(archive) != update.versionCode ||
            (Build.VERSION.SDK_INT >= 24 && (archive.applicationInfo?.minSdkVersion ?: Int.MAX_VALUE) > Build.VERSION.SDK_INT)
        ) throw DesktopFailure("HOST_UPDATE_APK")
        val installedSigners = signers(current)
        if (installedSigners.isEmpty() || signers(archive) != installedSigners) {
            throw DesktopFailure("HOST_UPDATE_SIGNER")
        }
        val latestPairing = activePairing()
        if (pairing.link != latestPairing.link || pairing.credential?.id != latestPairing.credential?.id ||
            client.hostUpdate(latestPairing) != update
        ) changed()
    }

    @Suppress("DEPRECATION")
    private fun signers(info: PackageInfo) =
        (if (Build.VERSION.SDK_INT >= 28) info.signingInfo?.apkContentsSigners else info.signatures)
            ?.toSet().orEmpty()

    private fun activePairing(): DesktopPairing {
        val pairing = runCatching { pairings.read() }.getOrElse { throw DesktopFailure("CONVERSATION_STORAGE") }
        return pairing?.takeIf { it.credential != null && it.link.blockedReason == null }
            ?: throw DesktopFailure("PAIRING_REQUIRED")
    }

    private fun changed(): Nothing = throw DesktopFailure("HOST_UPDATE_CHANGED")
}
