package com.example.pluginhost

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import android.text.InputFilter
import android.text.InputType
import android.text.method.PasswordTransformationMethod
import android.view.View
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.widget.EditText
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.PickVisualMediaRequest
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

@Composable
internal fun DesktopCandidatePanel(
    session: DesktopConversationSession,
    canConnect: Boolean,
    initialReviewKey: String?,
    onDismiss: () -> Unit,
) {
    val developerMode = LocalDeveloperMode.current
    val maxHeight = (LocalConfiguration.current.screenHeightDp * 0.60f).dp
    val listState = rememberLazyListState()
    var reviewKey by rememberSaveable { mutableStateOf(initialReviewKey) }
    var resultKey by rememberSaveable { mutableStateOf<String?>(null) }
    val firstPending = session.candidates.firstOrNull { it.pending }?.key
    LaunchedEffect(firstPending) { if (firstPending != null) listState.scrollToItem(0) }
    val project = session.project
    val result = session.candidates.firstOrNull { it.key == resultKey && it.hasImportResult }
    if (result != null) {
        DesktopCandidateResult(result, maxHeight) { resultKey = null }
        return
    }
    val review = session.candidates.firstOrNull { it.key == reviewKey && it.state == "verified" }
    if (project != null && review != null) {
        val endpoint = session.link?.endpoint?.takeIf { it.fingerprint == review.fingerprint }
        DesktopCandidateReview(project, review, endpoint?.address, maxHeight,
            session.candidateNotice?.let { candidateFailureText(it, developerMode) },
            importing = session.importingCandidate == review.key, canImport = canConnect && !session.busy,
            onImport = { session.importCandidate(review) },
            onReturn = { reviewKey = null }, onCancel = {
                reviewKey = null
                session.cancelCandidate(review)
            })
        return
    }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(if (developerMode) "项目候选包" else "项目插件包") },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                session.candidateNotice?.let { Text(candidateFailureText(it, developerMode), color = MaterialTheme.colorScheme.error) }
                if (!canConnect) Text("请连接此项目关联的电脑。")
                if (session.candidates.isEmpty()) Text(if (session.busy) "正在加载插件包…" else "此项目暂无插件包。")
                LazyColumn(Modifier.heightIn(max = maxHeight), state = listState,
                    verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    items(session.candidates, key = { it.key }) { item ->
                        val endpoint = session.link?.endpoint?.takeIf { it.fingerprint == item.fingerprint }
                        Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                            Text("${item.receipt.getString("pluginName")} · ${item.receipt.getString("pluginVersion")}",
                                style = MaterialTheme.typography.titleMedium)
                            endpoint?.let { Text("来源电脑 ${it.address}", style = MaterialTheme.typography.bodySmall) }
                            if (developerMode) {
                                Text("证书指纹 ${item.fingerprint}", style = MaterialTheme.typography.bodySmall)
                            }
                            val status = when (item.state) {
                                "transferred" -> "已收齐，待校验"
                                "verified" -> "已校验，待确认"
                                "imported" -> "安装成功"
                                "rejected" -> if (item.hasImportResult) "安装失败" else "校验未通过"
                                "cancelled" -> "已取消"
                                "expired" -> "已过期"
                                "revoked" -> "已撤销"
                                else -> when {
                                    item.key == session.downloadingCandidate -> "正在下载"
                                    item.state == "interrupted" || item.requestId != null || item.offset > 0 -> "可续传"
                                    else -> "待下载"
                                }
                            }
                            Text(status)
                            if (item.hasImportResult) {
                                item.importError?.let { Text(pluginImportError(it, developerMode), color = MaterialTheme.colorScheme.error) }
                                TextButton(onClick = { resultKey = item.key }) { Text("查看安装结果") }
                            } else {
                                item.rejectionReason?.let { reason ->
                                    Text(candidateRejectionText(reason, developerMode), color = MaterialTheme.colorScheme.error)
                                }
                            }
                            if (item.pending) {
                                if (developerMode) {
                                    Text("已暂存 ${item.offset} / ${item.size} 字节", style = MaterialTheme.typography.bodySmall)
                                } else if (item.state in setOf("offered", "interrupted", "downloading") &&
                                    (item.offset > 0 || item.key == session.downloadingCandidate)
                                ) {
                                    Text("下载进度 ${item.offset * 100 / item.size}%", style = MaterialTheme.typography.bodySmall)
                                }
                                when (item.state) {
                                    "transferred" -> Button(enabled = !session.busy, onClick = {
                                        reviewKey = item.key
                                        session.verifyCandidate(item)
                                    }) { Text(if (developerMode) "校验并审阅" else "检查并查看") }
                                    "verified" -> Button(onClick = { reviewKey = item.key }) {
                                        Text(if (developerMode) "审阅候选包" else "查看插件包")
                                    }
                                }
                                if (item.state != "verified") {
                                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                        if (item.downloadable) {
                                            Button(enabled = canConnect && !session.busy,
                                                onClick = { session.downloadCandidate(item) }) {
                                                Text(if (status == "可续传") "继续下载" else "下载")
                                            }
                                        }
                                        TextButton(onClick = { session.cancelCandidate(item) }) { Text("取消下载") }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        confirmButton = {
            TextButton(enabled = canConnect && !session.busy, onClick = session::refreshCandidates) {
                Text(if (developerMode) "刷新候选包" else "刷新列表")
            }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text("返回会话") } },
    )
}

@Composable
private fun DesktopCandidateReview(
    project: DesktopProject,
    item: DesktopCandidate,
    sourceAddress: String?,
    maxHeight: Dp,
    notice: String?,
    importing: Boolean,
    canImport: Boolean,
    onImport: () -> Unit,
    onReturn: () -> Unit,
    onCancel: () -> Unit,
) {
    val developerMode = LocalDeveloperMode.current
    val capabilities = requireNotNull(item.capabilities)
    val receipt = item.receipt
    AlertDialog(
        onDismissRequest = { if (!importing) onReturn() },
        title = { Text(if (developerMode) "审阅候选包" else "查看插件包") },
        text = {
            Column(
                Modifier.heightIn(max = maxHeight).verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                Text("项目 ${project.name}")
                sourceAddress?.let { Text("来源电脑 $it") }
                if (developerMode) Text("证书指纹 ${item.fingerprint}", style = MaterialTheme.typography.bodySmall)
                Text("${receipt.getString("pluginName")} · ${receipt.getString("pluginVersion")}",
                    style = MaterialTheme.typography.titleMedium)
                Text(if (developerMode) "包大小与 SHA-256 校验通过" else "插件包检查通过")
                if (developerMode) {
                    SelectionContainer {
                        Text(receipt.getString("packageSha256"), style = MaterialTheme.typography.bodySmall)
                    }
                }
                Text(if (developerMode) "清单所需能力" else "插件所需权限")
                if (capabilities.isEmpty()) Text("无")
                for (capability in capabilities) {
                    val label = capabilityLabel(capability)
                    Text(if (developerMode && label != capability) "$label ($capability)" else label)
                }
                notice?.let { Text(it, color = MaterialTheme.colorScheme.error) }
            }
        },
        confirmButton = {
            Button(enabled = canImport, onClick = onImport) { Text(if (importing) "正在导入…" else "导入") }
        },
        dismissButton = { TextButton(enabled = !importing, onClick = onCancel) { Text("取消导入") } },
    )
}

private val DesktopCandidate.hasImportResult: Boolean
    get() = state == "imported" || rejectionReason == "import_failed"

@Composable
private fun DesktopCandidateResult(item: DesktopCandidate, maxHeight: Dp, onDismiss: () -> Unit) {
    val developerMode = LocalDeveloperMode.current
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(if (item.state == "imported") "安装成功" else "安装失败") },
        text = {
            Column(
                Modifier.heightIn(max = maxHeight).verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                Text("${item.receipt.getString("pluginName")} · ${item.receipt.getString("pluginVersion")}")
                if (developerMode) {
                    SelectionContainer { Text("交付 ID ${item.id}") }
                    SelectionContainer { Text("包 SHA-256 ${item.deliveryInstall.packageSha256}") }
                }
                item.importError?.let { Text(pluginImportError(it, developerMode), color = MaterialTheme.colorScheme.error) }
                if (item.state == "imported") Text("可在「我的插件」中打开已安装的插件。")
            }
        },
        confirmButton = { TextButton(onClick = onDismiss) { Text(if (developerMode) "返回候选包" else "返回列表") } },
    )
}

