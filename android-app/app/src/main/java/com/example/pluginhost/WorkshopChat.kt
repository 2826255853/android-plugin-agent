package com.example.pluginhost

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.DrawerValue
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalDrawerSheet
import androidx.compose.material3.ModalNavigationDrawer
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.rememberDrawerState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.launch
import org.json.JSONObject
import org.json.JSONArray

@Composable
internal fun WorkshopChat(onOpenPlugins: () -> Unit, onDeveloperModeChange: (Boolean) -> Unit) {
    val session = rememberDesktopSession()
    val developerMode = LocalDeveloperMode.current
    var showPairing by rememberSaveable { mutableStateOf(false) }
    var showNewProject by rememberSaveable { mutableStateOf(false) }
    var showSettings by rememberSaveable { mutableStateOf(false) }
    var showHostUpdate by rememberSaveable { mutableStateOf(false) }
    var deleteProjectTarget by remember { mutableStateOf<DesktopProject?>(null) }
    var showModelPicker by rememberSaveable { mutableStateOf(false) }
    val context = LocalContext.current
    val modelPreferences = remember(context) { context.getSharedPreferences("workshop-model", android.content.Context.MODE_PRIVATE) }
    var modelProvider by rememberSaveable {
        mutableStateOf(modelPreferences.getString("provider", "") ?: "")
    }
    var draft by rememberSaveable { mutableStateOf("") }
    var draftTitle by rememberSaveable { mutableStateOf<String?>(null) }
    val drawer = rememberDrawerState(DrawerValue.Closed)
    val scope = rememberCoroutineScope()
    val focus = LocalFocusManager.current
    val project = session.project
    var threadDraft by rememberSaveable(project?.id) { mutableStateOf("") }
    var showCandidatesFor by rememberSaveable { mutableStateOf<String?>(null) }
    var reviewCandidateKey by rememberSaveable { mutableStateOf<String?>(null) }
    val discoveryLink = session.link?.takeIf { it.blockedReason == null }
    val lifecycle = LocalLifecycleOwner.current.lifecycle
    LaunchedEffect(session, lifecycle, discoveryLink) {
        if (discoveryLink != null) {
            lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
                session.pollCandidates(discoveryLink.endpoint.fingerprint)
            }
        }
    }
    val pending = session.pendingCandidates.entries.firstOrNull { it.key == project }
        ?: session.pendingCandidates.entries.firstOrNull()
    val interrupted = session.candidates.firstOrNull { it.resumable && it.key != session.downloadingCandidate }
    val candidateOffer = if (project != null && interrupted != null) project to interrupted
        else pending?.let { it.key to it.value }
    val colors = MaterialTheme.colorScheme
    val openPairing = {
        focus.clearFocus()
        showPairing = true
    }
    val goBack: () -> Unit = {
        when {
            drawer.isOpen -> scope.launch { drawer.close() }
            showPairing -> showPairing = false
            project != null -> session.closeProject()
        }
    }
    BackHandler(enabled = drawer.isOpen || showPairing || project != null, onBack = goBack)
    LaunchedEffect(session) { session.start() }
    ModalNavigationDrawer(
        drawerState = drawer,
        gesturesEnabled = !showPairing,
        drawerContent = {
            WorkshopHistory(
                session = session,
                onDismiss = { scope.launch { drawer.close() } },
                onNew = {
                    scope.launch { drawer.close() }
                    if (session.link == null) openPairing() else showNewProject = true
                },
                onPlugins = {
                    scope.launch {
                        drawer.close()
                        onOpenPlugins()
                    }
                },
                onSettings = {
                    showSettings = true
                    scope.launch { drawer.close() }
                },
                onProject = {
                    focus.clearFocus()
                    session.openProject(it)
                    scope.launch { drawer.close() }
                },
                onDeleteProject = { deleteProjectTarget = it },
            )
        },
    ) {
        Column(Modifier.fillMaxSize().background(colors.background).safeDrawingPadding().imePadding()) {
            WorkshopTopBar(
                title = when {
                    showPairing -> "连接设置"
                    project != null -> project.name
                    else -> "插件工坊"
                },
                icon = if (showPairing || project != null) WorkshopGlyph.Back else WorkshopGlyph.Menu,
                label = if (showPairing || project != null) "返回会话" else "打开会话菜单",
                onClick = {
                    if (showPairing || project != null) goBack() else {
                        focus.clearFocus()
                        scope.launch { drawer.open() }
                    }
                },
                action = {
                    if (!showPairing) {
                        if (project == null) ConnectionBadge(session, openPairing)
                        else TextButton(onClick = openPairing) { Text("连接设置") }
                    }
                },
            )
            if (!showPairing && candidateOffer != null &&
                (discoveryLink != null || interrupted != null)
            ) {
                val (offeredProject, candidate) = candidateOffer
                val resuming = interrupted?.key == candidate.key
                Surface(
                    modifier = Modifier.align(Alignment.CenterHorizontally).widthIn(max = 680.dp)
                        .fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp),
                    color = colors.primaryContainer,
                    contentColor = colors.onPrimaryContainer,
                    shape = RoundedCornerShape(16.dp),
                ) {
                    Row(
                        Modifier.padding(start = 14.dp, end = 4.dp, top = 4.dp, bottom = 4.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Column(Modifier.weight(1f)) {
                            Text(if (resuming) "插件包下载中断" else "有新插件可安装",
                                style = MaterialTheme.typography.titleSmall)
                            val pluginName = candidate.receipt.getString("pluginName")
                            Text(if (resuming) pluginName else "${offeredProject.name} · $pluginName",
                                style = MaterialTheme.typography.bodySmall, maxLines = 2, overflow = TextOverflow.Ellipsis)
                        }
                        TextButton(enabled = !session.busy && discoveryLink?.endpoint?.fingerprint == offeredProject.fingerprint, onClick = {
                            focus.clearFocus()
                            if (resuming) {
                                session.downloadCandidate(candidate)
                            } else {
                                session.reviewOfferedCandidate(offeredProject, candidate) {
                                    showCandidatesFor = offeredProject.id
                                    reviewCandidateKey = candidate.key
                                }
                            }
                        }) { Text(if (resuming) "继续下载" else "查看并安装") }
                    }
                }
            }
            Box(
                Modifier.fillMaxWidth().weight(1f),
                contentAlignment = Alignment.TopCenter,
            ) {
                when {
                    showPairing -> DesktopPairingForm(session, Modifier.widthIn(max = 600.dp))
                    project != null -> key(project.id) {
                        WorkshopThread(
                            session, project, threadDraft,
                            onBodyChange = { threadDraft = it },
                            onSubmitted = { if (threadDraft == it) threadDraft = "" },
                            onShowCandidates = {
                                showCandidatesFor = project.id
                                reviewCandidateKey = null
                            },
                        )
                    }
                    else -> Column(Modifier.widthIn(max = 680.dp).fillMaxSize()) {
                        Column(
                            Modifier.weight(1f).fillMaxWidth().verticalScroll(rememberScrollState())
                                .padding(start = 22.dp, end = 22.dp, top = 12.dp, bottom = 18.dp),
                        ) {
                            WorkshopWelcome(
                                onIdea = {
                                    draft = it.prompt
                                    draftTitle = it.title
                                },
                            )
                            connectionProblem(session, developerMode)?.let { WorkshopNotice(it) }
                            session.notice?.let { WorkshopNotice(desktopFailureText(it, developerMode)) }
                        }
                        WorkshopComposer(
                            body = draft,
                            modelLabel = modelLabel(modelProvider),
                            onChooseModel = { showModelPicker = true },
                            onBodyChange = {
                                draft = it
                                draftTitle = null
                            },
                            enabled = !session.busy,
                            onSend = {
                                focus.clearFocus()
                                if (session.link == null) {
                                    openPairing()
                                } else {
                                    val submitted = draft
                                    session.createProject(draftTitle ?: projectName(submitted), submitted, modelProvider.ifEmpty { null }) {
                                        if (draft == submitted) {
                                            draft = ""
                                            draftTitle = null
                                        }
                                    }
                                }
                            },
                        )
                    }
                }
            }
        }
    }
    if (!showPairing && project != null && showCandidatesFor == project.id) {
        key(project.id, reviewCandidateKey) {
            DesktopCandidatePanel(
                session, canConnect = discoveryLink?.endpoint?.fingerprint == project.fingerprint,
                initialReviewKey = reviewCandidateKey,
                onDismiss = {
                    showCandidatesFor = null
                    reviewCandidateKey = null
                },
            )
        }
    }
    if (showNewProject) {
        NewProjectDialog(session, onDismiss = { showNewProject = false })
    }
    deleteProjectTarget?.let { target ->
        AlertDialog(
            onDismissRequest = { if (!session.busy) deleteProjectTarget = null },
            title = { Text("删除这次对话？") },
            text = {
                Text("“${target.name}”及其手机消息、回复、候选包记录和暂存数据将被删除。电脑端已接收的记录和已安装插件会保留。")
            },
            confirmButton = {
                TextButton(enabled = !session.busy, onClick = {
                    session.deleteProject(target)
                    deleteProjectTarget = null
                }) { Text("删除") }
            },
            dismissButton = {
                TextButton(enabled = !session.busy, onClick = { deleteProjectTarget = null }) { Text("取消") }
            },
        )
    }
    if (showModelPicker) {
        AlertDialog(
            onDismissRequest = { showModelPicker = false },
            title = { Text("选择 AI 模型") },
            text = {
                Column {
                    Text(
                        "对话由配对电脑调用，需在电脑端配置模型凭据和预算。插件生成任务沿用电脑端生成配置。",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                    listOf("" to "跟随电脑设置", "openai" to "GPT-4o mini", "kakou" to "GPT-6.1-sol").forEach { (provider, label) ->
                        TextButton(onClick = {
                            modelProvider = provider
                            modelPreferences.edit().putString("provider", provider).apply()
                            showModelPicker = false
                        }, modifier = Modifier.fillMaxWidth()) { Text(if (modelProvider == provider) "✓  $label" else label) }
                    }
                }
            },
            confirmButton = { TextButton(onClick = { showModelPicker = false }) { Text("关闭") } },
        )
    }
    if (showSettings) {
        AlertDialog(
            onDismissRequest = { showSettings = false },
            title = { Text("设置") },
            text = {
                Column {
                    Row(
                        Modifier.fillMaxWidth()
                            .toggleable(developerMode, role = Role.Switch, onValueChange = onDeveloperModeChange)
                            .padding(vertical = 8.dp),
                        horizontalArrangement = Arrangement.spacedBy(12.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                            Text("开发者模式", style = MaterialTheme.typography.titleMedium)
                            Text("显示技术详情和调试入口。", color = colors.onSurfaceVariant)
                        }
                        Switch(checked = developerMode, onCheckedChange = null)
                    }
                    TextButton(onClick = {
                        showSettings = false
                        showHostUpdate = true
                    }) { Text("应用更新") }
                }
            },
            confirmButton = { TextButton(onClick = { showSettings = false }) { Text("完成") } },
        )
    }
    if (showHostUpdate) WorkshopHostUpdate { showHostUpdate = false }
}

