'use strict';
/* VRChat 画面配信 — UI。依存ライブラリなし。状態はサーバー(エンジン)が持ち、ここは表示と操作だけを担う。 */

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const TOKEN = $('meta[name="vs-token"]').content;

const PRESET_NAMES = { auto: '自動', recommended: '標準(1080p)', compat: '互換性優先', quality: '高画質', custom: 'カスタム' };
const PRESET_DESC = {
  recommended: '遅延が小さめです。見る人 1 人ごとに、上り約 6 Mbps を使います。映らないときは「互換性優先」に。',
  compat: 'Quest・遅い回線・古い PC でも映りやすい、最初の設定です。見る人 1 人ごとに、上り約 3 Mbps を使います。',
  quality: '上り回線に余裕があるとき向け。見る人 1 人ごとに、上り約 16 Mbps を使います。VRChat での再生は、まだ確かめていません。',
  custom: '下の項目を、自分で細かく決めます。',
  auto: 'PC の重さに合わせて、1080p・60fps〜720p・30fps の間で上げ下げします(変えるとき、1〜2 秒止まります)。映らないときは「互換性優先」に。',
};

/** 画質の目安。画質は「1 画素・1 フレームあたりのビットレート」で決まる(fps を 2 倍にすると、同じ画質には約 2 倍が必要)。 */
function qualityLevel(v) {
  const h = v.height || 1080, w = Math.round(h * 16 / 9);
  const bpp = (v.bitrate_kbps * 1000) / v.fps / (w * h);
  const perFrame = Math.round(v.bitrate_kbps / v.fps);
  if (bpp < 0.07) return { label: 'やや荒い', perFrame };
  if (bpp < 0.12) return { label: '標準', perFrame };
  return { label: '高い', perFrame };
}
const LINK_LABELS = {
  public_hls: 'インターネット(HLS)',
  public_rtsp: 'インターネット(RTSP・低遅延)',
  lan_hls: '同じ LAN(HLS)',
  lan_rtsp: '同じ LAN(RTSP・低遅延)',
  local_hls: 'この PC のみ(HLS)',
  local_rtsp: 'この PC のみ(RTSP)',
};
const MORE_ORDER = ['public_hls', 'lan_hls', 'lan_rtsp', 'local_hls', 'local_rtsp'];

let state = null;          // サーバーの状態
let devices = null;        // デバイス一覧
let sessions = null;       // 音を出しているアプリの一覧(待機中のミキサー用)
let settings = null;       // 編集中の設定
let copiedUntil = 0;       // 「コピーしました」を出す期限
let autoCopied = '';       // 自動コピー済みのリンク
let failures = 0;
let saveTimer = null;
let lastWindowsFetch = 0;
let userTouchedSettings = false;

/* ---------------- 通信 ---------------- */
async function api(path, body) {
  const opt = { headers: { 'X-Token': TOKEN } };
  if (body !== undefined) {
    opt.method = 'POST';
    opt.headers['Content-Type'] = 'application/json';
    opt.body = JSON.stringify(body);
  }
  const r = await fetch(path, opt);
  const data = await r.json().catch(() => ({}));
  if (!r.ok && !data.error) data.error = `HTTP ${r.status}`;
  data._status = r.status;
  return data;
}

function scheduleSave() {
  userTouchedSettings = true;
  clearTimeout(saveTimer);
  saveTimer = setTimeout(async () => {
    try {
      const res = await api('/api/settings', { settings });
      if (res.settings) settings = { ...settings, ...res.settings };
      else if (res.error && res._status !== 409) toastErr(res.error);          // 409 = 配信中(設定はロックされている。ここでは知らせない)
    } catch { toast('設定を保存できませんでした'); }
  }, 250);
}

/** 低遅延(Pinggy)・TopazChat の設定は画面から隠し、Cloudflare 経路のみに絞る。画質は選択可能(既定は高画質 1080p 60fps)。 */
function forceSimpleSettings() {
  if (!settings || !state || state.phase !== 'idle') return;
  let changed = false;
  if (settings.rtsp_tunnel) { settings.rtsp_tunnel = false; changed = true; }
  if (settings.topaz) { settings.topaz = false; changed = true; }
  if (changed) scheduleSave();
}

