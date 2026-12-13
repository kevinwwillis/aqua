import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).parents[1] / "src" / "aqua" / "static"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("name", ["core.js", "sound.js", "shell.js", "dictation.js", "dictation-worklet.js", "diff.js"])
def test_page_scripts_parse(name):
    r = subprocess.run(["node", "--check", str(STATIC / name)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_every_listed_sound_exists():
    sounds = json.loads((STATIC / "sounds" / "sounds.json").read_text(encoding="utf-8"))
    assert sounds, "no sounds listed"
    assert len({s["id"] for s in sounds}) == len(sounds)
    for s in sounds:
        assert s["group"] and s["name"]
        assert (STATIC / "sounds" / s["file"]).is_file(), s["file"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("path, leaf", [
    (r"C:\src\repo", "repo"),
    (r"C:\src\repo\.claude\worktrees\job-1", "repo"),
    (r"C:\src\repo\.CLAUDE\WORKTREES\job-1", "repo"),
    ("/srv/repo/.worktrees/job", "repo"),
    ("/srv/outer/.worktrees/job/inner", "inner"),  # a project nested under a worktree keeps its own name
    (r"C:\temp\x\4dd60669-77c7-4f0e-bc4b-06308db45a7d\scratchpad", "x"),
])
def test_project_label(path, leaf):
    src = (STATIC / "shell.js").read_text(encoding="utf-8")
    start = src.index("const WORKTREE")
    end = src.index("};", src.index("const projLeaf")) + 2
    r = subprocess.run(["node", "-e", src[start:end] + "\nprocess.stdout.write(projLeaf(process.argv[1]))", path],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout == leaf


def test_every_focus_call_keeps_the_scroll_position():
    """focus() scrolls a partly hidden control into view; a click must never move the page."""
    import re
    for name in ("core.js", "shell.js", "diff.js"):
        for n, line in enumerate((STATIC / name).read_text(encoding="utf-8").splitlines(), 1):
            for call in re.findall(r"\.focus\(([^)]*)\)", line):
                assert "preventScroll" in call or "KEEP" in call, f"{name}:{n} focus() without preventScroll"


def test_the_card_is_redrawn_in_one_piece():
    """Emptying the card first makes WebKit (Safari, the iPad) shorten the scroll area and jump the page."""
    source = (STATIC / "core.js").read_text(encoding="utf-8")
    assert "root.innerHTML" not in source
    assert "const swap = (html)" in source and "root.replaceChildren(t.content)" in source
    assert source.count("swap(") >= 2  # both ways the card is drawn go through it


def test_the_notification_sound_is_off_until_turned_on():
    source = (STATIC / "sound.js").read_text(encoding="utf-8")
    assert 'store.get("soundOn", false) === true' in source


def test_the_code_block_header_is_not_copied_with_the_code():
    css = (STATIC / "markdown.css").read_text(encoding="utf-8")
    assert ".cmd .cbh { user-select: none;" in css


# ---- diff blocks (diff.js + the self-hosted diff2html module) ------------------------------------------------------

DIFF_RUNNER = r"""
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";
const [diffJs, d2hJs, input] = process.argv.slice(2);
const dv = createRequire(import.meta.url)(diffJs);
const d2h = await import(pathToFileURL(d2hJs).href);
const text = JSON.parse(input);
const fs = dv.files(text, d2h);
const out = {
  normalized: dv.normalize(text),
  files: fs.map((f) => ({
    name: dv.fileName(f), added: f.addedLines, deleted: f.deletedLines,
    head: dv.headHTML(f, { split: false, wrap: true }),
    unified: dv.bodyHTML(d2h, f, { split: false, wrap: true }),
    split: dv.bodyHTML(d2h, f, { split: true, wrap: true }),
    nowrap: dv.bodyHTML(d2h, f, { split: false, wrap: false }),
  })),
};
process.stdout.write(JSON.stringify(out));
"""


def run_diff(tmp_path, text):
    runner = tmp_path / "runner.mjs"
    runner.write_text(DIFF_RUNNER, encoding="utf-8")
    r = subprocess.run(["node", str(runner), str(STATIC / "diff.js"), str(STATIC / "vendor" / "diff2html.esm.js"),
                        json.dumps(text)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

SINGLE = """diff --git a/docs/guide.md b/docs/guide.md
index 1111111..2222222 100644
--- a/docs/guide.md
+++ b/docs/guide.md
@@ -1,3 +1,3 @@
 # Guide
-Run the slow check before every release.
+Run the fast check before every release.
 The end.
"""

MULTI = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1,2 +1,3 @@
 import os
-x = 1
+x = 2
+y = 3
diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -4,2 +4,1 @@
 Intro.
-Old paragraph.
"""


@needs_node
def test_diff_single_file(tmp_path):
    out = run_diff(tmp_path, SINGLE)
    assert len(out["files"]) == 1
    f = out["files"][0]
    assert (f["name"], f["added"], f["deleted"]) == ("docs/guide.md", 1, 1)
    assert "+1" in f["head"] and "−1" in f["head"] and 'data-l="split"' in f["head"] and "data-w" in f["head"]
    # word-level highlight: only the changed word is marked inside the edited line
    assert "<del>slow</del>" in f["unified"] and "<ins>fast</ins>" in f["unified"]
    assert "d2h-dark-color-scheme" in f["unified"]
    assert "d2h-code-side-line" in f["split"] and "d2h-code-side-line" not in f["unified"]
    assert f["nowrap"] != f["unified"]


@needs_node
def test_diff_multi_file_draws_one_card_per_file(tmp_path):
    out = run_diff(tmp_path, MULTI)
    assert [(f["name"], f["added"], f["deleted"]) for f in out["files"]] == [("src/app.py", 2, 1), ("README.md", 0, 1)]
    # each card holds only its own file
    assert "y = 3" in out["files"][0]["unified"] and "Old paragraph" not in out["files"][0]["unified"]
    assert "Old paragraph" in out["files"][1]["unified"] and "y = 3" not in out["files"][1]["unified"]


@needs_node
def test_diff_headerless_snippet_gets_a_header(tmp_path):
    out = run_diff(tmp_path, "- Keep every answer short.\n+ Keep every answer short and plain.\n  Unchanged rule.\n")
    assert out["normalized"].startswith("--- a/diff\n+++ b/diff\n@@ -1,2 +1,2 @@\n")
    assert [(f["name"], f["added"], f["deleted"]) for f in out["files"]] == [("diff", 1, 1)]
    assert "<ins>" in out["files"][0]["unified"] and "Unchanged rule." in out["files"][0]["unified"]
    assert "d2h-code-side-line" in out["files"][0]["split"]


@needs_node
def test_diff_hunks_without_file_headers(tmp_path):
    out = run_diff(tmp_path, "@@ -3,2 +3,2 @@\n a\n-b\n+c\n")
    assert [(f["name"], f["added"], f["deleted"]) for f in out["files"]] == [("diff", 1, 1)]


@needs_node
def test_diff_hunk_removing_double_dash_or_adding_double_plus(tmp_path):
    del_dash = "diff --git a/run.sh b/run.sh\n--- a/run.sh\n+++ b/run.sh\n@@ -1,3 +1,2 @@\n cmd \\\n--- verbose \\\n   arg\n"
    out = run_diff(tmp_path, del_dash)
    assert [(f["name"], f["added"], f["deleted"]) for f in out["files"]] == [("run.sh", 0, 1)]
    add_plus = "diff --git a/a.c b/a.c\n--- a/a.c\n+++ b/a.c\n@@ -1,2 +1,3 @@\n int x = 0;\n+++ x;\n return x;\n"
    out2 = run_diff(tmp_path, add_plus)
    assert [(f["name"], f["added"], f["deleted"]) for f in out2["files"]] == [("a.c", 1, 0)]


@needs_node
def test_diff_leading_blank_line_before_hunkless_headers(tmp_path):
    out = run_diff(tmp_path, "\n--- a/notes.md\n+++ b/notes.md\n-old line\n+new line\n")
    assert [(f["name"], f["added"], f["deleted"]) for f in out["files"]] == [("notes.md", 1, 1)]


@needs_node
@pytest.mark.parametrize("text", ["This fence only holds prose.\nNothing here changed.\n", "", "--- a/x\n+++ b/x\n"])
def test_diff_without_changed_lines_stays_a_code_block(tmp_path, text):
    out = run_diff(tmp_path, text)
    assert out["files"] == []


@needs_node
def test_diff_content_is_escaped(tmp_path):
    import re
    out = run_diff(tmp_path, '--- a/<b>x</b>.html\n+++ b/<b>x</b>.html\n@@ -1 +1 @@\n'
                             '-<script>alert(1)</script>\n+<img src=x onerror=alert(1)>\n')
    f = out["files"][0]
    for html in (f["unified"], f["split"], f["nowrap"], f["head"]):
        assert not re.search(r"<\s*(script|img|b)\b", html, re.I), html
    assert "&lt;" in f["unified"] and "onerror" in f["unified"]  # shown as text
    assert "&lt;b&gt;x&lt;/b&gt;.html" in f["head"]


def test_diff_view_is_wired_in_and_lazy():
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    shell = (STATIC / "shell.js").read_text(encoding="utf-8")
    diff = (STATIC / "diff.js").read_text(encoding="utf-8")
    css = (STATIC / "diff.css").read_text(encoding="utf-8")
    assert page.index('href="vendor/diff2html.min.css"') < page.index('href="shell.css"') < page.index('href="diff.css"')
    assert page.index('src="diff.js"') < page.index('src="shell.js"')
    assert "diff2html.esm.js" not in page  # the module loads only for a card with a diff
    assert 'import("./vendor/diff2html.esm.js")' not in shell and "import(D2H)" in diff
    assert "if (!codes.length) return Promise.resolve();" in diff
    assert "isConnected" in diff
    # the changed-block marks are taken from the plain blocks, before the diffs are drawn
    show = shell[shell.index("function showCtx"):]
    assert show.index("blocks.map(blockKey)") < show.index("aquaDiff.mountDiffs")
    # every card opens Unified with Wrap on
    assert "const st = { split: false, wrap: true };" in diff
    assert ".dvh { user-select: none;" in css


@needs_node
def test_markdown_strikethrough_requires_double_tildes(tmp_path):
    runner = tmp_path / "md.mjs"
    runner.write_text(
        r"""
import fs from "node:fs";
import vm from "node:vm";
const [markedPath, corePath, casesJson] = process.argv.slice(2);
const ctx = {
  window: {},
  addEventListener() {},
  localStorage: { length: 0, getItem: () => null, setItem() {}, removeItem() {}, key: () => null },
  location: { hash: "" },
};
ctx.globalThis = ctx;
vm.runInNewContext(fs.readFileSync(markedPath, "utf8"), ctx);
vm.runInNewContext(fs.readFileSync(corePath, "utf8"), ctx);
const out = JSON.parse(casesJson).map(([text, opts]) => ctx.marked.parse(text, opts).trim());
process.stdout.write(JSON.stringify(out));
""",
        encoding="utf-8",
    )
    gfm = {"gfm": True, "breaks": False}
    cases = [
        ["Causing a ~100% cache miss (**845-950 ms** vs. **~106 ms** on repeats).", gfm],
        ["Takes ~5 min now vs ~20 min before, ~foo~ stays plain.", gfm],
        ["Use ~~old method~~ new method and ~~a~~.", gfm],
        ["~~**bold** and `code`~~ plus ~10 s and ~20 MB.", gfm],
        ["Takes ~10 s (~~not 50 s~~) and ~~around ~10 s~~.", gfm],
        ["a ~100%\n(~106 ms) and ~~a\nb~~", {"gfm": True, "breaks": True}],
        ["~~disabled~~", {"gfm": False, "breaks": False}],
        ["x ~~~foo~~~ y and \\~~esc~~ and ~foo~~bar~~", gfm],
    ]
    r = subprocess.run(
        ["node", str(runner), str(STATIC / "vendor" / "marked.min.js"), str(STATIC / "core.js"), json.dumps(cases)],
        capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert "<del>" not in out[0] and "<strong>~106 ms</strong>" in out[0] and "~100%" in out[0]
    assert "<del>" not in out[1] and "~5 min" in out[1] and "~20 min" in out[1] and "~foo~" in out[1]
    assert "<del>old method</del>" in out[2] and "<del>a</del>" in out[2]
    assert "<del><strong>bold</strong> and <code>code</code></del>" in out[3] and "~10 s and ~20 MB" in out[3]
    assert "<del>not 50 s</del>" in out[4] and "<del>around ~10 s</del>" in out[4] and "Takes ~10 s" in out[4]
    assert "<del>a<br>b</del>" in out[5] and "~100%<br>(~106 ms)" in out[5]
    assert "<del>" not in out[6] and "~~disabled~~" in out[6]
    assert "~~~foo~~~" in out[7] and "<del>bar</del>" in out[7] and "~foo<del>bar</del>" in out[7]
