import pytest
from pydantic import ValidationError

from agentco.bootstrap import sync_config
from agentco.db import migrate
from tests.conftest import make_cfg


def test_example_config_is_valid(cfg):
    assert cfg.mode == "build"
    assert all(m.startswith("ollama/") for m in cfg.models["build"].values())
    assert sum(cfg.budget.lines.values()) <= cfg.budget.monthly_cap_usd


def test_build_mode_rejects_paid_models(tmp_path):
    with pytest.raises(ValidationError, match="build mode must use only ollama"):
        make_cfg(tmp_path, models={
            "build": {"opus": "anthropic/claude-opus-5-5", "sonnet": "ollama/x", "haiku": "ollama/x", "local": "ollama/x"},
            "live": {"opus": "a/b", "sonnet": "a/b", "haiku": "a/b", "local": "ollama/x"},
        })


def test_budget_lines_cannot_exceed_cap(tmp_path):
    raw_budget = make_cfg(tmp_path).budget.model_dump()
    raw_budget["lines"]["ceo"] = 500
    with pytest.raises(ValidationError, match="above monthly cap"):
        make_cfg(tmp_path, budget=raw_budget)


def test_migrations_idempotent_and_sync(conn, cfg):
    assert migrate(conn) == []
    sync_config(conn, cfg)  # second sync must not duplicate
    depts = [r["key"] for r in conn.execute("SELECT key FROM departments ORDER BY id")]
    assert depts == ["ceo", "research", "finance", "development", "shop"]
    roles = conn.execute("SELECT role, COUNT(*) n FROM agents GROUP BY role").fetchall()
    assert {r["role"]: r["n"] for r in roles} == {"ceo": 1, "lead": 4, "worker": 9}
    names = {r["name"] for r in conn.execute("SELECT name FROM agents")}
    assert {"Morgan", "Iris", "Otto", "Rook", "Sage", "Pip", "Quill", "Vera", "Hawk", "Juno", "Bea", "Nova", "Penn",
            "Ward"} == names
