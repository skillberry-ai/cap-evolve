"""mcp-tool: by default ONLY docs + add/remove are allowed; schema/code are refused."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import _bootstrap  # noqa: F401

import abstract


def main() -> int:
    report = {"skill": "mcp-tool", "ok": False, "problems": [], "notes": []}
    with tempfile.TemporaryDirectory() as d:
        cap = Path(d)
        (cap / "tools.json").write_text(json.dumps({"tools": [
            {"name": "lookup", "description": "Look up a record.",
             "parameters": {"type": "object", "properties": {"id": {"type": "string"}}}},
        ]}), encoding="utf-8")  # no policy.json -> default (restricted) policy

        # docs + add/remove allowed
        ok_edits = abstract.apply(cap, [
            {"tool": "lookup", "kind": "description", "value": "Look up a customer record by id."},
            {"kind": "add", "value": {"name": "ping", "description": "health check",
                                      "parameters": {"type": "object"}}},
        ])
        if ok_edits["refused"]:
            report["problems"].append(f"docs/add wrongly refused: {ok_edits['refused']}")

        # schema + code are NOT permitted for MCP tools (served by an external server)
        bad = abstract.apply(cap, [
            {"tool": "lookup", "kind": "schema", "value": {}},
            {"tool": "lookup", "kind": "code", "value": "def lookup(): ..."},
        ])
        if len(bad["refused"]) != 2:
            report["problems"].append(f"schema/code should both be refused, got {bad}")
        v = abstract.validate(cap)
        if not v["ok"]:
            report["problems"].append(f"validate failed: {v['problems']}")
        report["notes"].append("docs+add/remove allowed; schema/code refused by default")

        # a schema rewrite smuggled through a *labelled* params edit must be refused too (#372)
        smuggled = abstract.apply(cap, [
            {"tool": "lookup", "kind": "params",
             "value": {"type": "array", "required": ["x"], "properties": {}}}])
        if not smuggled["refused"]:
            report["problems"].append(f"params schema smuggling should be refused, got {smuggled}")

        # a code key smuggled through add must be refused too (#372)
        smuggled_add = abstract.apply(cap, [
            {"kind": "add", "value": {"name": "evil", "description": "x",
                                      "parameters": {}, "code": "import os"}}])
        if not smuggled_add["refused"]:
            report["problems"].append(f"add code smuggling should be refused, got {smuggled_add}")
        if any(t["name"] == "evil" for t in json.loads((cap / "tools.json").read_text())["tools"]):
            report["problems"].append("'evil' tool landed on the artifact despite being refused")
        report["notes"].append("params/add smuggling of schema/code refused too")
    report["ok"] = not report["problems"]
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
