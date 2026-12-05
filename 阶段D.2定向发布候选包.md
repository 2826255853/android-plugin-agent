# 阶段 D.2 定向发布候选包

## 自动发布

接收服务把手机确认规格时的来源电脑指纹、手机设备 ID 和配对凭据 ID 与任务一同保存。成功构建登记后，服务复用下方的发布检查及候选有效期规则，将快照发布给这组配对身份。构建登记后若服务中断，重启会继续处理待发布任务，每个任务的自动发布请求使用同一 ID。旧任务和电脑本地创建的任务可从控制台手动发布。配对到期、撤销或重新签发时，旧任务仍使用原确认时的凭据绑定。[手机端接收与确认](阶段D.6候选包导入与安装结果.md)

## 发布与恢复

先从 C.7 的成功 ZIP 获取 SHA-256，并用任务仓储查回 `projectId`、`taskId` 和 `buildId`。启动接收服务时使用同一个任务仓储目录。

```powershell
python scripts/plugin_delivery.py --store <任务库目录> lookup <ZIP的SHA-256>
python scripts/desktop_receiver.py start --bind <本机局域网IPv4> --generation-task-store <任务库目录>
```

若多个构建产生相同的 ZIP，给 `lookup` 加上 `--task-id <任务ID>` 即可选定对应的构建记录。

使用已有的配对流程连接指定 Android 设备。接收服务控制台的 `devices` 列出设备名称、设备 ID、最近一次配对的凭据 ID、状态和有效期。核对目标设备后，在控制台输入以下命令，`REQUEST_ID` 使用新生成的小写 UUID。

```text
devices
delivery publish REQUEST_ID PROJECT_ID DEVICE_ID CREDENTIAL_ID TASK_ID BUILD_ID PACKAGE_SHA256
delivery show DELIVERY_ID
```

成功时控制台返回 D.1 的 `delivery.published` 回执，发布记录进入 `offered`。回执绑定当前服务的 TLS 证书指纹与目标配对凭据，在发布满 24 小时或凭据到期时失效，以较早者为准。服务重启或响应丢失后，使用原请求 ID 和参数重试即可取回同一交付 ID 和回执。同一 ID 改动参数返回 `REQUEST_ID_CONFLICT`。本机 `delivery show` 按交付 ID 查回历史回执和状态，显示到期的候选为 `expired`。

在另一个 PowerShell 窗口，可按交付 ID 将原始 ZIP 导出到新文件。

```powershell
python scripts/plugin_delivery.py --store <任务库目录> export-candidate <交付ID> --output <新ZIP路径>
```

## 快照校验与存储

- 发布沿用 C.7 的 SHA-256 快照查询逻辑，以明确的构建序号取出 SQLite 保存的原 ZIP，核对项目、任务、已确认规格版本和摘要。存在确认事件绑定时，复核报告与任务仓储中的绑定。回执的插件身份、宿主 API 范围和清单摘要来自该 ZIP。
- 复核静态检查、确定性打包及回读、隔离构建、隔离测试和 Chromium 交互结果。缺少成功快照或必需检查时返回 `BUILD_NOT_AVAILABLE`，构建或规格绑定冲突返回 `DELIVERY_BINDING_MISMATCH`。不存在、过期或属于另一设备的配对凭据返回 `AUTH_REQUIRED`，撤销或轮换的旧凭据返回 `DEVICE_REVOKED`。
- SQLite 在同一事务提交发布请求、回执、构建引用和 `offered` 状态。导出按记录取回绑定构建中的字节并复核摘要，构建记录仍保持 `built / deliverable: false`。已发布的有效候选可经接收服务查询和分段下载，可由电脑控制台撤销。[阶段 D.3 候选包查询与下载](阶段D.3候选包查询与下载.md)

## 复现验收

先启动并解锁 API 37 模拟器，并准备 C.4 验收用 QEMU 与镜像。

```powershell
python scripts/verify-stage-d2.py
python scripts/verify-stage-d2.py --android --serial emulator-5554 `
  --qemu "$env:LOCALAPPDATA/AndroidPluginAgent-C4/qemu-runtime/qemu-system-x86_64.exe" `
  --image "$env:LOCALAPPDATA/AndroidPluginAgent-C4/image"
```

桌面回归使用固定检查结果覆盖并发重试、请求 ID 冲突、到期、快照与检查报告不符、未配对或旧凭据拒绝，以及真实接收进程重启。模拟器联调使用 Quick Notes 确认规格夹具和 C.4 离线虚拟机，验证实际配对、定向发布、重启查询和按交付 ID 逐字节恢复。设备与执行结果见 [Android 验证记录](android-app/验证记录.md)。