@Composable
private fun rememberDesktopSession(): DesktopConversationSession {
    val context = LocalContext.current
    return remember(context) { DesktopConversationSession.forApp(context) }
}

private fun projectName(body: String): String {
    val firstLine = body.trim().lineSequence().first()
    val count = firstLine.codePointCount(0, firstLine.length)
    return if (count > 24) firstLine.substring(0, firstLine.offsetByCodePoints(0, 24)) + "…" else firstLine
}

private fun connectionProblem(session: DesktopConversationSession, developerMode: Boolean): String? {
    val link = session.link ?: return null
    val status = link.blockedReason ?: session.connection
    return status?.takeUnless { it == "CONNECTED" }?.let { desktopFailureText(it, developerMode) }
}

@Composable
private fun WorkshopHistory(
    session: DesktopConversationSession,
    onDismiss: () -> Unit,
    onNew: () -> Unit,
    onPlugins: () -> Unit,
    onSettings: () -> Unit,
    onProject: (DesktopProject) -> Unit,
    onDeleteProject: (DesktopProject) -> Unit,
) {
    val colors = MaterialTheme.colorScheme
    ModalDrawerSheet(
        modifier = Modifier.widthIn(max = 330.dp).fillMaxWidth(0.88f),
        drawerContainerColor = colors.background,
        windowInsets = WindowInsets(0, 0, 0, 0),
    ) {
        Column(Modifier.fillMaxSize().safeDrawingPadding().padding(horizontal = 18.dp, vertical = 12.dp)) {
            Row(
                Modifier.fillMaxWidth().padding(bottom = 18.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(12.dp),
            ) {
                WorkshopIconButton(WorkshopGlyph.Back, "关闭会话菜单", onDismiss)
                Text("插件工坊", style = MaterialTheme.typography.titleLarge)
            }
            Surface(
                onClick = onNew,
                enabled = !session.busy,
                modifier = Modifier.fillMaxWidth(),
                shape = RoundedCornerShape(16.dp),
                color = colors.primaryContainer,
                contentColor = colors.onPrimaryContainer,
            ) {
                DrawerLabel(WorkshopGlyph.Plus, "新建项目", colors.onPrimaryContainer)
            }
            Spacer(Modifier.height(8.dp))
            Surface(onClick = onPlugins, modifier = Modifier.fillMaxWidth(), shape = RoundedCornerShape(16.dp)) {
                DrawerLabel(WorkshopGlyph.Plugins, "我的插件", colors.onSurface)
            }
            HorizontalDivider(Modifier.padding(vertical = 22.dp), color = colors.outlineVariant)
            Text("会话历史", Modifier.padding(horizontal = 10.dp), style = MaterialTheme.typography.titleMedium)
            if (session.projects.isEmpty()) {
                Text(
                    "发送第一条需求后，会话会保存在这里。",
                    Modifier.padding(horizontal = 10.dp, vertical = 12.dp),
                    style = MaterialTheme.typography.bodyMedium,
                    color = colors.onSurfaceVariant,
                )
            }
            LazyColumn(Modifier.weight(1f), contentPadding = PaddingValues(top = 10.dp)) {
                items(session.projects, key = { it.id }) { item ->
                    val selected = item.id == session.project?.id
                    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                        Surface(
                            onClick = { onProject(item) },
                            enabled = !session.busy,
                            modifier = Modifier.weight(1f),
                            color = if (selected) colors.primaryContainer else Color.Transparent,
                            shape = RoundedCornerShape(12.dp),
                        ) {
                            Column(Modifier.padding(horizontal = 12.dp, vertical = 12.dp)) {
                                Text(item.name, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                if (item.fingerprint != session.link?.endpoint?.fingerprint) {
                                    Text("关联另一台电脑", style = MaterialTheme.typography.labelMedium, color = colors.onSurfaceVariant)
                                }
                            }
                        }
                        TextButton(enabled = !session.busy, onClick = { onDeleteProject(item) }) {
                            Text("删除", color = colors.error)
                        }
                    }
                }
            }
            TextButton(onClick = onSettings, modifier = Modifier.fillMaxWidth()) { Text("设置") }
        }
    }
}

@Composable
private fun DrawerLabel(icon: WorkshopGlyph, label: String, tint: Color) {
    Row(
        Modifier.padding(horizontal = 14.dp, vertical = 14.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        WorkshopIcon(icon, tint)
        Text(label, style = MaterialTheme.typography.titleMedium)
    }
}

@Composable
private fun ConnectionBadge(session: DesktopConversationSession, onClick: () -> Unit) {
    val colors = MaterialTheme.colorScheme
    val connected = session.link?.blockedReason == null && session.connection == "CONNECTED"
    val green = if (isSystemInDarkTheme()) Color(0xFF8CDEB5) else Color(0xFF217651)
    val label = when {
        connected -> "电脑已连接"
        session.link == null -> "连接电脑"
        else -> "连接设置"
    }
    Surface(
        onClick = onClick,
        shape = CircleShape,
        color = colors.surface,
        border = BorderStroke(1.dp, colors.outlineVariant),
    ) {
        Row(
            Modifier.heightIn(min = 48.dp).padding(horizontal = 12.dp, vertical = 8.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            if (connected) Box(Modifier.size(7.dp).background(green, CircleShape))
            else WorkshopIcon(WorkshopGlyph.Computer, colors.primary, Modifier.size(16.dp))
            Text(label, style = MaterialTheme.typography.labelMedium, color = if (connected) green else colors.onSurface)
        }
    }
}

@Composable
private fun NewProjectDialog(session: DesktopConversationSession, onDismiss: () -> Unit) {
    var name by rememberSaveable { mutableStateOf("") }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("新建项目") },
        text = {
            OutlinedTextField(
                value = name,
                onValueChange = { if (it.length <= 64) name = it },
                label = { Text("项目名称") },
                singleLine = true,
            )
        },
        confirmButton = {
            Button(enabled = name.isNotBlank() && !session.busy, onClick = {
                session.createProject(name, onSaved = onDismiss)
            }) { Text("创建") }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text("取消") } },
    )
}

