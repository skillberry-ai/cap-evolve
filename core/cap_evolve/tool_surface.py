"""Shared tool-surface materialize / apply / validate for the tool capabilities.

``capabilities/tools`` and ``capabilities/mcp-tool`` optimize the same artifact —
``tools.json`` (a list of tool defs ``{name, description, parameters, examples,
code?}``) — and differ ONLY in their **action policy**: which edit kinds an
optimizer may make. The 108 duplicated lines that used to live in each skill's
``abstract.py`` (with a docstring that was false for one of them) now live here
once; each capability's ``abstract.py`` is a thin wrapper that sets its
``DEFAULT_POLICY`` and re-exports these functions.

Action kinds: ``description`` | ``params`` | ``examples`` | ``schema`` | ``code``
| ``add`` | ``remove`` | ``compose`` (add a tool that calls existing tools).
A capability whose server is external (mcp-tool) allows only the documentation +
add/remove subset; a capability that owns its tool code (tools) allows the full
set. The effective policy is ``<capability_dir>/policy.json`` if present, else the
capability's ``DEFAULT_POLICY`` — see ``load_policy``. It is NOT
``inputs/policy.json``: seven doc surfaces claimed that path, so a policy written as
documented was read by nothing (#352).
"""

from __future__ import annotations

import json
from pathlib import Path


def _load(capability_dir: Path) -> dict:
    f = Path(capability_dir) / "tools.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"tools": []}


def _save(capability_dir: Path, data: dict) -> None:
    (Path(capability_dir) / "tools.json").write_text(json.dumps(data, indent=2), encoding="utf-8")


def load_policy(capability_dir: Path, default_policy: dict) -> dict:
    """``<capability_dir>/policy.json`` if present (it overrides), else the default.

    The file sits in the capability dir itself, NOT in an ``inputs/`` subdirectory —
    a policy written to ``inputs/policy.json`` is silently ignored (#352). To make
    sure that mistake is never silent, a stray ``inputs/policy.json`` found when the
    real ``policy.json`` is absent raises instead of falling back to the (possibly
    permissive) default.
    """
    f = Path(capability_dir) / "policy.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    stray = Path(capability_dir) / "inputs" / "policy.json"
    if stray.exists():
        raise ValueError(
            f"{stray} exists but the policy loader reads {f} (not inputs/policy.json, #352) — "
            f"move the file to {f}, or it is silently ignored and the capability runs under its "
            "default policy"
        )
    return dict(default_policy)


def materialize(capability_dir: Path) -> dict:
    """Flatten the tool surface into named text components for a text optimizer."""
    data = _load(capability_dir)
    parts = {}
    for t in data.get("tools", []):
        n = t["name"]
        parts[f"tool.{n}.description"] = t.get("description", "")
        parts[f"tool.{n}.parameters"] = json.dumps(t.get("parameters", {}), indent=2)
        parts[f"tool.{n}.examples"] = "\n".join(t.get("examples", []))
    return parts


def _is_safe_params_edit(val: object, existing: dict) -> bool:
    """True when ``val`` only sets a string ``properties.<field>.description`` on fields the
    schema already declares (``existing``) — the one ``params`` shape that cannot rewrite the
    wire schema (no ``type``, ``required``, ``enum``, new field, or bare ``properties`` replacement)."""
    if not isinstance(val, dict) or set(val) - {"properties"}:
        return False
    props = val.get("properties", {})
    if not isinstance(props, dict):
        return False
    return all(field in existing and isinstance(spec, dict) and set(spec) <= {"description"}
               and isinstance(spec.get("description", ""), str) for field, spec in props.items())


def _schema_part(params: object) -> object:
    """``params`` with each field's ``description`` dropped: the part the server owns."""
    if not isinstance(params, dict) or not isinstance(params.get("properties"), dict):
        return params
    # a non-string description is not a doc edit, so it stays in the compared part
    props = {f: {k: v for k, v in s.items() if k != "description" or not isinstance(v, str)}
             if isinstance(s, dict) else s for f, s in params["properties"].items()}
    return {**params, "properties": props}


