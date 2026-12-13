// Shared app logic: data, markdown, list state, the question card.
// "live:" marks behavior added for the live server.
let ITEMS = []; // live: loaded from the server by shell.js
const state = { answered: new Map(), filter: "waiting", q: "" };
const shownVersion = new Map(); // question id -> version of its context on screen; sent with the answer

// the Claude desktop app's bold "Check" glyph, drawn as a stroke so it scales with the box
const TICK = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 8.5l3 3 6-7" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
function esc(s) { return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]); }
// GFM treats single tildes (~...~) as strikethrough, which crosses out prose between two approximate numbers
// ("~100% ... ~106 ms"). Restrict strikethrough to double tildes (~~...~~) while keeping every other GFM feature.
if (typeof marked !== "undefined") {
  const DOUBLE_DEL = /^(~~)(?=[^\s~])([\s\S]*?[^\s~])\1(?=[^~]|$)/;
  marked.use({
    tokenizer: {
      del(src) {
        if (!this.options.gfm || this.options.pedantic) return;
        const m = DOUBLE_DEL.exec(src);
        if (m) return { type: "del", raw: m[0], text: m[2], tokens: this.lexer.inlineTokens(m[2]) };
      },
    },
  });
}
// breaks: a single newline is a line break (question and option text). The context passes false, as common Markdown renderers do:
// agents wrap their markdown files at ~120 characters, and forced breaks kept paragraphs in a narrow column.
function md(text, breaks = true) {
  const html = DOMPurify.sanitize(marked.parse(text || "", { gfm: true, breaks }));
  const div = document.createElement("div");
  div.innerHTML = html;
  div.querySelectorAll("a").forEach((a) => { a.target = "_blank"; a.rel = "noopener"; });
  return div.innerHTML;
}
// live: escaped, because labels come from agents
function plain(text) { return esc((text || "").replace(/[*_`#>\[\]]/g, "").replace(/\(https?:[^)]*\)/g, "").replace(/\s+/g, " ").trim()); }
function ago(ts) {
  const m = Math.max(1, Math.round((Date.now() - Date.parse(ts)) / 60000));
  if (m < 60) return m + "m";
  const h = Math.floor(m / 60);
  if (h < 48) return h + "h " + (m % 60) + "m";
  return Math.floor(h / 24) + "d";
}
function leaf(p) { return p.split(/[\\/]/).pop(); }
// iPad layout: the Waiting list leaves out questions the user set aside; they have their own list
function visible() {
  return ITEMS.filter((it) => !state.answered.has(it.id) && !it.set_aside_at).sort((a, b) => Date.parse(a.ts) - Date.parse(b.ts));
}
function asideList() {
  return ITEMS.filter((it) => !state.answered.has(it.id) && it.set_aside_at).sort((a, b) => Date.parse(a.ts) - Date.parse(b.ts));
}
// The question below this one in its list; the one above when it was the last (answering must not
// jump back to the top, past the questions kept for later).
function nextAfter(id) {
  const it = ITEMS.find((x) => x.id === id), list = it && it.set_aside_at ? asideList() : visible();
  const i = list.findIndex((x) => x.id === id);
  if (i < 0) return (visible()[0] || {}).id;
  return (list[i + 1] || list[i - 1] || visible().find((x) => x.id !== id) || {}).id;
}
// live: "#gone:<id>" shows a question that left the inbox while it held unsent text (see orphans())
function selectedId() {
  const h = decodeURIComponent(location.hash.slice(1));
  if (h.startsWith("gone:") && draftText(h.slice(5))) return h;
  return [...visible(), ...asideList()].some((it) => it.id === h) ? h : (visible()[0] || {}).id;
}
function select(id) { location.hash = id || ""; }
function toast(msg) {
  let t = document.getElementById("toast");
  if (!t) { t = document.createElement("div"); t.id = "toast"; document.body.append(t); }
  t.textContent = msg; t.classList.add("show"); clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("show"), 2200);
}
// live: unsent answers survive switching questions and reloads
function loadDraft(id) { try { return JSON.parse(localStorage.getItem("aqua.draft." + id) || "null"); } catch { return null; } }
function saveDraft(id, d) { try { localStorage.setItem("aqua.draft." + id, JSON.stringify(d)); } catch {} }
function clearDraft(id) { try { localStorage.removeItem("aqua.draft." + id); } catch {} }
function draftText(id) {
  const d = loadDraft(id); if (!d) return "";
  const parts = Object.values(d.sel || {}).flatMap((x) => [...(x.labels || []), ...(x.other && x.otherText ? [x.otherText] : []),
    ...Object.entries(x.verdicts || {}).map(([item, v]) => `${item}: ${v}`),
    ...Object.entries(x.notes || {}).filter(([, n]) => n.trim()).map(([item, n]) => `${item} (note): ${n}`),
    ...(x.order ? [`Order: ${x.order.join(" > ")}`] : [])]);
  if (d.note) parts.push("Note: " + d.note);
  return parts.join("\n").trim();
}
// Questions that left the inbox (withdrawn, or answered elsewhere) while the user had unsent text in them. Their drafts
// are kept until the user sends or discards them; they stay in the list so the text is never lost.
function orphans() {
  return draftKeys().filter((id) => !ITEMS.some((i) => i.id === id) && draftText(id))
    .map((id) => ({ id, ...((loadDraft(id) || {}).meta || {}) }));
}
function draftKeys() { const out = []; try { for (let i = 0; i < localStorage.length; i++) { const k = localStorage.key(i); if (k.startsWith("aqua.draft.")) out.push(k.slice(11)); } } catch {} return out; }
// live: posts the answer; on failure the card keeps everything the user entered and says why.
async function sendAnswer(it, result, onDone) {
  const next = nextAfter(it.id);
  result = { ...result, context_version: shownVersion.get(it.id) ?? it.context_version ?? 1 };
  const r = await fetch(`api/questions/${it.id}/answer`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(result) })
    .catch(() => null);
  if (!r || !r.ok) {
    const why = r ? (r.status === 409 ? "it was already answered or the agent withdrew it" : `server said ${r.status}`) : "the server could not be reached";
    toast(`Not sent: ${why}.`);
    if (r && r.status === 409) { state.answered.set(it.id, true); onDone(draftText(it.id) ? "gone:" + it.id : next); }
    return false;
  }
  state.answered.set(it.id, result);
  clearDraft(it.id);
  toast(`Sent to ${it.sessionName}.`);
  onDone(next);
  return true;
}
// j/k between rows
addEventListener("keydown", (e) => {
  if (e.target.closest("input,textarea,select,[contenteditable]") || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key !== "j" && e.key !== "k") return;
  // within the list the shown question is in (Waiting or Set aside)
  const sid = selectedId(), cur = ITEMS.find((it) => it.id === sid);
  const v = cur && cur.set_aside_at ? asideList() : visible(), i = v.findIndex((it) => it.id === sid);
  const n = v[i + (e.key === "j" ? 1 : -1)];
  if (n) select(n.id);
});

// ---- question card ----
// A click in the card redraws it, and the focus is then put back on the new copy of what had it. That focus must not
// scroll: focus() otherwise scrolls a control that is partly off screen (or a box that just opened below it) into
// view, so the page jumped under the finger. The page moves only when the user scrolls it.
const KEEP = { preventScroll: true };
// mode "step": one question at a time with Back/Skip/Next/Send.
// mode "all": every question shown at once, one Send at the end.
function questionCard(it, { mode = "step", big = false, onSent }) {
  const root = document.createElement("div");
  root.className = "qc" + (big ? " big" : "");
  const qs = it.questions;
  qs.forEach((q, i) => (q._id = q._id || "q" + i));
  // live: start from the saved draft, if any
  const d0 = loadDraft(it.id) || {};
  const sel = d0.sel || {}; // id -> {labels:[], other:false, otherText:""}
  let idx = Math.min(Math.max(d0.idx || 0, 0), qs.length - 1), note = d0.note || "", collapsed = !!d0.collapsed;
  // the note is folded away behind the header's ✎; a draft that has one starts with it open
  let noteOpen = !!note.trim();
  const save = () => saveDraft(it.id, { sel, idx, note, collapsed, meta: { title: it.title, sessionName: it.sessionName, project: it.project } });
  // live: every text box carries a dictation button (dictation.js); its key names the box across redraws
  const dk = (k) => it.id + "|" + k;
  const kindOf = (q) => q.kind || "choice";
  // per question: labels/other/otherText (choice), verdicts/notes/open by item (verdict), order (rank)
  // dictionaries keyed by item label have no prototype, so labels such as "__proto__" or "constructor" are ordinary keys
  const dict = (o) => Object.assign(Object.create(null), o || {});
  const stOf = (q) => {
    const s = (sel[q._id] = Object.assign({ labels: [], other: false, otherText: "", order: null }, sel[q._id] || {}));
    for (const k of ["verdicts", "notes", "open"]) if (!s[k] || Object.getPrototypeOf(s[k]) !== null) s[k] = dict(s[k]);
    return s;
  };
  const recsOf = (q) => (Array.isArray(q.recommended) ? q.recommended : []);
  const answerOf = (q) => {
    const s = sel[q._id];
    // a rank starts in the agent's order, so it has an answer unless skipped
    if (kindOf(q) === "rank") return s && s.skipped ? [] : (s && s.order) || q.items;
    if (!s) return [];
    if (kindOf(q) === "verdict") {
      const { verdicts: v, notes: n } = stOf(q); // a draft loaded from storage may not have been drawn yet
      return q.items.some((i) => v[i] || (n[i] || "").trim()) ? q.items.map((i) => ({ item: i, verdict: v[i] || null, note: (n[i] || "").trim() })) : [];
    }
    return [...s.labels, ...(s.other && s.otherText.trim() ? [s.otherText.trim()] : [])];
  };
  // live: picking an option, unticking Other or skipping ends a dictation into that question's boxes first and drops
  // its later words, so they cannot tick Other again or answer a skipped question; words already in stay, like typing
  const endDictation = (q, all) => Dictation.discard((k) => k === dk(`other:${q._id}`) || (all && k.startsWith(dk(`vn:${q._id}:`))));
  const choose = (q, label) => {
    if (!q.multiSelect) endDictation(q);
    const s = (sel[q._id] = sel[q._id] || { labels: [], other: false, otherText: "" });
    if (q.multiSelect) s.labels = s.labels.includes(label) ? s.labels.filter((l) => l !== label) : [...s.labels, label];
    // the typed Other text is kept (not sent) when a listed option is picked, so reopening Other brings it back
    else { s.labels = [label]; s.other = false; if (mode === "step" && idx < qs.length - 1) idx++; }
    draw();
  };
  // a single choice has one answer: touching the Other box (click, tap, microphone) makes Other the pick without a redraw,
  // which would take the focus out of the box; the box keeps its text. A multi-select ticks Other only when it has text.
  const pickOther = (q) => {
    if (!q || q.multiSelect || kindOf(q) !== "choice") return;
    const s = (sel[q._id] = sel[q._id] || { labels: [], other: false, otherText: "" });
    if (s.other && !s.labels.length) return;
    s.other = true; s.labels = []; save();
    root.querySelectorAll(`.opt[data-q="${q._id}"]`).forEach((r) => r.classList.toggle("on", r.hasAttribute("data-other-row")));
    root.querySelector(".go")?.toggleAttribute("disabled", !(mode === "step" ? answerOf(qs[idx]).length : qs.some((x) => answerOf(x).length)));
  };
  // on a multi-select question the Other box toggles like the others; on a single choice it is picked
  const other = (q) => {
    const s = (sel[q._id] = sel[q._id] || { labels: [], other: false, otherText: "" });
    if (q.multiSelect && s.other) { endDictation(q); s.other = false; draw(); return root.querySelector(`[data-other-row][data-q="${q._id}"] .otherbtn`)?.focus(KEEP); }
    s.other = true; if (!q.multiSelect) s.labels = []; draw(); requestAnimationFrame(() => root.querySelector(`[data-other="${q._id}"]`)?.focus(KEEP));
  };
  const send = (cancelled) => {
    // live: a dictation in this card ends first, so its last words are in the answer
    if (Dictation.activeIn(root)) { Dictation.finishIn(root).then(() => send(cancelled)); return; }
    // live: one entry per question, in order (null = skipped)
    const answers = cancelled ? [] : qs.map((q) => { const a = answerOf(q); return a.length ? (q.multiSelect || kindOf(q) !== "choice" ? a : a[0]) : null; });
    // live: one send at a time; the buttons stay disabled until the server replies
    if (root.dataset.busy) return;
    root.dataset.busy = "1"; root.querySelectorAll(".go, .x, .skip, .back, .tog, .notet").forEach((b) => (b.disabled = true));
    // live: no typing while the answer is on its way, so nothing typed after Send can be dropped (review 2026-10-20)
    root.querySelectorAll("textarea").forEach((t) => (t.readOnly = true));
    sendAnswer(it, { answers, note: note.trim(), cancelled: !!cancelled }, onSent).then((ok) => { if (ok) root.dataset.sent = "1"; }).finally(() => {
      delete root.dataset.busy; if (root.isConnected) draw();
    });
  };
  // verdict per item (picked mockup, Option 1): the agent's verdicts as a button pair on each row, a pencil for a note
  // above the items (picked mockup, Option A): "Set all to" on the left, "Use recommendations" on the right
  const bulkBar = (q) => {
    const all = kindOf(q) === "verdict" ? `<span class="bl">Set all to</span><span class="seg all">${q.options.map((o) => `<button type="button" data-all="${esc(o.label)}">${plain(o.label)}</button>`).join("")}</span>` : "";
    const rec = recsOf(q).length ? `<button type="button" class="b sm" data-userec>Use recommendations</button>` : "";
    return all || rec ? `<div class="bar" data-bar="${q._id}">${all}<span class="sp"></span>${rec}</div>` : "";
  };
  const verdictHtml = (q) => {
    const s = stOf(q), n = q.options.length, recs = recsOf(q);
    return `${bulkBar(q)}<div class="opts" data-q="${q._id}">${q.items.map((it, i) => {
      const v = s.verdicts[it], note = s.notes[it] || "";
      // a recommended button carries a dot and an outline until it is chosen
      return `<div class="vrow"><div class="vline"><span class="lab vl">${esc(it)}</span>
        <span class="seg">${q.options.map((o, k) => `<button type="button" class="${v === o.label ? "on " + (k === 0 ? "y" : k === n - 1 ? "n" : "m") : ""}${recs[i] === o.label ? " rec" : ""}" data-vi="${i}" data-vc="${esc(o.label)}"${recs[i] === o.label ? ' title="Recommended"' : ""}>${plain(o.label)}</button>`).join("")}</span>
        <button type="button" class="ic vpen${note.trim() ? " has" : ""}" data-vp="${i}" title="Note on this item">✎</button></div>
        ${s.open[it] ?? !!note.trim() ? Dictation.box(dk(`vn:${q._id}:${i}`), `<textarea rows="1" class="vn" data-vn="${i}" placeholder="Note on this item">${esc(note)}</textarea>`) : ""}</div>`;
    }).join("")}</div>`;
  };
  // ranking (picked mockup, Option 1): drag a row by its grip, or move it with the arrows
  const rankHtml = (q) => {
    const order = stOf(q).order || q.items;
    return `${bulkBar(q)}<div class="opts rk" data-q="${q._id}">${order.map((it, i) => `<div class="opt rrow">
      <span class="grip" data-grip="${i}" title="Drag to move">⠿</span><span class="pos">${i + 1}</span><span class="lab rl">${esc(it)}</span>
      <button type="button" class="ic" data-up="${i}" ${i ? "" : "disabled"} title="Move up">↑</button><button type="button" class="ic" data-dn="${i}" ${i < order.length - 1 ? "" : "disabled"} title="Move down">↓</button></div>`).join("")}</div>`;
  };
  const kindHint = (q) => kindOf(q) === "verdict" ? `<span class="mut">${Object.keys(stOf(q).verdicts).length} of ${q.items.length} decided</span>`
    : kindOf(q) === "rank" ? `<span class="mut">Drag ⠿ or use ↑ ↓</span>` : q.multiSelect ? `<span class="mut">Select one or more</span>` : "";
  const optionsHtml = (q) => {
    if (kindOf(q) === "verdict") return verdictHtml(q);
    if (kindOf(q) === "rank") return rankHtml(q);
    const s = sel[q._id];
    // multi-select rows lead with a square tick box, copied from the Claude desktop app's question card
    const box = (on) => q.multiSelect ? `<span class="cbs" aria-hidden="true"><span class="cb${on ? " on" : ""}">${on ? TICK : ""}</span></span>` : "";
    return `<div class="opts">${(q.options || []).map((o, i) => `
      <div class="opt${s && s.labels.includes(o.label) ? " on" : ""}" data-q="${q._id}" data-l="${i}">
        ${box(s && s.labels.includes(o.label))}<span class="ol"><button type="button" class="lab"${q.multiSelect ? ` aria-pressed="${!!(s && s.labels.includes(o.label))}"` : ""}>${plain(o.label)}</button>${o.description ? `<span class="od md">${md(o.description)}</span>` : ""}</span>
        <span class="kc">${i + 1}</span></div>`).join("")}
      <div class="opt other${s && s.other ? " on" : ""}" data-q="${q._id}" data-other-row>
        <button type="button" class="lab otherbtn"${q.multiSelect ? ` aria-pressed="${!!(s && s.other)}"` : ""}>${box(s && s.other)}<span class="otl">Other</span><span class="kc">${(q.options || []).length + 1}</span></button>
        ${Dictation.box(dk(`other:${q._id}`), `<textarea rows="1" data-other="${q._id}" placeholder="Type your own answer here">${s ? esc(s.otherText || "") : ""}</textarea>`)}
      </div></div>`;
  };
  function draw() {
    if (!root.dataset.sent) save();
    const q = qs[idx];
    const header = `<div class="qh">${qs.length > 1 && mode === "step" ? `<span class="badge">${idx + 1}/${qs.length}</span>` : ""}
      <span class="ql">${collapsed ? plain(q.question) : mode === "step" ? plain(q.header || "Question") : qs.length + (qs.length > 1 ? " questions" : " question")}</span>
      ${mode === "step" ? kindHint(q) : ""}
      <span class="sp"></span>${collapsed ? "" : `<button class="ic notet${noteOpen || note.trim() ? " on" : ""}" title="${noteOpen ? "Hide note" : "Add a note"}">✎</button>`}<button class="ic tog" title="View question options">${collapsed ? "›" : "⌄"}</button><button class="ic x" title="Dismiss">✕</button></div>`;
    const body = collapsed ? "" : mode === "step"
      ? `<div class="qb"><div class="qq md">${md(q.question)}</div>${optionsHtml(q)}`
      : `<div class="qb">${qs.map((q, i) => `<section class="qsec"><div class="qhd">${qs.length > 1 ? `<span class="badge">${i + 1}</span>` : ""}<b>${plain(q.header || "")}</b>${kindHint(q)}</div><div class="qq md">${md(q.question)}</div>${optionsHtml(q)}</section>`).join("")}`;
    const last = mode !== "step" || idx === qs.length - 1;
    const ready = mode === "step" ? answerOf(q).length > 0 : qs.some((x) => answerOf(x).length);
    // The card is swapped in one piece, never emptied first: WebKit (Safari, the iPad) shortens the scroll area while the
    // card is empty, and the page jumps to the new, shorter end (it does not come back when the card is filled again).
    // A picture has no height until it loads, which shortens the card the same way for a moment, so each picture that
    // was already on screen is drawn again with its shape (width and height as it is drawn, so a vector picture with only
    // a viewBox keeps its shape too) set up front.
    const swap = (html) => {
      const t = document.createElement("template"); t.innerHTML = html;
      const seen = new Map();
      root.querySelectorAll("img").forEach((i) => { if (i.naturalWidth && i.offsetWidth && i.offsetHeight) seen.set(i.getAttribute("src"), [i.offsetWidth, i.offsetHeight]); }); // layout size: unaffected by the text-size zoom
      t.content.querySelectorAll("img").forEach((i) => {
        const was = seen.get(i.getAttribute("src"));
        if (was && !i.hasAttribute("width") && !i.hasAttribute("height")) { i.setAttribute("width", was[0]); i.setAttribute("height", was[1]); }
      });
      root.replaceChildren(t.content);
    };
    if (collapsed) return swap(header);
    const noteRow = noteOpen ? `<div class="noter">${Dictation.box(dk("note"), `<textarea rows="1" class="note" placeholder="Note — sent with your answers, even if you skip">${esc(note)}</textarea>`)}</div>` : "";
    const acts = `<div class="acts">${mode === "step" && idx > 0 ? `<button class="b back">Back</button>` : ""}<span class="sp"></span>
        ${mode === "step" ? `<button class="b skip">Skip</button>` : ""}</div>`;
    // Send / Next is a strip down the card's whole right edge, so a thumb finds it without reaching the bottom
    const strip = `<button class="go strip" ${ready ? "" : "disabled"}><span class="sk"><span class="sl">${last ? "Send" : "Next"} <i>${last ? "↵" : "→"}</i></span></span></button>`;
    swap(`<div class="cg"><div class="cl">${header}${body}</div>${noteRow}${acts}</div>${strip}</div>`);
  }
  root.addEventListener("click", (e) => {
    // while an answer is on its way nothing in the card redraws, so nothing typed now can miss the send (review 2026-10-21)
    if (root.dataset.busy) return;
    const t = e.target;
    if (t.closest(".tog")) { collapsed = !collapsed; return draw(); }
    if (t.closest(".notet")) { noteOpen = !noteOpen; draw(); if (noteOpen) requestAnimationFrame(() => root.querySelector(".note")?.focus(KEEP)); return; }
    if (t.closest(".x")) return send(true);
    if (t.closest(".back")) { idx--; return draw(); }
    // a skipped rank is marked, so it sends null rather than the agent's own order
    if (t.closest(".skip")) { if (qs[idx]) { endDictation(qs[idx], true); delete sel[qs[idx]._id]; if (kindOf(qs[idx]) === "rank") sel[qs[idx]._id] = { skipped: true }; } if (idx < qs.length - 1) { idx++; return draw(); } return send(false); }
    if (t.closest(".go")) { if (mode === "step" && idx < qs.length - 1) { idx++; return draw(); } return send(false); }
    if (t.closest("textarea") || t.closest(".dx")) {
      // touching the Other box anywhere (text or microphone) picks Other on a single choice, so an earlier pick lets go
      const orow = t.closest("[data-other-row]");
      if (orow) pickOther(qs.find((x) => x._id === orow.dataset.q));
      return;
    }
    if (t.closest("a")) return;
    const bar = t.closest("[data-bar]");
    if (bar) {
      // both only fill the draft, keep every note, and undo a skip; Send still submits
      const q = qs.find((x) => x._id === bar.dataset.bar), s = stOf(q), all = t.closest("[data-all]");
      if (all) q.items.forEach((it) => (s.verdicts[it] = all.dataset.all));
      else if (t.closest("[data-userec]")) {
        const recs = recsOf(q);
        if (kindOf(q) === "rank") s.order = recs.slice();
        else q.items.forEach((it, i) => { if (recs[i]) s.verdicts[it] = recs[i]; });
      } else return;
      delete s.skipped; draw();
      return root.querySelector(`[data-bar="${q._id}"] ${all ? `[data-all="${CSS.escape(all.dataset.all)}"]` : "[data-userec]"}`)?.focus(KEEP);
    }
    const kq = qs.find((x) => x._id === t.closest(".opts[data-q]")?.dataset.q);
    if (kq && kindOf(kq) !== "choice") {
      const s = stOf(kq), b = (k) => t.closest(`[data-${k}]`)?.dataset;
      let x;
      const box = `.opts[data-q="${kq._id}"]`;
      let refocus; // the button to put the focus back on after the redraw, so a keyboard user keeps their place
      delete s.skipped;
      if ((x = b("vc"))) { const it = kq.items[+x.vi]; s.verdicts[it] === x.vc ? delete s.verdicts[it] : (s.verdicts[it] = x.vc); refocus = `${box} [data-vi="${x.vi}"][data-vc="${CSS.escape(x.vc)}"]`; }
      else if ((x = b("vp"))) {
        const it = kq.items[+x.vp]; s.open[it] = !(s.open[it] ?? !!(s.notes[it] || "").trim()); draw();
        return (root.querySelector(`${box} [data-vn="${x.vp}"]`) || root.querySelector(`${box} [data-vp="${x.vp}"]`))?.focus(KEEP);
      }
      else if ((x = b("up")) || (x = b("dn"))) {
        const o = (s.order = (s.order || kq.items).slice()), i = +(x.up ?? x.dn), j = x.up != null ? i - 1 : i + 1;
        [o[i], o[j]] = [o[j], o[i]];
        refocus = `${box} [data-${x.up != null ? "up" : "dn"}="${j}"]`;
      } else return;
      draw();
      const f = refocus && root.querySelector(refocus);
      return (f && !f.disabled ? f : root.querySelector(`${box} button:not([disabled])`))?.focus(KEEP);
    }
    const row = t.closest(".opt");
    if (!row) return;
    const q = qs.find((x) => x._id === row.dataset.q);
    if (row.hasAttribute("data-other-row")) return other(q);
    choose(q, q.options[+row.dataset.l].label);
    // a tick redraws the card; keep focus on the same option so a keyboard user keeps their place
    if (q.multiSelect) root.querySelector(`.opt[data-q="${q._id}"][data-l="${row.dataset.l}"] .lab`)?.focus(KEEP);
  });
  // live: dictation writes here when its box has been drawn away (the note folded, another question shown)
  root._dxStore = {
    get(key) {
      const [k, id, i] = key.slice(it.id.length + 1).split(":"), q = qs.find((x) => x._id === id);
      if (k === "note") return note;
      if (!q) return "";
      return k === "vn" ? stOf(q).notes[q.items[+i]] || "" : (sel[id] && sel[id].otherText) || "";
    },
    set(key, v) {
      const [k, id, i] = key.slice(it.id.length + 1).split(":"), q = qs.find((x) => x._id === id);
      // a question without state was skipped: its words are not written (they would answer it)
      if (k === "note") note = v;
      else if (!q || !sel[id]) return;
      else if (k === "vn") stOf(q).notes[q.items[+i]] = v;
      else { const s = (sel[id] = sel[id] || { labels: [], other: true, otherText: "" }); s.otherText = v; s.other = q.multiSelect ? !!v.trim() : true; if (!q.multiSelect) s.labels = []; }
      save();
    },
  };
  root.addEventListener("input", (e) => {
    if (e.target.matches(".note")) { note = e.target.value; save(); return; }
    if (e.target.matches(".vn")) {
      const q = qs.find((x) => x._id === e.target.closest(".opts[data-q]").dataset.q);
      stOf(q).notes[q.items[+e.target.dataset.vn]] = e.target.value; save();
      root.querySelector(".go")?.toggleAttribute("disabled", !(mode === "step" ? answerOf(qs[idx]).length : qs.some((x) => answerOf(x).length)));
      return;
    }
    const id = e.target.dataset.other; if (!id) return;
    const q = qs.find((x) => x._id === id);
    const s = (sel[id] = sel[id] || { labels: [], other: true, otherText: "" });
    s.otherText = e.target.value;
    // typing ticks Other; on a multi-select question, clearing the text unticks it. The box is updated in place,
    // since a redraw would take the focus out of the text
    s.other = q.multiSelect ? !!s.otherText.trim() : true; if (!q.multiSelect) s.labels = [];
    const orow = e.target.closest("[data-other-row]"), cb = orow?.querySelector(".cb");
    orow?.classList.toggle("on", s.other); orow?.querySelector(".otherbtn")?.setAttribute("aria-pressed", String(s.other));
    if (cb) { cb.classList.toggle("on", s.other); cb.innerHTML = s.other ? TICK : ""; }
    save();
    root.querySelector(".go")?.toggleAttribute("disabled", !(mode === "step" ? answerOf(qs[idx]).length : qs.some((x) => answerOf(x).length)));
  });
  // Digits pick options while focus is in the card (outside it, digits do nothing).
  root.tabIndex = -1;
  root.addEventListener("keydown", (e) => {
    if (root.dataset.busy) return;
    if (e.target.closest("textarea")) { if (e.key === "Enter" && !e.shiftKey && e.target.matches(".note")) { e.preventDefault(); root.querySelector(".go:not([disabled])")?.click(); } return; }
    const q = qs[idx];
    if (mode === "step" && kindOf(q) === "choice" && /^\d$/.test(e.key)) {
      e.stopPropagation(); const n = +e.key - 1;
      if (n < q.options.length) choose(q, q.options[n].label); else if (n === q.options.length) other(q);
    }
    // Enter on a verdict, note, arrow or Set all / Use recommendations button presses that button, not Send
    if (e.key === "Enter" && e.target.closest(".seg, .vpen, .rk button, .bar button, .mic")) return;
    if (e.key === "Enter") { e.preventDefault(); root.querySelector(".go:not([disabled])")?.click(); }
  }, true);
  // ranking: drag a row by its grip (pointer events, so a finger works on the iPad). While dragging, the row element
  // itself moves among its siblings (no redraw, so the pressed element stays alive); the order is saved on release,
  // which is caught on the whole window so letting go outside the card still ends the drag.
  let drag = null;
  root.addEventListener("pointerdown", (e) => {
    const g = e.target.closest("[data-grip]"); if (!g || root.dataset.busy || e.button !== 0) return;
    e.preventDefault();
    const list = g.closest(".rk");
    drag = { q: list.dataset.q, list, row: g.closest(".rrow") };
    drag.row.classList.add("dragging");
    addEventListener("pointermove", onDrag); addEventListener("pointerup", endDrag); addEventListener("pointercancel", endDrag);
  });
  function onDrag(e) {
    const rows = [...drag.list.children], i = rows.indexOf(drag.row);
    // move past a neighbor only once the pointer crosses its middle, so rows of different heights do not swap back and forth
    const prev = rows[i - 1], next = rows[i + 1];
    if (prev && e.clientY < prev.getBoundingClientRect().top + prev.offsetHeight / 2) prev.before(drag.row);
    else if (next && e.clientY > next.getBoundingClientRect().top + next.offsetHeight / 2) next.after(drag.row);
  }
  function endDrag() {
    if (!drag) return;
    removeEventListener("pointermove", onDrag); removeEventListener("pointerup", endDrag); removeEventListener("pointercancel", endDrag);
    const q = qs.find((x) => x._id === drag.q), s = stOf(q), was = s.order || q.items;
    const now = [...drag.list.children].map((r) => was[+r.querySelector("[data-grip]").dataset.grip]);
    if (now.some((x, i) => x !== was[i])) { s.order = now; delete s.skipped; } // a press without a move changes nothing
    drag = null; draw();
  }
  draw();
  return root;
}
