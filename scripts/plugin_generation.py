"""Bounded static plugin generation and trusted package build.

No model, generated program, shell, browser or dependency installer is invoked.
Confirmed specifications use a legacy sample or the protocol-bounded generic profile.
"""

from __future__ import annotations

import argparse
import copy
import io
import html
import json
import re
import sqlite3
import sys
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from plugin_package import PackageError, build_package, validate_package, validate_source
from execution_isolation import SandboxConfig, run_isolated
from spec_workflow import SpecError, validate_spec
from task_runtime import DEFAULT_STORE, FILE_BYTES, TaskError, TaskStore, digest, encoded
from model_boundary import Config, MAX_PROJECT_BUDGET, MODELS, MockProvider
from openai_model import OpenAIProvider
from relay_model import RelayProvider
from workflows.patch import DEFAULT_GENERATION_WORKFLOW, PRODUCTION_WORKFLOWS, PatchWorkflow, PatchWorkflowError


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "desktop-generator" / "quick-notes-v1"
TEMPLATE_VERSION = "quick-notes-v1.0.0"
PROFILE = ROOT / "desktop-spec" / "examples" / "quick-notes-v1.json"
TEMPLATES = {
    "quick-notes": (TEMPLATE, TEMPLATE_VERSION, PROFILE),
    "manual-contacts": (
        ROOT / "desktop-generator" / "manual-contacts-v1",
        "manual-contacts-v1.0.0",
        ROOT / "desktop-spec" / "examples" / "manual-contacts-v1.json",
    ),
    "generic": (None, "protocol-v1", None),
}
STATIC_CHECKS = (
    "confirmed_spec_binding", "manifest_contract", "resource_integrity", "local_resource_references",
    "page_structure", "field_limits", "package_roundtrip",
)
INTERACTION_PASS = '<output id="c5-result">PASS</output>'


class GenerationError(ValueError):
    def __init__(self, code: str, path: str | None = None, check: str | None = None) -> None:
        super().__init__(code)
        self.code, self.path, self.check = code, path, check


def require(condition: Any, code: str, path: str | None = None, check: str | None = None) -> None:
    if not condition:
        raise GenerationError(code, path, check)


def _template_id(spec: dict[str, Any]) -> str:
    for template_id in ("quick-notes", "manual-contacts"):
        try:
            expected = json.loads(TEMPLATES[template_id][2].read_text(encoding="utf-8"))
            candidate = copy.deepcopy(spec)
            candidate.pop("revision", None)
            for key in ("projectId", "version", "status", "title"):
                candidate[key] = expected[key]
            if encoded(candidate) == encoded(expected):
                return template_id
        except (OSError, KeyError, TypeError, ValueError):
            pass
    return "generic"


def _profile(spec: dict[str, Any]) -> str:
    try:
        validate_spec(spec, require_confirmable=True)
    except (SpecError, ValueError, TypeError, RecursionError):
        raise GenerationError("INVALID_SPEC", check="confirmed_spec") from None
    require(spec["status"] == "confirmed", "SPEC_NOT_CONFIRMED", check="confirmed_spec")
    title = spec["title"]
    try:
        title_length = len(title.encode("utf-16-le")) // 2
    except UnicodeError:
        raise GenerationError("GENERATOR_TITLE_INVALID", check="manifest_name") from None
    require(1 <= title_length <= 64 and not any(ord(c) < 32 or ord(c) == 127 for c in title),
            "GENERATOR_TITLE_INVALID", check="manifest_name")
    template_id = _template_id(spec)
    require(len(spec["title"]) <= 64, "GENERATOR_TITLE_INVALID", check="manifest_name")
    if template_id == "generic":
        collections = spec["collections"]
        require(spec["storesData"] and len(collections) == 1
                and 1 <= len(collections[0]["fields"]) <= 16
                and any(field["required"] for field in collections[0]["fields"]),
                "GENERATOR_UNSUPPORTED_SPEC", check="protocol_profile")
        capabilities = {item["capability"] for item in spec["permissions"]}
        require({"data.read", "data.write"} <= capabilities
                and capabilities <= {"data.read", "data.write", "ui.toast"}
                and not spec["unsupportedItems"],
                "GENERATOR_UNSUPPORTED_SPEC", check="protocol_profile")
        workflow_text = " ".join(
            [flow["trigger"] for flow in spec["workflows"]]
            + [step for flow in spec["workflows"] for step in flow["steps"]]
        ).lower()
        require(not any(term in workflow_text for term in ("远程", "网络", "http", "上传", "下载")),
                "GENERATOR_UNSUPPORTED_SPEC", check="protocol_profile")
    return template_id