/* ---------------- ユーティリティ ---------------- */
function fmtTime(sec) {
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  const mm = String(m).padStart(2, '0'), ss = String(s).padStart(2, '0');
  return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

/** ラジオのグループ: 矢印キーで移動でき、選んでいるものだけが Tab で止まる(WAI-ARIA の作法)。 */
function bindRadioGroup(group) {
  group.addEventListener('keydown', e => {
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
    if (!step) return;
    const items = $$('[role="radio"]', group).filter(b => !b.hidden && !b.disabled);
    const i = items.indexOf(document.activeElement);
    if (i < 0 || !items.length) return;
    e.preventDefault();
    const next = items[(i + step + items.length) % items.length];
    next.focus(); next.click();
  });
}
function syncRoving(group) {
  const items = $$('[role="radio"]', group);
  const on = items.find(b => b.getAttribute('aria-checked') === 'true') || items[0];
  items.forEach(b => { b.tabIndex = b === on ? 0 : -1; });
}

/** select の中身を、変わったときだけ入れ替える(開いている選択肢を閉じないため)。 */
function setOptions(sel, options, value) {
  const key = JSON.stringify(options);
  if (sel.dataset.opts !== key && document.activeElement !== sel) {          // 選んでいる最中は、入れ替えない(閉じたり、位置が飛んだりしないように)
    sel.replaceChildren(...options.map(o => new Option(o.label, o.value)));
    sel.dataset.opts = key;
  }
  if (document.activeElement !== sel) sel.value = String(value);
}

/** 「取り込む音」の選択肢(「音声」のページ)。 */
function audioOptions() {
  const music = settings && settings.source === 'music' && devices && devices.apps && devices.apps.length;
  const win = settings && settings.source === 'window' && devices && devices.apps && devices.apps.length;
  const mixed = settings && settings.source === 'monitor' && devices && devices.apps && devices.apps.length;
  const opts = [{ value: devices ? devices.auto_audio : '__auto__',
                 label: music ? '自動(Spotify の音だけ)' : win ? '自動(選んだウィンドウのアプリの音だけ)' : mixed ? '自動(アプリごとの音を混ぜる)' : '自動(PC の音・ゲーム等)' },
                { value: '', label: 'なし' }];
  if (devices) {
    (devices.apps || []).forEach(d => opts.push({ value: d.id, label: d.label }));
    devices.loopbacks.forEach(d => opts.push({ value: d.id, label: `PC の音: ${d.label}` }));
    devices.inputs.forEach(d => opts.push({ value: d.id, label: `入力デバイス: ${d.label}` }));
  }
  return opts;
}

/** 音の大きさ(dBFS)→ メーターの幅(%)と色。OBS と同じ区切り: ~-20 緑 / -20~-9 黄 / -9~ 赤(音割れが近い)。 */
function levelView(db) {
  if (db == null) return { pct: 0, cls: 'lv-green' };
  const pct = Math.max(0, Math.min(100, ((db + 60) / 60) * 100));
  return { pct, cls: db > -9 ? 'lv-red' : db > -20 ? 'lv-yellow' : 'lv-green' };
}
const fmtVol = v => (v <= 0 ? '-∞ dB' : `${(20 * Math.log10(v / 100)).toFixed(1)} dB`);

/** アプリごとのミキサーを描く(行は作り直さず、値だけ更新する。操作中のスライダーは動かさない)。 */
function renderMixer(listEl, apps, live) {
  const sig = apps.map(a => a.key).join('|');
  if (listEl.dataset.sig !== sig) {
    listEl.dataset.sig = sig;
    listEl.replaceChildren(...apps.map(a => {
      const row = document.createElement('div');
      row.className = 'mix-row';
      row.dataset.key = a.key;
      row.dataset.exe = a.exe;
      row.innerHTML = '<span class="mix-name"></span><input class="mix-slider" type="range" min="0" max="150" step="1" aria-label="音量">' +
                      '<span class="mix-db"></span><button type="button" class="mix-mute" aria-pressed="false" title="ミュート" aria-label="ミュート"><svg class="ico"><use href="#i-speaker"/></svg></button>' +
                      '<span class="mix-meter"><i></i><b></b></span>';
      const slider = row.querySelector('.mix-slider');
      slider.addEventListener('input', () => {
        slider.setAttribute('aria-valuetext', fmtVol(+slider.value));
        slider.style.setProperty('--p', (slider.value / 1.5) + '%');
        row.querySelector('.mix-db').textContent = fmtVol(+slider.value);
        sendMix(row.dataset.exe, { vol: +slider.value });
      });
      row.querySelector('.mix-mute').addEventListener('click', e => {
        const on = e.currentTarget.getAttribute('aria-pressed') !== 'true';
        e.currentTarget.setAttribute('aria-pressed', String(on));
        e.currentTarget.querySelector('use').setAttribute('href', on ? '#i-speaker-off' : '#i-speaker');
        row.classList.toggle('muted', on);
        sendMix(row.dataset.exe, { mute: on });
      });
      return row;
    }));
  }
  apps.forEach(a => {
    const row = listEl.querySelector(`.mix-row[data-key="${CSS.escape(a.key)}"]`);
    if (!row) return;
    row.querySelector('.mix-name').textContent = a.name;
    const slider = row.querySelector('.mix-slider');
    if (document.activeElement !== slider) slider.value = a.vol;
    slider.setAttribute('aria-label', `${a.name} の音量`);
    slider.setAttribute('aria-valuetext', fmtVol(+slider.value));
    slider.style.setProperty('--p', (slider.value / 1.5) + '%');
    row.querySelector('.mix-db').textContent = fmtVol(+slider.value);
    const mute = row.querySelector('.mix-mute');
    mute.setAttribute('aria-pressed', String(a.mute));
    mute.setAttribute('aria-label', a.mute ? `${a.name} のミュートを解除` : `${a.name} をミュート`);
    mute.title = a.mute ? 'ミュートを解除' : 'ミュート';
    mute.querySelector('use').setAttribute('href', a.mute ? '#i-speaker-off' : '#i-speaker');
    row.classList.toggle('muted', a.mute);
    const lv = levelView(a.level_db);
    const bar = row.querySelector('.mix-meter i');
    bar.style.width = lv.pct + '%';
    bar.className = lv.cls;
    row.querySelector('.mix-meter b').style.left = (a.peak_db == null ? 0 : levelView(a.peak_db).pct) + '%';
  });
}

let mixTimers = {};
function sendMix(exe, patch) {
  const cur = (settings.mix = settings.mix || {});
  const k = exe.toLowerCase();
  cur[k] = { vol: 100, mute: false, ...(cur[k] || {}), ...patch };
  clearTimeout(mixTimers[k]);
  mixTimers[k] = setTimeout(() => api('/api/mixer', { exe, ...patch }), patch.vol != null ? 60 : 0);
}

/** ホームの行に出す、短い画質の説明(ビットレートは、画質のページで見られる)。 */
function qualityShort(preset) {
  const p = (devices && devices.presets && devices.presets[preset]) || settings;
  if (!p) return '';
  return `${p.height ? p.height + 'p' : '元のサイズ'} · ${p.fps}fps`;
}

function qualityText(preset) {
  const p = (devices && devices.presets && devices.presets[preset]) || null;
  const v = p || settings;
  if (!v) return '';
  const h = v.height ? `${v.height}p` : '元のサイズ';
  return `${h} · ${v.fps}fps · ${(v.bitrate_kbps / 1000).toFixed(1)} Mbps`;
}

function audioLabel(value) {
  if (!devices) return '自動';
  if (value === devices.auto_audio) {
    const apps = devices.apps && devices.apps.length;
    if (apps && settings && settings.source === 'music') return 'Spotify の音だけ · 自動';
    if (apps && settings && settings.source === 'window') return 'ウィンドウのアプリの音だけ · 自動';
    if (apps && settings && settings.source === 'monitor') return 'アプリごとの音を混ぜる · 自動';
    return 'PC の音(ゲーム等)· 自動';
  }
  const pick = (devices.apps || []).find(d => d.id === value);
  if (pick) return pick.label;
  if (value === '') return 'なし';
  const hit = [...(devices.apps || []), ...devices.loopbacks, ...devices.inputs].find(d => d.id === value);
  return hit ? hit.label : '選択したデバイス';
}

function shareText() {
  // 短く(狭い画面でも、切れないように): 公開先を、+ でつなぐ
  const parts = [];
  if (settings.tunnel) parts.push('インターネット');
  if (settings.rtsp_tunnel) parts.push('低遅延');
  if (settings.topaz) parts.push('TopazChat');
  if (settings.lan) parts.push('LAN');
  if (!parts.length) return 'この PC のみ';
  return parts.length > 2 ? `${parts[0]} ほか ${parts.length - 1} か所` : parts.join(' + ');      // 3 つ以上は、まとめる(詳しくは、「公開」のページ)
}

function mainLink() {
  const u = state.urls || {};
  if (settings.tunnel) {
    if (u.public_hls) return { key: 'public_hls', url: u.public_hls, scope: 'internet' };
    // Cloudflare のリンクが出ないときは、代わりに用意した TopazChat のリンク(インターネット越しに見られる)
    if (u.topaz_rtsp && (state.topaz || {}).auto) return { key: 'topaz_rtsp', url: u.topaz_rtsp, scope: 'topaz' };
    if (state.tunnel === 'failed') {
      const k = u.lan_hls ? 'lan_hls' : 'local_hls';
      return { key: k, url: u[k], scope: u.lan_hls ? 'lan' : 'local' };
    }
    return { pending: true };
  }
  const k = u.lan_hls ? 'lan_hls' : 'local_hls';
  return u[k] ? { key: k, url: u[k], scope: u.lan_hls ? 'lan' : 'local' } : { pending: true };
}


/* ---------------- 画面の移動(ナビゲーション)---------------- */
const PAGES = ['home', 'settings', 'quality', 'video', 'window', 'privacy', 'record', 'hotkeys', 'audio', 'share', 'profiles', 'music', 'parts', 'diag', 'help', 'links', 'youtube'];
const SETTING_PAGES = ['quality', 'video', 'window', 'privacy', 'record', 'hotkeys', 'audio', 'share', 'profiles', 'music', 'parts', 'diag', 'help', 'youtube'];
const isWide = () => window.matchMedia('(min-width: 860px)').matches;
let route = 'home';
let routeStack = [];
let navDirection = 'fwd';

function parseRoute() {
  const h = (location.hash || '#/').replace(/^#/, '');
  const parts = h.split('/').filter(Boolean);
  if (!parts.length) return 'home';
  if (parts[0] === 'links') return 'links';
  if (parts[0] === 'settings') {
    if (!parts[1]) return isWide() ? 'quality' : 'settings';
    return SETTING_PAGES.includes(parts[1]) ? parts[1] : 'settings';
  }
  return 'home';
}
function parentOf(r) { return r === 'home' ? null : (r === 'settings' || r === 'links') ? 'home' : (isWide() ? 'home' : (r === 'audio' && routeStack[routeStack.length - 2] === 'home' ? 'home' : 'settings')); }
function titleOf(r) { const el = $(`#page-${r}`); return el ? el.dataset.title : ''; }

function applyRoute() {
  const next = parseRoute();
  // 進む / 戻るの向き(履歴の 1 つ前に戻ったら「戻る」)
  if (routeStack.length >= 2 && routeStack[routeStack.length - 2] === next) { routeStack.pop(); navDirection = 'back'; }
  else if (routeStack[routeStack.length - 1] !== next) { routeStack.push(next); navDirection = 'fwd'; if (routeStack.length > 40) routeStack.shift(); }
  const changed = next !== route;
  route = next;
  $('#app').dataset.route = route;
  PAGES.forEach(r => { const el = $(`#page-${r}`); if (el) el.hidden = r !== route; });
  const page = $(`#page-${route}`);
  if (changed && page) {
    page.classList.remove('enter-fwd', 'enter-back');
    void page.offsetWidth;
    page.classList.add(navDirection === 'back' ? 'enter-back' : 'enter-fwd');
    $('#main').scrollTop = 0;
  }
  // ナビゲーションバー: 戻る(前のページの名前つき)/ タイトル / 設定
  const wide = isWide();
  let prev = routeStack.length >= 2 ? routeStack[routeStack.length - 2] : parentOf(route);
  if (!['home', 'settings', 'links'].includes(prev)) prev = parentOf(route);
  const showBack = !wide && route !== 'home';
  $('#nav-back').hidden = !showBack;
  $('#nav-back-label').textContent = showBack ? (titleOf(prev || parentOf(route)) || '戻る') : '';
  // WCAG 2.5.3: 読み上げの名前に、見えている文字を含める(音声操作で、見えている名前を言っても押せるように)
  $('#nav-back').setAttribute('aria-label', showBack ? `${$('#nav-back-label').textContent} に戻る` : '戻る');
  $('#nav-settings').hidden = wide || route !== 'home';
  $('#nav-title').textContent = route === 'home' ? 'VRChat 画面配信' : titleOf(route);
  // サイドバー(広い画面)
  $$('.side-item').forEach(a => {
    const on = a.dataset.route === route || (a.dataset.route === 'home' && (route === 'links'));
    a.classList.toggle('active', on);
    if (on) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  });
  updateNavbarShadow();
  if (changed) {
    if (route === 'parts') refreshComponents();
    if (route === 'youtube') refreshYt();
    if (route === 'audio') loadQuietDevices();
    if (route === 'diag') { lastLogSig = ''; if (state) renderLog(); }
    if (state && settings) render();
    $('#main').focus({ preventScroll: true });
  }
}
function go(r) { location.hash = r === 'home' ? '#/' : r === 'links' ? '#/links' : r === 'settings' ? '#/settings' : `#/settings/${r}`; }
function goBack() {
  const prev = routeStack.length >= 2 ? routeStack[routeStack.length - 2] : null;
  if (prev && ['home', 'settings', 'links'].includes(prev)) history.back();
  else go(parentOf(route) || 'home');
}
function updateNavbarShadow() {
  const st = $('#main').scrollTop;
  $('#navbar').classList.toggle('scrolled', st > 28);
}
$('#main').addEventListener('scroll', updateNavbarShadow, { passive: true });
$('#nav-back').addEventListener('click', goBack);
$('#nav-settings').addEventListener('click', () => go('settings'));
window.addEventListener('hashchange', applyRoute);
window.addEventListener('resize', () => { if (route === 'settings' && isWide()) go('quality'); else applyRoute(); });
document.addEventListener('keydown', e => {
  const t = e.target;
  const typing = t && (t.tagName === 'INPUT' || t.tagName === 'SELECT' || t.tagName === 'TEXTAREA');
  if (route !== 'home' && !isWide() && ((e.key === 'Escape' && !typing) || (e.altKey && e.key === 'ArrowLeft'))) { e.preventDefault(); goBack(); }
});

/** 操作の確認を、邪魔にならない短い表示(トースト)で伝える。
 *  失敗の知らせ(error)は、読み終わるまで消さない(長い文ほど長く出す)。閉じるボタンも付ける。 */
let toastTimer = null;
function toast(msg, opts) {
  const error = !!(opts && opts.error);
  const el = $('#toast');
  const text = String(msg || '');
  el.hidden = false;
  el.textContent = text;
  el.classList.toggle('error', error);
  el.setAttribute('role', error ? 'alert' : 'status');
  if (error) {
    const x = document.createElement('button');
    x.type = 'button';
    x.className = 'toast-close';
    x.textContent = '×';
    x.setAttribute('aria-label', 'この知らせを閉じる');
    x.addEventListener('click', () => { clearTimeout(toastTimer); el.hidden = true; });
    el.appendChild(x);
  }
  el.style.animation = 'none'; void el.offsetWidth; el.style.animation = '';
  clearTimeout(toastTimer);
  const ms = error ? Math.max(6000, text.length * 120) : Math.max(2200, Math.min(8000, text.length * 90));
  toastTimer = setTimeout(() => { el.hidden = true; }, ms);
}
function toastErr(msg) { toast(msg, { error: true }); }

/* ---------------- 描画 ---------------- */
let prevPhase = 'idle';
function render() {
  if (!state || !settings) return;
  const phase = state.phase;
  const idle = phase === 'idle';
  const live = phase === 'live';
  if (phase !== prevPhase) {
    // S9: 配信が自動で止まったら、どのページを見ていても、音とトーストで知らせる(VR の中でも気づけるように)
    if (prevPhase === 'live' && idle && state.error) { playChime('warn'); toastErr(state.error); }
    if (!live) { dropHist = []; lastControlSeq = null; }          // 前の配信の、欠けの履歴・操作の通知を、次の配信に持ち越さない
    // 配信が始まったら、ホームのリンクを先頭に見せる(段階的開示)
    if (live || idle) { if (route === 'home') $('#main').scrollTop = 0; }
    prevPhase = phase;
  }

  $('#view-idle').hidden = !(idle || phase === 'starting' || phase === 'stopping') || live;
  $('#view-live').hidden = !live;
  $('#about-version').textContent = state.version;
  $('#ffmpeg-missing').hidden = state.ffmpeg_ok !== false;

  renderIdle(phase);
  renderAppUpdate(phase);
  if (live) renderLive();
  renderAdvanced(phase);
  renderAudioPage(phase);
  renderYouTube();
  renderSummaries();
  renderActionBar(phase);
  renderLog();
}

function renderIdle(phase) {
  const err = $('#idle-error');
  if (state.error && phase === 'idle') {
    err.textContent = state.error;
    err.hidden = false;
  } else {
    err.hidden = true;
  }
  $('#idle-error-actions').hidden = err.hidden;
  const homeNav = document.querySelector('.side-item[data-route="home"]');
  if (homeNav) homeNav.classList.toggle('has-error', !err.hidden);

  const isTest = settings.source === 'test';
  $('#seg-source').hidden = isTest;
  $('#test-chip').hidden = !isTest;
  $$('#seg-source button').forEach(b => b.setAttribute('aria-checked', String(!isTest && b.dataset.source === settings.source)));

  const isMusic = settings.source === 'music';
  const isPhone = settings.source === 'phone';
  $('#music-block').hidden = !isMusic;
  $('#music-note').hidden = !isMusic;
  $('#btn-sound-settings').hidden = !isMusic;
  $('#idle-title').textContent = isMusic ? 'VRChat で音楽を流す' : isPhone ? 'VRChat にスマホカメラを映す' : 'VRChat に画面を映す';
  document.title = 'VRChat 画面配信';
  if (isMusic) {
    const m = state.music || {};
    const now = $('#music-now');
    if (m.track) now.textContent = m.track;
    else if (m.spotify) now.textContent = 'Spotify は起動中です。再生すると、曲名が表示されます。';
    else if (settings.music_source === 'spotify') now.textContent = 'Spotify(デスクトップ版)が見つかりません。起動して再生すると、曲名が表示されます。';
    else now.textContent = 'Spotify・Apple Music などで再生すると、配信に曲名とジャケットが映ります。';
  }
  const mons = devices ? devices.monitors : [];
  $('#field-monitor').hidden = isTest || settings.source !== 'monitor' || mons.length < 2;
  $('#field-window').hidden = isTest || settings.source !== 'window';
  $('#window-note').hidden = $('#field-window').hidden;
  $('#monitor-note').hidden = isTest || settings.source !== 'monitor';
  $('#phone-note').hidden = isTest || !isPhone;
  // スマホのブラウザは、安全な接続(https)でないとカメラを使えない。開始する前に、公開の設定が要ることを知らせる
  const pn = $('#phone-note');
  if (!pn.dataset.base) pn.dataset.base = pn.textContent;
  pn.textContent = settings.tunnel ? pn.dataset.base
    : '「スマホ」を使うには、先に「公開」で「インターネットに公開」をオンにしてください(カメラには https が要ります)。';
  pn.classList.toggle('warn-text', !settings.tunnel);
  $('#source-group').hidden = ['#field-monitor', '#field-window', '#music-block'].every(id => $(id).hidden);
  setOptions($('#sel-monitor'), mons.map(m => ({ value: m.index, label: m.label })), settings.monitor_index);

  const wins = devices ? devices.windows : [];
  const wopts = wins.length ? wins.map(w => ({ value: w.hwnd, label: w.title })) : [{ value: 0, label: '映せるウィンドウがありません' }];
  const cur = wins.some(w => w.hwnd === settings.window_hwnd) ? settings.window_hwnd : (wins[0] ? wins[0].hwnd : 0);
  if (settings.window_hwnd !== cur && settings.source === 'window') {
    settings.window_hwnd = cur;
    const w = wins.find(x => x.hwnd === cur);
    settings.window_title = w ? w.title : '';
  }
  setOptions($('#sel-window'), wopts, settings.window_hwnd);
  $('#liveswitch-group').hidden = isTest || settings.source !== 'monitor';
  $('#set-liveswitch').checked = !!settings.live_switch;
  $('#btn-refresh-windows').hidden = $('#field-window').hidden;
  $('#window-blocked-note').hidden = !(!isTest && settings.source === 'window' && !settings.window_hwnd && !canWaitForWindow());      // 選択を直したあとで、判断する

  const q = settings.preset === 'custom' ? `カスタム · ${qualityShort('custom')}` : settings.preset === 'auto' ? '自動 · PC の重さに合わせる'
    : `${PRESET_NAMES[settings.preset]} · ${qualityShort(settings.preset)}`;
  $('#sum-quality-label').textContent = isMusic ? '映像' : '画質';
  $('#sum-quality').textContent = isMusic ? 'ジャケット・曲名・歌詞(約 1.2Mbps)' : q;
  $('#sum-audio').textContent = audioLabel(settings.audio_device);
  $('#sum-share').textContent = shareText();
  syncRoving($('#seg-source'));
  renderFeatureChips();
}

/** 待機中のホームに、オンになっている補助機能を、小さく出す(録画の切り忘れ・補正の戻し忘れに気づける)。 */
function fxChanged() { return FX.some(([, key, def]) => settings[key] != null && settings[key] !== def); }
function renderFeatureChips() {
  const items = [];
  if (settings.record) items.push(['録画オン', 'record']);
  if (settings.replay_seconds) items.push([`リプレイ ${settings.replay_seconds} 秒`, 'record']);
  if (settings.source !== 'music' && fxChanged()) items.push(['映像を補正中', 'video']);
  const hk = Object.keys(settings.hotkeys || {}).length;
  if (hk) items.push([`ホットキー ${hk} 件`, 'hotkeys']);
  if (settings.blackout && (settings.blackout_rules || []).length) items.push(['自動ブラックアウト', 'privacy']);
  const box = $('#feature-chips');
  const sig = JSON.stringify(items);
  if (box.dataset.sig !== sig) {
    box.dataset.sig = sig;
    box.replaceChildren(...items.map(([txt, page]) => {
      const a = document.createElement('a');
      a.className = 'chip link'; a.href = `#/settings/${page}`; a.textContent = txt;
      return a;
    }));
  }
  box.hidden = items.length === 0;
}
function canWaitForWindow() { return settings.window_follow !== false && (settings.window_rules || []).length > 0; }       // 追いかけるルールがあれば、ウィンドウがなくても始められる

function renderLive() {
  const st = state;
  $('#live-time').textContent = fmtTime(st.elapsed || 0);
  const np = $('#live-nowplaying');
  np.hidden = settings.source !== 'music';
  if (!np.hidden) {
    const m = st.music || {};
    const appTag = m.app ? ` [${m.app}]` : '';
    np.textContent = m.track ? `♪ ${m.track}${m.status === 'Paused' ? '(一時停止中)' : ''}${appTag}` : '♪ 曲名を待っています…';
  }
  const ly = $('#live-lyrics');
  // 歌詞が取れない曲(見つからない・時刻つきでない)は、何も出さない。探している間と、通信の失敗だけ知らせる
  const lyText = { loading: '歌詞を探しています…', synced: '歌詞: 再生位置に合わせて表示します',
                   error: '歌詞: 取得できませんでした(インターネット接続を確認してください)' };
  const lyState = st.music && st.music.lyrics;
  ly.hidden = settings.source !== 'music' || !lyText[lyState];
  const off = (st.music && st.music.lyric_offset) || 0;
  if (!ly.hidden) ly.textContent = lyText[lyState] + (lyState === 'synced' && off ? `(この曲は ${Math.abs(off).toFixed(1)} 秒${off > 0 ? '遅らせて' : '早めて'}います)` : '');
  $('#lyric-adjust').hidden = ly.hidden || lyState !== 'synced';     // 歌詞が歌とずれる曲を、その場で直す(曲ごとに覚える)
  const hasWarn = Object.keys(st.warnings || {}).length > 0;
  $('.status').classList.toggle('warn', hasWarn);
  $('#live-title').textContent = hasWarn ? '配信中(注意があります)' : '配信中';

  const link = mainLink();
  const box = $('#link-box'), input = $('#link-main'), note = $('#link-note');
  if (link.pending) {
    box.classList.remove('ready');
    input.value = '';
    input.placeholder = 'リンクを準備しています…';
    note.textContent = (st.warnings || {}).tunnel
      ? `リンクができるのを待っています。${st.warnings.tunnel}`
      : 'インターネットから見られるか確かめています(10〜20 秒)。リンクが出てから貼ってください。';
  } else {
    box.classList.add('ready');
    if (document.activeElement !== input) input.value = link.url || '';
    // S11: 「貼る → 再生」の手順を、ここに書く(1 行に 1 つ。順番が、ひと目でわかるように)
    note.textContent = '① ワールドの動画プレイヤー(AVPro 対応)の URL 欄を開く\n② リンクを貼る(Ctrl+V)\n③ 再生する(Enter)\n' + {
      internet: 'インターネット越しの友人も見られます。',
      topaz: 'インターネット越しの友人も見られます。Cloudflare のリンクが出ないため、代わりの TopazChat のリンク(720p)です。',
      lan: '同じ LAN の人だけが見られます。',
      local: 'この PC でのみ見られます。',
    }[link.scope];
    // 配信を始めて最初のリンクは、自動でコピーする(操作を減らすため)
    const sig = `${link.key}:${link.url}`;
    if (autoCopied !== sig) {
      autoCopied = sig;
      api('/api/copy', { key: link.key }).then(r => { if (r.ok) { copiedUntil = Date.now() + 3000; toast('リンクをコピーしました'); } });
    }
  }
  renderRotate();
  renderRtsp(st);
  renderLiveWindow(st);
  renderPhoneCam(st);
  renderLiveControls(st);
  $('#hk-warn').hidden = !Object.keys((st.hotkeys || {}).errors || {}).length;
  renderLiveSelftest(st);
  renderFollowChip(st);
  renderWorld(st);
  renderTunnelEvent(st);
  renderTopaz(st);
  $('#viewer-note').hidden = link.scope === 'local' && !settings.rtsp_tunnel && !settings.topaz;
  const inline = $('#btn-copy-inline');
  inline.hidden = !!link.pending;
  $('#btn-reveal-link').hidden = !!link.pending;
  inline.textContent = Date.now() < copiedUntil ? '✓ コピー済み' : 'コピー';

  // 音声(受動的な状態表示)
  const a = st.audio || {};
  const meter = $('#meter-bar');
  const audioText = $('#audio-text');
  meter.parentElement.hidden = a.mode === 'none';    // 音声がないときは、空の音量計を出さない
  if (a.mode === 'none') {
    audioText.textContent = '音声なし';
    meter.style.width = '0';
  } else if (a.mode === 'tone') {
    audioText.textContent = a.device;
    meter.style.width = '0';
  } else {
    const lv = a.level_db;
    const pct = lv == null ? 0 : Math.max(0, Math.min(100, ((lv + 60) / 60) * 100));
    meter.style.width = pct + '%';
    meter.className = levelView(lv).cls;
    audioText.textContent = a.app_state === 'waiting' ? `${a.device}(アプリが起動していません)`
      : lv == null ? `${a.device}(いま音は出ていません)` : `${a.device}`;
  }

  // PC では鳴らさない(アプリの音を取り込んでいるときだけ出す)
  const q = st.quiet || {};
  $('#quiet-row').hidden = a.mode !== 'app';
  if (document.activeElement !== $('#live-quiet')) $('#live-quiet').checked = q.mode !== 'off';
  $('#quiet-text').textContent = q.mode === 'off' ? 'PC でも鳴らしています'
    : q.on ? `PC では鳴らしていません(VRChat の中で聞けます・移した先: ${q.device})` : (q.reason || '確認しています…');

  // 警告(理由と対処を一行で)
  const box2 = $('#live-warnings');
  const keys = Object.keys(st.warnings || {});
  const sig2 = JSON.stringify(st.warnings);
  if (box2.dataset.sig !== sig2) {
    box2.dataset.sig = sig2;
    box2.replaceChildren(...keys.map(k => {
      const div = document.createElement('div');
      div.className = 'notice warn';
      div.setAttribute('role', 'status');
      const msg = document.createElement('span');
      msg.className = 'msg';
      msg.textContent = st.warnings[k];
      div.append(msg);
      if (['url_changed', 'rtsp_url_changed', 'encoder', 'audio'].includes(k)) {
        const x = document.createElement('button');
        x.type = 'button'; x.className = 'x'; x.textContent = '×'; x.setAttribute('aria-label', 'この通知を閉じる');
        x.onclick = () => api('/api/dismiss', { key: k });
        div.append(x);
      }
      return div;
    }));
  }

  // ほかのリンク
  const list = $('#more-list');
  const urls = st.urls || {};
  const sig3 = JSON.stringify(urls);
  if (list.dataset.sig !== sig3) {
    list.dataset.sig = sig3;
    list.replaceChildren(...MORE_ORDER.filter(k => urls[k] && k !== link.key).map(k => {
      const row = document.createElement('div');
      row.className = 'link-item';
      const meta = document.createElement('div');
      meta.className = 'meta';
      meta.innerHTML = '<div class="name"></div><span class="url"></span>';
      meta.querySelector('.name').textContent = LINK_LABELS[k];
      meta.querySelector('.url').textContent = urls[k];
      const b = document.createElement('button');
      b.type = 'button'; b.className = 'btn small'; b.textContent = 'コピー';
      b.onclick = async () => { const r = await api('/api/copy', { key: k }); b.textContent = r.ok ? '✓ コピー済み' : '失敗'; if (r.ok) toast('リンクをコピーしました'); else toastErr(r.error || 'コピーできませんでした'); setTimeout(() => (b.textContent = 'コピー'), 1800); };
      row.append(meta, b);
      return row;
    }));
    $('#more-links-row').hidden = !list.children.length;
  }
}

/** 低遅延リンク(Pinggy)。無料枠は 60 分で切れて、リンクが変わる。残り時間を見せ、変わったら、新しいリンクを自動でコピーする。 */
let lastRtspChanges = 0;
function renderRtsp(st) {
  const card = $('#rtsp-card');
  const rt = st.rtsp_tunnel || {};
  const on = !!settings.rtsp_tunnel && st.phase === 'live';
  card.hidden = !on;
  if (!on) { lastRtspChanges = 0; return; }
  const url = (st.urls || {}).public_rtsp || '';
  const box = $('#rtsp-box'), input = $('#link-rtsp'), note = $('#rtsp-note');
  box.classList.toggle('ready', !!url);
  if (document.activeElement !== input) input.value = url;
  input.placeholder = rt.state === 'failed' ? '接続できませんでした' : '低遅延リンクを準備しています…';
  $('#btn-copy-rtsp').hidden = !url;
  if (url) {
    const m = Math.floor((rt.expires_in || 0) / 60), s = (rt.expires_in || 0) % 60;
    const left = m >= 1 ? `あと約 ${m} 分` : `あと ${s} 秒`;
    note.textContent = `約 0.5 秒の遅れ。${left}で、リンクが変わります(変わったら、貼り直しが必要です)。`;
  } else if (rt.state === 'failed') {
    note.textContent = 'インターネットのリンク(上)は、そのまま使えます。';
  } else {
    note.textContent = 'Pinggy に接続しています。数秒〜数十秒かかります。';
  }
  // 60 分ごとの再接続で、リンクが変わった: 新しいリンクを、自動でコピーして知らせる
  if (rt.changes > lastRtspChanges && rt.changes > 1 && url) {
    api('/api/copy', { key: 'public_rtsp' }).then(r => toast(r.ok ? '低遅延リンクが変わりました。新しいリンクをコピーしました' : '低遅延リンクが変わりました'));
  }
  lastRtspChanges = rt.changes || 0;
}

/** 回線テストの表示。 */
function renderSpeed() {
  const sp = (state && state.speedtest) || {};
  const idle = state && state.phase === 'idle';
  $('#btn-speed').disabled = !idle || !!sp.running;
  $('#btn-speed').textContent = sp.running ? '測定中…' : '測る';
  const status = $('#speed-status');
  if (sp.running) status.textContent = '測っています…(約 5 秒)';
  else if (sp.done && sp.ok) status.textContent = `上り ${sp.up_mbps} Mbps / インターネットまで ${Math.round(sp.rtt_ms)} ms`;
  else if (sp.done) status.textContent = sp.error || '測れませんでした';
  else status.textContent = '上りの速さを測って、おすすめの画質を調べます';
  const rec = sp.recommendation;
  const box = $('#speed-result');
  box.hidden = !rec;
  if (rec) {
    box.dataset.level = rec.level;
    $('#speed-rec').textContent = rec.level === 'bad' ? `⚠ おすすめ: ${rec.label}(それでも足りません)` : `おすすめ: ${rec.label}`;
    $('#speed-msg').textContent = rec.message;
    $('#btn-speed-apply').hidden = settings.preset === rec.preset || !idle;
  }
}

/** 設定セット。 */
let profileItems = [];
async function loadProfiles() {
  try { const r = await api('/api/profiles'); if (r && r.items) { profileItems = r.items; render(); } } catch (e) { /* 次の機会に */ }
}
async function applyProfile(name) {
  const r = await api('/api/profiles/apply', { name });
  if (r.ok && r.settings) { settings = r.settings; toast(`「${name}」に切り替えました`); render(); }
  else toastErr(r.error || '切り替えられませんでした');
}
function renderProfiles(phase) {
  const idle = phase === 'idle';
  $('#profiles-lock').hidden = idle;
  $('#home-profile-row').hidden = profileItems.length === 0;            // 保存した設定セットがなければ、ホームには出さない
  $('#btn-profile-save').disabled = false;
  $('#profile-empty').hidden = profileItems.length > 0;
  const sig = JSON.stringify([profileItems, idle]);
  const list = $('#profile-list');
  if (list.dataset.sig !== sig) {
    list.dataset.sig = sig;
    list.replaceChildren(...profileItems.map(p => {
      const row = document.createElement('div');
      row.className = 'cell';
      const text = document.createElement('span');
      text.className = 'cell-text';
      const label = document.createElement('span');
      label.className = 'cell-label';
      label.textContent = p.name;
      const sub = document.createElement('span');
      sub.className = 'cell-sub';
      sub.textContent = p.summary;
      text.append(label, sub);
      const btns = document.createElement('span');
      btns.className = 'profile-btns';
      const use = document.createElement('button');
      use.type = 'button'; use.className = 'btn tint small'; use.textContent = '使う'; use.disabled = !idle;
      use.onclick = () => applyProfile(p.name);
      const del = document.createElement('button');
      del.type = 'button'; del.className = 'btn small danger'; del.textContent = '削除';
      del.setAttribute('aria-label', `設定セット「${p.name}」を削除`);
      del.onclick = async () => {
        if (del.dataset.armed !== '1') {                      // 続けて 2 回押したときだけ消す(「使う」の隣なので、押し間違いを防ぐ)
          del.dataset.armed = '1'; del.textContent = 'もう一度押すと削除';
          del.setAttribute('aria-label', `本当に、設定セット「${p.name}」を削除する(もう一度押す)`);
          toast('もう一度押すと、削除します');
          setTimeout(() => { del.dataset.armed = ''; del.textContent = '削除'; del.setAttribute('aria-label', `設定セット「${p.name}」を削除`); }, 3500);
          return;
        }
        del.dataset.armed = ''; del.disabled = true;
        try {
          const r = await api('/api/profiles/delete', { name: p.name });
          if (r.ok) { profileItems = r.items; render(); toast('削除しました'); } else toastErr(r.error || '削除できませんでした');
        } finally { del.disabled = false; del.textContent = '削除'; }
      };
      btns.append(use, del);
      row.append(text, btns);
      return row;
    }));
  }
  // ホームの、ワンタップの切り替え
  const sel = $('#home-profile');
  const sig2 = JSON.stringify([profileItems, idle]);
  if (sel.dataset.sig !== sig2) {
    sel.dataset.sig = sig2;
    const opts = [new Option(profileItems.length ? '選んで切り替え' : '(まだありません)', '')];
    profileItems.forEach(p => opts.push(new Option(p.name, p.name)));
    sel.replaceChildren(...opts);
    sel.disabled = !idle || profileItems.length === 0;
  }
}

/* ---------------- ウィンドウ配信(自動追従・待機の画像)---------------- */
function appName(exe) {
  const n = (exe || '').replace(/\.exe$/i, '');
  return n || 'ウィンドウ';
}
function ruleFromWindow(w) {
  return { exe: (w.exe || '').toLowerCase(), cls: '', title: (w.title || '').slice(0, 120), label: `${appName(w.exe)} - ${(w.title || '').slice(0, 30)}` };
}
function addRule(rule) {
  settings.window_rules = settings.window_rules || [];
  const same = r => r.exe === rule.exe && r.title === rule.title && r.cls === (rule.cls || '');
  if (settings.window_rules.some(same)) { toast('すでに加えてあります'); return; }
  if (settings.window_rules.length >= 5) { toast('追いかけるウィンドウは、5 つまでです'); return; }
  settings.window_rules.push({ cls: '', ...rule });
  scheduleSave(); render();
}
function moveRule(i, d) {
  const a = settings.window_rules, j = i + d;
  if (j < 0 || j >= a.length) return;
  [a[i], a[j]] = [a[j], a[i]];
  scheduleSave(); render();
}
let idleHas = null;
async function refreshIdleThumb() {
  try {
    const r = await api('/api/idle-image');
    const img = $('#idle-thumb');
    img.hidden = !(r && r.has && r.thumb);
    if (!img.hidden) img.src = r.thumb;
    $('#idle-status').textContent = r.has ? `登録した画像(${r.w}×${r.h})` : '黒い画面';
    $('#btn-idle-clear').disabled = !r.has;
  } catch (e) { /* 次の機会に */ }
}
function renderWindowPage() {
  $('#set-follow').checked = settings.window_follow !== false;
  $('#follow-rules-wrap').hidden = settings.window_follow === false;             // 追従をオフにしたら、ルールは見せない
  const rules = settings.window_rules || [];
  const winsAll = (devices && devices.windows) || [];
  const curWin = winsAll.find(x => x.hwnd === settings.window_hwnd);
  $('#btn-rule-sel').hidden = !(curWin && settings.source === 'window');
  if (curWin) $('#btn-rule-sel-label').textContent = `「${(curWin.title || '').slice(0, 24)}」(${appName(curWin.exe)})を、加える`;
  $('#rule-empty').hidden = rules.length > 0;
  const sig = JSON.stringify(rules);
  const list = $('#rule-list');
  if (list.dataset.sig !== sig) {
    list.dataset.sig = sig;
    list.hidden = rules.length === 0;
    list.replaceChildren(...rules.map((r, i) => {
      const row = document.createElement('div');
      row.className = 'cell rule-row';
      const text = document.createElement('span');
      text.className = 'cell-text';
      const label = document.createElement('span');
      label.className = 'cell-label';
      label.textContent = `${i + 1}. ${r.label || r.exe || r.title}`;
      const sub = document.createElement('span');
      sub.className = 'cell-sub';
      sub.textContent = r.exe ? `プログラム: ${r.exe}` : 'プログラムは、問いません';
      text.append(label, sub);
      const btns = document.createElement('span');
      btns.className = 'profile-btns';
      const mk = (txt, fn, aria, cls = '') => { const b = document.createElement('button'); b.type = 'button'; b.className = ('btn small ' + cls).trim(); b.textContent = txt; b.setAttribute('aria-label', aria); b.onclick = fn; return b; };
      const up = mk('↑', () => moveRule(i, -1), '優先度を上げる'); up.disabled = i === 0;
      const down = mk('↓', () => moveRule(i, 1), '優先度を下げる'); down.disabled = i === rules.length - 1;
      const del = mk('削除', () => { settings.window_rules.splice(i, 1); scheduleSave(); render(); }, 'このウィンドウを外す', 'danger');
      btns.append(up, down, del);
      const title = document.createElement('input');
      title.type = 'text'; title.className = 'rule-title'; title.maxLength = 120; title.spellcheck = false; title.autocomplete = 'off';
      title.placeholder = 'タイトルに含む文字(空なら、プログラムだけで探す)'; title.value = r.title || '';
      title.setAttribute('aria-label', `${i + 1} 番目のタイトル`);
      const adv = document.createElement('details');
      adv.className = 'rule-adv'; adv.open = !!r.title;
      const sum = document.createElement('summary');
      const sumText = v => (v ? 'タイトルで絞り込んでいます' : 'タイトルで絞り込む(任意)');
      sum.textContent = sumText(r.title);
      title.addEventListener('change', () => {
        settings.window_rules[i].title = title.value.trim(); sum.textContent = sumText(title.value.trim());
        list.dataset.sig = JSON.stringify(settings.window_rules);        // 行を作り直さない(開いている欄が、勝手に閉じて、フォーカスが外れないように)
        scheduleSave();
      });
      adv.append(sum, title);
      row.append(text, btns, adv);
      return row;
    }));
  }
  // 開いているウィンドウから加える
  const sel = $('#sel-rule-add');
  const wins = winsAll;
  const sig2 = JSON.stringify(wins.map(w => [w.hwnd, w.title]));
  if (sel.dataset.sig !== sig2 && document.activeElement !== sel) {
    sel.dataset.sig = sig2;
    sel.replaceChildren(new Option('選ぶ…', ''), ...wins.map(w => new Option(`${w.title}(${appName(w.exe)})`, String(w.hwnd))));
  }
  const has = !!(state && state.idle_image && state.idle_image.has);
  if (idleHas !== has) { idleHas = has; refreshIdleThumb(); }
}
function renderFollowChip(st) {
  const chip = $('#follow-chip');
  const f = st.follow;
  chip.hidden = !(st.phase === 'live' && f);
  if (chip.hidden) return;
  chip.textContent = f.waiting ? 'ウィンドウを待っています(待機の画像を映しています)'
    : (f.monitor != null ? `映している画面: ${f.title}` : `映しているウィンドウ: ${f.title}`);
}

/* ---------------- プライバシー(見せたくないウィンドウの、自動ブラックアウト)---------------- */
const BROWSER_EXES = ['chrome.exe', 'msedge.exe', 'brave.exe', 'firefox.exe', 'vivaldi.exe', 'opera.exe'];
let boTimer = null, boInFlight = 0;
function sendBlackout() {
  userTouchedSettings = true;
  clearTimeout(boTimer);
  boTimer = setTimeout(async () => {
    boTimer = null;
    boInFlight++;                                           // 送っている間も、取得(tick)で、編集中の内容を、上書きさせない
    let r;
    try { r = await api('/api/blackout', { enabled: !!settings.blackout, rules: settings.blackout_rules || [] }); }
    catch { r = { ok: false, error: 'アプリと通信できませんでした' }; }
    finally { boInFlight--; }
    if (!r.ok) toastErr(r.error || '保存できませんでした');
    else if (r.usable === false && r.enabled) toast('この配信の方式では、いまは使えません。次の配信から使えます。');
  }, 200);                                                    // 配信中でも、すぐ、反映される(サーバーが、その場で、確かめ直す)
}
function addBlackout(rule) {
  const list = settings.blackout_rules = settings.blackout_rules || [];
  const same = r => r.exe === rule.exe && r.title === (rule.title || '') && (r.cls || '') === (rule.cls || '');
  if (list.some(same)) { toast('すでに加えてあります'); return false; }
  if (list.length >= 24) { toast('見せたくないウィンドウは、24 件までです'); return false; }
  list.push({ cls: '', title: '', ...rule });
  settings.blackout = true;                                   // 加えたら、すぐ、働くようにする
  sendBlackout(); render();
  return true;
}
function renderPrivacy() {
  $('#set-blackout').checked = !!settings.blackout;
  const rules = settings.blackout_rules || [];
  $('#bo-empty').hidden = rules.length > 0;
  const list = $('#bo-list');
  list.hidden = rules.length === 0;
  const sig = JSON.stringify(rules);
  if (list.dataset.sig !== sig) {
    list.dataset.sig = sig;
    list.replaceChildren(...rules.map((r, i) => {
      const row = document.createElement('div');
      row.className = 'cell rule-row';
      const text = document.createElement('span');
      text.className = 'cell-text';
      const label = document.createElement('span');
      label.className = 'cell-label';
      label.textContent = r.label || r.exe || r.title;
      const sub = document.createElement('span');
      sub.className = 'cell-sub';
      sub.textContent = [r.exe ? `プログラム: ${r.exe}` : '', r.title ? `タイトルに「${r.title}」を含む` : ''].filter(Boolean).join(' / ');
      text.append(label, sub);
      const del = document.createElement('button');
      del.type = 'button'; del.className = 'btn small danger'; del.textContent = '外す';
      del.setAttribute('aria-label', `${r.label || r.exe || r.title} を、見せたくないウィンドウから外す`);
      del.onclick = () => { settings.blackout_rules.splice(i, 1); sendBlackout(); render(); };
      const title = document.createElement('input');
      title.type = 'text'; title.className = 'rule-title'; title.maxLength = 120; title.spellcheck = false; title.autocomplete = 'off';
      title.placeholder = 'タイトルに含む言葉(空なら、プログラムだけで判断)'; title.value = r.title || '';
      title.setAttribute('aria-label', `${r.label || r.exe || r.title} のタイトルの言葉`);
      const adv = document.createElement('details');
      adv.className = 'rule-adv'; adv.open = !!r.title || !r.exe;
      const sum = document.createElement('summary');
      const sumText = v => (v ? 'タイトルでしぼっています' : 'タイトルでしぼる(任意)');
      sum.textContent = sumText(r.title);
      title.addEventListener('change', () => {
        const v = title.value.trim();
        if (!v && !settings.blackout_rules[i].exe) { toast('プログラムもタイトルも空では、使えません'); title.value = settings.blackout_rules[i].title || ''; return; }
        settings.blackout_rules[i].title = v; sum.textContent = sumText(v);
        list.dataset.sig = JSON.stringify(settings.blackout_rules);           // 行を作り直さない(入力中の欄が、閉じないように)
        sendBlackout();
      });
      adv.append(sum, title);
      row.append(text, del, adv);
      return row;
    }));
  }
  const sel = $('#sel-bo-add');
  const wins = (devices && devices.windows) || [];
  const sig2 = JSON.stringify(wins.map(w => [w.hwnd, w.title]));
  if (sel.dataset.sig !== sig2 && document.activeElement !== sel) {
    sel.dataset.sig = sig2;
    sel.replaceChildren(new Option('選ぶ…', ''), ...wins.map(w => new Option(`${w.title}(${appName(w.exe)})`, String(w.hwnd))));
  }
}
$('#set-blackout').addEventListener('change', e => { settings.blackout = e.target.checked; sendBlackout(); render(); });
$('#sel-bo-add').addEventListener('change', e => {
  const w = ((devices && devices.windows) || []).find(x => String(x.hwnd) === e.target.value);
  e.target.value = '';
  if (!w) return;
  const exe = (w.exe || '').toLowerCase();
  if (BROWSER_EXES.includes(exe)) {                           // ブラウザ全体を隠さないよう、タブのタイトルでしぼる
    if (addBlackout({ exe, title: (w.title || '').slice(0, 40), label: `${appName(w.exe)}(タイトルで指定)` })) toast('ブラウザなので、タイトルでしぼりました。必要なら、短い言葉(例: Gmail)に直してください');
  } else addBlackout({ exe, title: '', label: appName(w.exe) });
});
$('#btn-bo-preset').addEventListener('click', () => {
  const p = ((devices && devices.blackout_presets) || [])[0];
  if (!p) return;
  let n = 0;
  p.rules.forEach(r => { const list = settings.blackout_rules = settings.blackout_rules || [];
    if (!list.some(x => x.exe === r.exe && !x.title) && list.length < 24) { list.push({ cls: '', title: '', ...r }); n++; } });
  settings.blackout = true;
  if (n) { sendBlackout(); render(); toast(`${n} 件、加えました`); } else toast('すでに加えてあります');
});

/* ---------------- 映像の補正・録画・ホットキー・緊急の操作 ---------------- */
const FX = [['fx-brightness', 'fx_brightness', 0, v => (v > 0 ? '+' : '') + v], ['fx-contrast', 'fx_contrast', 100, v => v + '%'],
            ['fx-saturation', 'fx_saturation', 100, v => v + '%'], ['fx-gamma', 'fx_gamma', 100, v => v + '%'], ['fx-sharpen', 'fx_sharpen', 0, v => String(v)]];
function fillTrack(el) {
  const pct = ((+el.value - +el.min) / (+el.max - +el.min)) * 100;
  el.style.setProperty('--p', pct + '%');          // つまみの左側を、青く塗る(CSSOM なので、CSP に、違反しない)
}
function renderFxAndRecord() {
  FX.forEach(([id, key, def, fmt]) => {
    const el = $('#' + id);
    const v = settings[key] == null ? def : settings[key];
    if (document.activeElement !== el) el.value = String(v);
    fillTrack(el);
    $('#' + id + '-val').textContent = fmt(+el.value);
  });
  $('#set-record').checked = !!settings.record;
  $('#set-replay').value = String(settings.replay_seconds || 0);
}
FX.forEach(([id, key, def, fmt]) => {
  $('#' + id).addEventListener('input', e => { settings[key] = +e.target.value; $('#' + id + '-val').textContent = fmt(+e.target.value); fillTrack(e.target); scheduleSave(); });
});
$('#btn-fx-reset').addEventListener('click', () => { FX.forEach(([id, key, def]) => { settings[key] = def; }); scheduleSave(); render(); });
$('#set-record').addEventListener('change', e => { settings.record = e.target.checked; scheduleSave(); render(); });
$('#set-replay').addEventListener('change', e => { settings.replay_seconds = +e.target.value; scheduleSave(); render(); });
$('#btn-open-videos').addEventListener('click', async () => { const r = await api('/api/open-videos', {}); if (!r.ok) toastErr(r.error || '開けませんでした'); });

// ホットキー: 欄を選んで、キーを押す
const HK_NAMES = ['mute', 'hide', 'replay', 'lyrics_earlier', 'lyrics_later'];
function hkFromEvent(e) {
  if (['Control', 'Alt', 'Shift', 'Meta'].includes(e.key)) return null;
  const c = e.code;
  let key = null;
  if (/^Key[A-Z]$/.test(c)) key = c.slice(3);
  else if (/^Digit[0-9]$/.test(c)) key = c.slice(5);
  else if (/^F([1-9]|1[0-9]|2[0-4])$/.test(c)) key = c;
  else if (/^Numpad[0-9]$/.test(c)) key = 'Num' + c.slice(6);
  else key = { Space: 'Space', Insert: 'Insert', Delete: 'Delete', Home: 'Home', End: 'End', PageUp: 'PageUp', PageDown: 'PageDown', ArrowLeft: 'Left', ArrowUp: 'Up', ArrowRight: 'Right', ArrowDown: 'Down' }[c] || null;
  if (!key) return null;
  const mods = [e.ctrlKey && 'Ctrl', e.altKey && 'Alt', e.shiftKey && 'Shift', e.metaKey && 'Win'].filter(Boolean);
  if (!mods.length && !/^F\d+$/.test(key)) return null;
  return [...mods, key].join('+');
}
HK_NAMES.forEach(n => {
  const el = $(`#hk-${n}`);
  el.addEventListener('keydown', e => {
    if (e.key === 'Tab') return;
    e.preventDefault();
    if ((e.key === 'Escape' || e.key === 'Backspace' || e.key === 'Delete') && !e.ctrlKey && !e.altKey && !e.shiftKey && !e.metaKey) { settings.hotkeys = { ...(settings.hotkeys || {}) }; delete settings.hotkeys[n]; scheduleSave(); render(); return; }
    const combo = hkFromEvent(e);
    if (!combo) {
      if (!['Control', 'Alt', 'Shift', 'Meta'].includes(e.key)) toast('Ctrl・Alt・Shift・Win のどれかと、いっしょに押してください(F1〜F24 は、単独でも使えます)');
      return;
    }
    settings.hotkeys = { ...(settings.hotkeys || {}), [n]: combo };
    let moved = false;
    HK_NAMES.forEach(o => { if (o !== n && settings.hotkeys[o] === combo) { delete settings.hotkeys[o]; moved = true; } });
    if (moved) toast(`${combo} を、こちらに移しました(前の操作からは外れました)`);
    scheduleSave(); render();
  });
  el.addEventListener('focus', () => { el.placeholder = 'キーを押す…'; });
  el.addEventListener('blur', () => { el.placeholder = 'なし'; });
});
$$('[data-clear]').forEach(b => b.addEventListener('click', () => { const n = b.dataset.clear; settings.hotkeys = { ...(settings.hotkeys || {}) }; delete settings.hotkeys[n]; scheduleSave(); render(); }));
function renderHotkeys() {
  const hk = settings.hotkeys || {};
  const st = (state && state.hotkeys) || { active: {}, errors: {} };
  HK_NAMES.forEach(n => {
    const el = $(`#hk-${n}`);
    el.value = hk[n] || '';                      // 読み取り専用の欄なので、選んでいる間も、押したキーを、すぐ映す
    const msg = $(`#hk-${n}-msg`);
    if (st.errors && st.errors[n]) msg.textContent = '登録できません: ' + st.errors[n];
    else if (st.active && st.active[n]) msg.textContent = '有効です';
    else if (n === 'hide') msg.textContent = 'ウィンドウ配信のときだけ';
    else if (n === 'replay') msg.textContent = '「録画」で、リプレイバッファを、オンにしたとき';
    else if (n.startsWith('lyrics_')) msg.textContent = `音楽モードで、歌詞が歌より${n === 'lyrics_earlier' ? '遅れて' : '先に'}出る曲に。曲ごとに覚えます`;
    else msg.textContent = '';
  });
}

/** 配信中に、映すウィンドウを選び直す(配信は止まらない)。 */
function renderLiveWindow(st) {
  const f = st.follow;
  const switchable = settings.source === 'window' || settings.source === 'monitor';
  $('#live-window-group').hidden = !(switchable && f);
  const note = $('#live-window-note');
  note.hidden = !(switchable && !f);
  if (switchable && !f) {
    note.textContent = settings.source === 'monitor'
      ? '配信中にウィンドウへ切り替えたり、窓を重ねたりするには、ホームの「配信中に、ウィンドウにも切り替える」をオンにして、配信を始めてください。'
      : '配信中に画面・ウィンドウを切り替えたり、窓を重ねたりするには、「ウィンドウ配信」で「自動で追いかける」をオンにして、配信を始めてください。';
  }
  if (!(switchable && f)) return;
  if (liveSwitching) return;                                   // 切り替えの最中は、表示を触らない
  const wins = (devices && devices.windows) || [];
  const mons = (devices && devices.monitors) || [];
  // 値は「m画面の番号」「wウィンドウの番号」。画面を先に、ウィンドウを続けて並べる
  const opts = [...mons.map(m => ({ value: `m${m.index}`, label: `画面: ${m.label}` })),
                ...wins.map(w => ({ value: `w${w.hwnd}`, label: `${w.title}(${appName(w.exe)})` }))];
  let cur = '0';
  if (f.monitor != null && mons.some(m => m.index === f.monitor)) cur = `m${f.monitor}`;
  else if (f.monitor == null && wins.some(w => w.hwnd === f.hwnd)) cur = `w${f.hwnd}`;
  if (cur === '0') opts.unshift({ value: '0', label: f.waiting ? '(ウィンドウを待っています)選ぶ…' : '選ぶ…' });
  setOptions($('#sel-live-window'), opts, cur);
  renderPip(st, f, wins);
  $('#btn-live-window-auto').hidden = !(f.auto_ok && (f.pinned || (f.monitor != null && settings.source === 'window')));       // ルールがなければ、戻す先がない
}
/** ピクチャ・イン・ピクチャ(2 つ目のウィンドウを、映像の隅に、小さく重ねる)。 */
const PIP_CORNER_OPTS = [{ value: 'br', label: '右下' }, { value: 'bl', label: '左下' }, { value: 'tr', label: '右上' }, { value: 'tl', label: '左上' }];
const PIP_SIZE_OPTS = [15, 20, 25, 33, 40, 50].map(n => ({ value: String(n), label: `${n}%` }));
let pipBusy = false;
let phoneQrUrl = '';
let phoneQrUntil = 0;
let phoneConnectedPrev = false;
function drawQrCanvas(canvas, matrix) {
  const ctx = canvas.getContext('2d');
  const w = canvas.width, h = canvas.height;
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, w, h);
  if (!Array.isArray(matrix) || !matrix.length) return;
  const n = matrix.length;
  const quiet = 4;
  const total = n + quiet * 2;
  const cell = Math.floor(Math.min(w, h) / total) || 1;
  const off = Math.floor((Math.min(w, h) - cell * total) / 2);
  ctx.fillStyle = '#000000';
  for (let r = 0; r < n; r++) {
    const row = matrix[r];
    for (let c = 0; c < n; c++) {
      if (row[c]) ctx.fillRect(off + (c + quiet) * cell, off + (r + quiet) * cell, cell, cell);
    }
  }
}
function renderPhoneCam(st) {
  const pc = (st && st.phonecam) || {};
  const grp = $('#phonecam-group');
  const active = st && st.phase === 'live' && !!pc.active;
  grp.hidden = !active;
  if (!active) {
    phoneQrUrl = '';
    phoneQrUntil = 0;
    phoneConnectedPrev = false;
    return;
  }
  const isMain = pc.mode === 'main';
  const url = pc.url || '';
  const qr = $('#phonecam-qr');
  if (pc.connected && !phoneConnectedPrev) {
    phoneQrUntil = 0;  // H2: 接続完了したら QR を自動で隠す
    playChime('ok');
    toast('スマホカメラが接続されました');
  }
  phoneConnectedPrev = !!pc.connected;
  const showQr = !!url && Date.now() < phoneQrUntil;
  qr.hidden = !showQr;
  $('#btn-phonecam-qr').hidden = !url;
  $('#btn-phonecam-qr').textContent = showQr ? 'QRを隠す' : 'QRを表示';
  $('#btn-phonecam-copy').hidden = !url;
  $('#btn-phonecam-rotate').hidden = !url;
  if (!pc.tunnel_on) {
    $('#phonecam-status').textContent = 'インターネット公開が必要です';
    $('#phonecam-sub').textContent = 'スマホのブラウザでカメラを使うには、配信を止めて「公開 → インターネットに公開」をオンにしてください。';
  } else if (!url) {
    $('#phonecam-status').textContent = 'QR コードを準備しています…';
    $('#phonecam-sub').textContent = '外部公開リンクの接続が完了すると QR コードを表示できます。';
  } else if (pc.connected) {
    $('#phonecam-status').textContent = `スマホカメラ接続中 · ${pc.fps || 0} fps`;
    $('#phonecam-sub').textContent = isMain ? 'スマホのカメラ映像をメイン画面として配信しています(最初の 1 台に固定中)。' : 'スマホから映像を受信して小窓に重ねています(最初の 1 台に固定中)。';
  } else if (showQr) {
    const rem = Math.max(1, Math.ceil((phoneQrUntil - Date.now()) / 1000));
    $('#phonecam-status').textContent = 'スマホで QR を読み取ってください';           // 毎秒変わる残り秒数は、読み上げの領域に入れない
    $('#phonecam-sub').textContent = `あと ${rem} 秒で QR を隠します。配信画面に映り込まないよう注意してください。最初につないだ 1 台に固定されます。`;
  } else {
    $('#phonecam-status').textContent = 'スマホカメラ待機中(QR 非表示)';
    $('#phonecam-sub').textContent = '配信画面への映り込みを防ぐため QR を隠しています。「QRを表示」を押してスマホで読み取ってください。';
  }
  if (showQr && url !== phoneQrUrl) {
    phoneQrUrl = url;
    api('/api/phonecam/qr').then(r => {
      if (r && r.ok && r.url === phoneQrUrl && Array.isArray(r.matrix) && r.matrix.length) {
        drawQrCanvas(qr, r.matrix);
      }
    });
  }
}
function renderPip(st, f, wins) {
  if (pipBusy) return;
  const pip = st.pip;
  const cams = (devices && devices.cameras) || [];
  const opts = [
    { value: '0', label: 'なし' },
    { value: 'cam:__phone__', label: 'スマホカメラ (QRコードで接続)' },
  ];
  for (const c of cams) opts.push({ value: `cam:${c}`, label: `カメラ: ${c}` });
  for (const w of wins) if (f.monitor != null || w.hwnd !== f.hwnd) opts.push({ value: String(w.hwnd), label: `${w.title}(${appName(w.exe)})` });
  const curVal = pip ? (pip.camera ? `cam:${pip.camera}` : String(pip.hwnd)) : '0';
  if (pip && !opts.some(o => o.value === curVal)) opts.push({ value: curVal, label: pip.title || '(重ねている窓)' });
  setOptions($('#sel-pip-window'), opts, curVal);
  $('#cell-pip-corner').hidden = $('#cell-pip-size').hidden = !pip;
  setOptions($('#sel-pip-corner'), PIP_CORNER_OPTS, pip ? pip.corner : (settings.pip_corner || 'br'));
  setOptions($('#sel-pip-size'), PIP_SIZE_OPTS, String(pip ? nearestPipSize(pip.size) : nearestPipSize(settings.pip_size || 25)));
}
function nearestPipSize(n) { return +PIP_SIZE_OPTS.map(o => +o.value).reduce((a, b) => (Math.abs(b - n) < Math.abs(a - n) ? b : a)); }
async function sendPip() {
  if (pipBusy) return;
  pipBusy = true;
  const sels = [$('#sel-pip-window'), $('#sel-pip-corner'), $('#sel-pip-size')];
  sels.forEach(s => { s.disabled = true; });
  try {
    const raw = $('#sel-pip-window').value || '0';
    const isCam = raw.startsWith('cam:');
    const body = isCam
      ? { hwnd: 0, camera: raw.slice(4), corner: $('#sel-pip-corner').value || 'br', size: +$('#sel-pip-size').value || 25 }
      : { hwnd: +raw || 0, camera: '', corner: $('#sel-pip-corner').value || 'br', size: +$('#sel-pip-size').value || 25 };
    const r = await api('/api/pip', body);
    toast(r.ok ? r.msg : (r.error || '重ねられませんでした'), { error: !r.ok });
  } finally {
    pipBusy = false;
    sels.forEach(s => { s.disabled = false; s.blur(); });
    fastPoll();
  }
}
['#sel-pip-window', '#sel-pip-corner', '#sel-pip-size'].forEach(id => $(id).addEventListener('change', sendPip));
$('#btn-phonecam-qr').addEventListener('click', () => {
  // 画面・ウィンドウを映している配信中は、QR が配信に映って先に読まれないよう、表示を短くする
  const screenLive = state && state.phase === 'live' && (settings.source === 'monitor' || settings.source === 'window');
  phoneQrUntil = (Date.now() < phoneQrUntil) ? 0 : (Date.now() + (screenLive ? 30000 : 60000));
  if (state) renderPhoneCam(state);
});
$('#btn-phonecam-copy').addEventListener('click', async () => {
  const r = await api('/api/copy', { key: 'phonecam' });
  toast(r.ok ? 'スマホカメラ用 URL をコピーしました' : (r.error || 'コピーできませんでした'), { error: !r.ok });
});
$('#btn-phonecam-rotate').addEventListener('click', async () => {
  const r = await api('/api/phonecam/rotate', {});
  if (r.ok) { phoneQrUrl = ''; phoneQrUntil = 0; }
  toast(r.ok ? r.msg : (r.error || 'QR を作り直せませんでした'), { error: !r.ok });
  fastPoll();
});
let lastControlSeq = null;
let dropHist = [];
/** 映らないときの自動診断(ホームの行と、診断のページ)。 */
const FINDING_MARK = { bad: '✕', warn: '!', info: 'i', ok: '✓' };
function diagSummary(d) {
  const f = (d && d.findings) || [];
  const bad = f.filter(x => x.level === 'bad').length, warn = f.filter(x => x.level === 'warn').length;
  if (bad || warn) return `${bad ? `原因の候補が ${bad} 件` : ''}${bad && warn ? '、' : ''}${warn ? `確認してほしいことが ${warn} 件` : ''}あります。`;
  return '配信する側では、問題が見つかりませんでした。';
}
function renderLiveSelftest(st) {
  const d = st.diagnosis || {};
  $('#btn-live-selftest').disabled = false;
  $('#live-selftest-sub').textContent = d.running ? `調べています…${d.step ? `(${d.step})` : ''}`
    : d.done && (d.findings || []).length ? `${diagSummary(d)}押すと、詳しく見られます。`
    : '映像・音声・リンク・設定を調べて、原因と直し方を出します。';
}
function renderDiagnosis() {
  const d = (state && state.diagnosis) || {};
  const live = state && state.phase === 'live';
  $('#btn-diagnose').disabled = !live || !!d.running;
  $('#btn-diagnose').textContent = d.running ? '調べています…' : (d.done ? 'もう一度調べる' : '調べる');
  $('#diag-status').textContent = d.running ? '調べています…' : d.done ? diagSummary(d) : (live ? '映らない原因を、順に調べます' : '配信中に、映らない原因を、順に調べます');
  $('#diag-sub').textContent = d.running ? (d.step || '') : (d.error || '映像・音声・サーバー・リンク・設定を確かめて、直し方を出します(最大 1 分)。');
  const list = $('#diag-list');
  const findings = d.findings || [];
  const sig = JSON.stringify(findings);
  if (list.dataset.sig === sig) return;
  list.dataset.sig = sig;
  list.replaceChildren(...findings.map(findingRow));
}
function findingRow(f) {
  const row = document.createElement('div');
  row.className = 'cell finding';
  row.dataset.level = f.level;
  const mark = document.createElement('span');
  mark.className = 'f-mark'; mark.setAttribute('aria-hidden', 'true'); mark.textContent = FINDING_MARK[f.level] || '';
  const levelName = { bad: '原因の候補', warn: '確認してください', info: '参考', ok: '問題なし' }[f.level] || '';
  const sr = document.createElement('span');
  sr.className = 'sr-only'; sr.textContent = `${levelName}: `;                // 色と記号が、見えなくても、重さが伝わるように
  const text = document.createElement('span');
  text.className = 'cell-text';
  const title = document.createElement('span');
  title.className = 'cell-label'; title.textContent = f.title;
  title.prepend(sr);
  text.append(title);
  if (f.detail) { const s = document.createElement('span'); s.className = 'cell-sub'; s.textContent = f.detail; text.append(s); }
  if (f.fix) { const s = document.createElement('span'); s.className = 'cell-sub fix'; s.textContent = `→ ${f.fix}`; text.append(s); }
  row.append(mark, text);
  if (f.page && SETTING_PAGES.includes(f.page)) {
    const a = document.createElement('a');
    a.className = 'btn small tint'; a.href = `#/settings/${f.page}`; a.textContent = '開く';
    a.setAttribute('aria-label', `${f.title}: 設定を開く`);
    row.append(a);
  }
  return row;
}
function renderLiveControls(st) {
  const live = st.phase === 'live';
  $('#live-controls').hidden = !live;
  if (!live) { lastControlSeq = null; dropHist = []; return; }
  const v = st.video || {};
  const bits = [];
  bits.push(v.fps ? `${Math.round(+v.fps)} fps` : '— fps');
  if (v.speed) bits.push(`速度 ${v.speed}`);
  bits.push(`欠け ${v.drop || 0}`);
  bits.push(`重複 ${v.dup || 0}`);
  const perf = st.perf || {};
  if (perf.cpu_pct != null) bits.push(`配信の CPU ${perf.cpu_pct}%`);
  const adp = st.adaptive || {};
  if (adp.on && adp.step > 0 && adp.current_kbps) bits.push(`自動調整 ${(adp.current_kbps / 1000).toFixed(1)}Mbps`);
  const aq = st.auto_quality || {};
  if (aq.on) bits.unshift(`画質 自動(いま ${aq.height}p · ${aq.fps}fps)`);
  const pl = st.perf_last;                                    // 見る人 1 人ごとに、同じ量の上りを使う(回線が原因かを、その場で気づけるように)
  if (pl && pl.viewers > 0) bits.push(`見る人 約 ${pl.viewers} 人 · 上り ${pl.up_mbps}Mbps`);
  const detail = bits.join(' · ');
  // 数字の羅列ではなく、「順調か・どうすればよいか」を先に見せる(数字は、その下に)
  const now = Date.now();
  dropHist.push([now, +v.drop || 0]);
  while (dropHist.length > 1 && now - dropHist[0][0] > 12000) dropHist.shift();
  const recentDrop = dropHist[dropHist.length - 1][1] - dropHist[0][1];
  const speed = v.speed ? parseFloat(v.speed) : NaN;
  let level = 'check', head = '映像の状態を確認しています…', sub = '';
  if (v.fps) {
    const settled = (st.elapsed || 0) > 15;                        // 始めの数秒は、速度が低く出るので、見ない
    if (settled && ((Number.isFinite(speed) && speed < 0.92) || recentDrop >= 30)) {
      level = 'warn'; head = '映像が少し重くなっています';
      sub = aq.on ? `${detail}。重さが続くと、自動で画質を下げます。` : `${detail}。「画質」を下げると、軽くなります(次の配信から)。`;
    } else { level = 'ok'; head = '映像は順調です'; sub = detail; }
  }
  $('#live-health').dataset.level = level;
  $('#live-stats').textContent = head;
  $('#live-stats-sub').textContent = sub;
  const r = st.rec || {};
  $('#rec-row').hidden = !r.on;
  if (r.on) {
    const mm = String(Math.floor((r.elapsed || 0) / 60)).padStart(2, '0'), ss = String((r.elapsed || 0) % 60).padStart(2, '0');
    const parts = [];
    if (r.recording) parts.push(`● 録画中 ${mm}:${ss}`);
    else if (settings.record) parts.push(r.state === 'failed' ? '録画できません' : '録画を準備しています…');
    if (r.replay) parts.push(`リプレイ ${r.replay} 秒` + (r.saving ? '(保存中…)' : ''));
    $('#rec-text').textContent = parts.join(' · ');
    $('#btn-replay').hidden = !r.replay;
    $('#btn-replay').disabled = !!r.saving || r.state !== 'ok';
  }
  const mute = $('#btn-mute');
  mute.classList.toggle('is-muted', !!st.muted);
  mute.setAttribute('aria-pressed', String(!!st.muted));
  mute.querySelector('use').setAttribute('href', st.muted ? '#i-speaker-off' : '#i-speaker');
  $('#btn-mute-label').textContent = 'ミュート';                     // 状態は aria-pressed と色で伝える(文言まで変えると、読み上げが二重になる)
  const hide = $('#btn-hide');
  hide.hidden = !st.can_hide;                                                  // 映像を隠せるとき(ウィンドウ・切り替えられる画面)だけ出す(押せない理由を、探させない)
  hide.classList.toggle('is-hidden', !!st.hidden);
  hide.setAttribute('aria-pressed', String(!!st.hidden));
  hide.querySelector('use').setAttribute('href', st.hidden ? '#i-eye-off' : '#i-eye');
  const bo = st.blackout || {};
  $('#btn-hide-label').textContent = st.hidden && bo.active ? '自動で隠し中' : '映像を隠す';
  $('#blackout-warn').hidden = !bo.active;
  if (bo.active) $('#blackout-warn-msg').textContent = `見せたくないウィンドウ(${bo.label || 'ウィンドウ'})が開いているので、映像を隠しています。閉じると、自動で戻ります。`;

  const av = st.av_sync || {};
  const rb = $('#btn-resync');
  const rsub = $('#resync-sub');
  const resyncBusy = !!av.busy || resyncPending;
  rb.disabled = resyncBusy;
  rb.hidden = (st.audio || {}).mode === 'none';    // 音声がないときは、合わせる相手がない
  if (resyncBusy) {
    rsub.textContent = '同期を合わせ直しています…(1〜2 秒・リンクは変わりません)';
  } else if (typeof av.drift_ms === 'number') {
    const ms = Math.round(av.drift_ms);
    const sign = ms > 0 ? '+' : '';
    rsub.textContent = `現在のズレ目安: ${sign}${ms} ms(250 ms 以上で自動補正) — 押すと今すぐ合わせ直します`;
  } else {
    rsub.textContent = '映像と音声の同期を合わせ直します(リンクは変わりません・250 ms 以上で自動補正)。';
  }

  // ホットキーで操作したときの結果を、知らせる
  const lc = st.last_control || {};
  if (lastControlSeq === null) lastControlSeq = lc.seq || 0;
  else if (lc.seq && lc.seq !== lastControlSeq) { lastControlSeq = lc.seq; toast(lc.msg || (lc.ok ? '操作しました' : '操作できませんでした')); }
}
async function control(action) {
  const r = await api('/api/control', { action });
  toast(r.msg || r.error || '操作できませんでした');
  fastPoll();
}
let resyncPending = false;
$('#btn-resync').addEventListener('click', async () => {
  if (resyncPending) return;
  resyncPending = true;
  if (state) renderLiveControls(state);
  try {
    const r = await api('/api/resync', {});
    toast(r.msg || r.error || (r.ok ? '映像と音声の同期を合わせ直しました' : '同期を合わせ直せませんでした'));
  } finally {
    resyncPending = false;
    fastPoll();
  }
});
$('#btn-mute').addEventListener('click', () => control('mute'));
$('#btn-hide').addEventListener('click', () => control('hide'));
$('#btn-lyric-earlier').addEventListener('click', () => control('lyrics_earlier'));
$('#btn-lyric-later').addEventListener('click', () => control('lyrics_later'));
$('#btn-replay').addEventListener('click', () => control('replay'));

/** TopazChat(720p まで)。送信の状態と、視聴用のリンク(ワールドのプレイヤーには、配信キーを入力済みなので、リンクは、ふつうのプレイヤー向け)。 */
function renderTopaz(st) {
  const card = $('#topaz-card');
  const tp = st.topaz || {};
  const on = (!!settings.topaz || !!tp.auto) && st.phase === 'live';
  card.hidden = !on;
  if (!on) return;
  const url = (st.urls || {}).topaz_rtsp || '';
  $('#topaz-box').classList.toggle('ready', !!url);
  const input = $('#link-topaz');
  if (document.activeElement !== input) input.value = url;
  input.placeholder = tp.state === 'failed' ? '送れませんでした' : 'TopazChat に接続しています…';
  $('#btn-copy-topaz').hidden = !url;
  $('#topaz-note').textContent = url
    ? '720p で送信中です。同じ配信キーなら、ワールドの TopazChat プレイヤーに、そのまま映ります。'
    : (tp.state === 'failed' ? '下の注意を確認してください。ほかのリンクは、そのまま使えます。' : '720p に縮めて、送り始めています。数秒かかります。');
}

function renderAdvanced(phase) {
  const locked = phase !== 'idle';
  ['#adv-controls', '#lock-video', '#lock-window', '#lock-record', '#lock-hotkeys', '#lock-share', '#lock-music', '#adv-audio'].forEach(id => { $(id).disabled = locked; });
  $$('.lock-note').forEach(el => { el.hidden = !locked; });                  // 配信中に変えられないページには、理由を出す
  $$('#seg-preset [data-desc]').forEach(el => {
    const k = el.dataset.desc;
    el.textContent = (k === 'custom' || k === 'auto') ? PRESET_DESC[k] : `${PRESET_DESC[k]}(${qualityText(k)})`;
  });

  $('#music-quality-note').hidden = settings.source !== 'music';
  $('#topaz-quality-note').hidden = !settings.topaz;
  $$('#seg-preset button').forEach(b => b.setAttribute('aria-checked', String(b.dataset.preset === settings.preset)));
  $('#preset-desc').hidden = true;
  $('#custom-fields').hidden = settings.preset !== 'custom';
  $('#bpp-note').hidden = settings.preset !== 'custom';
  if (settings.preset === 'custom') {
    const q = qualityLevel(settings);
    $('#bpp-note').textContent = `画質の目安: ${q.label}(1 フレームあたり約 ${q.perFrame} kbit)。フレームレートを上げるときは、ビットレートも上げてください。`;
    const set = (id, v) => { const el = $(id); if (document.activeElement !== el) el.value = String(v); };
    set('#set-height', settings.height); set('#set-fps', settings.fps); set('#set-bitrate', settings.bitrate_kbps);
    set('#set-profile', settings.profile);
  }
  $('#set-adaptive').closest('label').hidden = settings.preset === 'auto';   // 自動は、ビットレートも含めて自分で変える

  const mons = devices ? devices.monitors : [];
  setOptions($('#set-monitor'), mons.length ? mons.map(m => ({ value: m.index, label: m.label })) : [{ value: 0, label: '確認しています…' }], settings.monitor_index);
  const encs = devices && devices.encoders.length ? devices.encoders : [];
  setOptions($('#set-encoder'), [{ value: 'auto', label: '自動(おすすめ)' }, ...encs.map(e => ({ value: e, label: e }))], settings.encoder);
  $('#set-test').checked = settings.source === 'test';
  $('#set-cursor').checked = settings.show_cursor !== false;
  $('#set-browser-draw').checked = settings.browser_keep_drawing !== false;

  { const el = $('#set-delay'); if (document.activeElement !== el) el.value = String(settings.audio_delay_ms || 0); }
  $('#set-compress').checked = !!settings.audio_compress;
  $('#set-autolevel').checked = !!settings.audio_level;
  renderEq();
  $('#set-lowlatency').checked = settings.low_latency !== false;
  $('#set-adaptive').checked = settings.adaptive_bitrate === true;
  if (!lowPrioBusy) $('#set-lowprio').checked = !!settings.low_priority;
  $('#set-lyrics').checked = settings.lyrics !== false;
  { const el = $('#set-music-source'); if (document.activeElement !== el) el.value = settings.music_source || 'auto'; }
  { const el = $('#set-lyric-style'); if (document.activeElement !== el) el.value = settings.lyric_style || 'standard'; }
  { const el = $('#set-quiet-mode'); if (document.activeElement !== el) el.value = settings.quiet_local || 'auto'; }
  $('#set-music-blur').checked = settings.music_blur_bg !== false;
  $('#set-music-theme').checked = settings.music_color_theme !== false;
  $('#set-music-beat').checked = settings.music_beat_react !== false;
  $('#set-music-trans').checked = settings.music_transition !== false;
  $('#set-music-progress').checked = settings.music_progress !== false;
  $('#set-music-vis').checked = settings.music_visualizer !== false;
  $('#set-tunnel').checked = !!settings.tunnel;
  $('#set-notify-sound').checked = settings.notify_sound !== false;
  $('#set-rtsp-tunnel').checked = !!settings.rtsp_tunnel;
  $('#set-topaz').checked = !!settings.topaz;
  renderWindowPage();
  renderPrivacy();
  renderDiagnosis();
  renderFxAndRecord();
  renderHotkeys();
  renderSpeed();
  renderProfiles(phase);
  { const el = $('#set-topaz-key'); if (document.activeElement !== el) el.value = settings.topaz_key || ''; }
  $('#set-lan').checked = !!settings.lan;
  if (!worldBusy) { $('#set-world-watch').checked = settings.world_watch !== false; $('#set-world-autocopy').checked = !!settings.world_autocopy; }
  $('#set-link-token').checked = settings.link_token !== false;
  syncRoving($('#seg-preset'));

  // 診断
  const live = phase === 'live';
  const t = state.selftest || {};
  $('#btn-selftest').disabled = !live || t.running;
  $('#btn-selftest').textContent = t.running ? 'テスト中…' : 'テストする';
  $('#selftest-hint').textContent = !live ? '配信中に、VRChat と同じ手順でリンクを確かめます'
    : (t.done ? (t.ok ? 'すべて正常でした' : '問題が見つかりました') : '配信中のリンクを確かめます');
  const list = $('#selftest-list');
  const steps = t.steps || [];
  list.hidden = steps.length === 0;
  const sig = JSON.stringify(steps);
  if (list.dataset.sig !== sig) {
    list.dataset.sig = sig;
    list.replaceChildren(...steps.map(s => {
      const li = document.createElement('li');
      li.className = s.skipped ? 'skip' : (s.ok ? 'ok' : 'ng');
      li.innerHTML = '<span><span class="t"></span> <span class="d"></span></span>';
      li.querySelector('.t').textContent = s.name;
      li.querySelector('.d').textContent = '— ' + s.detail;
      return li;
    }));
  }
}


/** 「音声」のページ: 取り込む音の選択と、アプリごとのミキサー。配信中も操作できる。 */
function renderAudioPage(phase) {
  const live = phase === 'live';
  const a = (state && state.audio) || {};
  const cur = live && a.audio_setting != null && a.audio_setting !== '' ? a.audio_setting : settings.audio_device;
  setOptions($('#set-audio'), audioOptions(), cur);
  $('#audio-hint').hidden = !live && false;
  let apps = null;
  if (live && a.mode === 'mix' && Array.isArray(a.mix)) apps = a.mix;
  else if (!live && settings.source === 'monitor' && settings.audio_device === (devices ? devices.auto_audio : '__auto__') && sessions && sessions.supported) {
    apps = sessions.apps.map(x => { const e = (settings.mix || {})[x.key]; return e ? { ...x, vol: e.vol, mute: e.mute } : x; });
  }
  $('#mixer').hidden = !apps;
  if (apps) { renderMixer($('#mixer-list'), apps, live); $('#mixer-empty').hidden = apps.length > 0; }
}

/** ホームの行と、設定の一覧の、右側に出す現在の値。 */
function renderSummaries() {
  const isMusic = settings.source === 'music';
  const q = settings.preset === 'custom' ? 'カスタム' : PRESET_NAMES[settings.preset];
  $('#val-quality').textContent = isMusic ? '音楽モードでは固定' : q;
  const mons = devices ? devices.monitors : [];
  const m = mons.find(x => x.index === settings.monitor_index);
  $('#val-video').textContent = settings.source === 'test' ? 'テスト映像' : settings.source === 'phone' ? 'スマホカメラ' : (m ? m.label.replace(/\(.*$/, '').trim() : '');
  const eqTag = settings.audio_eq_preset && settings.audio_eq_preset !== 'flat' ? ' · EQ' : '';
  $('#val-audio').textContent = audioLabel(settings.audio_device).replace(/ · 自動$/, '').replace(/^PC の音\(ゲーム等\)$/, 'PC の音') + eqTag;
  $('#val-share').textContent = shareText();
  $('#val-music').textContent = settings.lyrics !== false ? '歌詞あり' : '歌詞なし';
  const nRules = (settings.window_rules || []).length;
  $('#val-window').textContent = settings.window_follow === false ? '追従オフ' : (nRules ? `追従オン · ${nRules} 件` : '追従オン');
  $('#val-record').textContent = settings.record && settings.replay_seconds ? '録画 + リプレイ' : settings.record ? '録画' : settings.replay_seconds ? `リプレイ ${settings.replay_seconds} 秒` : 'オフ';
  const nBo = (settings.blackout_rules || []).length;
  $('#val-privacy').textContent = settings.blackout && nBo ? `オン · ${nBo} 件` : 'オフ';
  const nHk = Object.keys(settings.hotkeys || {}).length;
  $('#val-hotkeys').textContent = nHk ? `${nHk} 件` : 'なし';
  $('#val-profiles').textContent = profileItems.length ? `${profileItems.length} 件` : 'なし';
  const ytAuto = settings.yt_clipboard || settings.yt_vrclog;
  $('#val-youtube').textContent = (ytState && ytState.busy) ? '取得中…' : (ytState && ytState.result ? `${ytState.result.height}p` : (ytAuto ? '自動監視' : ''));
}

let stopArmedUntil = 0;
function renderActionBar(phase) {
  if (phase !== 'live') { stopArmedUntil = 0; phoneQrUrl = ''; phoneQrUntil = 0; phoneConnectedPrev = false; }
  const p = $('#btn-primary'), s = $('#btn-secondary');
  const setLabel = (el, text, spin) => {
    const sig = (spin ? '1' : '0') + text;
    if (el.dataset.label === sig) return;
    el.dataset.label = sig;
    el.replaceChildren();
    if (spin) { const i = document.createElement('span'); i.className = 'spin'; i.setAttribute('aria-hidden', 'true'); el.append(i); }
    el.append(document.createTextNode(text));
  };
  if (phase === 'idle') {
    const uState = (state.app_update && state.app_update.state) || 'idle';
    const updating = ['downloading', 'verifying', 'extracting', 'restarting'].includes(uState);
    setLabel(p, updating ? '更新しています…' : '配信を始める', updating);
    const blocked = updating || (settings.source === 'window' && !settings.window_hwnd && !canWaitForWindow()) || state.ffmpeg_ok === false;
    p.disabled = blocked;
    s.hidden = true;
  } else if (phase === 'starting') {
    setLabel(p, '準備しています…', true);
    p.disabled = true;
    s.hidden = false; s.textContent = 'キャンセル'; s.disabled = false; s.classList.remove('armed');
  } else if (phase === 'live') {
    const link = mainLink();
    setLabel(p, Date.now() < copiedUntil ? '✓ コピー済み' : 'リンクをコピー');
    p.disabled = !!link.pending;
    const armed = Date.now() < stopArmedUntil;                         // 止めるのは、2 回押したときだけ(コピーと間違えて止めないため)
    s.hidden = false; s.textContent = armed ? '本当に止める' : '配信を止める'; s.disabled = false;
    s.classList.toggle('armed', armed);
  } else {
    setLabel(p, '停止しています…', true);
    p.disabled = true;
    s.hidden = true;
  }
}

let lastLogSig = '';
function renderLog() {
  if (route !== 'diag') return;
  const lines = state.logs || [];
  const sig = lines.length + ':' + (lines[lines.length - 1] || '');
  if (sig === lastLogSig) return;
  lastLogSig = sig;
  const pre = $('#log');
  const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 24;
  pre.textContent = lines.join('\n');
  if (atBottom) pre.scrollTop = pre.scrollHeight;
}

/* ---------------- 操作 ---------------- */
$$('#seg-source button').forEach(b => b.addEventListener('click', () => {
  settings.source = b.dataset.source;
  if (settings.source === 'window') refreshWindows(true);
  scheduleSave(); render();
}));
$$('#seg-preset button').forEach(b => b.addEventListener('click', () => {
  settings.preset = b.dataset.preset;
  if (settings.preset === 'custom' && devices && devices.presets) {
    // カスタムに切り替えたとき、直前のプリセットの値を出発点にする
    const prev = devices.presets[PRESET_PREV] || devices.presets.compat;
    Object.assign(settings, { height: prev.height, fps: prev.fps, bitrate_kbps: prev.bitrate_kbps, segment: prev.segment, profile: prev.profile });
  }
  PRESET_PREV = settings.preset === 'custom' ? PRESET_PREV : settings.preset;
  scheduleSave(); render();
}));
let PRESET_PREV = 'compat';

$('#sel-monitor').addEventListener('change', e => { settings.monitor_index = +e.target.value; scheduleSave(); });
$('#set-monitor').addEventListener('change', e => { settings.monitor_index = +e.target.value; scheduleSave(); });
$('#sel-window').addEventListener('change', e => {
  settings.window_hwnd = +e.target.value;
  const w = devices.windows.find(x => x.hwnd === settings.window_hwnd);
  settings.window_title = w ? w.title : '';
  scheduleSave();
});
$('#set-encoder').addEventListener('change', e => { settings.encoder = e.target.value; scheduleSave(); });
$('#set-test').addEventListener('change', e => { settings.source = e.target.checked ? 'test' : 'monitor'; scheduleSave(); render(); });
// 取り込む音: 待機中は設定として保存。配信中は、その場で切り替える(同じ種類どうしなら、配信は止まらない)
/** PC では鳴らさない(配信中も、すぐ切り替わる) */
async function saveQuiet(patch) {
  const r = await api('/api/quiet', patch);
  if (r.ok && r.settings) Object.assign(settings, { quiet_local: r.settings.quiet_local, quiet_device: r.settings.quiet_device });
  else toastErr(r.error || '切り替えられませんでした');
  fastPoll();
}
$('#live-quiet').addEventListener('change', e => saveQuiet({ mode: e.target.checked ? 'auto' : 'off' }));
$('#set-quiet-mode').addEventListener('change', e => saveQuiet({ mode: e.target.value }));
$('#set-quiet-device').addEventListener('change', e => saveQuiet({ device: e.target.value }));
async function loadQuietDevices() {
  const sel = $('#set-quiet-device');
  if (document.activeElement === sel) return;
  const d = await api('/api/quiet/devices');
  const opts = [{ id: '', name: '自動で選ぶ' }, ...(d.devices || [])];
  const cur = settings.quiet_device || '';
  if (cur && !opts.some(o => o.id === cur)) opts.push({ id: cur, name: '(いま見つからない機器)' });
  sel.replaceChildren(...opts.map(o => {
    const el = document.createElement('option');
    el.value = o.id; el.textContent = o.name + (o.recommended ? '(おすすめ)' : '');
    return el;
  }));
  sel.value = cur;
}

$('#set-audio').addEventListener('change', async e => {
  const value = e.target.value;
  if (state && state.phase === 'live') {
    const msg = $('#audio-msg');
    msg.hidden = false; msg.textContent = '切り替えています…'; e.target.disabled = true;
    try {
      const r = await api('/api/audio', { audio_device: value });
      if (r.ok) { settings.audio_device = value; msg.hidden = true; toast('取り込む音を切り替えました'); }
      else msg.textContent = r.error || '切り替えられませんでした';
    } catch { msg.textContent = '切り替えられませんでした'; }
    e.target.disabled = false;
    fastPoll();
  } else {
    settings.audio_device = value; scheduleSave(); render();
  }
});
const openSound = async () => { const r = await api('/api/open-sound-settings', {}); if (!r.ok) toastErr(r.error || 'サウンドの設定を開けませんでした'); };
$('#btn-sound-settings').addEventListener('click', openSound);
$('#btn-sound-settings2').addEventListener('click', openSound);
$('#btn-exit-test').addEventListener('click', () => { settings.source = 'monitor'; scheduleSave(); render(); toast('テスト映像をやめました'); });
$('#btn-refresh-windows').addEventListener('click', async () => { const ok = await refreshWindows(true); render(); toast(ok ? 'ウィンドウの一覧を更新しました' : '一覧を更新できませんでした'); });
let diagBusy = false;
async function runDiagnosis() {
  const d = (state && state.diagnosis) || {};
  if (diagBusy || d.running) { fastPoll(); return; }                   // 連打で、何度も、始めない
  diagBusy = true;
  try {
    const r = await api('/api/diagnose', {});
    if (!r.ok && r.error) toastErr(r.error);
  } finally { diagBusy = false; }
  fastPoll();
}
$('#btn-live-selftest').addEventListener('click', async () => {
  const d = (state && state.diagnosis) || {};
  if (!(d.done && (d.findings || []).length) && !d.running) await runDiagnosis();       // まだなら、調べ始めて、結果の画面へ
  go('diag');                                                                            // 調べ終わっていれば、結果を見せる(「もう一度調べる」は、診断のページで)
});
$('#btn-diagnose').addEventListener('click', runDiagnosis);
let liveSwitching = false;
$('#sel-live-window').addEventListener('change', async e => {
  const sel = e.target;
  const m = /^([mw])(\d+)$/.exec(sel.value);
  if (!m || liveSwitching) return;
  liveSwitching = true; sel.disabled = true;                // 切り替えている間は、選び直せない・表示を、元に戻さない
  try {
    const r = await api('/api/window', m[1] === 'm' ? { monitor: +m[2] } : { hwnd: +m[2] });
    toast(r.ok ? r.msg : (r.error || '変えられませんでした'), { error: !r.ok });
  } finally {
    liveSwitching = false; sel.disabled = false; sel.blur();
    fastPoll();
  }
});

$('#btn-live-window-auto').addEventListener('click', async () => {
  if (liveSwitching) return;
  liveSwitching = true;
  try {
    const r = await api('/api/window', { hwnd: 0 });
    toast(r.ok ? r.msg : (r.error || '戻せませんでした'), { error: !r.ok });
  } finally { liveSwitching = false; fastPoll(); }
});
$('#btn-retry-conn').addEventListener('click', () => { failures = 0; fastPoll(); });
// どの操作でも、通信が失敗したときは、何も起きないままにせず、知らせる(取得ループ自身は、自分で数える)
window.addEventListener('unhandledrejection', e => { e.preventDefault(); toast('アプリと通信できませんでした。もう一度お試しください'); });
bindRadioGroup($('#seg-source'));
bindRadioGroup($('#seg-preset'));
$('#set-delay').addEventListener('change', e => {
  const v = Math.max(0, Math.min(2000, parseInt(e.target.value, 10) || 0));
  settings.audio_delay_ms = v; e.target.value = v; scheduleSave();
});
let appUpdateClosing = false;
function renderAppUpdate(phase) {
  const u = (state && state.app_update) || {};
  const busy = ['checking', 'downloading', 'verifying', 'extracting', 'restarting'].includes(u.state);
  const working = ['downloading', 'verifying', 'extracting', 'restarting'].includes(u.state);
  const idle = phase === 'idle';
  $('#app-update-ver').textContent = u.current || (state && state.version) || '';
  $('#app-update-status').textContent = u.status || '起動時に新しいバージョンを自動で確認します';

  const notes = $('#app-update-notes');
  if (u.available && !u.can_apply && u.cannot_apply_reason) {
    notes.textContent = u.cannot_apply_reason;
    notes.hidden = false;
  } else if (u.available && u.notes) {
    notes.textContent = `変更内容: ${u.notes}`;
    notes.hidden = false;
  } else {
    notes.hidden = true;
  }

  const btnCheck = $('#btn-app-check');
  btnCheck.disabled = busy || !idle;
  btnCheck.textContent = u.state === 'checking' ? '確認中…' : '今すぐ確認';

  const btnApply = $('#btn-app-apply');
  btnApply.hidden = !((u.available || working) && u.can_apply);
  btnApply.disabled = busy || !idle;
  btnApply.textContent = working ? '更新中…' : '今すぐ更新';

  const banner = $('#app-update-banner');
  const showBanner = idle && (u.available || working);
  banner.hidden = !showBanner;
  if (showBanner) {
    $('#app-update-banner-msg').textContent = u.state === 'available'
      ? `新しいバージョン v${u.latest} があります`
      : (u.status || '更新しています…');
    const hb = $('#btn-app-update-home');
    hb.hidden = u.state === 'restarting' || !u.can_apply;
    hb.disabled = busy || !idle;
    hb.textContent = working ? '更新中…' : '更新して再起動';
  }

  if (u.state === 'restarting' && !appUpdateClosing) {
    appUpdateClosing = true;
    toast('更新を適用して再起動しています…');
    setTimeout(() => { try { window.close(); } catch { /* noop */ } }, 1200);
  }
}
$('#btn-app-check').addEventListener('click', async () => {
  $('#btn-app-check').disabled = true;
  $('#app-update-status').textContent = '新しいバージョンを確認しています…';
  const r = await api('/api/app-update/check', {});
  if (!r.ok) toastErr(r.error || '確認できませんでした');
  fastPoll();
});
async function applyAppUpdate() {
  const r = await api('/api/app-update/apply', {});
  if (!r.ok) toastErr(r.error || '更新を始められませんでした');
  else toast(r.msg || '更新を始めました');
  fastPoll();
}
$('#btn-app-apply').addEventListener('click', applyAppUpdate);
$('#btn-app-update-home').addEventListener('click', applyAppUpdate);

let compTimer = null;
async function refreshComponents() {
  try {
    const c = await api('/api/components');
    if (!c || !c.items) return;
    $('#set-autoupdate').checked = !!c.auto;
    $('#comp-status').textContent = c.checking ? '最新版を確認しています…' : (c.status || '確認していません');
    $('#btn-comp-check').disabled = c.checking || (state && state.phase !== 'idle');
    const list = $('#comp-list');
    list.replaceChildren(...c.items.map(it => {
      const row = document.createElement('div');
      row.className = 'cell';
      const v = (it.version || '').replace(/ Copyright.*$/, '').replace(/\(built.*$/, '').replace(/^ffmpeg version /, '').replace(/^cloudflared version /, '');
      row.innerHTML = '<span class="cell-label"></span><span class="cell-value"></span>';
      row.children[0].textContent = it.label;
      row.children[1].textContent = `${v.trim() || '?'}${it.source === 'updated' ? '(更新版)' : ''}`;
      return row;
    }));
    $('#val-parts').textContent = c.auto ? '自動' : '手動';
    clearTimeout(compTimer);
    if (c.checking) compTimer = setTimeout(refreshComponents, 2000);
  } catch { /* 次回 */ }
}
$('#btn-comp-check').addEventListener('click', async () => {
  $('#btn-comp-check').disabled = true;
  $('#comp-status').textContent = '最新版を確認しています…';
  const r = await api('/api/components/check', {});
  if (!r.ok) $('#comp-status').textContent = r.error || '確認できませんでした';
  else compTimer = setTimeout(refreshComponents, 1500);
});
$('#set-autoupdate').addEventListener('change', e => api('/api/components/auto', { auto_update: e.target.checked }));
$('#set-lowlatency').addEventListener('change', e => { settings.low_latency = e.target.checked; scheduleSave(); });
$('#set-adaptive').addEventListener('change', e => { settings.adaptive_bitrate = e.target.checked; scheduleSave(); });
$('#set-cursor').addEventListener('change', e => { settings.show_cursor = e.target.checked; scheduleSave(); });
$('#set-browser-draw').addEventListener('change', async e => {
  const on = e.target.checked;
  const r = await api('/api/browser-draw', { on }).catch(() => ({ ok: false }));
  toast(r.ok ? r.msg : (r.error || '切り替えられませんでした'), { error: !r.ok });
  if (r.ok) settings.browser_keep_drawing = on; else e.target.checked = !on;
});
$('#set-notify-sound').addEventListener('change', e => { settings.notify_sound = e.target.checked; scheduleSave(); });
$('#set-music-source').addEventListener('change', e => { settings.music_source = e.target.value; scheduleSave(); render(); });
/** 音楽の画面の見た目は、配信中も変えられる(配信中の画面に、すぐ映る)。止まっているときは、ふつうに保存する */
async function saveMusicLook(patch) {
  Object.assign(settings, patch);
  if (!state || state.phase === 'idle') { scheduleSave(); return; }
  const r = await api('/api/music-look', patch);
  if (!r.ok) toastErr(r.error || '変えられませんでした');
}
$('#set-lyric-style').addEventListener('change', e => saveMusicLook({ lyric_style: e.target.value }));
$('#set-music-blur').addEventListener('change', e => saveMusicLook({ music_blur_bg: e.target.checked }));
$('#set-music-theme').addEventListener('change', e => saveMusicLook({ music_color_theme: e.target.checked }));
$('#set-music-beat').addEventListener('change', e => saveMusicLook({ music_beat_react: e.target.checked }));
$('#set-music-trans').addEventListener('change', e => saveMusicLook({ music_transition: e.target.checked }));
$('#set-music-progress').addEventListener('change', e => saveMusicLook({ music_progress: e.target.checked }));
$('#set-music-vis').addEventListener('change', e => saveMusicLook({ music_visualizer: e.target.checked }));
let lowPrioBusy = false;
$('#set-lowprio').addEventListener('change', async e => {                  // 配信中でも、すぐ反映する(保存も、その場で)
  const el = e.target, want = el.checked;
  lowPrioBusy = true;
  try {
    const r = await api('/api/low-priority', { enabled: want });
    if (r.ok) { settings.low_priority = want; toast(r.msg); }
    else { el.checked = !want; toast(r.error || '切り替えられませんでした'); }
  } finally { lowPrioBusy = false; fastPoll(); }
});
$('#set-compress').addEventListener('change', e => { settings.audio_compress = e.target.checked; scheduleSave(); });
$('#set-autolevel').addEventListener('change', e => { settings.audio_level = e.target.checked; scheduleSave(); });

const EQ_PRESET_FALLBACK = {
  flat:  { gains: [0, 0, 0, 0, 0],   desc: '音質を変えず、そのまま届けます。' },
  movie: { gains: [-2, -1, 4, 3, 1], desc: 'こもった低音を抑え、セリフや声を聞きやすくします。' },
  bass:  { gains: [6, 4, 0, 1, 3],   desc: '迫力のある重低音と抜けのよい高音にします。' },
  vocal: { gains: [-2, 0, 4, 4, 2],  desc: '歌声やアコースティック楽器を前に出します。' },
  club:  { gains: [5, 2, -2, 2, 5],  desc: '低音と高音を強調したクラブ・ダンスワールド向けです。' },
  night: { gains: [-4, -1, 3, 2, -2], desc: '響く低音や刺さる高音を抑え、小音量でも聞きやすくします。' },
};
function eqPresetMap() { return (devices && devices.eq_presets) || EQ_PRESET_FALLBACK; }
function eqCurrentGains() {
  const p = settings.audio_eq_preset || 'flat';
  if (p === 'custom') {
    const arr = Array.isArray(settings.audio_eq_bands) ? settings.audio_eq_bands : [0, 0, 0, 0, 0];
    return [0, 1, 2, 3, 4].map(i => Math.max(-12, Math.min(12, parseInt(arr[i], 10) || 0)));
  }
  const map = eqPresetMap();
  return ((map[p] && map[p].gains) || [0, 0, 0, 0, 0]).slice(0, 5);
}
function fmtDb(v) { return v > 0 ? `+${v} dB` : `${v} dB`; }
function renderEq() {
  const p = settings.audio_eq_preset || 'flat';
  const sel = $('#set-eq-preset');
  if (document.activeElement !== sel) sel.value = p;
  const map = eqPresetMap();
  $('#eq-desc').textContent = p === 'custom'
    ? '5 つの帯域を -12〜+12 dB で自由に調整できます。'
    : ((map[p] && map[p].desc) || '音質を変えず、そのまま届けます。');
  const gains = eqCurrentGains();
  for (let i = 0; i < 5; i++) {
    const sl = $(`#eq-${i}`), val = $(`#eq-${i}-val`);
    if (document.activeElement !== sl) sl.value = String(gains[i]);
    fillTrack(sl);                                   // つまみの左側の塗りを、値に合わせる
    val.textContent = fmtDb(gains[i]);
  }
}
$('#set-eq-preset').addEventListener('change', e => {
  const p = e.target.value;
  if (p === 'custom' && settings.audio_eq_preset !== 'custom') {
    settings.audio_eq_bands = eqCurrentGains();
  }
  settings.audio_eq_preset = p;
  if (p !== 'custom') {
    const map = eqPresetMap();
    if (map[p] && map[p].gains) settings.audio_eq_bands = map[p].gains.slice(0, 5);
  }
  renderEq();
  scheduleSave();
});
for (let i = 0; i < 5; i++) {
  $(`#eq-${i}`).addEventListener('input', e => {
    const v = Math.max(-12, Math.min(12, parseInt(e.target.value, 10) || 0));
    const cur = eqCurrentGains();
    cur[i] = v;
    settings.audio_eq_preset = 'custom';
    settings.audio_eq_bands = cur;
    $(`#eq-${i}-val`).textContent = fmtDb(v);
    fillTrack(e.target);
    $('#set-eq-preset').value = 'custom';
    $('#eq-desc').textContent = '5 つの帯域を -12〜+12 dB で自由に調整できます。';
    scheduleSave();
  });
}
$('#btn-eq-reset').addEventListener('click', () => {
  settings.audio_eq_preset = 'flat';
  settings.audio_eq_bands = [0, 0, 0, 0, 0];
  renderEq();
  scheduleSave();
});
$('#set-lyrics').addEventListener('change', e => { settings.lyrics = e.target.checked; scheduleSave(); });
$('#set-tunnel').addEventListener('change', e => { settings.tunnel = e.target.checked; scheduleSave(); render(); });
$('#set-rtsp-tunnel').addEventListener('change', e => { settings.rtsp_tunnel = e.target.checked; scheduleSave(); render(); });
$('#btn-speed').addEventListener('click', async () => {
  const r = await api('/api/speedtest', {});
  if (!r.ok) toastErr(r.error || '測れませんでした');
  fastPoll();
});
$('#btn-speed-apply').addEventListener('click', () => {
  const rec = state && state.speedtest && state.speedtest.recommendation;
  if (!rec) return;
  settings.preset = rec.preset; scheduleSave(); render();
  toast(`画質を「${rec.label}」にしました`);
});
$('#btn-profile-save').addEventListener('click', async () => {
  const name = $('#profile-name').value;
  const r = await api('/api/profiles/save', { name, settings });
  const msg = $('#profile-msg');
  if (r.ok) { profileItems = r.items; $('#profile-name').value = ''; msg.textContent = `「${name.trim()}」を保存しました`; toast('設定セットを保存しました'); render(); }
  else msg.textContent = r.error || '保存できませんでした';
});
$('#home-profile').addEventListener('change', e => { const v = e.target.value; e.target.value = ''; if (v) applyProfile(v); });
$('#set-topaz').addEventListener('change', e => { settings.topaz = e.target.checked; scheduleSave(); render(); });
$('#set-topaz-key').addEventListener('input', e => { settings.topaz_key = e.target.value.trim(); scheduleSave(); });
$('#set-liveswitch').addEventListener('change', e => { settings.live_switch = e.target.checked; scheduleSave(); });
$('#set-follow').addEventListener('change', e => { settings.window_follow = e.target.checked; scheduleSave(); render(); });
$('#btn-rule-sel').addEventListener('click', () => {
  const w = ((devices && devices.windows) || []).find(x => x.hwnd === settings.window_hwnd);
  if (!w) { toast('ホームで、先に、ウィンドウを選んでください'); return; }
  addRule(ruleFromWindow(w));
});
$('#sel-rule-add').addEventListener('change', e => {
  const w = ((devices && devices.windows) || []).find(x => String(x.hwnd) === e.target.value);
  e.target.value = '';
  if (w) addRule(ruleFromWindow(w));
});
$('#btn-rule-lol').addEventListener('click', () => {
  const rules = (devices && devices.lol_rules) || [];
  rules.forEach(r => { if (!(settings.window_rules || []).some(x => x.exe === r.exe && x.title === r.title)) addRule(r); });
  settings.source = 'window'; scheduleSave(); render();
});
$('#btn-idle-pick').addEventListener('click', () => $('#idle-file').click());
$('#idle-file').addEventListener('change', async e => {
  const f = e.target.files && e.target.files[0];
  e.target.value = '';
  if (!f) return;
  if (f.size > 10 * 1000 * 1000) { toast('画像が大きすぎます(10 MB まで)'); return; }
  const r = await fetch('/api/idle-image/upload', { method: 'POST', headers: { 'X-Token': TOKEN, 'Content-Type': f.type || 'application/octet-stream' }, body: f })
    .then(x => x.json().catch(() => ({}))).catch(() => ({}));
  if (r.ok) { toast('待機の画像を設定しました'); idleHas = null; await refreshIdleThumb(); }
  else toastErr(r.error || '画像を設定できませんでした');
});
$('#btn-idle-clear').addEventListener('click', async () => {
  const r = await api('/api/idle-image/clear', {});
  if (r.ok) { toast('黒に戻しました'); idleHas = null; await refreshIdleThumb(); }
  else toastErr(r.error || '黒に戻せませんでした');
});
$('#btn-copy-topaz').addEventListener('click', async () => {
  const r = await api('/api/copy', { key: 'topaz_rtsp' });
  toast(r.ok ? 'TopazChat のリンクをコピーしました' : (r.error || 'コピーできませんでした'), { error: !r.ok });
});
$('#btn-copy-rtsp').addEventListener('click', async () => {
  const r = await api('/api/copy', { key: 'public_rtsp' });
  toast(r.ok ? '低遅延リンクをコピーしました' : (r.error || 'コピーできませんでした'), { error: !r.ok });
});
$('#set-lan').addEventListener('change', e => { settings.lan = e.target.checked; scheduleSave(); });
$('#set-link-token').addEventListener('change', e => { settings.link_token = e.target.checked; scheduleSave(); });

/** 短い通知音(Web Audio API。外部ファイル不要・CSP 準拠)。 */
let chimeCtx = null;
function playChime(kind) {
  if (settings && settings.notify_sound === false) return;
  try {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return;
    if (!chimeCtx) chimeCtx = new Ctx();
    const fire = () => {
      const now = chimeCtx.currentTime;
      const notes = kind === 'ok' ? [[587.3, 0, 0.12], [880.0, 0.12, 0.18]]
        : kind === 'warn' ? [[440.0, 0, 0.14], [329.6, 0.14, 0.2]]
          : [[659.25, 0, 0.14]];
      notes.forEach(([freq, off, dur]) => {
        const osc = chimeCtx.createOscillator();
        const gain = chimeCtx.createGain();
        osc.type = 'sine';
        osc.frequency.setValueAtTime(freq, now + off);
        gain.gain.setValueAtTime(0.001, now + off);
        gain.gain.exponentialRampToValueAtTime(0.14, now + off + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.001, now + off + dur);
        osc.connect(gain); gain.connect(chimeCtx.destination);
        osc.start(now + off); osc.stop(now + off + dur + 0.02);
      });
    };
    if (chimeCtx.state === 'suspended') chimeCtx.resume().then(fire).catch(() => {});
    else fire();
  } catch { /* 再生不可時は無視 */ }
}

/** 回線瞬断からの自動復帰を音とトーストで知らせ、新リンクを自動コピーする。 */
let lastTunnelEventSeq = null;
function renderTunnelEvent(st) {
  const ev = st.tunnel_event || {};
  if (st.phase !== 'live') { lastTunnelEventSeq = null; return; }
  if (lastTunnelEventSeq === null || (ev.seq || 0) < lastTunnelEventSeq) { lastTunnelEventSeq = ev.seq || 0; return; }
  if ((ev.seq || 0) > lastTunnelEventSeq) {
    lastTunnelEventSeq = ev.seq;
    if (ev.kind === 'recovered') {
      playChime('ok');
      const link = mainLink();
      if (!link.pending && link.key) {
        api('/api/copy', { key: link.key }).then(r => {
          if (r.ok) copiedUntil = Date.now() + 3000;
          toast(r.ok ? '回線が復帰しました。新しいリンクをコピーしました' : '回線が復帰しました。新しいリンクを貼り直してください');
        });
      } else toast('回線が復帰しました');
    } else if (ev.kind === 'reconnecting') {
      playChime('info');
      toast('外部公開が切れたため、自動でつなぎ直しています…');
    } else if (ev.kind === 'failed') {
      playChime('warn');
    }
  }
}

/** VRChat のワールド移動(ログを読んで、知らせる)。 */
let worldBusy = false, worldSeen = null;
function renderWorld(st) {
  const w = st.world || {}, chip = $('#world-chip');
  if (st.phase !== 'live') { worldSeen = null; chip.hidden = true; return; }
  if (worldSeen === null || (w.count || 0) < worldSeen) worldSeen = w.count || 0;     // 配信を始めた時点までは、知らせない(回数が減ったら、数え直す)
  if ((w.count || 0) > worldSeen) {
    worldSeen = w.count;
    playChime('info');
    if (settings.world_autocopy && !mainLink().pending) {
      const k = mainLink().key;
      api('/api/copy', { key: k }).then(r => { copiedUntil = Date.now() + 3000; toast(r.ok ? 'ワールドが変わりました。リンクをコピーしました' : 'ワールドが変わりました。リンクを貼り直してください'); });
    } else toast('ワールドが変わりました。リンクを貼り直してください');
  }
  const ago = w.at ? Math.max(0, Math.round(Date.now() / 1000 - w.at)) : null;
  const show = w.on && ago !== null && ago < 180;
  chip.hidden = !show;
  if (show) chip.textContent = `ワールドが変わりました(${ago < 60 ? `${ago} 秒前` : `${Math.round(ago / 60)} 分前`})。見ている人は、リンクの貼り直しが、必要かもしれません。`;
}
async function sendWorld(body) {
  worldBusy = true;
  try {
    const r = await api('/api/world', body);
    toast(r.ok ? r.msg : (r.error || '切り替えられませんでした'), { error: !r.ok });
    if (r.ok) Object.assign(settings, { world_watch: body.watch ?? settings.world_watch, world_autocopy: body.autocopy ?? settings.world_autocopy });
  } finally { worldBusy = false; fastPoll(); }
}
$('#set-world-watch').addEventListener('change', e => sendWorld({ watch: e.target.checked }));
$('#set-world-autocopy').addEventListener('change', e => sendWorld({ autocopy: e.target.checked }));

/** 視聴リンクの作り直し(2 回押したときだけ。古いリンクで見ている人は、見られなくなる)。 */
let rotateArmedUntil = 0, rotateBusy = false;
function renderRotate() {
  const b = $('#btn-rotate-link');
  const link = mainLink();
  b.hidden = !!link.pending || !link.url;
  const armed = Date.now() < rotateArmedUntil;
  b.textContent = rotateBusy ? '作り直しています…' : armed ? 'もう一度押すと、古いリンクが使えなくなります' : 'リンクを作り直す';
  b.classList.toggle('armed', armed);
  b.disabled = rotateBusy;
}
$('#btn-rotate-link').addEventListener('click', async () => {
  if (rotateBusy) return;
  if (Date.now() >= rotateArmedUntil) {
    rotateArmedUntil = Date.now() + 3500;
    renderRotate();
    setTimeout(renderRotate, 3600);
    return;
  }
  rotateArmedUntil = 0; rotateBusy = true; renderRotate();
  try {
    const r = await api('/api/rotate-link', {});
    toast(r.ok ? r.msg : (r.error || '作り直せませんでした'), { error: !r.ok });
  } finally { rotateBusy = false; renderRotate(); fastPoll(); }
});
$('#set-height').addEventListener('change', e => { settings.height = +e.target.value; scheduleSave(); });
$('#set-fps').addEventListener('change', e => { settings.fps = +e.target.value; scheduleSave(); });
$('#set-bitrate').addEventListener('change', e => {
  const v = Math.max(500, Math.min(30000, parseInt(e.target.value, 10) || 4000));
  settings.bitrate_kbps = v; e.target.value = v; scheduleSave();
});
$('#set-profile').addEventListener('change', e => { settings.profile = e.target.value; scheduleSave(); });

$('#btn-primary').addEventListener('click', async () => {
  const phase = state.phase;
  if (phase === 'idle') {
    clearTimeout(saveTimer);
    autoCopied = '';
    state.phase = 'starting'; render();
    const res = await api('/api/start', { settings });
    if (!res.ok) {
      state.phase = 'idle';
      render();
      toastErr(res.error || '配信を始められませんでした');
    }
    fastPoll();
  } else if (phase === 'live') {
    copyMain();
  }
});
$('#btn-copy-inline').addEventListener('click', copyMain);
// リンクは既定で伏せる(画面配信に操作画面が映っても、視聴者に読まれないように)。表示は 10 秒で自動で伏せ直す
let revealTimer = 0;
function setLinkRevealed(on) {
  const input = $('#link-main'), btn = $('#btn-reveal-link');
  input.type = on ? 'text' : 'password';
  btn.textContent = on ? '隠す' : '表示';
  btn.setAttribute('aria-pressed', on ? 'true' : 'false');
  clearTimeout(revealTimer);
  if (on) revealTimer = setTimeout(() => setLinkRevealed(false), 10000);
}
$('#btn-reveal-link').addEventListener('click', () => setLinkRevealed($('#link-main').type === 'password'));

/** いま表示しているリンクをコピーする(下の主ボタンと、リンク欄のボタンの両方から使う)。 */
async function copyMain() {
  const link = mainLink();
  if (link.pending) return;
  const r = await api('/api/copy', { key: link.key });
  if (r.ok) { copiedUntil = Date.now() + 2500; toast('リンクをコピーしました'); }
  else toastErr(r.error || 'コピーできませんでした');
  render();
}
$('#btn-secondary').addEventListener('click', async () => {
  if (state && state.phase === 'live' && Date.now() >= stopArmedUntil) {
    stopArmedUntil = Date.now() + 3500;
    toast('もう一度押すと、配信を止めます(間違えて止めないための確認です)');
    render();
    setTimeout(() => { if (state) render(); }, 3600);
    return;
  }
  stopArmedUntil = 0;
  $('#btn-secondary').disabled = true;
  try { await api('/api/stop', {}); } finally { $('#btn-secondary').disabled = false; }
  fastPoll();
});
$('#btn-selftest').addEventListener('click', async () => { await api('/api/selftest', {}); fastPoll(); });
/* ---------------- 診断レポート(重い・送れないとき)---------------- */
$('#btn-stutter').addEventListener('click', async () => {             // カクついた瞬間の印(そのときの記録を残す)
  const b = $('#btn-stutter');
  b.disabled = true;
  try {
    const r = await api('/api/stutter', {});
    if (r.ok) toast(r.msg); else toastErr(r.error || '記録できませんでした');
  } catch (e) {
    toastErr('記録できませんでした');
  } finally {
    setTimeout(() => { b.disabled = false; }, 3000);                 // 押しすぎを防ぐ(記録は、3 秒より短い間隔では残らない)
  }
});
let reportBusy = false;
$('#btn-report').addEventListener('click', async () => {
  if (reportBusy) return;
  reportBusy = true;
  const b = $('#btn-report');
  b.disabled = true; b.textContent = '作っています…';
  $('#report-status').textContent = state && state.phase === 'idle' ? '作っています(圧縮の速さを試すので、10 秒ほどかかります)…' : '作っています…';
  try {
    const r = await api('/api/report', {});
    if (!r.ok) { $('#report-status').textContent = '作れませんでした'; toastErr(r.error || '作れませんでした'); return; }
    const fs = r.findings || [];
    $('#report-status').textContent = 'できました。いちばん上が、原因の見立てです';
    $('#report-list').replaceChildren(...fs.map(findingRow));
    $('#report-text').textContent = r.text || '';
    $('#report-send').hidden = false;
    $('#report-full').hidden = false;
  } finally {
    reportBusy = false; b.disabled = false; b.textContent = 'もう一度作る';
  }
});
$('#btn-report-copy').addEventListener('click', async () => {
  const b = $('#btn-report-copy');
  try { await navigator.clipboard.writeText($('#report-text').textContent); b.textContent = '✓ コピー済み'; } catch { b.textContent = '失敗'; toast('コピーできませんでした'); }
  setTimeout(() => (b.textContent = 'コピー'), 1800);
});
$('#btn-report-save').addEventListener('click', async () => {
  const r = await api('/api/report/save', {});
  if (r.ok) toast(r.msg); else toastErr(r.error || '保存できませんでした');
});
$('#btn-report-github').addEventListener('click', async () => {
  const r = await api('/api/report/github', {});
  if (r.ok) toast('ブラウザーで、報告ページを開きました。保存したファイルを添えて、「Create」を押してください'); else toastErr(r.error || '開けませんでした');
});

$('#btn-copylog').addEventListener('click', async () => {
  const b = $('#btn-copylog');
  try { await navigator.clipboard.writeText((state.logs || []).join('\n')); b.textContent = '✓ コピー済み'; } catch { b.textContent = '失敗'; toast('ログをコピーできませんでした'); }
  setTimeout(() => (b.textContent = 'コピー'), 1800);
});
$('#link-main').addEventListener('focus', e => e.target.select());

/* ---------------- YouTube (HD リンク作成)---------------- */
let ytState = null;
let ytCopiedUntil = 0;
let ytSettingsBusy = false;

function fmtYtRemaining(expiresUnix) {
  const rem = Math.max(0, Math.floor((expiresUnix || 0) - Date.now() / 1000));
  if (rem <= 60) return '期限切れ間近(再取得してください)';
  const h = Math.floor(rem / 3600);
  const m = Math.floor((rem % 3600) / 60);
  return h > 0 ? `残り ${h}時間${m}分` : `残り ${m}分`;
}

async function refreshYt() {
  try {
    const y = await api('/api/yt');
    if (y && typeof y.busy === 'boolean') {
      ytState = y;
      renderYouTube();
      if (settings) renderSummaries();
    }
  } catch { /* 次回 */ }
}

function renderYouTube() {
  if (settings && !ytSettingsBusy) {
    $('#set-yt-clipboard').checked = !!settings.yt_clipboard;
    $('#set-yt-vrclog').checked = !!settings.yt_vrclog;
    $('#set-yt-allow720').checked = !!settings.yt_allow720;
    $('#set-yt-auto-update').checked = settings.yt_auto_update !== false;
  }
  const y = ytState || { busy: false, message: '', error: '', result: null, history: [], engine: {} };
  const busy = !!y.busy;
  $('#btn-yt-resolve').disabled = busy;
  $('#btn-yt-force').disabled = busy;
  $('#btn-yt-resolve').textContent = busy ? '取得中…' : 'リンクを作る';
  $('#yt-status').textContent = busy ? (y.message || 'HD リンクを取得しています…') : (y.message || 'URL を入力して「リンクを作る」を押してください');

  const errEl = $('#yt-error');
  errEl.hidden = !y.error;
  if (y.error) errEl.textContent = y.error;

  const res = y.result;
  const card = $('#yt-result-card');
  card.hidden = !res;
  if (res) {
    $('#yt-res-title').textContent = res.title || res.video_id || '';
    $('#yt-res-meta').textContent = `${res.height || 1080}p · ${fmtYtRemaining(res.expires_unix)}`;
    const urlInput = $('#yt-res-url');
    if (document.activeElement !== urlInput) urlInput.value = res.url || '';
    $('#btn-yt-copy').textContent = Date.now() < ytCopiedUntil ? '✓ コピー済み' : 'コピー';
  }

  const eng = y.engine || {};
  const ytVer = eng.yt_dlp || '不明';
  const ejsVer = eng.yt_dlp_ejs || '不明';
  $('#yt-engine-ver').textContent = `yt-dlp ${ytVer} / yt-dlp-ejs ${ejsVer}`;
  $('#yt-engine-msg').textContent = eng.updating ? '更新を確認しています…' : (eng.message || 'PyPI から最新版の取得ができます');
  $('#btn-yt-update').disabled = !!eng.updating;
  $('#btn-yt-update').textContent = eng.updating ? '更新中…' : '今すぐ更新';

  const hist = Array.isArray(y.history) ? y.history : [];
  const listEl = $('#yt-history-list');
  $('#yt-history-empty').hidden = hist.length > 0;
  listEl.hidden = hist.length === 0;
  const sig = JSON.stringify(hist);
  if (listEl.dataset.sig !== sig) {
    listEl.dataset.sig = sig;
    listEl.replaceChildren(...hist.map(item => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'cell choice yt-hist-item';
      const text = document.createElement('span');
      text.className = 'cell-text';
      const label = document.createElement('span');
      label.className = 'cell-label';
      label.textContent = item.title || item.video_id || '';
      const sub = document.createElement('span');
      sub.className = 'cell-sub mono';
      sub.textContent = item.url || '';
      text.append(label, sub);
      btn.append(text);
      btn.addEventListener('click', () => {
        $('#yt-url').value = item.url || '';
        $('#yt-url').focus();
        toast('履歴から URL を入力しました');
      });
      return btn;
    }));
  }
}

async function submitYtResolve(force) {
  const url = ($('#yt-url').value || '').trim();
  const r = await api('/api/yt/resolve', { url, force: !!force, allow720: !!(settings && settings.yt_allow720) });
  if (!r.ok) {
    toastErr(r.error || '取得を開始できませんでした');
  } else {
    ytCopiedUntil = 0;
    await refreshYt();
    fastPoll();
  }
}

$('#btn-yt-resolve').addEventListener('click', () => submitYtResolve(false));
$('#btn-yt-force').addEventListener('click', () => submitYtResolve(true));
$('#yt-url').addEventListener('keydown', e => {
  if (e.key === 'Enter') {
    e.preventDefault();
    submitYtResolve(false);
  }
});
$('#btn-yt-copy').addEventListener('click', async () => {
  const r = await api('/api/yt/copy', {});
  if (r.ok) {
    ytCopiedUntil = Date.now() + 2500;
    toast('HD リンクをコピーしました');
    renderYouTube();
  } else {
    toastErr(r.error || 'コピーできませんでした');
  }
});
$('#btn-yt-update').addEventListener('click', async () => {
  const r = await api('/api/yt/engine-update', {});
  if (!r.ok) toastErr(r.error || '更新を始められませんでした');
  else toast('エンジンの更新を確認しています…');
  await refreshYt();
  fastPoll();
});

async function saveYtSetting(key, checked) {
  ytSettingsBusy = true;
  try {
    const r = await api('/api/yt/settings', { [key]: checked });
    if (r.ok) {
      if (settings) settings[key] = checked;
      if (r.settings && settings) Object.assign(settings, r.settings);
    } else {
      toastErr(r.error || '設定を保存できませんでした');
      renderYouTube();
    }
  } finally {
    ytSettingsBusy = false;
    fastPoll();
  }
}
$('#set-yt-clipboard').addEventListener('change', e => saveYtSetting('yt_clipboard', e.target.checked));
$('#set-yt-vrclog').addEventListener('change', e => saveYtSetting('yt_vrclog', e.target.checked));
$('#set-yt-allow720').addEventListener('change', e => saveYtSetting('yt_allow720', e.target.checked));
$('#set-yt-auto-update').addEventListener('change', e => saveYtSetting('yt_auto_update', e.target.checked));

/* ---------------- 取得ループ ---------------- */
async function refreshWindows(force) {
  if (!devices) return false;
  const now = Date.now();
  if (!force && now - lastWindowsFetch < 2500) return false;
  if (document.activeElement === $('#sel-window') || document.activeElement === $('#sel-live-window') || ['sel-pip-window', 'sel-pip-corner', 'sel-pip-size'].includes(document.activeElement && document.activeElement.id)) return false;  // 選択肢を開いている間は入れ替えない
  lastWindowsFetch = now;
  try {
    const d = await api('/api/devices');
    if (document.activeElement === $('#sel-window') || document.activeElement === $('#sel-live-window') || ['sel-pip-window', 'sel-pip-corner', 'sel-pip-size'].includes(document.activeElement && document.activeElement.id)) return false;       // 待っている間に、開かれた
    if (d.windows) { devices.windows = d.windows; }
    if (d.apps && document.activeElement !== $('#set-audio')) { devices.apps = d.apps; }
    if (d.ready && !devices.ready) devices = d;
    if (settings && settings.source === 'monitor') {
      const ss = await api('/api/sessions');
      if (ss && ss.apps) sessions = ss;
    }
    return true;
  } catch { return false; /* 次回 */ }
}

let pollTimer = null;
let focusBeforeOffline = null;
function setOffline(on) {
  const ov = $('#offline');
  if (ov.hidden === !on) return;
  if (on) focusBeforeOffline = document.activeElement;
  ov.hidden = !on;
  $('#stage').inert = on; $('#sidebar').inert = on;                 // 背面のボタンを、キーボードで押せないようにする
  if (on) $('#btn-retry-conn').focus();
  else {                                                            // 戻ったら、操作していた場所に、フォーカスを戻す
    const back = focusBeforeOffline && document.contains(focusBeforeOffline) && focusBeforeOffline.getClientRects().length > 0 && !focusBeforeOffline.disabled ? focusBeforeOffline : $('#main');
    focusBeforeOffline = null;
    back.focus({ preventScroll: true });
  }
}
function schedulePoll(ms) { clearTimeout(pollTimer); pollTimer = setTimeout(tick, ms); }
let fastWanted = false;                             // 取得の最中に、「すぐ取り直して」と頼まれた
function fastPoll() { if (ticking) { fastWanted = true; return; } schedulePoll(150); }

let ticking = false;
async function tick() {
  if (ticking) return;                              // 取得は、同時に 1 本だけ(「つなぎ直す」の連打などで、ループが増えないように)
  ticking = true;
  try {
    state = await api('/api/state');
    if (state._status === 403) throw new Error('forbidden');
    failures = 0;
    setOffline(false);
    if (!settings || (!userTouchedSettings && state.phase === 'idle')) settings = { ...state.settings };
    forceSimpleSettings();
    if (state.phase !== 'idle' && state.settings) {
      const keep = (boTimer || boInFlight) ? { blackout: settings.blackout, blackout_rules: settings.blackout_rules } : {};        // 「プライバシー」を編集して、送る前のものは、サーバーの古い値で、消さない
      settings = { ...settings, ...state.settings, ...keep };
    }
    if (!devices || !devices.ready) {
      devices = await api('/api/devices');
    } else if ((state.phase === 'idle' && (settings.source === 'window' || settings.source === 'monitor' || settings.source === 'music'))
               || (state.phase === 'live' && (state.follow || route === 'privacy'))) {                 // 配信中に切り替えられるとき(ウィンドウ配信・画面で始めた切り替えモード)
      await refreshWindows(false);                  // 配信中も、ウィンドウの一覧を、新しくしておく(「映すウィンドウ」を、選び直せるように)
    }
    if (route === 'youtube' || (ytState && (ytState.busy || (ytState.engine && ytState.engine.updating)))) {
      await refreshYt();
    }
    render();
  } catch {
    failures++;
    if (failures >= 3) setOffline(true);
  } finally {
    ticking = false;
  }
  const phase = state && state.phase;
  const appUpdating = state && state.app_update && ['checking', 'downloading', 'verifying', 'extracting', 'restarting'].includes(state.app_update.state);
  const ytBusy = ytState && (ytState.busy || (ytState.engine && ytState.engine.updating));
  const wanted = fastWanted;
  fastWanted = false;
  schedulePoll(wanted ? 150 : (phase === 'starting' || phase === 'stopping' || appUpdating || ytBusy ? 350 : (phase === 'live' ? 500 : 1000)));
}

(async function init() {
  applyRoute();
  try {
    state = await api('/api/state');
    settings = { ...state.settings };
    forceSimpleSettings();
    PRESET_PREV = settings.preset === 'custom' ? 'compat' : settings.preset;
    devices = await api('/api/devices');
    await refreshYt();
    render();
    loadProfiles();
  } catch { /* tick が再試行する */ }
  tick();
})();

// S12: 配信中に、誤ってウィンドウを閉じると、見ている人全員の映像が切れる。閉じる前に確かめる
window.addEventListener('beforeunload', e => {
  if (state && state.phase === 'live') { e.preventDefault(); e.returnValue = ''; }
});
