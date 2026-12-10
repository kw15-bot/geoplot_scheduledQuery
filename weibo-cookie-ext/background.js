'use strict';
// 2026-12-10: 微博の cookie を自動で収集へ届ける拡張機能(HANDOFF_NOTAM.md §32)。
// Chrome がログイン中の微博の cookie(HttpOnly の SUB も chrome.cookies で読める)を、ビューアのパスワードの鍵で
// 暗号化(data_crypt.py の v1 の箱。qwen.html の seal と同じ)して、weibo-cookie-push.yml を workflow_dispatch で起動する。
// 送るのは「SUB が変わったとき」と「前に送ってから SEND_EVERY_H 時間たったとき」。値はどこにも平文で出さない。
const REPO = 'kw15-bot/geoplot_scheduledQuery';
const API = 'https://api.github.com/repos/' + REPO;
const WORKFLOW = 'weibo-cookie-push.yml';
const SALT = 'geoplot_scheduledQuery/data-v1', ITER = 300000;   // data_crypt.py と同じ
const COOKIE_URL = 'https://weibo.com/ajax/statuses/mymblog';    // 収集が読むURL。ここに送られる cookie だけを集める
const CHECK_MIN = 180;           // 3時間おきに確かめる
const SEND_EVERY_H = 48;         // SUB が同じでも2日おきに送り直す(収集側の「6日届かない」通知の手前)

const enc = new TextEncoder();
const b64 = buf => { let s = ''; new Uint8Array(buf).forEach(c => s += String.fromCharCode(c)); return btoa(s); };
const b64bytes = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));
const gzip = buf => new Response(new Blob([buf]).stream().pipeThrough(new CompressionStream('gzip'))).arrayBuffer();
const sha = async s => b64(await crypto.subtle.digest('SHA-256', enc.encode(s)));

async function deriveRaw(password){
  const base = await crypto.subtle.importKey('raw', enc.encode(password), 'PBKDF2', false, ['deriveKey']);
  const k = await crypto.subtle.deriveKey({ name:'PBKDF2', hash:'SHA-256', salt:enc.encode(SALT), iterations:ITER },
    base, { name:'AES-GCM', length:256 }, true, ['encrypt']);
  return b64(await crypto.subtle.exportKey('raw', k));
}
async function seal(text, rawB64){
  const k = await crypto.subtle.importKey('raw', b64bytes(rawB64), 'AES-GCM', false, ['encrypt']);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ct = await crypto.subtle.encrypt({ name:'AES-GCM', iv }, k, await gzip(enc.encode(text)));
  return JSON.stringify({ v:1, kdf:'PBKDF2-SHA256', iter:ITER, salt:b64(enc.encode(SALT)), iv:b64(iv), ct:b64(ct) });
}

async function readCookies(){
  const list = await chrome.cookies.getAll({ url: COOKIE_URL });
  const sub = list.find(c => c.name === 'SUB');
  return { header: list.map(c => c.name + '=' + c.value).join('; '), sub,
           subExpires: sub && sub.expirationDate ? new Date(sub.expirationDate * 1000).toISOString() : null };
}

async function setState(patch){ await chrome.storage.local.set(patch); }

// reason: 'alarm' | 'startup' | 'changed' | 'manual'。force なら条件を見ずに送る
async function check(reason, force = false){
  const st = await chrome.storage.local.get(['pat', 'keyRaw', 'lastSentAt', 'lastSubHash']);
  const c = await readCookies();
  await setState({ lastCheckAt: new Date().toISOString(), subExpires: c.subExpires, hasSub: !!c.sub });
  if (!st.pat || !st.keyRaw) { await setState({ lastResult: '設定がまだ(トークンとパスワード)' }); return; }
  if (!c.sub) { await setState({ lastResult: 'この Chrome で微博にログインしていない(SUB が無い)' }); return; }
  const subHash = await sha(c.sub.value);
  const age = st.lastSentAt ? (Date.now() - Date.parse(st.lastSentAt)) / 3600e3 : Infinity;
  if (!force && subHash === st.lastSubHash && age < SEND_EVERY_H) return;
  try {
    const sentAt = new Date().toISOString();
    const box = await seal(JSON.stringify({ cookie: c.header, sent_at: sentAt, sub_expires: c.subExpires, reason }), st.keyRaw);
    const r = await fetch(API + '/actions/workflows/' + WORKFLOW + '/dispatches', {
      method: 'POST',
      headers: { 'Authorization': 'Bearer ' + st.pat, 'Accept': 'application/vnd.github+json', 'Content-Type': 'application/json' },
      body: JSON.stringify({ ref: 'main', inputs: { box } }) });
    if (r.status !== 204) throw new Error('GitHub が ' + r.status + ' を返した' + (r.status === 401 ? '(トークンが違う・期限切れ)' : r.status === 403 || r.status === 404 ? '(トークンに Actions の書き込み権限が無い)' : ''));
    await setState({ lastSentAt: sentAt, lastSubHash: subHash, lastResult: '送った(' + reason + ')', lastError: null });
  } catch (e) {
    await setState({ lastResult: '送れなかった', lastError: String(e.message || e) });
  }
}

chrome.runtime.onInstalled.addListener(() => { chrome.alarms.create('check', { periodInMinutes: CHECK_MIN, delayInMinutes: 1 }); });
chrome.runtime.onStartup.addListener(() => { chrome.alarms.create('check', { periodInMinutes: CHECK_MIN, delayInMinutes: 1 }); check('startup'); });
chrome.alarms.onAlarm.addListener(a => { if (a.name === 'check') check('alarm'); });
// SUB が書き換わったら(微博にログインし直した・微博が延長した)少し待って送る
chrome.cookies.onChanged.addListener(ch => {
  if (ch.cookie.name === 'SUB' && /(^|\.)weibo\.com$/.test(ch.cookie.domain) && !ch.removed)
    chrome.alarms.create('changed', { delayInMinutes: 1 });
});
chrome.alarms.onAlarm.addListener(a => { if (a.name === 'changed') check('changed'); });

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  (async () => {
    if (msg.type === 'save') {
      const patch = {};
      if (msg.pat) patch.pat = msg.pat.trim();
      if (msg.password) patch.keyRaw = await deriveRaw(msg.password);
      await setState(patch);
      chrome.alarms.create('check', { periodInMinutes: CHECK_MIN, delayInMinutes: 1 });
      reply({ ok: true });
    } else if (msg.type === 'send') {
      await check('manual', true); reply({ ok: true });
    } else if (msg.type === 'refresh') {
      await check('popup'); reply({ ok: true });
    }
  })().catch(e => reply({ ok: false, error: String(e.message || e) }));
  return true;
});