private fun candidateRejectionText(reason: String, developerMode: Boolean) = when (reason) {
    "package_hash_mismatch" -> if (developerMode) "ZIP 大小或 SHA-256 与交付回执不一致。"
        else "下载的插件包与电脑提供的版本不一致，请重新下载。"
    "plugin_identity_mismatch" -> if (developerMode) "插件清单摘要、身份、版本或 API 范围与交付回执不一致。"
        else "插件信息与电脑提供的不一致。"
    "incompatible_host_api" -> if (developerMode) "插件要求的宿主 API 版本不兼容（当前 ${LocalPluginStore.HOST_API}）。"
        else "此插件与当前应用版本不兼容。"
    else -> if (developerMode) "ZIP 未通过宿主的插件包检查。" else "此插件包无法安装。"
}

private fun capabilityLabel(capability: String) = when (capability) {
    "data.read" -> "读取插件数据"
    "data.write" -> "写入插件数据"
    "ui.toast" -> "显示提示"
    else -> capability
}

@Composable
internal fun DesktopDialogueState(event: JSONObject, rejected: Boolean) {
    val developerMode = LocalDeveloperMode.current
    val type = event.getString("type")
    val state = when (type) {
        "desktop.status" -> when (event.getString("state")) {
            "queued" -> if (developerMode) "规格会话排队中" else "等待电脑处理"
            "running" -> if (developerMode) "规格会话处理中" else "电脑正在处理"
            "cancelled" -> when {
                rejected -> if (developerMode) "规格已拒绝" else "方案已拒绝"
                else -> if (developerMode) "规格会话已取消" else "已取消本轮对话"
            }
            "confirmed" -> if (developerMode) "规格已确认" else "方案已确认"
            else -> if (developerMode) "规格会话已连接" else "对话已连接"
        }
        "desktop.question" -> if (developerMode) "规格会话等待补充" else null
        "desktop.draft" -> if (developerMode) "规格草案已收到" else "已收到方案草稿"
        "desktop.review" -> if (developerMode) "规格等待审阅" else "方案待确认"
        else -> if (developerMode) "规格会话处理失败" else "处理失败"
    }
    state?.let { Text(it, style = MaterialTheme.typography.labelLarge) }
    when (type) {
        "desktop.status" -> if (developerMode && event.optString("state") == "confirmed") {
            Text("规格版本 ${event.getInt("specVersion")}")
            Text("审阅摘要 SHA-256 ${event.getString("specSha256")}", style = MaterialTheme.typography.bodySmall)
            Text("保存摘要 SHA-256 ${event.getString("savedSpecSha256")}", style = MaterialTheme.typography.bodySmall)
        }
        "desktop.question" -> Text(event.getString("question"))
        "desktop.draft", "desktop.review" -> {
            val draft = JSONObject(event.getString("specJson"))
            (draft.opt("title") as? String)?.let { Text(it, style = MaterialTheme.typography.titleMedium) }
            (draft.opt("goal") as? String)?.let { Text(it, style = MaterialTheme.typography.bodySmall) }
            if (type == "desktop.review") {
                Text(event.getString("summary"))
                UnsupportedItems(draft)
            }
        }
        "desktop.error" -> Text(desktopFailureText(event.getString("code"), developerMode), style = MaterialTheme.typography.bodySmall)
    }
}

