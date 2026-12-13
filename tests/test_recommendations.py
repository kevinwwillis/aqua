"""Recommendations are question data, never user decisions."""

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient

from aqua.server import create_app


VERDICT = {"question": "Which changes?", "kind": "verdict", "items": ["first", "second"],
           "options": [{"label": "Apply"}, {"label": "Leave"}], "recommended": ["Apply", "Leave"]}
RANK = {"question": "What order?", "kind": "rank", "items": ["first", "second", "third"],
        "recommended": ["third", "first", "second"]}


def payload(questions):
    return {"title": "Recommendations", "project": "/test", "session_name": "Test",
            "blocking": False, "context": "Why.", "questions": questions}


def test_recommendations_survive_reopen_without_answering(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        response = client.post("/api/questions", json=payload([VERDICT, RANK]))
        assert response.status_code == 201
        qid = response.json()["id"]
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        question = client.get(f"/api/questions/{qid}").json()
        assert question["status"] == "waiting" and question["answer"] is None
        assert [q["recommended"] for q in question["questions"]] == [VERDICT["recommended"], RANK["recommended"]]
        # The person can select the opposite of the proposal or leave an item unresolved.
        actual = [[{"item": "first", "verdict": "Leave", "note": "my decision"},
                   {"item": "second", "verdict": None, "note": "not decided"}],
                  ["second", "third", "first"]]
        answer = client.post(f"/api/questions/{qid}/answer", json={"answers": actual})
        assert answer.status_code == 200
        assert answer.json()["answer"]["answers"] == actual


@pytest.mark.parametrize("question", [
    dict(VERDICT, recommended=["Apply"]),
    dict(VERDICT, recommended=["Apply", "Leave", "Apply"]),
    dict(VERDICT, recommended=["Apply", "Unknown"]),
    dict(VERDICT, recommended=["Apply", None]),
    dict(VERDICT, recommended="Apply"),
    dict(RANK, recommended=["first", "first", "third"]),
    dict(RANK, recommended=["first", "second"]),
    dict(RANK, recommended=["first", "second", "unknown"]),
    {"question": "Pick?", "options": [{"label": "Apply"}], "recommended": ["Apply"]},
])
def test_invalid_recommendations_do_not_create_questions(tmp_path, question):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        assert client.post("/api/questions", json=payload([question])).status_code == 422
        assert client.get("/api/questions").json()["items"] == []


def test_legacy_omission_and_skips_do_not_apply_recommendations(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        legacy = {k: v for k, v in VERDICT.items() if k != "recommended"}
        q = client.post("/api/questions", json=payload([legacy, RANK])).json()
        assert q["questions"][0]["recommended"] == []
        answer = client.post(f"/api/questions/{q['id']}/answer", json={"answers": [None, None]})
        assert answer.json()["answer"]["answers"] == [None, None]
        q = client.post("/api/questions", json=payload([VERDICT])).json()
        cancelled = client.post(f"/api/questions/{q['id']}/answer", json={"cancelled": True}).json()
        assert cancelled["answer"]["cancelled"] and cancelled["answer"]["answers"] == []


def test_mcp_forwards_recommendations(server):
    from test_mcp import call  # Only this integration case depends on the optional MCP extra.

    result, text = anyio.run(call, server, "ask_user", {
        "title": "Recommendations", "context": "Proposals for review", "questions": [VERDICT, RANK]},
        None, {"ai.opencode/sessionID": "origin-recommendations"})
    assert not result.is_error, text
    question = httpx.get(server + "/api/questions").json()["items"][0]
    assert [q["recommended"] for q in question["questions"]] == [VERDICT["recommended"], RANK["recommended"]]
    assert question["status"] == "waiting" and question["answer"] is None