private data class WorkshopIdea(
    val title: String,
    val description: String,
    val prompt: String,
    val glyph: WorkshopGlyph,
    val light: Color,
    val dark: Color,
)

private val WorkshopIdeas = listOf(
    WorkshopIdea(
        "随手记", "记下灵感、清单和临时笔记",
        "我想做一个随手记插件，可以新增、编辑和删除笔记，把内容保存在本机。",
        WorkshopGlyph.Notes, Color(0xFFEDE6FF), Color(0xFF3C2C61),
    ),
    WorkshopIdea(
        "习惯打卡", "记录每天完成的小目标",
        "我想做一个习惯打卡插件，可以添加习惯、记录每天的完成情况，并查看本周记录。",
        WorkshopGlyph.Check, Color(0xFFDFF4EC), Color(0xFF233F3C),
    ),
    WorkshopIdea(
        "日常记账", "分类记录支出，查看小计",
        "我想做一个日常记账插件，可以填写金额和分类，把支出保存在本机，并查看本月分类小计。",
        WorkshopGlyph.Wallet, Color(0xFFFBECDD), Color(0xFF443229),
    ),
)

@Composable
private fun WorkshopWelcome(onIdea: (WorkshopIdea) -> Unit) {
    val colors = MaterialTheme.colorScheme
    val dark = isSystemInDarkTheme()
    val shape = RoundedCornerShape(28.dp)
    val gradient = if (dark) listOf(Color(0xFF30234D), Color(0xFF322B62))
        else listOf(Color(0xFFF0E8FF), Color(0xFFE3DEFF))
    BoxWithConstraints(
        Modifier.fillMaxWidth().clip(shape).background(Brush.linearGradient(gradient)),
    ) {
        val showArt = maxWidth.value / LocalDensity.current.fontScale >= 300f
        if (showArt) {
            Image(
                painterResource(R.drawable.workshop_spark),
                contentDescription = null,
                modifier = Modifier.align(Alignment.CenterEnd).fillMaxWidth(0.44f).padding(end = 8.dp),
            )
        }
        Column(
            Modifier.fillMaxWidth(if (showArt) 0.66f else 1f)
                .padding(start = 20.dp, end = 16.dp, top = 29.dp, bottom = 28.dp),
            verticalArrangement = Arrangement.spacedBy(9.dp),
        ) {
            Column {
                Text(
                    "把想法做成",
                    fontSize = 31.sp,
                    lineHeight = 37.sp,
                    fontWeight = FontWeight.Bold,
                )
                Text(
                    "手机插件",
                    color = if (dark) Color(0xFFD0C0FF) else Color(0xFF5336CF),
                    fontSize = 34.sp,
                    lineHeight = 41.sp,
                    fontWeight = FontWeight.Bold,
                )
            }
            Text(
                "说说你想做什么，\n从一个想法开始。",
                style = MaterialTheme.typography.bodyMedium,
                color = if (dark) Color(0xFFE2D6FB) else Color(0xFF5F527B),
            )
        }
    }
    Text(
        "试试这些灵感",
        Modifier.padding(top = 25.dp, bottom = 11.dp),
        style = MaterialTheme.typography.titleMedium,
    )
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        WorkshopIdeas.forEach { idea ->
            Surface(
                onClick = { onIdea(idea) },
                modifier = Modifier.fillMaxWidth(),
                shape = RoundedCornerShape(18.dp),
                color = colors.surface,
                border = BorderStroke(1.dp, colors.outlineVariant),
            ) {
                Row(
                    Modifier.padding(horizontal = 12.dp, vertical = 10.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(12.dp),
                ) {
                    Box(
                        Modifier.size(42.dp).background(if (dark) idea.dark else idea.light, RoundedCornerShape(13.dp)),
                        contentAlignment = Alignment.Center,
                    ) {
                        WorkshopIcon(idea.glyph, colors.onSurface)
                    }
                    Column(Modifier.weight(1f)) {
                        Text(idea.title, style = MaterialTheme.typography.titleMedium)
                        Text(idea.description, style = MaterialTheme.typography.bodySmall, color = colors.onSurfaceVariant)
                    }
                    WorkshopIcon(WorkshopGlyph.ArrowRight, colors.primary, Modifier.size(18.dp))
                }
            }
        }
    }
}