@Composable
internal fun DesktopSpecReview(event: JSONObject, onDismiss: () -> Unit, onDecision: (String) -> Unit) {
    val developerMode = LocalDeveloperMode.current
    val draft = remember(event) { JSONObject(event.getString("specJson")) }
    val maxHeight = (LocalConfiguration.current.screenHeightDp * 0.68f).dp
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(if (developerMode) "审阅规格" else "确认插件方案") },
        text = {
            Column(
                Modifier.fillMaxWidth().heightIn(max = maxHeight).verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                SelectionContainer {
                    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                        Text(draft.getString("title"), style = MaterialTheme.typography.titleMedium)
                        Text(draft.getString("goal"))
                        if (developerMode) {
                            Text("规格版本 ${event.getInt("specVersion")}")
                            Text("审阅摘要 SHA-256 ${event.getString("specSha256")}")
                        }
                        Text("页面与用途", style = MaterialTheme.typography.labelLarge)
                        draft.getJSONArray("pages").let { pages ->
                            for (index in 0 until pages.length()) {
                                val page = pages.getJSONObject(index)
                                val name = page.getString("name")
                                val heading = if (developerMode) "$name · ${page.getString("id")}" else name
                                Text("$heading\n${page.getString("purpose")}")
                            }
                        }
                        Text(if (developerMode) "数据集合与字段" else "记录的信息", style = MaterialTheme.typography.labelLarge)
                        Text(if (draft.getBoolean("storesData")) "保存数据" else "不保存数据")
                        draft.getJSONArray("collections").let { collections ->
                            for (index in 0 until collections.length()) {
                                val collection = collections.getJSONObject(index)
                                Text(collection.getString("id"), style = MaterialTheme.typography.bodyMedium)
                                val fields = collection.getJSONArray("fields")
                                for (fieldIndex in 0 until fields.length()) {
                                    val field = fields.getJSONObject(fieldIndex)
                                    val limits = listOf("maxLength", "minimum", "maximum")
                                        .filter(field::has).joinToString("，") { key ->
                                            val label = if (developerMode) key else when (key) {
                                                "maxLength" -> "最多字符数"
                                                "minimum" -> "最小值"
                                                else -> "最大值"
                                            }
                                            "$label ${field.get(key)}"
                                        }
                                    val required = if (field.getBoolean("required")) "必填" else "选填"
                                    val type = field.getString("type")
                                    val label = if (developerMode) type else when (type) {
                                        "string" -> "文本"
                                        "integer" -> "整数"
                                        "number" -> "数字"
                                        "boolean" -> "是或否"
                                        else -> type
                                    }
                                    Text("${field.getString("id")} · $label · $required" +
                                        if (limits.isEmpty()) "" else " · $limits")
                                }
                            }
                        }
                        Text("操作流程", style = MaterialTheme.typography.labelLarge)
                        draft.getJSONArray("workflows").let { workflows ->
                            for (index in 0 until workflows.length()) {
                                val workflow = workflows.getJSONObject(index)
                                val trigger = workflow.getString("trigger")
                                Text(if (developerMode) "${workflow.getString("id")} · $trigger" else trigger)
                                val steps = workflow.getJSONArray("steps")
                                for (stepIndex in 0 until steps.length()) Text("${stepIndex + 1}. ${steps.getString(stepIndex)}")
                            }
                            if (workflows.length() == 0) Text(if (developerMode) "未声明操作流程" else "暂无操作步骤")
                        }
                        Text("权限及理由", style = MaterialTheme.typography.labelLarge)
                        draft.getJSONArray("permissions").let { permissions ->
                            for (index in 0 until permissions.length()) {
                                val permission = permissions.getJSONObject(index)
                                val capability = permission.getString("capability")
                                val label = if (developerMode) capability else capabilityLabel(capability)
                                Text("$label · ${permission.getString("justification")}")
                            }
                            if (permissions.length() == 0) Text(if (developerMode) "未请求宿主能力" else "无需额外权限")
                        }
                        UnsupportedItems(draft)
                        Text(if (developerMode) "验收条件" else "预期效果", style = MaterialTheme.typography.labelLarge)
                        draft.getJSONArray("acceptanceCriteria").let { criteria ->
                            for (index in 0 until criteria.length()) {
                                val criterion = criteria.getJSONObject(index)
                                val scenario = criterion.getString("scenario")
                                val heading = if (developerMode) "${criterion.getString("id")} · $scenario" else scenario
                                Text("$heading\n${criterion.getString("expected")}")
                            }
                        }
                    }
                }
                Text(if (developerMode) "确认后，电脑将保存此版规格。" else "确认后，电脑会保存这份方案。")
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Button(onClick = { onDecision("phone.confirm") }) { Text(if (developerMode) "确认此规格" else "确认方案") }
                    TextButton(onClick = { onDecision("phone.reject") }) { Text(if (developerMode) "拒绝此规格" else "拒绝方案") }
                }
            }
        },
        confirmButton = { TextButton(onClick = onDismiss) { Text("返回会话") } },
    )
}

