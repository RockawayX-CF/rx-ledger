/* Stand-in for claude.ai's page runtime: gives the ledger the same claude.use("db") API,
   backed by this server's REST endpoints and its server-sent event stream. */
(() => {
  const store = {positions:new Map(), loans:new Map(), settings:new Map(), plans:new Map()};
  const listeners = new Set();
  let ready = null;
  let pastAt = null;               // ISO time while "View as of" shows a past moment; null = live
  const pastErr = () => ({code:'unavailable', message:'Viewing a past moment: go back to live to edit'});
  const notify = () => listeners.forEach(fn => { try { fn(); } catch (e) { console.error(e); } });
  const freeze = d => Object.freeze(JSON.parse(JSON.stringify(d)));

  async function load(){
    if (pastAt) return;            // a past view stays put until "Back to live"
    const r = await fetch('/api/data', {cache:'no-store'});
    if (!r.ok) throw new Error('load failed');
    const all = await r.json();
    for (const c of Object.keys(store)) { store[c] = new Map(Object.entries(all[c] || {}).map(([k,v]) => [k, freeze(v)])); }
    notify();
  }
  function connect(){
    const es = new EventSource('/api/events');
    es.onopen = () => { load().catch(() => {}); };           // resync after any reconnect
    es.onmessage = ev => { const m = JSON.parse(ev.data); if (!store[m.coll] || pastAt) return;   // live edits wait while viewing the past
      if (m.data === null) store[m.coll].delete(m.id); else store[m.coll].set(m.id, freeze(m.data)); notify(); };
  }
  async function send(method, coll, id, body){
    const r = await fetch(`/api/doc/${encodeURIComponent(coll)}/${encodeURIComponent(id)}`,
      {method, headers:{'Content-Type':'application/json'}, body: body === undefined ? undefined : JSON.stringify(body)});
    if (!r.ok) throw {code: r.status === 400 || r.status === 404 ? 'invalid_argument' : 'unavailable', message: 'Server refused the write (' + r.status + ')'};
  }
  const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(10)), b => 'abcdefghijklmnopqrstuvwxyz0123456789'[b % 36]).join('');
  function docRef(coll, id){
    return { id, path: coll + '/' + id,
      async set(data){ if (pastAt) throw pastErr(); store[coll].set(id, freeze(data)); notify(); await send('PUT', coll, id, data); },
      async update(data){ if (pastAt) throw pastErr(); const cur = store[coll].get(id) || {}; store[coll].set(id, freeze({...cur, ...data})); notify(); await send('PATCH', coll, id, data); },
      async delete(){ if (pastAt) throw pastErr(); store[coll].delete(id); notify(); await send('DELETE', coll, id); },
      onSnapshot(next){ const fn = () => { const d = store[coll].get(id); next({id, exists: !!d, data: () => d, metadata:{fromCache:false, hasPendingWrites:false}}); };
        listeners.add(fn); ready.then(fn); return () => listeners.delete(fn); } };
  }
  function collRef(coll){
    return { path: coll,
      doc: id => docRef(coll, id || newId()),
      onSnapshot(next){ const fn = () => { const docs = [...store[coll].entries()].map(([id,d]) => ({id, exists:true, data: () => d}));
          next({docs, size: docs.length, empty: !docs.length, docChanges: () => [], metadata:{fromCache:false, hasPendingWrites:false}}); };
        listeners.add(fn); ready.then(fn); return () => listeners.delete(fn); } };
  }
  const db = Object.freeze({
    doc(path){ const [c, id] = path.split('/'); if (!store[c] || !id) throw new TypeError('bad path ' + path); return docRef(c, id); },
    collection(path){ if (!store[path]) throw new TypeError('bad collection ' + path); return collRef(path); },
  });
  const user = Object.freeze({ can: async () => true, canEdit: async () => true, isOwner: async () => true });
  ready = load().then(connect).catch(() => { connect(); });
  // "View as of": swap in the ledger as it was at `iso` (server rebuilds it from the change history).
  async function viewAt(iso, label){
    const r = await fetch('/api/data?at=' + encodeURIComponent(iso), {cache:'no-store'});
    const all = await r.json().catch(() => ({}));
    if (!r.ok) throw Object.assign(new Error(all.error || 'Could not load that moment (' + r.status + ')'), {start: all.start});
    pastAt = iso; window.rxSetPast?.(label);
    for (const c of Object.keys(store)) { store[c] = new Map(Object.entries(all[c] || {}).map(([k,v]) => [k, freeze(v)])); }
    notify();
  }
  async function viewLive(){ pastAt = null; window.rxSetPast?.(null); await load(); }
  window.rxLedgerTime = Object.freeze({viewAt, viewLive});
  window.claude = Object.freeze({ use: async name => name === 'db' ? db : name === 'user' ? user : null });
})();

