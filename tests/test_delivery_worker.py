import asyncio

import httpx

from aqua.delivery_clients import DeliveryError
from aqua.delivery_worker import BackgroundDelivery
from test_delivery import question


def test_background_worker_delivers_after_creator_returns_and_reconnects(server):
    async def scenario():
        admitted = []
        async with httpx.AsyncClient(base_url=server, timeout=15) as api:
            q = (await api.post("/api/questions", json=question())).json()
            # No worker was connected when the answer arrived.
            await api.post(f"/api/questions/{q['id']}/answer", json={"answers": ["HTML"]})
            worker = BackgroundDelivery(api, "consumer-a", lambda q, route: admitted.append((q, route)))
            async with worker.running():
                for _ in range(100):
                    state = (await api.get(f"/api/questions/{q['id']}/delivery")).json()
                    if state["state"] == "admitted":
                        break
                    await asyncio.sleep(0.02)
                assert state["state"] == "admitted"
            assert len(admitted) == 1
            assert admitted[0][0]["answer"]["answers"] == ["HTML"]
            assert admitted[0][1]["session_id"] == "session-a"
            # A new worker does not replay an acknowledged record.
            assert not await BackgroundDelivery(api, "consumer-a", worker.admit).step()
    asyncio.run(scenario())


def test_native_error_is_visible_and_does_not_acknowledge(server):
    async def scenario():
        async with httpx.AsyncClient(base_url=server, timeout=15) as api:
            q = (await api.post("/api/questions", json=question())).json()
            await api.delete(f"/api/questions/{q['id']}")
            def unavailable(q, route):
                raise DeliveryError("Native client unavailable")
            worker = BackgroundDelivery(api, "consumer-a", unavailable)
            assert await worker.step()
            state = (await api.get(f"/api/questions/{q['id']}/delivery")).json()
            assert state["state"] == "ready" and state["last_error"] == "Native client unavailable"
            assert not await worker.step()  # Retry backoff, not a busy loop.
    asyncio.run(scenario())
