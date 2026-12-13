import re
import threading
import time

import pytest
from fastapi.testclient import TestClient

from aqua.server import create_app

ASK = {
    "title": "Pick a player engine",
    "project": "/home/ada/player",
    "session_name": "Backup migration",
    "context": "# Context\n\nSee [the test page](https://example.org).",
    "questions": [
        {"header": "Engine", "question": "Which engine?", "options": [{"label": "hls.js"}, {"label": "native"}]},
        {"header": "Old rule", "question": "Drop the old rule?", "options": [{"label": "Yes"}, {"label": "No"}],
         "multiSelect": True},
    ],
}


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        yield c


def test_ask_list_answer_round_trip(client):
    q = client.post("/api/questions", json=ASK).json()
    assert q["status"] == "waiting" and q["blocking"] is False
    items = client.get("/api/questions?status=waiting").json()["items"]
    assert [i["id"] for i in items] == [q["id"]]
    r = client.post(f"/api/questions/{q['id']}/answer", json={"answers": ["hls.js", ["Yes"]], "note": "ok"})
    assert r.status_code == 200 and r.json()["answer"]["answers"] == ["hls.js", ["Yes"]]
    assert client.get("/api/questions?status=waiting").json()["items"] == []
    assert client.post(f"/api/questions/{q['id']}/answer", json={"answers": ["a", None]}).status_code == 409


def test_title_session_and_project_are_required(client):
    for field in ("title", "session_name", "project"):
        bad = dict(ASK, **{field: "   "})
        assert client.post("/api/questions", json=bad).status_code == 422
        missing = {k: v for k, v in ASK.items() if k != field}
        assert client.post("/api/questions", json=missing).status_code == 422


def test_answer_count_must_match_unless_dismissed(client):
    q = client.post("/api/questions", json=ASK).json()
    assert client.post(f"/api/questions/{q['id']}/answer", json={"answers": ["x"]}).status_code == 422
    r = client.post(f"/api/questions/{q['id']}/answer", json={"cancelled": True})
    assert r.status_code == 200 and r.json()["answer"]["cancelled"] is True


def test_withdraw(client):
    q = client.post("/api/questions", json=ASK).json()
    assert client.delete(f"/api/questions/{q['id']}").json()["status"] == "withdrawn"
    assert client.post(f"/api/questions/{q['id']}/answer", json={"answers": ["a", None]}).status_code == 409


def test_wait_returns_when_answered(client):
    q = client.post("/api/questions", json=ASK).json()

    def answer_later():
        time.sleep(0.5)
        client.post(f"/api/questions/{q['id']}/answer", json={"answers": ["native", None]})

    threading.Thread(target=answer_later).start()
    start = time.monotonic()
    got = client.get(f"/api/questions/{q['id']}/wait?wait=10").json()
    assert got["status"] == "answered" and time.monotonic() - start < 5


def test_wait_times_out_while_waiting(client):
    q = client.post("/api/questions", json=ASK).json()
    assert client.get(f"/api/questions/{q['id']}/wait?wait=0.3").json()["status"] == "waiting"


def test_changes_long_poll_wakes_on_new_question(client):
    v = client.get("/api/questions").json()["version"]
    threading.Thread(target=lambda: (time.sleep(0.3), client.post("/api/questions", json=ASK))).start()
    assert client.get(f"/api/changes?since={v}&wait=10").json()["version"] > v


def test_media_upload_and_type_check(client):
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
    r = client.post("/api/media", files={"file": ("shot.png", png, "image/png")})
    assert r.status_code == 201
    assert client.get(r.json()["url"]).content == png
    assert client.post("/api/media", files={"file": ("x.exe", b"MZ", "application/x-msdownload")}).status_code == 415
    assert client.get("/media/..%2Faqua.db").status_code == 404


def test_inbox_page_is_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "<title>aqua</title>" in r.text


def test_svg_upload_is_refused_and_media_is_nosniff(client):
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'
    assert client.post("/api/media", files={"file": ("x.svg", svg, "image/svg+xml")}).status_code == 415
    r = client.post("/api/media", files={"file": ("a.png", b"\x89PNG\r\n\x1a\n", "image/png")})
    assert client.get(r.json()["url"]).headers["x-content-type-options"] == "nosniff"


def test_every_waiting_question_is_listed(client):
    ids = [client.post("/api/questions", json=ASK).json()["id"] for _ in range(205)]
    listed = [i["id"] for i in client.get("/api/questions").json()["items"]]
    assert listed == ids


def test_ipad_install_files_are_served(client):
    assert client.get("/manifest.webmanifest").headers["content-type"].startswith("application/manifest+json")
    assert client.get("/icons/icon-180.png").headers["content-type"] == "image/png"
    assert 'rel="apple-touch-icon"' in client.get("/").text


