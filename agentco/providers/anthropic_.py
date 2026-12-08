"""Claude models through the official Anthropic SDK.

- System prompt is sent as a cached block (charters are stable, so repeat wakes hit cache).
- Structured output via output_config.format (json_schema); effort per tier from config.
- Thinking is left at the model default (adaptive; it cannot be disabled on Opus 5.5).
- Opus/Sonnet requests opt into server-side refusal fallbacks; Haiku has none.
"""
from __future__ import annotations

import anthropic

from ..config import AnthropicCfg
from ..schemas import parse_json
from .base import Completion, CompletionRequest, Usage, split_model

FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5")


class ProviderRefusal(RuntimeError):
    """The model declined (stop_reason=refusal). Treated as an objective failure."""


class TruncatedOutput(RuntimeError):
    """stop_reason=max_tokens on a request that needed complete structured output."""


class AnthropicProvider:
    def __init__(self, cfg: AnthropicCfg, tier_of_model: dict[str, str], client: anthropic.Anthropic | None = None):
        self.cfg = cfg
        self.tier_of_model = tier_of_model  # "claude-haiku-5-5" -> "haiku", for effort lookup
        self.client = client or anthropic.Anthropic(timeout=cfg.timeout_seconds)

    def _params(self, req: CompletionRequest, for_batch: bool = False) -> tuple[dict, bool]:
        _, name = split_model(req.model)
        params: dict = {
            "model": name,
            "max_tokens": req.max_tokens,
            "system": [{"type": "text", "text": req.system, "cache_control": {"type": "ephemeral"}}],
            "messages": req.messages,
        }
        output_config: dict = {}
        effort = self.cfg.effort.get(self.tier_of_model.get(name, ""))
        if effort:
            output_config["effort"] = effort
        if req.schema:
            output_config["format"] = {"type": "json_schema", "schema": req.schema}
        if output_config:
            params["output_config"] = output_config
        if req.tools:
            params["tools"] = [{**t, "strict": True} for t in req.tools]
        # The Batch API rejects `fallbacks`; a refused batch result is re-run directly instead.
        use_beta = self.cfg.refusal_fallbacks and name in FALLBACK_MODELS and not for_batch
        if use_beta:
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        return params, use_beta

    def complete(self, req: CompletionRequest) -> Completion:
        if req.batch:
            raise ValueError("batch requests go through submit_batch/poll_batch")
        params, use_beta = self._params(req)
        api = self.client.beta.messages if use_beta else self.client.messages
        return self._to_completion(api.create(**params), req)

    # ---- Batch API (50% off; results in minutes to hours) ----------------------------

    def submit_batch(self, req: CompletionRequest, custom_id: str) -> str:
        params, _ = self._params(req, for_batch=True)
        batch = self.client.messages.batches.create(requests=[{"custom_id": custom_id, "params": params}])
        return batch.id

    def poll_batch(self, batch_id: str, req: CompletionRequest) -> tuple[str, Completion | None, str]:
        """('processing', None, '') | ('succeeded', completion, '') | (failure type, None, detail).
        A refused or truncated result counts as a failure so the caller re-runs it directly."""
        b = self.client.messages.batches.retrieve(batch_id)
        if b.processing_status != "ended":
            return "processing", None, ""
        for r in self.client.messages.batches.results(batch_id):
            if r.result.type != "succeeded":
                return r.result.type, None, str(getattr(r.result, "error", "") or "")
            try:
                return "succeeded", self._to_completion(r.result.message, req), ""
            except (ProviderRefusal, TruncatedOutput) as e:
                return "unusable", None, f"{type(e).__name__}: {e}"
        return "missing", None, "batch ended with no result"

    def _to_completion(self, resp, req: CompletionRequest) -> Completion:
        u = resp.usage
        usage = Usage(
            input_tokens=u.input_tokens or 0,
            output_tokens=u.output_tokens or 0,
            cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
            cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
        )
        try:
            if resp.stop_reason == "refusal":
                cat = getattr(getattr(resp, "stop_details", None), "category", None)
                raise ProviderRefusal(f"model declined (category={cat})")
            if resp.stop_reason == "max_tokens" and req.schema:
                raise TruncatedOutput(f"hit max_tokens={req.max_tokens}")
            text = "".join(b.text for b in resp.content if b.type == "text")
            tool_calls = [{"name": b.name, "input": b.input} for b in resp.content if b.type == "tool_use"]
            data = parse_json(text) if req.schema else None
        except Exception as e:
            # The call was billed even though its output is unusable: carry the usage so the gate charges it.
            e.billed_usage, e.billed_model = usage, f"anthropic/{resp.model}"
            raise
        return Completion(text=text, usage=usage, model=f"anthropic/{resp.model}", data=data, tool_calls=tool_calls)
