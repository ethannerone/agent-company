"""Provider interface shared by Anthropic, Ollama and the test fake."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass
class CompletionRequest:
    model: str                          # full id, e.g. "anthropic/claude-haiku-5-5" or "ollama/qwen3:8b"
    system: str
    messages: list[dict]                # [{"role": "user"|"assistant", "content": str}]
    max_tokens: int = 2048
    schema: dict | None = None          # JSON schema for structured output
    tools: list[dict] = field(default_factory=list)
    batch: bool = False                 # eligible for the Batch API discount (live mode only)


@dataclass
class Completion:
    text: str
    usage: Usage
    model: str
    data: Any = None                    # parsed JSON when a schema was requested
    tool_calls: list[dict] = field(default_factory=list)


class Provider(Protocol):
    def complete(self, req: CompletionRequest) -> Completion: ...


def split_model(model: str) -> tuple[str, str]:
    """'anthropic/claude-haiku-5-5' -> ('anthropic', 'claude-haiku-5-5')."""
    vendor, _, name = model.partition("/")
    if not name:
        raise ValueError(f"model id must look like vendor/name, got {model!r}")
    return vendor, name
