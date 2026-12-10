'use strict';
const API = 'https://api.github.com/repos/kw15-bot/geoplot_scheduledQuery';
const $ = s => document.querySelector(s);
const fmt = iso => iso ? new Date(iso).toLocaleString('ja-JP', { hour12: false }) : '—';
const ask = msg => new Promise(res => chrome.runtime.sendMessage(msg, res));

async function draw(){
  const s = await chrome.storage.local.get(null);
  $('#login').textContent = s.hasSub ? 'ログイン中' : 'ログインしていない';
  $('#exp').textContent = s.subExpires ? fmt(s.subExpires) : (s.hasSub ? 'ブラウザを閉じるまで' : '—');
  $('#sent').textContent = fmt(s.lastSentAt);
  $('#result').textContent = (s.lastResult || '—') + (s.lastError ? ': ' + s.lastError : '');
  $('#result').className = s.lastError ? 'err' : '';
  $('#setup').open = !(s.pat && s.keyRaw);
  // 最後の受け取り(weibo-cookie-push.yml)の結果。失敗 = パスワード違い・ログインが切れている cookie
  if (s.pat) {
    try {
      const r = await fetch(API + '/actions/workflows/weibo-cookie-push.yml/runs?per_page=1',
        { headers: { 'Authorization': 'Bearer ' + s.pat, 'Accept': 'application/vnd.github+json' } });
      const run = r.ok && (await r.json()).workflow_runs[0];
      $('#run').textContent = !run ? '—' : (run.status !== 'completed' ? '処理中' :
        run.conclusion === 'success' ? '成功' : '失敗(パスワード違いか、cookie が使えない)') + '・' + fmt(run.created_at);
      $('#run').className = run && run.conclusion && run.conclusion !== 'success' ? 'err' : '';
    } catch (e) { $('#run').textContent = '確かめられなかった'; }
  } else $('#run').textContent = '—';
}

$('#send').onclick = async () => { $('#send').disabled = true; await ask({ type: 'send' }); $('#send').disabled = false; draw(); };
$('#save').onclick = async () => {
  $('#saved').textContent = '保存中…';
  const r = await ask({ type: 'save', pat: $('#pat').value, password: $('#pw').value });
  $('#pat').value = $('#pw').value = '';
  $('#saved').textContent = r && r.ok ? '保存した' : '失敗: ' + (r && r.error);
  draw();
};
ask({ type: 'refresh' }).then(draw);
draw();
