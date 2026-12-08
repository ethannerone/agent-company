"""Local models through Ollama's native /api/chat endpoint."""
from __future__ import annotations

import os

import httpx

from ..config import OllamaCfg
from ..schemas import parse_json
from .base import Completion, CompletionRequest, Usage, split_model


class OllamaError(RuntimeError):
    pass


class OllamaProvider:
    def __init__(self, cfg: OllamaCfg, host: str | None = None, client: httpx.Client | None = None):
        self.cfg = cfg
        self.host = (host or os.environ.get("OLLAMA_HOST") or "http://localhost:11434").rstrip("/")
        self.client = client or httpx.Client(timeout=cfg.timeout_seconds)

    def complete(self, req: CompletionRequest) -> Completion:
        vendor, name = split_model(req.model)
        if vendor != "ollama":
            raise ValueError(f"OllamaProvider can't serve {req.model}")
        body = {
            "model": name,
            "messages": [{"role": "system", "content": req.system}, *req.messages],
            "stream": False,
            "think": self.cfg.think,
            "keep_alive": self.cfg.keep_alive,
            "options": {"num_ctx": self.cfg.num_ctx, "num_predict": req.max_tokens},
        }
        if req.schema:
            body["format"] = req.schema
        if req.tools:
            body["tools"] = [
                {"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                                  "parameters": t["input_schema"]}}
                for t in req.tools
            ]
        try:
            r = self.client.post(f"{self.host}/api/chat", json=body)
        except httpx.HTTPError as e:
            raise OllamaError(f"cannot reach Ollama at {self.host}: {e}") from e
        if r.status_code != 200:
            raise OllamaError(f"Ollama {r.status_code}: {r.text[:500]}")
        out = r.json()
        msg = out.get("message", {})
        text = msg.get("content", "")
        usage = Usage(input_tokens=out.get("prompt_eval_count", 0), output_tokens=out.get("eval_count", 0))
        tool_calls = [{"name": c["function"]["name"], "input": c["function"].get("arguments", {})}
                      for c in msg.get("tool_calls") or []]
        data = None
        if req.schema:
            if out.get("done_reason") == "length":
                raise OllamaError("output truncated at max_tokens")
            data = parse_json(text)  # JSONDecodeError -> caller treats as schema failure
        return Completion(text=text, usage=usage, model=req.model, data=data, tool_calls=tool_calls)
