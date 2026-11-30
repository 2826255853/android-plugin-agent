# 阶段 D.3 候选包查询与下载

启动接收服务时通过 `--generation-task-store` 指向 C.7 与 D.2 使用的任务仓储。完成配对后，在电脑控制台向指定设备发布候选包。[阶段 D.2 定向发布候选包](阶段D.2定向发布候选包.md)

## 设备查询与下载

设备使用已固定证书指纹的 TLS 1.3 连接，发送 `Authorization: Bearer …` 和 `X-Credential-Id`。接收服务每次从配对注册表核对令牌和凭据状态，再用来源证书指纹、设备 ID、凭据 ID 与请求的项目 ID 查找候选。

| HTTPS POST | 请求和响应 |
| --- | --- |
| `/v1/delivery/query` | 发送 `projectId`、`after` 和 `limit`。按交付 ID 升序返回有效回执。第一页的 `after` 为空，续页使用上一页最后一个交付 ID。 |
| `/v1/delivery/lookup` | 发送 `projectId` 和 `deliveryId`。返回原回执，可用于续传前重新确认候选。 |
| `/v1/delivery/download` | 发送 `projectId`、`deliveryId`、`packageSha256`、`offset` 和 `length`。每段最多 256 KiB，成功时返回 HTTP 206、范围与关联头以及原始 ZIP 字节。 |

每个请求还携带 `deliveryVersion`、`type` 和 `requestId`。服务端从回执绑定的构建快照读取并核对 ZIP 摘要、包大小、任务和规格绑定。重试同一字节范围时可重用请求 ID，每次重试都重新检查当前授权。越界项目或目标设备返回 `DELIVERY_NOT_FOUND`，越界片段返回 `DELIVERY_RANGE_INVALID`，摘要或快照绑定冲突返回 `DELIVERY_BINDING_MISMATCH`。[D.1 候选包交付契约](delivery-protocol/候选包交付契约.md)

## 撤销候选

在电脑控制台执行以下命令，使用新生成的小写 UUID 作为 `REQUEST_ID`。

```text
delivery revoke REQUEST_ID DELIVERY_ID
delivery show DELIVERY_ID
```

成功后返回 `delivery.revoked`。候选状态和撤销请求在同一 SQLite 事务中提交，重启后重复该命令返回同一结果。若同一请求 ID 改为另一交付 ID，返回 `REQUEST_ID_CONFLICT`。

候选撤销或到期后从有效列表消失，目标设备直接查询或请求字节时分别收到 `DELIVERY_REVOKED` 或 `DELIVERY_EXPIRED`。使用已撤销的配对凭据请求时收到 `DEVICE_REVOKED`。重新配对签发新凭据，原候选仍绑定原凭据。撤销对之后授权的请求生效。

## 复现验收

```powershell
python scripts/verify-stage-d3.py
python scripts/verify-stage-d3.py --android --serial emulator-5554 `
  --qemu "$env:LOCALAPPDATA/AndroidPluginAgent-C4/qemu-runtime/qemu-system-x86_64.exe" `
  --image "$env:LOCALAPPDATA/AndroidPluginAgent-C4/image"
```

桌面回归启动真实接收进程和 TLS 连接，覆盖分页、原字节及摘要、服务重启、另一设备和项目、缺少或错配凭据、非法范围、快照损坏、候选撤销、配对撤销和回执过期。模拟器通过宿主完成配对，验收 APK 使用已保存的配对凭据在接收服务重启后实际查询并分段读取 C.4 构建的 Quick Notes ZIP，核对 C.7 登记的 SHA-256。设备结果见 [Android 验证记录](android-app/验证记录.md)。
