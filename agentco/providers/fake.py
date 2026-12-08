"""Deterministic provider for tests: replies come from a script, not a model."""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from .base import Completion, CompletionRequest, Usage

Reply = str | dict | Exception | Callable[[CompletionRequest], Any]


class FakeProvider:
    """Returns scripted replies in order (then repeats the last one).

    A reply may be a string, a dict (returned as JSON text and as `data`), an
    exception (raised), or a callable taking the request.
    """

    def __init__(self, *replies: Reply, usage: Usage | None = None):
        self.replies = list(replies) or ["ok"]
        self.usage = usage or Usage(input_tokens=100, output_tokens=50)
        self.calls: list[CompletionRequest] = []

    def complete(self, req: CompletionRequest) -> Completion:
        self.calls.append(req)
        reply = self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]
        if callable(reply) and not isinstance(reply, type):
            reply = reply(req)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, dict):
            return Completion(json.dumps(reply), self.usage, req.model, data=reply)
        return Completion(str(reply), self.usage, req.model)
