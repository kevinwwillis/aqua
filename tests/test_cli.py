import json
import os
import httpx
import pytest

from aqua import cli
from conftest import answer_when_posted


def post(server, **extra):
    body = {"title": "T", "project": "p", "session_name": "s", "context": "Why.", "questions": [{"question": "Q?"}], **extra}
    r = httpx.post(server + "/api/questions", json=body)
    r.raise_for_status()
    return r.json()["id"]


def test_the_removed_ask_names_the_mcp_tool_and_asks_nothing(server, capsys, monkeypatch):
    monkeypatch.setenv("AQUA_USER_NAME", "Ada")
    assert cli.main(["ask", "--title", "T", "--context-file", "c.md", "--question", "Q?", "--option", "x::y",
                     "--no-wait"]) == cli.EXIT_USE_TOOL
    assert "mcp__aqua__ask_ada or mcp__aqua__ask_user" in capsys.readouterr().err
    assert httpx.get(server + "/api/questions").json()["items"] == []
    assert cli.main(["ask", "--help"]) == cli.EXIT_USE_TOOL  # help on the removed command says where to ask
    monkeypatch.delenv("AQUA_USER_NAME")
    monkeypatch.setenv("AQUA_CONFIG", "missing.json")
    assert cli.main(["ask"]) == cli.EXIT_USE_TOOL
    err = capsys.readouterr().err
    assert "the MCP tool mcp__aqua__ask_user (" in err and "otherwise get it with check_answer" in err
    with pytest.raises(SystemExit):  # other commands still refuse arguments they do not know
        cli.main(["answer", "abc", "--bogus"])


def test_answer_waits_and_prints_the_answer(server, capsys, monkeypatch):
    monkeypatch.delenv("AQUA_USER_NAME", raising=False)
    qid = post(server)
    assert cli.main(["answer", qid]) == cli.EXIT_WAITING
    assert "still waiting" in capsys.readouterr().out
    answer_when_posted(server, ["Yes"], note="go ahead")
    assert cli.main(["answer", qid, "--wait", "--timeout", "20"]) == 0
    out = capsys.readouterr().out
    assert "-> Yes" in out and "go ahead" in out and "The user answered question" in out


def test_answer_with_timeout_while_waiting(server, capsys):
    qid = post(server)
    assert cli.main(["answer", qid, "--wait", "--timeout", "1", "--json"]) == cli.EXIT_WAITING
    assert json.loads(capsys.readouterr().out)["id"] == qid


def test_withdraw(server, capsys):
    qid = post(server)
    assert cli.main(["withdraw", qid]) == 0
    assert cli.main(["answer", qid]) == 0 and "was withdrawn" in capsys.readouterr().out