@Composable
private fun WorkshopComposer(
    body: String,
    onBodyChange: (String) -> Unit,
    enabled: Boolean,
    onSend: () -> Unit,
    modelLabel: String? = null,
    onChooseModel: (() -> Unit)? = null,
) {
    val colors = MaterialTheme.colorScheme
    val style = MaterialTheme.typography.bodyLarge
    Surface(
        modifier = Modifier.fillMaxWidth().padding(start = 18.dp, end = 18.dp, top = 6.dp, bottom = 12.dp),
        shape = RoundedCornerShape(23.dp),
        color = colors.surface,
        border = BorderStroke(1.dp, colors.outlineVariant),
        shadowElevation = 1.dp,
    ) {
        Column(Modifier.padding(start = 12.dp, top = 6.dp, end = 8.dp, bottom = 8.dp)) {
            if (modelLabel != null && onChooseModel != null) {
                TextButton(onClick = onChooseModel) { Text("✦  $modelLabel  ▾") }
            }
            Row(
                Modifier.padding(start = 4.dp, top = 2.dp),
                verticalAlignment = Alignment.Bottom,
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                BasicTextField(
                    value = body,
                    onValueChange = {
                        if (it.codePointCount(0, it.length) <= MessageProtocol.MAX_BODY_CHARS) onBodyChange(it)
                    },
                    modifier = Modifier.weight(1f).padding(vertical = 13.dp).semantics {
                        contentDescription = "输入插件需求"
                    },
                    textStyle = style.copy(color = colors.onSurface),
                    cursorBrush = SolidColor(colors.primary),
                    maxLines = 4,
                    keyboardOptions = KeyboardOptions(capitalization = KeyboardCapitalization.Sentences),
                    decorationBox = { textField ->
                        Box {
                            if (body.isEmpty()) Text("描述你想做的插件…", style = style, color = colors.onSurfaceVariant)
                            textField()
                        }
                    },
                )
                WorkshopIconButton(WorkshopGlyph.Send, "发送", onSend, enabled = enabled && body.isNotBlank(), filled = true)
            }
        }
    }
}

