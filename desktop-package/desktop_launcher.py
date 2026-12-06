from __future__ import annotations

import os
import runpy
import sys
import traceback
from pathlib import Path


def startup_log_path() -> Path:
    local_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_data) if local_data else Path.home() / "AppData" / "Local"
    return base / "PluginWorkshop" / "logs" / "desktop-console-startup.log"


def write_startup_error(log_path: Path, detail: str) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(detail, encoding="utf-8")


def show_startup_error(message: str) -> None:
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, "插件工坊启动失败", 0x10)
    except (AttributeError, OSError):
        pass


def main() -> None:
    package_root = Path(__file__).resolve().parent
    console_script = package_root / "scripts" / "desktop_console.py"
    log_path = startup_log_path()
    try:
        if not console_script.is_file():
            raise FileNotFoundError(f"找不到控制台程序：{console_script}")
        sys.path.insert(0, str(console_script.parent))
        runpy.run_path(str(console_script), run_name="__main__")
    except Exception:
        detail = traceback.format_exc()
        try:
            write_startup_error(log_path, detail)
            log_message = f"\n\n详细日志：{log_path}"
        except OSError as error:
            log_message = f"\n\n无法写入启动日志：{error}"
        show_startup_error(f"插件工坊无法启动。{log_message}\n\n{detail.splitlines()[-1]}")


if __name__ == "__main__":
    main()
