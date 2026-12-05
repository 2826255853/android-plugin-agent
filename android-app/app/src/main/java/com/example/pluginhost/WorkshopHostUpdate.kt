package com.example.pluginhost

import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import androidx.core.content.FileProvider
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File
import java.io.IOException
import java.util.UUID

@Composable
internal fun WorkshopHostUpdate(onDismiss: () -> Unit) {
    val context = LocalContext.current
    val updater = remember(context) { HostUpdater(context) }
    val installed = remember(updater) { updater.installed }
    val scope = rememberCoroutineScope()
    var update by remember { mutableStateOf<HostUpdate?>(null) }
    var status by rememberSaveable { mutableStateOf("") }
    var busy by remember { mutableStateOf(false) }
    var stagedName by rememberSaveable { mutableStateOf<String?>(null) }
    val installer = rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        stagedName?.let { File(updater.cache, it).delete() }
        stagedName = null
        status = if (result.resultCode == Activity.RESULT_OK) "安装已完成，请重新打开应用。"
            else "安装未完成，可重新检查或重试。"
    }

    fun check() {
        busy = true
        update = null
        status = "正在从配对电脑检查更新…"
        scope.launch {
            try {
                val offered = withContext(Dispatchers.IO) { updater.check() }
                update = offered?.takeIf { it.isNewerPatch(installed) }
                status = when {
                    update != null -> "可更新到 ${update?.versionName}。Android 将提示确认安装，安装时应用会关闭。"
                    offered == null || offered.packageName != installed.packageName ||
                        !offered.isNewerThan(installed) -> "暂无新补丁。"
                    else -> "电脑提供了其他版本线的 APK，请按常规发布流程安装。"
                }
            } catch (error: DesktopFailure) {
                status = hostUpdateError(error.code)
            } finally {
                busy = false
            }
        }
    }

    @Suppress("DEPRECATION")
    fun downloadAndInstall(offered: HostUpdate) {
        if (Build.VERSION.SDK_INT >= 26 && !context.packageManager.canRequestPackageInstalls()) {
            status = "请在系统设置中允许从此应用安装，返回后再点击「下载并安装」。"
            try {
                context.startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${context.packageName}")))
            } catch (_: ActivityNotFoundException) {
                status = "系统安装权限页面不可用，请检查系统安装限制。"
            }
            return
        }
        busy = true
        status = "正在下载 0%"
        val file = File(updater.cache, "${UUID.randomUUID()}.apk")
        scope.launch {
            try {
                withContext(Dispatchers.IO) {
                    updater.download(offered, file) { percent -> status = "正在下载 $percent%" }
                }
                val uri = FileProvider.getUriForFile(context, "${context.packageName}.host-update", file)
                val intent = Intent(Intent.ACTION_INSTALL_PACKAGE, uri)
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                    .putExtra(Intent.EXTRA_RETURN_RESULT, true)
                stagedName = file.name
                installer.launch(intent)
                status = "请在系统安装界面确认。"
            } catch (error: DesktopFailure) {
                if (error.code == "HOST_UPDATE_CHANGED") update = null
                status = hostUpdateError(error.code)
            } catch (_: IOException) {
                status = "无法保存 APK，请检查可用空间后重试。"
            } catch (_: ActivityNotFoundException) {
                stagedName = null
                status = "系统安装器不可用。"
            } catch (_: SecurityException) {
                stagedName = null
                status = "系统拒绝安装请求，请检查安装权限。"
            } finally {
                if (stagedName != file.name) file.delete()
                busy = false
            }
        }
    }

    LaunchedEffect(Unit) { if (stagedName == null) check() }
    AlertDialog(
        onDismissRequest = { if (!busy && stagedName == null) onDismiss() },
        title = { Text("应用更新") },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text("当前版本 ${installed.versionName}")
                Text(status)
            }
        },
        confirmButton = {
            val offered = update
            TextButton(enabled = !busy && stagedName == null, onClick = {
                if (!busy && stagedName == null) {
                    if (offered == null) check() else downloadAndInstall(offered)
                }
            }) { Text(if (offered == null) "检查更新" else "下载并安装") }
        },
        dismissButton = {
            TextButton(enabled = !busy && stagedName == null, onClick = onDismiss) { Text("关闭") }
        },
    )
}

private fun hostUpdateError(code: String) = when (code) {
    "PAIRING_REQUIRED" -> "请先连接电脑并完成配对。"
    "HOST_UPDATE_CHANGED" -> "电脑上的更新包已变更，请重新检查。"
    "HOST_UPDATE_HASH" -> "下载内容的 SHA-256 校验失败，请重新下载。"
    "HOST_UPDATE_APK" -> "APK 的包名、版本或 Android 兼容性校验失败。"
    "HOST_UPDATE_SIGNER" -> "APK 的签名与已安装应用不一致。"
    "DESKTOP_INTERRUPTED" -> "下载连接中断，可重试。"
    else -> desktopFailureText(code, developerMode = false)
}
