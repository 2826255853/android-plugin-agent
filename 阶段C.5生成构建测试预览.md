# 阶段 C.5 生成、构建、测试与预览

## 实现范围

`scripts/plugin_generation.py run` 是 C.5 的任务入口。Quick Notes 和手动联系人簿继续使用原有模板作为兼容回归。其他确认规格在协议范围内生成通用单集合应用骨架，并由 `RepairCoordinator` 在首次构建前请求所选模型实现规格中的页面、流程和验收行为。通用首版最多包含 16 个字段，必须使用 `data.read` 与 `data.write`，且不接受未实现权限、远程网络流程或已标记的不支持项目。字段控件、数据模型和能力清单从确认规格生成。

模型响应沿用 `plugin-development-v1`，只允许替换本任务提供的 `index.html`、`app.js`、`app.css`，不能改清单或添加文件。规格引用、已声明能力、静态检查项和文件基线摘要通过校验后，多文件修订原子提交。后续构建只重算声明资源的 SHA-256，并核对清单身份、规格、宿主 API、能力、数据模型和文件集合。

协调器依次执行本机静态校验、确定性 ZIP 构建及回读、C.4 隔离构建、C.4 隔离测试和 C.4 Chromium 交互预览。构建和测试在离线虚拟机内检查 JavaScript 语法与入口资源；预览从刚生成的 ZIP 解包，在一次性页面夹具中提供仅用于验收的模拟数据桥，实际点击新建、提交表单、保存记录并检查列表及状态。检查覆盖通用和固定模板的新增、保存及列表流程，不代表 Android 宿主能力授权或设备验收。

成功报告分别记录 `staticChecks`、`packaging` 和 `isolatedChecks.build/test/preview`，并记录源码摘要、包摘要和 `executedGeneratedCode`。只有全部必需检查通过才会提交 SQLite 成功包快照。隔离故障或交互断言失败会保存稳定错误码、失败阶段和检查标识，不提交新的成功包。导出状态仍为 `built / deliverable: false`。

## 复现

Windows 目标机需要 C.4 的可信 QEMU 可执行文件和镜像目录。先运行桌面固定回归：

```powershell
python scripts/verify-stage-c5.py
```

传入 C.4 运行时后，再执行两个模板的实际隔离构建、测试与浏览器交互：

```powershell
python scripts/verify-stage-c5.py --qemu <QEMU绝对路径> --image <C.4镜像目录绝对路径>
```

运行持久任务时使用同一组隔离配置：

```powershell
python scripts/plugin_generation.py --store <任务库目录> run <task-id> --qemu <QEMU绝对路径> --image <C.4镜像目录绝对路径>
```

命令默认选择模拟提供方。启用已配置的真实模型时，在 `run` 后传入 `--provider openai` 或 `--provider kakou`。首次通用插件生成与后续故障修复都会经任务费用预留和结算后调用该提供方。

阶段说明记录的目标机 C.4 镜像默认位于 `$env:LOCALAPPDATA/AndroidPluginAgent-C4/image`，QEMU 位于其 `qemu-runtime` 子目录。每次隔离运行都由 C.4 协调器校验镜像摘要，结束后清理 Windows Job 和临时目录。

## 回归与边界

`verify-stage-c5.py` 覆盖 C.3 修订保留、确定性打包、隔离构建失败、浏览器交互失败、未生成失败包，以及失败新版本不影响先前成功快照。C.6 回归另覆盖新确认规格触发模型调用、补丁原子应用和通用插件打包。传入 QEMU 参数后会对两个正式模板执行真实一次性虚拟机与 Chromium 验收。

页面数据桥只存在于预览夹具，使用合成记录，不连接 Android、电脑接收服务或用户数据。模型生成与修复使用 C.6 的预算及中断处理；电脑接收服务会在确认任务登记后自动领取并运行本阶段管线。Android 交付仍需用户审阅候选包。通用单集合首版之外的多集合、设备权限与网络能力不在当前宿主协议支持范围内。