def test_local_images_are_uploaded(server, tmp_path):
    (tmp_path / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n0000")
    out = cli.attach_local_media("See ![plot](shot.png) and [web](https://example.org)", tmp_path)
    assert "](/media/" in out and "(https://example.org)" in out


def test_verdict_and_rank_answer_text(server, capsys):
    qid = post(server, questions=[
        {"header": "Findings", "question": "Fix or set aside?", "kind": "verdict", "items": ["one", "two"],
         "options": [{"label": "Fix"}, {"label": "Set aside"}]},
        {"header": "Order", "question": "Most important first?", "kind": "rank", "items": ["a", "b", "c"]}])
    answer = {"answers": [[{"item": "one", "verdict": "Fix", "note": "now"}, {"item": "two", "verdict": None}],
                          ["c", "a", "b"]]}
    assert httpx.post(f"{server}/api/questions/{qid}/answer", json=answer).status_code == 200
    assert cli.main(["answer", qid]) == 0
    out = capsys.readouterr().out
    assert "-> one: Fix (note: now)" in out and "-> two: no verdict" in out
    assert "-> 1. c\n-> 2. a\n-> 3. b" in out


def test_user_name_setting(monkeypatch):
    monkeypatch.setenv("AQUA_USER_NAME", "ada")
    assert cli.user_name() == "ada" and cli.user_name(cap=True) == "Ada"


def test_config_file_and_env_override(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text('{"url": "http://example.test:1/", "user_name": "Ada"}', encoding="utf-8")
    monkeypatch.setenv("AQUA_CONFIG", str(cfg))
    monkeypatch.delenv("AQUA_URL", raising=False)
    monkeypatch.delenv("AQUA_USER_NAME", raising=False)
    assert cli.base_url() == "http://example.test:1" and cli.user_name() == "Ada"
    monkeypatch.setenv("AQUA_USER_NAME", "Bo")
    assert cli.user_name() == "Bo"
    monkeypatch.setenv("AQUA_CONFIG", str(tmp_path / "missing.json"))
    monkeypatch.delenv("AQUA_USER_NAME")
    assert cli.base_url() == cli.DEFAULT_URL and cli.user_name() == "the user"


def test_cli_sends_the_token(tmp_path, monkeypatch, capsys):
    import socket, threading, time
    import uvicorn
    from aqua.server import create_app
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(create_app(tmp_path, token="tok"), host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=srv.run, daemon=True).start()
    time.sleep(0.5)
    monkeypatch.setenv("AQUA_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("AQUA_CONFIG", str(tmp_path / "none.json"))
    monkeypatch.delenv("AQUA_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="401"):
        cli.request("GET", "/api/questions")
    monkeypatch.setenv("AQUA_TOKEN", "tok")
    img = tmp_path / "p.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 20)
    assert "](/media/" in cli.attach_local_media("![p](p.png)", tmp_path)
    assert cli.request("GET", "/api/questions")["items"] == []
    srv.should_exit = True


def test_only_supported_media_is_uploaded(server, tmp_path):
    """A link to a text or SVG file stays a plain link instead of failing the whole ask with 415."""
    (tmp_path / "run.log").write_text("log", encoding="utf-8")
    (tmp_path / "d.svg").write_text("<svg/>", encoding="utf-8")
    (tmp_path / "p.png").write_bytes(bytes([0x89]) + b"PNG" + bytes([13, 10, 26, 10]) + b"0" * 20)
    out = cli.attach_local_media("[log](run.log) ![d](d.svg) ![p](p.png)", tmp_path)
    assert "(run.log)" in out and "(d.svg)" in out and "(/media/" in out


@pytest.mark.parametrize("layout", ["roaming", "local"])
def test_desktop_session_title_and_project(tmp_path, monkeypatch, layout):
    # The desktop app keeps sessions under %APPDATA%\Claude, or in newer versions %LOCALAPPDATA%\Claude-Data\<profile>
    roaming, local = tmp_path / "Roaming", tmp_path / "Local"
    data = roaming / "Claude" if layout == "roaming" else local / "Claude-Data" / "claude_abc"
    rec = data / "claude-code-sessions" / "acct" / "org" / "local_1234.json"
    rec.parent.mkdir(parents=True)
    rec.write_text(json.dumps({"title": "Backup migration", "cwd": r"C:\src\repo\.claude\worktrees\x",
                               "originCwd": r"C:\src\repo"}), encoding="utf-8")
    (roaming / "Claude").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", "local_1234")
    monkeypatch.delenv("AQUA_SESSION_NAME", raising=False)
    assert cli.session_name(None) == "Backup migration" and cli.project_folder(None) == r"C:\src\repo"


def test_desktop_session_on_linux(tmp_path, monkeypatch):
    # On Linux the desktop app keeps its data in $XDG_CONFIG_HOME/Claude (default ~/.config/Claude)
    rec = tmp_path / "xdg" / "Claude" / "claude-code-sessions" / "acct" / "org" / "local_77.json"
    rec.parent.mkdir(parents=True)
    rec.write_text(json.dumps({"title": "Aqua manager", "cwd": "/w/aqua", "originCwd": "/w/aqua"}), encoding="utf-8")
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", "local_77")
    monkeypatch.delenv("AQUA_SESSION_NAME", raising=False)
    assert cli.session_name(None) == "Aqua manager" and cli.project_folder(None) == "/w/aqua"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    (tmp_path / "xdg").rename(tmp_path / "home" / ".config")
    assert cli.session_name(None) == "Aqua manager"


def test_no_desktop_session_falls_back_to_the_current_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", "local_missing")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "4dd60669-77c7")
    monkeypatch.delenv("AQUA_SESSION_NAME", raising=False)
    monkeypatch.chdir(tmp_path)
    assert cli.session_name(None) == "session 4dd60669" and cli.project_folder(None) == str(tmp_path)


def test_newest_desktop_session_record_wins(tmp_path, monkeypatch):
    # A record left in the app's old data folder must not hide the live one
    old = tmp_path / "Roaming" / "Claude" / "claude-code-sessions" / "a" / "o" / "local_9.json"
    new = tmp_path / "Local" / "Claude-Data" / "p" / "claude-code-sessions" / "a" / "o" / "local_9.json"
    for f, title in ((old, "Before"), (new, "Now")):
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"title": title}), encoding="utf-8")
    os.utime(old, (1, 1))
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", "local_9")
    monkeypatch.delenv("AQUA_SESSION_NAME", raising=False)
    assert cli.session_name(None) == "Now"


def test_waiting_survives_a_server_restart(server, monkeypatch):
    """A 502 from the proxy while the server restarts is retried; it does not end the wait."""
    import io
    import urllib.error
    import urllib.request
    qid = post(server)
    httpx.post(f"{server}/api/questions/{qid}/answer", json={"answers": ["done"]})
    real, calls = urllib.request.urlopen, []

    def flaky(req, timeout=None):
        calls.append(req.full_url)
        if len(calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b""))
        return real(req, timeout=timeout)

    monkeypatch.setattr(urllib.request, "urlopen", flaky)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    assert cli.wait_for(qid, None)["status"] == "answered" and len(calls) == 2
    with pytest.raises(SystemExit):  # outside a wait, a 502 still ends the command with the server's message
        calls.clear()
        cli.request("GET", f"/api/questions/{qid}")


def test_the_ask_tool_names_follow_the_user_name(monkeypatch):
    monkeypatch.setenv("AQUA_CONFIG", "missing.json")
    for name, tools in (("", ["ask_user"]), ("User", ["ask_user"]), ("Ada Lovelace", ["ask_user", "ask_ada_lovelace"])):
        monkeypatch.setenv("AQUA_USER_NAME", name)
        assert cli.ask_tool_names() == tools
