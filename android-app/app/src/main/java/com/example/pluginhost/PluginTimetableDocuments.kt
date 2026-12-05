package com.example.pluginhost

import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.webkit.WebView
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import org.json.JSONTokener
import java.io.IOException

internal const val GDUT_TIMETABLE_CAPABILITY = "gdut.timetable"
private const val MAX_TIMETABLE_BYTES = 512 * 1024

@Composable
internal fun PluginTimetableDocuments(webView: WebView?, entryUrl: String) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var busy by remember { mutableStateOf(false) }
    var status by remember { mutableStateOf("") }
    var pendingCsv by remember { mutableStateOf<String?>(null) }
    val save = rememberLauncherForActivityResult(ActivityResultContracts.CreateDocument("text/csv")) { uri ->
        val csv = pendingCsv
        pendingCsv = null
        if (uri == null || csv == null) {
            busy = false
        } else scope.launch {
            val saved = withContext(Dispatchers.IO) {
                runCatching {
                    require(uri.scheme == "content")
                    context.contentResolver.openOutputStream(uri, "wt")?.use { output ->
                        output.write(("\uFEFF" + csv).toByteArray(Charsets.UTF_8))
                    } ?: throw IOException("Output unavailable")
                }.isSuccess
            }
            status = if (saved) "CSV 已保存。" else "保存失败，请重新选择保存位置。"
            busy = false
        }
    }
    val load = rememberLauncherForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) scope.launch {
            busy = true
            val document = withContext(Dispatchers.IO) {
                runCatching { readSelectedUtf8(context, uri, MAX_TIMETABLE_BYTES) }
            }.getOrNull()
            status = ""
            if (document == null) {
                status = "无法读取文件。请选择 512 KiB 以内的教务列表导出。"
            } else if (webView == null || !webView.isAttachedToWindow || webView.url != entryUrl) {
                status = "插件页面尚未就绪，请重新打开后再导入。"
            } else {
                val entry = JSONObject.quote(entryUrl)
                val payload = JSONObject.quote(document).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
                webView.evaluateJavascript(
                    "if (location.href === $entry) window.dispatchEvent(new CustomEvent('gdut-timetable-import', {detail:$payload}));",
                    null,
                )
            }
            busy = false
        }
    }
    Row(Modifier.padding(horizontal = 8.dp)) {
        TextButton(enabled = !busy, onClick = {
            try {
                context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse("https://jxfw.gdut.edu.cn/"))
                    .addCategory(Intent.CATEGORY_BROWSABLE))
            } catch (_: ActivityNotFoundException) {
                status = "请安装浏览器后打开广工教务。"
            }
        }) { Text("打开广工教务") }
        TextButton(enabled = !busy && webView != null, onClick = {
            load.launch(arrayOf("application/vnd.ms-excel", "application/octet-stream", "text/html"))
        }) { Text("导入课表") }
        TextButton(enabled = !busy && webView != null, onClick = {
            if (webView != null && webView.isAttachedToWindow && webView.url == entryUrl) {
                busy = true
                status = ""
                val entry = JSONObject.quote(entryUrl)
                webView.evaluateJavascript(
                    "location.href === $entry && typeof window.gdutTimetableCsv === 'function' ? window.gdutTimetableCsv() : null",
                ) { value ->
                    val csv = if (value != null && value.length <= 6 * MAX_TIMETABLE_BYTES) {
                        runCatching { JSONTokener(value).nextValue() as? String }.getOrNull()
                    } else null
                    if (webView.isAttachedToWindow && webView.url == entryUrl &&
                        !csv.isNullOrBlank() && csv.toByteArray(Charsets.UTF_8).size <= MAX_TIMETABLE_BYTES
                    ) {
                        pendingCsv = csv
                        save.launch("广工课表.csv")
                    } else {
                        status = "请先导入课表，并确认当前筛选有课程。"
                        busy = false
                    }
                }
            }
        }) { Text("导出 CSV") }
    }
    if (status.isNotEmpty()) {
        Text(status, Modifier.padding(horizontal = 12.dp), style = MaterialTheme.typography.bodySmall)
    }
}