def test_tab_icon_is_served(client):
    assert 'rel="icon" type="image/svg+xml" href="icons/favicon.svg"' in client.get("/").text
    assert client.get("/icons/favicon.svg").headers["content-type"].startswith("image/svg+xml")
    ico = client.get("/favicon.ico")
    assert ico.status_code == 200 and ico.headers["content-type"] == "image/png"


def test_set_aside_keeps_the_question_waiting(client):
    """Set aside is the user's list, not an answer: the agent keeps waiting and sees no change."""
    q = client.post("/api/questions", json=ASK).json()
    assert q["set_aside_at"] is None
    v = client.get("/api/questions").json()["version"]
    r = client.post(f"/api/questions/{q['id']}/aside", json={"aside": True})
    assert r.status_code == 200 and r.json()["set_aside_at"] and r.json()["status"] == "waiting"
    assert client.get("/api/questions").json()["version"] > v  # the inbox on other devices redraws
    listed = client.get("/api/questions?status=waiting").json()["items"]
    assert [i["id"] for i in listed] == [q["id"]] and listed[0]["set_aside_at"]
    assert client.get(f"/api/questions/{q['id']}/wait?wait=0.2").json()["status"] == "waiting"
    back = client.post(f"/api/questions/{q['id']}/aside", json={"aside": False}).json()
    assert back["set_aside_at"] is None


def test_a_set_aside_question_can_still_be_answered(client):
    q = client.post("/api/questions", json=ASK).json()
    client.post(f"/api/questions/{q['id']}/aside", json={"aside": True})
    r = client.post(f"/api/questions/{q['id']}/answer", json={"answers": ["hls.js", None]})
    assert r.status_code == 200 and r.json()["status"] == "answered"


def test_set_aside_only_applies_to_waiting_questions(client):
    q = client.post("/api/questions", json=ASK).json()
    client.delete(f"/api/questions/{q['id']}")
    assert client.post(f"/api/questions/{q['id']}/aside", json={"aside": True}).status_code == 409
    assert client.post("/api/questions/nope/aside", json={"aside": True}).status_code == 404


def test_old_database_gains_the_set_aside_column(tmp_path):
    """A database created before set aside existed still opens and gains the column."""
    import sqlite3

    from aqua.store import Store

    db = sqlite3.connect(tmp_path / "aqua.db")
    db.executescript(
        "CREATE TABLE questions (id TEXT PRIMARY KEY, created_at REAL NOT NULL, project TEXT NOT NULL,"
        " session_name TEXT NOT NULL, session_id TEXT, host TEXT, title TEXT NOT NULL, context TEXT NOT NULL,"
        " questions TEXT NOT NULL, blocking INTEGER NOT NULL, status TEXT NOT NULL, answer TEXT, answered_at REAL);"
        "INSERT INTO questions VALUES ('old1', 1, 'p', 's', NULL, NULL, 't', '', '[]', 1, 'waiting', NULL, NULL);"
    )
    db.close()
    s = Store(tmp_path / "aqua.db")
    assert s.get("old1")["set_aside_at"] is None
    assert s.set_aside("old1", True)["set_aside_at"]
    assert s.get("old1")["blocking"] is True  # a question stored as blocking years ago still loads


def test_an_older_agent_session_can_still_ask(client):
    """MCP processes started before the blocking ask was removed send blocking=true; they must not get a 422."""
    body = {k: v for k, v in ASK.items() if k != "blocking"}
    assert client.post("/api/questions", json=body).json()["blocking"] is False  # nothing is blocking by default
    assert client.post("/api/questions", json={**body, "blocking": True}).status_code == 201


def test_fonts_and_viewer_are_served(client):
    css = client.get("/fonts.css").text
    names = re.findall(r"url\((fonts/[^)]+\.woff2)\)", css)
    assert len(names) >= 3
    for name in names:
        r = client.get("/" + name)
        assert r.status_code == 200 and r.headers["content-type"] == "font/woff2" and r.content[:4] == b"wOF2"
    assert len(re.findall(r"--font-(sans|serif|mono):", css)) == 3
    assert client.get("/vendor/photoswipe.esm.min.js").status_code == 200


def test_changes_reports_the_page_build(client):
    """The page reloads itself when a release changes its files: the poll carries their fingerprint."""
    b = client.get("/api/changes?since=-1&wait=0").json()["build"]
    assert len(b) == 12 and b == client.get("/api/changes?since=-1&wait=0").json()["build"]


def test_page_files_are_revalidated(client):
    """Without this, Safari kept an installed iPad app on an old page for hours after a release."""
    for path in ("/", "/shell.js", "/markdown.css", "/api/changes?since=-1&wait=0"):
        assert client.get(path).headers["cache-control"] == "no-cache", path


