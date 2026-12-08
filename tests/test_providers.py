import json
from types import SimpleNamespace

import httpx
import pytest

from agentco.config import AnthropicCfg, OllamaCfg
from agentco.providers.anthropic_ import AnthropicProvider, ProviderRefusal, TruncatedOutput
from agentco.providers.base import CompletionRequest
from agentco.providers.ollama import OllamaProvider
from agentco.schemas import parse_json, strict_schema
from agentco.tasks.catalog import ScoreOut


def test_strict_schema_closes_every_object():
    s = strict_schema(ScoreOut)
    assert s["additionalProperties"] is False
    assert set(s["required"]) == set(s["properties"])
    assert "$defs" not in json.dumps(s) and "$ref" not in json.dumps(s)


def test_parse_json_tolerates_fences_and_chatter():
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json('Sure! {"a": 2}') == {"a": 2}


# ---- Anthropic (SDK client stubbed; no network) ------------------------------------

class _Api:
    def __init__(self, resp):
        self.resp, self.params = resp, None

    def create(self, **params):
        self.params = params
        return self.resp


def _resp(text='{"ok": true}', stop="end_turn", model="claude-haiku-5-5"):
    return SimpleNamespace(
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
        stop_reason=stop, model=model, stop_details=SimpleNamespace(category="cyber"),
        usage=SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=100,
                              cache_creation_input_tokens=0),
    )


def _client(resp):
    plain, beta = _Api(resp), _Api(resp)
    return SimpleNamespace(messages=plain, beta=SimpleNamespace(messages=beta)), plain, beta


TIERS = {"claude-opus-5-5": "opus", "claude-sonnet-5-5": "sonnet", "claude-haiku-5-5": "haiku"}
SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}


def test_haiku_request_shape():
    client, plain, beta = _client(_resp())
    p = AnthropicProvider(AnthropicCfg(), TIERS, client=client)
    out = p.complete(CompletionRequest("anthropic/claude-haiku-5-5", "charter", [{"role": "user", "content": "x"}],
                                       max_tokens=500, schema=SCHEMA))
    assert beta.params is None  # haiku has no server-side fallback
    params = plain.params
    assert params["model"] == "claude-haiku-5-5"
    assert params["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert params["output_config"] == {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}}
    assert "thinking" not in params
    assert out.data == {"ok": True} and out.model == "anthropic/claude-haiku-5-5"
    assert out.usage.cache_read_tokens == 100


def test_opus_uses_refusal_fallbacks():
    client, plain, beta = _client(_resp(model="claude-opus-5-5"))
    AnthropicProvider(AnthropicCfg(), TIERS, client=client).complete(
        CompletionRequest("anthropic/claude-opus-5-5", "c", [{"role": "user", "content": "x"}]))
    assert plain.params is None
    assert beta.params["betas"] == ["server-side-fallback-2026-07-01"] and beta.params["fallbacks"] == "default"
    assert beta.params["output_config"] == {"effort": "medium"}


def test_refusal_and_truncation_raise():
    client, *_ = _client(_resp(stop="refusal"))
    with pytest.raises(ProviderRefusal):
        AnthropicProvider(AnthropicCfg(), TIERS, client=client).complete(
            CompletionRequest("anthropic/claude-haiku-5-5", "c", [{"role": "user", "content": "x"}]))
    client, *_ = _client(_resp(stop="max_tokens"))
    with pytest.raises(TruncatedOutput):
        AnthropicProvider(AnthropicCfg(), TIERS, client=client).complete(
            CompletionRequest("anthropic/claude-haiku-5-5", "c", [{"role": "user", "content": "x"}], schema=SCHEMA))


class _Batches:
    def __init__(self, results, status="ended"):
        self.results_list, self.status, self.created = results, status, None

    def create(self, requests):
        self.created = requests
        return SimpleNamespace(id="msgbatch_1")

    def retrieve(self, batch_id):
        return SimpleNamespace(processing_status=self.status)

    def results(self, batch_id):
        return iter(self.results_list)


def test_batch_submit_drops_fallbacks_and_parses_results():
    ok = SimpleNamespace(custom_id="agentco-1", result=SimpleNamespace(type="succeeded", message=_resp(model="claude-opus-5-5")))
    batches = _Batches([ok])
    client, plain, beta = _client(None)
    plain.batches = batches
    p = AnthropicProvider(AnthropicCfg(), TIERS, client=client)
    req = CompletionRequest("anthropic/claude-opus-5-5", "c", [{"role": "user", "content": "x"}], schema=SCHEMA, batch=True)
    assert p.submit_batch(req, "agentco-1") == "msgbatch_1"
    params = batches.created[0]["params"]
    assert batches.created[0]["custom_id"] == "agentco-1"
    assert "fallbacks" not in params and "betas" not in params  # the Batch API rejects fallbacks
    assert params["output_config"]["format"]["schema"] == SCHEMA
    status, comp, _ = p.poll_batch("msgbatch_1", req)
    assert status == "succeeded" and comp.data == {"ok": True} and comp.model == "anthropic/claude-opus-5-5"
    with pytest.raises(ValueError):
        p.complete(req)  # batch requests never go through the direct path

    batches.status = "in_progress"
    assert p.poll_batch("msgbatch_1", req)[0] == "processing"
    batches.status = "ended"
    batches.results_list = [SimpleNamespace(custom_id="agentco-1", result=SimpleNamespace(
        type="succeeded", message=_resp(stop="refusal", model="claude-opus-5-5")))]
    assert p.poll_batch("msgbatch_1", req)[0] == "unusable"
    batches.results_list = [SimpleNamespace(custom_id="agentco-1", result=SimpleNamespace(type="expired"))]
    assert p.poll_batch("msgbatch_1", req)[0] == "expired"


# ---- Ollama (HTTP mocked) ----------------------------------------------------------

def test_ollama_request_and_parse():
    seen = {}

    def handler(request: httpx.Request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": '{"ok": true}'}, "done_reason": "stop",
                                         "prompt_eval_count": 42, "eval_count": 7})

    p = OllamaProvider(OllamaCfg(), host="http://x", client=httpx.Client(transport=httpx.MockTransport(handler)))
    out = p.complete(CompletionRequest("ollama/qwen3:8b", "sys", [{"role": "user", "content": "hi"}],
                                       max_tokens=99, schema=SCHEMA))
    assert seen["model"] == "qwen3:8b" and seen["format"] == SCHEMA and seen["think"] is False
    assert seen["messages"][0] == {"role": "system", "content": "sys"}
    assert seen["options"] == {"num_ctx": 16384, "num_predict": 99}
    assert out.data == {"ok": True} and out.usage.input_tokens == 42


def test_truncated_response_is_still_charged_to_the_ledger(live_conn, live_cfg):
    """Anthropic bills a max_tokens/refused response; the gate must record it, not release it."""
    from agentco import budget
    client, *_ = _client(_resp(stop="max_tokens"))
    p = AnthropicProvider(AnthropicCfg(), TIERS, client=client)
    with pytest.raises(TruncatedOutput):
        budget.gated_complete(live_conn, live_cfg, p, CompletionRequest(
            "anthropic/claude-haiku-5-5", "c", [{"role": "user", "content": "x"}], schema=SCHEMA), line="workers")
    row = live_conn.execute("SELECT cost_micro, reserved, output_tokens FROM ledger").fetchone()
    assert row["reserved"] == 0 and row["cost_micro"] > 0 and row["output_tokens"] == 5