private fun modelLabel(provider: String): String = when (provider) {
    "openai" -> "GPT-4o mini"
    "kakou" -> "GPT-6.1-sol"
    else -> "跟随电脑设置"
}

@Composable
private fun WorkshopThread(
    session: DesktopConversationSession,
    project: DesktopProject,
    body: String,
    onBodyChange: (String) -> Unit,
    onSubmitted: (String) -> Unit,
    onShowCandidates: () -> Unit,
) {
    val focus = LocalFocusManager.current
    val developerMode = LocalDeveloperMode.current
    val messages = session.messages
    val scroll = rememberLazyListState()
    val newest = messages.lastOrNull()?.id
    LaunchedEffect(newest) { if (newest != null) scroll.scrollToItem(0) }
    val projectLink = session.link?.takeIf { it.endpoint.fingerprint == project.fingerprint }
    val canConnect = projectLink != null && projectLink.blockedReason == null
    val canRetry = canConnect && messages.any { it.delivery == Delivery.QUEUED || it.delivery == Delivery.RETRYABLE }
    val hasReceipts = messages.any { it.delivery == Delivery.RECEIVED }
    val lifecycle = LocalLifecycleOwner.current.lifecycle
    var workshopStatus by remember(project, projectLink) { mutableStateOf(DesktopWorkshopStatus()) }
    LaunchedEffect(session, project, projectLink, lifecycle) {
        if (canConnect) {
            lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
                workshopStatus = DesktopWorkshopStatus()
                session.pollWorkshopStatus(requireNotNull(projectLink)) { workshopStatus = it }
            }
        }
    }
    val connected = workshopStatus.service == DesktopServiceStatus.CONNECTED
    var dialogueSynced by remember(project, projectLink, connected) { mutableStateOf(false) }
    LaunchedEffect(session, project, projectLink, lifecycle, connected, hasReceipts) {
        if (canConnect && hasReceipts) {
            lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
                dialogueSynced = false
                session.pollDialogue(project) { dialogueSynced = it }
            }
        }
    }
    val colors = MaterialTheme.colorScheme
    Column(Modifier.widthIn(max = 680.dp).fillMaxSize()) {
        val serviceLabel = when {
            projectLink == null -> "未连接项目电脑"
            !canConnect -> DesktopServiceStatus.PAIRING_REQUIRED.label
            else -> workshopStatus.service.label
        }
        WorkshopStatusBar(serviceLabel, connected, workshopAssistantStatus(workshopStatus, session, hasReceipts, dialogueSynced))
        if (session.link != null && projectLink == null) WorkshopNotice("此项目关联另一台电脑，重新连接该电脑后可发送。")
        if (!connected) connectionProblem(session, developerMode)?.let { WorkshopNotice(it) }
        session.notice?.let { WorkshopNotice(desktopFailureText(it, developerMode)) }
        session.dialogueNotice?.let { WorkshopNotice(desktopFailureText(it, developerMode)) }
        TextButton(onClick = onShowCandidates, modifier = Modifier.padding(horizontal = 10.dp)) {
            val active = session.candidates.count { it.pending }
            val label = if (developerMode) "候选包" else "插件包"
            Text(if (active == 0) label else "$label ($active)")
        }
        if (canRetry || hasReceipts) {
            Row(
                Modifier.fillMaxWidth().padding(horizontal = 10.dp),
                horizontalArrangement = Arrangement.End,
            ) {
                if (canRetry) TextButton(enabled = !session.busy, onClick = session::retry) { Text("重试待发送消息") }
                if (hasReceipts) TextButton(enabled = canConnect && !session.busy, onClick = session::refreshDialogue) {
                    Text(if (developerMode) "刷新规格会话" else "刷新对话")
                }
            }
        }
        if (messages.isEmpty()) {
            Box(Modifier.weight(1f).fillMaxWidth().padding(horizontal = 24.dp), contentAlignment = Alignment.Center) {
                Column(horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Box(Modifier.size(60.dp).background(colors.primaryContainer, RoundedCornerShape(20.dp)), contentAlignment = Alignment.Center) {
                        WorkshopIcon(WorkshopGlyph.Spark, colors.onPrimaryContainer, Modifier.size(30.dp))
                    }
                    Text("开始描述你的插件", style = MaterialTheme.typography.titleLarge)
                    Text("可以先说说它要解决什么问题。", color = colors.onSurfaceVariant)
                }
            }
        } else {
            LazyColumn(
                modifier = Modifier.weight(1f).fillMaxWidth(),
                state = scroll,
                reverseLayout = true,
                contentPadding = PaddingValues(horizontal = 18.dp, vertical = 16.dp),
                verticalArrangement = Arrangement.spacedBy(18.dp, Alignment.Top),
            ) {
                items(messages.asReversed(), key = { it.id }) { item ->
                    WorkshopTurn(
                        session, item, session.dialogueHeads[item.id], session.dialogueReplies[item.id].orEmpty(),
                        session.sendingId == item.id, project.id,
                    )
                }
            }
        }
        WorkshopComposer(
            body,
            onBodyChange = onBodyChange,
            enabled = !session.busy,
            onSend = {
                val submitted = body
                focus.clearFocus()
                session.enqueue(submitted, onSaved = { onSubmitted(submitted) })
            },
        )
    }
}