def generate_files(spec: dict[str, Any]) -> dict[str, bytes]:
    """Render a trusted baseline for the confirmed schema and workflow."""
    template_id = _profile(spec)
    if template_id == "generic":
        collection = spec["collections"][0]
        controls = []
        for field in collection["fields"]:
            label = html.escape(field["id"].replace("_", " ").title())
            required = " required" if field["required"] else ""
            if field["type"] == "boolean":
                control = f'<input id="{field["id"]}" type="checkbox"{required}>'
            else:
                input_type = "number" if field["type"] in {"integer", "number"} else "text"
                maximum = f' maxlength="{field["maxLength"]}"' if "maxLength" in field else ""
                bounds = (f' min="{field["minimum"]}"' if "minimum" in field else "")
                bounds += (f' max="{field["maximum"]}"' if "maximum" in field else "")
                step = ' step="1"' if field["type"] == "integer" else ""
                control = f'<input id="{field["id"]}" type="{input_type}"{step}{maximum}{bounds}{required}>'
            controls.append(f'<label for="{field["id"]}">{label}</label>{control}')
        page = f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'none'; base-uri 'none'; form-action 'none'; frame-src 'none'; object-src 'none">
<title>{html.escape(spec["title"], quote=True)}</title><link rel="stylesheet" href="app.css"></head><body><main>
<h1>{html.escape(spec["title"])}</h1><p id="status" role="status">等待宿主数据接口…</p>
<section id="list-page"><h2>{html.escape(collection["id"].replace("_", " ").title())}</h2>
<button id="new-record" type="button">新增</button><button id="refresh" type="button">刷新</button><ul id="records"></ul></section>
<section id="editor-page" hidden><h2>编辑记录</h2><form id="record-form">{"".join(controls)}
<button type="submit">保存</button><button id="cancel-edit" type="button">取消</button></form></section></main><script src="app.js"></script></body></html>'''
        script = '''"use strict";
