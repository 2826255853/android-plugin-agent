"""Run the complete desktop-to-Android candidate delivery acceptance matrix."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
DEFAULT_C4 = Path(os.environ.get("LOCALAPPDATA", "")) / "AndroidPluginAgent-C4"


def run(label: str, *command: str, retries: int = 0) -> None:
    for attempt in range(retries + 1):
        print(f"\n=== {label} ===", flush=True)
        try:
            subprocess.run(command, cwd=ROOT, check=True)
            return
        except subprocess.CalledProcessError:
            if attempt == retries:
                raise
            print(f"Retrying {label} once after an acceptance process failure.", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", default="emulator-5554")
    parser.add_argument("--qemu", type=Path,
                        default=DEFAULT_C4 / "qemu-runtime" / "qemu-system-x86_64.exe")
    parser.add_argument("--image", type=Path, default=DEFAULT_C4 / "image")
    args = parser.parse_args()
    if not args.serial.startswith("emulator-"):
        parser.error("Stage D.7 acceptance requires an Android emulator")
    if not args.qemu.is_file() or not args.image.is_dir():
        parser.error("C.4 QEMU and image are required for the registered Quick Notes build")

    python = sys.executable
    run("D.2 desktop publication and wrong-target regression", python,
        str(SCRIPTS / "verify-stage-d2.py"))
    run("D.3 desktop HTTPS wrong-device and wrong-project regression", python,
        str(SCRIPTS / "verify-stage-d3.py"))
    run("C.7 Quick Notes build, targeted publication, and receipt recovery", python,
        str(SCRIPTS / "verify-stage-d2.py"), "--android", "--serial", args.serial,
        "--qemu", str(args.qemu.resolve()), "--image", str(args.image.resolve()))
    run("D.4 emulator download, disconnect resume, and duplicate discovery", python,
        str(SCRIPTS / "verify-stage-d4.py"), "--serial", args.serial)
    run("D.5 emulator tamper rejection and cancelled import", python,
        str(SCRIPTS / "verify-stage-d5.py"), "--serial", args.serial, retries=1)
    run("D.6 emulator install, runtime, update, and failure recovery", python,
        str(SCRIPTS / "verify-stage-d6.py"), "--serial", args.serial, retries=1)
    run("Android native regression", python, str(SCRIPTS / "verify-stage15.py"),
        "--serial", args.serial)
    print("\nPASS Stage D.7 desktop-to-Android acceptance matrix", flush=True)


if __name__ == "__main__":
    main()
