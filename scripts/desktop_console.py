"""Windows test console for the Android plugin host."""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tkinter as tk
from argparse import ArgumentTypeError
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
from pathlib import Path
from queue import Empty, Queue
from time import monotonic
from tkinter import filedialog, messagebox, ttk
from uuid import uuid4

from desktop_receiver import lan_address, publish_from_console, revoke_from_console, running_receiver
from message_protocol import UUID
from model_boundary import MODELS
from plugin_delivery import DeliveryError, export_artifact
from project_history import DEFAULT_SPEC_STORE, project_history, project_ids
from task_runtime import DEFAULT_STORE, TaskStore
from workflows.draft import DEFAULT_DRAFT_WORKFLOW, DRAFT_WORKFLOWS
from workflows.patch import DEFAULT_GENERATION_WORKFLOW, PRODUCTION_WORKFLOWS
from workflows.dialogue_graph import DEFAULT_DIALOGUE_WORKFLOW, DIALOGUE_WORKFLOWS

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
TESTS = {
    "A.2 / A.3  接收服务与持久收件箱": ("verify-stage-a2.py", (), False),
    "A.5  模拟器配对与消息恢复": ("verify-stage-a5.py", (), True),
    "B.8  模拟器对话与规格确认": ("verify-stage-b8.py", ("--android",), True),
    "C.7  电脑端构建与产物登记": ("verify-stage-c7.py", (), False),
    "D.7  模拟器端到端交付": ("verify-stage-d7.py", (), True),
}
ERRORS = {
    "RECEIVER_ALREADY_RUNNING": "接收服务已由另一个窗口或命令行启动",
    "PAIRING_EXPIRED": "申请已过期或已处理，请重新发起配对",
    "BUILD_NOT_AVAILABLE": "构建尚未满足候选包发布条件",
    "BUILD_RETRY_NOT_ALLOWED": "所选任务当前无法重新构建，请刷新构建记录",
    "COST_LIMIT": "任务剩余构建预算不足",
    "DEVICE_REVOKED": "设备配对已撤销，请重新配对",
    "DELIVERY_NOT_FOUND": "找不到该候选包",
    "DELIVERY_DESTINATION_EXISTS": "目标文件已存在，请选择新的文件名",
    "MODEL_CONFIG_INVALID": "模型或项目预算无效",
    "DRAFT_WORKFLOW_DEPENDENCY_MISSING": "请先安装 scripts/requirements-desktop-console.txt 中的桌面依赖",
    "DIALOGUE_GRAPH_DEPENDENCY_MISSING": "请先安装 scripts/requirements-desktop-console.txt 中的桌面依赖",
    "GENERATION_WORKFLOW_DEPENDENCY_MISSING": "请先安装 scripts/requirements-desktop-console.txt 中的桌面依赖",
}
DEVICE_STATUS = {"paired": "已配对", "expired": "已到期", "revoked": "已撤销"}
BACKGROUND = "#f8f7fc"
INK = "#211c36"
MUTED = "#625c74"
ACCENT = "#624ae5"
SURFACE_LOW = "#f4f1fa"
SURFACE_HIGH = "#eeebf6"
OUTLINE = "#e5e0f0"
FONT = "Microsoft YaHei UI"


def local_addresses():
    addresses = {"127.0.0.1"}
    try:
        interfaces = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return tuple(addresses)
    for interface in interfaces:
        try:
            addresses.add(lan_address(interface[4][0]))
        except ArgumentTypeError:
            pass
    return ("127.0.0.1", *sorted(addresses - {"127.0.0.1"}))


def details_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


