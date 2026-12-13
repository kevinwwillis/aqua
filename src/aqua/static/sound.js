// Notification sound: a ding when a question arrives while the page is open.
// The list is sounds/sounds.json: [{id, group, name, file}]; sounds/private/ holds the ones only this install may
// carry, and the public copy leaves them out. Playback goes through Web Audio, because iPadOS ignores the volume of
// <audio> elements and only lets a page play sound after one tap on it; the first tap unlocks it.
let SOUNDS = [], GROUPS = []; // groups in the order the list first names them
const snd = {
  get id() { return store.get("sound", SOUNDS[0]?.id); }, set id(v) { store.set("sound", v); },
  // off until someone turns it on in Settings: a browser that never saved the setting plays nothing
  get on() { return store.get("soundOn", false) === true; }, set on(v) { store.set("soundOn", !!v); },
  get vol() { return store.get("soundVol", 0.7); }, set vol(v) { store.set("soundVol", v); },
  get cur() { return SOUNDS.find((s) => s.id === this.id) || SOUNDS[0]; },
};
const soundsReady = fetch("sounds/sounds.json").then((r) => r.json()).then((l) => { SOUNDS = l; GROUPS = [...new Set(l.map((s) => s.group))]; }).catch(() => {});
let actx = null, voice = null, playSeq = 0;
const buffers = new Map();
const audio = () => (actx ??= new (window.AudioContext || window.webkitAudioContext)());
// a failed download is dropped from the cache, so the next play fetches it again
function buffer(s) {
  if (!buffers.has(s.id)) buffers.set(s.id, fetch("sounds/" + s.file)
    .then((r) => { if (!r.ok) throw new Error(s.file + ": " + r.status); return r.arrayBuffer(); })
    .then((b) => audio().decodeAudioData(b))
    .catch((e) => { buffers.delete(s.id); throw e; }));
  return buffers.get(s.id);
}
// plays one sound, stopping the one before; onEnd runs once, when it finishes, is cut off or cannot play.
// Only the newest request plays: one still downloading when a newer one starts is dropped.
async function playSound(id, onEnd) {
  const seq = ++playSeq;
  const s = SOUNDS.find((x) => x.id === id); if (!s) return onEnd?.();
  try {
    const ctx = audio(); if (ctx.state !== "running") await ctx.resume();
    const b = await buffer(s);
    if (seq !== playSeq) return onEnd?.();
    if (voice) { const v = voice; voice = null; v.src.onended = null; v.src.stop(); v.end?.(); }
    const src = ctx.createBufferSource(), g = ctx.createGain();
    src.buffer = b; g.gain.value = snd.vol; src.connect(g).connect(ctx.destination);
    voice = { src, end: onEnd };
    src.onended = () => { if (voice?.src === src) voice = null; onEnd?.(); };
    src.start();
  } catch { onEnd?.(); }
}
// iPadOS: audio starts suspended and only a real tap (touchend or click, not pointerdown) may start it. On each
// such event until it runs: resume, play one silent sample (what unlocks older iPadOS) and load the chosen sound.
function unlock() {
  const ctx = audio();
  if (ctx.state === "running") return ["touchend", "click", "keydown"].forEach((t) => removeEventListener(t, unlock, true));
  ctx.resume().catch(() => {});
  const src = ctx.createBufferSource(); src.buffer = ctx.createBuffer(1, 1, 22050); src.connect(ctx.destination); src.start();
  soundsReady.then(() => snd.cur && buffer(snd.cur).catch(() => {}));
}
["touchend", "click", "keydown"].forEach((t) => addEventListener(t, unlock, true));

// ding when a question appears that was not on the page before; the first load after opening is the baseline
let seenIds = null;
function noteArrivals(items) {
  const ids = new Set(items.map((i) => i.id));
  const fresh = seenIds && items.some((i) => !seenIds.has(i.id));
  seenIds = new Set([...(seenIds || []), ...ids]);
  if (fresh && snd.on) soundsReady.then(() => snd.cur && playSound(snd.cur.id));
}
