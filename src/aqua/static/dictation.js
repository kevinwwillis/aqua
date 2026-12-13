// Dictation button on the answer text boxes. Built from the picked mockup (docs/mockups/picked-dictation/, option 1):
// tap the round mic inside the box, speak, tap again. "live:" marks what the real microphone and the relay need.
// The relay is a WebSocket at the address GET api/config gives: the page sends 16 kHz mono 16-bit
// little-endian PCM as binary frames and the text "stop"; the relay answers with JSON frames
// {type: ready | interim | final | error | closed}.
// The user's text is safe: the words being said show in gray in an overlay; only final words are written into the box,
// at the insertion point, never over what was typed.
const Dictation = (() => {
  const MIC = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg>';
  const MIC_OFF = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3M4 4l16 16"/></svg>';
  const OPEN_MS = 8000, READY_MS = 12000, STOP_MS = 6000, ERROR_MS = 2000, SEND_MS = 100;
  const AUDIO = { audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } };
  // the browser cannot tell a refused origin (HTTP 403) from a relay it cannot reach
  const UNREACHABLE = "the PC relay cannot be reached or refused this page";

  // live: the relay's address and state come from the server, which hears from the relay every minute. Without an
  // address (no relay set up) the mic buttons are hidden: the html element carries "dictation-on" only when there is
  // one. The state is read again every minute and before every dictation, so the button says why it cannot work.
  let cfg = null;
  let down = null; // why no box can dictate now; null when it may work
  const at = (t) => new Date(t * 1000).toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" });
  const WHY = {
    "relay-down": (c) => `the PC that relays dictation is off, or its relay is not running${c.dictation_seen_at ? ` (last heard from ${at(c.dictation_seen_at)})` : ""}`,
    "login-expired": () => "the Claude login on the PC has expired; use Claude on the PC once, then try again",
    "login-missing": () => "the PC has no Claude login; sign in to Claude Code there",
    "no-route": () => "the relay on the PC is running but has no tailnet address (tailscale serve)",
    "voice-failing": (c) => `the last test dictation failed: ${c.dictation_detail || "no words came back"}`,
  };
  // A failed test dictation is a warning, not a block: a tap still tries, so a passing moment is never refused.
  const statusWhy = (c) => (WHY[c.dictation_status] && c.dictation_status !== "voice-failing" ? WHY[c.dictation_status](c) : null);
  let seq = 0; // a slow, older answer never overwrites a newer one
  const loadConfig = (n = ++seq) => fetch("api/config", { cache: "no-store", signal: AbortSignal.timeout ? AbortSignal.timeout(5000) : undefined })
    .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`the aqua server said ${r.status}`))))
    .then((c) => {
      if (n !== seq) return cfg;
      cfg = c;
      document.documentElement.classList.toggle("dictation-on", !!c.dictation_url);
      const why = statusWhy(c);
      if (why) down = { msg: why, fromStatus: true };
      else if (down && down.fromStatus) down = null; // the server says it works again; a failure seen here stays
      renderAll();
      return c;
    });
  const refresh = () => loadConfig().catch(() => cfg); // offline now: keep what we had
  setInterval(() => { if (!active && !document.hidden) refresh(); }, 60000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  const on = () => !!(cfg && cfg.dictation_url);
  let active = null; // the one dictation that is connecting, listening or finishing
  let pendingTap = null; // a box tapped while another box's dictation is still ending; it starts after

  // live: one audio context for the whole page, suspended between dictations. The microphone is not kept: tracks that are
  // only disabled leave the iPad's recording indicator on, so every dictation asks for its own stream and stops it when it
  // ends. Whether iOS asks again is its own decision per page.
  let actx = null;
  const mute = (st) => st && st.getTracks().forEach((t) => t.stop());
  const getMic = () => navigator.mediaDevices.getUserMedia(AUDIO); // called inside the tap
  function getCtx() { // called inside the tap
    if (!actx || actx.state === "closed") actx = new AudioContext();
    actx.resume().catch(() => {});
    return actx;
  }
  function releaseAll() {
    if (actx && actx.state !== "closed") actx.close().catch(() => {});
    actx = null;
  }
  document.addEventListener("visibilitychange", () => { if (document.hidden && !active && !pendingTap) releaseAll(); });

  function box(key, textarea) {
    return `<div class="dx" data-dk="${esc(key)}" data-st="idle"><div class="dxf">${textarea}<button type="button" class="mic" aria-label="Dictate" title="Dictate"><span class="i-mic">${MIC}</span><span class="i-stop"></span><span class="i-spin"></span><span class="i-off">${MIC_OFF}</span><span class="ring"></span></button></div></div>`;
  }

  // One per .dx on the page. The card redraws its boxes often; a dictation moves to the new box with the same key.
  class View {
    constructor(el) {
      Object.assign(this, { el, key: el.dataset.dk, ta: el.querySelector("textarea"), btn: el.querySelector(".mic"), f: el.querySelector(".dxf") });
      el._dx = this; el.dataset.bound = "1";
      this.err = null; this.note = null;
      this.under = document.createElement("div"); this.under.className = "note-under"; this.under.hidden = true; el.append(this.under);
      this.ghost = document.createElement("div"); this.ghost.className = "ghost"; this.f.append(this.ghost);
      // live: keep the focus (and the cursor) in the box when the mic is clicked, and remember where the cursor was
      this.btn.addEventListener("mousedown", (e) => e.preventDefault());
      this.btn.addEventListener("pointerdown", () => {
        this.atCursor = document.activeElement === this.ta ? this.ta.selectionEnd : null;
      });
      this.btn.addEventListener("click", () => tap(this));
      this.ta.addEventListener("input", () => {
        if (this.selfInput) return;
        if (active && active.view === this) active.edited(this.ta.value);
        if (this.note) { this.note = null; this.render(); }
      });
      this.ta.addEventListener("scroll", () => { if (this.el.classList.contains("ghosting") && !(active && active.interim)) this.ghost.scrollTop = this.ta.scrollTop; });
      this.render();
    }
    st() {
      if (active && active.view === this) return active.listening && !active.stopping ? "rec" : "work";
      if (pendingTap && pendingTap.view === this) return "work";
      return on() && (this.err || down) ? "err" : "idle";
    }
    render() {
      const st = this.st();
      this.el.dataset.st = st;
      this.btn.setAttribute("aria-label", { idle: "Dictate", rec: "Stop dictation", work: "Working", err: "Dictation unavailable" }[st]);
      this.btn.title = this.btn.getAttribute("aria-label");
      const ghosting = !!(active && active.view === this && active.listening);
      this.el.classList.toggle("ghosting", ghosting);
      if (ghosting) this.drawGhost(); else { this.ta.style.minHeight = ""; this.btn.style.removeProperty("--lv"); }
      const why = this.err || (down && down.msg);
      if (st === "err") {
        this.under.innerHTML = `<span><span class="warn">⚠</span> Dictation unavailable: ${esc(why)}. Tap the mic to try again.</span>`;
      } else if (st === "idle" && this.note) this.under.innerHTML = `<span><span class="warn">⚠</span> ${esc(this.note)}</span>`;
      this.under.hidden = !(st === "err" || (st === "idle" && this.note));
    }
    // the box's text with the words being spoken shown in gray at the insertion point, and a red cursor after them
    drawGhost() {
      const s = active, v = this.ta.value, i = Math.min(s.ins, v.length), before = v.slice(0, i), after = v.slice(i);
      const words = s.interim ? (before && !/\s$/.test(before) ? " " : "") + s.interim + (after && !/^\s/.test(after) ? " " : "") : "";
      this.ghost.innerHTML = esc(before) + (words ? `<i>${esc(words)}</i>` : "") + (this.st() === "rec" ? '<span class="cur"></span>' : "") + esc(after) + (after.endsWith("\n") ? "​" : "");
      // live: the box grows with the gray words as it does with typed text (up to its usual 120 px), showing the newest
      this.ta.style.minHeight = "";
      this.ta.style.minHeight = Math.min(120, Math.max(this.ta.offsetHeight, this.ghost.scrollHeight)) + "px";
      this.ghost.scrollTop = s.interim ? this.ghost.scrollHeight : this.ta.scrollTop;
    }
  }
  const renderAll = () => document.querySelectorAll(".dx[data-bound]").forEach((el) => el._dx.render());
  const viewFor = (key) => document.querySelector(`.dx[data-dk="${CSS.escape(key)}"]`)?._dx;

  // live: a downsample to 16 kHz and the 16-bit conversion, as in the author's earlier streaming dictation hook
  function downsampleTo16k(samples, inputRate) {
    const ratio = inputRate / 16000;
    if (!Number.isFinite(ratio) || ratio <= 0 || samples.length === 0) return new Float32Array();
    const outputLength = Math.floor(samples.length / ratio), output = new Float32Array(outputLength);
    if (Number.isInteger(ratio)) {
      for (let o = 0; o < outputLength; o++) { let sum = 0; const start = o * ratio; for (let k = 0; k < ratio; k++) sum += samples[start + k]; output[o] = sum / ratio; }
    } else for (let o = 0; o < outputLength; o++) output[o] = samples[Math.min(Math.round(o * ratio), samples.length - 1)];
    return output;
  }
  function toPcm16Bytes(samples) {
    const bytes = new Uint8Array(samples.length * 2), view = new DataView(bytes.buffer);
    for (let i = 0; i < samples.length; i++) { const s = Math.max(-1, Math.min(1, samples[i])); view.setInt16(i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true); }
    return bytes;
  }

  class Session {
    constructor(view, ctx, micP) {
      this.view = view; this.key = view.key; this.store = view.el.closest(".qc")?._dxStore;
      this.ins = view.atCursor ?? view.ta.value.length; view.atCursor = null;
      this.last = view.ta.value;
      this.interim = ""; this.listening = false; this.stopping = false; this.over = false; this.committed = false;
      this.pending = []; this.pendingLen = 0; this.timers = {}; this.ctx = ctx; this.micP = micP;
      this.done = new Promise((ok) => (this.resolve = ok));
    }
    // ---- the text box ----
    value() { return this.view.el.isConnected ? this.view.ta.value : (this.store ? this.store.get(this.key) : this.last); }
    // at: where the words went in; a cursor before it stays put, one at or after it moves with the text
    write(nv, at) {
      const v = this.view;
      if (v.el.isConnected) {
        const ta = v.ta, focused = document.activeElement === ta, a = ta.selectionStart, b = ta.selectionEnd, grow = nv.length - ta.value.length;
        ta.value = nv; this.last = nv;
        if (focused) ta.setSelectionRange(a >= at ? a + grow : a, b >= at ? b + grow : b);
        // the page's own input handling saves the draft
        v.selfInput = true; try { ta.dispatchEvent(new Event("input", { bubbles: true })); } finally { v.selfInput = false; }
      } else if (this.store) { this.store.set(this.key, nv); this.last = nv; }
    }
    // the user typed while dictating: keep the edit, move the insertion point with the text around it
    edited(nv) {
      const old = this.last; let p = 0;
      while (p < old.length && p < nv.length && old[p] === nv[p]) p++;
      if (this.ins > p) this.ins = Math.max(p, nv.length - (old.length - this.ins));
      this.last = nv;
      this.view.render();
    }
    commit(text) {
      text = (text || "").trim(); if (!text) return;
      const v = this.value(), i = Math.min(this.ins, v.length), before = v.slice(0, i), after = v.slice(i);
      const pre = before && !/\s$/.test(before) ? " " : "", post = after && !/^\s/.test(after) ? " " : "";
      this.ins = (before + pre + text).length;
      this.write(before + pre + text + post + after, i);
      this.committed = true;
    }
    rebind(view) {
      this.view = view; this.store = view.el.closest(".qc")?._dxStore || this.store;
      this.last = view.ta.value; this.ins = Math.min(this.ins, this.last.length);
      renderAll();
    }
    // ---- the relay and the microphone ----
    async begin(url) {
      this.timers.open = setTimeout(() => this.fail(`${UNREACHABLE} (no answer within ${OPEN_MS / 1000} s)`, true), OPEN_MS);
      try { this.ws = new WebSocket(url); } catch (e) { return this.fail(`the relay address is not valid (${e.message})`, true); }
      this.ws.binaryType = "arraybuffer";
      this.ws.onopen = () => { this.opened = true; clearTimeout(this.timers.open); this.timers.ready = setTimeout(() => this.fail(`the PC relay did not start listening within ${READY_MS / 1000} s`, true), READY_MS); };
      this.ws.onmessage = (m) => this.event(m.data);
      this.ws.onclose = (e) => {
        if (this.over) return;
        if (!this.listening) return this.fail(this.relayMsg || (this.opened ? `the PC relay closed the connection (code ${e.code})` : UNREACHABLE), true);
        this.finish(this.relayMsg || (this.stopping ? null : "the PC relay closed the connection"));
      };
      // one microphone stream for the whole recording; audio is buffered until the relay says it is ready
      try {
        this.stream = await (this.micP || getMic());
        if (this.over || this.stopping) return this.stopMic();
        const ctx = (this.ctx ||= getCtx());
        if (ctx.state === "suspended") await ctx.resume().catch(() => {});
        // the processor is registered once per context; a second addModule would register it again and fail
        await (ctx._wl ||= ctx.audioWorklet.addModule("dictation-worklet.js").catch((e) => { ctx._wl = null; throw e; }));
        if (this.over || this.stopping) return this.stopMic();
        this.src = ctx.createMediaStreamSource(this.stream);
        this.node = new AudioWorkletNode(ctx, "dictation-capture");
        this.node.port.onmessage = (m) => {
          if (this.over || this.stopping) return;
          const bytes = toPcm16Bytes(downsampleTo16k(m.data, ctx.sampleRate));
          if (bytes.length) { this.pending.push(bytes); this.pendingLen += bytes.length; }
        };
        this.src.connect(this.node);
        // a worklet node is only pulled while it reaches the destination; it writes no output, so this is silent
        this.node.connect(ctx.destination);
        try { this.an = ctx.createAnalyser(); this.an.fftSize = 512; this.src.connect(this.an); } catch { this.an = null; }
        this.timers.send = setInterval(() => this.flush(), SEND_MS);
        this.level();
      } catch (e) {
        if (this.over || this.stopping) return this.stopMic(); // stopped while setting up: closing the audio aborted it
        const why = e && e.name === "NotAllowedError" ? "the microphone was not allowed" : `the microphone could not be used (${(e && e.message) || e})`;
        this.fail(why, false);
      }
    }
    flush() {
      if (!this.listening || !this.ws || this.ws.readyState !== WebSocket.OPEN || !this.pendingLen) return;
      const out = new Uint8Array(this.pendingLen); let o = 0;
      for (const b of this.pending) { out.set(b, o); o += b.length; }
      this.pending = []; this.pendingLen = 0;
      this.ws.send(out.buffer);
    }
    level() {
      if (this.over || this.stopping) return;
      requestAnimationFrame(() => this.level());
      const now = performance.now(); if (!this.an || now - (this.lt || 0) < 70) return; this.lt = now;
      const buf = new Float32Array(this.an.fftSize); this.an.getFloatTimeDomainData(buf);
      let sum = 0; for (const x of buf) sum += x * x;
      const db = 10 * Math.log10(sum / buf.length + 1e-12), target = Math.max(0, Math.min(1, (db + 55) / 40));
      this.lv = (this.lv || 0) + (target - (this.lv || 0)) * 0.5;
      this.view.btn.style.setProperty("--lv", this.listening ? this.lv.toFixed(3) : "0");
    }
    event(data) {
      if (this.over || typeof data !== "string") return;
      let ev; try { ev = JSON.parse(data); } catch { return; }
      if (ev.type === "ready") {
        clearTimeout(this.timers.open); clearTimeout(this.timers.ready);
        this.listening = true; down = null; renderAll(); this.flush();
      } else if (ev.type === "interim") { this.interim = String(ev.text || "").trim(); this.view.render(); }
      else if (ev.type === "final") { this.interim = ""; this.commit(ev.text); this.view.render(); }
      else if (ev.type === "error") {
        // the relay may keep running after an error; "stop" makes it send the words it has (a final) and "closed".
        // Wait for them, at most 2 s
        this.relayMsg = `the relay said: ${ev.message || "error"}`;
        if (!this.listening) return this.fail(this.relayMsg, true);
        if (!this.stopping) {
          this.flush(); this.stopping = true; this.stopMic(); this.view.render();
          try { this.ws.send("stop"); } catch {}
        }
        clearTimeout(this.timers.stop);
        this.timers.stop = setTimeout(() => this.finish(this.relayMsg), ERROR_MS);
      } else if (ev.type === "closed") {
        if (!this.listening) this.fail(this.relayMsg || "the relay closed before it was ready", true);
        else this.finish(this.relayMsg || (this.stopping ? null : "the relay ended the dictation"));
      }
    }
    // tap stop: the last audio goes out, then "stop"; the relay sends the last words and closes (at most 6 s)
    stop() {
      if (this.over || this.stopping) return this.done;
      if (!this.listening) { this.finish(null, true); return this.done; } // nothing was heard yet
      this.flush(); this.stopping = true; this.stopMic(); this.view.render();
      try { this.ws.send("stop"); } catch {}
      this.timers.stop = setTimeout(() => this.finish("the PC relay did not send the last words within 6 s"), STOP_MS);
      return this.done;
    }
    stopMic() {
      clearInterval(this.timers.send);
      if (this.node) { this.node.port.onmessage = null; this.node.disconnect(); }
      this.src?.disconnect(); this.an?.disconnect();
      mute(this.stream);
      // the stream the tap asked for, when the dictation ended before taking it (a status refusal, an early stop)
      if (!this.stream && this.micP) this.micP.then(mute, () => {});
      if (this.ctx && this.ctx.state === "running") this.ctx.suspend().catch(() => {});
      this.node = this.src = this.an = this.stream = null;
    }
    end() {
      this.over = true;
      Object.values(this.timers).forEach((t) => { clearTimeout(t); clearInterval(t); });
      this.stopMic();
      if (this.ws && this.ws.readyState <= WebSocket.OPEN) try { this.ws.close(); } catch {}
      if (active === this) active = null;
    }
    // Skip or an option was picked: the dictation ends now and nothing more is written; words already in stay
    discard() {
      if (this.over) return;
      this.interim = ""; this.end(); this.after();
    }
    // ends the dictation: final words are already in the box; unfinished gray words are dropped, and said so
    finish(reason, quiet = false) {
      if (this.over) return;
      const dropped = this.interim; this.interim = "";
      this.end();
      const v = this.view.el.isConnected ? this.view : viewFor(this.key);
      if (v) {
        if (reason) v.note = `Dictation stopped: ${reason}.` + (dropped ? ` These last words were not added: “${dropped}”` : "");
        else if (dropped) v.note = `These last words were not finished and were not added: “${dropped}”`;
      }
      if (!reason && !dropped && !this.committed && !quiet) toast("No words heard; nothing added.");
      this.after();
    }
    // could not start: the relay or the microphone; the box shows why, and a tap tries again
    fail(why, relay) {
      if (this.over) return;
      this.end();
      if (relay) down = { msg: why, fromStatus: relay === "status" }; else (this.view.el.isConnected ? this.view : viewFor(this.key) || this.view).err = why;
      this.after();
    }
    after() {
      // a cursor position noted by a tap belongs to that tap only
      this.view.atCursor = null; const v = viewFor(this.key); if (v) v.atCursor = null;
      renderAll(); this.resolve(); dispatchEvent(new Event("aqua:dictation-end"));
    }
  }

  function release(ctx, micP) {
    if (ctx && ctx.state === "running") ctx.suspend().catch(() => {});
    micP.then(mute, () => {});
  }
  function start(view, ctx, micP) {
    const orig = view;
    if (!view.el.isConnected) view = viewFor(view.key);
    if (!view) return release(ctx, micP);
    if (view !== orig) { view.atCursor = orig.atCursor; orig.atCursor = null; } // the box was redrawn while waiting
    const s = (active = new Session(view, ctx, micP));
    renderAll();
    // the address and state as the server knows them now: a relay that moved or stopped is reported, not guessed at
    refresh().then((c) => {
      if (s.over) return;
      const why = c && statusWhy(c);
      if (why) return s.fail(why, "status");
      s.begin(c.dictation_url);
    });
  }
  function tap(view) {
    if (view.ta.readOnly || !on()) { view.atCursor = null; return; }
    if (active && active.view === view) { active.stop(); return; } // stop, or give up while still connecting
    if (pendingTap) { const same = pendingTap.view === view; pendingTap.cancel(); if (same) return renderAll(); }
    if (active) active.stop(); // another box is dictating: it ends first (its microphone stops now)
    view.err = null; view.note = null;
    if (down && down.fromStatus && !active) {
      // the server said it cannot work: ask again before asking for the microphone, so no prompt is spent on a
      // dictation that cannot start. If it works now, the next tap starts it.
      refresh().then(() => { if (!down) { view.note = "Dictation works again; tap the mic to start."; renderAll(); } });
      return;
    }
    // live: still inside the tap, as the iPad needs: the AudioContext is made and resumed, and the microphone asked for
    let ctx = null;
    try { ctx = getCtx(); } catch {}
    const micP = navigator.mediaDevices && navigator.mediaDevices.getUserMedia
      ? getMic() : Promise.reject(new Error("this page has no microphone access"));
    micP.catch(() => {});
    if (!active) return start(view, ctx, micP);
    // wait for the other box's last words; a later tap replaces this one
    const p = (pendingTap = { view, cancelled: false, cancel() { this.cancelled = true; view.atCursor = null; if (pendingTap === this) pendingTap = null; release(ctx, micP); } });
    renderAll();
    (async () => {
      while (active && !p.cancelled) await active.stop();
      if (p.cancelled) return;
      pendingTap = null;
      start(view, ctx, micP);
    })();
  }

  // live: the boxes are drawn by the card; each new one is fitted here, and a dictation follows its box across redraws.
  // A box that is gone for good (question changed, note folded away) stops its dictation; the last words still land
  // in the question's draft.
  new MutationObserver(() => {
    document.querySelectorAll(".dx:not([data-bound])").forEach((el) => new View(el));
    if (active && !active.view.el.isConnected) {
      const v = viewFor(active.key);
      if (v) active.rebind(v); else active.stop();
    }
  }).observe(document.body, { childList: true, subtree: true });
  loadConfig().catch(() => setTimeout(refresh, 30000));

  return {
    box,
    active: () => !!active,
    // the dictation going on in this card, if any; Send waits for its last words
    activeIn: (card) => !!active && (card.contains(active.view.el) || active.store === card._dxStore),
    finishIn: (card) => (active && (card.contains(active.view.el) || active.store === card._dxStore) ? active.stop() : Promise.resolve()),
    // Skip or an option click on a question: a dictation into a box whose key matches ends at once, and its later
    // words are dropped (so they cannot answer a skipped question or undo a picked option)
    discard(match) {
      if (pendingTap && match(pendingTap.view.key)) pendingTap.cancel();
      if (active && match(active.key)) active.discard();
    },
  };
})();
