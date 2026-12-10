// The moment a session goes live: attendees wait in the lobby with their event streams open, the
// host goes live, and each attendee asks for its stage credential as soon as it sees "live", as
// room.js does. Measures how long that takes for everyone. No media: events.mjs and LiveKit's own
// load tester cover the rest.
const BASE = process.env.LIVE_BASE, SECRET = process.env.LIVE_SERVICE_SECRET;
const N = Number(process.env.ATTENDEES || 200);
const ROOM = process.env.ROOM || `golive-${Date.now()}`;
const v1 = async (m, p, b) => { const r = await fetch(`${BASE}/v1${p}`, { method: m, headers: { Authorization: `Bearer ${SECRET}`, 'Content-Type': 'application/json' }, body: b ? JSON.stringify(b) : undefined }); if (!r.ok) throw new Error(`${m} ${p}: ${r.status} ${await r.text()}`); return r.json(); };
const pathOf = (u) => new URL(u).pathname;
const post = (t, s, b) => fetch(`${BASE}${t}${s}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(b) });
const pct = (a, p) => { const s = [...a].sort((x, y) => x - y); return s.length ? s[Math.min(s.length - 1, Math.floor(s.length * p))] : null; };
const now = Date.now();
await v1('PUT', `/rooms/${ROOM}`, { title: 'Go live', startsAt: new Date(now + 60000).toISOString(), endsAt: new Date(now + 3600000).toISOString() });
const host = pathOf((await v1('POST', `/rooms/${ROOM}/crew`, { role: 'host', name: 'Host' })).url);
const he = await post(host, '/enter', { name: 'Host' }); if (!he.ok) throw new Error('host enter ' + he.status + await he.text());
let liveAt = 0;
const seen = [], tokened = [], errs = []; let sse = 0, lobbyOk = 0;
const ctl = new AbortController();
async function attendee(i) {
  const identity = `00000000-0000-4000-8000-${String(i).padStart(12, '0')}`;
  const t = pathOf((await v1('POST', `/rooms/${ROOM}/tickets`, { identity })).joinUrl);
  const e = await post(t, '/enter', { name: `A${i}` }); if (e.ok) lobbyOk++; else errs.push('lobby ' + e.status);
  const res = await fetch(`${BASE}${t}/events`, { signal: ctl.signal }); if (!res.ok) { errs.push('sse ' + res.status); return; }
  sse++;
  const rd = res.body.getReader(), dec = new TextDecoder(); let buf = '', done = false;
  try { for (;;) { const { done: d, value } = await rd.read(); if (d) return; buf += dec.decode(value, { stream: true });
    if (!done && liveAt && buf.includes('"phase":"live"')) { done = true; seen.push(Date.now() - liveAt);
      const r = await post(t, '/enter', { name: `A${i}` }); const j = r.ok ? await r.json() : null;
      if (j && j.stageToken) tokened.push(Date.now() - liveAt); else errs.push('stage ' + r.status); }
    if (buf.length > 1e6) buf = buf.slice(-2000); } } catch {}
}
const t0 = Date.now();
for (let i = 0; i < N; i++) attendee(i).catch((e) => errs.push(String(e)));
for (let k = 0; k < 300 && sse + errs.length < N; k++) await new Promise((r) => setTimeout(r, 100));
const lobbySeconds = (Date.now() - t0) / 1000;
liveAt = Date.now();
const gl = await post(host, '/act', { action: { type: 'go_live' } });
const goLiveStatus = gl.status, goLiveMs = Date.now() - liveAt;
for (let k = 0; k < 300 && tokened.length + errs.length < N; k++) await new Promise((r) => setTimeout(r, 100));
console.log(JSON.stringify({ room: ROOM, attendees: N, lobbyEnterOk: lobbyOk, streams: sse, lobbySeconds, goLiveStatus, goLiveMs, sawLive: seen.length, sawLiveP50: pct(seen, .5), sawLiveP99: pct(seen, .99), stageTokens: tokened.length, tokenP50: pct(tokened, .5), tokenP99: pct(tokened, .99), errors: errs.slice(0, 10), errorCount: errs.length }));
if (!process.env.HOLD) { ctl.abort(); process.exit(0); }
await new Promise((r) => setTimeout(r, Number(process.env.HOLD) * 1000)); ctl.abort(); process.exit(0);