@Composable
private fun UnsupportedItems(draft: JSONObject) {
    draft.optJSONArray("unsupportedItems")?.let { items ->
        for (index in 0 until items.length()) {
            val item = items.optJSONObject(index) ?: continue
            val request = item.opt("request") as? String ?: continue
            val reason = item.opt("reason") as? String ?: continue
            val alternative = item.opt("alternative") as? String ?: continue
            Text("不支持的请求 $request", style = MaterialTheme.typography.labelLarge)
            Text(reason, style = MaterialTheme.typography.bodySmall)
            Text("替代方案 $alternative", style = MaterialTheme.typography.bodySmall)
        }
    }
}

@Composable
internal fun DesktopPairingForm(session: DesktopConversationSession, modifier: Modifier = Modifier) {
    val developerMode = LocalDeveloperMode.current
    val context = LocalContext.current
    val endpoint = session.link?.endpoint
    var address by rememberSaveable(endpoint) { mutableStateOf(endpoint?.address.orEmpty()) }
    var fingerprint by rememberSaveable(endpoint) { mutableStateOf(endpoint?.fingerprint.orEmpty()) }
    val usernameInput = remember(context) { accountInput(context, "用户名", false) }
    val passwordInput = remember(context) { accountInput(context, "密码", true) }
    var register by rememberSaveable { mutableStateOf(false) }
    var scanFailed by rememberSaveable { mutableStateOf(false) }
    var cameraDenied by rememberSaveable { mutableStateOf(false) }
    var readingQrImage by remember { mutableStateOf(false) }
    val busy = session.busy || readingQrImage
    val scope = rememberCoroutineScope()
    val focus = LocalFocusManager.current
    val colors = MaterialTheme.colorScheme

    fun applyConnectionQr(contents: String?) {
        val scanned = contents?.let { DesktopEndpoint.fromConnectionQr(it) }
        scanFailed = scanned == null
        if (scanned != null) {
            address = scanned.address
            fingerprint = scanned.fingerprint
        }
    }

    val scanner = rememberLauncherForActivityResult(ScanContract()) { result ->
        result.contents?.let(::applyConnectionQr)
    }
    val imagePicker = rememberLauncherForActivityResult(ActivityResultContracts.PickVisualMedia()) { uri ->
        if (uri != null) {
            readingQrImage = true
            scope.launch {
                try {
                    val contents = withContext(Dispatchers.IO) { readConnectionQrImage(context.contentResolver, uri) }
                    applyConnectionQr(contents)
                } finally {
                    readingQrImage = false
                }
            }
        }
    }
    val requestCamera = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        cameraDenied = !granted
        if (granted) {
            scanner.launch(ScanOptions().setDesiredBarcodeFormats(ScanOptions.QR_CODE)
                .setPrompt("请对准电脑控制台上的连接二维码").setBeepEnabled(false))
        }
    }
    DisposableEffect(context) {
        val window = (context as? ComponentActivity)?.window
        val alreadySecure = window != null && window.attributes.flags and WindowManager.LayoutParams.FLAG_SECURE != 0
        if (!alreadySecure) window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        onDispose {
            usernameInput.text.clear()
            passwordInput.text.clear()
            if (!alreadySecure) window?.clearFlags(WindowManager.LayoutParams.FLAG_SECURE)
        }
    }
    Column(
        modifier = modifier.fillMaxWidth().verticalScroll(rememberScrollState()).padding(horizontal = 22.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        Text("电脑配对", style = MaterialTheme.typography.headlineSmall)
        Text(connectionText(session, developerMode))
        Text("可用相机或相册图片识别电脑控制台的连接二维码，也可手动填写连接信息。手机和电脑需接入同一局域网。")
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Button(enabled = !busy, onClick = {
                focus.clearFocus()
                scanFailed = false
                requestCamera.launch(Manifest.permission.CAMERA)
            }) { Text("扫描连接二维码") }
            OutlinedButton(enabled = !busy, onClick = {
                focus.clearFocus()
                scanFailed = false
                cameraDenied = false
                imagePicker.launch(PickVisualMediaRequest(ActivityResultContracts.PickVisualMedia.ImageOnly))
            }) { Text("从相册选择") }
        }
        if (readingQrImage) Text("正在识别图片中的二维码。")
        if (scanFailed) Text("未识别到有效的连接二维码，请使用电脑控制台显示的二维码。", color = colors.error)
        if (cameraDenied) Text("请在系统设置允许使用相机，也可从相册选择或手动填写连接信息。", color = colors.error)
        session.device?.let {
            val label = if (developerMode) "本机设备 ID" else "手机核对编号"
            SelectionContainer { Text("$label ${it.id}", style = MaterialTheme.typography.bodySmall) }
        }
        OutlinedTextField(
            value = address,
            onValueChange = { if (it.length <= 64) address = it },
            modifier = Modifier.fillMaxWidth(),
            label = { Text(if (developerMode) "电脑 HTTPS 地址" else "电脑连接地址") },
            singleLine = true,
            enabled = !busy,
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
        )
        if (session.link?.blockedReason == null && endpoint != null) {
            TextButton(enabled = !busy && address.isNotBlank(), onClick = {
                focus.clearFocus()
                session.updateAddress(address)
            }) {
                Text(if (address.trim() == endpoint.address) "检查连接" else "验证并更新电脑地址")
            }
        }
        OutlinedTextField(
            value = fingerprint,
            onValueChange = { if (it.length <= 128) fingerprint = it },
            modifier = Modifier.fillMaxWidth(),
            label = { Text(if (developerMode) "证书 SHA-256 指纹" else "电脑证书指纹") },
            maxLines = 3,
            enabled = !busy,
        )
        TextButton(enabled = !busy && address.isNotBlank() && fingerprint.isNotBlank(), onClick = {
            focus.clearFocus()
            session.testConnection(address, fingerprint)
        }) { Text("测试局域网连接") }
        val tested = session.testedEndpoint
        if (tested != null && tested.address == address.trim() && tested.fingerprint.equals(fingerprint.trim(), ignoreCase = true)) {
            Text("已连接到接收服务，电脑证书指纹匹配。", color = colors.primary)
        }
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            FilterChip(selected = !register, onClick = { register = false }, label = { Text("登录") })
            FilterChip(selected = register, onClick = { register = true }, label = { Text("注册首个账号") })
        }
        AndroidView(
            factory = { usernameInput },
            modifier = Modifier.fillMaxWidth(),
            update = {
                it.isEnabled = !session.busy
                it.setTextColor(colors.onSurface.toArgb())
                it.setHintTextColor(colors.onSurfaceVariant.toArgb())
            },
        )
        AndroidView(
            factory = { passwordInput },
            modifier = Modifier.fillMaxWidth(),
            update = {
                it.isEnabled = !session.busy
                it.setTextColor(colors.onSurface.toArgb())
                it.setHintTextColor(colors.onSurfaceVariant.toArgb())
            },
        )
        Button(enabled = !busy && session.device != null, onClick = {
            val username = usernameInput.text.toString()
            val password = passwordInput.text.toString()
            usernameInput.text.clear()
            passwordInput.text.clear()
            usernameInput.clearFocus()
            passwordInput.clearFocus()
            focus.clearFocus()
            session.pair(address, fingerprint, username, password, register)
        }) { Text(if (register) "注册并连接" else "登录并连接") }
        if (session.pairing) Text("正在验证账号并连接电脑。")
        session.notice?.let { Text(desktopFailureText(it, developerMode), color = MaterialTheme.colorScheme.error) }
    }
}

private fun accountInput(context: Context, label: String, password: Boolean) = EditText(context).apply {
    hint = label
    inputType = if (password) InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        else InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD
    filters = arrayOf(InputFilter.LengthFilter(if (password) 128 else 32))
    setSingleLine()
    if (password) transformationMethod = PasswordTransformationMethod.getInstance()
    isSaveEnabled = false
    isSaveFromParentEnabled = false
    isLongClickable = false
    if (Build.VERSION.SDK_INT >= 26) {
        importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO
        imeOptions = EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING
    }
}

private fun connectionText(session: DesktopConversationSession, developerMode: Boolean): String {
    val link = session.link ?: return "尚未配对"
    val status = link.blockedReason ?: session.connection
    return when (status) {
        "CONNECTED" -> "上次连接成功 · ${link.endpoint.address}"
        null -> "已配对，等待连接 · ${link.endpoint.address}"
        else -> desktopFailureText(status, developerMode)
    }
}