class DesktopConsole:
    def __init__(self, root: tk.Tk, task_store: Path = DEFAULT_STORE):
        self.root = root
        self.task_store = task_store.resolve()
        self.work = ThreadPoolExecutor(max_workers=1, thread_name_prefix="console")
        self.tests = ThreadPoolExecutor(max_workers=1, thread_name_prefix="verification")
        self.output = Queue(maxsize=500)
        self.receiver_context = None
        self.server = None
        self.connection_qr_window = None
        self.operation = self.refresh = self.test_run = None
        self.build_project = None
        self.active = self.closing = False
        self.next_refresh = 0.0
        self.devices = {}
        self.pending = {}
        self.messages = {}
        self.builds = {}
        self.rows = {}
        self.targets = {}
        self.connection_controls = []
        self.running_buttons = []
        self.address = tk.StringVar(value="127.0.0.1")
        self.port = tk.StringVar(value="8443")
        self.provider = tk.StringVar(value="mock")
        self.draft_workflow = tk.StringVar(value=DEFAULT_DRAFT_WORKFLOW)
        self.dialogue_workflow = tk.StringVar(value=DEFAULT_DIALOGUE_WORKFLOW)
        self.generation_workflow = tk.StringVar(value=DEFAULT_GENERATION_WORKFLOW)
        self.budget = tk.StringVar()
        self.host_update_apk = tk.StringVar()
        self.endpoint = tk.StringVar(value="—")
        self.phone_endpoint = tk.StringVar(value="—")
        self.fingerprint = tk.StringVar(value="—")
        self.code = tk.StringVar(value="—")
        self.code_expiry = tk.StringVar(value="生成配对码后，在 Android 端提交申请。")
        self.service_state = tk.StringVar(value="接收服务已停止")
        self.feedback = tk.StringVar(value="可先启动接收服务，或直接运行自动化验证。")
        self.project = tk.StringVar()
        self.target = tk.StringVar()
        self.delivery = tk.StringVar()
        self.serial = tk.StringVar(value=os.environ.get("ANDROID_SERIAL", "emulator-5554"))
        self.test_case = tk.StringVar(value=next(iter(TESTS)))
        self.test_state = tk.StringVar(value="就绪")
        self.root.title("插件工坊")
        self.root.geometry("1120x760")
        self.root.minsize(970, 660)
        self.root.configure(background=BACKGROUND)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.style()
        self.build_ui()
        self.project.trace_add("write", lambda *_: self.update_controls())
        self.update_controls()
        self.root.after(100, self.tick)

    def style(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", font=(FONT, 10), foreground=INK)
        style.configure("TFrame", background=BACKGROUND)
        style.configure("TLabel", background=BACKGROUND, foreground=INK)
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Section.TLabel", font=(FONT, 12, "bold"))
        style.configure("Code.TLabel", font=("Consolas", 24, "bold"), foreground=ACCENT)
        style.configure("TButton", padding=(10, 6), background="#ffffff", bordercolor=OUTLINE)
        style.map("TButton", background=[("pressed", SURFACE_HIGH), ("active", SURFACE_LOW)])
        style.configure("Accent.TButton", padding=(11, 6), background=ACCENT, foreground="#ffffff", bordercolor=ACCENT)
        style.map("Accent.TButton", background=[("disabled", SURFACE_HIGH), ("pressed", "#4f3ac7"), ("active", "#563fd2")],
                  foreground=[("disabled", MUTED)])
        style.configure("TNotebook", background=BACKGROUND, borderwidth=0, tabmargins=(0, 0, 0, 0))
        style.configure("TNotebook.Tab", padding=(18, 10), background=SURFACE_LOW, foreground=MUTED)
        style.map("TNotebook.Tab", background=[("selected", "#ffffff")], foreground=[("selected", ACCENT)])
        style.configure("Treeview", rowheight=31, background="#ffffff", fieldbackground="#ffffff", bordercolor=OUTLINE)
        style.configure("Treeview.Heading", padding=(8, 7), background=SURFACE_LOW, font=(FONT, 9, "bold"))
        style.map("Treeview", background=[("selected", "#ede8ff")], foreground=[("selected", "#3d29a9")])
        style.configure("TEntry", fieldbackground="#ffffff", bordercolor=OUTLINE, padding=5)
        style.configure("TCombobox", fieldbackground="#ffffff", background="#ffffff", bordercolor=OUTLINE, padding=4)

    def build_ui(self):
        header = tk.Frame(self.root, bg=BACKGROUND, padx=27, pady=16)
        header.pack(fill="x")
        line = tk.Frame(header, bg=BACKGROUND)
        line.pack(fill="x", pady=(3, 0))
        tk.Label(line, text="插件工坊", bg=BACKGROUND, fg=INK, font=(FONT, 20, "bold")).pack(side="left")
        tk.Label(line, textvariable=self.service_state, bg="#ede8ff", fg="#3d29a9",
                 padx=12, pady=5, font=(FONT, 9, "bold")).pack(side="right")
        ttk.Label(self.root, textvariable=self.feedback, style="Muted.TLabel", padding=(26, 3, 26, 11),
                  wraplength=850).pack(side="bottom", fill="x")
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=24, pady=(4, 8))
        for label, create in (
            ("连接与配对", self.connection_page), ("收件箱", self.inbox_page),
            ("项目与交付", self.delivery_page), ("自动化验证", self.tests_page),
        ):
            page = ttk.Frame(self.notebook, padding=(7, 12))
            self.notebook.add(page, text=label)
            create(page)

    def bar(self, parent):
        bar = ttk.Frame(parent)
        bar.pack(fill="x", pady=(0, 8))
        return bar

    def label(self, parent, text, *, section=False):
        ttk.Label(parent, text=text, style="Section.TLabel" if section else "Muted.TLabel").pack(
            anchor="w", pady=(2, 6))

    def button(self, bar, label, action, *, accent=False, receiver=False):
        button = ttk.Button(bar, text=label, command=action, style="Accent.TButton" if accent else "TButton")
        button.pack(side="left", padx=(0, 7))
        if receiver:
            self.running_buttons.append(button)
        return button

    def field(self, bar, label, variable, width, *, choices=None, readonly=False):
        ttk.Label(bar, text=label).pack(side="left", padx=(0, 5))
        if choices is None:
            field = ttk.Entry(bar, textvariable=variable, width=width, state="readonly" if readonly else "normal")
        else:
            field = ttk.Combobox(bar, textvariable=variable, width=width, values=choices,
                                 state="readonly" if readonly else "normal")
        field.pack(side="left", padx=(0, 12))
        return field

    def copy_field(self, bar, label, variable, width):
        self.field(bar, label, variable, width, readonly=True)
        self.button(bar, "复制", lambda: self.copy(variable.get()))

    def table(self, parent, columns, height, *, expand=False):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=expand, pady=(0, 8))
        tree = ttk.Treeview(frame, columns=list(range(len(columns))), show="headings", selectmode="browse", height=height)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        for index, (label, width) in enumerate(columns):
            tree.heading(index, text=label, anchor="w")
            tree.column(index, width=width, minwidth=min(width, 70), anchor="w")
        return tree

    def text_area(self, parent, height, *, dark=False):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True, pady=(0, 6))
        area = tk.Text(frame, height=height, wrap="word", state="disabled", relief="flat", padx=12, pady=8,
                       font=("Consolas" if dark else FONT, 10), background="#132a3c" if dark else "#ffffff",
                       foreground="#d9ede8" if dark else INK)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=area.yview)
        area.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        area.pack(side="left", fill="both", expand=True)
        return area

    def write(self, area, text, *, append=False):
        if not append and area.get("1.0", "end-1c") == text:
            return
        follow = area.yview()[1] >= 0.99
        area.configure(state="normal")
        if not append:
            area.delete("1.0", "end")
        area.insert("end", text)
        if append:
            lines = int(area.index("end").split(".")[0])
            if lines > 3002:
                area.delete("1.0", f"{lines - 3000}.0")
            if follow:
                area.see("end")
        area.configure(state="disabled")

    def connection_page(self, page):
        row = self.bar(page)
        self.connection_controls = [
            self.field(row, "监听 IPv4", self.address, 15, choices=local_addresses()),
            self.field(row, "端口", self.port, 6),
            self.field(row, "模型", self.provider, 9, choices=tuple(MODELS), readonly=True),
            self.field(row, "项目预算（nano USD）", self.budget, 12),
        ]
        self.start_button = self.button(row, "启动服务", self.start, accent=True)
        self.stop_button = self.button(row, "停止", self.stop, receiver=True)
        row = self.bar(page)
        self.connection_controls.extend((
            self.field(row, "宿主更新 APK（可选）", self.host_update_apk, 48),
            self.button(row, "选择 APK", self.choose_host_update),
        ))
        row = self.bar(page)
        self.connection_controls.extend((
            self.field(row, "草案工作流", self.draft_workflow, 12, choices=DRAFT_WORKFLOWS, readonly=True),
            self.field(row, "对话编排", self.dialogue_workflow, 12, choices=DIALOGUE_WORKFLOWS, readonly=True),
            self.field(row, "生成与修复工作流", self.generation_workflow, 12, choices=PRODUCTION_WORKFLOWS, readonly=True),
        ))
        row = self.bar(page)
        self.copy_field(row, "电脑地址", self.endpoint, 25)
        self.copy_field(row, "Android 地址", self.phone_endpoint, 25)
        self.button(row, "显示连接二维码", self.show_connection_qr, receiver=True)
        self.copy_field(self.bar(page), "证书 SHA-256", self.fingerprint, 65)
        row = self.bar(page)
        self.button(row, "生成配对码", lambda: self.receiver_action("已生成配对码", "open_pairing"), receiver=True)
        self.button(row, "复制配对码", lambda: self.copy(self.code.get()))
        ttk.Label(row, textvariable=self.code, style="Code.TLabel").pack(side="left", padx=(2, 16))
        ttk.Label(row, textvariable=self.code_expiry, style="Muted.TLabel").pack(side="left")
        row = self.bar(page)
        ttk.Label(row, text="待审批申请", style="Section.TLabel").pack(side="left", padx=(0, 12))
        self.approve_button = self.button(row, "批准所选申请", lambda: self.decide(True), accent=True, receiver=True)
        self.reject_button = self.button(row, "拒绝", lambda: self.decide(False), receiver=True)
        self.pending_tree = self.table(page, (("设备名称", 180), ("设备 ID", 270), ("到期时间", 165)), 2)
        self.pending_tree.bind("<<TreeviewSelect>>", lambda _: self.show_pending())
        self.pending_fingerprint = tk.StringVar(value="—")
        self.copy_field(self.bar(page), "申请设备指纹", self.pending_fingerprint, 65)
        row = self.bar(page)
        ttk.Label(row, text="设备", style="Section.TLabel").pack(side="left", padx=(0, 12))
        self.revoke_button = self.button(row, "撤销所选设备", self.revoke_device, receiver=True)
        self.device_tree = self.table(page, (("设备名称", 180), ("设备 ID", 270), ("状态", 90), ("有效期", 165)),
                                      2, expand=True)
        self.device_tree.bind("<<TreeviewSelect>>", lambda _: self.update_controls())

    def inbox_page(self, page):
        row = self.bar(page)
        self.inbox_title = tk.StringVar(value="已接收 0 条")
        ttk.Label(row, textvariable=self.inbox_title, style="Section.TLabel").pack(side="left", padx=(0, 12))
        self.button(row, "清空收件箱", self.clear_inbox, receiver=True)
        self.inbox_tree = self.table(page, (("项目 ID", 225), ("接收时间", 185), ("消息预览", 470)), 7)
        self.inbox_tree.bind("<<TreeviewSelect>>", lambda _: self.show_message())
        self.label(page, "消息正文", section=True)
        self.message_body = self.text_area(page, 8)

    def delivery_page(self, page):
        row = self.bar(page)
        self.project_box = self.field(row, "项目 ID", self.project, 32, choices=())
        self.project_box.bind("<<ComboboxSelected>>", lambda _: self.read_history())
        self.project_box.bind("<Return>", lambda _: self.read_history())
        self.button(row, "刷新项目列表", self.read_projects)
        self.button(row, "查看构建", self.read_history, accent=True)
        self.button(row, "模型用量", self.model_ledger, receiver=True)
        self.history_note = tk.StringVar(value="选择项目或输入项目 ID")
        ttk.Label(page, textvariable=self.history_note, style="Muted.TLabel").pack(anchor="w", pady=(0, 6))
        self.label(page, "服务运行时会自动生成、构建、测试并修复已确认任务；此处可查看结果。")
        self.build_tree = self.table(page, (("规格版本", 95), ("任务 ID", 290), ("构建 ID", 82), ("结果", 220)), 4)
        self.build_tree.bind("<<TreeviewSelect>>", lambda _: self.show_build())
        row = self.bar(page)
        self.target_box = self.field(row, "目标设备", self.target, 28, choices=(), readonly=True)
        self.target_box.bind("<<ComboboxSelected>>", lambda _: self.update_controls())
        self.build_button = self.button(row, "运行隔离构建", self.run_build)
        self.retry_build_button = self.button(row, "重新构建", self.retry_build)
        self.publish_button = self.button(row, "发布所选构建", self.publish, accent=True, receiver=True)
        self.export_button = self.button(row, "导出 ZIP", self.export_zip)
        row = self.bar(page)
        self.field(row, "候选 ID", self.delivery, 37)
        self.button(row, "查询候选", self.show_delivery, receiver=True)
        self.button(row, "撤销候选", self.revoke_delivery, receiver=True)
        self.delivery_detail = self.text_area(page, 6)

    def tests_page(self, page):
        self.log_page = page
        row = self.bar(page)
        self.emulator_button = self.button(row, "启动模拟器并安装调试版", self.launch_emulator)
        self.field(row, "模拟器序列号", self.serial, 18)
        row = self.bar(page)
        self.field(row, "验证项目", self.test_case, 40, choices=tuple(TESTS), readonly=True)
        self.run_button = self.button(row, "运行验证", self.run_verification, accent=True)
        ttk.Label(row, textvariable=self.test_state, style="Section.TLabel").pack(side="left", padx=5)
        self.label(page, "A.5 / B.8 / D.7 需要已启动并解锁的模拟器。D.7 还需要 C.4 的 QEMU 与镜像。")
        self.test_log = self.text_area(page, 16, dark=True)

    def copy(self, value):
        if value and value != "—":
            self.root.clipboard_clear()
            self.root.clipboard_append(value)
            self.feedback.set("已复制到剪贴板")

    def set_rows(self, tree, rows):
        if self.rows.get(tree) == rows:
            return
        selected = tree.selection()
        scroll = tree.yview()[0]
        tree.delete(*tree.get_children())
        for key, values in rows.items():
            tree.insert("", "end", iid=key, values=values)
        if selected and selected[0] in rows:
            tree.selection_set(selected[0])
        tree.yview_moveto(scroll)
        self.rows[tree] = rows

    @staticmethod
    def selected(tree):
        return next(iter(tree.selection()), "")

    def update_controls(self):
        busy = self.operation is not None or self.closing
        running = self.active and not busy
        for control in self.running_buttons:
            control.configure(state="normal" if running else "disabled")
        for control in self.connection_controls:
            control.state(["disabled" if self.active or busy else "!disabled"])
        self.start_button.configure(state="disabled" if self.active or busy else "normal")
        has_pending = self.selected(self.pending_tree) in self.pending
        for button in (self.approve_button, self.reject_button):
            button.configure(state="normal" if running and has_pending else "disabled")
        device = self.devices.get(self.selected(self.device_tree), {})
        self.revoke_button.configure(state="normal" if running and device.get("status") == "paired" else "disabled")
        build = self.builds.get(self.selected(self.build_tree), {})
        current = self.project.get().strip() == build.get("projectId")
        available = current and bool(build.get("packageSha256"))
        buildable = current and build.get("taskStatus") == "ready" and not self.test_run and not busy
        self.build_button.configure(state="normal" if buildable else "disabled")
        self.retry_build_button.configure(state="normal" if current and build.get("canRetry") and not busy else "disabled")
        self.export_button.configure(state="normal" if available and not busy else "disabled")
        self.publish_button.configure(state="normal" if running and available and self.target.get() in self.targets else "disabled")
        for control in (self.run_button, self.emulator_button):
            control.configure(state="disabled" if self.test_run or self.closing else "normal")

    def submit(self, label, action, done=None):
        if self.operation is not None or self.closing:
            return
        self.feedback.set(f"{label}…")
        self.operation = (self.work.submit(action), label, done)
        self.update_controls()

    def start(self):
        try:
            bind = lan_address(self.address.get().strip())
            port = int(self.port.get())
            if not 0 <= port <= 65535:
                raise ValueError
        except (ArgumentTypeError, ValueError):
            self.feedback.set("请输入专用 IPv4 地址或 127.0.0.1，端口范围为 0–65535")
            return
        provider = self.provider.get()
        try:
            budget = int(self.budget.get()) if self.budget.get().strip() else None
            if provider != "mock" and budget is None:
                raise ValueError
        except ValueError:
            self.feedback.set("项目预算须为整数，真实模型必须明确填写预算")
            return
        apk = self.host_update_apk.get().strip()
        draft_workflow = self.draft_workflow.get()
        dialogue_workflow = self.dialogue_workflow.get()
        generation_workflow = self.generation_workflow.get()
        self.submit("启动接收服务",
                    lambda: self.start_receiver(bind, port, provider, budget, Path(apk) if apk else None,
                                                draft_workflow, generation_workflow, dialogue_workflow),
                    self.started)

    def choose_host_update(self):
        apk = filedialog.askopenfilename(parent=self.root, filetypes=[("Android APK", "*.apk")])
        if apk:
            self.host_update_apk.set(apk)

    def start_receiver(self, bind, port, provider, budget, host_update_apk, draft_workflow=DEFAULT_DRAFT_WORKFLOW,
                       generation_workflow=DEFAULT_GENERATION_WORKFLOW,
                       dialogue_workflow=DEFAULT_DIALOGUE_WORKFLOW):
        context = running_receiver(bind, port, model_provider=provider, model_budget_nano_usd=budget,
                                   generation_task_store=self.task_store, host_update_apk=host_update_apk,
                                   draft_workflow=draft_workflow, generation_workflow=generation_workflow,
                                   dialogue_workflow=dialogue_workflow)
        self.server = context.__enter__()
        self.receiver_context = context
        return self.server.server_address, self.server.receiver.fingerprint

    def started(self, result):
        (host, port), fingerprint = result
        phone_host = "10.0.2.2" if host == "127.0.0.1" else host
        self.endpoint.set(f"https://{host}:{port}")
        self.phone_endpoint.set(f"https://{phone_host}:{port}")
        self.fingerprint.set(fingerprint)
        self.active = True
        update = self.server.host_update
        suffix = f"  ·  宿主更新 {update.metadata['versionName']}" if update is not None else ""
        self.service_state.set(f"监听中  ·  {host}:{port}{suffix}")

    def show_connection_qr(self):
        if self.connection_qr_window is not None and self.connection_qr_window.winfo_exists():
            self.connection_qr_window.lift()
            return
        try:
            import segno
        except ModuleNotFoundError:
            self.feedback.set("显示二维码前，请运行 python -m pip install -r scripts/requirements-desktop-console.txt")
            return

        address = self.phone_endpoint.get()
        payload = f"plugin-workshop-desktop:v1|{address}|{self.fingerprint.get()}"
        png = BytesIO()
        segno.make_qr(payload, error="m").save(png, kind="png", scale=7)

        window = tk.Toplevel(self.root)
        self.connection_qr_window = window
        window.title("连接二维码")
        window.transient(self.root)
        window.resizable(False, False)
        window.bind("<Escape>", lambda _: window.destroy())
        window.qr_image = tk.PhotoImage(master=window, data=png.getvalue(), format="png")
        ttk.Label(window, text="在 Android 的「连接电脑」中扫描", padding=(12, 12, 12, 4)).pack()
        ttk.Label(window, image=window.qr_image).pack(padx=12)
        ttk.Label(window, text=address, padding=(12, 4, 12, 12)).pack()

    def stop_receiver(self):
        if self.receiver_context is not None:
            context, self.receiver_context = self.receiver_context, None
            self.server = None
            context.__exit__(None, None, None)

    def stop(self):
        self.submit("停止接收服务", self.stop_receiver, self.stopped)

    def stopped(self, _):
        self.active = False
        if self.connection_qr_window is not None and self.connection_qr_window.winfo_exists():
            self.connection_qr_window.destroy()
        self.connection_qr_window = None
        self.service_state.set("接收服务已停止")
        for field in (self.endpoint, self.phone_endpoint, self.fingerprint):
            field.set("—")
        self.apply_snapshot((None, [], [], []))

    def snapshot(self):
        receiver = self.server.receiver
        return receiver.active_pairing_code(), receiver.list_pending(), receiver.list_devices(), receiver.inbox()

    @staticmethod
    def local_time(value):
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M:%S")

    def apply_snapshot(self, snapshot):
        code, pending, devices, messages = snapshot
        self.code.set(code[0] if code else "—")
        self.code_expiry.set("有效至 " + code[1].astimezone().strftime("%H:%M:%S") if code else "当前没有可用配对码")
        self.pending = {item["requestId"]: item for item in pending}
        self.devices = {item["deviceId"]: item for item in devices}
        self.messages = {item["messageId"]: item for item in reversed(messages)}
        self.set_rows(self.pending_tree, {key: (item["deviceName"], item["deviceId"], self.local_time(item["expiresAt"]))
                                          for key, item in self.pending.items()})
        self.set_rows(self.device_tree, {key: (item["deviceName"], key, DEVICE_STATUS[item["status"]],
                                              self.local_time(item["credentialExpiresAt"]))
                                         for key, item in self.devices.items()})
        self.set_rows(self.inbox_tree, {key: (item["projectId"], self.local_time(item["receivedAt"]),
                                             " ".join(item["body"].split())[:110])
                                        for key, item in self.messages.items()})
        self.inbox_title.set(f"已接收 {len(messages)} 条")
        targets = {f'{item["deviceName"]} · {key}': item for key, item in self.devices.items() if item["status"] == "paired"}
        if targets != self.targets:
            self.targets = targets
            self.target_box.configure(values=tuple(targets))
            if self.target.get() not in targets:
                self.target.set(next(iter(targets)) if len(targets) == 1 else "")
        self.show_pending()
        self.show_message()

    def receiver_action(self, label, method, *args, done=None):
        if self.active:
            self.submit(label, lambda: getattr(self.server.receiver, method)(*args), done)

    def show_pending(self):
        item = self.pending.get(self.selected(self.pending_tree), {})
        self.pending_fingerprint.set(item.get("clientKeyFingerprint", "—"))
        self.update_controls()

    def decide(self, approved):
        request = self.selected(self.pending_tree)
        if request in self.pending:
            self.receiver_action("批准申请" if approved else "拒绝申请", "decide", request, approved)

    def revoke_device(self):
        device = self.devices.get(self.selected(self.device_tree))
        if device and messagebox.askyesno("撤销配对", f'撤销 {device["deviceName"]} 的配对？', parent=self.root):
            self.receiver_action("撤销配对", "revoke", device["deviceId"], "user_requested")

    def show_message(self):
        item = self.messages.get(self.selected(self.inbox_tree))
        self.write(self.message_body, item["body"] if item else "")

    def clear_inbox(self):
        if self.messages and messagebox.askyesno("清空收件箱", "删除收件箱中保存的全部消息？", parent=self.root):
            self.receiver_action("清空收件箱", "clear_inbox")

    def read_projects(self):
        received_projects = {item["projectId"] for item in self.messages.values()}
        self.submit("刷新项目列表",
                    lambda: sorted(received_projects.union(project_ids(DEFAULT_SPEC_STORE, self.task_store))),
                    self.show_projects)

    def show_projects(self, projects):
        self.project_box.configure(values=projects)
        if projects and not self.project.get():
            self.project.set(projects[0])
        if not projects:
            self.feedback.set("暂无项目，可在 Android 端发送需求，或输入已知项目 ID")

    def read_history(self):
        project = self.project.get().strip()
        if not project:
            self.feedback.set("请输入或选择项目 ID")
            return
        self.submit("查询构建历史", lambda: project_history(project, DEFAULT_SPEC_STORE, self.task_store), self.show_history)

    def show_history(self, history):
        self.builds = {}
        rows = {}
        for spec in reversed(history["versions"]):
            for task in reversed(spec["tasks"]):
                builds = list(reversed(task["builds"])) or [{}]
                for build in builds:
                    key = f'{task["taskId"]}:{build.get("buildId", "")}'
                    self.builds[key] = {"projectId": history["projectId"], "specVersion": spec["version"],
                                        "taskId": task["taskId"], "taskStatus": task["status"], "stopCode": task["stopCode"],
                                        "canRetry": task["retryBuildId"] is not None and task["retryBuildId"] == build.get("buildId"),
                                        **build}
                    rows[key] = (spec["version"], task["taskId"], build.get("buildId", "—"),
                                 "构建成功" if build.get("ok") else build.get("code") or task["status"])
        self.history_note.set(f'{history["projectId"]}  ·  已确认规格 {len(history["versions"])} 个  ·  任务或构建 {len(rows)} 项')
        self.set_rows(self.build_tree, rows)
        if rows and not self.selected(self.build_tree):
            self.build_tree.selection_set(next(iter(rows)))
        self.show_build()

    def show_build(self):
        item = self.builds.get(self.selected(self.build_tree))
        self.write(self.delivery_detail, details_text(item) if item else "")
        self.update_controls()

    def run_build(self):
        build = self.builds[self.selected(self.build_tree)]
        if self.project.get().strip() != build["projectId"]:
            return
        runtime = Path(os.environ["LOCALAPPDATA"]) / "AndroidPluginAgent-C4"
        qemu = runtime / "qemu-runtime" / "qemu-system-x86_64.exe"
        image = runtime / "image"
        if not (qemu.is_file() and image.is_dir()):
            self.feedback.set("请先按阶段 C.4 文档准备 QEMU 和隔离镜像")
            return
        self.build_project = build["projectId"]
        self.notebook.select(self.log_page)
        self.launch_test(f'隔离构建 · {build["projectId"]} · 规格 v{build["specVersion"]}',
                         self.python_command("plugin_generation.py", "--store", str(self.task_store), "run",
                                             build["taskId"], "--qemu", str(qemu), "--image", str(image),
                                             "--provider", self.provider.get(),
                                             "--generation-workflow", self.generation_workflow.get()))

    def retry_build(self):
        build = self.builds.get(self.selected(self.build_tree), {})
        project = self.project.get().strip()
        if project != build.get("projectId") or not build.get("canRetry"):
            return

        def queue():
            self.make_store().retry_build(build["taskId"])
            return project_history(project, DEFAULT_SPEC_STORE, self.task_store)

        def queued(history):
            if self.project.get().strip() == project:
                self.show_history(history)
            self.feedback.set("已排队重新构建，结果将回到手机原会话")

        self.submit("排队重新构建", queue, queued)

    def model_ledger(self):
        project = self.project.get().strip()
        if not project:
            self.feedback.set("请输入或选择项目 ID")
            return
        self.submit("查询模型用量", lambda: self.server.receiver.dialogue.model_ledger(project),
                    lambda result: self.write(self.delivery_detail, details_text(result)))

    def publish(self):
        build = self.builds[self.selected(self.build_tree)]
        if self.project.get().strip() != build["projectId"]:
            self.feedback.set("请先查询当前项目的构建")
            return
        target = self.targets[self.target.get()]
        if not messagebox.askyesno("发布候选包", f'将 {build["projectId"]} 的构建 {build["buildId"]} '
                                   f'发布给 {target["deviceName"]}（{target["deviceId"]}）？', parent=self.root):
            return
        self.submit("发布候选包", lambda: publish_from_console(
            self.server.receiver, str(uuid4()), build["projectId"], target["deviceId"], target["credentialId"],
            build["taskId"], str(build["buildId"]), build["packageSha256"]), self.show_receipt)

    def show_receipt(self, result):
        receipt = result.get("receipt", result)
        if "deliveryId" in receipt:
            self.delivery.set(receipt["deliveryId"])
        self.write(self.delivery_detail, details_text(result))

    def export_zip(self):
        build = self.builds[self.selected(self.build_tree)]
        if self.project.get().strip() != build["projectId"]:
            return
        output = filedialog.asksaveasfilename(parent=self.root, defaultextension=".zip",
                                              initialfile=f'{build["projectId"]}-{build["buildId"]}.zip',
                                              filetypes=[("ZIP 文件", "*.zip")])
        if not output:
            return
        self.submit("导出 ZIP", lambda: export_artifact(self.make_store(), build["packageSha256"], Path(output)),
                    lambda result: self.write(self.delivery_detail, details_text(result)))

    def make_store(self):
        return self.server.receiver.task_store if self.server else TaskStore(self.task_store)

    def delivery_id(self):
        value = self.delivery.get().strip()
        if not UUID.fullmatch(value):
            self.feedback.set("请输入有效的候选 ID")
            return None
        return value

    def show_delivery(self):
        if delivery_id := self.delivery_id():
            self.receiver_action("查询候选包", "show_delivery", delivery_id, done=self.show_receipt)

    def revoke_delivery(self):
        delivery_id = self.delivery_id()
        if delivery_id and messagebox.askyesno("撤销候选包", f"撤销候选 {delivery_id}？", parent=self.root):
            self.submit("撤销候选包", lambda: revoke_from_console(self.server.receiver, str(uuid4()), delivery_id),
                        self.show_receipt)

    def launch_emulator(self):
        self.launch_test("启动模拟器", ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                                       "-File", str(SCRIPTS / "launch-android-emulator.ps1")])

    def run_verification(self):
        script, flags, needs_emulator = TESTS[self.test_case.get()]
        args = list(flags)
        if needs_emulator:
            serial = self.serial.get().strip()
            if not re.fullmatch(r"emulator-\d+", serial):
                self.test_state.set("请输入模拟器序列号")
                return
            args.extend(("--serial", serial))
        self.launch_test(self.test_case.get(), self.python_command(script, *args))

    @staticmethod
    def python_command(script, *args):
        python = Path(sys.executable)
        if python.name.lower() == "pythonw.exe":
            python = python.with_name("python.exe")
        return [str(python), "-u", str(SCRIPTS / script), *args]

    def launch_test(self, label, command):
        if self.test_run or self.closing:
            self.test_state.set("已有操作正在运行")
            return
        self.test_state.set("运行中")
        self.write(self.test_log, f"{label}\n\n")
        self.test_run = self.tests.submit(self.run_process, command)
        self.update_controls()

    def run_process(self, command):
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        with subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                              errors="replace", creationflags=subprocess.CREATE_NO_WINDOW) as process:
            for line in process.stdout:
                self.output.put(line)
            return process.wait()

    def report_error(self, label, error):
        code = getattr(error, "code", None)
        if not code and getattr(error, "winerror", None) == 10048:
            code = "端口已被占用"
        if not code and getattr(error, "winerror", None) == 10049:
            code = "监听地址不属于当前电脑"
        if not code and isinstance(error, (ValueError, RuntimeError)) and re.fullmatch(r"[A-Z][A-Z_0-9]+", str(error)):
            code = str(error)
        code = code or "INTERNAL_ERROR"
        self.feedback.set(f"{label}失败 · {ERRORS.get(code, code)}")

    def tick(self):
        if self.refresh and self.refresh.done():
            try:
                self.apply_snapshot(self.refresh.result())
            except (OSError, sqlite3.Error) as error:
                self.report_error("自动刷新", error)
            self.refresh = None
        if self.operation and self.operation[0].done():
            job, label, done = self.operation
            self.operation = None
            try:
                result = job.result()
                if isinstance(result, dict) and result.get("type") == "delivery.error":
                    raise DeliveryError(result["code"])
                self.feedback.set(f"{label}完成")
                if done:
                    done(result)
            except Exception as error:
                self.report_error(label, error)
            self.next_refresh = 0
            self.update_controls()
        if self.active and not (self.refresh or self.operation or self.closing) and monotonic() >= self.next_refresh:
            self.refresh = self.work.submit(self.snapshot)
            self.next_refresh = monotonic() + 0.8
        lines = []
        while len(lines) < 200:
            try:
                lines.append(self.output.get_nowait())
            except Empty:
                break
        if lines:
            self.write(self.test_log, "".join(lines), append=True)
        if self.test_run and self.test_run.done() and self.output.empty():
            try:
                exit_code = self.test_run.result()
                self.test_state.set("运行成功" if exit_code == 0 else f"失败 · 退出码 {exit_code}")
            except OSError as error:
                self.test_state.set("启动失败")
                self.write(self.test_log, f"无法启动测试进程（{error.winerror or error.errno}）\n", append=True)
            self.test_run = None
            self.update_controls()
        if self.build_project and not (self.test_run or self.operation or self.closing):
            project, self.build_project = self.build_project, None
            if self.project.get().strip() == project:
                self.read_history()
        if self.closing and self.close_job.done():
            self.work.shutdown()
            self.tests.shutdown()
            self.root.destroy()
            return
        self.root.after(100, self.tick)

    def close(self):
        if self.closing:
            return
        if self.test_run:
            messagebox.showinfo("验证进行中", "当前操作正在运行，请等待脚本完成并清理后再关闭窗口。", parent=self.root)
            return
        self.closing = True
        self.service_state.set("正在关闭")
        self.close_job = self.work.submit(self.stop_receiver)
        self.update_controls()


def main():
    root = tk.Tk()
    DesktopConsole(root)
    root.mainloop()


if __name__ == "__main__":
    main()
