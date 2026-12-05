# 阶段 B.4 结构化草案与能力检查

Android 发送需求后，由 Agent 判断是否有足够信息提出方案。目标明确时直接进入方案审阅，页面、字段等常规细节可由 Agent 拟定，用户可以在审阅时修改。目标不清楚或缺少会明显影响方案的决定时，Agent 用用户的语言问一个当前最重要的问题。会话在可折叠的「助手回复」中显示问题或方案说明，当前问题下方可以直接提交回答。通过检查的草案可在「查看插件方案」审阅，其中列出不支持的请求、原因和替代方案。

## 电脑端检查

- 请求使用 `spec-draft-v5`，包含当前需求、项目 ID、下一规格版本和宿主能力清单。后续请求包含上一轮草案和绑定事件的用户输入，回答还会附带上轮原问题。模型返回草案的全部业务字段，以及 `question` 和 `reply`。信息足够时填写 `reply` 作为面向用户的方案说明，需要澄清时填写 `question`，另一字段填 `null`。待决定的草案内容可用空目标、空数组或 `storesData: null` 表示。
- 模型输出上限为 12 KiB UTF-8 和 2048 个输出 token。电脑严格解析 JSON，并用自身的项目、版本、Schema 版本和 `draft` 状态覆盖模型提供的同名字段。下一版本按当前项目已确认版本计算。
- 电脑校验草案结构和问题格式。Agent 返回问题时，电脑先发布 `desktop.draft`，再发布绑定同一版本和 SHA-256 的 `desktop.question`。问题保存在对话事件中。进入审阅的草案须符合可确认规格规则，未知权限须附同名不支持项、原因和替代方案。不完整的审阅草案会触发 `MODEL_INVALID_OUTPUT`。
- 通过检查后，`desktop.review` 包含完整的草案 JSON、放在 `summary` 中的方案回复和有效期。回复最多 2,000 个 Unicode 码点，Android 按纯文本显示。不支持项用于审阅，宿主权限仍以能力白名单与 Android 授权为准。结构错误和字节超限分别发布 `MODEL_INVALID_OUTPUT`、`MODEL_OUTPUT_TOO_LARGE`，会话进入失败状态。
- 调用结算、草案事件、游标和会话状态用同一 SQLite 事务保存。旧版 B.3 留在处理中的候选在重启时重新检查一次，沿用原调用费用。Android 的回答往返见 [阶段 B.5](阶段B.5手机澄清与草案修订.md)，已确认版本保存见 [阶段 B.6](阶段B.6手机审阅与规格确认.md)。

## 复现

```powershell
python scripts/verify-stage-b4.py
python scripts/verify-stage-b3.py --android --serial emulator-5554
```

接收服务默认使用确定性模拟提供方。发送 `Save short notes locally with a list and editor. Keep notes after restart.` 可直接取得 Quick Notes 草案。在同一条需求末尾加上 ` Allow selecting a system contact.` 可审阅通讯录请求的原因和替代方案。其他输入进入模拟澄清流程。任意需求的语义判断由配置的 `openai` 或 `kakou` 提供方执行。桌面回归覆盖简短明确需求直接审阅、问候语触发自然追问、回答关联和不完整审阅结果的拒绝。 [模型配置](阶段B.2模型适配与验证.md) · [Android 验证记录](android-app/验证记录.md)