/* Self-hosted only: "Snapshot" button in the header saves the whole ledger now (POST /api/snapshot).
   Scheduled (daily) snapshots keep running; on-demand ones are extra rows next to them. */
document.addEventListener('DOMContentLoaded', () => {
  const box = document.querySelector('header .status'); if (!box) return;
  const btn = document.createElement('button');
  btn.type = 'button'; btn.className = 'btn'; btn.textContent = 'Snapshot';
  btn.title = 'Save a snapshot of the whole ledger now';
  const note = document.createElement('span'); note.className = 'faint'; note.setAttribute('role', 'status');
  const hhmm = t => new Date(t).toLocaleTimeString([], {hour:'2-digit', minute:'2-digit'});
  fetch('/api/snapshots', {cache:'no-store'}).then(r => r.ok ? r.json() : []).then(l => {
    if (l[0]) note.textContent = 'Last ' + new Date(l[0].taken_at).toLocaleDateString() + ' ' + hhmm(l[0].taken_at);
  }).catch(() => {});
  btn.addEventListener('click', async () => {
    const label = prompt('Label for this snapshot (optional), e.g. "before Bastion roll":', '');
    if (label === null) return;
    btn.disabled = true; note.textContent = 'Saving…';
    try {
      const r = await fetch('/api/snapshot', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({label})});
      const j = await r.json().catch(() => ({}));
      note.textContent = r.ok ? 'Saved ' + hhmm(Date.now()) + ' (' + j.id + ')' : (j.error || 'Snapshot failed (' + r.status + ')');
    } catch (e) { note.textContent = 'Snapshot failed: server unreachable'; }
    finally { setTimeout(() => { btn.disabled = false; }, 5000); }
  });
  box.prepend(note); box.prepend(btn);
});

/* Self-hosted only: "View as of" in the header shows the whole ledger as it was at the end of a past day
   (GET /api/data?at=…, from the Postgres change history; today = now). Read only; "Back to live" returns. */
document.addEventListener('DOMContentLoaded', () => {
  const box = document.querySelector('header .status'); if (!box) return;
  const css = document.createElement('style');
  css.textContent = '.rxasof{display:flex;align-items:center;gap:6px;white-space:nowrap}' +
    '.rxasof input{font:12.5px var(--mono,monospace);padding:2px 4px;border:1px solid var(--line,#ccc);border-radius:4px;background:transparent;color:inherit}' +
    'body.rx-past header{box-shadow:inset 0 -3px 0 #d97706}';
  document.head.appendChild(css);
  const wrap = document.createElement('label'); wrap.className = 'rxasof'; wrap.hidden = true;
  wrap.title = 'Show the whole ledger as it was at the end of this day (read only)';
  const input = Object.assign(document.createElement('input'), {type:'date'});
  input.setAttribute('aria-label', 'View the ledger as of');
  const live = Object.assign(document.createElement('button'), {type:'button', className:'btn', textContent:'Back to live', hidden:true});
  const note = document.createElement('span'); note.className = 'faint'; note.setAttribute('role', 'status');
  wrap.append('View as of', input); box.prepend(note); box.prepend(live); box.prepend(wrap);
  const local = d => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);   // YYYY-MM-DD, this browser's day
  const pretty = d => d.toLocaleDateString([], {day:'numeric', month:'short', year:'numeric'});
  fetch('/api/history', {cache:'no-store'}).then(r => r.ok ? r.json() : null).then(h => {
    if (!h || !h.start) return;    // no change history (SQLite): leave the control out
    input.min = local(new Date(h.start)); wrap.hidden = false;
  }).catch(() => {});
  input.max = local(new Date());
  input.addEventListener('focus', () => { input.max = local(new Date()); });
  input.addEventListener('change', async () => {
    if (!input.value) return;
    const [y, m, d] = input.value.split('-').map(Number);
    const end = new Date(y, m - 1, d, 23, 59, 59, 999), now = new Date();   // end of that day, this browser's time zone
    if (new Date(y, m - 1, d) > now) { input.value = ''; note.textContent = 'That day is in the future'; return; }
    const today = end > now;
    note.textContent = 'Loading…';
    try {
      await window.rxLedgerTime.viewAt((today ? now : end).toISOString(), pretty(end) + (today ? ' (now)' : ' (end of day)'));
      note.textContent = ''; live.hidden = false; document.body.classList.add('rx-past');
    } catch (e) { input.value = ''; note.textContent = e.start ? 'History starts ' + pretty(new Date(e.start)) : e.message; }
  });
  live.addEventListener('click', async () => {
    input.value = ''; note.textContent = '';
    live.hidden = true; document.body.classList.remove('rx-past');
    await window.rxLedgerTime.viewLive();
  });
});