def test_token_guards_api_and_media_not_the_page(tmp_path):
    with TestClient(create_app(tmp_path, token="s3cret"), base_url="http://127.0.0.1") as c:
        assert c.get("/").status_code == 200 and c.get("/shell.js").status_code == 200
        assert c.get("/api/questions").status_code == 401
        assert c.get("/media/x.png").status_code == 401
        assert c.get("/api/questions", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert c.get("/api/questions", headers={"Authorization": "Bearer s3cret"}).status_code == 200
        assert c.post("/api/login", json={"token": "wrong"}).status_code == 401
        r = c.post("/api/login", json={"token": "s3cret"})
        assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower()
        assert c.get("/api/questions").status_code == 200  # the cookie from /api/login


def test_no_token_means_no_login(tmp_path, monkeypatch):
    monkeypatch.delenv("AQUA_TOKEN", raising=False)
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        assert c.get("/api/questions").status_code == 200
        assert c.post("/api/login", json={"token": "anything"}).status_code == 200


def test_unknown_host_is_refused(tmp_path, monkeypatch):
    """A page cannot reach a local server through a domain it points at 127.0.0.1 (DNS rebinding)."""
    monkeypatch.delenv("AQUA_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("AQUA_TOKEN", raising=False)
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        assert c.get("/api/questions").status_code == 200
        assert c.get("/api/questions", headers={"host": "localhost:18451"}).status_code == 200
        assert c.get("/api/questions", headers={"host": "[::1]:18451"}).status_code == 200
        assert c.get("/api/questions", headers={"host": "attacker.example"}).status_code == 400
        assert c.post("/api/questions", json=ASK, headers={"host": "attacker.example"}).status_code == 400
    with TestClient(create_app(tmp_path, allowed_hosts=["inbox.example:8460"]), base_url="http://inbox.example") as c:
        assert c.get("/api/questions").status_code == 200
        assert c.get("/", headers={"host": "127.0.0.1"}).status_code == 400
    with TestClient(create_app(tmp_path, token="t"), base_url="http://anything.example") as c:
        assert c.get("/").status_code == 200  # with a token, any host name; the token guards the data


def test_media_contents_must_match_the_claimed_type(client):
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'
    r = client.post("/api/media", files={"file": ("x.png", svg, "image/png")})
    assert r.status_code == 415
    assert client.get("/").headers["referrer-policy"] == "no-referrer"


KINDS = dict(ASK, questions=[
    {"header": "Findings", "question": "Fix or set aside?", "kind": "verdict",
     "options": [{"label": "Fix"}, {"label": "Set aside"}], "items": ["one", "two"]},
    {"header": "Order", "question": "Most important first?", "kind": "rank", "items": ["a", "b", "c"]},
])


def test_verdict_and_rank_round_trip(client):
    q = client.post("/api/questions", json=KINDS).json()
    assert [x["kind"] for x in q["questions"]] == ["verdict", "rank"]
    answers = [[{"item": "one", "verdict": "Fix", "note": "now"}, {"item": "two", "verdict": None}], ["c", "a", "b"]]
    r = client.post(f"/api/questions/{q['id']}/answer", json={"answers": answers})
    assert r.status_code == 200
    assert r.json()["answer"]["answers"] == [
        [{"item": "one", "verdict": "Fix", "note": "now"}, {"item": "two", "verdict": None, "note": ""}], ["c", "a", "b"]]


@pytest.mark.parametrize("answers", [
    [[{"item": "one", "verdict": "Maybe"}, {"item": "two"}], None],         # not a listed verdict
    [[{"item": "two"}, {"item": "one"}], None],                            # items out of order
    [[{"item": "one"}], None],                                              # an item missing
    [None, ["a", "b"]],                                                     # rank missing an item
    [None, ["a", "a", "b"]],                                                # rank repeats an item
    [None, "a"],                                                            # rank as text
])
def test_answers_must_fit_the_question_kind(client, answers):
    q = client.post("/api/questions", json=KINDS).json()
    assert client.post(f"/api/questions/{q['id']}/answer", json={"answers": answers}).status_code == 422


@pytest.mark.parametrize("question", [
    {"question": "Q?", "kind": "verdict", "items": ["a"], "options": [{"label": "only one"}]},
    {"question": "Q?", "kind": "verdict", "options": [{"label": "x"}, {"label": "y"}]},
    {"question": "Q?", "kind": "verdict", "items": ["a"], "options": [{"label": "x"}, {"label": "x"}]},
    {"question": "Q?", "kind": "rank", "items": ["only"]},
    {"question": "Q?", "kind": "rank", "items": ["a", "b"], "options": [{"label": "x"}]},
    {"question": "Q?", "kind": "rank", "items": ["a", "a"]},
    {"question": "Q?", "items": ["a", "b"]},
    {"question": "Q?", "kind": "rank", "items": ["a", "b"], "multiSelect": True},
])
def test_badly_formed_kinds_are_refused(client, question):
    assert client.post("/api/questions", json=dict(ASK, questions=[question])).status_code == 422


def test_choice_answers_stay_free_text(client):
    q = client.post("/api/questions", json=ASK).json()
    r = client.post(f"/api/questions/{q['id']}/answer", json={"answers": ["my own words", ["Yes", "typed"]]})
    assert r.status_code == 200


def test_config_gives_the_dictation_relay_address(tmp_path, monkeypatch):
    monkeypatch.delenv("AQUA_DICTATION_URL", raising=False)
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        assert c.get("/api/config").json()["dictation_url"] == ""
    monkeypatch.setenv("AQUA_DICTATION_URL", " wss://relay.example.ts.net:8470/dictate ")
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        assert c.get("/api/config").json()["dictation_url"] == "wss://relay.example.ts.net:8470/dictate"


def test_config_needs_the_token_when_one_is_set(tmp_path, monkeypatch):
    monkeypatch.setenv("AQUA_DICTATION_URL", "wss://relay.example.ts.net/dictate")
    with TestClient(create_app(tmp_path, token="s3cret"), base_url="http://127.0.0.1") as c:
        assert c.get("/api/config").status_code == 401
        r = c.get("/api/config", headers={"Authorization": "Bearer s3cret"})
        assert r.json()["dictation_url"] == "wss://relay.example.ts.net/dictate"


def test_asking_session_can_replace_context_while_waiting(client):
    q = client.post("/api/questions", json=dict(ASK, session_id="s-1")).json()
    assert q["context_version"] == 1 and q["context_updated_at"] is None
    since = client.get("/api/changes?wait=0").json()["version"]
    r = client.put(f"/api/questions/{q['id']}/context", json={"session_id": "s-1", "context": "# Fixed"})
    assert r.status_code == 200 and r.json()["context"] == "# Fixed" and r.json()["context_version"] == 2
    assert r.json()["context_updated_at"] and client.get("/api/changes?wait=0").json()["version"] > since
    # the same text again is not an update
    same = client.put(f"/api/questions/{q['id']}/context", json={"session_id": "s-1", "context": "# Fixed"})
    assert same.json()["context_version"] == 2


def test_only_the_asking_session_can_replace_context(client):
    q = client.post("/api/questions", json=dict(ASK, session_id="s-1")).json()
    assert client.put(f"/api/questions/{q['id']}/context", json={"session_id": "s-2", "context": "x"}).status_code == 403
    anon = client.post("/api/questions", json=ASK).json()  # no session: nobody can edit it
    assert client.put(f"/api/questions/{anon['id']}/context", json={"session_id": "s-1", "context": "x"}).status_code == 403
    assert client.put("/api/questions/nope/context", json={"session_id": "s-1", "context": "x"}).status_code == 404


def test_context_is_fixed_once_answered_and_answer_keeps_seen_version(client):
    q = client.post("/api/questions", json=dict(ASK, session_id="s-1")).json()
    client.put(f"/api/questions/{q['id']}/context", json={"session_id": "s-1", "context": "v2"})
    a = client.post(f"/api/questions/{q['id']}/answer", json={"answers": ["hls.js", ["Yes"]], "context_version": 2})
    assert a.json()["answer"]["context_version"] == 2
    late = client.put(f"/api/questions/{q['id']}/context", json={"session_id": "s-1", "context": "v3"})
    assert late.status_code == 409 and client.get(f"/api/questions/{q['id']}").json()["context"] == "v2"


def test_old_database_gains_context_version(tmp_path):
    import sqlite3
    from aqua.store import Store
    db = tmp_path / "aqua.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE questions (id TEXT PRIMARY KEY, created_at REAL NOT NULL, project TEXT NOT NULL,"
                " session_name TEXT NOT NULL, session_id TEXT, host TEXT, title TEXT NOT NULL, context TEXT NOT NULL,"
                " questions TEXT NOT NULL, blocking INTEGER NOT NULL, status TEXT NOT NULL, answer TEXT,"
                " answered_at REAL)")
    con.execute("INSERT INTO questions VALUES ('a', 1, 'p', 's', NULL, NULL, 't', 'c', '[]', 0, 'waiting', NULL, NULL)")
    con.commit(); con.close()
    assert Store(db).get("a")["context_version"] == 1


def test_a_card_without_context_is_refused(client):
    # An agent tool older than context_file drops that argument; the card must fail, not arrive blank.
    for blank in ("", "   \n"):
        r = client.post("/api/questions", json=dict(ASK, context=blank))
        assert r.status_code == 422 and "context_file" in r.text
    assert client.get("/api/questions").json()["items"] == []
