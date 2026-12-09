"""Schema-driven settings editor model (terminal UI): flattens ``config.json``'s JSON Schema into
rows (tree, nested objects, lists of strings) and builds validated updates. Secrets (writeOnly)
are masked and replaced only by typing a new value. ``defaults`` (fixed per session) is not editable."""
from __future__ import annotations

import json

HIDDEN = {"defaults"}


def resolve(schema, root):
    while "$ref" in schema:
        schema = root["$defs"][schema["$ref"].split("/")[-1]]
    if "anyOf" in schema:                       # Optional[...] etc.: first non-null branch
        for b in schema["anyOf"]:
            if b.get("type") != "null":
                return {**resolve(b, root), **{k: v for k, v in schema.items() if k != "anyOf"}}
    return schema


def rows(schema, value, root=None, path=(), depth=0):
    """-> [{path, depth, kind, name, schema, value}] ; kind: object | leaf | list | item | add"""
    root = root or schema
    schema = resolve(schema, root)
    out = []
    if schema.get("type") == "object" or "properties" in schema:
        for name, sub in schema["properties"].items():
            if depth == 0 and name in HIDDEN:
                continue
            s = resolve(sub, root)
            p = path + (name,)
            if s.get("type") == "object" or "properties" in s:
                out.append({"path": p, "depth": depth, "kind": "object", "name": name, "schema": s, "value": None})
                out += rows(s, value[name], root, p, depth + 1)
            elif s.get("type") == "array":
                out.append({"path": p, "depth": depth, "kind": "list", "name": name, "schema": s, "value": None})
                for i, v in enumerate(value[name]):
                    out.append({"path": p + (i,), "depth": depth + 1, "kind": "item", "name": "[%d]" % i, "schema": s["items"], "value": v})
                out.append({"path": p, "depth": depth + 1, "kind": "add", "name": "+ add item", "schema": s, "value": None})
            else:
                out.append({"path": p, "depth": depth, "kind": "leaf", "name": name, "schema": s, "value": value[name]})
    return out


def is_secret(schema):
    return bool(schema.get("writeOnly"))


def is_multiline(row):
    return row["kind"] == "item" or row["name"] == "prompt" or "\n" in str(row["value"] or "")


def display(row):
    if row["kind"] in ("object", "list"):
        return ""
    if row["kind"] == "add":
        return ""
    if is_secret(row["schema"]):
        return "(set)" if row["value"] else "(empty)"
    v = row["value"]
    return str(v).replace("\n", "⏎")


def coerce(schema, text):
    t = schema.get("type")
    if t == "integer":
        return int(text)
    if t == "number":
        return float(text)
    if t == "boolean":
        return text.strip().lower() in ("1", "true", "yes", "y", "on")
    return text


def update_for(path, value):
    """Nested dict update for a leaf, e.g. (llm, auth, api_key) -> {"llm": {"auth": {"api_key": v}}}."""
    d = value
    for k in reversed(path):
        d = {k: d}
    return d


def list_update(current, path, new_list):
    """A list edit replaces the whole list (partial merge cannot express deletion)."""
    return update_for(path, new_list)