private enum class WorkshopAssistantStatus(val label: String, val priority: Int = 0) {
    UNKNOWN("状态未知"), UNSUPPORTED("需更新电脑端"), SYNCING("正在更新进度"), IDLE("待命"),
    QUEUED("等待处理", 1), BUILD_QUEUED("等待制作插件", 1),
    WORKING("正在整理需求", 2), GENERATING("正在制作插件", 2), VALIDATING("正在检查插件", 2),
    NEEDS_REPLY("等你回复", 3), NEEDS_REVIEW("等你确认方案", 3),
    CONFIRMED("方案已确认"), BUILT("插件已制作完成"), FAILED("处理失败"), STOPPED("任务已停止"),
    CANCELLED("任务已取消"), UNAVAILABLE("暂时不可用"), BUILD_UNAVAILABLE("暂时无法制作插件", 2),
}

private fun workshopAssistantStatus(
    status: DesktopWorkshopStatus,
    session: DesktopConversationSession,
    hasReceipts: Boolean,
    dialogueSynced: Boolean,
): WorkshopAssistantStatus {
    if (status.service != DesktopServiceStatus.CONNECTED) return WorkshopAssistantStatus.UNKNOWN
    val health = status.health ?: return WorkshopAssistantStatus.UNSUPPORTED
    if (hasReceipts && !dialogueSynced && health.dialogueReady) {
        return if (session.dialogueNotice == null) WorkshopAssistantStatus.SYNCING else WorkshopAssistantStatus.UNKNOWN
    }
    val progress = session.messages.asReversed().asSequence()
        .filter { it.delivery == Delivery.RECEIVED }
        .map { message ->
            val event = session.dialogueHeads[message.id]
            when (event?.optString("type")) {
                "desktop.question" -> WorkshopAssistantStatus.NEEDS_REPLY
                "desktop.review" -> WorkshopAssistantStatus.NEEDS_REVIEW
                "desktop.draft" -> WorkshopAssistantStatus.WORKING
                "desktop.error" -> WorkshopAssistantStatus.FAILED
                else -> when (event?.optString("state")) {
                    "running" -> WorkshopAssistantStatus.WORKING
                    "cancelled" -> WorkshopAssistantStatus.CANCELLED
                    "confirmed" -> when (session.taskStatuses[message.id]?.status) {
                        DesktopTaskStatus.READY -> if (health.generationReady) WorkshopAssistantStatus.BUILD_QUEUED
                            else WorkshopAssistantStatus.BUILD_UNAVAILABLE
                        DesktopTaskStatus.GENERATING -> WorkshopAssistantStatus.GENERATING
                        DesktopTaskStatus.VALIDATING -> WorkshopAssistantStatus.VALIDATING
                        DesktopTaskStatus.BUILT -> WorkshopAssistantStatus.BUILT
                        DesktopTaskStatus.FAILED -> WorkshopAssistantStatus.FAILED
                        DesktopTaskStatus.STOPPED -> WorkshopAssistantStatus.STOPPED
                        DesktopTaskStatus.CANCELLED -> WorkshopAssistantStatus.CANCELLED
                        null -> WorkshopAssistantStatus.CONFIRMED
                    }
                    else -> WorkshopAssistantStatus.QUEUED
                }
            }
        }.maxByOrNull { it.priority } ?: WorkshopAssistantStatus.IDLE
    return when (progress) {
        WorkshopAssistantStatus.GENERATING, WorkshopAssistantStatus.VALIDATING ->
            if (health.generationReady) progress else WorkshopAssistantStatus.BUILD_UNAVAILABLE
        WorkshopAssistantStatus.BUILD_QUEUED, WorkshopAssistantStatus.BUILD_UNAVAILABLE -> progress
        else -> if (health.dialogueReady) progress else WorkshopAssistantStatus.UNAVAILABLE
    }
}

