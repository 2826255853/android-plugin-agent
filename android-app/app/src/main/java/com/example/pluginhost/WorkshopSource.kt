package com.example.pluginhost

import android.content.Context
import android.net.Uri
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.material3.Button
import androidx.compose.material3.Checkbox
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.IOException
import java.util.UUID
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

private const val MAX_SOURCE_BYTES = 64 * 1024

internal fun readSelectedUtf8(context: Context, uri: Uri, limit: Int): String {
    require(uri.scheme == "content")
    val bytes = context.contentResolver.openInputStream(uri)?.use { input ->
        val output = ByteArrayOutputStream()
        val buffer = ByteArray(8192)
        while (true) {
            val count = input.read(buffer)
            if (count == -1) break
            require(output.size() + count <= limit)
            output.write(buffer, 0, count)
        }
        output.toByteArray()
    } ?: throw IOException("File unavailable")
    return Charsets.UTF_8.newDecoder().decode(java.nio.ByteBuffer.wrap(bytes)).toString().removePrefix("\uFEFF")
}

@Composable
internal fun WorkshopSource(
    store: LocalPluginStore,
    onBack: () -> Unit,
    onInstalled: (LocalPluginStore.Installed) -> Unit,
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var name by rememberSaveable { mutableStateOf("") }
    var source by rememberSaveable { mutableStateOf("") }
    var timetable by rememberSaveable { mutableStateOf(false) }
    var busy by remember { mutableStateOf(false) }
    var status by remember { mutableStateOf("") }
    val picker = rememberLauncherForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) scope.launch {
            busy = true
            val loaded = withContext(Dispatchers.IO) { runCatching { readSelectedUtf8(context, uri, MAX_SOURCE_BYTES) } }
            loaded.onSuccess {
                source = it
                if (name.isBlank()) {
                    name = Regex("<title>\\s*([^<]+)</title>", RegexOption.IGNORE_CASE)
                        .find(it)?.groupValues?.get(1)?.trim()?.take(64).orEmpty()
                }
                status = "已载入源码，可在下方编辑。"
            }.onFailure { status = "请选择 64 KiB 以内的 UTF-8 HTML 文件。" }
            busy = false
        }
    }
    Column(Modifier.fillMaxSize().background(MaterialTheme.colorScheme.background).safeDrawingPadding().imePadding()) {
        WorkshopTopBar("从空白创建", WorkshopGlyph.Back, "返回插件列表", onBack)
        Column(Modifier.weight(1f).padding(horizontal = 20.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            OutlinedTextField(
                value = name, onValueChange = { name = it.take(64) }, label = { Text("插件名称") },
                modifier = Modifier.fillMaxWidth(), singleLine = true, enabled = !busy,
            )
            TextButton(enabled = !busy, onClick = {
                picker.launch(arrayOf("text/html", "text/plain", "application/octet-stream"))
            }) { Text("从文件载入 HTML 源码") }
            OutlinedTextField(
                value = source, onValueChange = { if (it.length <= MAX_SOURCE_BYTES) source = it },
                label = { Text("HTML 源码") }, placeholder = { Text("输入自包含的 HTML、CSS 和 JavaScript") },
                textStyle = MaterialTheme.typography.bodySmall.copy(fontFamily = FontFamily.Monospace),
                modifier = Modifier.weight(1f).fillMaxWidth(), enabled = !busy,
            )
            androidx.compose.foundation.layout.Row(verticalAlignment = androidx.compose.ui.Alignment.CenterVertically) {
                Checkbox(checked = timetable, onCheckedChange = { timetable = it }, enabled = !busy)
                Text("使用广工教务入口和课表文件导入导出")
            }
            if (status.isNotEmpty()) Text(status, style = MaterialTheme.typography.bodySmall)
            Button(
                enabled = !busy && name.isNotBlank() && source.isNotBlank(),
                modifier = Modifier.fillMaxWidth(),
                onClick = {
                    val title = name.trim()
                    val html = source
                    val withTimetable = timetable
                    scope.launch {
                        busy = true
                        val result = withContext(Dispatchers.IO) {
                            runCatching { installSource(context, store, title, html, withTimetable) }
                        }
                        busy = false
                        result.onSuccess(onInstalled).onFailure {
                            status = when (it) {
                                is LocalPluginStore.ImportFailure -> "安装失败（${it.code}）"
                                else -> "安装失败，请检查插件名称和源码大小。"
                            }
                        }
                    }
                },
            ) { Text(if (busy) "处理中…" else "安装并打开") }
        }
    }
}

private fun installSource(
    context: Context,
    store: LocalPluginStore,
    name: String,
    source: String,
    timetable: Boolean,
): LocalPluginStore.Installed {
    val bytes = source.toByteArray(Charsets.UTF_8)
    require(bytes.size in 1..MAX_SOURCE_BYTES)
    val manifest = JSONObject()
        .put("manifestVersion", 1)
        .put("id", "org.local.plugin-${UUID.randomUUID()}")
        .put("name", name)
        .put("version", "1.0.0")
        .put("hostApi", JSONObject().put("min", "1.0.0").put("max", "1.0.0"))
        .put("entry", "index.html")
        .put("capabilities", JSONArray().apply { if (timetable) put(GDUT_TIMETABLE_CAPABILITY) })
        .put("dataModel", JSONObject().put("version", "1.0.0").put("collections", JSONArray()))
        .put("files", JSONArray().put(JSONObject().put("path", "index.html")
            .put("sha256", MessageProtocol.sha256Hex(bytes))))
    val zip = File.createTempFile("plugin-source-", ".zip", context.cacheDir)
    try {
        ZipOutputStream(zip.outputStream()).use { output ->
            for ((path, content) in listOf("manifest.json" to manifest.toString().toByteArray(Charsets.UTF_8), "index.html" to bytes)) {
                output.putNextEntry(ZipEntry(path))
                output.write(content)
                output.closeEntry()
            }
        }
        return store.installLocalSource(zip)
    } finally {
        zip.delete()
    }
}