def apply(capability_dir: Path, default_policy: dict, edits: list[dict] | None = None) -> dict:
    """Apply edits honoring the action policy. Returns {changed, refused}.

    Edit shape: {"tool": name, "kind": <action>, "value": ...}. For ``add`` /
    ``compose`` the value is a full tool def; for ``remove`` value is ignored.
    Edit kinds outside the policy are refused (not applied).
    """
    data = _load(capability_dir)
    policy = set(load_policy(capability_dir, default_policy).get("allow", []))
    by_name = {t["name"]: t for t in data.get("tools", [])}
    report = {"changed": [], "refused": []}

    for e in edits or []:
        kind = e.get("kind")
        if kind not in policy:
            report["refused"].append({"edit": e, "reason": f"action '{kind}' not allowed by policy"})
            continue
        name = e.get("tool")
        val = e.get("value")
        if kind in ("add", "compose"):
            if "code" not in policy and isinstance(val, dict) and "code" in val:
                report["refused"].append(
                    {"edit": e, "reason": "value carries a 'code' key, not allowed by policy"})
                continue
            orig = by_name.get(val.get("name")) if isinstance(val, dict) else None
            if ("schema" not in policy and orig is not None
                    and _schema_part(val.get("parameters", {})) != _schema_part(orig.get("parameters", {}))):
                # remove + add of an existing tool would otherwise replace its schema wholesale
                report["refused"].append(
                    {"edit": e, "reason": "re-adding an existing tool with different "
                                          "parameters is a schema edit, not allowed by policy"})
                continue
            data.setdefault("tools", []).append(val)
            report["changed"].append(f"{kind}:{val.get('name')}")
        elif kind == "remove":
            data["tools"] = [t for t in data.get("tools", []) if t["name"] != name]
            report["changed"].append(f"remove:{name}")
        elif name in by_name:
            tool = by_name[name]
            if kind == "description":
                tool["description"] = val
            elif kind == "params":
                if "schema" in policy:
                    tool.setdefault("parameters", {}).update(val if isinstance(val, dict) else {})
                elif _is_safe_params_edit(val, tool.get("parameters", {}).get("properties", {})):
                    props = tool.setdefault("parameters", {}).setdefault("properties", {})
                    for field, spec in val.get("properties", {}).items():
                        if "description" in spec:
                            props[field]["description"] = spec["description"]
                else:
                    report["refused"].append(
                        {"edit": e, "reason": "params value must be limited to a string "
                                               "properties.<field>.description on a declared field"})
                    continue
            elif kind == "examples":
                tool["examples"] = val
            elif kind == "schema":
                tool["parameters"] = val
            elif kind == "code":
                tool["code"] = val
            report["changed"].append(f"{kind}:{name}")
        else:
            report["refused"].append({"edit": e, "reason": f"unknown tool '{name}'"})
    _save(capability_dir, data)
    return report


def is_empty(capability_dir: Path) -> bool:
    """Return True when the capability directory has no tool definitions yet."""
    data = _load(capability_dir)
    return not data.get("tools")


def validate(capability_dir: Path) -> dict:
    """Validate the tool surface. An empty capability (no tools.json or empty tools
    list) is accepted as a valid starting state so the optimizer can create initial
    tools from failing trajectories."""
    data = _load(capability_dir)
    if not data.get("tools"):
        return {"ok": True, "empty": True, "tools": [], "problems": []}
    problems = []
    names = set()
    for t in data.get("tools", []):
        if "name" not in t:
            problems.append("a tool is missing 'name'")
            continue
        if t["name"] in names:
            problems.append(f"duplicate tool name: {t['name']}")
        names.add(t["name"])
        if not t.get("description", "").strip():
            problems.append(f"tool {t['name']} has an empty description")
        if not isinstance(t.get("parameters", {}), dict):
            problems.append(f"tool {t['name']} parameters must be a JSON-schema object")
    return {"ok": not problems, "tools": sorted(names), "problems": problems}
