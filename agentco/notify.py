"""Phone push via ntfy (https://ntfy.sh). The topic lives in .env as NTFY_TOPIC.

Pushes go through a public server, so messages carry no research content: only that the
brief is ready, how many decisions wait, and a link. A failed push is logged, never raised.
"""
from __future__ import annotations

import logging
import os

import httpx

from .config import NotifyCfg

log = logging.getLogger("agentco.notify")


class Ntfy:
    def __init__(self, cfg: NotifyCfg, client: httpx.Client | None = None):
        self.cfg = cfg
        self.client = client or httpx.Client(timeout=10)

    def send(self, title: str, message: str, click: str | None = None, tags: str = "") -> bool:
        topic = os.environ.get("NTFY_TOPIC", "").strip()
        if not topic:
            log.info("push skipped (NTFY_TOPIC not set): %s", title)
            return False
        headers = {"Title": title.encode("ascii", "replace").decode()}
        if click:
            headers["Click"] = click
        if tags:
            headers["Tags"] = tags
        try:
            r = self.client.post(f"{self.cfg.server.rstrip('/')}/{topic}", content=message.encode(), headers=headers)
            r.raise_for_status()
        except httpx.HTTPError as e:
            log.warning("push failed: %s", e)
            return False
        return True


class RecordingNotifier:
    """Test double: remembers pushes instead of sending them."""

    def __init__(self):
        self.sent: list[dict] = []

    def send(self, title: str, message: str, click: str | None = None, tags: str = "") -> bool:
        self.sent.append({"title": title, "message": message, "click": click, "tags": tags})
        return True