@Composable
private fun WorkshopStatusBar(serviceLabel: String, connected: Boolean, assistant: WorkshopAssistantStatus) {
    val colors = MaterialTheme.colorScheme
    Surface(color = colors.surfaceVariant, modifier = Modifier.fillMaxWidth()) {
        Row(
            Modifier.padding(horizontal = 16.dp, vertical = 8.dp),
            horizontalArrangement = Arrangement.spacedBy(12.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Row(Modifier.weight(1f), verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                Box(Modifier.size(7.dp).background(if (connected) colors.primary else colors.outline, CircleShape))
                Text(serviceLabel, style = MaterialTheme.typography.labelMedium, color = colors.onSurfaceVariant)
            }
            Text(
                "助手 · ${assistant.label}",
                modifier = Modifier.weight(1.25f),
                style = MaterialTheme.typography.labelMedium,
                color = when (assistant) {
                    WorkshopAssistantStatus.FAILED, WorkshopAssistantStatus.UNAVAILABLE,
                    WorkshopAssistantStatus.BUILD_UNAVAILABLE -> colors.error
                    WorkshopAssistantStatus.NEEDS_REPLY, WorkshopAssistantStatus.NEEDS_REVIEW -> colors.primary
                    else -> colors.onSurfaceVariant
                },
            )
        }
    }
}

@Composable
private fun WorkshopTurn(
    session: DesktopConversationSession,
    message: QueuedMessage,
    event: JSONObject?,
    replies: List<DesktopDialogueReply>,
    sending: Boolean,
    projectId: String,
) {
    val colors = MaterialTheme.colorScheme
    val developerMode = LocalDeveloperMode.current
    var details by rememberSaveable { mutableStateOf(false) }
    val delivery = when {
        sending -> "发送中"
        message.delivery == Delivery.RECEIVED -> "电脑已接收"
        message.delivery == Delivery.REJECTED -> "发送失败"
        message.delivery == Delivery.RETRYABLE && message.detail != "DESKTOP_OFFLINE" -> "发送失败，可重试"
        else -> if (developerMode) "本机排队" else "等待发送"
    }
    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(7.dp)) {
        Surface(
            modifier = Modifier.align(Alignment.End).fillMaxWidth(0.85f),
            color = colors.primaryContainer,
            contentColor = colors.onPrimaryContainer,
            shape = RoundedCornerShape(topStart = 20.dp, topEnd = 20.dp, bottomStart = 20.dp, bottomEnd = 6.dp),
        ) {
            SelectionContainer { Text(message.body, Modifier.padding(horizontal = 15.dp, vertical = 12.dp)) }
        }
        Row(
            Modifier.align(Alignment.End),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(delivery, style = MaterialTheme.typography.labelMedium, color = colors.onSurfaceVariant)
            if (developerMode) {
                TextButton(onClick = { details = !details }) { Text(if (details) "收起详情" else "消息详情") }
            }
        }
        message.detail?.let {
            Text(desktopFailureText(it, developerMode), Modifier.align(Alignment.End),
                style = MaterialTheme.typography.bodySmall, color = colors.error)
        }
        if (developerMode && details) {
            SelectionContainer {
                Column(Modifier.fillMaxWidth().padding(horizontal = 8.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    Text("项目 ID $projectId", style = MaterialTheme.typography.bodySmall)
                    Text("消息 ID ${message.id}", style = MaterialTheme.typography.bodySmall)
                    message.receipt?.let {
                        Text("回执 ID ${it.id}", style = MaterialTheme.typography.bodySmall)
                        Text("电脑接收时间 ${it.receivedAt}", style = MaterialTheme.typography.bodySmall)
                    }
                }
            }
        }
        if (event != null || message.delivery == Delivery.RECEIVED) {
            Row(
                Modifier.fillMaxWidth().padding(end = 14.dp),
                verticalAlignment = Alignment.Top,
                horizontalArrangement = Arrangement.spacedBy(9.dp),
            ) {
                Box(Modifier.size(33.dp).background(colors.primaryContainer, RoundedCornerShape(11.dp)), contentAlignment = Alignment.Center) {
                    WorkshopIcon(WorkshopGlyph.Spark, colors.onPrimaryContainer, Modifier.size(18.dp))
                }
                Surface(
                    modifier = Modifier.weight(1f),
                    color = colors.surface,
                    border = BorderStroke(1.dp, colors.outlineVariant),
                    shape = RoundedCornerShape(topStart = 6.dp, topEnd = 20.dp, bottomStart = 20.dp, bottomEnd = 20.dp),
                ) {
                    SelectionContainer {
                        Column(Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                            replies.forEach { reply ->
                                key(reply.eventId) {
                                    WorkshopAssistantReply(reply.text, latest = reply == replies.last())
                                    HorizontalDivider(color = colors.outlineVariant)
                                }
                            }
                            if (event == null) {
                                Text("等待电脑更新", style = MaterialTheme.typography.labelLarge)
                            } else {
                                DesktopDialogueState(event, message.id in session.rejectedDialogues)
                                if (event.optString("state") == "confirmed") {
                                    session.taskStatuses[message.id]?.let { DesktopTaskProgressLabel(it) }
                                }
                                if (event.optString("type") == "desktop.error" && event.optString("code") == "MODEL_TIMEOUT") {
                                    Button(
                                        enabled = !session.busy && session.link?.blockedReason == null &&
                                            session.link?.endpoint?.fingerprint == session.project?.fingerprint,
                                        onClick = { session.submitDialogue(message, event, "phone.retry") },
                                    ) { Text("重试请求") }
                                }
                            }
                            if (message.delivery == Delivery.RECEIVED && event?.optString("type") == "desktop.question") {
                                DesktopClarificationForm(
                                    event,
                                    enabled = !session.busy,
                                    onAnswer = { answer -> session.submitDialogue(message, event, "phone.answer", answer) },
                                    onCancel = { session.submitDialogue(message, event, "phone.cancel") },
                                )
                            } else if (message.delivery == Delivery.RECEIVED && event?.optString("type") == "desktop.review") {
                                var reviewing by rememberSaveable(event.getString("eventId")) { mutableStateOf(true) }
                                Button(enabled = !session.busy, onClick = { reviewing = true }) {
                                    Text(if (developerMode) "审阅完整规格" else "查看插件方案")
                                }
                                if (reviewing) DesktopSpecReview(event, onDismiss = { reviewing = false }) { decision ->
                                    reviewing = false
                                    session.submitDialogue(message, event, decision)
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun DesktopClarificationForm(
    event: JSONObject,
    enabled: Boolean,
    onAnswer: (String) -> Unit,
    onCancel: () -> Unit,
) {
    val eventId = event.optString("eventId")
    val questions = remember(eventId) { event.optJSONArray("questions") }
    if (questions == null) {
        var answer by rememberSaveable(eventId) { mutableStateOf("") }
        OutlinedTextField(
            value = answer,
            onValueChange = { if (it.length <= 12_000) answer = it },
            label = { Text("补充信息") },
            modifier = Modifier.fillMaxWidth(),
            enabled = enabled,
            minLines = 2,
            maxLines = 5,
        )
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Button(enabled = enabled && answer.isNotBlank(), onClick = { onAnswer(answer) }) {
                Text("提交回答")
            }
            TextButton(enabled = enabled, onClick = onCancel) { Text("取消本轮") }
        }
        return
    }

    val selections = remember(eventId) {
        mutableStateListOf<Int?>().apply { repeat(questions.length()) { add(null) } }
    }
    val customAnswers = remember(eventId) {
        mutableStateListOf<String>().apply { repeat(questions.length()) { add("") } }
    }
    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
        for (questionIndex in 0 until questions.length()) {
            val item = questions.getJSONObject(questionIndex)
            val options = item.getJSONArray("options")
            Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                Text(item.getString("prompt"), style = MaterialTheme.typography.titleSmall)
                for (optionIndex in 0 until options.length()) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        RadioButton(
                            selected = selections[questionIndex] == optionIndex,
                            onClick = { selections[questionIndex] = optionIndex },
                            enabled = enabled,
                        )
                        Text(
                            options.getString(optionIndex) + if (optionIndex == 0) "（Agent 建议）" else "",
                            modifier = Modifier.weight(1f),
                            style = MaterialTheme.typography.bodyMedium,
                        )
                    }
                }
                OutlinedTextField(
                    value = customAnswers[questionIndex],
                    onValueChange = { if (it.length <= 2_000) customAnswers[questionIndex] = it },
                    label = { Text("自定义要求（可留空）") },
                    modifier = Modifier.fillMaxWidth(),
                    enabled = enabled,
                    minLines = 1,
                    maxLines = 3,
                )
            }
        }
        val complete = (0 until questions.length()).all { index ->
            selections[index] != null || customAnswers[index].isNotBlank()
        }
        Button(enabled = enabled && complete, onClick = {
            val answers = JSONArray()
            for (index in 0 until questions.length()) {
                answers.put(JSONObject()
                    .put("question", questions.getJSONObject(index).getString("prompt"))
                    .put("selectedOption", selections[index] ?: JSONObject.NULL)
                    .put("customText", customAnswers[index].trim()))
            }
            onAnswer(JSONObject().put("answers", answers).toString())
        }) { Text("提交回答") }
        TextButton(enabled = enabled, onClick = onCancel) { Text("取消本轮") }
    }
}

@Composable
private fun WorkshopAssistantReply(text: String, latest: Boolean) {
    var expandedOverride by rememberSaveable { mutableStateOf<Boolean?>(null) }
    val expanded = expandedOverride ?: latest
    val colors = MaterialTheme.colorScheme
    Column(Modifier.fillMaxWidth()) {
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Text("助手回复", Modifier.weight(1f), style = MaterialTheme.typography.labelLarge,
                color = colors.onSurfaceVariant)
            TextButton(onClick = { expandedOverride = !expanded }) {
                Text(if (expanded) "收起回复" else "展开回复")
                WorkshopIcon(WorkshopGlyph.Chevron, colors.primary, Modifier.padding(start = 4.dp)
                    .size(15.dp).rotate(if (expanded) -90f else 90f))
            }
        }
        if (expanded) {
            Text(text, Modifier.padding(bottom = 8.dp), style = MaterialTheme.typography.bodyLarge)
        }
    }
}

@Composable
private fun DesktopTaskProgressLabel(progress: DesktopTaskProgress) {
    val status = progress.status
    val environmentError = progress.reason == "ISOLATION_UNAVAILABLE" || progress.buildFailure in setOf(
        "ISOLATION_UNAVAILABLE", "ISOLATION_CLEANUP_FAILED",
    )
    val label = if (environmentError) "电脑端构建环境不可用" else when (status) {
        DesktopTaskStatus.READY -> "等待开始制作插件"
        DesktopTaskStatus.GENERATING -> "正在生成插件"
        DesktopTaskStatus.VALIDATING -> "正在构建并验证插件"
        DesktopTaskStatus.BUILT -> "插件构建完成"
        DesktopTaskStatus.FAILED -> "插件制作失败"
        DesktopTaskStatus.CANCELLED -> "插件制作已取消"
        DesktopTaskStatus.STOPPED -> "插件制作已停止"
    }
    val nextStep = when {
        progress.canRetry -> if (environmentError) {
            "请在电脑端修复构建环境，再到「项目与交付」点击「重新构建」。"
        } else {
            "同一构建或测试错误重复出现。请在电脑端查看并修复问题，再点击「重新构建」。"
        }
        environmentError -> "请到电脑端检查 QEMU 和隔离镜像。"
        progress.reason in setOf("COST_LIMIT", "PROJECT_COST_LIMIT", "COST_BOUND_BREACH") ->
            "构建预算不足或费用超出预留。请在电脑端核对模型用量和预算。"
        progress.reason == "TIME_LIMIT" -> "插件制作超过时限。请在电脑端查看任务记录。"
        progress.reason == "PROCESS_INTERRUPTED" -> "电脑端构建进程中断。请在电脑端查看任务记录。"
        progress.reason == "REPAIR_LIMIT" -> "自动修复次数已用完。请在电脑端查看构建记录。"
        progress.reason == "REPEATED_ERROR" -> "同一错误重复出现。请在电脑端查看构建记录。"
        progress.reason == "MODEL_TIMEOUT" -> "制作插件时模型响应超时。请在电脑端核对模型用量和任务记录。"
        status in setOf(DesktopTaskStatus.FAILED, DesktopTaskStatus.STOPPED) -> "请在电脑端查看任务记录。"
        else -> null
    }
    val colors = MaterialTheme.colorScheme
    Text(label, color = if (environmentError) colors.error else when (status) {
        DesktopTaskStatus.FAILED, DesktopTaskStatus.STOPPED -> colors.error
        DesktopTaskStatus.CANCELLED -> colors.onSurfaceVariant
        else -> colors.primary
    }, style = MaterialTheme.typography.bodyMedium)
    nextStep?.let { Text(it, style = MaterialTheme.typography.bodySmall) }
    if (LocalDeveloperMode.current) {
        val codes = listOfNotNull(progress.reason, progress.buildFailure).distinct()
        if (codes.isNotEmpty()) Text(codes.joinToString(" · "), style = MaterialTheme.typography.bodySmall)
    }
}

@Composable
private fun WorkshopNotice(message: String) {
    val colors = MaterialTheme.colorScheme
    Surface(
        modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 4.dp),
        shape = RoundedCornerShape(12.dp),
        color = colors.errorContainer,
        contentColor = colors.onErrorContainer,
    ) {
        Text(message, Modifier.padding(horizontal = 12.dp, vertical = 8.dp), style = MaterialTheme.typography.bodySmall)
    }
}
