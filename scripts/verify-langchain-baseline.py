"""Replay the pre-LangChain model boundary using synthetic, local fixtures."""

import argparse
import json
from dataclasses import asdict
from difflib import unified_diff
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from dialogue_draft import DRAFT_PROMPT_VERSION, MOCK_NOTES_REQUEST, check_draft, draft_input
from generation_response import validate_response
from model_boundary import (
    DEVELOPMENT_PROMPT_VERSION, MAX_OUTPUT_TOKENS, MAX_PROJECT_BUDGET,
    MOCK_MODEL, Config, MockProvider, ModelBoundary, Request,
)
from openai_model import system_prompt
from plugin_generation import STATIC_CHECKS


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "langchain-offline-v1.json"
PROJECT = "offline-baseline"
SESSION = UUID(int=1)


def snapshot():
    boundary = ModelBoundary(Config("mock", MOCK_MODEL, MAX_PROJECT_BUDGET), MockProvider())
    cases = {}

    def invoke(name, prompt_version, input_text, timeout_seconds=15):
        request = Request(UUID(int=len(cases) + 2), PROJECT, SESSION, input_text,
                          timeout_seconds=timeout_seconds, output_tokens=MAX_OUTPUT_TOKENS,
                          prompt_version=prompt_version)
        result = boundary.call(request)
        if result.receipt.error or result.candidate is None:
            raise RuntimeError(f"{name}: {result.receipt.error or 'missing candidate'}")
        receipt = asdict(result.receipt)
        receipt["request_id"] = str(request.request_id)
        del receipt["elapsed_ms"]
        # Mock draft JSON field order can differ with Python's hash seed.
        del receipt["content_sha256"]
        spent, reserved = boundary.accounting(PROJECT)
        case = cases[name] = {
            "request": {
                "requestId": str(request.request_id), "projectId": PROJECT, "sessionId": str(SESSION),
                "version": request.version, "promptVersion": prompt_version,
                "outputTokens": request.output_tokens, "timeoutSeconds": request.timeout_seconds,
                "messages": [
                    {"role": "system", "sha256": sha256(system_prompt(request).encode("utf-8")).hexdigest()},
                    {"role": "user", "content": request.input_text},
                ],
            },
            "candidate": result.candidate,
            "receipt": receipt,
            "accounting": {"spentNanoUsd": spent, "reservedNanoUsd": reserved},
        }
        return case

    def draft(name, input_text):
        case = invoke(name, DRAFT_PROMPT_VERSION, input_text)
        candidate = case["candidate"]
        spec = {key: value for key, value in candidate.items() if key not in {"question", "reply"}}
        fields, event = check_draft(spec, PROJECT, 1, question=candidate["question"], reply=candidate["reply"])
        case["validated"] = {**fields, **event}
        return fields, event

    review, _ = draft("draft-review", draft_input(MOCK_NOTES_REQUEST, PROJECT, 1))
    vague_message = "我想做一个插件。"
    pending, question = draft("draft-clarification", draft_input(vague_message, PROJECT, 1))
    answer = {
        "type": "phone.answer", "inReplyTo": str(UUID(int=10)),
        "specVersion": pending["specVersion"], "specSha256": pending["specSha256"],
        "questions": question["questions"],
        "text": json.dumps({"answers": [{"question": 0, "selectedOption": None,
                                        "customText": "记录演示便签。"}]}, ensure_ascii=False, separators=(",", ":")),
    }
    draft("draft-custom-answer", draft_input(vague_message, PROJECT, 1,
          previous_spec=json.loads(pending["specJson"]), user_input=answer))

    spec = json.loads(review["specJson"])
    spec["status"] = "confirmed"
    source = '"use strict";\n'
    request_payload = {
        "version": "plugin-development-request-v1",
        "spec": spec,
        "failure": {"stage": "validating", "code": "ISOLATION_WORKLOAD_FAILED",
                    "path": "app.js", "check": "isolated_build"},
        "allowedPaths": ["app.js"], "expectedChecks": list(STATIC_CHECKS),
        "files": {"app.js": {"sha256": sha256(source.encode("utf-8")).hexdigest(), "content": source}},
    }
    repair = invoke("repair-patch", DEVELOPMENT_PROMPT_VERSION,
                    json.dumps(request_payload, ensure_ascii=False, separators=(",", ":")), timeout_seconds=30)
    repair["validated"] = validate_response(repair["candidate"], spec, {"app.js"})
    return {"version": 1, "cases": cases}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path, help="write the current snapshot to a review file")
    args = parser.parse_args()
    actual = snapshot()
    if args.capture:
        args.capture.write_text(json.dumps(actual, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                                encoding="utf-8", newline="\n")
        return
    expected = json.loads(FIXTURE.read_text(encoding="utf-8"))
    if actual != expected:
        before = json.dumps(expected, ensure_ascii=True, indent=2, sort_keys=True).splitlines(keepends=True)
        after = json.dumps(actual, ensure_ascii=True, indent=2, sort_keys=True).splitlines(keepends=True)
        print("".join(unified_diff(before, after, fromfile="baseline", tofile="actual")))
        raise SystemExit(1)
    print(f"Offline baseline matches all {len(actual['cases'])} mock cases.")


if __name__ == "__main__":
    main()
