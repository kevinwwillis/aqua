import asyncio
import os

import httpx
import pytest

from aqua import context_follow as cf


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def follower(sent, statuses=None, code=200):
    async def send(qid, session, markdown):
        sent.append((qid, session, markdown))
        return code
    async def status(qid):
        return (statuses or {}).get(qid, "waiting")
    async def render(text, base):
        return text.upper()
    clock = Clock()
    return cf.ContextFollower(send, status, render, clock), clock


def touch(path, text, bump):
    path.write_text(text, encoding="utf-8")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + bump))  # file systems with coarse timestamps


def test_an_edit_is_sent_once_after_the_quiet_period(tmp_path):
    doc = tmp_path / "card.md"
    doc.write_text("first", encoding="utf-8")
    sent = []
    f, clock = follower(sent)
    f.follow("q1", doc, "s-1", "first")
    touch(doc, "second", 10_000_000)
    asyncio.run(f.tick())  # sees the change
    clock.now += cf.QUIET - 0.5
    asyncio.run(f.tick())
    assert sent == []  # still inside the quiet period
    clock.now += 1
    asyncio.run(f.tick())
    assert sent == [("q1", "s-1", "SECOND")]
    clock.now += 10
    asyncio.run(f.tick())
    assert len(sent) == 1  # nothing changed since


def test_a_run_of_edits_arrives_as_one_update(tmp_path):
    doc = tmp_path / "card.md"
    doc.write_text("a", encoding="utf-8")
    sent = []
    f, clock = follower(sent)
    f.follow("q1", doc, "s-1", "a")
    for i, text in enumerate(["ab", "abc", "abcd"]):
        touch(doc, text, (i + 1) * 10_000_000)
        asyncio.run(f.tick())
        clock.now += 1
    clock.now += cf.QUIET
    asyncio.run(f.tick())
    assert [m for _, _, m in sent] == ["ABCD"]


def test_saving_the_same_text_sends_nothing(tmp_path):
    doc = tmp_path / "card.md"
    doc.write_text("same", encoding="utf-8")
    sent = []
    f, clock = follower(sent)
    f.follow("q1", doc, "s-1", "same")
    touch(doc, "same", 10_000_000)
    asyncio.run(f.tick())
    clock.now += cf.QUIET + 1
    asyncio.run(f.tick())
    assert sent == []


@pytest.mark.parametrize("code", [403, 404, 409])
def test_a_card_that_no_longer_waits_is_dropped(tmp_path, code):
    doc = tmp_path / "card.md"
    doc.write_text("x", encoding="utf-8")
    sent = []
    f, clock = follower(sent, code=code)
    f.follow("q1", doc, "s-1", "x")
    touch(doc, "y", 10_000_000)
    asyncio.run(f.tick())
    clock.now += cf.QUIET + 1
    asyncio.run(f.tick())
    assert "q1" not in f.cards


def test_status_check_drops_answered_cards_without_an_edit(tmp_path):
    doc = tmp_path / "card.md"
    doc.write_text("x", encoding="utf-8")
    f, clock = follower([], statuses={"q1": "answered"})
    f.follow("q1", doc, "s-1", "x")
    clock.now += cf.STATUS_EVERY + 1
    asyncio.run(f.tick())
    assert "q1" not in f.cards


def test_a_failed_send_is_retried(tmp_path):
    doc = tmp_path / "card.md"
    doc.write_text("x", encoding="utf-8")
    sent, calls = [], {"n": 0}
    async def send(qid, session, markdown):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("down")
        sent.append(markdown)
        return 200
    async def status(qid):
        return "waiting"
    async def render(text, base):
        return text
    clock = Clock()
    f = cf.ContextFollower(send, status, render, clock)
    f.follow("q1", doc, "s-1", "x")
    touch(doc, "y", 10_000_000)
    asyncio.run(f.tick())
    clock.now += cf.QUIET + 1
    asyncio.run(f.tick())
    assert sent == []
    clock.now += cf.RETRY_FIRST + 1  # after the first back-off
    asyncio.run(f.tick())
    assert sent == ["y"]


@pytest.mark.parametrize("bad", ["relative", "missing", "large"])
def test_read_document_refuses_unusable_paths(tmp_path, bad):
    path = {"relative": cf.Path("card.md"), "missing": tmp_path / "none.md", "large": tmp_path / "big.md"}[bad]
    if bad == "large":
        path.write_bytes(b"x" * (cf.MAX_BYTES + 1))
    with pytest.raises(ValueError):
        cf.read_document(path)


