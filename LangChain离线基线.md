# LangChain 阶段 1 离线基线

## 模型回放

在仓库根目录执行 `python scripts/verify-langchain-baseline.py`。脚本用固定 ID、合成需求和 `MockProvider` 重放直接审阅、需求澄清、自定义回答及一次失败后的修复补丁，无需模型凭据。它比较 [v1 夹具](scripts/fixtures/langchain-offline-v1.json) 中的提示词版本、角色顺序、系统提示词 SHA-256、序列化用户输入、候选、校验产物、用量与账务字段。比较时忽略实际耗时和 mock 原始 JSON 内容摘要。草案字段的原始序列化顺序可能随 Python 哈希种子变化。

阶段 2 可用同一夹具比较旧实现和草案链。需要审阅预期差异时，以 `--capture` 写到单独的临时文件再对比。

## Windows x64 复验

以下命令从仓库根目录运行。联网机器用 Python 3.12 x64 从锁定清单下载 wheel，然后将 wheel 目录复制到离线构建机。离线安装用干净虚拟环境。打包脚本复制基础 Python 运行时并从同一清单安装，再执行 `pip check`。

```powershell
py -3.12 -m pip download --only-binary=:all: -r scripts/requirements-desktop-console.txt -d desktop-release/wheels
py -3.12 -m venv desktop-release/baseline-venv
$python = (Resolve-Path 'desktop-release/baseline-venv/Scripts/python.exe').Path
& $python -m pip --isolated install --no-index --only-binary=:all: --find-links desktop-release/wheels -r scripts/requirements-desktop-console.txt
& $python -m pip --isolated check
& $python scripts/verify-langchain-baseline.py
.\scripts\package-desktop-console.ps1 -Python $python -Wheelhouse desktop-release/wheels
```

将生成的 ZIP 解压到仓库外的可写目录。双击 `启动插件工坊.bat`，确认标题为「插件工坊」，然后从同一解压目录运行包内解释器。

```powershell
.\runtime\python.exe -I -m pip check
.\runtime\python.exe -E -s scripts/model_cli.py smoke --provider mock --model fixture-v1 --budget-nano-usd 25000000
.\runtime\python.exe -E -s scripts/verify-langchain-baseline.py
```

## 验收结果

2026-12-08，在 Windows 11 x64（构建号 26300）测量。从实际 `.bat` 启动到出现「插件工坊」主窗口为启动耗时。每次重新创建 GUI 进程并关闭窗口后再测下一次，未清理系统磁盘缓存。启动与 mock 均使用解压目录中的解释器，环境仅保留系统路径并禁用 Python 用户包。

| ZIP | 内置 Python | ZIP 大小 | 解压后首次启动 | 5 次启动中位数（逐次耗时，毫秒） |
| --- | --- | ---: | ---: | --- |
| 已有旧包 | 3.15.0 | 57,694,219 字节 | 3.912 秒 | 333 毫秒（3912、810、319、333、298） |
| 旧版 `ec4d416` 用同一解释器重打 | 3.12.10 | 21,165,286 字节 | 4.042 秒 | 510 毫秒（4042、979、510、444、459） |
| 阶段 1 新包 | 3.12.10 | 28,939,690 字节 | 3.332 秒 | 337 毫秒（3332、849、329、334、337） |

同 Python 版本下，新包增加 7,774,404 字节（约 7.41 MiB）。启动数据记录本机样本，速度受系统缓存和测量条件影响。新包位于 `desktop-release/langchain-baseline/new/插件工坊电脑端-win-x64.zip`，SHA-256 为 `22e3052af4c1471f786217a58a82ee33d93225ce58b6087a3e135b211706eec4`。

- Windows x64 Python 3.12.10 干净虚拟环境从 34 个本地 wheel 安装通过，`pip check` 通过，Core `1.9.2` 的 `RunnableLambda` 可执行。
- 新 ZIP 在仓库外解压，实际启动器成功显示主窗口。包内 `pip check`、Core 导入、mock CLI 和四组模型回放均通过。
- Python 3.12 离线回归 B.2、B.3、B.5、B.6、B.7、C.3、C.6 通过。Android `:app:assembleDebug` 通过。本阶段使用本地 mock，未调用真实模型或运行 Android 设备验收。
