// Diff blocks in the context. A ```diff or ```patch fence is drawn as a real diff by diff2html: one card per file,
// each with its name, a +N −M count, Split | Unified and Wrap. Every card opens Unified with Wrap on, at any width.
// The diff2html module is fetched only when a context actually holds such a block. Anything that does not parse as a
// diff (prose in a diff fence, an empty parse, a render error) stays the plain code block it already is.
(function (g) {
  const D2H = "./vendor/diff2html.esm.js";
  const SEL = ".codeblock > pre > code.language-diff, .codeblock > pre > code.language-patch";
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const HUNK = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/;
  const isHeader = (l) => /^(--- |\+\+\+ )/.test(l);
  const isChange = (l) => /^[+-]/.test(l) && !isHeader(l);

  // Within @@ hunks, removing a "-- ..." line produces "--- ..." and adding "++ ..." produces "+++ ...", so
  // hunk lines are counted against the hunk header rather than excluded by isHeader.
  function hasHunkChange(lines) {
    let o = 0, n = 0;
    for (const l of lines) {
      const m = HUNK.exec(l);
      if (m) { o = m[2] === undefined ? 1 : +m[2]; n = m[4] === undefined ? 1 : +m[4]; continue; }
      if (o <= 0 && n <= 0) continue;
      if (l.startsWith("\\")) continue;
      if (l.startsWith("-")) { o--; return true; }
      if (l.startsWith("+")) { n--; return true; }
      o--; n--;
    }
    return false;
  }

  // The fence's text as a unified diff diff2html can parse, or null when it holds no changed line at all.
  //  - a real unified diff (diff --git, or ---/+++ file headers before @@ hunks) is kept as it is;
  //  - @@ hunks without file headers get "--- a/diff" / "+++ b/diff" in front;
  //  - a bare snippet of "-old" / "+new" lines (optionally under ---/+++ headers) gets one hunk header counted from its
  //    lines; a line with no diff prefix is taken as unchanged context.
  function normalize(text) {
    const lines = String(text ?? "").replace(/\r\n?/g, "\n").replace(/^\n+|\n+$/g, "").split("\n");
    const hasHunk = lines.some((l) => HUNK.test(l));
    if (hasHunk ? !hasHunkChange(lines) : !lines.some(isChange)) return null;
    if (lines.some((l) => l.startsWith("diff --git "))) return lines.join("\n") + "\n";
    if (hasHunk) {
      const first = lines.findIndex((l) => HUNK.test(l));
      const head = lines.slice(0, first);
      if (head.some((l) => l.startsWith("--- ")) && head.some((l) => l.startsWith("+++ "))) return lines.join("\n") + "\n";
      return ["--- a/diff", "+++ b/diff", ...lines.slice(first)].join("\n") + "\n";
    }
    let oldName = "a/diff", newName = "b/diff", body = lines;
    if (/^--- \S/.test(lines[0] || "") && /^\+\+\+ \S/.test(lines[1] || "")) {
      oldName = lines[0].slice(4).trim(); newName = lines[1].slice(4).trim(); body = lines.slice(2);
    }
    let o = 0, n = 0;
    const out = body.map((l) => {
      if (l.startsWith("\\")) return l;
      if (l.startsWith("-")) { o++; return l; }
      if (l.startsWith("+")) { n++; return l; }
      o++; n++;
      return l.startsWith(" ") ? l : " " + l;
    });
    return [`--- ${oldName}`, `+++ ${newName}`, `@@ -1,${o} +1,${n} @@`, ...out].join("\n") + "\n";
  }

  // The parsed files to draw, or [] when nothing in the fence is a change (the block then stays plain code).
  function files(text, d2h) {
    const norm = normalize(text);
    if (!norm) return [];
    const fs = d2h.parse(norm, {}) || [];
    return fs.some((f) => (f.blocks || []).some((b) => b.lines && b.lines.length)) ? fs : [];
  }

  function fileName(f) {
    const real = (s) => (s && s !== "/dev/null" ? s : "");
    const o = real(f.oldName), n = real(f.newName);
    return o && n && o !== n ? `${o} → ${n}` : n || o || "diff";
  }

  const options = (st) => ({ outputFormat: st.split ? "side-by-side" : "line-by-line", drawFileList: false,
    matching: "lines", diffStyle: "word", colorScheme: "dark", wrapLines: st.wrap });
  // diff2html escapes every line of the diff itself; its output is the only HTML this adds to the page
  const bodyHTML = (d2h, file, st) => d2h.html([file], options(st));

  function headHTML(f, st) {
    const name = esc(fileName(f));
    return `<div class="dvh"><span class="fn" title="${name}">${name}</span>
    <span class="dstat"><span class="a">+${f.addedLines | 0}</span><span class="d">−${f.deletedLines | 0}</span></span><span class="grow"></span>
    <span class="seg" role="group" aria-label="Layout"><button type="button" data-l="split" aria-pressed="${st.split}">Split</button><button type="button" data-l="unified" aria-pressed="${!st.split}">Unified</button></span>
    <button type="button" class="tg" data-w aria-pressed="${st.wrap}" title="Wrap long lines">Wrap</button></div>`;
  }

  // the box that scrolls the page around this element (the card's scroll area, else the document)
  function scroller(el) {
    for (let p = el.parentElement; p; p = p.parentElement) {
      const o = getComputedStyle(p).overflowY;
      if ((o === "auto" || o === "scroll") && p.scrollHeight > p.clientHeight) return p;
    }
    return document.scrollingElement;
  }

  // One file's card. Throws (before anything is on the page) when diff2html cannot draw it.
  function card(f, d2h) {
    const st = { split: false, wrap: true };
    const dv = document.createElement("div");
    dv.className = "dv";
    dv.innerHTML = headHTML(f, st) + `<div class="dvb"></div>`;
    const body = dv.querySelector(".dvb");
    const draw = () => {
      const t = document.createElement("template");
      t.innerHTML = bodyHTML(d2h, f, st);
      // a toggle keeps the card's header where it was on screen, however much taller or shorter the diff gets
      const sc = dv.isConnected ? scroller(dv) : null, top = sc ? dv.getBoundingClientRect().top : 0;
      if (sc) body.style.minHeight = body.offsetHeight + "px";
      body.replaceChildren(t.content);
      if (sc) { body.style.minHeight = ""; sc.scrollTop += dv.getBoundingClientRect().top - top; }
      dv.querySelectorAll("[data-l]").forEach((b) => b.setAttribute("aria-pressed", String((b.dataset.l === "split") === st.split)));
      dv.querySelector("[data-w]").setAttribute("aria-pressed", String(st.wrap));
      if (dv.isConnected) dv.dispatchEvent(new CustomEvent("aqua:diff-layout", { bubbles: true }));
    };
    dv.querySelector(".dvh").addEventListener("click", (e) => {
      const b = e.target.closest("button"); if (!b) return;
      const was = { ...st };
      if (b.dataset.l) { if ((b.dataset.l === "split") === st.split) return; st.split = b.dataset.l === "split"; }
      else if (b.hasAttribute("data-w")) st.wrap = !st.wrap;
      else return;
      try { draw(); } catch (err) { Object.assign(st, was); console.error("diff view", err); }
    });
    draw();
    return dv;
  }

  function mountOne(code, d2h) {
    const cb = code.closest(".codeblock");
    if (!cb || !cb.isConnected) return; // the user moved on to another question while diff2html was loading
    let set;
    try {
      const fs = files(code.textContent, d2h);
      if (!fs.length) return;
      set = document.createElement("div");
      set.className = "dvs";
      for (const f of fs) set.append(card(f, d2h));
    } catch (err) { console.error("diff view", err); return; }
    if (cb.classList.contains("chg")) set.classList.add("chg"); // keep the "changed since you last looked" mark
    cb.replaceWith(set);
    set.dispatchEvent(new CustomEvent("aqua:diff-layout", { bubbles: true }));
  }

  let lib = null;
  // Draws every diff fence under root. Resolves once they are drawn (or left plain); fetches nothing when there is none.
  function mountDiffs(root) {
    const codes = root ? [...root.querySelectorAll(SEL)] : [];
    if (!codes.length) return Promise.resolve();
    lib = lib || import(D2H);
    return lib.then((d2h) => codes.forEach((c) => mountOne(c, d2h)),
      (err) => { lib = null; console.error("diff view: diff2html did not load", err); });
  }

  const api = { normalize, files, fileName, bodyHTML, headHTML, mountDiffs };
  if (typeof module === "object" && module.exports) module.exports = api;
  else g.aquaDiff = api;
})(typeof window !== "undefined" ? window : globalThis);
