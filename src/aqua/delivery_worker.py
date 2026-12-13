"""Background consumption of Aqua's durable outbox using an idempotent native adapter."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager

import httpx

from .delivery_clients import DeliveryError, DeliveryFailed, DeliverySent

log = logging.getLogger(__name__)


class BackgroundDelivery:
    def __init__(self, api: httpx.AsyncClient, consumer_id: str, admit: Callable[[dict, dict], None],
                 sessions: Callable[[], list[str]] | None = None,
                 desktop: Callable[[], tuple[str, str] | None] | None = None,
                 settled: Callable[[str], None] | None = None):
        """sessions: the conversations this process may write to, asked on every step (None: any).
        desktop: the desktop app conversation this process runs in and its current session id, for notices.
        settled: told a question's ID once the server has accepted its final outcome."""
        self.api = api
        self.consumer_id = consumer_id
        self.admit = admit
        self.sessions = sessions
        self.desktop = desktop
        self.settled = settled

    async def step(self) -> bool:
        """One lease at a time so later records cannot expire while an earlier admission runs."""
        params: dict = {"limit": 1}
        owned = None
        if self.sessions is not None:
            owned = await asyncio.to_thread(self.sessions)
            if not owned:
                return False  # nothing here is this process's to write; claim nothing, lease nothing
            params["session"] = owned
            params["notices"] = "true"  # card-less notices for these conversations (notices.py)
            try:
                here = await asyncio.to_thread(self.desktop) if self.desktop else None
            except Exception:
                here = None  # notices for the desktop conversation wait; answers must never stall on this
            if here and here[1] in owned:
                params["desktop"], params["desktop_session"] = here
        response = await self.api.post(f"/api/deliveries/{self.consumer_id}/claim", params=params)
        response.raise_for_status()
        items = response.json()["items"]
        if not items:
            return False
        question, route = items[0]["question"], items[0]["delivery"]
        receipt = {"consumer_id": self.consumer_id, "lease_token": route["lease_token"], "outcome": "admitted"}
        try:
            if owned is not None and question.get("session_id") not in owned:
                # A server that predates the filter handed over another conversation's answer.
                raise DeliveryError("Claimed for a conversation that another process owns; not written from here")
            await asyncio.to_thread(self.admit, question, route)
        except DeliveryFailed as exc:
            receipt.update(outcome="failed", error=str(exc))
        except DeliverySent as exc:
            receipt.update(outcome="retry", error=str(exc), sent=True)
        except DeliveryError as exc:
            receipt.update(outcome="retry", error=str(exc))
        response = await self.api.post(f"/api/questions/{question['id']}/delivery", json=receipt)
        response.raise_for_status()
        if self.settled and receipt["outcome"] != "retry":
            await asyncio.to_thread(self.settled, question["id"])
        return True

    async def run(self, interval: float = 2.0) -> None:
        while True:
            try:
                if await self.step():
                    continue
            except Exception:
                # The lease remains durable. Never leak answer text, tokens, URLs or native output.
                log.warning("Aqua delivery remains pending; background worker will retry")
            await asyncio.sleep(interval)

    @asynccontextmanager
    async def running(self):
        task = asyncio.create_task(self.run(), name="aqua-answer-delivery")
        try:
            yield self
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
