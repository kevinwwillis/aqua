"""Durable answer delivery, independent of any vendor's model execution."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from aqua.server import create_app
from aqua.store import Store


def question(session="session-a", consumer="consumer-a"):
    return {
        "title": "Choose a format", "project": "/project", "session_name": "Delivery test",
        "session_id": session, "context": "Choose the output format.", "blocking": False,
        "questions": [{"question": "Which format?", "options": [{"label": "PDF"}, {"label": "HTML"}]}],
        "delivery": {"consumer_id": consumer, "client": "opencode", "session_id": session},
    }


def test_registration_and_terminal_event_are_durable(tmp_path):
    path = tmp_path / "questions.db"
    store = Store(path)
    q = store.create(question())
    assert store.delivery(q["id"])["state"] == "waiting"
    assert store.claim_deliveries("consumer-a") == []
    store.set_aside(q["id"], True)
    assert store.claim_deliveries("consumer-a") == []
    answer = {"answers": [None], "note": "Explain first", "cancelled": False}
    store.finish(q["id"], "answered", answer)
    restarted = Store(path)
    claimed = restarted.claim_deliveries("consumer-a")
    assert len(claimed) == 1
    assert claimed[0]["question"]["answer"] == answer
    assert claimed[0]["delivery"]["session_id"] == "session-a"
    assert restarted.delivery(q["id"])["state"] == "leased"
    assert "lease_token" not in restarted.delivery(q["id"])


def test_expired_lease_and_lost_ack_do_not_drop_answer(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("aqua.store.time.time", lambda: clock[0])
    store = Store(tmp_path / "questions.db")
    q = store.create(question())
    store.finish(q["id"], "answered", {"answers": ["HTML"]})
    first = store.claim_deliveries("consumer-a")[0]["delivery"]
    assert store.claim_deliveries("consumer-b") == []
    assert store.claim_deliveries("consumer-a") == []
    clock[0] += 61
    monkeypatch.setattr("aqua.delivery_clients.notification", lambda q: "new renderer version")
    second = store.claim_deliveries("consumer-a")[0]["delivery"]
    assert second["notification"] == first["notification"]
    assert second["lease_token"] != first["lease_token"]
    assert second["attempts"] == 2
    assert not store.acknowledge_delivery(q["id"], "consumer-a", first["lease_token"], "admitted")
    assert not store.acknowledge_delivery(q["id"], "consumer-b", second["lease_token"], "admitted")
    assert store.acknowledge_delivery(q["id"], "consumer-a", second["lease_token"], "admitted")
    assert store.acknowledge_delivery(q["id"], "consumer-a", second["lease_token"], "admitted")
    assert store.claim_deliveries("consumer-a") == []


def test_retry_keeps_diagnostic_and_original_outcome(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("aqua.store.time.time", lambda: clock[0])
    store = Store(tmp_path / "questions.db")
    q = store.create(question())
    store.finish(q["id"], "withdrawn", None)
    first = store.claim_deliveries("consumer-a")[0]
    assert first["question"]["status"] == "withdrawn"
    assert store.acknowledge_delivery(q["id"], "consumer-a", first["delivery"]["lease_token"],
                                      "retry", "Client unavailable")
    assert store.delivery(q["id"])["last_error"] == "Client unavailable"
    assert store.claim_deliveries("consumer-a") == []
    clock[0] += 11
    assert store.claim_deliveries("consumer-a")[0]["question"]["status"] == "withdrawn"


def test_concurrent_workers_claim_each_question_once(tmp_path):
    path = tmp_path / "questions.db"
    first, second = Store(path), Store(path)
    for n in range(8):
        q = first.create(question(session=f"session-{n}"))
        first.finish(q["id"], "answered", {"answers": ["PDF"]})
    with ThreadPoolExecutor(max_workers=2) as pool:
        batches = list(pool.map(lambda store: store.claim_deliveries("consumer-a"), (first, second)))
    ids = [item["question"]["id"] for batch in batches for item in batch]
    assert len(ids) == len(set(ids)) == 8


def test_registration_failure_rolls_back_question(tmp_path):
    store = Store(tmp_path / "questions.db")
    store._db.execute("CREATE TRIGGER reject_delivery BEFORE INSERT ON deliveries "
                      "BEGIN SELECT RAISE(ABORT, 'injected registration failure'); END")
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError, match="injected registration failure"):
        store.create(question())
    assert store.list("waiting") == []


def test_http_delivery_contract_and_validation(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        assert client.post("/api/questions", json={**question(), "blocking": True}).status_code == 422
        assert client.post("/api/questions", json={**question(), "session_id": "other"}).status_code == 422
        q = client.post("/api/questions", json=question()).json()
        client.post(f"/api/questions/{q['id']}/answer", json={"cancelled": True})
        claimed = client.post("/api/deliveries/consumer-a/claim").json()["items"][0]
        assert claimed["question"]["answer"]["cancelled"] is True
        receipt = {"consumer_id": "consumer-a", "lease_token": claimed["delivery"]["lease_token"],
                   "outcome": "admitted"}
        assert client.post(f"/api/questions/{q['id']}/delivery", json={**receipt, "outcome": "retry"}).status_code == 422
        response = client.post(f"/api/questions/{q['id']}/delivery", json=receipt)
        assert response.status_code == 200 and response.json()["state"] == "admitted"
        assert client.get(f"/api/questions/{q['id']}/delivery").json()["admitted_at"] is not None
        assert client.post("/api/deliveries/consumer-a/claim?limit=51").status_code == 422


def test_a_failed_delivery_is_terminal_and_keeps_its_error(tmp_path):
    store = Store(tmp_path / "questions.db")
    q = store.create(question())
    store.finish(q["id"], "answered", {"answers": ["PDF"]})
    lease = store.claim_deliveries("consumer-a")[0]["delivery"]["lease_token"]
    assert store.acknowledge_delivery(q["id"], "consumer-a", lease, "failed", "Claude did not take the answer in")
    route = store.delivery(q["id"])
    assert route["state"] == "failed" and route["last_error"] == "Claude did not take the answer in"
    assert store.claim_deliveries("consumer-a") == []
    assert not store.acknowledge_delivery(q["id"], "consumer-a", lease, "admitted")
    assert store.get(q["id"])["answer"] == {"answers": ["PDF"]}
