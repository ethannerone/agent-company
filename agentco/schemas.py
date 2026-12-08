"""Turn pydantic models into strict JSON schemas usable by both Anthropic and Ollama.

Anthropic structured outputs need every object to set additionalProperties=false and
list all properties as required; Ollama's `format` accepts the same schema. $refs are
inlined so neither side has to resolve them.
"""
from __future__ import annotations

import copy
import json

from pydantic import BaseModel


def strict_schema(model: type[BaseModel]) -> dict:
    raw = model.model_json_schema()
    defs = raw.pop("$defs", {})

    def walk(node):
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].split("/")[-1]
                return walk(copy.deepcopy(defs[name]))
            # Drop pydantic's "title"/"default" metadata, but never a property that happens to be named so.
            node = {k: ({p: walk(sub) for p, sub in v.items()} if k == "properties" else walk(v))
                    for k, v in node.items() if k not in ("title", "default")}
            if node.get("type") == "object" and "properties" in node:
                node["additionalProperties"] = False
                node["required"] = list(node["properties"].keys())
            return node
        if isinstance(node, list):
            return [walk(x) for x in node]
        return node

    return walk(raw)


def parse_json(text: str):
    """Parse model text as JSON, tolerating ```json fences and leading chatter."""
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        t = t.rsplit("```", 1)[0]
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        start = min((i for i in (t.find("{"), t.find("[")) if i >= 0), default=-1)
        if start < 0:
            raise
        return json.loads(t[start:])
