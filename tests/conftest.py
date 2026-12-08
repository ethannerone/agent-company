from pathlib import Path

import pytest
import yaml

from agentco.bootstrap import open_db
from agentco.config import Config

ROOT = Path(__file__).resolve().parents[1]


def make_cfg(tmp_path, **overrides) -> Config:
    raw = yaml.safe_load((ROOT / "config.example.yaml").read_text())
    raw["db_path"] = str(tmp_path / "test.db")
    raw["vault_path"] = str(tmp_path / "vault")
    raw["budget"]["pace"] = False  # pacing depends on the calendar date; tests that need it turn it on
    # stand-ups fire by time of day; tests enqueue them explicitly when they need one
    raw["schedules"] = [j for j in raw["schedules"] if j["event"] != "ceo_standup"]
    for k, v in overrides.items():
        raw[k] = v
    return Config.model_validate(raw)


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path)


@pytest.fixture
def live_cfg(tmp_path):
    return make_cfg(tmp_path, mode="live")


@pytest.fixture
def conn(cfg):
    c = open_db(cfg)
    yield c
    c.close()


@pytest.fixture
def live_conn(live_cfg):
    c = open_db(live_cfg)
    yield c
    c.close()


@pytest.fixture(autouse=True)
def _no_wall_clock_schedules(monkeypatch):
    """Schedules only fire in tests that pass an explicit time (simulated clock). Otherwise whether a
    6pm report fires would depend on when the suite runs."""
    from agentco import scheduler
    real = scheduler.tick
    monkeypatch.setattr(scheduler, "tick", lambda conn, cfg, now=None: real(conn, cfg, now) if now is not None else [])