def test_mcp_asks_from_a_document_and_follows_its_edits(server, tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from aqua import mcp_server as m
    monkeypatch.setenv("AQUA_CONSUMER_ID", "test-installation")
    monkeypatch.setenv("AQUA_OPENCODE_SERVICE_FILE", str(tmp_path / "service.json"))
    monkeypatch.setattr(m, "_native_ready", lambda node: True)
    monkeypatch.setattr(cf, "QUIET", 0.3)
    monkeypatch.setattr(cf, "TICK", 0.1)

    class NoNativeWorker:
        def __init__(self, *args, **kwargs):
            pass
        @asynccontextmanager
        async def running(self):
            yield self
    monkeypatch.setattr(m, "BackgroundDelivery", NoNativeWorker)
    doc = tmp_path / "card.md"
    doc.write_text("# First draft", encoding="utf-8")

    async def scenario():
        async with m.lifespan(None) as state:
            ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=state,
                meta={"ai.opencode/sessionID": "origin-a"}))
            with pytest.raises(m.ToolError, match="not both"):
                await m.ask_user("T", [m.Question(question="Q?")], ctx, context="x", context_file=str(doc))
            with pytest.raises(m.ToolError, match="does not exist"):
                await m.ask_user("T", [m.Question(question="Q?")], ctx, context_file=str(tmp_path / "no.md"))
            text = await m.ask_user("T", [m.Question(question="Q?")], ctx, context_file=str(doc))
            assert "Edits to the document now update the card" in text
            q = httpx.get(server + "/api/questions").json()["items"][0]
            assert q["context"] == "# First draft" and q["context_version"] == 1
            touch(doc, "# Fixed draft", 10_000_000)
            for _ in range(50):
                await asyncio.sleep(0.1)
                q = httpx.get(server + f"/api/questions/{q['id']}").json()
                if q["context_version"] == 2:
                    break
            assert q["context"] == "# Fixed draft" and q["context_version"] == 2
            await m.withdraw_question(q["id"], ctx)
            assert q["id"] not in state["follower"].cards
    asyncio.run(scenario())


@pytest.mark.parametrize("latest, seen, expected", [
    (1, None, None),
    (3, 3, "answered the latest version of the card's text (version 3)"),
    (3, 2, "WARNING: Ada answered with version 2 of the card's text on screen; it was updated to version 3"),
    (2, None, "which version Ada read is not recorded"),
])
def test_answer_reports_which_version_was_read(monkeypatch, latest, seen, expected):
    from aqua import cli
    monkeypatch.setenv("AQUA_USER_NAME", "Ada")
    q = {"id": "q1", "status": "answered", "answered_at": 1000, "context_version": latest,
         "questions": [{"question": "Go?"}], "answer": {"answers": ["Yes"], "context_version": seen}}
    text = cli.format_answer(q)
    if expected:
        assert expected in text
    else:
        assert "version" not in text


def test_an_edit_made_while_the_card_was_created_is_sent(tmp_path):
    doc = tmp_path / "card.md"
    doc.write_text("v1", encoding="utf-8")
    before = cf.file_stamp(doc)  # taken before the ask read the file
    touch(doc, "v2 edited during the ask", 10_000_000)
    sent = []
    f, clock = follower(sent)
    f.follow("q1", doc, "s-1", "v1", before)
    asyncio.run(f.tick())
    clock.now += cf.QUIET + 1
    asyncio.run(f.tick())
    assert [m for _, _, m in sent] == ["V2 EDITED DURING THE ASK"]


def test_server_errors_back_off_instead_of_retrying_every_second(tmp_path):
    doc = tmp_path / "card.md"
    doc.write_text("x", encoding="utf-8")
    sent = []
    f, clock = follower(sent, code=500)
    f.follow("q1", doc, "s-1", "x")
    touch(doc, "y", 10_000_000)
    asyncio.run(f.tick())
    clock.now += cf.QUIET
    for _ in range(120):  # two minutes of one-second ticks
        clock.now += 1
        asyncio.run(f.tick())
    assert 3 <= len(sent) <= 8 and "q1" in f.cards


@pytest.mark.parametrize("code", [400, 401, 413, 422])
def test_refused_text_is_not_resent_until_the_next_edit(tmp_path, code):
    doc = tmp_path / "card.md"
    doc.write_text("x", encoding="utf-8")
    sent = []
    f, clock = follower(sent, code=code)
    f.follow("q1", doc, "s-1", "x")
    touch(doc, "y", 10_000_000)
    asyncio.run(f.tick())
    for _ in range(30):
        clock.now += 1
        asyncio.run(f.tick())
    assert len(sent) == 1
    touch(doc, "z", 20_000_000)
    for _ in range(6):
        clock.now += 1
        asyncio.run(f.tick())
    assert len(sent) == 2


def test_text_too_long_after_rendering_is_not_sent(tmp_path, monkeypatch):
    monkeypatch.setattr(cf, "MAX_BYTES", 10)
    doc = tmp_path / "card.md"
    doc.write_text("short", encoding="utf-8")
    sent = []
    f, clock = follower(sent)
    f.follow("q1", doc, "s-1", "short")
    touch(doc, "now longer", 10_000_000)  # 10 bytes: passes the file check
    async def render(text, base):
        return text * 3  # links rewritten to longer addresses
    f._render = render
    asyncio.run(f.tick())
    clock.now += cf.QUIET + 1
    asyncio.run(f.tick())
    assert sent == []


def test_dismissed_card_has_no_version_line(monkeypatch):
    from aqua import cli
    monkeypatch.setenv("AQUA_USER_NAME", "Ada")
    q = {"id": "q1", "status": "answered", "answered_at": 1000, "context_version": 3,
         "questions": [{"question": "Go?"}], "answer": {"cancelled": True, "context_version": 3}}
    assert "version" not in cli.format_answer(q)
