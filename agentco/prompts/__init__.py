"""Charters (standing role prompts). Every charter ends with the shared hard rules.

Charters are static text so the provider can cache them; never put timestamps or
per-wake data here.
"""
from functools import cache
from importlib import resources


@cache
def _read(name: str) -> str:
    return resources.files(__package__).joinpath("charters", f"{name}.md").read_text().strip()


@cache
def charter(role: str) -> str:
    return f"{_read(role)}\n\n{_read('rules')}"


def department_charter(dept_key: str) -> str:
    """Lead charter = generic lead role + the department's own charter (if any)."""
    try:
        specific = _read(dept_key)
    except FileNotFoundError:
        specific = ""
    return f"{_read('lead')}\n\n{specific}\n\n{_read('rules')}".replace("\n\n\n\n", "\n\n")
