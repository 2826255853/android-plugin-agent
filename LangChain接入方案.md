# 电脑端 LangChain 接入方案

初稿编写于 2026-12-06，完整接管方案更新于 2026-12-08。阶段 1 的复验步骤和实测结果见 [LangChain 离线基线](LangChain离线基线.md)。

阶段 6 启用 `dialogue-v1` 与 `production-v1`，旧编排已退役。阶段 2 至 5 的选项和命令记录试点版本的用法。当前入口、升级及复验步骤见 [阶段 6](#阶段-6-默认切换与旧循环退役)。

目标是让 **LangChain 生态完全接管电脑端 Agent 的编排**。用 LangChain Core 封装模型步骤，用 LangGraph 的 `StateGraph` 作为唯一决定下一步的运行时。从手机需求进入队列，到澄清、确认、生成、受限修复和定向发布，每次推进都能定位到图中的节点、输入事件和业务回执。手机继续使用现有协议，用户分别在审阅方案时确认制作、在宿主内确认安装。

接管完成的判据是停用旧对话 worker、自动制作调度和修复循环后，接收服务、桌面控制台与生成 CLI 仍可走通各自支持的流程。模型负责提出草案和补丁，图根据协议校验、预算和工具回执选择分支。确定性的打包、沙箱、持久化及 Android 权限检查继续由现有领域代码执行。[LangGraph 工作流与 Agent](https://docs.langchain.com/oss/python/langgraph/workflows-agents)

## 现有入口与首批链的接入位置

| 工作环节 | 仓库中已有的实现 | 实施时的职责 |
| --- | --- | --- |
| 对话与规格 | [对话协调器](scripts/dialogue_coordinator.py)、[草案构造与校验](scripts/dialogue_draft.py) | 协调器负责 SQLite 事务、请求预留、发布草案和处理确认。草案链根据当前需求、上一版草案和用户回答组织一次模型请求。 |
| 模型调用 | [模型边界](scripts/model_boundary.py)、[OpenAI 适配器](scripts/openai_model.py)、[中转适配器](scripts/relay_model.py) | 链通过 `ModelBoundary.call` 使用配置好的 `mock`、`openai` 或 `kakou`。该入口执行大小限制、超时、取消、用量结算和严格 JSON 解析。中转适配器继续核验价格、配额与实扣金额。 |
| 生成与修复 | [修复协调器](scripts/plugin_repair.py)、[补丁校验](scripts/generation_response.py)、[生成流水线](scripts/plugin_generation.py) | 补丁链组织已确认规格、允许修改的文件和本轮检查结果。任务存储负责调用预留与结算。现有流水线检查路径、原文件哈希及补丁内容，然后进入隔离构建。 |
| 执行与交付 | [自动制作入口](scripts/automatic_generation.py)、[交付契约](delivery-protocol/候选包交付契约.md) | 用户在手机选择「执行并自动构建」后，宿主按确认的规格版本创建任务。构建、定向发布和安装继续由各自的业务入口执行。模型只返回候选内容。 |

## 第一条链如何落地

建议新增 `scripts/workflows/`，按业务放置 `draft.py` 和后续的 `patch.py`。用 LangChain 的 `RunnableLambda` 包装现有 Python 函数，用 `|` 组合可单测的步骤。首批直接依赖为 `langchain-core`，现有三个模型适配器都可以参加试点。独立调用与组合是 LangChain 支持的用法。[Runnable 参考](https://reference.langchain.com/python/langchain-core/runnables/base/RunnableLambda) · [模型调用说明](https://docs.langchain.com/oss/python/langchain/models)

以用户第二次补充「每条笔记要能按日期筛选」为例，一次修订按以下顺序执行。

1. 协调器装载该项目的旧草案与此次回答。调用草案模块的准备步骤，复用 `draft_input` 和当前 `spec-draft-v6` 格式。用户文本作为数据传入。保留现有提示词正文、角色顺序与序列化格式，确保迁移前后可以逐项对照。
2. 协调器按现有事务写入请求 ID、提示词版本和预算预留。组装链时注入当前项目的模型边界和取消事件。提交事务后，以该次 `Request` 调用链，链仅执行一次 `boundary.call(request, cancellation, pre_reserved=True)`。准备与调用作为两个可独立执行的 Runnable，数据库事务仍位于两者之间。
3. 调用步骤返回现有 `Result`，同时携带候选对象与回执。协调器在结算事务中重新检查会话是否已取消，复用 `_check_draft` 及原发布逻辑。即使草案校验失败，也按回执完成账务处理。旧会话恢复时，按存储的提示词版本解释候选。
4. 在同样的接口下增加补丁链。它使用 `plugin-development-v1`，由修复协调器传入本轮可用预算、取消信号与任务上下文。生成和修复共用补丁格式，修复输入额外包含失败检查。仍由任务存储处理不确定费用，由补丁校验器比对 `specRef`、路径和预期哈希，再交给流水线。

一次模型请求只走一个实现。关闭链级自动重试和模型自动切换。超时后沿用项目的显式重试与恢复规则，由业务层决定是否可以创建新的调用记录。CLI 的独立 smoke 调用使用模型边界自己的账本，只有已成功预留的业务请求才传 `pre_reserved=True`。

### 阶段 2 草案链试点

电脑接收服务启动时选择 `legacy` 或 `langchain`，默认 `legacy`。在「连接与配对」里通过「草案工作流」选择，或给 `desktop_receiver.py start` 传 `--draft-workflow langchain`。命令行 `status` 中的 `draftWorkflow` 显示当前实现。停止服务后可用另一种实现重启，继续处理同一数据库中的会话。恢复时按原请求 ID 核对已预留或已派发的请求，可能已发生的调用进入原核账流程。

`langchain` 使用 [草案工作流](scripts/workflows/draft.py) 中的两个 `RunnableLambda`。`draft.prepare` 复用 `draft_input` 生成原 `spec-draft-v6` 输入。协调器提交请求和预算预留、登记派发后，`draft.invoke` 调用一次 `ModelBoundary.call`。调用返回后由协调器校验草案、结算并发布事件。两个步骤都显式关闭 LangSmith 跟踪。

在安装锁定桌面依赖的 Python 3.12 环境运行 `python scripts/verify-langchain-draft.py -v`。用相同合成输入对照完整请求、草案、事件序号、错误码和 SQLite 账务字段。用例覆盖多题与自定义回答、方案修订、旧版确认被拒绝、重复提交、超时、取消、无效草案和接收进程派发后退出。回放计数每个请求的模型调用及最终结算，并验证设置跟踪环境变量时未启动 LangSmith 跟踪。

### 阶段 3 生成与修复

电脑控制台的「生成与修复工作流」同时用于接收服务自动制作和「隔离构建」手动入口。命令行用 `desktop_receiver.py start --generation-workflow langchain` 或 `plugin_generation.py run <taskId> --generation-workflow langchain` 选择。接收服务的 `status` 显示 `generationWorkflow`。默认 `legacy`，可独立于「草案工作流」切换。停止服务后可用另一种实现重启，继续读取同一任务库。

通用规格的首轮生成和有限修复共用 [补丁工作流](scripts/workflows/patch.py) 的 `patch.prepare` 与 `patch.invoke`。`patch.prepare` 将已确认规格、允许修改的文件、原文件内容及 SHA-256 和检查结果序列化为原请求格式。任务账本预留预算后，`patch.invoke` 通过 `ModelBoundary.call` 调用一次 `plugin-development-v1` 模型。调用回执由任务账本结算。补丁校验器检查规格引用、允许路径与原文件哈希后才提交修订。两个 Runnable 均关闭 LangSmith 跟踪。

精确匹配的模板仍直接生成，只有可修复的失败才触发补丁。原任务认领、修复轮次、预算和停止条件适用于两个实现。手机确认后按原确认事件绑定任务，成功构建后按原交付目标发布，用户在 Android 宿主内审阅并确认导入。

在安装锁定依赖的 Python 3.12 环境执行以下检查。补丁回归对比完整请求、账务和成功产物哈希，检查越界路径、过期哈希、费用不足及手动 CLI。模拟器回归用 mock 在首次生成中加入语法错误，验证实际隔离构建失败后一次修复成功，并核对 Android 导入的源码。

```powershell
python scripts/verify-langchain-patch.py -v
python scripts/verify-stage-c2.py
python scripts/verify-stage-c3.py
python scripts/verify-stage-c6.py
python scripts/verify-automatic-delivery.py --serial emulator-5554 --langchain-repair
```

## 目标运行时与节点

建议在 `scripts/workflows/` 增设 `runtime.py` 和 `graph.py`。前者接收已鉴权的业务事件，定位运行实例并唤醒执行器；后者定义节点和条件边。`draft.py`、`patch.py` 只组织一次模型步骤。接收线程可以继续轮询持久队列，图的输入是已提交的事件引用。HTTP 拉取、状态查询和 GUI 刷新都读取现有协议视图，查询不会推进图。

| 图的位置 | 输入和动作 | 下一步由什么决定 |
| --- | --- | --- |
| 接收需求 → 生成草案 | 复用收件箱去重和同设备同项目的会话排队。轮到该会话时，读取原消息、最近草案及有效回答，按会话选择的模型运行草案链。 | 草案校验后发布现有对话事件。缺项进入澄清，有完整方案进入审阅；模型错误发布现有错误码。 |
| 等待澄清或审阅 | 先持久发布问题或审阅，再进入单独的等待节点。回答与修改请求生成下一版草案；拒绝或取消按原协议结束。 | 只有通过事件顺序、回复目标、版本、摘要和有效期校验的执行确认，才能进入规格绑定。过期或冲突按原协议反馈。 |
| 确认 → 绑定任务 | 复用确认意图、规格文件恢复标记和 `TaskStore.bind_confirmed_spec`。分别记录审阅摘要及保存为 confirmed 后的摘要，绑定原确认设备的交付目标。 | 取得唯一任务 ID 后进入制作。手动生成 CLI 从已有任务进入同一制作子图，按该任务的规格和授权工作。 |
| 生成 → 构建验证 | 精确匹配现有模板时直接生成；通用规格调用补丁链。先校验 `specRef`、允许路径和原文件哈希，再原子应用补丁。节点调用现有静态检查、隔离构建和交互预览。 | 已登记成功快照才进入交付判断。隔离环境缺失时按现有语义等待处理；可修复的检查失败才进入修复分支。 |
| 受限修复 → 重新验证 | 从本轮已记录的失败提取阶段、错误码、路径及检查项。任务仓储批准本轮修复、预留费用后才派发补丁。 | 应用成功回到构建验证；预算、时长、轮次或重复错误指纹触发停止。沿用现有不可修复错误分类，取消或费用待核对时结束此次推进。 |
| 完成构建 → 定向发布 | 读取成功快照和任务绑定的交付目标，使用已保存的发布请求 ID 调用候选发布服务。无自动交付目标的手动任务以构建完成收尾。 | 有目标时取得原发布回执后结束。Android 通过原接口发现、下载、校验并提示用户安装；设备上的导入结果按交付记录。 |

例如用户补充「按日期筛选」后，图恢复原会话并生成新版审阅。若此时收到上一版的执行确认，协议校验会阻止绑定任务。新版确认成功后，即使电脑恰在保存规格或创建任务后重启，也应由同一确认意图找到原规格和任务，再从该任务的实际阶段继续。[对话契约](dialogue-protocol/双向对话契约.md) · [确认与任务绑定](阶段C.2规格与任务绑定.md)

### 图状态、人工确认与重启

| 数据 | 唯一写入方及恢复依据 |
| --- | --- |
| 图执行位置 | 使用本机持久化 checkpointer。为每个 `(deviceId, projectId, sessionId)` 建立稳定的 `thread_id` 映射；为制作子流程按 `taskId` 定位，使 CLI 和自动入口可找到同一运行。保存图版本、等待事件引用、任务及操作 ID。版本在实例创建时固定。 |
| 消息和审阅 | 收件箱与对话仓储保管正文、事件序号、当前审阅和回执。图根据引用按需装载原文。等待节点用 `interrupt()` 暂停，接收层持久登记并校验手机事件后，由执行器向同一线程提交 `Command(resume=...)`。只接受与本次等待匹配且尚未消费的事件。 |
| 模型计费和预算 | 对话账本按请求 ID、任务账本按调用 ID 预留和结算，保留各自现有金额单位。对话使用会话选定的提供方，制作使用生成服务的配置。图只保存调用引用，从账本读取预留、结算或待核对状态。 |
| 任务、产物和发布 | 任务仓储保管任务阶段、构建认领、修复轮次和成功快照；交付服务保管发布请求、目标及回执。图从两者读取结果，向手机投影已有状态。图检查点不能充当确认凭证、扣费凭证或安装回执。 |

LangGraph 在恢复中断时会从等待节点开头重新执行。发布事件、扣费及写文件各放在可按业务键核对的独立步骤里。检查点仅保存引用和必要的路由字段，节点返回值及 resume 载荷也遵守这个约束，避免框架将草案正文、源码或凭据复制到检查点。运行所需的模型客户端、数据库连接、取消信号由电脑端注入。[中断与恢复](https://docs.langchain.com/oss/python/langgraph/interrupts) · [检查点与线程](https://docs.langchain.com/oss/python/langgraph/persistence)

实施时需要补上业务存储与检查点之间的交接。一次节点执行可能被重放，按以下窗口验收：

| 中断窗口 | 恢复动作与可核对的结果 |
| --- | --- |
| 手机事件已入库，图尚未唤醒或尚未进入等待 | 按会话和事件序号重扫已登记的待处理事件。用持久认领串行推进同一实例，恢复后核对检查点及消费记录；重复提交返回原回执。同一设备项目继续遵守原活动会话约束。 |
| 模型请求已预留或已派发，检查点落后 | 派发前将稳定步骤键与业务调用 ID 绑定，并持久标记即将派发。只有能证明尚未派发的预留可继续；调用可能已发生而用量未知时保留预留并进入原核账流程。用户显式重试才创建新调用，重新检查预算。 |
| 模型返回后电脑退出 | 在业务侧保存校验后的可恢复结果引用及结算进度。已结算时复用回执和已提交结果；若缺少继续所需的候选，则报告可恢复错误并等待显式处理。迟到的返回仍结算已发生的费用，已取消的会话不发布新草案或补丁。 |
| 任务绑定、补丁应用、构建或发布已提交，图尚未前进 | 确认按确认事件找任务；为补丁记录调用 ID 与已应用修订；构建按任务、修复轮次和快照核对认领结果；发布按原请求 ID 找回执。无法判断操作是否完成时停在该步骤核对。重复启动和 CLI 并发唤醒应得到同一结果。 |

### 现有协调器怎样退役

| 现有代码 | 迁入图中的决策 | 保留并供节点调用的服务 |
| --- | --- | --- |
| [DialogueCoordinator](scripts/dialogue_coordinator.py) | 从 `_work`、`_claim`、`_call` 和 `submit` 中移出选步、澄清循环和确认后续动作。 | 提取会话认领、协议校验、事件写入、计费和确认恢复事务。 |
| [RepairCoordinator](scripts/plugin_repair.py) 与 [GenerationPipeline](scripts/plugin_generation.py) | 把首轮补丁、一次构建检查、一次修复拆成节点，将 `run` 与 `_repair_until_patch` 中的循环改为条件边。 | 保留单轮预算检查、失败指纹、原子补丁、隔离执行、快照和结果登记。 |
| [AutomaticGeneration](scripts/automatic_generation.py)、[接收服务](scripts/desktop_receiver.py)、[控制台](scripts/desktop_console.py) | 自动接单、手动生成和「重新构建」都向同一运行时提交命令。原自动发布扫描迁为对已绑定目标的恢复唤醒。 | 保留鉴权、查询、任务重试资格、QEMU 环境检测和[定向发布](scripts/plugin_delivery.py)。 |

图节点的工具入参从已鉴权的会话、确认规格和任务记录装配。模型可提供的内容限于草案或补丁契约；设备目标、项目归属、费用上限和宿主能力由领域服务复核。插件代码仍在既有离线沙箱中执行。[补丁契约与校验](阶段C.3模型补丁协议与校验.md) · [执行隔离](阶段C.4执行隔离.md)

## 后续开发与管理

| 常见变更 | 开发者操作 | 评审依据 |
| --- | --- | --- |
| 修改草案或补丁提示词 | 在对应工作流维护提示词入口和版本，复用原定义。提示词迁移时同时更新两个真实适配器的引用。会改变输出语义的修改单独升版。 | 用固定输入比较请求内容和候选结果，覆盖旧版本记录恢复。 |
| 增加模型供应商 | 实现 `Provider.invoke(Request, stop) → ProviderReply`。在 `MODELS`、`RATES` 和实际创建适配器的接收服务、CLI、自动生成及手动生成入口注册。 | 固定响应验证成功、取消、鉴权失败、限流、用量缺失和费用不确定。接入方应能给出可信的费用上界。 |
| 增加模型任务 | 在 `workflows/` 下写明输入、提示词版本、候选输出和校验函数，登记对应图节点、允许的前置条件与退出分支。复用已有契约，新增格式随样例一同评审。 | 使用合成输入离线运行，分别断言正常输出、无效输出和取消后的业务状态。 |
| 定位线上失败 | 用现有请求 ID 或任务调用 ID 关联本地回执，查看模型、提示词版本、耗时、费用和错误码。工作流使用固定运行名。 | 默认关闭内容跟踪和 LangSmith 上传，以启用了跟踪环境变量的测试进程验证显式关闭仍有效。日志只记允许的元数据。 |

修改图的节点名称、状态字段或等待位置时，应提升图版本并验证上版检查点。发布包在迁移期间携带仍有活动实例的图定义。运行诊断通过会话、任务、调用和发布 ID 关联图版本、节点、尝试次数、耗时与错误码，默认使用本地记录。

## 实施顺序与验收

首次升级先用旧库副本演练。给旧记录补记原编排归属，保留请求 ID、任务 ID、账本及已发布回执。新建检查点库，分别用等待回答、派发中、已绑定任务和待发布四种旧记录启动服务。只有能按原业务记录找到处理者、且旧 worker 与图执行器不会同时认领同一任务，才开放新实例。回退使用兼容新增字段的过渡版本，运行中产生的业务记录继续保留。

| 阶段 | 交付与启用范围 | 完成条件 |
| --- | --- | --- |
| 1．建立离线基线 | 在独立 Windows x64 Python 环境中，以现有便携包要求的 Python 3.12 为首个验证版本。保存合成草案与补丁的基线。解析并锁定兼容的 Core 及传递依赖，接入[便携包依赖入口](scripts/requirements-desktop-console.txt)。 | 干净环境可按锁定版本安装，`pip check` 通过。[打包脚本](scripts/package-desktop-console.ps1)生成的 ZIP 解压后，可脱离开发环境启动 GUI 并运行 mock。记录包体积、冷启动耗时和旧包基线。 |
| 2．试点草案链 | 增加电脑端启动配置选择工作流实现，初始默认沿用现有路径。使用同一组合成输入分别运行两种实现，包括多题澄清、自定义回答、修改方案及确认。 | 比较渲染后的请求、草案、事件顺序、错误码和账务字段。超时、取消、重复消息及重启各有样例。每个已派发请求最多产生一次模型调用和一次最终结算。 |
| 3．接入生成与修复 | 接通自动制作和手动生成入口。复用旧任务记录与补丁校验，覆盖成功、校验失败、受限修复、预算耗尽。 | 未确认规格不能触发手机自动制作。重复确认只产生原有任务。错误路径或哈希无法写入工作区。一次受限修复成功后，候选包可沿原交付流程安装。 |
| 4．图接管对话 | **已实现可选试点。** 接收服务、图形控制台和局域网启动脚本可选择 `legacy` 或 `langgraph`。新会话在 SQLite 中固定编排实现和 `dialogue-v1` 版本；图通过本地 SQLite checkpointer 保存会话路由状态，并在问题或审阅节点等待。旧库中的会话迁移为 `legacy`。 | 离线回归覆盖重复消息、过期确认、事件入库后重启恢复、取消后的迟到回执、事件序列、唯一任务、用量结算和检查点字段。便携包解压回归通过。默认值仍为 `legacy`，尚未退役旧循环。 |
| 5．图接管制作与交付 | **已接入可选制作图。** 手机自动制作、桌面手动隔离构建和 CLI 汇入同一制作图，显式重新构建继承原任务的编排归属。 | 模板与通用规格均能构建；离线重放一次可修复失败、一次停止条件。按上述四类中断窗口注入故障，核对调用、任务、修订和发布记录；模拟器完成澄清、确认、构建、定向发布及人工导入。 |
| 6．默认切换与旧循环退役 | 接收服务、图形控制台、局域网脚本和生成 CLI 均直接走图。停止旧执行者后，按原账本恢复或移交未完成工作。 | 横跨回退和重启的调用与发布保持唯一。保留旧会话、任务和回执。解压仅含图编排的便携包后重复阶段 5 验收。 |

实施时，从仓库根目录运行下列已有检查。阶段 1、2、4 用 B 组核对模型和对话，阶段 3、5 用 C 组核对任务绑定、补丁和修复。阶段 5、6 在具备 C.4 隔离环境及干净测试模拟器时运行最后一条命令，将示例序列号换成实际值。B.5 默认只运行离线部分，做界面验收时加 `--android --serial` 及模拟器序列号。旧 UI 脚本若遇到已替换的配对界面，应按当前账号登录流程补齐覆盖并记录结果。

```powershell
python scripts/verify-stage-b2.py
python scripts/verify-stage-b3.py
python scripts/verify-stage-b5.py
python scripts/verify-stage-b6.py
python scripts/verify-stage-b7.py
python scripts/verify-stage-c2.py
python scripts/verify-stage-c3.py
python scripts/verify-stage-c6.py
python scripts/verify-automatic-delivery.py --serial emulator-5554
```

图专属验收需随实现新增。用临时数据库、合成输入和可计数的 mock，在指定事务提交后、检查点写入前终止并重启进程；断言同一确认只有一个任务、同一授权发布只有一个候选、可能已派发的请求没有再次调用模型。再从 GUI 和 CLI 同时请求同一任务，验证只有一个执行者。阶段 6 禁用旧 worker 后重复这些检查。每个实施阶段单独更新根目录变更记录。代码或构建配置变更后，在 `android-app/` 运行 `.\gradlew.bat :app:assembleDebug`，实际模拟器验收的环境、步骤和结果写入[验证记录](android-app/验证记录.md)。

### 阶段 4 图接管对话回归

离线回归命令为 `python scripts/verify-langchain-dialogue.py`。它检查会话与图版本绑定、等待节点重启恢复、重复取消去重、过期确认刷新、确认任务唯一性、取消后的迟到模型回执结算，以及检查点字段范围。默认编排仍为 `legacy`，通过控制台「对话编排」选择 `langgraph`，或启动服务时传 `--dialogue-workflow langgraph` 启用。

### 阶段 5 图接管制作与交付

在控制台「生成与修复工作流」选择 `langgraph`，或用 `desktop_receiver.py start --generation-workflow langgraph`、`start-desktop-lan.ps1 -GenerationWorkflow langgraph` 启动。单独调试手动任务时，在现有 `plugin_generation.py run` 命令加 `--generation-workflow langgraph`。手机对话也要用图时，同时选择 `--dialogue-workflow langgraph`。默认选择为 `legacy`。

[制作图](scripts/workflows/production_graph.py) 按 `taskId` 打开本地 SQLite 检查点和跨进程任务锁。手机确认意图提交时登记编排归属，独立任务首次启动时登记，图任务固定为 `production-v1`。已有绑定继续按登记运行。显式重新构建按原有资格创建后继任务，沿用绑定的编排、确认和交付目标。接收服务轮询待制作任务和待发布快照，图节点根据任务账本决定生成、验证、受限修复和定向发布。CLI 完成构建后，有授权目标的任务由对应接收服务唤醒发布，独立手动任务可直接读取构建报告和 ZIP。

模型预留按任务和修复轮次复用，并校验重启后的请求指纹。已标记派发但缺少回执时保留费用预留，进入现有待核账停止状态。已知费用和校验后的候选在同一事务中登记，补丁提交时把调用 ID 和修订一并登记。已保存的构建快照和发布回执可直接恢复。若补丁工作区与记录无法对上，任务停止等待处理。检查点仅保留任务编号、轮次和路由。

```powershell
python scripts/verify-langchain-production.py -v
python scripts/verify-stage-c2.py
python scripts/verify-automatic-delivery.py --serial emulator-5554 --langgraph
```

### 阶段 6 默认切换与旧循环退役

接收服务直接使用 LangChain 草案链与 `dialogue-v1`。自动制作、控制台「运行隔离构建」和独立生成 CLI 共用 `production-v1` 与 LangChain 补丁链。控制台、接收服务和启动脚本已移除试点编排选项。接收服务的 `status` 仍显示 `draftWorkflow=langchain`、`dialogueWorkflow=langgraph` 和 `generationWorkflow=langgraph`。

升级时先关闭旧控制台、接收服务和使用同一任务库的独立生成进程，再备份接收服务目录（含 SQLite 检查点）、任务库和规格目录。使用旧库副本预演后，将新版指向同一组存储。首次启动按原账本处理以下记录。

| 旧记录 | 接手或恢复方式 |
| --- | --- |
| 排队、等待回答或等待审阅 | 保留消息、会话、审阅、事件序号和模型账本。按现有状态进入 `dialogue-v1`，只唤醒已轮到的排队会话。 |
| 存在未确认费用的对话调用 | 使用原请求和预算记录进入待核账，保留历史。原会话可按现有规则显式重试。 |
| 待处理确认意图 | 复用原确认事件、规格文件、已绑定任务和发布请求，完成原确认。 |
| 未开始的制作或已构建待发布快照 | 绑定 `production-v1`。原发布请求与配对目标一起恢复。 |
| 旧制作已中断 | 旧预留无法证明是否派发，记为 `MODEL_USAGE_UNCERTAIN` 并保留预留。缺少可恢复执行位置的旧活动任务停在 `PROCESS_INTERRUPTED`。 |
| 已结束会话、任务或发布回执 | 保留原业务记录及历史归属。已确认会话和构建可按原 ID 查询。符合现有重建条件的旧任务，其后继任务使用制作图。 |

回退演练在阶段 5 过渡版本 `143d9d2` 的临时数据上进行。先以图创建在途实例，再停止进程，仅把新实例路由切为 `legacy`，核对原图实例的归属、模型调用和发布回执。阶段 6 上线后若要恢复阶段 5，需停服务并用升级前备份启动过渡版本。线上新增业务记录应先保全并按原 ID 核对后再恢复。

用锁定的 Python 3.12 依赖运行以下命令。最后一项从解压后的便携包运行，序列号使用实际测试模拟器。实际设备记录见 [Android 验证记录](android-app/验证记录.md)。

```powershell
python scripts/verify-langchain-draft.py
python scripts/verify-langchain-dialogue.py
python scripts/verify-langchain-patch.py
python scripts/verify-langchain-production.py
.\runtime\python.exe scripts/verify-automatic-delivery.py --serial emulator-5554
```