const PLUGIN_ID = "__PLUGIN_ID__";
const API_VERSION = "1.0.0";
const COLLECTION = "__COLLECTION__";
const FIELD_IDS = __FIELD_IDS__;
const bridge = globalThis.PluginHostBridge;
const status = document.querySelector("#status");
const list = document.querySelector("#records");
const pending = new Map();
let sequence = 0;
function call(capability, params) {
  if (!bridge || typeof bridge.postMessage !== "function") return Promise.reject(new Error("BRIDGE_UNAVAILABLE"));
  const id = `plugin_${++sequence}`;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { pending.delete(id); reject(new Error("BRIDGE_TIMEOUT")); }, 5000);
    pending.set(id, { resolve, reject, timer });
    bridge.postMessage(JSON.stringify({ id, apiVersion: API_VERSION, pluginId: PLUGIN_ID, capability, params }));
  });
}
if (bridge) bridge.onmessage = event => {
  let response;
  try { response = JSON.parse(event.data); } catch { return; }
  const request = pending.get(response?.id);
  if (!request) return;
  clearTimeout(request.timer);
  pending.delete(response.id);
  request.resolve(response);
};
function render(records) {
  list.replaceChildren();
  for (const item of records) {
    const row = document.createElement("li");
    for (const field of FIELD_IDS) {
      const value = item.data[field];
      if (value === undefined || value === "") continue;
      const line = document.createElement("p");
      line.textContent = `${field}: ${String(value)}`;
      row.append(line);
    }
    list.append(row);
  }
}
async function refresh() {
  try {
    const response = await call("data.read", { collection: COLLECTION, limit: 100, after: "0" });
    if (!response.ok) throw new Error(response.error?.code || "READ_FAILED");
    render(response.result.records);
    status.textContent = `已显示 ${list.children.length} 条记录。`;
  } catch (error) { status.textContent = error.message; }
}
document.querySelector("#new-record").addEventListener("click", () => {
  document.querySelector("#list-page").hidden = true;
  document.querySelector("#editor-page").hidden = false;
});
document.querySelector("#cancel-edit").addEventListener("click", () => {
  document.querySelector("#editor-page").hidden = true;
  document.querySelector("#list-page").hidden = false;
});
document.querySelector("#refresh").addEventListener("click", refresh);
document.querySelector("#record-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const record = {};
  for (const field of FIELD_IDS) {
    const input = document.getElementById(field);
    record[field] = input.type === "checkbox" ? input.checked : input.type === "number" && input.value !== ""
      ? (input.step === "1" ? Number.parseInt(input.value, 10) : Number(input.value)) : input.value;
  }
  try {
    const response = await call("data.write", { collection: COLLECTION, record });
    if (!response.ok) throw new Error(response.error?.code || "WRITE_FAILED");
    form.reset();
    document.querySelector("#editor-page").hidden = true;
    document.querySelector("#list-page").hidden = false;
    await refresh();
    status.textContent = "记录已保存。";
  } catch (error) { status.textContent = error.message; }
});
if (bridge) refresh();
'''
        fields = collection["fields"]
        css = "body{font-family:sans-serif;margin:0;background:#f4f6f8;color:#17212b}main{max-width:720px;margin:auto;padding:24px}section{padding:16px 0}button,input{font:inherit;padding:8px;margin:4px}li{padding:10px;border-bottom:1px solid #cbd3da}label{display:block;margin-top:12px}"
        files = {"index.html": page.encode(), "app.js": script.replace(
            "__PLUGIN_ID__", "org.generated." + spec["projectId"]).replace(
            "__COLLECTION__", collection["id"]).replace(
            "__FIELD_IDS__", json.dumps([item["id"] for item in fields])).encode(),
            "app.css": css.encode()}
        manifest = {"manifestVersion": 1, "id": "org.generated." + spec["projectId"],
                    "name": spec["title"], "version": f"{spec['version']}.0.0",
                    "hostApi": {"min": "1.0.0", "max": "1.0.0"}, "entry": "index.html",
                    "capabilities": sorted({item["capability"] for item in spec["permissions"]}),
                    "dataModel": {"version": f"1.{spec['version'] - 1}.0", "collections": copy.deepcopy(spec["collections"])},
                    "files": [{"path": name, "sha256": digest(content)} for name, content in sorted(files.items())]}
        files["manifest.json"] = encoded(manifest) + b"\n"
        return files
    template = TEMPLATES[template_id][0]
    plugin_id = "org.generated." + spec["projectId"]
    limits = {f["id"]: f["maxLength"] for f in spec["collections"][0]["fields"]}
    files: dict[str, bytes] = {}
    for name in ("index.html", "app.js", "app.css"):
        path = template / name
        require(path.stat().st_size <= FILE_BYTES, "TEMPLATE_INVALID", name, "template_size")
        content = path.read_text(encoding="utf-8")
        replacements = ({"__TITLE__": html.escape(spec["title"], quote=True), **{
                            f"__{field['id'].upper()}_LIMIT__": str(limits[field["id"]])
                            for field in spec["collections"][0]["fields"] if "maxLength" in field}}
                        if name == "index.html" else {"__PLUGIN_ID__": plugin_id} if name == "app.js" else {})
        # A single substitution pass prevents user text from becoming a second
        # template expansion (for example a title containing another marker).
        if replacements:
            content = re.sub("|".join(re.escape(key) for key in replacements),
                             lambda match: replacements[match[0]], content)
        files[name] = content.encode("utf-8")
    manifest = {
        "manifestVersion": 1, "id": plugin_id, "name": spec["title"],
        "version": f"{spec['version']}.0.0", "hostApi": {"min": "1.0.0", "max": "1.0.0"},
        "entry": "index.html", "capabilities": ["data.read", "data.write"],
        "dataModel": {"version": f"1.{spec['version'] - 1}.0", "collections": copy.deepcopy(spec["collections"])},
        "files": [{"path": name, "sha256": digest(content)} for name, content in sorted(files.items())],
    }
    files["manifest.json"] = encoded(manifest) + b"\n"
    return files


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: dict[str, dict[str, str | None]] = {}
        self.resources: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if "id" in values:
            identifier = values["id"]
            require(identifier not in self.ids, "STATIC_TEST_FAILED", "index.html", "unique_element_ids")
            self.ids[identifier] = values
        require(not any(key.startswith("on") for key in values), "STATIC_TEST_FAILED", "index.html", "inline_handlers")
        if tag == "script":
            require(values.get("src") == "app.js", "STATIC_TEST_FAILED", "index.html", "script_source")
            self.resources.append(values["src"])
        if tag == "link":
            self.resources.append(values.get("href"))


def run_static_tests(files: dict[str, bytes], spec: dict[str, Any]) -> list[str]:
    """Fixed structure/contract checks, with no generated-code execution claim."""
    manifest = validate_source(files, "org.generated." + spec["projectId"])
    require(manifest["dataModel"]["collections"] == spec["collections"]
            and set(manifest["capabilities"]) == {p["capability"] for p in spec["permissions"]}
            and manifest["name"] == spec["title"] and manifest["version"] == f"{spec['version']}.0.0",
            "STATIC_TEST_FAILED", "manifest.json", "spec_binding")
    parser = _Page()
    parser.feed(files["index.html"].decode("utf-8"))
    parser.close()
    template_id = _template_id(spec)
    if template_id == "generic":
        required = {"status", "list-page", "editor-page", "new-record", "record-form", "records", "refresh", "cancel-edit"}
        require(required <= parser.ids.keys() and set(parser.resources) == {"app.js", "app.css"},
                "STATIC_TEST_FAILED", "index.html", "page_structure")
        for field in spec["collections"][0]["fields"]:
            require(field["id"] in parser.ids, "STATIC_TEST_FAILED", "index.html", "field_limits")
            if "maxLength" in field:
                require(parser.ids[field["id"]].get("maxlength") == str(field["maxLength"]),
                        "STATIC_TEST_FAILED", "index.html", "field_limits")
        require("required" in parser.ids[next(field["id"] for field in spec["collections"][0]["fields"] if field["required"])],
                "STATIC_TEST_FAILED", "index.html", "form_contract")
        return list(STATIC_CHECKS)
    required = ({"status", "list-page", "editor-page", "new-note", "note-form", "title", "body", "notes", "refresh", "load-more", "cancel-edit"}
                if template_id == "quick-notes" else
                {"status", "list-page", "editor-page", "new-contact", "contact-form", "name", "phone", "email", "contacts", "refresh", "cancel-edit"})
    require(required <= parser.ids.keys() and set(parser.resources) == {"app.js", "app.css"},
            "STATIC_TEST_FAILED", "index.html", "page_structure")
    for field in spec["collections"][0]["fields"]:
        require(parser.ids[field["id"]].get("maxlength") == str(field["maxLength"]),
                "STATIC_TEST_FAILED", "index.html", "field_limits")
    primary_field = "title" if template_id == "quick-notes" else "name"
    require("required" in parser.ids[primary_field] and "hidden" in parser.ids["editor-page"],
            "STATIC_TEST_FAILED", "index.html", "form_contract")
    return list(STATIC_CHECKS)


def refresh_resource_hashes(files: dict[str, bytes], spec: dict[str, Any]) -> dict[str, bytes]:
    """Update declared resource digests after an accepted C.3 source revision."""
    try:
        manifest = json.loads(files["manifest.json"].decode("utf-8"))
        template_manifest = json.loads(generate_files(spec)["manifest.json"].decode("utf-8"))
        if not isinstance(manifest, dict) or not isinstance(template_manifest, dict):
            raise ValueError
        resources = manifest.get("files")
        template_resources = template_manifest.get("files")
        if not isinstance(resources, list) or not isinstance(template_resources, list):
            raise ValueError
        protected = {key: value for key, value in manifest.items() if key != "files"}
        expected = {key: value for key, value in template_manifest.items() if key != "files"}
        if protected != expected:
            raise ValueError
        paths = [item["path"] for item in resources
                 if isinstance(item, dict) and isinstance(item.get("path"), str)]
        if len(paths) != len(resources) or set(paths) != {item["path"] for item in template_resources}:
            raise ValueError
        refreshed = dict(files)
        manifest["files"] = [{"path": path, "sha256": digest(refreshed[path])} for path in sorted(paths)]
        refreshed["manifest.json"] = encoded(manifest) + b"\n"
        return refreshed
    except (KeyError, UnicodeError, ValueError, TypeError):
        raise GenerationError("MANIFEST_INVALID", "manifest.json", "manifest_contract") from None


class GenerationPipeline:
    def __init__(self, store: TaskStore, isolation: SandboxConfig | None = None,
                 scratch: Path | None = None) -> None:
        self.store = store
        self.isolation = isolation
        self.scratch = scratch

    @staticmethod
    def _unwrap(result: dict[str, Any]) -> dict[str, Any]:
        if not result["ok"]:
            raise GenerationError(result["code"], check="task_guard")
        return result

    def _verify_isolated(self, snapshot: dict[str, bytes], package: bytes, spec: dict[str, Any]) -> dict[str, Any]:
        if self.isolation is None:
            raise GenerationError("ISOLATION_UNAVAILABLE", check="isolation_config")
        if self.scratch is not None:
            self.scratch.mkdir(parents=True, exist_ok=True)

        build_files = {**snapshot, "build.sh": b"#!/bin/sh\nset -eu\nnode --check /input/app.js\n"}
        build_result = run_isolated(self.isolation, "build", build_files, scratch=self.scratch)
        results = {"build": build_result}
        if build_result.get("code") != "OK":
            results["test"] = {"code": "NOT_RUN"}
            results["preview"] = {"code": "NOT_RUN"}
            return results

        test_script = b"""#!/bin/sh
set -eu
node --check /input/app.js
python3 -c 'from pathlib import Path; assert Path("/input/index.html").is_file(); assert Path("/input/app.css").is_file()'
"""
        test_result = run_isolated(self.isolation, "test", {**snapshot, "test.sh": test_script}, scratch=self.scratch)
        results["test"] = test_result
        if test_result.get("code") != "OK":
            results["preview"] = {"code": "NOT_RUN"}
            return results

        with zipfile.ZipFile(io.BytesIO(package)) as archive:
            preview_files = {name: archive.read(name) for name in archive.namelist() if name != "manifest.json"}
        template_id = _template_id(spec)
        if template_id == "generic":
            primary = next(field for field in spec["collections"][0]["fields"] if field["required"])
            primary_id = primary["id"]
            if primary["type"] == "boolean":
                primary_value = "true"
            elif primary["type"] in {"integer", "number"}:
                primary_value = str(primary.get("minimum", 1))
            else:
                primary_value = "C5 interaction value"
            field_fill = (f'document.querySelector("#{primary_id}").checked = true;'
                          if primary["type"] == "boolean" else
                          f'document.querySelector("#{primary_id}").value = {json.dumps(primary_value)};')
            collection_id, list_id, create_id, form_id = spec["collections"][0]["id"], "records", "new-record", "record-form"
            list_message = "条记录"
        else:
            primary_id, primary_value = (("title", "C5 interaction note") if template_id == "quick-notes"
                                         else ("name", "C5 interaction contact"))
            collection_id = "notes" if template_id == "quick-notes" else "contacts"
            list_id, create_id, form_id = collection_id, "new-note" if template_id == "quick-notes" else "new-contact", "note-form" if template_id == "quick-notes" else "contact-form"
            list_message = "笔记已保存" if template_id == "quick-notes" else "已显示 1 位联系人"
            field_fill = f'document.querySelector("#{primary_id}").value = {json.dumps(primary_value)};'
        script_tag = b'<script src="app.js"></script>'
        if preview_files.get("index.html", b"").count(script_tag) != 1:
            raise GenerationError("PREVIEW_ENTRY_INVALID", "index.html", "interactive_preview")
        preview_files["index.html"] = preview_files["index.html"].replace(
            script_tag, b'<script src="c5-harness.js"></script>' + script_tag)
        preview_files["c5-harness.js"] = f"""\
"use strict";
const saved = [];
globalThis.PluginHostBridge = {{
  onmessage: null,
  postMessage(raw) {{
    const request = JSON.parse(raw);
    let result;
    if (request.capability === "data.write") {{
      saved.push({{ data: request.params.record }});
      result = {{ ok: true, result: {{ record: saved[saved.length - 1] }} }};
    }} else {{
      result = {{ ok: true, result: {{ records: saved.slice(), nextCursor: null }} }};
    }}
    this.onmessage({{ data: JSON.stringify({{ id: request.id, ...result }}) }});
  }}
}};
document.addEventListener("DOMContentLoaded", () => setTimeout(() => {{
  const output = document.createElement("output");
  output.id = "c5-result";
  output.textContent = "FAIL";
  document.body.append(output);
  const list = document.querySelector("#{list_id}");
  const status = document.querySelector("#status");
  const form = document.querySelector("#{form_id}");
  const observer = new MutationObserver(() => {{
    if (saved.length === 1 && list.textContent.includes({json.dumps(primary_value)})
        && status.textContent.includes({json.dumps(list_message)})
        && list.getClientRects().length > 0 && form.getClientRects().length === 0) {{
      output.textContent = "PASS";
      observer.disconnect();
    }}
  }});
  observer.observe(document.body, {{ childList: true, subtree: true, characterData: true }});
  document.querySelector("#{create_id}").click();
  {field_fill}
  {('document.querySelector("#body").value = "C5 interaction body";' if template_id == 'quick-notes' else 'document.querySelector("#phone").value = "5550100"; document.querySelector("#email").value = "c5@example.invalid";' if template_id == 'manual-contacts' else '')}
  form.requestSubmit();
}}, 50));
""".encode("utf-8")
        preview_result = run_isolated(self.isolation, "preview", preview_files, scratch=self.scratch)
        results["preview"] = preview_result
        return results

    def seed(self, task_id: str, spec: dict, *, resume: bool = False) -> None:
        for name, content in sorted(generate_files(spec).items()):
            read = self.store.tool(task_id, "read_file", {"path": name})
            if not read["ok"] and read.get("code") != "FILE_NOT_FOUND":
                self._unwrap(read)
            previous = read["result"]["sha256"] if read["ok"] else None
            if resume and previous == digest(content):
                continue
            self._unwrap(self.store.tool(task_id, "apply_patch", {
                "path": name, "expectedSha256": previous, "content": content.decode("utf-8")}))

    def run(self, task_id: str, model_context: dict[str, Any] | None = None,
            generate_initial=None, *, graph: bool = False) -> dict[str, Any]:
        stage = "generating"
        claimed = False
        state = self.store.inspect(task_id)
        report = {"taskId": task_id, "projectId": state["projectId"],
                  "confirmationEventId": state["confirmationEventId"],
                  "specSha256": state["specSha256"], "specVersion": state["specVersion"],
                  "templateVersion": TEMPLATE_VERSION, "deliverable": False,
                  "executedGeneratedCode": False, "modelCalls": 0, "checks": []}
        try:
            self._unwrap(self.store.claim_build(task_id, graph=graph))
            claimed = True
            spec = self._unwrap(self.store.tool(task_id, "read_spec", {}))["result"]["spec"]
            report["templateVersion"] = TEMPLATES[_template_id(spec)][1]
            has_c3_revision = any(event["code"] == "PATCH_REVISION_COMMITTED"
                                  for event in self.store.inspect(task_id)["events"])
            with self.store._transaction() as db:
                task = self.store._task(db, task_id)
                error = self.store._guard(db, task)
                if error:
                    raise GenerationError(error, check="task_guard")
            if not graph and not has_c3_revision:
                self.seed(task_id, spec)
                if _template_id(spec) == "generic" and generate_initial is not None:
                    generated = generate_initial(spec)
                    if not generated.get("ok"):
                        raise GenerationError(generated.get("code", "MODEL_INVALID_OUTPUT"),
                                              path=generated.get("path"), check=generated.get("check", "initial_generation"))
                    has_c3_revision = any(event["code"] == "PATCH_REVISION_COMMITTED"
                                          for event in self.store.inspect(task_id)["events"])
            if not graph or self.store.inspect(task_id)["status"] != "validating":
                self._unwrap(self.store.transition(task_id, "validating"))
            stage = "manifest"
            # Build from the actual bounded workspace snapshot, including any
            # unexpected files; do not validate only the generator's dictionary.
            with self.store._transaction() as db:
                task = self.store._task(db, task_id)
                error = self.store._guard(db, task)
                if error:
                    raise GenerationError(error, check="task_guard")
                names = sorted(self.store._inventory(task))
            snapshot = {name: self._unwrap(self.store.tool(task_id, "read_file", {"path": name}))["result"]["content"].encode("utf-8") for name in names}
            if has_c3_revision:
                snapshot = refresh_resource_hashes(snapshot, spec)
                manifest_content = snapshot["manifest.json"].decode("utf-8")
                manifest_state = self._unwrap(self.store.tool(task_id, "read_file", {"path": "manifest.json"}))["result"]
                if digest(manifest_state["content"].encode("utf-8")) != digest(snapshot["manifest.json"]):
                    self._unwrap(self.store.tool(task_id, "apply_patch", {
                        "path": "manifest.json", "expectedSha256": manifest_state["sha256"],
                        "content": manifest_content}))
            report["sourceSha256"] = digest(encoded({name: digest(raw) for name, raw in sorted(snapshot.items())}))
            report["files"] = {name: digest(raw) for name, raw in sorted(snapshot.items())}
            accounting = self.store.inspect(task_id)
            report["model"] = model_context if accounting["modelCalls"] else None
            report["sourceRevision"] = accounting["patches"]
            report["modelAccounting"] = {
                "spentMicros": accounting["spentMicros"],
                "reservedMicros": accounting["reservedMicros"],
                "calls": accounting["modelCalls"],
            }
            report["modelCalls"] = len(accounting["modelCalls"])
            validate_source(snapshot, "org.generated." + spec["projectId"])
            stage = "building"
            package = build_package(snapshot)
            validate_package(package, "org.generated." + spec["projectId"])
            report["packaging"] = {"ok": True, "sourceSha256": report["sourceSha256"],
                                   "packageSha256": digest(package), "sizeBytes": len(package),
                                   "deterministic": build_package(snapshot) == package,
                                   "roundTrip": "passed"}
            stage = "testing"
            report["staticChecks"] = run_static_tests(snapshot, spec)
            report["checks"] = report["staticChecks"]
            if self.isolation is not None:
                stage = "building"
                report["isolatedChecks"] = self._verify_isolated(snapshot, package, spec)
                preview_code = report["isolatedChecks"].get("preview", {}).get("code")
                report["executedGeneratedCode"] = preview_code in {
                    "OK", "ISOLATION_WORKLOAD_FAILED", "ISOLATION_MEMORY_LIMIT",
                    "ISOLATION_PROCESS_LIMIT", "ISOLATION_CPU_LIMIT", "ISOLATION_DISK_LIMIT"}
                failed_check = next((name for name, result in report["isolatedChecks"].items()
                                     if result.get("code") == "NOT_RUN"
                                     or result.get("code") != "OK"
                                     or (name == "preview" and INTERACTION_PASS
                                         not in result.get("output", ""))), None)
                if failed_check:
                    result = report["isolatedChecks"][failed_check]
                    code = result.get("code")
                    if code == "OK" or code == "NOT_RUN":
                        code = "INTERACTION_TEST_FAILED"
                    stage = "building" if failed_check == "build" else "testing"
                    check = {"build": "isolated_build", "test": "isolated_test",
                             "preview": "interactive_preview"}[failed_check]
                    raise GenerationError(code, check=check)
            report.update(ok=True, stage="complete", status="built", artifact={
                "sha256": digest(package), "sizeBytes": len(package),
                "path": f"artifacts/{task_id}.zip"})
            self._unwrap(self.store.save_build(task_id, report, package))
            try:
                self.store.export_build(task_id)
            except (OSError, TaskError):
                # Export is recoverable from the committed package snapshot;
                # failure must not turn an immutable built task into a failure.
                report.update(exported=False, exportCode="EXPORT_FAILED")
            return report
        except (GenerationError, PackageError, TaskError, OSError, ValueError, TypeError, RecursionError, sqlite3.Error) as exc:
            code = exc.code if isinstance(exc, (GenerationError, PackageError, TaskError)) else "BUILD_INTERNAL_ERROR"
            # Only normalized identifiers are retained; exception strings can
            # contain paths, credentials or untrusted file contents.
            location = getattr(exc, "path", None)
            check = getattr(exc, "check", None)
            report.pop("artifact", None)
            report.update(ok=False, stage=stage, code=code, path=location, check=check)
            current = self.store.inspect(task_id)
            if claimed and current["status"] != "built":
                if current["status"] in {"generating", "validating"}:
                    self.store.record_failure(task_id, stage, code, path=location, check=check)
                report["status"] = self.store.inspect(task_id)["status"]
                self.store.save_build(task_id, report)
            report["status"] = self.store.inspect(task_id)["status"]
            return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, default=DEFAULT_STORE)
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run")
    run_parser.add_argument("task_id")
    run_parser.add_argument("--qemu", type=Path, required=True)
    run_parser.add_argument("--image", type=Path, required=True)
    run_parser.add_argument("--provider", choices=sorted(MODELS), default="mock")
    run_parser.add_argument("--generation-workflow", choices=PRODUCTION_WORKFLOWS, default=DEFAULT_GENERATION_WORKFLOW,
                            help="production workflow for unbound tasks (default: %(default)s)")
    commands.add_parser("export").add_argument("task_id")
    args = parser.parse_args()
    try:
        store = TaskStore(args.store)
        if args.command == "run":
            from plugin_repair import RepairCoordinator

            preferred = "langgraph" if args.generation_workflow == "langgraph" else "legacy"
            patch_workflow = PatchWorkflow("langchain" if preferred == "langgraph" else args.generation_workflow)
            isolation = SandboxConfig.load(args.qemu.resolve(), args.image.resolve())
            pipeline = GenerationPipeline(store, isolation, scratch=store.root / "isolation-runs")
            providers = {"mock": MockProvider, "openai": OpenAIProvider, "kakou": RelayProvider}
            config = Config(args.provider, MODELS[args.provider], MAX_PROJECT_BUDGET)
            result = RepairCoordinator(store, config, providers[args.provider](), pipeline,
                                       patch_workflow=patch_workflow).run(args.task_id, orchestration=preferred)
        else:
            result = {"ok": True, "taskId": args.task_id, "path": str(store.export_build(args.task_id)), "deliverable": False}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 2
    except PatchWorkflowError as error:
        print(json.dumps({"ok": False, "code": str(error), "deliverable": False}), file=sys.stderr)
        return 2
    except (TaskError, ValueError, OSError, sqlite3.Error):
        print(json.dumps({"ok": False, "code": "INPUT_OR_STORE_ERROR", "deliverable": False}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
