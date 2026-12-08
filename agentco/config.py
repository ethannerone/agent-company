"""Load and validate config.yaml (+ .env secrets)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, model_validator

TIERS = ("opus", "sonnet", "haiku", "local")
WORKER_LADDER = ("local", "haiku", "sonnet")
FORBIDDEN_VAULTS = ("Work-vault",)  # owner rule: never read or write the employer vault


class Persona(BaseModel):
    name: str
    personality: str = ""


class Department(BaseModel):
    key: str
    name: str
    report_cron: str | None = None
    active: bool = True
    lead: Persona | None = None


class Role(BaseModel):
    key: str
    name: str
    title: str
    department: str
    task_types: list[str]
    personality: str = ""


class ResearchCfg(BaseModel):
    search: Literal["auto", "brave", "stub"] = "auto"
    results_per_query: int = 8
    fetch_max_chars: int = 30000
    page_chars_to_model: int = 12000
    user_agent: str = "AgentCoResearch/0.1 (personal research bot)"


class VaultCfg(BaseModel):
    scan_seconds: float = 15             # how often the dispatcher checks the inbox and decision notes
    inbox_settle_seconds: float = 60     # a note must be unchanged this long before pickup (Obsidian autosaves)


class NotifyCfg(BaseModel):
    server: str = "https://ntfy.sh"      # topic comes from NTFY_TOPIC in .env; unset = no push
    click_url: str | None = None         # e.g. the office UI address; default is an obsidian:// link


class ReportsCfg(BaseModel):
    batch: bool = True                   # live mode: dept + CEO reports go through the Batch API (50% off)
    batch_poll_seconds: float = 300
    batch_max_hours: float = 25          # give up on a batch after this and run the call directly
    ceo_waits_for_dept_minutes: float = 120
    max_tokens: int = 6000


class PowerCfg(BaseModel):
    sleep_when_idle: bool = True         # hold a no-sleep assertion only while the company has work
    stay_awake_gap_hours: float = 3      # ...or while the next scheduled job is at most this far away


class ApiCfg(BaseModel):
    host: str = "0.0.0.0"                # 0.0.0.0 = reachable from the home network; 127.0.0.1 = this Mac only
    port: int = 8000
    poll_seconds: float = 1.0            # how often the live stream checks SQLite for changes


class Schedule(BaseModel):
    name: str
    cron: str
    event: str
    payload: dict = Field(default_factory=dict)


class DispatcherCfg(BaseModel):
    poll_seconds: float = 2
    max_concurrency: int = 4
    catchup_hours: float = 6


class OllamaCfg(BaseModel):
    think: bool = False
    keep_alive: str = "10m"
    num_ctx: int = 16384
    timeout_seconds: float = 600


class AnthropicCfg(BaseModel):
    effort: dict[str, str] = Field(default_factory=lambda: {"opus": "medium", "sonnet": "medium", "haiku": "low"})
    refusal_fallbacks: bool = True
    timeout_seconds: float = 600


class AgentsCfg(BaseModel):
    max_tokens_per_wake: int = 8000
    worker_max_tokens: int = 4000
    context_chars: int = 36000
    max_new_tasks_per_wake: int = 8
    max_review_rounds: int = 4
    max_followup_depth: int = 2
    max_open_missions: int = 3
    max_owner_decisions_per_day: int = 3
    lead_tier: str = "sonnet"            # department leads (planning, review, dept reports); the CEO stays on opus


class BudgetCfg(BaseModel):
    monthly_cap_usd: float
    estimate_margin: float = 1.2
    thresholds: list[float] = Field(default_factory=lambda: [0.75, 1.0])
    lines: dict[str, float]
    spill: dict[str, str] = Field(default_factory=dict)
    raise_step_usd: float = 5            # size of an owner-approved line raise after a budget park
    pace: bool = True                    # spread the month: spend by day N may not pass N/days-in-month of the cap
    pace_buffer_days: float = 1          # ...plus this many days of allowance (the brief line is exempt)

    @model_validator(mode="after")
    def _check(self):
        total = sum(self.lines.values())
        if total > self.monthly_cap_usd + 1e-9:
            raise ValueError(f"budget lines sum to ${total}, above monthly cap ${self.monthly_cap_usd}")
        for src, dst in self.spill.items():
            if src not in self.lines or dst not in self.lines:
                raise ValueError(f"spill {src}->{dst} names an unknown line")
        return self


class PrintifyTemplate(BaseModel):
    blueprint_id: int
    print_provider_id: int
    variant_id: int
    position: str = "front"
    price_usd: float
    # Colour name -> variant id, for a product sold in several body colours (the coloured mug). A design enables
    # the variants of its own mug_colors; the print area gets no background, so the mug colour shows.
    variants: dict[str, int] = Field(default_factory=dict)


class ShopCfg(BaseModel):
    etsy_shop_id: int | None = None          # the owner's live Etsy shop; None = not open yet
    raise_prices_after_sales: int = 5        # owner's intro-pricing plan (2026-12-01)
    raise_prices_after_reviews: int = 3      # both 0 = no raise plan (owner 2026-12-05: prices are fixed)
    # Printify draft products made from approved designs, per design product type (owner decision 2026-12-01).
    # A product type without a template gets only the media-library upload.
    printify_templates: dict[str, PrintifyTemplate] = Field(default_factory=dict)


class Config(BaseModel):
    mode: Literal["build", "live"] = "build"
    timezone: str = "America/New_York"
    db_path: str = "data/agentco.db"
    vault_path: str = "~/AgentCo-Vault"
    company: dict = Field(default_factory=lambda: {"name": "Agent Company"})
    dispatcher: DispatcherCfg = Field(default_factory=DispatcherCfg)
    models: dict[str, dict[str, str]]
    pricing: dict
    budget: BudgetCfg
    ollama: OllamaCfg = Field(default_factory=OllamaCfg)
    anthropic: AnthropicCfg = Field(default_factory=AnthropicCfg)
    agents: AgentsCfg = Field(default_factory=AgentsCfg)
    worker_start_floor: dict[str, str] = Field(default_factory=lambda: {"build": "local", "live": "haiku"})
    departments: list[Department] = Field(default_factory=list)
    roles: list[Role] = Field(default_factory=list)
    research: ResearchCfg = Field(default_factory=ResearchCfg)
    schedules: list[Schedule] = Field(default_factory=list)
    vault: VaultCfg = Field(default_factory=VaultCfg)
    notify: NotifyCfg = Field(default_factory=NotifyCfg)
    reports: ReportsCfg = Field(default_factory=ReportsCfg)
    api: ApiCfg = Field(default_factory=ApiCfg)
    power: PowerCfg = Field(default_factory=PowerCfg)
    shop: ShopCfg = Field(default_factory=ShopCfg)

    @model_validator(mode="after")
    def _check(self):
        for mode in ("build", "live"):
            missing = [t for t in TIERS if t not in self.models.get(mode, {})]
            if missing:
                raise ValueError(f"models.{mode} missing tiers: {missing}")
        paid = [m for m in self.models["build"].values() if not m.startswith("ollama/")]
        if paid:
            raise ValueError(f"build mode must use only ollama/* models, got {paid}")
        if self.agents.lead_tier not in TIERS:
            raise ValueError(f"agents.lead_tier must be one of {TIERS}")
        for d in self.departments:
            if f"lead.{d.key}" not in self.budget.lines:
                raise ValueError(f"department {d.key} has no budget line lead.{d.key}")
        if any(bad in self.vault_path for bad in FORBIDDEN_VAULTS):
            raise ValueError("vault_path points at a vault this system must never touch")
        keys = [r.key for r in self.roles]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate role keys")
        dept_keys = {d.key for d in self.departments}
        for r in self.roles:
            if r.department not in dept_keys:
                raise ValueError(f"role {r.key} names unknown department {r.department}")
        return self

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def model_for(self, tier: str) -> str:
        return self.models[self.mode][tier]

    def start_floor(self) -> str:
        return self.worker_start_floor.get(self.mode, "local")

    def roles_for(self, dept_key: str) -> list[Role]:
        return [r for r in self.roles if r.department == dept_key]

    def role(self, key: str) -> Role | None:
        return next((r for r in self.roles if r.key == key), None)

    def department(self, key: str) -> Department | None:
        return next((d for d in self.departments if d.key == key), None)


def load(path: str | Path = "config.yaml", env_path: str | Path | None = ".env") -> Config:
    if env_path and Path(env_path).exists():
        load_dotenv(env_path)
    with open(path) as f:
        cfg = Config.model_validate(yaml.safe_load(f))
    cfg.vault_path = os.path.expanduser(cfg.vault_path)
    return cfg
