// Klipku UI (tanpa framework).
const $ = (id) => document.getElementById(id);
const isWeb = !window.klipku;
const K = window.klipku || {
  backendInfo: async () => {
    const res = await fetch('/web-info');
    if (!res.ok) throw new Error('Mesin web gagal dihubungi.');
    return res.json();
  },
  openExternal: (url) => window.open(url, '_blank', 'noopener,noreferrer'),
  pickVideo: () => pickBrowserFile('.mp4,.mov,.mkv,.webm,.m4v,.avi'),
  pickImage: () => pickBrowserFile('.png,.jpg,.jpeg,.webp'),
  pathForFile: (file) => file,
};

// Konfigurasi Kreator untuk layar awal & tombol "Dukung Kreator".
const CREATOR = {
  youtubeHandle: '@klipku.studio',
  youtubeUrl: 'https://www.youtube.com/channel/UC_OhI-HCZ65iOma2utL3B7A?sub_confirmation=1',
  saweriaUrl: 'https://saweria.co/rayacill',
};

let B = null; // { url, token }
let APP_VERSION = '';
let filePaths = [];
let submitting = false;
let current = null; // id sesi yang sedang dibuka
let es = null; // EventSource progres
let settingsCache = null;
let ready = { ok: false, missing: [] };
let manualCompileMode = false;

const FORMAT_LABEL = { face916: 'Face 9:16', gaming916: 'Gaming', blurbg916: 'Blur BG', square: 'Square', landscape: 'Landscape' };
const STAGES = ['fetch', 'transcribe', 'detect', 'render'];
const STAGE_LABEL = { queued: 'Menunggu antrian', fetch: 'Ambil video', transcribe: 'Transkrip', detect: 'Cari momen', render: 'Render', done: 'Selesai', error: 'Gagal', cancelled: 'Dibatalkan' };
// bobot tiap tahap terhadap total progres (render paling lama)
const WEIGHT = { fetch: 0.15, transcribe: 0.30, detect: 0.10, render: 0.45 };
const RUNNING = ['queued', 'fetch', 'transcribe', 'detect', 'render'];
const NICHE_PLATFORMS = [
  ['youtube', 'YouTube'], ['tiktok', 'TikTok'], ['instagram', 'Instagram'],
  ['facebook', 'Facebook'], ['other', 'Lainnya'],
];
const FACEBOOK_HOME = 'https://www.facebook.com/';
const WEEKDAYS = ['Senin', 'Selasa', 'Rabu', 'Kamis', 'Jumat', 'Sabtu', 'Minggu'];
let nichesCache = [];
let editingNicheId = null;
let kanbanTimer = null;
let kanbanLoading = false;

// ---------- util ----------

async function api(path, { method = 'GET', body } = {}) {
  const res = await fetch(B.url + path, {
    method,
    headers: { 'X-Klipku-Token': B.token, ...(body ? { 'Content-Type': 'application/json' } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${res.status}`);
  return data;
}
const media = (path) => `${B.url}${path}${path.includes('?') ? '&' : '?'}t=${B.token}`;

function pickBrowserFile(accept) {
  return new Promise((resolve) => {
    const input = el('input', { type: 'file', accept });
    input.onchange = () => resolve(input.files[0]);
    input.oncancel = () => resolve(null);
    input.click();
  });
}

async function uploadFile(kind, file, options) {
  const headers = { 'X-Klipku-Token': B.token };
  if (options) headers['X-Klipku-Session'] = encodeURIComponent(JSON.stringify(options));
  const res = await fetch(`${B.url}/web-upload/${kind}?filename=${encodeURIComponent(file.name)}`, {
    method: 'POST', headers, body: file,
  });
  const result = await res.json();
  if (!res.ok) throw new Error(result.detail || `HTTP ${res.status}`);
  return result;
}

let toastTimer;
function toast(msg, bad = false) {
  const t = $('toast');
  t.textContent = msg;
  t.className = 'toast' + (bad ? ' bad' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add('hidden'), bad ? 7000 : 3500);
}

function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') e.className = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined && v !== false) e.setAttribute(k, v === true ? '' : v);
  }
  for (const k of kids.flat()) if (k !== null && k !== undefined && k !== false) e.append(k);
  return e;
}

// grup tombol pilih-satu (format, durasi, dsb.)
function choice(id, onChange) {
  const box = $(id);
  const set = (v) => box.querySelectorAll('button').forEach((x) => {
    const on = x.dataset.v === v;
    x.classList.toggle('on', on);
    if (x.getAttribute('role') === 'radio' || box.getAttribute('role') === 'radiogroup') x.setAttribute('aria-checked', String(on));
  });
  box.addEventListener('click', (ev) => {
    const b = ev.target.closest('button');
    if (!b || !box.contains(b)) return;
    set(b.dataset.v);
    onChange && onChange(b.dataset.v);
  });
  return { get: () => (box.querySelector('button.on') || {}).dataset?.v, set };
}

function fmtDur(s) {
  if (!s && s !== 0) return '';
  s = Math.round(s);
  return s >= 3600 ? `${Math.floor(s / 3600)}:${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}` : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}
function fmtElapsed(sec) {
  sec = Math.max(0, Math.round(sec));
  const m = Math.floor(sec / 60);
  return m ? `${m} mnt ${sec % 60} dtk` : `${sec} dtk`;
}
function overallPct(stage, pct) {
  if (stage === 'done') return 100;
  const i = STAGES.indexOf(stage);
  if (i < 0) return 0;
  const before = STAGES.slice(0, i).reduce((a, s) => a + WEIGHT[s], 0);
  return Math.min(100, (before + WEIGHT[stage] * (pct || 0) / 100) * 100);
}

// ---------- navigasi ----------

function show(view) {
  document.querySelectorAll('.view').forEach((v) => v.classList.toggle('on', v.id === `view-${view}`));
  const navKey = view === 'session' || view === 'editor' ? 'history' : view;
  document.querySelectorAll('.nav').forEach((n) => {
    const on = n.dataset.view === navKey;
    n.classList.toggle('on', on);
    if (on) n.setAttribute('aria-current', 'page'); else n.removeAttribute('aria-current');
  });
  if (view !== 'session' && view !== 'editor' && es) { es.close(); es = null; }
  if (view !== 'editor') { const v = $('ed-video'); if (v) v.pause(); }
  if (view === 'history') loadHistory();
  if (view === 'create') loadNicheOptions();
  if (view === 'niches') loadNicheManager();
  clearInterval(kanbanTimer);
  kanbanTimer = null;
  if (view === 'kanban') {
    loadKanban();
    kanbanTimer = setInterval(loadKanban, 10000);
  }
  if (view === 'settings') loadSettings();
  if (view === 'create') refreshRunNote();
  document.querySelector('main').scrollTop = 0;
}
document.querySelectorAll('.nav').forEach((n) => n.addEventListener('click', () => show(n.dataset.view)));

// ---------- 1. sumber ----------

function parseUrlLines() {
  const seen = new Set();
  const out = [];
  for (const raw of ($('url').value || '').split(/\r?\n/)) {
    const s = raw.trim();
    if (s && !seen.has(s)) {
      seen.add(s);
      out.push(s);
    }
  }
  return out;
}

function updateMultilinkUi() {
  const links = parseUrlLines();
  const multiUrl = links.length > 1 && filePaths.length === 0;
  $('queue-urls-option').classList.toggle('hidden', !multiUrl);
  if (!multiUrl) $('queue-urls').checked = false;
  const badge = $('multilink-badge');
  if (badge) {
    badge.classList.toggle('hidden', !multiUrl);
    if (multiUrl) {
      badge.textContent = links.length > 10
        ? `⚠ ${links.length} link terdeteksi (maksimal 10 link per sesi)`
        : $('queue-urls').checked
          ? `🔗 ${links.length} link terdeteksi · tiap URL akan dibuat sebagai klip terpisah dalam antrean`
          : `🔗 ${links.length} link terdeteksi · momen terbaik tiap video akan digabung otomatis jadi 1 klip`;
    }
  }
  updateMoreSummary();
}

function sourceList() {
  const urls = parseUrlLines().map((url) => ({ url }));
  return [...urls, ...filePaths.map((file_path) => ({ file_path }))];
}

function setFiles(paths) {
  filePaths = [...new Set(paths)];
  const box = $('source-files');
  box.innerHTML = '';
  filePaths.forEach((p, i) => {
    const name = p.split(/[\\/]/).pop();
    box.append(el('div', { class: 'source-file' },
      el('div', { class: 'file-chip' },
        el('span', { class: 'file-icon' }, 'VIDEO'),
        el('span', { class: 'file-name', title: p }, name)),
      el('button', { class: 'ghost sm', type: 'button', onclick: () => setFiles(filePaths.filter((_, n) => n !== i)), 'aria-label': `Hapus ${name}` }, 'Hapus')));
  });
  updateMultilinkUi();
  updateRunButton();
}
$('pick').onclick = async () => {
  const picked = await K.pickVideo();
  const paths = Array.isArray(picked) ? picked : picked ? [picked] : [];
  if (paths.length) setFiles([...filePaths, ...paths]);
};
$('url').addEventListener('input', () => {
  updateMultilinkUi();
  updateRunButton();
});
const drop = $('drop');
['dragenter', 'dragover'].forEach((e) => drop.addEventListener(e, (ev) => { ev.preventDefault(); drop.classList.add('over'); }));
['dragleave', 'drop'].forEach((e) => drop.addEventListener(e, () => drop.classList.remove('over')));
drop.addEventListener('drop', (ev) => {
  ev.preventDefault();
  const files = [...ev.dataTransfer.files];
  if (!files.length) return;
  const invalid = files.find((f) => !/\.(mp4|mov|mkv|webm|m4v|avi)$/i.test(f.name));
  if (invalid) return toast(`Format ${invalid.name} belum didukung. Pakai MP4, MOV, MKV, WEBM, atau AVI.`, true);
  setFiles([...filePaths, ...files.map((f) => K.pathForFile(f))]);
});
['dragover', 'drop'].forEach((e) => window.addEventListener(e, (ev) => ev.preventDefault()));

// ---------- 2. format ----------

const FORMAT_SIZES = {
  vertical: [[720, 1280], [1080, 1920], [1440, 2560], [2160, 3840]],
  square: [[720, 720], [1080, 1080], [1440, 1440], [2160, 2160]],
  landscape: [[1280, 720], [1920, 1080], [2560, 1440], [3840, 2160]],
};

function updateResolutionLabels(format) {
  const sizes = FORMAT_SIZES[format] || FORMAT_SIZES.vertical;
  Array.from($('res').options).forEach((option, i) => {
    const label = { '2k': '2K', '4k': '4K' }[option.value] || option.value;
    option.textContent = `${label} · ${sizes[i].join('×')}`;
  });
}

const fmtChoice = choice('format', (v) => {
  $('split-box').classList.toggle('hidden', v !== 'gaming916');
  const objectSupported = ['face916', 'square'].includes(v);
  if (!objectSupported && $('smart-object-tracking').checked) {
    $('smart-object-tracking').checked = false;
    if (v === 'gaming916') $('smart-face-tracking').checked = true;
  }
  $('smart-object-tracking').disabled = !objectSupported;
  updateResolutionLabels(v);
});
updateResolutionLabels(fmtChoice.get());
$('smart-face-tracking').addEventListener('change', () => {
  if ($('smart-face-tracking').checked) $('smart-object-tracking').checked = false;
});
$('smart-object-tracking').addEventListener('change', () => {
  if ($('smart-object-tracking').checked) $('smart-face-tracking').checked = false;
});
$('split').addEventListener('input', () => { $('split-val').textContent = `${$('split').value}%`; });

// ---------- 3. caption (preset dipilih di sini, dirender oleh renderPresets) ----------

let createStyleId = null;
$('subs').addEventListener('change', () => {
  $('create-presets').classList.toggle('dim', !$('subs').checked);
  $('sub-lang-box').classList.toggle('dim', !$('subs').checked);
});

// ---------- opsi lainnya ----------

const durChoice = choice('duration', updateMoreSummary);
function updateMoreSummary() {
  const d = durChoice.get() || '30-60';
  const label = d.includes('-') ? `${d.replace('-', '–')} dtk` : `${d} dtk`;
  const multiSource = sourceList().length > 1;
  const links = parseUrlLines();
  const multi = links.length > 1 && filePaths.length === 0;
  const queueUrls = $('queue-urls').checked && multi;
  const compile = !queueUrls && (manualCompileMode || multiSource);
  $('compile-mode').checked = compile;
  $('compile-mode').disabled = multiSource || multi;
  $('count').disabled = compile;
  const countValue = $('count').value;
  $('compile-hint').textContent = queueUrls
    ? `Setiap URL dibuat sebagai klip terpisah dan diproses berurutan (${links.length} URL).`
    : multiSource
      ? 'Momen terbaik dari tiap sumber akan dijahit jadi 1 klip.'
      : multi
        ? `Multi-Link aktif (${links.length} video): momen terbaik tiap video digabung jadi 1 klip.`
        : compile
          ? 'Semua potongan yang cocok di seluruh video akan dijahit jadi 1 klip.'
          : countValue === '0'
            ? 'Buat klip terpisah untuk semua poin penting dan produk yang disebut.'
            : countValue === '-'
              ? 'Pilih satu klip dengan potensi viral tertinggi.'
              : 'AI mencari momen viral sesuai jumlah klip yang dipilih.';
  const countSummary = countValue === '0' ? 'semua momen' : countValue === '-' ? '1 klip viral tertinggi' : `${countValue} klip`;
  const lang = $('lang').value;
  const langTxt = lang === 'id' ? ' · Indonesia' : lang === 'en' ? ' · Inggris' : '';
  const sourceSummary = queueUrls
    ? `${links.length} URL → antrean klip terpisah`
    : multi ? `${links.length} link → 1 klip` : compile ? '1 klip kompilasi' : countSummary;
  $('more-sum').textContent = `Durasi ${label} · ${sourceSummary} · ${$('res').selectedOptions[0].textContent}${langTxt}`;
}
['count', 'res', 'lang'].forEach((id) => $(id).addEventListener('change', updateMoreSummary));
$('compile-mode').addEventListener('change', () => {
  manualCompileMode = $('compile-mode').checked;
  updateMoreSummary();
});
$('queue-urls').addEventListener('change', updateMultilinkUi);
$('podcast-mode').addEventListener('change', () => {
  $('podcast-options').classList.toggle('hidden', !$('podcast-mode').checked);
});

// ---------- kesiapan + tombol utama ----------

function updateRunButton() {
  const hasSource = sourceList().length > 0;
  const niche = nichesCache.find((item) => item.id === $('video-niche').value);
  const nicheReady = niche && niche.platforms.length > 0
    && niche.platforms.every((platform) => (niche.schedules[platform] || []).length > 0);
  $('run').disabled = submitting || !hasSource || !ready.ok || !nicheReady;
  $('run').title = !hasSource ? 'Tempel link atau pilih file dulu'
    : !ready.ok ? 'Lengkapi pengaturan dulu'
      : !niche ? 'Pilih niche publikasi dulu'
        : !nicheReady ? 'Atur platform dan jadwal niche di menu Niche' : '';
  const note = $('video-niche-note');
  if (!niche) note.textContent = 'Pilih niche dengan platform dan slot jadwal yang sudah diatur.';
  else if (!niche.platforms.length) note.textContent = `${niche.name} belum memiliki platform aktif. Atur di menu Niche.`;
  else {
    const missing = niche.platforms.filter((platform) => !(niche.schedules[platform] || []).length);
    note.textContent = missing.length
      ? `Tambahkan slot jadwal untuk: ${missing.map((platform) => platformLabel(platform)).join(', ')}.`
      : `Jadwal otomatis aktif untuk ${niche.platforms.map((platform) => platformLabel(platform)).join(', ')}.`;
  }
}

function platformLabel(platform) {
  return NICHE_PLATFORMS.find(([key]) => key === platform)?.[1] || platform;
}

function renderNicheOptions(preferredId = null) {
  const select = $('video-niche');
  const selected = preferredId || select.value;
  select.innerHTML = '';
  select.append(el('option', { value: '' }, 'Pilih niche…'));
  nichesCache.forEach((niche) => select.append(
    el('option', { value: niche.id, selected: niche.id === selected },
      `${niche.name}${niche.platforms.length ? ` · ${niche.platforms.map(platformLabel).join(', ')}` : ' · atur platform'}`),
  ));
  if (!nichesCache.some((niche) => niche.id === selected)) select.value = '';
  updateRunButton();
}

async function loadNicheOptions(preferredId = null) {
  try {
    nichesCache = (await api('/niches')).niches;
    renderNicheOptions(preferredId);
  } catch (e) { toast(e.message, true); }
}
$('video-niche').addEventListener('change', updateRunButton);
$('open-niche-manager').addEventListener('click', () => show('niches'));

async function refreshRunNote() {
  try {
    const st = await api('/settings');
    settingsCache = st;
    const p = st.settings.provider;
    const offline = st.settings.transcribe_mode === 'offline';
    const missing = [];
    if (!offline && !st.keys.groq) missing.push('API key Groq untuk transkrip online (atau ubah Transkrip ke Offline)');
    if (offline && !st.settings.whisper[st.settings.whisper_model].installed) missing.push('model transkrip offline');
    if (!st.keys[p] && !(p === 'groq' && missing.length)) missing.push(`API key ${st.providers[p].label}`);
    ready = { ok: !missing.length, missing };
    const box = $('ready');
    box.innerHTML = '';
    if (missing.length) {
      box.append(el('span', { class: 'warn' }, `Belum siap: ${missing.join(', ')}.`),
        el('button', { class: 'ghost sm', onclick: () => show('settings') }, 'Buka Pengaturan'));
    } else {
      box.append(el('span', {}, `AI ${st.providers[p].label} · transkrip ${offline ? 'offline' : 'online'} · hasil ke ${st.settings.output_dir_effective}`));
    }
  } catch { /* backend belum siap */ }
  updateRunButton();
}

$('run').onclick = async () => {
  const sources = sourceList();
  if (!sources.length) return toast('Tempel link video atau pilih file dulu.', true);
  if (sources.length > 10) return toast('Maksimal 10 sumber video dalam satu sesi.', true);
  if ($('podcast-mode').checked && sources.length !== 1) {
    return toast('Mode podcast hanya mendukung satu sumber video per sesi.', true);
  }
  const nicheId = $('video-niche').value;
  if (!nicheId) return toast('Pilih niche sebelum membuat video.', true);
  submitting = true;
  $('run').disabled = true;
  const createdSessions = [];
  try {
    const { duplicates } = await api('/sessions/check-duplicates', { method: 'POST', body: { sources } });
    if (duplicates.length) {
      const details = duplicates.slice(0, 5).map((item) => {
        const label = (item.title || item.source || 'Video').replace(/\s+/g, ' ').slice(0, 100);
        const date = item.created_at
          ? new Date(item.created_at).toLocaleDateString('id-ID', { day: 'numeric', month: 'short', year: 'numeric' })
          : '';
        return `• ${label}${date ? ` · ${date}` : ''}`;
      });
      if (duplicates.length > details.length) details.push(`• dan ${duplicates.length - details.length} sumber lainnya`);
      if (!confirm(`Sebagian sumber ini sudah pernah dibuatkan klip. Tetap lanjut membuat klip baru?\n\n${details.join('\n')}`)) return;
    }
    const queueUrls = $('queue-urls').checked
      && sources.length > 1
      && sources.every((source) => source.url && !source.file_path);
    const compile = !queueUrls && (manualCompileMode || sources.length > 1);
    const countValue = $('count').value;
    const commonBody = {
      niche_id: nicheId,
      clip_duration: durChoice.get(),
      format: fmtChoice.get(),
      resolution: $('res').value,
      language: $('lang').value || null,
      subtitle_on: $('subs').checked,
      gaming_split: Number($('split').value) / 100,
      caption_style_id: createStyleId,
      title_overlay: $('title-ov').checked,
      hook_clip_on: $('hook-clip').checked,
      face_tracking: $('smart-face-tracking').checked,
      object_tracking: $('smart-object-tracking').checked,
      include_brief: $('brief-include').value.trim() || null,
      exclude_brief: $('brief-exclude').value.trim() || null,
      promo_text: $('promo-text').value.trim() || null,
      podcast_mode: $('podcast-mode').checked,
      podcast_focus: $('podcast-focus').value,
    };
    if (queueUrls) {
      for (const source of sources) {
        const session = await api('/sessions', {
          method: 'POST',
          body: {
            ...commonBody,
            sources: [source],
            clip_count: countValue === '-' ? '-' : Number(countValue),
            compile_mode: false,
          },
        });
        createdSessions.push(session);
      }
    } else {
      const session = await api('/sessions', {
        method: 'POST',
        body: {
          ...commonBody,
          sources,
          clip_count: compile ? 1 : countValue === '-' ? '-' : Number(countValue),
          compile_mode: compile,
        },
      });
      createdSessions.push(session);
    }
    $('url').value = '';
    $('brief-include').value = '';
    $('brief-exclude').value = '';
    $('promo-text').value = '';
    $('podcast-mode').checked = false;
    $('podcast-options').classList.add('hidden');
    $('podcast-focus').value = 'host';
    $('queue-urls').checked = false;
    manualCompileMode = false;
    $('compile-mode').checked = false;
    updateMultilinkUi();
    setFiles([]);
    openSession(createdSessions[0].id);
    pollActive();
    if (queueUrls) toast(`${createdSessions.length} URL masuk antrean klip terpisah.`);
  } catch (e) {
    if (createdSessions.length) {
      openSession(createdSessions[0].id);
      pollActive();
      toast(`${createdSessions.length} URL sudah masuk antrean; pengiriman berikutnya gagal: ${e.message}`, true);
    } else toast(e.message, true);
  } finally {
    submitting = false;
    updateRunButton();
  }
};

// ---------- sesi: progres + galeri ----------

const RUN = { start: null, stage: null, pct: 0, detail: '', timer: null };

async function openSession(id) {
  current = id;
  Object.assign(RUN, { start: null, stage: null, pct: 0, detail: '' });
  show('session');
  $('gallery').innerHTML = '';
  $('s-log').textContent = '';
  await renderSession();
  if (es) es.close();
  es = new EventSource(media(`/sessions/${id}/events`));
  es.onmessage = (m) => onEvent(JSON.parse(m.data));
  clearInterval(RUN.timer);
  RUN.timer = setInterval(tickTime, 1000);
}

let renderTimer = null;
function scheduleRender() {
  clearTimeout(renderTimer);
  renderTimer = setTimeout(renderSession, 250);
}

function onEvent(e) {
  if (e.kind === 'log') {
    const pre = $('s-log');
    pre.textContent += e.text + '\n';
    pre.scrollTop = pre.scrollHeight;
    return;
  }
  if (e.kind === 'stage') {
    if (RUNNING.includes(e.stage) && (!RUN.start || ['done', 'error', 'cancelled'].includes(RUN.stage))) RUN.start = e.ts;
    RUN.stage = e.stage;
    if (!RUNNING.includes(e.stage)) RUN.end = e.ts;
    else RUN.end = null;
    RUN.pct = 0;
    RUN.detail = '';
    drawProgress();
    scheduleRender();
    return;
  }
  if (e.kind === 'progress') {
    if (!RUN.start) RUN.start = e.ts;
    RUN.stage = e.stage;
    RUN.pct = e.pct;
    RUN.detail = e.detail || '';
    drawProgress();
    return;
  }
  scheduleRender();
}

function tickTime() {
  if (!RUN.start) { $('p-time').textContent = ''; return; }
  const end = RUN.end || Date.now() / 1000;
  $('p-time').textContent = `${RUNNING.includes(RUN.stage) ? 'Berjalan' : 'Waktu'} ${fmtElapsed(end - RUN.start)}`;
}

function drawProgress(session) {
  const stage = RUN.stage || (session && session.stage) || 'queued';
  const running = RUNNING.includes(stage);
  const box = $('progress');
  box.classList.toggle('done', stage === 'done');
  box.classList.toggle('error', stage === 'error');
  box.classList.toggle('cancelled', stage === 'cancelled');
  box.classList.toggle('compact', stage === 'done');
  const total = stage === 'done' ? 100 : overallPct(stage, RUN.pct);
  $('p-pct').textContent = running || stage === 'done' ? `${Math.floor(total)}%` : STAGE_LABEL[stage];
  $('bar-fill').style.width = `${total}%`;
  if (ACTIVE_ID && ACTIVE_ID === current && running) {
    $('aj-pct').textContent = `${Math.floor(total)}%`;
    $('aj-bar').style.width = `${total}%`;
  }
  let label = STAGE_LABEL[stage] || stage;
  if (running && STAGES.includes(stage)) label = `${label} · ${Math.floor(RUN.pct || 0)}%`;
  if (stage === 'done' && session) {
    const ok = session.clips.filter((c) => c.status === 'done').length;
    label = `${ok} klip selesai`;
  }
  if (!running && stage !== 'done') $('p-pct').textContent = '';
  $('p-stage').textContent = label;
  $('p-detail').textContent = running ? RUN.detail : '';
  const idx = STAGES.indexOf(stage);
  $('steps').querySelectorAll('li').forEach((li, i) => {
    li.classList.toggle('on', i === idx);
    li.classList.toggle('done', idx > i || stage === 'done');
  });
  $('s-cancel').classList.toggle('hidden', !running);
  $('s-retry').classList.toggle('hidden', !['error', 'cancelled'].includes(stage));
  tickTime();
}

async function renderSession() {
  if (!current) return;
  let s;
  try { s = await api(`/sessions/${current}`); } catch (e) { return toast(e.message, true); }
  if (!RUN.stage || !RUNNING.includes(RUN.stage)) RUN.stage = s.stage;
  $('s-title').textContent = s.title || s.source_url || 'Sesi';
  $('s-title').title = s.title || s.source_url || '';
  $('s-meta').textContent = [s.width && `${s.width}×${s.height}`, s.duration_s && fmtDur(s.duration_s),
    s.created_at && s.created_at.replace('T', ' ').slice(0, 16)].filter(Boolean).join(' · ');
  const running = RUNNING.includes(s.stage);
  $('s-render').disabled = running || !s.clips.length;
  $('s-folder').dataset.path = s.result_dir;
  drawProgress(s);
  const err = $('s-error');
  const failed = s.clips.filter((c) => c.status === 'failed').length;
  const msg = s.stage === 'error' ? s.error : (s.stage === 'done' && failed ? `${failed} klip gagal dirender. Buka kartunya untuk detail, lalu render ulang.` : '');
  err.classList.toggle('hidden', !msg);
  err.textContent = msg || '';

  const g = $('gallery');
  renderPodcastSummary(s);
  const playing = [...g.querySelectorAll('video')].some((v) => !v.paused);
  if (playing && !running) return; // jangan ganggu video yang sedang diputar
  g.innerHTML = '';
  if (!s.clips.length) {
    if (!running) g.append(el('div', { class: 'empty' }, el('p', {}, s.stage === 'error' ? 'Belum ada klip karena proses berhenti sebelum AI memilih momen.' : 'Belum ada klip.')));
    return;
  }
  for (const c of s.clips) g.append(clipCard(c, running));
}

function renderPodcastSummary(session) {
  const box = $('podcast-summary');
  let opts = {};
  try { opts = JSON.parse(session.opts || '{}'); } catch { /* tolerate legacy sessions */ }
  const points = Array.isArray(opts.podcast_analysis) ? opts.podcast_analysis : [];
  box.classList.toggle('hidden', !opts.podcast_mode || !points.length);
  box.innerHTML = '';
  if (!opts.podcast_mode || !points.length) return;
  box.append(el('h2', {}, 'Poin penting podcast'));
  box.append(el('p', { class: 'hint' },
    opts.podcast_focus === 'everyone' ? 'Rangkuman dari semua pembicara.' : 'Host-first · fokus pembicara bersifat perkiraan tanpa label speaker.'));
  const list = el('ul', { class: 'podcast-points' });
  points.forEach((point) => list.append(
    el('li', {}, el('span', { class: 'podcast-time' }, fmtDur(point.s)), ` ${point.text}`),
  ));
  box.append(list);
}

function clipSegs(c) {
  try {
    const arr = Array.isArray(c.segments) ? c.segments : JSON.parse(c.segments || '[]');
    return Array.isArray(arr) ? arr.filter((x) => x && Number(x.e) > Number(x.s)) : [];
  } catch { return []; }
}

function clipCard(c, running) {
  const shape = c.format === 'square' ? ' square' : c.format === 'landscape' ? ' landscape' : '';
  const ver = encodeURIComponent(c.updated_at);
  let inner;
  if (c.status === 'done') {
    inner = el('video', { src: `${media(`/clips/${c.id}/video`)}&v=${ver}`, controls: true, preload: 'metadata',
      poster: c.thumb_path ? `${media(`/clips/${c.id}/thumb`)}&v=${ver}` : null });
  } else {
    const txt = c.status === 'failed' ? 'Render gagal' : c.status === 'rendering' ? 'Sedang render…'
      : c.status === 'tracking' ? 'Mencari wajah…' : c.status === 'cancelled' ? 'Dibatalkan' : 'Menunggu giliran';
    inner = el('div', { class: 'ph' }, el('span', { class: c.status === 'failed' ? 'state-err' : '' }, txt),
      c.status === 'failed' && c.error ? el('span', { class: 'sub' }, c.error.slice(0, 140)) : null);
  }
  const segs = clipSegs(c);
  const dur = segs.length ? segs.reduce((a, x) => a + (Number(x.e) - Number(x.s)), 0) : (c.end_s - c.start_s);
  const metaTxt = segs.length
    ? `${Math.round(dur)} dtk · ${segs.length} potongan · ${FORMAT_LABEL[c.format]}`
    : `${Math.round(dur)} dtk · ${FORMAT_LABEL[c.format]} · mulai ${fmtDur(c.start_s)}`;
  const note = trackNote(c);
  return el('article', { class: `clip ${c.status}` },
    el('div', { class: `media${shape}` }, inner,
      el('span', { class: 'rank' }, `#${c.rank}`),
      el('span', { class: 'score', title: `Hook ${c.score_hook} · Flow ${c.score_flow} · Value ${c.score_value}` }, String(c.score_total))),
    el('div', { class: 'title', title: c.reason || '' }, c.hook_title),
    el('div', { class: 'meta' }, metaTxt),
    note ? el('div', { class: 'sub' }, note) : null,
    el('div', { class: 'actions' },
      el('button', { class: 'primary sm', disabled: running, onclick: () => openEditor(c.id) }, 'Edit'),
      c.output_path && isWeb ? el('a', { class: 'ghost sm', href: media(`/clips/${c.id}/video`), download: c.output_path.split('/').pop() }, 'Unduh MP4') : null,
      c.output_path && !isWeb ? el('button', { class: 'ghost sm', onclick: () => K.showItem(c.output_path) }, 'Tampilkan file') : null,
      c.status === 'failed' ? el('button', { class: 'ghost sm', disabled: running, onclick: () => rerenderClip(c) }, 'Render ulang') : null));
}

async function rerenderClip(c) {
  try {
    await api(`/clips/${c.id}/render`, { method: 'POST' });
    toast(`Klip #${c.rank} masuk antrian render.`);
    scheduleRender();
  } catch (e) { toast(e.message, true); }
}

function trackNote(c) {
  const tags = [];
  const segs = clipSegs(c);
  if (segs.length) tags.push(`✂️ Kompilasi ${segs.length} potongan`);
  if (c.heat_score >= 55) tags.push(`🔥 Most Replayed ${c.heat_score}%`);
  if (c.hook_clip_on) tags.push('⚡ Hook 5 dtk');
  if (c.format === 'gaming916') {
    try {
      const gc = JSON.parse(c.gaming_crop || '{}');
      if (gc.mode === 'manual') {
        tags.push('Crop manual');
        return tags.join(' · ');
      }
    } catch { /* abaikan */ }
  }
  const t = c.tracking;
  if (t && c.object_tracking && t.tracking_mode === 'object') {
    if (t.object_shots) tags.push(`${t.object_shots} shot · objek utama`);
  } else if (t && c.face_tracking) {
    if (c.format === 'gaming916') tags.push(t.facecam ? 'Facecam ketemu' : 'Facecam tengah');
    else if (['face916', 'square'].includes(c.format)) {
      if (t.face_shots < t.shots) tags.push(`${t.shots - t.face_shots} shot tanpa wajah`);
      if (c.format === 'face916' && t.dual_shots) tags.push(`${t.dual_shots} shot 2 orang`);
    }
  }
  return tags.join(' · ');
}

$('back').onclick = () => show('history');
$('s-folder').onclick = () => K.openPath($('s-folder').dataset.path);
$('s-cancel').onclick = async () => { await api(`/sessions/${current}/cancel`, { method: 'POST' }); toast('Membatalkan…'); };
$('s-retry').onclick = async () => {
  try { await api(`/sessions/${current}/retry`, { method: 'POST' }); RUN.start = null; scheduleRender(); pollActive(); } catch (e) { toast(e.message, true); }
};
$('s-render').onclick = async () => {
  try { await api(`/sessions/${current}/render-all`, { method: 'POST' }); RUN.start = null; scheduleRender(); pollActive(); } catch (e) { toast(e.message, true); }
};

// ---------- indikator proses di sidebar ----------

let activeTimer = null;
let ACTIVE_ID = null;
async function pollActive() {
  clearTimeout(activeTimer);
  let a = null;
  try { a = (await api('/active')).session; } catch { /* abaikan */ }
  const box = $('active-job');
  box.classList.toggle('hidden', !a);
  ACTIVE_ID = a ? a.id : null;
  if (a) {
    // sesi yang sedang dibuka: pakai angka dari stream supaya sama dengan panel progres
    const pct = a.id === current && RUN.stage ? Math.floor(overallPct(RUN.stage, RUN.pct)) : Math.floor(overallPct(a.stage, a.pct));
    $('aj-pct').textContent = `${pct}%`;
    $('aj-bar').style.width = `${pct}%`;
    $('aj-title').textContent = a.title || a.source_url || 'Video';
    box.onclick = () => openSession(a.id);
    activeTimer = setTimeout(pollActive, 1000);
  }
}

// ---------- history ----------

function statusChip(s) {
  if (RUNNING.includes(s.stage)) return el('span', { class: 'st run' }, 'Sedang diproses');
  if (s.stage === 'done') return el('span', { class: 'st done' }, `Selesai · ${s.done_count} klip`);
  if (s.stage === 'error') return el('span', { class: 'st error', title: s.error || '' }, 'Gagal');
  if (s.stage === 'cancelled') return el('span', { class: 'st cancelled' }, 'Dibatalkan');
  return el('span', { class: 'st' }, s.stage);
}

const KANBAN_COLUMNS = [
  { key: 'queued', label: 'Antrian' },
  { key: 'processing', label: 'Dalam proses' },
  { key: 'rendered', label: 'Sukses render' },
  { key: 'scheduled', label: 'Terjadwal' },
  { key: 'ready', label: 'Siap post' },
  { key: 'posted', label: 'Sudah post' },
];
const SOCIAL_PLATFORMS = NICHE_PLATFORMS;

function kanbanStatus(clip) {
  if (['tracking', 'rendering'].includes(clip.status)) return 'processing';
  if (clip.status === 'done') {
    if (clip.publish_status === 'posted') return 'posted';
    if ((clip.scheduled_posts || []).some((post) => post.status === 'scheduled')) return 'scheduled';
    return clip.publish_status === 'queued' ? 'rendered' : clip.publish_status;
  }
  return 'queued';
}

async function loadKanban() {
  const board = $('kanban-board');
  if (!board || kanbanLoading) return;
  kanbanLoading = true;
  const horizontalScroll = board.scrollLeft;
  const laneScroll = [...board.querySelectorAll('.kanban-lane')].map((lane) => lane.scrollTop);
  try {
    if (!nichesCache.length) nichesCache = (await api('/niches')).niches;
    const clips = (await api('/kanban')).clips;
    board.innerHTML = '';
    for (const column of KANBAN_COLUMNS) {
      const items = clips.filter((clip) => kanbanStatus(clip) === column.key);
      board.append(el('section', { class: 'kanban-lane' },
        el('div', { class: 'kanban-lane-head' }, el('h2', {}, column.label), el('span', { class: 'kanban-count' }, String(items.length))),
        items.length ? items.map(kanbanCard) : el('div', { class: 'kanban-empty' }, 'Belum ada klip'),
      ));
    }
    board.scrollLeft = horizontalScroll;
    board.querySelectorAll('.kanban-lane').forEach((lane, index) => { lane.scrollTop = laneScroll[index] || 0; });
  } catch (e) {
    toast(e.message, true);
  } finally {
    kanbanLoading = false;
  }
}

function kanbanCard(clip) {
  let platforms = [];
  try { platforms = JSON.parse(clip.posted_platforms || '[]'); } catch { /* tolerate old or malformed rows */ }
  const title = clip.hook_title || `Klip #${clip.rank}`;
  const image = clip.thumb_path
    ? el('img', { class: 'kanban-thumb', src: media(`/clips/${clip.id}/thumb`), alt: '' })
    : el('div', { class: 'kanban-thumb kanban-no-thumb' }, clip.status === 'done' ? 'Klip' : 'Belum dirender');
  const caption = clip.social_caption
    ? el('p', { class: 'kanban-caption' }, clip.social_caption)
    : el('p', { class: 'kanban-caption hint' }, clip.status === 'done' ? 'Caption AI belum tersedia.' : 'Caption dibuat setelah render berhasil.');
  const hashtags = clip.social_hashtags
    ? el('p', { class: 'kanban-hashtags' }, clip.social_hashtags) : null;
  const schedules = clip.scheduled_posts || [];
  const facebookScheduled = schedules.some((post) => post.platform === 'facebook');
  const youtubePost = schedules.find((post) => post.platform === 'youtube');
  const tiktokPost = schedules.find((post) => post.platform === 'tiktok');
  const tiktokManaged = Boolean(clip.tiktok_account_id && tiktokPost
    && ['uploading', 'processing'].includes(tiktokPost.tiktok_status));
  const tiktokLocked = Boolean(tiktokPost?.tiktok_publish_id && tiktokPost.tiktok_status === 'published');
  const youtubeManaged = Boolean(clip.youtube_account_id && youtubePost
    && (['pending', 'uploading', 'uploaded'].includes(youtubePost.youtube_status)
      || (youtubePost.youtube_status === 'published' && youtubePost.youtube_video_id)));
  const schedulePanel = schedules.length
    ? el('div', { class: 'kanban-schedules' },
      el('b', {}, 'Jadwal (waktu lokal)'),
      schedules.map((post) => {
        const timeLabel = new Date(post.scheduled_at).toLocaleString('id-ID', {
          weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
        });
        const youtubeState = post.platform === 'youtube' ? ({
          pending: ' · menunggu upload',
          uploaded: ' · private di YouTube, menunggu tayang',
          published: ' · sudah tayang di YouTube',
          failed: ` · upload gagal: ${post.youtube_error || 'coba ulang'}`,
          needs_account: ' · hubungkan channel pada niche',
          needs_auth: ' · hubungkan ulang channel YouTube',
          uploading: ' · sedang upload',
        }[post.youtube_status] || '') : '';
        const tiktokState = post.platform === 'tiktok' ? ({
          pending: ' · menunggu jadwal upload',
          uploading: ` · sedang upload${post.tiktok_uploaded_bytes ? ` (${Math.round(post.tiktok_uploaded_bytes / 1048576)} MB)` : ''}`,
          processing: ' · diproses TikTok',
          inbox: ' · di Inbox TikTok; selesaikan di aplikasi',
          published: ' · sudah diposting di TikTok',
          failed: ` · upload gagal: ${post.tiktok_error || 'coba ulang'}`,
          needs_account: ' · hubungkan akun pada niche',
          needs_auth: ' · hubungkan ulang akun TikTok',
        }[post.tiktok_status] || '') : '';
        return el('span', { class: 'kanban-schedule-row' },
          `${platformLabel(post.platform)} · ${timeLabel}`
            + (post.status === 'published' && !['youtube', 'tiktok'].includes(post.platform) ? ' · sudah post' : '')
            + youtubeState + tiktokState,
        );
      }),
      el('small', { class: 'hint' }, schedules.some((post) => post.platform === 'youtube')
        ? `YouTube diunggah sebagai private lalu dipublikasikan pada jadwal.${tiktokPost ? ' TikTok mengirim video ke Inbox; selesaikan posting di aplikasi TikTok.' : facebookScheduled ? ' Facebook Professional Mode perlu diposting manual.' : ' Platform lain masih berupa antrean lokal.'}`
        : tiktokPost
          ? 'Video TikTok diunggah ke Inbox pada jadwal; buka notifikasi di aplikasi TikTok untuk menyelesaikan posting.'
        : facebookScheduled
          ? 'Jadwal Facebook adalah pengingat; siapkan video dan caption lalu publikasikan manual di profil.'
          : 'Jadwal platform selain YouTube masih berupa antrean lokal.'),
    ) : null;
  const card = el('article', { class: 'kanban-card' },
    image,
    el('div', { class: 'kanban-card-meta' },
      el('b', { class: 'kanban-card-title' }, title),
      el('span', { class: 'hint' }, `${clip.session_title || clip.source_url || 'Video'} · #${clip.rank}`),
    ),
    el('label', { class: 'kanban-niche' }, 'Niche',
      el('select', {
        onchange: (event) => updateClipNiche(clip, event.target.value),
      }, nichesCache.map((niche) => el('option', {
        value: niche.id, selected: niche.id === clip.niche_id,
      }, niche.name))),
    ),
    clip.status === 'failed' ? el('p', { class: 'err' }, clip.error || 'Render gagal. Buka sesi untuk mencoba lagi.') : null,
    el('div', { class: 'kanban-social' }, caption, hashtags,
      clip.status === 'done'
        ? el('div', { class: 'row wrap' },
          el('button', { class: 'ghost xs', onclick: () => copySocialText(clip) }, 'Salin caption'),
          el('button', { class: 'ghost xs', onclick: () => regenerateSocialCopy(clip) },
            clip.social_generated_at ? 'Buat ulang AI' : 'Buat caption AI'),
        ) : null,
    ),
    schedulePanel,
    clip.status === 'done' ? el('div', { class: 'row wrap kanban-actions' },
      el('button', {
        class: 'ghost xs',
        onclick: () => prepareFacebookPost(clip),
        title: 'Siapkan MP4 dan caption; posting tetap dilakukan manual di Facebook.',
      }, 'Siapkan posting Facebook'),
    ) : null,
    clip.status === 'done' && !schedules.length
        ? el('button', { class: 'ghost xs', onclick: () => retryClipSchedule(clip) }, 'Isi jadwal otomatis')
        : null,
    clip.status === 'done' ? el('div', { class: 'kanban-platforms' },
      el('span', { class: 'hint' }, 'Sudah diposting di:'),
      SOCIAL_PLATFORMS.map(([key, label]) => el('label', { class: 'platform-check' },
        el('input', {
          type: 'checkbox', checked: platforms.includes(key),
          disabled: (key === 'youtube' && youtubeManaged)
            || (key === 'tiktok' && (tiktokManaged || tiktokLocked)),
          onchange: (event) => updatePublishedPlatforms(clip, key, event.target.checked) }),
        label,
      )),
    ) : null,
    schedules.filter((post) => post.platform === 'youtube'
      && post.youtube_status === 'failed' && !post.youtube_video_id)
      .map((post) => el('button', {
        class: 'ghost xs', onclick: () => retryYoutubeUpload(post),
      }, 'Coba ulang upload YouTube')),
    schedules.filter((post) => post.platform === 'tiktok' && post.tiktok_status === 'failed')
      .map((post) => el('button', {
        class: 'ghost xs', onclick: () => retryTikTokUpload(post),
      }, 'Coba ulang upload TikTok')),
    el('div', { class: 'row wrap kanban-actions' },
      kanbanStatus(clip) === 'rendered'
        ? el('button', { class: 'primary xs', onclick: () => setPublishStatus(clip, 'ready') }, 'Siap post')
        : null,
      kanbanStatus(clip) === 'ready'
        ? el('button', { class: 'ghost xs', onclick: () => setPublishStatus(clip, 'rendered') }, 'Kembali ke render')
        : null,
      el('button', { class: 'ghost xs', onclick: () => openSession(clip.session_id) }, 'Buka sesi'),
    ),
  );
  return card;
}

async function setPublishStatus(clip, status, platforms = []) {
  try {
    await api(`/clips/${clip.id}/publishing`, { method: 'PATCH', body: { status, platforms } });
    await loadKanban();
  } catch (e) { toast(e.message, true); }
}

async function updatePublishedPlatforms(clip, platform, checked) {
  let platforms = [];
  try { platforms = JSON.parse(clip.posted_platforms || '[]'); } catch { /* no saved platforms */ }
  platforms = checked ? [...new Set([...platforms, platform])] : platforms.filter((item) => item !== platform);
  await setPublishStatus(clip, platforms.length ? 'posted' : 'ready', platforms);
}

async function copySocialText(clip) {
  const text = [clip.social_caption, clip.social_hashtags].filter(Boolean).join('\n\n');
  try {
    await navigator.clipboard.writeText(text);
    toast('Caption dan hashtag disalin.');
  } catch (e) { toast(`Tidak bisa menyalin caption: ${e.message}`, true); }
}

function prepareFacebookPost(clip) {
  const text = [clip.social_caption, clip.social_hashtags].filter(Boolean).join('\n\n');
  if (!clip.output_path || !text) {
    toast('Pastikan video sudah dirender dan caption AI sudah tersedia.', true);
    return;
  }

  const tasks = [];
  try {
    tasks.push(Promise.resolve(navigator.clipboard.writeText(text)));
  } catch (e) {
    tasks.push(Promise.reject(e));
  }
  try {
    if (isWeb) {
      const link = el('a', {
        href: media(`/clips/${clip.id}/video`),
        download: `clip-${clip.rank}.mp4`,
      });
      document.body.append(link);
      link.click();
      link.remove();
    } else {
      tasks.push(Promise.resolve(K.showItem(clip.output_path)));
    }
    tasks.push(Promise.resolve(K.openExternal(FACEBOOK_HOME)));
  } catch (e) {
    tasks.push(Promise.reject(e));
  }

  Promise.all(tasks).then(() => {
    toast('Video disiapkan, caption disalin, dan Facebook dibuka. Unggah lalu publikasikan secara manual.');
  }).catch((e) => {
    toast(`Gagal menyiapkan posting Facebook: ${e.message}`, true);
  });
}

async function regenerateSocialCopy(clip) {
  try {
    const result = await api(`/clips/${clip.id}/social-copy`, { method: 'POST' });
    Object.assign(clip, result);
    await loadKanban();
    toast('Caption dan hashtag AI berhasil dibuat.');
  } catch (e) { toast(e.message, true); }
}

async function updateClipNiche(clip, nicheId) {
  try {
    await api(`/clips/${clip.id}/niche`, { method: 'PATCH', body: { niche_id: nicheId } });
    await loadKanban();
    toast('Niche klip diperbarui dan jadwal disusun ulang.');
  } catch (e) {
    toast(e.message, true);
    await loadKanban();
  }
}

async function retryClipSchedule(clip) {
  try {
    const result = await api(`/clips/${clip.id}/schedule`, { method: 'POST' });
    await loadKanban();
    if (result.scheduled) toast(`${result.scheduled} jadwal berhasil dibuat.`);
    else toast(result.skipped?.length
      ? `Belum ada slot jadwal untuk: ${result.skipped.map(platformLabel).join(', ')}.`
      : 'Tidak ada platform aktif pada niche ini.', true);
  } catch (e) { toast(e.message, true); }
}

async function retryYoutubeUpload(post) {
  try {
    await api(`/scheduled-posts/${post.id}/youtube/retry`, { method: 'POST' });
    await loadKanban();
    toast('Upload YouTube masuk antrean ulang.');
  } catch (e) { toast(e.message, true); }
}

async function retryTikTokUpload(post) {
  try {
    await api(`/scheduled-posts/${post.id}/tiktok/retry`, { method: 'POST' });
    await loadKanban();
    toast('Upload TikTok masuk antrean ulang.');
  } catch (e) { toast(e.message, true); }
}

function addNicheSlot(list, slot = {}) {
  list.parentElement?.querySelector('.niche-no-slots')?.remove();
  const day = Number.isInteger(Number(slot.day)) ? Number(slot.day) : 0;
  const daySelect = el('select', { 'aria-label': 'Hari posting' },
    WEEKDAYS.map((label, index) => el('option', { value: index, selected: index === day }, label)),
  );
  const timeInput = el('input', { type: 'time', value: slot.time || '09:00', 'aria-label': 'Waktu posting' });
  const row = el('div', { class: 'niche-slot' }, daySelect, timeInput,
    el('button', { type: 'button', class: 'ghost xs', 'aria-label': 'Hapus slot',
      onclick: () => {
        row.remove();
        const group = list.parentElement;
        if (group && !list.querySelector('.niche-slot')) {
          group.insertBefore(el('p', { class: 'hint niche-no-slots' }, 'Belum ada slot. Tambahkan hari dan waktu.'), list);
        }
      } }, 'Hapus'),
  );
  list.append(row);
}

function nicheFormData() {
  const platforms = [...document.querySelectorAll('#niche-platform-options input:checked')].map((input) => input.value);
  const schedules = {};
  for (const platform of platforms) {
    const group = [...document.querySelectorAll('.niche-schedule-group')]
      .find((item) => item.dataset.platform === platform);
    schedules[platform] = group
      ? [...group.querySelectorAll('.niche-slot')].map((slot) => ({
        day: Number(slot.querySelector('select').value),
        time: slot.querySelector('input[type="time"]').value,
      })).filter((slot) => slot.time)
      : [];
  }
  return { name: $('niche-name').value.trim(), platforms, schedules };
}

function renderNicheScheduleEditor(schedules = {}) {
  const host = $('niche-schedules');
  host.innerHTML = '';
  const platforms = [...document.querySelectorAll('#niche-platform-options input:checked')].map((input) => input.value);
  if (!platforms.length) {
    host.append(el('p', { class: 'hint niche-schedule-empty' }, 'Pilih platform untuk mengatur slot posting.'));
    return;
  }
  for (const platform of platforms) {
    const list = el('div', { class: 'niche-slot-list' });
    const slots = schedules[platform] || [];
    slots.forEach((slot) => addNicheSlot(list, slot));
    const add = el('button', { type: 'button', class: 'ghost xs', onclick: () => addNicheSlot(list) }, 'Tambah slot');
    host.append(el('section', { class: 'niche-schedule-group', 'data-platform': platform },
      el('div', { class: 'row between' },
        el('b', {}, platformLabel(platform)),
        add,
      ),
      slots.length ? null : el('p', { class: 'hint niche-no-slots' }, 'Belum ada slot. Tambahkan hari dan waktu.'),
      list,
    ));
  }
}

function resetNicheEditor() {
  editingNicheId = null;
  $('niche-name').value = '';
  $('niche-form-title').textContent = 'Niche baru';
  $('niche-cancel').classList.add('hidden');
  document.querySelectorAll('#niche-platform-options input').forEach((input) => { input.checked = false; });
  renderNicheScheduleEditor();
  renderNicheYoutubeAccount();
  renderNicheTikTokAccount();
}

function fillNicheEditor(niche) {
  editingNicheId = niche.id;
  $('niche-name').value = niche.name;
  $('niche-form-title').textContent = `Edit niche · ${niche.name}`;
  $('niche-cancel').classList.remove('hidden');
  document.querySelectorAll('#niche-platform-options input').forEach((input) => {
    input.checked = niche.platforms.includes(input.value);
  });
  renderNicheScheduleEditor(niche.schedules);
  renderNicheYoutubeAccount(niche);
  renderNicheTikTokAccount(niche);
  $('niche-form').scrollIntoView({ behavior: 'smooth', block: 'start' });
}

function renderNicheYoutubeAccount(niche = null) {
  const enabled = document.querySelector('#niche-platform-options input[value="youtube"]').checked;
  const panel = $('niche-youtube-account');
  panel.classList.toggle('hidden', !enabled);
  const current = niche || nichesCache.find((item) => item.id === editingNicheId);
  const account = current?.youtube_account;
  $('niche-youtube-status').textContent = isWeb
    ? 'Autopost YouTube hanya tersedia di aplikasi desktop lokal.'
    : account
    ? `Tersambung: ${account.channel_title} · ${account.channel_id}`
    : editingNicheId ? 'Belum ada channel tersambung untuk niche ini.'
      : 'Simpan niche terlebih dahulu sebelum menghubungkan channel.';
  $('niche-youtube-connect').disabled = isWeb || !editingNicheId;
  $('niche-youtube-connect').textContent = account ? 'Ganti channel YouTube' : 'Hubungkan channel YouTube';
  $('niche-youtube-disconnect').classList.toggle('hidden', !account);
  $('niche-youtube-disconnect').disabled = isWeb || !editingNicheId;
}

function renderNicheTikTokAccount(niche = null) {
  const enabled = document.querySelector('#niche-platform-options input[value="tiktok"]').checked;
  const panel = $('niche-tiktok-account');
  panel.classList.toggle('hidden', !enabled);
  const current = niche || nichesCache.find((item) => item.id === editingNicheId);
  const account = current?.tiktok_account;
  $('niche-tiktok-status').textContent = isWeb
    ? 'Upload TikTok hanya tersedia di aplikasi desktop lokal.'
    : account
      ? `Tersambung: ${account.display_name} · ${account.open_id}`
      : editingNicheId ? 'Belum ada akun TikTok tersambung untuk niche ini.'
        : 'Simpan niche terlebih dahulu sebelum menghubungkan akun.';
  $('niche-tiktok-connect').disabled = isWeb || !editingNicheId;
  $('niche-tiktok-connect').textContent = account ? 'Ganti akun TikTok' : 'Hubungkan akun TikTok';
  $('niche-tiktok-disconnect').classList.toggle('hidden', !account);
  $('niche-tiktok-disconnect').disabled = isWeb || !editingNicheId;
}

async function connectYoutubeChannel() {
  if (!editingNicheId) return toast('Simpan niche terlebih dahulu.', true);
  if (isWeb) return toast('Autopost YouTube hanya tersedia di aplikasi desktop lokal.', true);
  const nicheId = editingNicheId;
  const button = $('niche-youtube-connect');
  button.disabled = true;
  try {
    const flow = await api(`/niches/${nicheId}/youtube/connect`, { method: 'POST' });
    K.openExternal(flow.auth_url);
    toast('Selesaikan otorisasi YouTube di browser yang terbuka.');
    for (let attempt = 0; attempt < 150; attempt++) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      const state = await api(`/youtube/oauth/flows/${flow.flow_id}`);
      if (state.status === 'connected') {
        await loadNicheManager(nicheId);
        const updated = nichesCache.find((item) => item.id === nicheId);
        if (updated) fillNicheEditor(updated);
        toast(`Channel YouTube ${state.channel_title} tersambung.`);
        return;
      }
      if (state.status === 'failed') throw new Error(state.error || 'Otorisasi YouTube gagal.');
    }
    toast('Waktu menunggu otorisasi habis. Coba hubungkan ulang.', true);
  } catch (e) {
    toast(e.message, true);
  } finally {
    button.disabled = false;
  }
}

async function connectTikTokAccount() {
  if (!editingNicheId) return toast('Simpan niche terlebih dahulu.', true);
  if (isWeb) return toast('Upload TikTok hanya tersedia di aplikasi desktop lokal.', true);
  const nicheId = editingNicheId;
  const button = $('niche-tiktok-connect');
  button.disabled = true;
  try {
    const flow = await api(`/niches/${nicheId}/tiktok/connect`, { method: 'POST' });
    K.openExternal(flow.auth_url);
    toast('Selesaikan otorisasi TikTok di browser yang terbuka.');
    for (let attempt = 0; attempt < 150; attempt++) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      const state = await api(`/tiktok/oauth/flows/${flow.flow_id}`);
      if (state.status === 'connected') {
        await loadNicheManager(nicheId);
        const updated = nichesCache.find((item) => item.id === nicheId);
        if (updated) fillNicheEditor(updated);
        toast(`Akun TikTok ${state.display_name} tersambung.`);
        return;
      }
      if (state.status === 'failed') throw new Error(state.error || 'Otorisasi TikTok gagal.');
    }
    toast('Waktu menunggu otorisasi habis. Coba hubungkan ulang.', true);
  } catch (e) {
    toast(e.message, true);
  } finally {
    button.disabled = false;
  }
}

async function disconnectTikTokAccount() {
  if (!editingNicheId) return;
  if (!confirm('Lepas akun TikTok dari niche ini?')) return;
  const nicheId = editingNicheId;
  try {
    await api(`/niches/${nicheId}/tiktok`, { method: 'DELETE' });
    await loadNicheManager(nicheId);
    const updated = nichesCache.find((item) => item.id === nicheId);
    if (updated) fillNicheEditor(updated);
    toast('Akun TikTok dilepas.');
  } catch (e) { toast(e.message, true); }
}

async function disconnectYoutubeChannel() {
  if (!editingNicheId) return;
  if (!confirm('Lepas channel YouTube dari niche ini?')) return;
  const nicheId = editingNicheId;
  try {
    await api(`/niches/${nicheId}/youtube`, { method: 'DELETE' });
    await loadNicheManager(nicheId);
    const updated = nichesCache.find((item) => item.id === nicheId);
    if (updated) fillNicheEditor(updated);
    toast('Channel YouTube dilepas dari niche.');
  } catch (e) { toast(e.message, true); }
}

function renderNicheList() {
  const list = $('niche-list');
  list.innerHTML = '';
  if (!nichesCache.length) {
    list.append(el('p', { class: 'hint' }, 'Belum ada niche.'));
    return;
  }
  for (const niche of nichesCache) {
    const configured = niche.platforms.filter((platform) => (niche.schedules[platform] || []).length);
    const info = niche.platforms.length
      ? `${niche.platforms.map(platformLabel).join(', ')} · ${configured.length}/${niche.platforms.length} platform terjadwal`
      : 'Belum ada platform dan jadwal';
    const channelInfo = niche.youtube_account
      ? `YouTube: ${niche.youtube_account.channel_title}`
      : niche.platforms.includes('youtube') ? 'YouTube belum tersambung' : '';
    const tiktokInfo = niche.tiktok_account
      ? `TikTok: ${niche.tiktok_account.display_name}`
      : niche.platforms.includes('tiktok') ? 'TikTok belum tersambung' : '';
    list.append(el('article', { class: 'niche-list-item' },
      el('div', { class: 'niche-list-copy' },
        el('b', {}, niche.name),
        el('span', { class: 'hint' }, info),
        channelInfo ? el('span', { class: 'hint' }, channelInfo) : null,
        tiktokInfo ? el('span', { class: 'hint' }, tiktokInfo) : null,
      ),
      el('div', { class: 'row wrap' },
        el('button', { class: 'ghost xs', onclick: () => fillNicheEditor(niche) }, 'Edit'),
        el('button', { class: 'ghost xs', disabled: niche.is_default,
          title: niche.is_default ? 'Niche bawaan tidak dapat dihapus' : '',
          onclick: () => removeNiche(niche) }, 'Hapus'),
      ),
    ));
  }
}

async function loadNicheManager(preferredId = null) {
  try {
    nichesCache = (await api('/niches')).niches;
    renderNicheOptions(preferredId);
    renderNicheList();
  } catch (e) { toast(e.message, true); }
}

async function removeNiche(niche) {
  if (!confirm(`Hapus niche "${niche.name}"?`)) return;
  try {
    await api(`/niches/${niche.id}`, { method: 'DELETE' });
    await loadNicheManager();
    toast('Niche dihapus.');
  } catch (e) { toast(e.message, true); }
}

document.querySelectorAll('#niche-platform-options input').forEach((input) => {
  input.addEventListener('change', () => {
    const schedules = nicheFormData().schedules;
    renderNicheScheduleEditor(schedules);
    renderNicheYoutubeAccount();
    renderNicheTikTokAccount();
  });
});
$('niche-new').onclick = resetNicheEditor;
$('niche-cancel').onclick = resetNicheEditor;
$('niche-youtube-connect').onclick = connectYoutubeChannel;
$('niche-youtube-disconnect').onclick = disconnectYoutubeChannel;
$('niche-tiktok-connect').onclick = connectTikTokAccount;
$('niche-tiktok-disconnect').onclick = disconnectTikTokAccount;
$('niche-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const data = nicheFormData();
  if (!data.platforms.length) return toast('Pilih minimal satu platform untuk niche ini.', true);
  const missing = data.platforms.filter((platform) => !data.schedules[platform]?.length);
  if (missing.length) return toast(`Tambahkan slot jadwal untuk: ${missing.map(platformLabel).join(', ')}.`, true);
  try {
    const saved = await api(editingNicheId ? `/niches/${editingNicheId}` : '/niches', {
      method: editingNicheId ? 'PUT' : 'POST',
      body: data,
    });
    await loadNicheManager(saved.id);
    const updated = nichesCache.find((item) => item.id === saved.id);
    if (updated) fillNicheEditor(updated);
    toast(`Niche "${saved.name}" tersimpan.`);
  } catch (e) { toast(e.message, true); }
});

async function loadHistory() {
  const box = $('history-list');
  box.innerHTML = '';
  let data;
  try { data = await api('/sessions'); } catch (e) { return toast(e.message, true); }
  if (!data.sessions.length) {
    box.append(el('div', { class: 'empty' }, el('p', {}, 'Belum ada sesi. Klip yang kamu buat akan tersimpan di sini.'),
      el('button', { class: 'primary', onclick: () => show('create') }, 'Buat klip pertama')));
    return;
  }
  for (const s of data.sessions) {
    const img = s.cover_clip ? el('img', { src: media(`/clips/${s.cover_clip}/thumb`), alt: '' }) : el('div', { class: 'noimg' });
    const del = el('button', {
      class: 'ghost sm', 'aria-label': 'Hapus sesi',
      onclick: async (ev) => {
        ev.stopPropagation();
        if (!confirm('Hapus sesi ini dari History? File klip yang sudah jadi tetap ada di folder hasil.')) return;
        await api(`/sessions/${s.id}`, { method: 'DELETE' });
        loadHistory();
      },
    }, 'Hapus');
    const when = new Date(s.created_at).toLocaleString('id-ID', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
    box.append(el('div', { class: 'item', role: 'button', tabindex: '0', onclick: () => openSession(s.id),
      onkeydown: (ev) => { if (ev.key === 'Enter') openSession(s.id); } },
      img,
      el('div', { class: 'meta' },
        el('div', { class: 't' }, s.title || s.source_url || s.source_path || 'Tanpa judul'),
        el('div', { class: 'hint' }, [when, s.duration_s ? `video ${fmtDur(s.duration_s)}` : null].filter(Boolean).join(' · '))),
      statusChip(s),
      del));
  }
}

$('kanban-refresh').onclick = loadKanban;

// ---------- pengaturan ----------

async function loadSettings() {
  let st;
  try { st = await api('/settings'); } catch (e) { return toast(e.message, true); }
  settingsCache = st;
  fillTranscribe(st.settings);
  fillWatermark(st.settings);
  fillCookies(st.settings);
  await loadYoutubeOAuthSettings();
  await loadTikTokOAuthSettings();
  if (st.settings.theme) applyTheme(st.settings.theme, false);
  if (APP_VERSION && !$('app-ver-status').dataset.checked) {
    $('app-ver-status').textContent = `Versi ${APP_VERSION}`;
  }
  if (!isWeb) loadYtdlp();
  const prov = $('provider');
  prov.innerHTML = '';
  for (const [k, p] of Object.entries(st.providers)) prov.append(el('option', { value: k, selected: k === st.settings.provider }, p.label));
  $('model').value = st.settings.model;
  fillModels(st.settings.provider);
  if (st.keys[st.settings.provider] && !DYNAMIC_MODELS[st.settings.provider]) {
    fetchProviderModels(st.settings.provider, true);
  }
  $('outdir').textContent = st.settings.output_dir_effective;

  const keys = $('keys');
  keys.innerHTML = '';
  for (const [k, p] of Object.entries(st.providers)) {
    const inp = el('input', { type: 'password', placeholder: st.keys[k] ? 'tersimpan (isi untuk mengganti)' : 'tempel API key', autocomplete: 'off' });
    const stat = el('span', { class: `st ${st.keys[k] ? 'ok' : 'hint'}` }, st.keys[k] ? 'tersimpan' : 'kosong');
    keys.append(el('div', { class: 'keyrow' },
      el('span', {}, p.label, ' ', el('a', { href: '#', class: 'hint', onclick: (ev) => { ev.preventDefault(); K.openExternal(p.key_url); } }, 'ambil key')),
      inp,
      el('button', { class: 'ghost sm', onclick: async () => {
        try {
          const val = inp.value.trim();
          await api(`/settings/keys/${k}`, { method: 'PUT', body: { key: val } });
          delete DYNAMIC_MODELS[k];
          let autoSwitched = false;
          if (val && st.settings.provider !== k && !st.keys[st.settings.provider]) {
            const defModel = (st.providers[k] && st.providers[k].models[0]) || '';
            await api('/settings', { method: 'PUT', body: { provider: k, model: defModel } });
            autoSwitched = true;
          }
          if (!val) toast(`Key ${p.label} dihapus.`);
          else if (autoSwitched) toast(`Key ${p.label} disimpan & dipilih sebagai AI aktif.`);
          else toast(`Key ${p.label} disimpan.`);
          await loadSettings();
          refreshRunNote();
        } catch (e) { toast(e.message, true); }
      } }, 'Simpan'),
      el('button', { class: 'ghost sm', onclick: async () => {
        stat.textContent = 'mengecek…';
        const r = await api(`/settings/test-key/${k}`, { method: 'POST' });
        stat.textContent = r.message; stat.className = `st ${r.ok ? 'ok' : 'bad'}`;
        if (r.ok && $('provider').value === k) fetchProviderModels(k, true);
      } }, 'Tes'),
      stat));
  }
}

async function loadYoutubeOAuthSettings() {
  const panel = $('youtube-oauth-panel');
  if (isWeb) {
    panel.classList.add('hidden');
    return;
  }
  try {
    const status = await api('/youtube/oauth-client');
    $('youtube-client-id').value = status.client_id || '';
    $('youtube-client-secret').value = '';
    $('youtube-client-secret').placeholder = status.client_secret_configured
      ? 'tersimpan (kosongkan untuk tetap memakai)' : 'tempel OAuth Client Secret';
    $('youtube-client-status').textContent = status.configured
      ? 'OAuth tersimpan di penyimpanan kredensial sistem.' : 'OAuth belum dikonfigurasi.';
    $('youtube-client-status').className = `hint ${status.configured ? 'ok' : ''}`;
  } catch (e) {
    $('youtube-client-status').textContent = e.message;
    $('youtube-client-status').className = 'hint bad';
  }
}

$('youtube-client-save').onclick = async () => {
  try {
    const status = await api('/youtube/oauth-client', {
      method: 'PUT',
      body: {
        client_id: $('youtube-client-id').value.trim(),
        client_secret: $('youtube-client-secret').value,
      },
    });
    $('youtube-client-id').value = status.client_id || '';
    $('youtube-client-secret').value = '';
    await loadYoutubeOAuthSettings();
    toast('Kredensial OAuth YouTube disimpan dengan aman.');
  } catch (e) { toast(e.message, true); }
};

$('youtube-open-cloud').onclick = () => K.openExternal('https://console.cloud.google.com/auth/clients');

$('youtube-client-clear').onclick = async () => {
  if (!confirm('Hapus kredensial OAuth YouTube yang tersimpan?')) return;
  try {
    await api('/youtube/oauth-client', {
      method: 'PUT', body: { client_id: '', client_secret: '' },
    });
    await loadYoutubeOAuthSettings();
    toast('Kredensial OAuth YouTube dihapus.');
  } catch (e) { toast(e.message, true); }
};

async function loadTikTokOAuthSettings() {
  const panel = $('tiktok-oauth-panel');
  if (isWeb) {
    panel.classList.add('hidden');
    return;
  }
  try {
    const status = await api('/tiktok/oauth-client');
    $('tiktok-client-key').value = status.client_key || '';
    $('tiktok-client-secret').value = '';
    $('tiktok-client-secret').placeholder = status.client_secret_configured
      ? 'tersimpan (kosongkan untuk tetap memakai)' : 'tempel Client Secret';
    $('tiktok-client-status').textContent = status.configured
      ? 'Kredensial tersimpan di penyimpanan sistem.' : 'TikTok belum dikonfigurasi.';
    $('tiktok-client-status').className = `hint ${status.configured ? 'ok' : ''}`;
  } catch (e) {
    $('tiktok-client-status').textContent = e.message;
    $('tiktok-client-status').className = 'hint bad';
  }
}

$('tiktok-client-save').onclick = async () => {
  try {
    const status = await api('/tiktok/oauth-client', {
      method: 'PUT',
      body: {
        client_key: $('tiktok-client-key').value.trim(),
        client_secret: $('tiktok-client-secret').value,
      },
    });
    $('tiktok-client-key').value = status.client_key || '';
    $('tiktok-client-secret').value = '';
    await loadTikTokOAuthSettings();
    toast('Kredensial TikTok disimpan dengan aman.');
  } catch (e) { toast(e.message, true); }
};

$('tiktok-open-dev').onclick = () => K.openExternal('https://developers.tiktok.com/apps/');

$('tiktok-client-clear').onclick = async () => {
  if (!confirm('Hapus kredensial TikTok yang tersimpan?')) return;
  try {
    await api('/tiktok/oauth-client', {
      method: 'PUT', body: { client_key: '', client_secret: '' },
    });
    await loadTikTokOAuthSettings();
    toast('Kredensial TikTok dihapus.');
  } catch (e) { toast(e.message, true); }
};

const DYNAMIC_MODELS = {};

function syncModelChips() {
  const cur = $('model').value.trim();
  document.querySelectorAll('#model-chips button').forEach((b) => b.classList.toggle('on', b.dataset.m === cur));
}

function fillModels(provider) {
  const dl = $('models');
  const chips = $('model-chips');
  const stEl = $('model-status');
  dl.innerHTML = '';
  if (chips) chips.innerHTML = '';
  const dyn = DYNAMIC_MODELS[provider];
  const list = (dyn && dyn.models) || (settingsCache && settingsCache.providers[provider] && settingsCache.providers[provider].models) || [];
  if (stEl) stEl.textContent = dyn && dyn.fromApi ? `(${list.length} model dari API key)` : '';
  list.forEach((m, idx) => {
    dl.append(el('option', { value: m }));
    if (chips && idx < 18) {
      chips.append(el('button', {
        type: 'button', 'data-m': m, class: $('model').value.trim() === m ? 'on' : '',
        onclick: async () => {
          $('model').value = m;
          syncModelChips();
          await api('/settings', { method: 'PUT', body: { model: m } });
          toast(`Model ${m} dipilih.`);
          refreshRunNote();
        },
      }, m));
    }
  });
  if (chips && list.length > 18) {
    chips.append(el('span', { class: 'hint', style: 'align-self:center;font-size:11.5px' }, `+${list.length - 18} lainnya (ketik di kotak)`));
  }
  syncModelChips();
}

async function fetchProviderModels(provider, silent = false) {
  const btn = $('refresh-models');
  const stEl = $('model-status');
  if (btn) btn.disabled = true;
  if (stEl) stEl.textContent = 'memuat…';
  try {
    const r = await api(`/settings/models/${provider}`);
    if (r.ok && Array.isArray(r.models) && r.models.length) {
      DYNAMIC_MODELS[provider] = { models: r.models, fromApi: true };
      if ($('provider').value === provider) fillModels(provider);
      if (!silent) toast(`${r.models.length} model dimuat dari API key ${settingsCache.providers[provider].label}.`);
    } else {
      if (stEl) stEl.textContent = '';
      if (!silent) toast(r.message || 'Gagal memuat daftar model dari API key.', true);
    }
  } catch (e) {
    if (stEl) stEl.textContent = '';
    if (!silent) toast(e.message, true);
  }
  if (btn) btn.disabled = false;
}

$('refresh-models').onclick = () => fetchProviderModels($('provider').value, false);

$('provider').addEventListener('change', async () => {
  const p = $('provider').value;
  const cached = DYNAMIC_MODELS[p] && DYNAMIC_MODELS[p].models;
  const model = (cached && cached[0]) || settingsCache.providers[p].models[0];
  $('model').value = model;
  fillModels(p);
  await api('/settings', { method: 'PUT', body: { provider: p, model } });
  toast('Provider diganti.');
  refreshRunNote();
  if (settingsCache && settingsCache.keys[p] && !DYNAMIC_MODELS[p]) {
    fetchProviderModels(p, true);
  }
});
$('model').addEventListener('change', async () => {
  const m = $('model').value.trim();
  if (!m) return;
  syncModelChips();
  await api('/settings', { method: 'PUT', body: { model: m } });
  toast('Model disimpan.');
  refreshRunNote();
});
$('pick-out').onclick = async () => {
  const p = await K.pickFolder();
  if (!p) return;
  try { await api('/settings', { method: 'PUT', body: { output_dir: p } }); loadSettings(); toast('Folder hasil diganti.'); } catch (e) { toast(e.message, true); }
};

$('selftest').onclick = async () => {
  const b = $('selftest');
  b.disabled = true; b.textContent = 'Menguji…';
  const t = $('selftest-out');
  t.innerHTML = '';
  try {
    const r = await api('/selftest', { method: 'POST' });
    for (const x of r.results) t.append(el('tr', {}, el('td', { class: x.ok ? 'ok' : 'bad' }, x.ok ? '✓' : '✗'), el('td', {}, x.test, el('div', { class: 'hint' }, x.detail))));
    t.append(el('tr', {}, el('td', { class: r.ok ? 'ok' : 'bad' }, r.ok ? '✓' : '✗'), el('td', {}, r.ok ? 'Semua lulus' : 'Ada yang gagal')));
  } catch (e) { toast(e.message, true); }
  b.disabled = false; b.textContent = 'Jalankan tes';
};

// ---------- preset caption & font ----------

let STYLES = [];
let FONTS = [];
const FONT_FILE = {
  'Poppins ExtraBold': 'Poppins-ExtraBold.ttf', 'Poppins SemiBold': 'Poppins-SemiBold.ttf',
  Anton: 'Anton-Regular.ttf', 'Bebas Neue': 'BebasNeue-Regular.ttf', 'Archivo Black': 'ArchivoBlack-Regular.ttf',
  'Playfair Display': 'PlayfairDisplay-Italic.ttf',
};
function isEditorialStyle(st) {
  return !!(st && (st.id === 'builtin-editorial-lime' || st.font_family === 'Playfair Display'));
}
const loadedFonts = new Set();
function ensureFont(family) {
  if (loadedFonts.has(family) || !FONT_FILE[family]) return;
  loadedFonts.add(family);
  const f = new FontFace(family, `url(${media('/fonts/' + FONT_FILE[family])})`);
  f.load().then((ff) => { document.fonts.add(ff); drawOverlay(); }).catch(() => loadedFonts.delete(family));
}

async function loadStyles() {
  try {
    const r = await api('/caption-styles');
    STYLES = r.styles;
    FONTS = r.fonts;
    STYLES.forEach((x) => ensureFont(x.font_family));
    ensureFont('Poppins ExtraBold');
    ensureFont('Poppins SemiBold');
    if (!createStyleId || !STYLES.some((x) => x.id === createStyleId)) createStyleId = r.default;
    renderCreatePresets();
  } catch { /* belum siap */ }
}

// ---------- Caption Editor ----------

const ED = {
  clip: null, words: [], overrides: {}, styleId: null, session: null, raf: 0,
  source: { width: 1920, height: 1080, duration_s: 0 }, facecam: null, heatmap: [],
  gamingCrop: { mode: 'auto', facecam: null, gameplay: null },
  start_s: 0, end_s: 30, segments: [], curSeg: 0, timeline: [], peak: null, wordsVersion: 0, wordsTimer: null,
};

function groupWords(ws, maxWords) {
  const groups = [];
  let cur = [];
  ws.forEach((w, i) => {
    cur.push(w);
    const nxt = ws[i + 1];
    if (cur.length >= maxWords || /[.,?!…;:]$/.test(w.t) || (nxt && nxt.s - w.e > 0.5) || !nxt) {
      groups.push(cur);
      cur = [];
    }
  });
  return groups;
}

function edStyle() { return STYLES.find((x) => x.id === ED.styleId) || STYLES[0]; }
function edActiveWords() {
  return ED.words
    .map((w) => ({ ...w, t: (ED.overrides[w.i] ?? w.orig).trim() }))
    .filter((w) => w.t);
}

// ---------- Gaming Manual Crop ----------

function gcSourceAR() {
  const v = $('ed-video');
  const w = (v && v.videoWidth) || ED.source.width || 1920;
  const h = (v && v.videoHeight) || ED.source.height || 1080;
  return w / Math.max(1, h);
}
function gcSplit() { return Math.max(0.25, Math.min(0.60, Number($('ed-split').value || 40) / 100)); }
function gcNormRatio(which) {
  const split = gcSplit();
  const outAR = 9 / 16;
  const targetPixelRatio = which === 'facecam' ? (outAR / split) : (outAR / (1 - split));
  return targetPixelRatio / gcSourceAR();
}
function gcFitBox(box, which) {
  const nr = gcNormRatio(which);
  let [x, y, w, h] = box;
  const cx = x + w / 2;
  const cy = y + h / 2;
  h = Math.max(0.08, Math.min(1, h));
  w = h * nr;
  if (w > 1) { w = 1; h = w / nr; }
  if (w < 0.08) { w = 0.08; h = Math.min(1, w / nr); w = h * nr; }
  x = Math.max(0, Math.min(1 - w, cx - w / 2));
  y = Math.max(0, Math.min(1 - h, cy - h / 2));
  return [x, y, w, h];
}
function gcDefaultBoxes() {
  const nrFc = gcNormRatio('facecam');
  const nrGp = gcNormRatio('gameplay');
  let fc;
  if (ED.facecam && ED.facecam.rect && ED.facecam.rect.length === 4) {
    const [x0, y0, x1, y1] = ED.facecam.rect;
    fc = gcFitBox([x0, y0, Math.max(0.12, x1 - x0), Math.max(0.12, y1 - y0)], 'facecam');
  } else if (ED.facecam && typeof ED.facecam.cx === 'number') {
    const h = Math.max(0.22, Math.min(0.45, (ED.facecam.h || 0.12) * 2.5));
    const w = Math.min(0.9, h * nrFc);
    fc = gcFitBox([ED.facecam.cx - w / 2, ED.facecam.cy - h * 0.45, w, h], 'facecam');
  } else {
    const h = 0.30;
    const w = Math.min(0.5, h * nrFc);
    fc = gcFitBox([0.03, 0.04, w, h], 'facecam');
  }
  const gpH = Math.min(1, 1 / Math.max(nrGp, 1));
  const gpW = gpH * nrGp;
  const gp = gcFitBox([(1 - gpW) / 2, (1 - gpH) / 2, gpW, gpH], 'gameplay');
  return { facecam: fc, gameplay: gp };
}
function gcEnsureBoxes() {
  const defs = gcDefaultBoxes();
  if (!Array.isArray(ED.gamingCrop.facecam) || ED.gamingCrop.facecam.length !== 4) ED.gamingCrop.facecam = defs.facecam;
  else ED.gamingCrop.facecam = gcFitBox(ED.gamingCrop.facecam, 'facecam');
  if (!Array.isArray(ED.gamingCrop.gameplay) || ED.gamingCrop.gameplay.length !== 4) ED.gamingCrop.gameplay = defs.gameplay;
  else ED.gamingCrop.gameplay = gcFitBox(ED.gamingCrop.gameplay, 'gameplay');
}
function gcIsManual() { return ED.format === 'gaming916' && ED.gamingCrop.mode === 'manual'; }

function gcRenderBoxes() {
  if (!gcIsManual()) return;
  gcEnsureBoxes();
  $('gc-board').style.aspectRatio = String(gcSourceAR());
  for (const [key, id] of [['facecam', 'gc-box-fc'], ['gameplay', 'gc-box-gp']]) {
    const [x, y, w, h] = ED.gamingCrop[key];
    const b = $(id);
    b.style.left = `${x * 100}%`;
    b.style.top = `${y * 100}%`;
    b.style.width = `${w * 100}%`;
    b.style.height = `${h * 100}%`;
  }
}

let layoutRequest = 0;
let layoutTimer;
let currentLayout;

function refreshLayout() {
  closeRenderedFrame();
  const revision = ++layoutRequest;
  clearTimeout(layoutTimer);
  currentLayout = null;
  if (!ED.clip || gcIsManual()) return;
  const cid = ED.clip.id;
  const body = {
    format: ED.format, face_tracking: $('ed-face').checked, object_tracking: $('ed-object').checked,
    gaming_split: gcSplit(), gaming_crop: ED.gamingCrop,
    start_s: ED.start_s, end_s: ED.end_s, segments: ED.segments,
    hook_clip_on: $('ed-hook-clip').checked, peak_s: ED.peak, format_options: ED.formatOptions,
  };
  $('ed-stage-hint').textContent = 'Memuat framing…';
  layoutTimer = setTimeout(async () => {
    try {
      const layout = await api(`/clips/${cid}/layout`, { method: 'POST', body });
      if (revision !== layoutRequest) return;
      currentLayout = layout;
      $('ed-stage-hint').textContent = layout.provisional
        ? 'Framing sementara. Render akan menganalisis wajah untuk potongan ini.'
        : 'Preview mengikuti susunan panel dan area crop ekspor.';
      drawOverlay();
    } catch (err) {
      if (revision === layoutRequest) $('ed-stage-hint').textContent = `Framing belum tersedia. ${err.message}`;
    }
  }, 80);
}

function currentShot() {
  if (!currentLayout) return null;
  const t = edRel();
  return currentLayout.shots.find((s) => s.e > t) || currentLayout.shots.at(-1);
}

function drawLayoutFrame(canvas, video) {
  const layout = currentLayout;
  const shot = currentShot();
  if (!shot || video.readyState < 2) return;
  const stage = $('ed-stage');
  const w = Math.max(2, Math.round(stage.clientWidth * devicePixelRatio));
  const h = Math.max(2, Math.round(stage.clientHeight * devicePixelRatio));
  if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
  const ctx = canvas.getContext('2d');
  const vw = video.videoWidth, vh = video.videoHeight;
  ctx.fillStyle = shot.color || 'black';
  ctx.fillRect(0, 0, w, h);
  if (shot.boxes) {
    const sx = vw / layout.source_width, sy = vh / layout.source_height;
    const top = shot.boxes.length === 1 ? h : Math.round(h * (shot.top || layout.height / 2) / layout.height);
    shot.boxes.forEach((box, i) => {
      if (!box) {
        drawVideoFit(ctx, video, w, i ? h - top : top, i ? top : 0);
        return;
      }
      const [bw, bh, x, y] = box;
      ctx.drawImage(video, x * sx, y * sy, bw * sx, bh * sy, 0, i ? top : 0, w, i ? h - top : top);
    });
    return;
  }
  if (shot.kind === 'blur') {
    const fill = Math.max(w / vw, h / vh);
    ctx.save();
    ctx.filter = `blur(${Math.max(1, shot.blur * w / layout.width)}px) brightness(${1 - shot.dim})`;
    ctx.drawImage(video, (w - vw * fill) / 2, (h - vh * fill) / 2, vw * fill, vh * fill);
    ctx.restore();
  }
  const fit = Math.min(w / vw, h / vh);
  ctx.drawImage(video, (w - vw * fit) / 2, (h - vh * fit) * (shot.y ?? 0.5), vw * fit, vh * fit);
}

function drawVideoFit(ctx, video, w, h, y) {
  const vw = video.videoWidth, vh = video.videoHeight;
  const fit = Math.min(w / vw, h / vh);
  ctx.drawImage(video, (w - vw * fit) / 2, y + (h - vh * fit) / 2, vw * fit, vh * fit);
}

function gcDrawCanvases() {
  const manual = gcIsManual();
  const prev = $('ed-gaming-preview');
  prev.classList.toggle('hidden', !manual && !currentLayout);
  if (!manual) {
    if (currentLayout) drawLayoutFrame(prev, $('ed-video'));
    return;
  }
  gcEnsureBoxes();
  const v = $('ed-video');
  const hasVideo = v && v.readyState >= 2 && v.videoWidth > 0 && v.videoHeight > 0;

  // 1. Papan crop (video sumber penuh)
  const board = $('gc-board');
  const c1 = $('gc-canvas');
  const bw = Math.max(2, Math.round(board.clientWidth * (window.devicePixelRatio || 1)));
  const bh = Math.max(2, Math.round(board.clientHeight * (window.devicePixelRatio || 1)));
  if (c1.width !== bw || c1.height !== bh) { c1.width = bw; c1.height = bh; }
  const ctx1 = c1.getContext('2d');
  ctx1.clearRect(0, 0, bw, bh);
  if (hasVideo) {
    ctx1.drawImage(v, 0, 0, bw, bh);
    // sedikit redupkan keseluruhan supaya kotak crop makin jelas terbaca
    ctx1.fillStyle = 'rgba(5, 8, 15, 0.34)';
    ctx1.fillRect(0, 0, bw, bh);
    // tampilkan area crop dengan kecerahan penuh
    for (const key of ['gameplay', 'facecam']) {
      const [x, y, w, h] = ED.gamingCrop[key];
      ctx1.drawImage(v, x * v.videoWidth, y * v.videoHeight, w * v.videoWidth, h * v.videoHeight,
        x * bw, y * bh, w * bw, h * bh);
    }
  }

  // 2. Preview 9:16 langsung (atas Facecam, bawah Gameplay)
  const stage = $('ed-stage');
  const pw = Math.max(2, Math.round(stage.clientWidth * (window.devicePixelRatio || 1)));
  const ph = Math.max(2, Math.round(stage.clientHeight * (window.devicePixelRatio || 1)));
  if (prev.width !== pw || prev.height !== ph) { prev.width = pw; prev.height = ph; }
  const ctx2 = prev.getContext('2d');
  ctx2.fillStyle = '#06090f';
  ctx2.fillRect(0, 0, pw, ph);
  if (hasVideo) {
    const faceH = Math.round(ph * gcSplit());
    const gameplayH = ph - faceH;
    const faceY = ED.gamingCrop.swap ? gameplayH : 0;
    const gameplayY = ED.gamingCrop.swap ? 0 : faceH;
    for (const [key, y, h] of [['facecam', faceY, faceH], ['gameplay', gameplayY, gameplayH]]) {
      if (key === 'gameplay' && ED.gamingCrop.gameplay_fit) {
        drawVideoFit(ctx2, v, pw, h, y);
        continue;
      }
      const [x, sy, sw, sh] = ED.gamingCrop[key];
      ctx2.drawImage(v, x * v.videoWidth, sy * v.videoHeight, sw * v.videoWidth, sh * v.videoHeight, 0, y, pw, h);
    }
  }
}

function gcSetupInteractions() {
  const board = $('gc-board');
  let drag = null;
  board.addEventListener('pointerdown', (ev) => {
    const boxEl = ev.target.closest('.crop-box');
    if (!boxEl) return;
    ev.preventDefault();
    const which = boxEl.dataset.box;
    const handle = ev.target.dataset.h || 'move';
    board.querySelectorAll('.crop-box').forEach((b) => b.classList.toggle('active', b === boxEl));
    const rect = board.getBoundingClientRect();
    drag = {
      which, handle, rect,
      startX: ev.clientX, startY: ev.clientY,
      orig: [...ED.gamingCrop[which]],
      nr: gcNormRatio(which),
    };
    boxEl.setPointerCapture(ev.pointerId);
  });
  board.addEventListener('pointermove', (ev) => {
    if (!drag) return;
    const { which, handle, rect, startX, startY, orig, nr } = drag;
    const [ox, oy, ow, oh] = orig;
    const dx = (ev.clientX - startX) / Math.max(1, rect.width);
    const dy = (ev.clientY - startY) / Math.max(1, rect.height);
    if (handle === 'move') {
      const nx = Math.max(0, Math.min(1 - ow, ox + dx));
      const ny = Math.max(0, Math.min(1 - oh, oy + dy));
      ED.gamingCrop[which] = [nx, ny, ow, oh];
    } else {
      const ax = handle.includes('w') ? ox + ow : ox;
      const ay = handle.includes('n') ? oy + oh : oy;
      const maxW = handle.includes('w') ? ax : 1 - ax;
      const maxH = handle.includes('n') ? ay : 1 - ay;
      const px = Math.max(0, Math.min(1, (ev.clientX - rect.left) / Math.max(1, rect.width)));
      const py = Math.max(0, Math.min(1, (ev.clientY - rect.top) / Math.max(1, rect.height)));
      const candW = handle.includes('w') ? ax - px : px - ax;
      const candH = handle.includes('n') ? ay - py : py - ay;
      let nh = Math.max(candH, candW / nr);
      const minH = Math.max(0.08, 0.08 / nr);
      const capH = Math.min(maxH, maxW / nr);
      nh = Math.max(Math.min(minH, capH), Math.min(capH, nh));
      const nw = nh * nr;
      const nx = handle.includes('w') ? ax - nw : ax;
      const ny = handle.includes('n') ? ay - nh : ay;
      ED.gamingCrop[which] = [Math.max(0, nx), Math.max(0, ny), nw, nh];
    }
    gcRenderBoxes();
    gcDrawCanvases();
  });
  const endDrag = () => { drag = null; };
  board.addEventListener('pointerup', endDrag);
  board.addEventListener('pointercancel', endDrag);

  document.querySelectorAll('[data-fc-corner]').forEach((btn) => {
    btn.addEventListener('click', () => {
      gcEnsureBoxes();
      const [, , w, h] = ED.gamingCrop.facecam;
      const m = 0.02;
      const c = btn.dataset.fcCorner;
      const x = c.includes('r') ? Math.max(0, 1 - w - m) : m;
      const y = c.includes('b') ? Math.max(0, 1 - h - m) : m;
      ED.gamingCrop.facecam = [x, y, w, h];
      gcRenderBoxes();
      gcDrawCanvases();
    });
  });
  $('gc-reset').onclick = () => {
    const defs = gcDefaultBoxes();
    ED.gamingCrop.facecam = defs.facecam;
    ED.gamingCrop.gameplay = defs.gameplay;
    gcRenderBoxes();
    gcDrawCanvases();
  };
  $('gc-apply-all').onclick = async () => {
    if (!ED.clip) return;
    gcEnsureBoxes();
    const b = $('gc-apply-all');
    b.disabled = true;
    try {
      const r = await api(`/sessions/${ED.clip.session_id}/gaming-crop`, {
        method: 'PUT',
        body: { gaming_crop: ED.gamingCrop, gaming_split: gcSplit(), set_format: true },
      });
      toast(`Crop Gaming diterapkan ke semua ${r.updated} klip di sesi ini.`);
    } catch (e) { toast(e.message, true); }
    b.disabled = false;
  };
}
gcSetupInteractions();

function fmtDurDec(s) {
  if (!Number.isFinite(s)) return '0:00.0';
  s = Math.max(0, s);
  const whole = Math.floor(s);
  const tenths = Math.floor((s - whole) * 10 + 1e-6);
  const h = Math.floor(whole / 3600);
  const m = Math.floor((whole % 3600) / 60);
  const sec = String(whole % 60).padStart(2, '0');
  return h ? `${h}:${String(m).padStart(2, '0')}:${sec}.${tenths}` : `${m}:${sec}.${tenths}`;
}

function edIsCompiled() { return Array.isArray(ED.segments) && ED.segments.length > 0; }
function edSourceDur() {
  const v = $('ed-video');
  const vd = v && Number.isFinite(v.duration) && v.duration > 0 ? v.duration : 0;
  return Math.max(vd, Number(ED.source.duration_s) || 0, ED.end_s || 0, 10);
}
function edTotalDur() {
  const last = ED.timeline.at(-1);
  return last ? last.offset + (last.e - last.s) : 0;
}
function edMapRelToSrc(relT) {
  const idx = ED.timeline.findIndex((sg, i) => i + 1 === ED.timeline.length || relT < ED.timeline[i + 1].offset);
  if (idx < 0) return null;
  const sg = ED.timeline[idx];
  return {srcT: Math.max(sg.s, Math.min(sg.e, sg.s + (relT - sg.offset))), segIdx: idx};
}
function edRel() {
  const sg = ED.timeline[ED.curSeg];
  return sg ? sg.offset + Math.max(0, Math.min(sg.e - sg.s, $('ed-video').currentTime - sg.s)) : 0;
}
function edSegmentIndex(idx) {
  return idx + ED.timeline.length - ED.segments.length;
}
function edSyncPeakBounds() {
  const peak = $('ed-peak');
  peak.min = 0;
  peak.max = edSourceDur();
  peak.step = 'any';
  peak.value = ED.peak ?? (ED.start_s + (ED.end_s - ED.start_s) * 0.65);
}

function edRefreshWords(segmentIndex = null, sourceTime = null) {
  clearTimeout(ED.wordsTimer);
  const version = ++ED.wordsVersion;
  const video = $('ed-video');
  video.pause();
  ED.timeline = [];
  ED.words = [];
  renderWords();
  edRenderDurUi();
  drawOverlay();
  ED.wordsTimer = setTimeout(async () => {
    try {
      const q = new URLSearchParams({
        start_s: ED.start_s, end_s: ED.end_s, segments: JSON.stringify(ED.segments),
        hook_clip_on: $('ed-hook-clip').checked,
      });
      if (ED.peak != null) q.set('peak_s', ED.peak);
      const r = await api(`/clips/${ED.clip.id}/words?${q}`);
      if (version !== ED.wordsVersion) return;
      ED.timeline = r.timeline;
      ED.words = r.words;
      ED.curSeg = segmentIndex == null ? 0 : edSegmentIndex(segmentIndex);
      const sg = ED.timeline[ED.curSeg] || ED.timeline[0];
      video.currentTime = sourceTime != null && sourceTime >= sg.s && sourceTime < sg.e ? sourceTime : sg.s;
      edRenderDurUi();
      renderWords();
      drawOverlay();
    } catch (e) { if (version === ED.wordsVersion) toast(e.message, true); }
  }, 150);
}

function edRenderDurUi() {
  if (!ED.clip) return;
  const compiled = edIsCompiled();
  $('ed-trim-box').classList.toggle('hidden', compiled);
  $('ed-segs-box').classList.toggle('hidden', !compiled);
  const tot = edTotalDur();
  const srcD = edSourceDur();
  if (!compiled) {
    $('ed-dur-badge').textContent = `${tot.toFixed(1)} dtk · sumber ${fmtDur(srcD)}`;
    $('ed-start-val').textContent = fmtDurDec(ED.start_s);
    $('ed-end-val').textContent = fmtDurDec(ED.end_s);
  } else {
    $('ed-dur-badge').textContent = `${ED.segments.length} potongan · total ${tot.toFixed(1)} dtk`;
    const box = $('ed-segs-list');
    box.innerHTML = '';
    ED.segments.forEach((sg, idx) => {
      const d = Math.max(0.5, sg.e - sg.s);
      const adjust = (edge, delta) => {
        const lim = edSourceDur();
        if (edge === 's') {
          const ns = Math.max(0, Math.min(sg.e - 0.8, sg.s + delta));
          sg.s = Math.round(ns * 100) / 100;
        } else {
          const ne = Math.min(lim, Math.max(sg.s + 0.8, sg.e + delta));
          sg.e = Math.round(ne * 100) / 100;
        }
        edOnRangeUpdated(idx, edge === 's' ? sg.s : Math.max(sg.s, sg.e - 1.5));
      };
      box.append(el('div', { class: `seg-item${edSegmentIndex(idx) === ED.curSeg ? ' now' : ''}`, 'data-seg': String(idx) },
        el('span', { class: 'seg-idx tnum' }, `#${idx + 1}`),
        el('div', { class: 'seg-meta' },
          el('span', { class: 'seg-time tnum' }, `${fmtDurDec(sg.s)} – ${fmtDurDec(sg.e)} (${d.toFixed(1)} dtk)`),
          sg.note ? el('span', { class: 'seg-note', title: sg.note }, sg.note) : null),
        el('div', { class: 'seg-acts' },
          el('button', { type: 'button', class: 'ghost xs', title: 'Putar potongan ini', onclick: () => {
            if (!ED.timeline.length) return;
            ED.curSeg = edSegmentIndex(idx);
            const v = $('ed-video');
            v.currentTime = sg.s;
            v.play().catch(() => {});
            edRenderDurUi();
          } }, '▶'),
          el('button', { type: 'button', class: 'ghost xs', title: 'Mundurkan awal 2 detik', onclick: () => adjust('s', -2) }, 'Awal −2s'),
          el('button', { type: 'button', class: 'ghost xs', title: 'Majukan awal 2 detik', onclick: () => adjust('s', 2) }, '+2s'),
          el('button', { type: 'button', class: 'ghost xs', title: 'Pendekkan akhir 2 detik', onclick: () => adjust('e', -2) }, 'Akhir −2s'),
          el('button', { type: 'button', class: 'ghost xs', title: 'Perpanjang akhir 2 detik', onclick: () => adjust('e', 2) }, '+2s'),
          el('button', { type: 'button', class: 'ghost xs', title: 'Hapus potongan ini', disabled: ED.segments.length <= 1, onclick: () => {
            if (ED.segments.length <= 1) return;
            ED.segments.splice(idx, 1);
            edOnRangeUpdated(Math.min(idx, ED.segments.length - 1));
          } }, '×'))));
    });
  }
  $('ed-seek').max = tot.toFixed(2);
  edSyncPeakBounds();
  edHookUi();
  if (typeof tlRender === 'function') tlRender(!TL.drag);
}

function edOnRangeUpdated(segmentIndex = null, sourceTime = null) {
  if (edIsCompiled()) {
    ED.start_s = Math.min(...ED.segments.map((x) => x.s));
    ED.end_s = Math.max(...ED.segments.map((x) => x.e));
  }
  refreshLayout();
  edRefreshWords(segmentIndex, sourceTime);
}

// ---------- v2.1: Visual Timeline Edit Video (Mini CapCut) ----------

const TL = {
  zoom: 1,
  winStart: 0,
  winEnd: 60,
  selSeg: 0,
  drag: null,
};

function tlCalcWindow() {
  const srcD = edSourceDur();
  let cMin = ED.start_s;
  let cMax = ED.end_s;
  if (edIsCompiled()) {
    cMin = Math.min(...ED.segments.map((x) => x.s));
    cMax = Math.max(...ED.segments.map((x) => x.e));
  }
  if ($('ed-hook-clip').checked && ED.peak != null) {
    cMin = Math.min(cMin, ED.peak);
    cMax = Math.max(cMax, Math.min(srcD, ED.peak + 5));
  }
  const span = Math.max(10, cMax - cMin);
  const pad = Math.max(15, Math.min(90, span * 0.45));
  const ws = Math.max(0, cMin - pad);
  const we = Math.min(srcD, Math.max(ws + 10, cMax + pad));
  return { ws, we };
}

function tlTimeToPct(t) {
  const span = Math.max(0.1, TL.winEnd - TL.winStart);
  return Math.max(0, Math.min(100, ((t - TL.winStart) / span) * 100));
}

function tlClientXToTime(clientX) {
  const track = $('tl-track');
  const rect = track.getBoundingClientRect();
  const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / Math.max(1, rect.width)));
  return TL.winStart + ratio * (TL.winEnd - TL.winStart);
}

function tlSeekToSource(srcT) {
  const lim = edSourceDur();
  const t = Math.max(0, Math.min(lim, srcT));
  const v = $('ed-video');
  const tlIdx = ED.timeline.findIndex((sg) => t >= sg.s - 0.02 && t <= sg.e + 0.02);
  if (tlIdx >= 0) {
    ED.curSeg = tlIdx;
    if (edIsCompiled()) {
      const base = ED.timeline.length - ED.segments.length;
      if (tlIdx >= base) TL.selSeg = tlIdx - base;
    }
  }
  if (Number.isFinite(t)) v.currentTime = t;
  tlUpdatePlayhead();
  drawOverlay();
}

function tlDrawHeatmap() {
  const cvs = $('tl-heat');
  if (!cvs) return;
  const lane = $('tl-video-lane');
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(2, Math.round(lane.clientWidth * dpr));
  const h = Math.max(2, Math.round(lane.clientHeight * dpr));
  if (cvs.width !== w || cvs.height !== h) { cvs.width = w; cvs.height = h; }
  const ctx = cvs.getContext('2d');
  ctx.clearRect(0, 0, w, h);
  const hm = ED.heatmap;
  if (!Array.isArray(hm) || !hm.length) return;
  const span = Math.max(0.1, TL.winEnd - TL.winStart);
  const pts = [];
  for (const pt of hm) {
    const s = Number(pt.s ?? pt.start_time ?? 0);
    const e = Number(pt.e ?? pt.end_time ?? s);
    const val = Math.max(0, Math.min(1, Number(pt.v ?? pt.value ?? 0)));
    if (e < TL.winStart || s > TL.winEnd) continue;
    const mid = (s + e) * 0.5;
    const x = ((mid - TL.winStart) / span) * w;
    const y = h - val * (h * 0.78) - 2 * dpr;
    pts.push([x, y]);
  }
  if (pts.length < 2) return;
  ctx.beginPath();
  ctx.moveTo(pts[0][0], h);
  for (const [x, y] of pts) ctx.lineTo(x, y);
  ctx.lineTo(pts[pts.length - 1][0], h);
  ctx.closePath();
  const grad = ctx.createLinearGradient(0, 0, 0, h);
  grad.addColorStop(0, 'rgba(245, 179, 1, 0.34)');
  grad.addColorStop(1, 'rgba(245, 179, 1, 0.03)');
  ctx.fillStyle = grad;
  ctx.fill();
  ctx.beginPath();
  pts.forEach(([x, y], i) => (i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y)));
  ctx.strokeStyle = 'rgba(245, 179, 1, 0.52)';
  ctx.lineWidth = 1.5 * dpr;
  ctx.stroke();
}

function tlRenderRuler() {
  const ruler = $('tl-ruler');
  if (!ruler) return;
  ruler.innerHTML = '';
  const span = Math.max(1, TL.winEnd - TL.winStart);
  const pxW = Math.max(300, $('tl-track').clientWidth || 600);
  const targetSteps = Math.max(4, Math.floor(pxW / 86));
  const raw = span / targetSteps;
  const nice = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600];
  const step = nice.find((n) => n >= raw) || Math.ceil(raw / 60) * 60;
  const minor = step >= 10 ? step / 2 : (step >= 2 ? 1 : 0.5);
  const first = Math.ceil(TL.winStart / minor) * minor;
  for (let t = first; t <= TL.winEnd + 0.001; t += minor) {
    const isMajor = Math.abs((t / step) - Math.round(t / step)) < 0.02;
    const pct = ((t - TL.winStart) / span) * 100;
    if (pct < 0 || pct > 99.5) continue;
    ruler.append(el('span', {
      class: isMajor ? 'tl-tick tnum' : 'tl-tick minor',
      style: `left:${pct.toFixed(3)}%`,
    }, isMajor ? fmtDur(t) : ''));
  }
}

function tlRenderCaps() {
  const lane = $('tl-cap-lane');
  if (!lane) return;
  lane.innerHTML = '';
  const active = edActiveWords();
  if (!active.length) return;
  const span = Math.max(0.1, TL.winEnd - TL.winStart);
  // Kelompokkan kata per frasa agar mudah dibaca di zoom 1x maupun 2x/4x
  const phrases = [];
  let cur = null;
  for (const w of active) {
    const ws = Number(w.src_s);
    const we = ws + Math.max(0.15, Number(w.e) - Number(w.s));
    if (!cur || cur.words.length >= 7 || (ws - cur.e > 1.25) || (we - cur.s > 6.5) || ws < cur.s) {
      cur = { s: ws, e: we, words: [w.t], seg: w.seg };
      phrases.push(cur);
    } else {
      cur.e = Math.max(cur.e, we);
      cur.words.push(w.t);
    }
  }
  for (const ph of phrases) {
    if (ph.e < TL.winStart || ph.s > TL.winEnd) continue;
    const left = Math.max(0, ((ph.s - TL.winStart) / span) * 100);
    const right = Math.min(100, ((ph.e - TL.winStart) / span) * 100);
    const width = Math.max(1.2, right - left);
    const txt = ph.words.join(' ');
    const chip = el('div', {
      class: 'tl-cap-chip',
      style: `left:${left.toFixed(3)}%;width:${width.toFixed(3)}%`,
      title: `${fmtDurDec(ph.s)} · ${txt}`,
      onclick: (ev) => {
        ev.stopPropagation();
        if (ph.seg != null) ED.curSeg = ph.seg;
        tlSeekToSource(ph.s);
      },
    }, txt);
    lane.append(chip);
  }
}

function tlRenderHook() {
  const hook = $('tl-hook');
  if (!hook) return;
  const on = $('ed-hook-clip').checked && ED.peak != null;
  hook.classList.toggle('hidden', !on);
  if (!on) return;
  const srcD = edSourceDur();
  const s = Math.max(0, Math.min(srcD, Number(ED.peak)));
  const e = Math.min(srcD, s + 5);
  const span = Math.max(0.1, TL.winEnd - TL.winStart);
  const left = ((s - TL.winStart) / span) * 100;
  const width = Math.max(2.2, ((e - s) / span) * 100);
  hook.style.left = `${Math.max(0, Math.min(97, left)).toFixed(3)}%`;
  hook.style.width = `${Math.min(100 - Math.max(0, left), width).toFixed(3)}%`;
  hook.title = `Hook 5 detik: ${fmtDurDec(s)} – ${fmtDurDec(e)} (geser untuk pindah)`;
}

function tlRenderSegs() {
  const box = $('tl-segs');
  if (!box) return;
  box.innerHTML = '';
  const compiled = edIsCompiled();
  const list = compiled
    ? ED.segments.map((sg, i) => ({ s: sg.s, e: sg.e, idx: i, label: `#${i + 1} · ${(sg.e - sg.s).toFixed(1)}d` }))
    : [{ s: ED.start_s, e: ED.end_s, idx: -1, label: `Klip · ${Math.max(0, ED.end_s - ED.start_s).toFixed(1)} dtk` }];
  const span = Math.max(0.1, TL.winEnd - TL.winStart);
  for (const item of list) {
    const left = ((item.s - TL.winStart) / span) * 100;
    const width = ((item.e - item.s) / span) * 100;
    const isActive = compiled ? item.idx === TL.selSeg : true;
    const segEl = el('div', {
      class: `tl-seg${isActive ? ' active' : ''}`,
      'data-idx': String(item.idx),
      style: `left:${left.toFixed(3)}%;width:${Math.max(1.2, width).toFixed(3)}%`,
      title: `${fmtDurDec(item.s)} – ${fmtDurDec(item.e)} (${(item.e - item.s).toFixed(1)} dtk)`,
    },
    el('span', { class: 'tl-h l', 'data-edge': 'l', title: 'Tarik tepi kiri untuk potong/perpanjang awal' }),
    el('span', { class: 'tl-seg-lbl tnum' }, item.label),
    el('span', { class: 'tl-h r', 'data-edge': 'r', title: 'Tarik tepi kanan untuk potong/perpanjang akhir' }));
    box.append(segEl);
  }
  const delBtn = $('tl-del-seg');
  const rstBtn = $('tl-reset-segs');
  if (delBtn) delBtn.classList.toggle('hidden', !compiled || ED.segments.length <= 1);
  if (rstBtn) rstBtn.classList.toggle('hidden', !compiled);
}

function tlUpdatePlayhead() {
  const ph = $('tl-playhead');
  if (!ph || !ED.clip) return;
  const v = $('ed-video');
  const fallback = (ED.timeline[ED.curSeg] && ED.timeline[ED.curSeg].s) ?? ED.start_s;
  const srcT = (v.readyState >= 1 && Number.isFinite(v.currentTime)) ? v.currentTime : fallback;
  const pct = tlTimeToPct(srcT);
  ph.style.left = `${pct.toFixed(3)}%`;
  const tc = $('tl-timecode');
  if (tc) {
    const rel = edRel();
    const tot = edTotalDur();
    tc.textContent = `${fmtDurDec(rel)} / ${fmtDurDec(tot)} · Sumber ${fmtDurDec(srcT)}`;
  }
}

function tlRender(recalcWindow = false) {
  if (!ED.clip || !$('ed-timeline')) return;
  if (recalcWindow || TL.winEnd <= TL.winStart) {
    const { ws, we } = tlCalcWindow();
    TL.winStart = ws;
    TL.winEnd = we;
  }
  const track = $('tl-track');
  track.style.width = `${TL.zoom * 100}%`;
  tlRenderRuler();
  tlRenderSegs();
  tlRenderHook();
  tlRenderCaps();
  tlDrawHeatmap();
  tlUpdatePlayhead();
}

function tlSplitAtPlayhead() {
  if (!ED.clip) return;
  const v = $('ed-video');
  const srcT = Math.round((Number(v.currentTime) || 0) * 100) / 100;
  if (!edIsCompiled()) {
    if (srcT < ED.start_s + 0.8 || srcT > ED.end_s - 0.8) {
      return toast('Pindahkan garis merah (playhead) ke dalam klip (min. 0.8 dtk dari tepi) untuk memotong.', true);
    }
    ED.segments = [
      { s: ED.start_s, e: srcT, note: 'Bagian 1' },
      { s: srcT, e: ED.end_s, note: 'Bagian 2' },
    ];
    TL.selSeg = 1;
    edOnRangeUpdated(1, srcT);
    toast('Klip dipotong menjadi 2 segmen! Klik segmen lalu "Hapus segmen" untuk membuang bagian yang tidak perlu.');
    return;
  }
  if (ED.segments.length >= 30) return toast('Maksimal 30 potongan segmen.', true);
  const idx = ED.segments.findIndex((sg) => srcT >= sg.s + 0.8 && srcT <= sg.e - 0.8);
  if (idx < 0) {
    return toast('Pindahkan garis merah (playhead) ke dalam salah satu segmen (min. 0.8 dtk dari tepi) untuk memotong.', true);
  }
  const orig = ED.segments[idx];
  const leftSeg = { s: orig.s, e: srcT, note: orig.note || `Bagian ${idx + 1}` };
  const rightSeg = { s: srcT, e: orig.e, note: `Bagian ${idx + 2}` };
  ED.segments.splice(idx, 1, leftSeg, rightSeg);
  TL.selSeg = idx + 1;
  edOnRangeUpdated(idx + 1, srcT);
  toast(`Segmen #${idx + 1} dipotong di ${fmtDurDec(srcT)}.`);
}

function tlDeleteSelectedSeg() {
  if (!ED.clip || !edIsCompiled() || ED.segments.length <= 1) return;
  const idx = Math.max(0, Math.min(ED.segments.length - 1, TL.selSeg));
  const remDur = ED.segments.reduce((acc, sg, i) => (i === idx ? acc : acc + (sg.e - sg.s)), 0);
  if (remDur < 1.5) return toast('Total durasi potongan minimal 1.5 detik.', true);
  ED.segments.splice(idx, 1);
  TL.selSeg = Math.min(idx, ED.segments.length - 1);
  edOnRangeUpdated(TL.selSeg);
  toast(`Segmen #${idx + 1} dihapus.`);
}

function tlResetSegments() {
  if (!ED.clip || !edIsCompiled()) return;
  const lim = edSourceDur();
  let s = Math.min(...ED.segments.map((x) => x.s));
  let e = Math.max(...ED.segments.map((x) => x.e));
  if (e - s < 3.0) {
    e = Math.min(lim, s + 3.0);
    if (e - s < 3.0) s = Math.max(0, e - 3.0);
  }
  ED.segments = [];
  ED.start_s = Math.round(s * 100) / 100;
  ED.end_s = Math.round(e * 100) / 100;
  TL.selSeg = 0;
  edOnRangeUpdated(null, ED.start_s);
  toast('Semua potongan digabung kembali menjadi 1 klip utuh.');
}

function tlSetupInteractions() {
  const track = $('tl-track');
  if (!track) return;

  $('tl-play').onclick = () => $('ed-play').click();
  $('tl-split').onclick = tlSplitAtPlayhead;
  $('tl-del-seg').onclick = tlDeleteSelectedSeg;
  $('tl-reset-segs').onclick = tlResetSegments;

  document.querySelectorAll('#tl-zoom button').forEach((btn) => {
    btn.addEventListener('click', () => {
      TL.zoom = Number(btn.dataset.z) || 1;
      document.querySelectorAll('#tl-zoom button').forEach((b) => b.classList.toggle('on', b === btn));
      tlRender(false);
    });
  });

  track.addEventListener('pointerdown', (ev) => {
    if (!ED.clip) return;
    const handle = ev.target.closest('.tl-h');
    const hookEl = ev.target.closest('#tl-hook');
    const segEl = ev.target.closest('.tl-seg');
    const capEl = ev.target.closest('.tl-cap-chip');
    if (capEl) return; // ditangani onclick chip caption

    ev.preventDefault();
    const v = $('ed-video');
    v.pause();

    if (handle && segEl) {
      const idx = Number(segEl.dataset.idx);
      const edge = handle.dataset.edge;
      if (idx >= 0) TL.selSeg = idx;
      handle.classList.add('dragging');
      TL.drag = { type: edge === 'l' ? 'trim-l' : 'trim-r', idx, handleEl: handle, segEl, moved: false };
      track.setPointerCapture(ev.pointerId);
      return;
    }

    if (hookEl) {
      const startT = tlClientXToTime(ev.clientX);
      TL.drag = { type: 'hook', startT, origPeak: Number(ED.peak ?? ED.start_s), moved: false };
      track.setPointerCapture(ev.pointerId);
      return;
    }

    if (segEl) {
      const idx = Number(segEl.dataset.idx);
      if (idx >= 0 && idx !== TL.selSeg) {
        TL.selSeg = idx;
        tlRenderSegs();
      }
    }

    // Scrub playhead di ruler / area video / segmen
    TL.drag = { type: 'scrub', moved: false };
    track.setPointerCapture(ev.pointerId);
    tlSeekToSource(tlClientXToTime(ev.clientX));
  });

  track.addEventListener('pointermove', (ev) => {
    if (!TL.drag || !ED.clip) return;
    const d = TL.drag;
    d.moved = true;
    const srcD = edSourceDur();
    const t = tlClientXToTime(ev.clientX);

    if (d.type === 'scrub') {
      tlSeekToSource(t);
      return;
    }

    if (d.type === 'hook') {
      const dt = t - d.startT;
      const np = Math.round(Math.max(0, Math.min(Math.max(0, srcD - 1), d.origPeak + dt)) * 100) / 100;
      ED.peak = np;
      $('ed-peak').value = np;
      $('ed-peak-val').textContent = fmtDur(np);
      tlRenderHook();
      $('ed-video').currentTime = np;
      tlUpdatePlayhead();
      return;
    }

    const r = Math.round(t * 100) / 100;
    if (d.idx < 0) {
      // Single clip trim
      if (d.type === 'trim-l') {
        ED.start_s = Math.max(0, Math.min(ED.end_s - 3.0, r));
        $('ed-video').currentTime = ED.start_s;
      } else {
        ED.end_s = Math.min(srcD, Math.max(ED.start_s + 3.0, r));
        $('ed-video').currentTime = ED.end_s;
      }
      $('ed-start-val').textContent = fmtDurDec(ED.start_s);
      $('ed-end-val').textContent = fmtDurDec(ED.end_s);
      $('ed-dur-badge').textContent = `${(ED.end_s - ED.start_s).toFixed(1)} dtk · sumber ${fmtDur(srcD)}`;
    } else {
      // Multi-segment trim
      const sg = ED.segments[d.idx];
      if (!sg) return;
      const prev = ED.segments[d.idx - 1];
      const next = ED.segments[d.idx + 1];
      const minBound = prev ? prev.e : 0;
      const maxBound = next ? next.s : srcD;
      if (d.type === 'trim-l') {
        sg.s = Math.max(minBound, Math.min(sg.e - 0.8, r));
        $('ed-video').currentTime = sg.s;
      } else {
        sg.e = Math.min(maxBound, Math.max(sg.s + 0.8, r));
        $('ed-video').currentTime = sg.e;
      }
      const tot = ED.segments.reduce((acc, x) => acc + (x.e - x.s), 0);
      $('ed-dur-badge').textContent = `${ED.segments.length} potongan · total ${tot.toFixed(1)} dtk`;
    }
    tlRenderSegs();
    tlUpdatePlayhead();
  });

  const finishDrag = () => {
    if (!TL.drag) return;
    const d = TL.drag;
    TL.drag = null;
    if (d.handleEl) d.handleEl.classList.remove('dragging');
    if (!d.moved) return;
    if (d.type === 'trim-l' || d.type === 'trim-r') {
      const edgeT = d.idx < 0
        ? (d.type === 'trim-l' ? ED.start_s : Math.max(ED.start_s, ED.end_s - 1.5))
        : (d.type === 'trim-l' ? ED.segments[d.idx].s : Math.max(ED.segments[d.idx].s, ED.segments[d.idx].e - 1.5));
      edOnRangeUpdated(d.idx >= 0 ? d.idx : null, edgeT);
      tlRender(true);
    } else if (d.type === 'hook') {
      refreshLayout();
      edRefreshWords();
      tlRender(true);
    }
  };
  track.addEventListener('pointerup', finishDrag);
  track.addEventListener('pointercancel', finishDrag);

  // Shortcut keyboard di Editor: Spasi untuk Putar/Jeda, panah kiri/kanan di timeline untuk geser ±1 dtk
  window.addEventListener('keydown', (ev) => {
    if (!$('view-editor').classList.contains('on') || !ED.clip) return;
    if (!$('welcome-modal').classList.contains('hidden') || !$('update-modal').classList.contains('hidden')) return;
    const ae = document.activeElement;
    const isInput = ae && (['INPUT', 'TEXTAREA', 'SELECT', 'BUTTON'].includes(ae.tagName) || ae.isContentEditable);
    if (ev.code === 'Space' && !isInput) {
      ev.preventDefault();
      $('ed-play').click();
    } else if ((ev.key === 'ArrowLeft' || ev.key === 'ArrowRight') && ae === $('ed-timeline')) {
      ev.preventDefault();
      const delta = ev.key === 'ArrowRight' ? 1 : -1;
      tlSeekToSource(($('ed-video').currentTime || 0) + delta);
    }
  });
}
tlSetupInteractions();

document.querySelectorAll('[data-trim]').forEach((btn) => {
  btn.addEventListener('click', () => {
    if (!ED.clip || edIsCompiled()) return;
    const edge = btn.dataset.trim;
    const delta = Number(btn.dataset.delta);
    const lim = edSourceDur();
    if (edge === 'start') {
      const ns = Math.max(0, Math.min(ED.end_s - 3, ED.start_s + delta));
      if (Math.abs(ns - ED.start_s) < 0.05) return toast(delta > 0 ? 'Durasi minimal 3 detik.' : 'Sudah di awal video.', true);
      ED.start_s = Math.round(ns * 100) / 100;
      $('ed-video').currentTime = ED.start_s;
    } else {
      const ne = Math.min(lim, Math.max(ED.start_s + 3, ED.end_s + delta));
      if (Math.abs(ne - ED.end_s) < 0.05) return toast(delta < 0 ? 'Durasi minimal 3 detik.' : 'Sudah di akhir video.', true);
      ED.end_s = Math.round(ne * 100) / 100;
      $('ed-video').currentTime = Math.max(ED.start_s, ED.end_s - 2.0);
    }
    edOnRangeUpdated(null, $('ed-video').currentTime);
  });
});

$('ed-set-start').onclick = () => {
  if (!ED.clip || edIsCompiled()) return;
  const ct = $('ed-video').currentTime;
  const ns = Math.max(0, Math.min(ED.end_s - 3, ct));
  ED.start_s = Math.round(ns * 100) / 100;
  edOnRangeUpdated(null, ct);
  toast(`Awal klip diatur ke ${fmtDurDec(ED.start_s)}.`);
};
$('ed-set-end').onclick = () => {
  if (!ED.clip || edIsCompiled()) return;
  const ct = $('ed-video').currentTime;
  const lim = edSourceDur();
  const ne = Math.min(lim, Math.max(ED.start_s + 3, ct));
  ED.end_s = Math.round(ne * 100) / 100;
  edOnRangeUpdated(null, ct);
  toast(`Akhir klip diatur ke ${fmtDurDec(ED.end_s)}.`);
};
$('ed-seg-add').onclick = () => {
  if (!ED.clip || !edIsCompiled()) return;
  const lim = edSourceDur();
  const s = Math.max(0, Math.min(lim - 1.5, $('ed-video').currentTime || 0));
  const e = Math.min(lim, s + 5.0);
  if (ED.segments.length >= 30) return toast('Maksimal 30 potongan.', true);
  const added = { s: Math.round(s * 100) / 100, e: Math.round(e * 100) / 100, note: 'Potongan tambahan' };
  ED.segments.push(added);
  ED.segments.sort((a, b) => a.s - b.s);
  edOnRangeUpdated(ED.segments.indexOf(added));
  toast('Potongan 5 detik ditambahkan.');
};

async function openEditor(cid) {
  clearTimeout(ED.wordsTimer);
  const version = ++ED.wordsVersion;
  let r;
  try { r = await api(`/clips/${cid}/words`); } catch (e) { return toast(e.message, true); }
  if (version !== ED.wordsVersion) return;
  ED.timeline = r.timeline;
  ED.peak = r.clip.peak_s;
  ED.clip = r.clip;
  ED.formatOptions = JSON.parse(r.clip.format_options || '{}');
  ED.words = r.words;
  ED.overrides = JSON.parse(r.clip.caption_overrides || '{}');
  ED.styleId = r.clip.caption_style_id || (r.style && r.style.id);
  ED.source = r.source || { width: 1920, height: 1080, duration_s: r.clip.end_s };
  ED.facecam = r.facecam || null;
  ED.heatmap = Array.isArray(r.heatmap) ? r.heatmap : [];
  ED.start_s = Number(r.clip.start_s);
  ED.end_s = Number(r.clip.end_s);
  ED.segments = clipSegs(r.clip).map((x) => ({ s: Number(x.s), e: Number(x.e), note: x.note || '' }));
  ED.curSeg = 0;
  TL.zoom = 1;
  TL.selSeg = 0;
  document.querySelectorAll('#tl-zoom button').forEach((b) => b.classList.toggle('on', b.dataset.z === '1'));
  let gc = {};
  try { gc = JSON.parse(r.clip.gaming_crop || '{}'); } catch { gc = {}; }
  ED.gamingCrop = {
    ...gc,
    mode: gc.mode === 'manual' ? 'manual' : 'auto',
    facecam: Array.isArray(gc.facecam) ? gc.facecam : null,
    gameplay: Array.isArray(gc.gameplay) ? gc.gameplay : null,
  };
  ED.titles = [];
  if (!STYLES.length) await loadStyles();
  show('editor');
  const c = ED.clip;
  $('ed-head').textContent = `Edit klip #${c.rank}`;
  initExports(c);
  ED.format = c.format;
  edFmt.set(c.format);
  edGmode.set(ED.gamingCrop.mode);
  $('ed-face').checked = !!c.face_tracking;
  $('ed-object').checked = !!c.object_tracking;
  $('ed-split').value = Math.round((c.gaming_split || 0.4) * 100);
  $('ed-hook-clip').checked = !!c.hook_clip_on;
  edRenderDurUi();
  edFormatUi();
  $('ed-title').value = c.hook_title;
  $('ed-title-ov').checked = !!c.title_overlay;
  $('ed-subs').checked = !!c.subtitle_on;
  $('ed-titles').innerHTML = '';
  edStageShape();
  const v = $('ed-video');
  v.src = media(`/sessions/${c.session_id}/source`);
  v.onloadedmetadata = () => {
    if (Number.isFinite(v.duration) && v.duration > 0 && !ED.source.duration_s) ED.source.duration_s = v.duration;
    if (ED.timeline.length) v.currentTime = ED.timeline[0].s;
    edRenderDurUi();
    gcRenderBoxes();
    tlRender(true);
    drawOverlay();
  };
  v.onloadeddata = () => { gcRenderBoxes(); drawOverlay(); };
  v.onerror = () => toast('Video sumber tidak bisa diputar (mungkin sudah dihapus). Caption tetap bisa diedit.', true);
  renderPresets();
  renderWords();
  fillCustomForm(edStyle());
  tlRender(true);
  drawOverlay();
}

const edFmt = choice('ed-format', (v) => { ED.format = v; edFormatUi(); });
const edGmode = choice('ed-gmode', (v) => {
  ED.gamingCrop.mode = v === 'manual' ? 'manual' : 'auto';
  if (ED.gamingCrop.mode === 'manual') gcEnsureBoxes();
  edFormatUi();
});
function edStageShape() {
  const f = ED.format;
  $('ed-stage').className = 'stage' + (f === 'square' ? ' square' : f === 'landscape' ? ' landscape' : f === 'blurbg916' ? ' blur' : '');
}
function edHookUi() {
  const c = ED.clip;
  if (!c) return;
  const on = $('ed-hook-clip').checked;
  $('ed-peak-box').classList.toggle('hidden', !on);
  if (!on) return;
  $('ed-peak-val').textContent = fmtDur(Number($('ed-peak').value));
  $('ed-peak-info').textContent = ED.timeline.map(sg => `${fmtDurDec(sg.s)}–${fmtDurDec(sg.e)}`).join(' → ');

}
const FRAMING_FIELDS = ['mode', 'x', 'y', 'zoom', 'background', 'color', 'blur', 'dim'];

function framingSettings() {
  const background = ED.formatOptions?.[ED.format]?.background;
  return {
    mode: 'auto', x: 0.5, y: 0.5, zoom: 1, blur: 24, dim: 0.08, color: '#000000',
    ...(ED.formatOptions?.[ED.format] || {}),
    background: background === 'black' ? 'solid' : background || (ED.format === 'blurbg916' ? 'blur' : 'solid'),
  };
}

function showShotFraming() {
  const shot = currentShot();
  const options = framingSettings();
  const panel = $('ed-shot-framing');
  const visible = ED.format === 'face916' && options.mode === 'auto' && shot?.e > shot?.s;
  panel.classList.toggle('hidden', !visible);
  if (!visible) { delete panel.dataset.range; return; }
  const range = `${shot.s}-${shot.e}`;
  if (panel.dataset.range === range) return;
  panel.dataset.range = range;
  const saved = options.shots?.find((item) => item.s === shot.s && item.e === shot.e);
  $('ed-shot-range').textContent = `Shot ${fmtDur(shot.s)}–${fmtDur(shot.e)}`;
  for (const key of ['x', 'y', 'zoom']) $(`ed-shot-${key}`).value = saved?.[key] ?? (key === 'zoom' ? 1 : 0.5);
}

function setShotFraming(reset) {
  const shot = currentShot();
  if (!shot || shot.e <= shot.s) return;
  const options = framingSettings();
  const shots = (options.shots || []).filter((item) => item.s !== shot.s || item.e !== shot.e);
  if (!reset && shots.length >= 150) return toast('Maksimal 150 override shot.', true);
  if (!reset) shots.push({ s: shot.s, e: shot.e, x: Number($('ed-shot-x').value),
    y: Number($('ed-shot-y').value), zoom: Number($('ed-shot-zoom').value) });
  ED.formatOptions.face916 = { ...options, shots };
  delete $('ed-shot-framing').dataset.range;
  refreshLayout();
}
$('ed-shot-apply').onclick = () => setShotFraming(false);
$('ed-shot-reset').onclick = () => setShotFraming(true);

function showFraming() {
  const blurPreset = ED.format === 'blurbg916';
  const options = framingSettings();
  const fit = blurPreset || options.mode === 'fit' || (ED.format === 'landscape' && options.mode === 'auto');
  const fill = !blurPreset && options.mode === 'fill';
  const visible = { mode: !blurPreset, x: fill, y: fill || fit, zoom: fill,
    background: fit, color: fit && options.background === 'solid', blur: fit && options.background === 'blur', dim: fit && options.background === 'blur' };
  $('ed-framing').classList.toggle('hidden', ED.format === 'gaming916');
  for (const key of FRAMING_FIELDS) {
    $(`ed-framing-${key}`).value = options[key];
    $(`ed-framing-${key}-label`).classList.toggle('hidden', !visible[key]);
  }
}

for (const key of FRAMING_FIELDS) {
  $(`ed-framing-${key}`).addEventListener('input', (event) => {
    if (!ED.clip) return;
    const input = event.target;
    const value = input.type === 'range' ? Number(input.value) : input.value;
    ED.formatOptions[ED.format] = { ...framingSettings(), [key]: value };
    if (input.tagName === 'SELECT') showFraming();
    refreshLayout();
  });
}

function edFormatUi() {
  const f = ED.format;
  const isGaming = f === 'gaming916';
  const manual = gcIsManual();
  $('ed-split-box').classList.toggle('hidden', !isGaming);
  $('ed-gmode-box').classList.toggle('hidden', !isGaming);
  $('ed-gaming-layout').classList.toggle('hidden', !isGaming);
  $('ed-gameplay-fit').checked = !!ED.gamingCrop.gameplay_fit;
  $('ed-gaming-swap').checked = !!ED.gamingCrop.swap;
  $('ed-no-facecam').checked = ED.gamingCrop.no_facecam === 'fit';
  $('ed-no-facecam').disabled = manual;
  $('ed-crop-box').classList.toggle('hidden', !manual);
  $('ed-split-val').textContent = `${$('ed-split').value}%`;
  const objectSupported = ['face916', 'square'].includes(f);
  if (!objectSupported && $('ed-object').checked) {
    $('ed-object').checked = false;
    if (f === 'gaming916') $('ed-face').checked = true;
  }
  $('ed-face').disabled = !['face916', 'square', 'gaming916'].includes(f) || manual;
  $('ed-object').disabled = !objectSupported || manual;
  $('ed-stage-hint').textContent = manual
    ? 'Preview langsung sesuai area Facecam (atas) dan Gameplay (bawah) yang kamu pilih.'
    : $('ed-object').checked
      ? 'Preview mencari area visual paling menonjol dan mengikuti posisinya pada klip ini.'
      : 'Preview mengikuti wajah dan layout 2 orang pada klip ini.';
  edStageShape();
  showFraming();
  refreshLayout();
  edHookUi();
  if (manual) gcRenderBoxes();
  drawOverlay();
}
$('ed-split').addEventListener('input', edFormatUi);
$('ed-face').addEventListener('change', () => {
  if ($('ed-face').checked) $('ed-object').checked = false;
  edFormatUi();
});
$('ed-object').addEventListener('change', () => {
  if ($('ed-object').checked) $('ed-face').checked = false;
  edFormatUi();
});
for (const [id, key] of [['ed-gameplay-fit', 'gameplay_fit'], ['ed-gaming-swap', 'swap'], ['ed-no-facecam', 'no_facecam']]) {
  $(id).addEventListener('change', () => {
    ED.gamingCrop[key] = $(id).checked ? (key === 'no_facecam' ? 'fit' : true) : false;
    edFormatUi();
  });
}
$('ed-hook-clip').addEventListener('change', () => { refreshLayout(); edRefreshWords(); });
$('ed-peak').addEventListener('input', () => {
  ED.peak = Number($('ed-peak').value);
  refreshLayout();
  edRefreshWords();
});

function drawOverlay() {
  if (!ED.clip || !$('view-editor').classList.contains('on')) return;
  gcDrawCanvases();
  showShotFraming();
  const st = edStyle();
  if (!st) return;
  const t = edRel();
  const dur = edTotalDur();
  const stage = $('ed-stage');
  const H = stage.clientHeight;
  const land = ED.format === 'landscape';
  const px = st.font_size * (land ? 0.75 * H / 1080 : H / 1920);
  const cap = $('ed-ov-cap');
  cap.innerHTML = '';
  let y = st.position_y;
  if (currentShot()?.kind === 'dual') y = 0.5;
  if (ED.format === 'gaming916') {
    const shot = currentShot();
    if (gcIsManual()) y = ED.gamingCrop.swap ? 1 - gcSplit() : gcSplit();
    else if (shot?.kind === 'gaming') y = shot.top / currentLayout.height;
  }
  cap.style.top = `${y * 100}%`;
  if ($('ed-subs').checked) {
    const groups = groupWords(edActiveWords().filter(w => w.seg === ED.curSeg), Math.max(1, st.words_per_line || 3));
    for (let gi = 0; gi < groups.length; gi++) {
      const g = groups[gi];
      const nxt = gi + 1 < groups.length ? groups[gi + 1][0].s : (ED.timeline[ED.curSeg + 1]?.offset ?? dur);
      const hold = Math.min(nxt, g[g.length - 1].e + 0.4);
      if (t < g[0].s || t >= hold) continue;
      let active = 0;
      for (let k = 0; k < g.length; k++) if (t >= g[k].s) active = k;
      const line = el('span');
      if (isEditorialStyle(st)) {
        const empIdx = g.length - 1;
        const glowPx = Math.max(4, px * 0.28);
        line.style.lineHeight = '1.05';
        for (let k = 0; k <= active; k++) {
          const w = g[k];
          const txt = st.uppercase ? w.t.toUpperCase() : w.t;
          const sp = el('span', {}, txt);
          if (k === empIdx) {
            Object.assign(sp.style, {
              fontFamily: '"Playfair Display", Georgia, serif',
              fontStyle: 'italic',
              fontWeight: '500',
              fontSize: `${px * 1.75}px`,
              color: st.highlight_color,
              textShadow: `0 0 ${glowPx}px ${st.highlight_color}bb, 0 0 ${glowPx * 2}px ${st.highlight_color}66`,
            });
          } else {
            Object.assign(sp.style, {
              fontFamily: '"Poppins SemiBold", sans-serif',
              fontStyle: 'normal',
              fontWeight: '600',
              fontSize: `${px}px`,
              color: st.color,
              textShadow: `0 2px ${Math.max(4, px * 0.2)}px ${st.outline_color}cc`,
            });
          }
          line.append(sp, k < active ? ' ' : '');
        }
      } else {
        g.forEach((w, k) => {
          const txt = st.uppercase ? w.t.toUpperCase() : w.t;
          line.append(el('span', { style: `color:${k === active ? st.highlight_color : st.color}` }, txt), k < g.length - 1 ? ' ' : '');
        });
        Object.assign(line.style, {
          fontFamily: `"${st.font_family}"`, fontSize: `${px}px`, fontWeight: st.bold ? '700' : '400',
          color: st.color,
        });
        const o = Math.max(0, st.outline_px * (land ? 0.75 * H / 1080 : H / 1920));
        if (st.box) {
          Object.assign(line.style, { background: st.outline_color, padding: `${o * 0.6}px ${o}px`, boxDecorationBreak: 'clone' });
        } else if (o > 0) {
          line.style.webkitTextStroke = `${o * 2}px ${st.outline_color}`;
          line.style.paintOrder = 'stroke fill';
        }
      }
      cap.append(line);
      break;
    }
  }
  const ti = $('ed-ov-title');
  const showTitle = $('ed-title-ov').checked && t < 3 && $('ed-title').value.trim();
  ti.classList.toggle('hidden', !showTitle);
  if (showTitle) {
    ti.innerHTML = '';
    ti.style.top = `${(ED.format === 'gaming916' ? 0.06 : 0.10) * 100}%`;
    const sp = el('span', {}, $('ed-title').value.trim());
    sp.style.fontSize = `${76 * (land ? 0.75 * H / 1080 : H / 1920)}px`;
    ti.append(sp);
  }
  const promo = $('ed-ov-promo');
  const promoText = (ED.clip.promo_text || '').trim();
  promo.classList.toggle('hidden', !promoText);
  if (promoText) {
    promo.textContent = promoText;
    promo.style.fontSize = `${38 * (land ? 0.75 * H / 1080 : H / 1920)}px`;
  }
  $('ed-seek').value = t.toFixed(2);
  $('ed-time').textContent = `${fmtDur(t)} / ${fmtDur(dur)}`;
  tlUpdatePlayhead();
  document.querySelectorAll('#ed-words input').forEach((inp) => {
    inp.classList.toggle('now', t >= Number(inp.dataset.s) && t < Number(inp.dataset.e));
  });
  if (edIsCompiled()) {
    document.querySelectorAll('#ed-segs-list .seg-item').forEach((row, i) => {
      row.classList.toggle('now', edSegmentIndex(i) === ED.curSeg);
    });
  }
}

function edLoop() {
  const v = $('ed-video');
  const sg = ED.timeline[ED.curSeg];
  if (sg && !v.seeking && v.currentTime >= sg.e) edAdvance();
  drawOverlay();
  if (!v.paused) ED.raf = requestAnimationFrame(edLoop);
}

function edAdvance() {
  const v = $('ed-video');
  const next = ED.curSeg + 1;
  const finished = next >= ED.timeline.length;
  if (finished) v.pause();
  ED.curSeg = finished ? 0 : next;
  v.currentTime = ED.timeline[ED.curSeg].s;
  if (!finished && v.paused) v.play().catch(() => {});
}

$('ed-video').addEventListener('ended', () => {
  if (ED.timeline.length && $('ed-video').ended) edAdvance();
});
$('ed-play').onclick = () => {
  const v = $('ed-video');
  const sg = ED.timeline[ED.curSeg];
  if (!sg) return;
  if (v.paused) {
    if (v.currentTime < sg.s || v.currentTime >= sg.e) v.currentTime = sg.s;
    v.play().catch(() => {});
  } else v.pause();
};
$('ed-video').addEventListener('play', () => {
  $('ed-play').textContent = 'Jeda';
  if ($('tl-play')) $('tl-play').textContent = '⏸ Jeda';
  ED.raf = requestAnimationFrame(edLoop);
});
$('ed-video').addEventListener('pause', () => {
  $('ed-play').textContent = 'Putar';
  if ($('tl-play')) $('tl-play').textContent = '▶ Putar';
  cancelAnimationFrame(ED.raf);
  drawOverlay();
});
$('ed-video').addEventListener('seeked', drawOverlay);
$('ed-seek').addEventListener('input', () => {
  const m = edMapRelToSrc(Number($('ed-seek').value));
  if (!m) return;
  ED.curSeg = m.segIdx;
  $('ed-video').currentTime = m.srcT;
});
['ed-title', 'ed-title-ov', 'ed-subs'].forEach((id) => $(id).addEventListener('input', drawOverlay));
window.addEventListener('resize', () => { gcRenderBoxes(); tlRender(false); drawOverlay(); });

function renderWords() {
  const box = $('ed-words');
  box.innerHTML = '';
  for (const w of ED.words) {
    const val = ED.overrides[w.i] ?? w.orig;
    const inp = el('input', { value: val, placeholder: w.orig, 'data-i': w.i, 'data-s': w.s, 'data-e': w.e, 'aria-label': `Kata ${w.orig}`, title: `Asli: ${w.orig}` });
    const fit = () => { inp.style.width = `calc(${Math.max(3, (inp.value || w.orig).length + 1)}ch + 14px)`; };
    const mark = () => {
      const v = inp.value;
      inp.classList.toggle('edited', v.trim() !== '' && v !== w.orig);
      inp.classList.toggle('deleted', v.trim() === '');
    };
    inp.addEventListener('focus', () => {
      if (w.seg != null) ED.curSeg = w.seg;
      $('ed-video').currentTime = w.src_s;
    });
    inp.addEventListener('input', () => {
      if (inp.value === w.orig) delete ED.overrides[w.i];
      else ED.overrides[w.i] = inp.value;
      fit(); mark();
      for (const copy of box.querySelectorAll(`input[data-i="${w.i}"]`)) {
        copy.value = inp.value;
        copy.style.width = inp.style.width;
        copy.classList.toggle('edited', inp.classList.contains('edited'));
        copy.classList.toggle('deleted', inp.classList.contains('deleted'));
      }
      tlRenderCaps();
      drawOverlay();
    });
    fit(); mark();
    box.append(inp);
  }
  tlRenderCaps();
}
$('ed-reset').onclick = () => { ED.overrides = {}; renderWords(); drawOverlay(); };
$('ed-tr-btn').onclick = async () => {
  if (!ED.clip) return;
  const lang = $('ed-tr-lang').value;
  const langName = $('ed-tr-lang').selectedOptions[0].textContent;
  const b = $('ed-tr-btn');
  b.disabled = true;
  b.textContent = 'Menerjemahkan…';
  try {
    const body = { target_lang: lang, translate_title: true };
    if (edIsCompiled()) body.segments = ED.segments;
    else { body.start_s = ED.start_s; body.end_s = ED.end_s; }
    const r = await api(`/clips/${ED.clip.id}/translate`, { method: 'POST', body });
    const ov = r.overrides || {};
    for (const [k, v] of Object.entries(ov)) ED.overrides[k] = v;
    if (r.hook_title) $('ed-title').value = r.hook_title;
    renderWords();
    drawOverlay();
    toast(`Subtitle diterjemahkan ke ${langName}. Cek teks lalu klik Simpan & render.`);
  } catch (e) {
    toast(e.message, true);
  }
  b.disabled = false;
  b.textContent = 'Terjemahkan AI';
};

function presetButton(st, on, onPick) {
  let sample;
  if (isEditorialStyle(st)) {
    const w1 = el('span', {
      style: `font-family:"Poppins SemiBold",sans-serif;font-size:13px;font-weight:600;color:${st.color};text-shadow:0 1px 4px rgba(0,0,0,0.85)`,
    }, st.uppercase ? 'KATA ' : 'kata ');
    const w2 = el('span', {
      style: `font-family:"Playfair Display",Georgia,serif;font-style:italic;font-size:22px;font-weight:500;color:${st.highlight_color};text-shadow:0 0 8px ${st.highlight_color}bb,0 0 14px ${st.highlight_color}55`,
    }, st.uppercase ? 'AKTIF' : 'aktif');
    sample = el('span', { style: 'line-height:1' }, w1, w2);
  } else {
    sample = el('span', {}, st.uppercase ? 'KATA ' : 'Kata ', el('span', { style: `color:${st.highlight_color}` }, st.uppercase ? 'AKTIF' : 'aktif'));
    Object.assign(sample.style, { fontFamily: `"${st.font_family}"`, fontSize: '17px', color: st.color });
    if (st.box) Object.assign(sample.style, { background: st.outline_color, padding: '2px 6px' });
    else { sample.style.webkitTextStroke = `3px ${st.outline_color}`; sample.style.paintOrder = 'stroke fill'; }
  }
  return el('button', { class: on ? 'on' : '', role: 'radio', 'aria-checked': String(on), onclick: onPick },
    sample, el('span', { class: 'nm' }, st.name));
}

function renderCreatePresets() {
  const box = $('create-presets');
  box.innerHTML = '';
  for (const st of STYLES.filter((x) => x.id !== '__draft')) {
    box.append(presetButton(st, st.id === createStyleId, () => { createStyleId = st.id; renderCreatePresets(); }));
  }
}

function renderPresets() {
  const box = $('ed-presets');
  box.innerHTML = '';
  for (const st of STYLES.filter((x) => x.id !== '__draft')) {
    const b = presetButton(st, st.id === ED.styleId, () => { ED.styleId = st.id; renderPresets(); fillCustomForm(st); drawOverlay(); });
    if (!st.builtin) {
      b.append(el('span', {
        class: 'del', title: 'Hapus preset', role: 'button',
        onclick: async (ev) => {
          ev.stopPropagation();
          if (!confirm(`Hapus preset "${st.name}"?`)) return;
          try { await api(`/caption-styles/${st.id}`, { method: 'DELETE' }); await loadStyles(); if (ED.styleId === st.id) ED.styleId = STYLES[0].id; renderPresets(); drawOverlay(); } catch (e) { toast(e.message, true); }
        },
      }, '×'));
    }
    box.append(b);
  }
}

function fillCustomForm(st) {
  if (!st) return;
  const f = $('cs-font');
  f.innerHTML = '';
  FONTS.forEach((n) => f.append(el('option', { value: n, selected: n === st.font_family }, n)));
  $('cs-size').value = st.font_size;
  $('cs-color').value = st.color.toLowerCase();
  $('cs-hi').value = st.highlight_color.toLowerCase();
  $('cs-outline').value = st.outline_color.toLowerCase();
  $('cs-opx').value = st.outline_px;
  $('cs-wpl').value = st.words_per_line;
  $('cs-pos').value = Math.round(st.position_y * 100);
  $('cs-upper').checked = !!st.uppercase;
  $('cs-box').checked = !!st.box;
  $('cs-name').value = '';
}

function customFromForm() {
  return {
    font_family: $('cs-font').value, font_size: Number($('cs-size').value),
    color: $('cs-color').value.toUpperCase(), highlight_color: $('cs-hi').value.toUpperCase(),
    outline_color: $('cs-outline').value.toUpperCase(), outline_px: Number($('cs-opx').value),
    words_per_line: Number($('cs-wpl').value), position_y: Number($('cs-pos').value) / 100,
    uppercase: $('cs-upper').checked ? 1 : 0, box: $('cs-box').checked ? 1 : 0, bold: 0,
  };
}
// edit form = preview langsung (sementara, belum disimpan)
['cs-font', 'cs-size', 'cs-color', 'cs-hi', 'cs-outline', 'cs-opx', 'cs-wpl', 'cs-pos', 'cs-upper', 'cs-box'].forEach((id) =>
  $(id).addEventListener('input', () => {
    const tmp = { ...edStyle(), ...customFromForm(), id: '__draft', name: 'draft' };
    ensureFont(tmp.font_family);
    STYLES = STYLES.filter((x) => x.id !== '__draft').concat(tmp);
    ED.prevStyle = ED.styleId === '__draft' ? ED.prevStyle : ED.styleId;
    ED.styleId = '__draft';
    drawOverlay();
  }));
$('cs-save').onclick = async () => {
  const name = $('cs-name').value.trim();
  if (!name) return toast('Isi nama preset dulu.', true);
  try {
    const st = await api('/caption-styles', { method: 'POST', body: { name, ...customFromForm() } });
    await loadStyles();
    ED.styleId = st.id;
    renderPresets();
    drawOverlay();
    toast(`Preset "${name}" disimpan.`);
  } catch (e) { toast(e.message, true); }
};

$('ed-regen').onclick = async () => {
  const b = $('ed-regen');
  b.disabled = true; b.textContent = 'Membuat…';
  try {
    const r = await api(`/clips/${ED.clip.id}/regenerate-title`, { method: 'POST', body: {} });
    const box = $('ed-titles');
    box.innerHTML = '';
    r.titles.forEach((t) => box.append(el('button', { class: 'sm', onclick: () => { $('ed-title').value = t; drawOverlay(); } }, t)));
  } catch (e) { toast(e.message, true); }
  b.disabled = false; b.textContent = 'Buat ulang dengan AI';
};

let frameRevision = 0;

function closeRenderedFrame() {
  frameRevision++;
  const img = $('ed-frame');
  if (img.getAttribute('src')) URL.revokeObjectURL(img.src);
  img.removeAttribute('src');
  $('ed-frame-result').classList.add('hidden');
  $('ed-close-frame').classList.add('hidden');
}
$('ed-close-frame').onclick = closeRenderedFrame;
$('ed-show-safe-area').addEventListener('change', (event) => {
  $('ed-safe-area').classList.toggle('hidden', !event.target.checked);
});
$('view-editor').addEventListener('input', closeRenderedFrame);

$('ed-check-frame').onclick = async () => {
  if (!ED.clip || ED.styleId === '__draft') return toast('Pilih preset caption yang tersimpan.', true);
  closeRenderedFrame();
  const revision = frameRevision;
  const button = $('ed-check-frame');
  const draft = edPayload();
  button.disabled = true;
  try {
    const result = await fetch(B.url + `/clips/${ED.clip.id}/preview`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Klipku-Token': B.token },
      body: JSON.stringify({ ...draft, timestamp: edRel() }),
    });
    if (!result.ok) throw new Error((await result.json()).detail);
    const image = await result.blob();
    if (revision !== frameRevision) return;
    $('ed-frame').src = URL.createObjectURL(image);
    $('ed-frame-msg').textContent = result.headers.get('X-Klipku-Provisional') === 'true'
      ? 'Framing sementara. Analisis wajah belum tersedia untuk potongan ini.'
      : 'Frame FFmpeg dengan caption dan watermark.';
    $('ed-frame-result').classList.remove('hidden');
    $('ed-close-frame').classList.remove('hidden');
  } catch (err) {
    if (revision === frameRevision) toast(err.message, true);
  } finally {
    button.disabled = false;
  }
};

function edPayload() {
  if (gcIsManual()) gcEnsureBoxes();
  return {
    hook_title: $('ed-title').value, title_overlay: $('ed-title-ov').checked, subtitle_on: $('ed-subs').checked,
    caption_style_id: ED.styleId, caption_overrides: ED.overrides,
    format: ED.format, face_tracking: $('ed-face').checked, object_tracking: $('ed-object').checked,
    gaming_split: gcSplit(), gaming_crop: ED.gamingCrop,
    hook_clip_on: $('ed-hook-clip').checked, peak_s: ED.peak, format_options: ED.formatOptions,
    start_s: ED.start_s, end_s: ED.end_s,
    segments: edIsCompiled() ? ED.segments : [],
  };
}

async function edSave(render) {
  if (ED.styleId === '__draft') return toast('Simpan preset baru dulu, atau pilih salah satu preset.', true);
  const payload = edPayload();
  try {
    await api(`/clips/${ED.clip.id}`, { method: 'PATCH', body: payload });
    if (render) {
      await api(`/clips/${ED.clip.id}/render`, { method: 'POST' });
      toast(`Klip #${ED.clip.rank} masuk antrian render.`);
      pollActive();
      openSession(ED.clip.session_id);
    } else if (render === false) toast('Tersimpan.');
    return true;
  } catch (e) { toast(e.message, true); }
}
$('ed-save').onclick = () => edSave(false);
$('ed-render').onclick = () => edSave(true);
$('ed-back').onclick = () => openSession(ED.clip.session_id);

// ---------- Pengaturan: transkrip offline ----------

let modelTimer = null;
function fillTranscribe(st) {
  $('tr-mode').value = st.transcribe_mode || 'online';
  const sel = $('tr-model');
  sel.innerHTML = '';
  Object.entries(st.whisper).forEach(([k, m]) => sel.append(el('option', { value: k, selected: k === st.whisper_model }, m.label)));
  renderModels(st.whisper);
}

function renderModels(ws) {
  const box = $('tr-models');
  box.innerHTML = '';
  let busy = false;
  for (const [k, m] of Object.entries(ws)) {
    let right;
    if (m.installed) {
      right = el('span', { class: 'row' }, el('span', { class: 'ok' }, 'terpasang'),
        el('button', { class: 'ghost sm', onclick: async () => {
          if (!confirm(`Hapus model ${m.label}?`)) return;
          renderModels(await api(`/models/whisper/${k}`, { method: 'DELETE' }));
        } }, 'Hapus'));
    } else if (m.downloading) {
      busy = true;
      const bar = el('span', { class: 'meter' }, el('span', { style: `width:${m.pct}%` }));
      right = el('span', { class: 'row' }, bar, el('span', { class: 'hint' }, `${m.pct}%`));
    } else {
      right = el('span', { class: 'row' }, m.error ? el('span', { class: 'bad hint' }, m.error) : null,
        el('button', { class: 'ghost sm', onclick: async () => {
          renderModels(await api(`/models/whisper/${k}/download`, { method: 'POST' }));
        } }, 'Unduh'));
    }
    box.append(el('div', { class: 'model' }, el('span', { class: 'nm' }, m.label), right));
  }
  clearTimeout(modelTimer);
  if (busy) modelTimer = setTimeout(async () => renderModels(await api('/models/whisper')), 1500);
}

$('tr-mode').addEventListener('change', async () => {
  const mode = $('tr-mode').value;
  const st = await api('/settings', { method: 'PUT', body: { transcribe_mode: mode } });
  const m = st.settings.whisper[st.settings.whisper_model];
  toast(mode === 'offline' && !m.installed ? 'Mode offline aktif. Unduh modelnya dulu sebelum Run pipeline.' : 'Mode transkrip disimpan.');
  refreshRunNote();
});
$('tr-model').addEventListener('change', async () => {
  await api('/settings', { method: 'PUT', body: { whisper_model: $('tr-model').value } });
  toast('Model offline dipilih.');
  refreshRunNote();
});

// ---------- Pengaturan: watermark ----------

function fillWatermark(st) {
  const w = st.watermark || {};
  $('wm-mode').value = w.mode || 'off';
  $('wm-pos').value = w.position || 'tr';
  $('wm-text').value = w.text || '';
  $('wm-op').value = Math.round((w.opacity ?? 0.85) * 100);
  $('wm-size').value = Math.round((w.size ?? 0.18) * 100);
  const img = $('wm-preview');
  img.classList.toggle('hidden', !st.watermark_image);
  if (st.watermark_image) img.src = media('/settings/watermark-image') + `&v=${Date.now()}`;
  wmUi();
}
function wmUi() {
  const mode = $('wm-mode').value;
  document.querySelectorAll('.wm-text').forEach((e) => e.classList.toggle('hidden', mode !== 'text'));
  document.querySelectorAll('.wm-img').forEach((e) => e.classList.toggle('hidden', mode !== 'image'));
  $('wm-op-val').textContent = `${$('wm-op').value}%`;
  $('wm-size-val').textContent = `${$('wm-size').value}% lebar video`;
}
['wm-mode', 'wm-op', 'wm-size'].forEach((id) => $(id).addEventListener('input', wmUi));
$('wm-pick').onclick = async () => {
  const p = await K.pickImage();
  if (!p) return;
  try {
    if (isWeb) await uploadFile('logo', p);
    else await api('/settings/watermark-image', { method: 'PUT', body: { path: p } });
    const img = $('wm-preview');
    img.src = media('/settings/watermark-image') + `&v=${Date.now()}`;
    img.classList.remove('hidden');
    toast('Logo disimpan.');
  } catch (e) { toast(e.message, true); }
};
$('wm-save').onclick = async () => {
  const mode = $('wm-mode').value;
  if (mode === 'text' && !$('wm-text').value.trim()) return toast('Isi teks watermark dulu.', true);
  if (mode === 'image' && $('wm-preview').classList.contains('hidden')) return toast('Pilih gambar logo dulu.', true);
  try {
    await api('/settings', { method: 'PUT', body: { watermark: {
      mode, text: $('wm-text').value.trim(), position: $('wm-pos').value,
      opacity: Number($('wm-op').value) / 100, size: Number($('wm-size').value) / 100,
    } } });
    toast(mode === 'off' ? 'Watermark dimatikan.' : 'Watermark disimpan.');
  } catch (e) { toast(e.message, true); }
};

// ---------- Pengaturan: Cookies YouTube ----------

function renderCookiesFileStatus(cf) {
  const info = cf || { exists: false, entries: 0, yt_entries: 0 };
  const st = $('ck-file-st');
  const del = $('ck-del');
  if (info.exists) {
    st.textContent = info.yt_entries
      ? `Tersimpan (${info.yt_entries} cookies YouTube/Google)`
      : `Tersimpan (${info.entries} baris · belum ada youtube.com)`;
    st.className = info.yt_entries ? 'ok' : 'warn';
    del.classList.remove('hidden');
  } else {
    st.textContent = 'Belum ada file';
    st.className = 'hint';
    del.classList.add('hidden');
  }
}

function ckUi() {
  const mode = $('ck-mode').value;
  document.querySelectorAll('.ck-file').forEach((e) => e.classList.toggle('hidden', mode !== 'file'));
  document.querySelectorAll('.ck-browser').forEach((e) => e.classList.toggle('hidden', mode !== 'browser'));
}

function fillCookies(st) {
  $('ck-mode').value = st.cookies_mode || 'off';
  $('ck-browser').value = st.cookies_browser || 'firefox';
  renderCookiesFileStatus(st.cookies_file);
  $('ck-test-st').textContent = '';
  $('ck-test-st').className = 'hint';
  ckUi();
}

$('ck-mode').addEventListener('change', async () => {
  ckUi();
  const mode = $('ck-mode').value;
  try {
    await api('/settings', { method: 'PUT', body: { cookies_mode: mode } });
    $('ck-test-st').textContent = '';
    toast(mode === 'off' ? 'Cookies YouTube dimatikan.' : 'Mode Cookies YouTube disimpan.');
  } catch (e) { toast(e.message, true); }
});

$('ck-browser').addEventListener('change', async () => {
  try {
    await api('/settings', { method: 'PUT', body: { cookies_browser: $('ck-browser').value } });
    $('ck-test-st').textContent = '';
    toast(`Browser cookies diatur ke ${$('ck-browser').selectedOptions[0].textContent}.`);
  } catch (e) { toast(e.message, true); }
});

$('ck-pick').onclick = () => {
  $('ck-file-inp').value = '';
  $('ck-file-inp').click();
};

$('ck-file-inp').addEventListener('change', async (ev) => {
  const f = ev.target.files && ev.target.files[0];
  if (!f) return;
  try {
    const content = await f.text();
    const r = await api('/settings/cookies', { method: 'PUT', body: { content } });
    $('ck-mode').value = 'file';
    ckUi();
    renderCookiesFileStatus(r.cookies_file);
    $('ck-test-st').textContent = r.message || 'Tersimpan.';
    $('ck-test-st').className = r.yt_entries > 0 ? 'ok' : 'warn';
    toast(r.yt_entries > 0 ? 'cookies.txt berhasil disimpan.' : (r.message || 'cookies.txt disimpan.'), r.yt_entries === 0);
  } catch (e) {
    toast(e.message, true);
  }
});

$('ck-del').onclick = async () => {
  if (!confirm('Hapus file cookies.txt yang tersimpan?')) return;
  try {
    const r = await api('/settings/cookies', { method: 'DELETE' });
    $('ck-mode').value = 'off';
    ckUi();
    renderCookiesFileStatus(r.cookies_file);
    $('ck-test-st').textContent = '';
    toast('File cookies.txt dihapus.');
  } catch (e) { toast(e.message, true); }
};

$('ck-test').onclick = async () => {
  const b = $('ck-test');
  const st = $('ck-test-st');
  b.disabled = true;
  st.textContent = 'Mengecek…';
  st.className = 'hint';
  try {
    const r = await api('/settings/test-cookies', { method: 'POST' });
    st.textContent = r.message || (r.ok ? 'OK' : 'Gagal');
    st.className = r.ok ? 'ok' : 'bad';
  } catch (e) {
    st.textContent = e.message;
    st.className = 'bad';
  }
  b.disabled = false;
};

// ---------- Pengaturan: yt-dlp ----------

async function loadYtdlp() {
  $('yt-ver').textContent = 'Mengecek versi…';
  try {
    const r = await api('/engine/ytdlp');
    $('yt-ver').textContent = r.latest
      ? (r.active === r.latest ? `Versi ${r.active} (terbaru)` : `Versi ${r.active}, terbaru ${r.latest}`)
      : `Versi ${r.active} (tidak bisa cek versi terbaru)`;
  } catch { $('yt-ver').textContent = 'Versi tidak diketahui'; }
}
$('yt-update').onclick = async () => {
  const b = $('yt-update');
  b.disabled = true; b.textContent = 'Mengupdate…';
  try {
    const r = await api('/engine/update-ytdlp', { method: 'POST' });
    if (!r.updated) toast(`yt-dlp sudah versi terbaru (${r.latest}).`);
    else if (confirm(`yt-dlp ${r.latest} terpasang. Buka ulang Klipku sekarang supaya dipakai?`)) K.relaunch();
    else toast('Update berlaku setelah Klipku dibuka ulang.');
  } catch (e) { toast(e.message, true); }
  b.disabled = false; b.textContent = 'Update yt-dlp';
  loadYtdlp();
};

// ---------- Pengaturan: auto-update Klipku & Notifikasi Changelog ----------

const APP_UP = { info: null, dl: null, timer: null, autoShown: false, pendingModal: false };

function fmtSize(bytes) {
  if (!bytes) return '0 KB';
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function fmtReleaseDate(iso) {
  if (!iso) return '';
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleDateString('id-ID', { day: 'numeric', month: 'short', year: 'numeric' });
  } catch { return ''; }
}

function appendInlineMd(parent, text) {
  // Parser inline aman tanpa innerHTML: dukung **tebal** dan `kode`
  const re = /(\*\*[^*]+\*\*|`[^`]+`)/g;
  let last = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) parent.append(document.createTextNode(text.slice(last, m.index)));
    const tok = m[0];
    if (tok.startsWith('**') && tok.endsWith('**')) {
      parent.append(el('b', {}, tok.slice(2, -2)));
    } else if (tok.startsWith('`') && tok.endsWith('`')) {
      parent.append(el('code', { class: 'rn-code' }, tok.slice(1, -1)));
    }
    last = m.index + tok.length;
  }
  if (last < text.length) parent.append(document.createTextNode(text.slice(last)));
}

function renderReleaseNotes(md, container) {
  if (!container) return;
  container.innerHTML = '';
  const raw = String(md || '').trim();
  if (!raw) {
    container.append(el('p', { class: 'rn-p hint' }, 'Pembaruan fitur dan perbaikan stabilitas terbaru dari Klipku.'));
    return;
  }
  const lines = raw.replace(/\r\n/g, '\n').split('\n');
  let ul = null;
  const closeList = () => { ul = null; };
  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) { closeList(); continue; }
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(line)) {
      closeList();
      container.append(el('hr', { class: 'rn-hr' }));
      continue;
    }
    const hMatch = line.match(/^#{1,4}\s+(.+)$/);
    if (hMatch) {
      closeList();
      const h = el('h4', { class: 'rn-h' });
      appendInlineMd(h, hMatch[1].trim());
      container.append(h);
      continue;
    }
    const liMatch = line.match(/^[-*•]\s+(.+)$/);
    if (liMatch) {
      if (!ul) {
        ul = el('ul', { class: 'rn-ul' });
        container.append(ul);
      }
      const li = el('li');
      appendInlineMd(li, liMatch[1].trim());
      ul.append(li);
      continue;
    }
    closeList();
    const p = el('p', { class: 'rn-p' });
    appendInlineMd(p, line);
    container.append(p);
  }
}

function openUpdateModal() {
  if (!APP_UP.info) return;
  APP_UP.pendingModal = false;
  renderAppUpdate();
  $('update-modal').classList.remove('hidden');
}

function closeUpdateModal(dismissVersion = false) {
  $('update-modal').classList.add('hidden');
  if (dismissVersion && APP_UP.info && APP_UP.info.latest) {
    try { localStorage.setItem('klipku_dismissed_update', APP_UP.info.latest); } catch { /* abaikan */ }
  }
}

function renderAppUpdate() {
  const info = APP_UP.info;
  const dl = APP_UP.dl || { state: 'idle' };
  const st = $('app-ver-status');
  const dlBtn = $('app-download-update');
  const instBtn = $('app-install-update');
  const showNotesBtn = $('app-show-notes');
  const inlineNotes = $('app-notes-box');
  const box = $('app-up-box');
  const txt = $('app-up-text');
  const pct = $('app-up-pct');
  const bar = $('app-up-bar');
  const cancelBtn = $('app-up-cancel');
  const sideBtn = $('side-update');
  const sideLbl = $('side-update-lbl');

  const hasUp = Boolean(info && info.has_update && info.latest);
  const busy = dl.state === 'downloading' || dl.state === 'verifying';
  const isPatch = (dl.mode || (info && info.update_mode)) === 'patch';
  const ready = dl.state === 'ready' && (dl.mode === 'patch' || Boolean(dl.installer_path));

  if (hasUp || busy || ready) {
    sideBtn.classList.remove('hidden');
    if (dl.state === 'downloading') sideLbl.textContent = `Mengunduh ${Math.floor(dl.pct || 0)}%`;
    else if (dl.state === 'verifying') sideLbl.textContent = 'Memverifikasi…';
    else if (ready) sideLbl.textContent = dl.mode === 'patch' ? `Restart v${dl.version || info.latest}` : `Pasang v${dl.version || info.latest}`;
    else sideLbl.textContent = `Update v${info.latest}`;
  } else {
    sideBtn.classList.add('hidden');
  }

  if (info) {
    st.dataset.checked = '1';
    if (hasUp) {
      const sz = info.asset_size ? ` · ${fmtSize(info.asset_size)}` : '';
      const modeTag = info.update_mode === 'patch' ? ' · update cepat tanpa installer' : '';
      st.textContent = `Tersedia v${info.latest} (terpasang v${info.current}${sz}${modeTag})`;
      st.className = 'ok';
    } else if (!info.latest) {
      st.textContent = `Versi ${info.current} · ${info.message || 'Belum ada rilis di GitHub'}`;
      st.className = 'hint';
    } else {
      st.textContent = `Versi ${info.current} (sudah terbaru)`;
      st.className = 'ok';
    }
  }

  if (showNotesBtn) {
    const canShowNotes = Boolean(info && (info.notes || hasUp));
    showNotesBtn.classList.toggle('hidden', !canShowNotes);
    showNotesBtn.textContent = hasUp ? 'Apa yang baru?' : 'Catatan versi ini';
  }
  if (inlineNotes) {
    const showInline = Boolean(info && hasUp && info.notes);
    inlineNotes.classList.toggle('hidden', !showInline);
    if (showInline && inlineNotes.dataset.ver !== info.latest) {
      inlineNotes.dataset.ver = info.latest;
      renderReleaseNotes(info.notes, inlineNotes);
    }
  }

  dlBtn.classList.toggle('hidden', !hasUp || busy || ready);
  if (hasUp) {
    dlBtn.textContent = info.can_download
      ? (info.update_mode === 'patch' ? 'Update cepat' : 'Update sekarang')
      : 'Buka rilis ↗';
  }
  instBtn.classList.toggle('hidden', !ready);
  if (ready) instBtn.textContent = dl.mode === 'patch' ? 'Restart sekarang' : 'Pasang & restart';
  $('app-check-update').disabled = busy;

  const showBox = busy || ready || dl.state === 'error';
  let statusMsg = '';
  let statusCls = 'hint';
  let pctStr = '';
  let barW = '0%';
  if (dl.state === 'downloading') {
    const prog = dl.total ? `${fmtSize(dl.bytes || 0)} / ${fmtSize(dl.total)}` : fmtSize(dl.bytes || 0);
    statusMsg = `${isPatch ? 'Mengunduh update cepat' : 'Mengunduh Klipku'} v${dl.version} · ${prog}`;
    pctStr = `${Math.floor(dl.pct || 0)}%`;
    barW = `${dl.pct || 0}%`;
  } else if (dl.state === 'verifying') {
    statusMsg = `Memverifikasi checksum SHA256 v${dl.version}…`;
    pctStr = '99%';
    barW = '99%';
  } else if (ready) {
    statusMsg = dl.mode === 'patch'
      ? `Update cepat v${dl.version} terpasang (terverifikasi SHA256). Klik Restart sekarang untuk memakai versi baru.`
      : `Klipku v${dl.version} siap dipasang (terverifikasi SHA256).`;
    statusCls = 'ok hint';
    pctStr = '100%';
    barW = '100%';
  } else if (dl.state === 'error') {
    statusMsg = dl.error || 'Unduhan pembaruan gagal.';
    statusCls = 'bad hint';
  }

  box.classList.toggle('hidden', !showBox);
  cancelBtn.classList.toggle('hidden', dl.state !== 'downloading');
  if (showBox) {
    txt.textContent = statusMsg;
    txt.className = statusCls;
    pct.textContent = pctStr;
    bar.style.width = barW;
  }

  // Sinkronkan Modal Notifikasi Update (#update-modal)
  if (info && $('update-modal')) {
    const verLabel = hasUp ? `v${info.current} → v${info.latest}` : `v${info.current} · Terbaru`;
    $('um-badge').textContent = verLabel;
    $('um-date').textContent = fmtReleaseDate(info.published_at);
    $('um-title').textContent = hasUp
      ? (info.name && info.name !== `v${info.latest}` ? info.name : `Pembaruan Klipku v${info.latest}`)
      : (info.name || `Catatan Rilis Klipku v${info.current}`);
    const metaParts = [];
    if (hasUp) {
      metaParts.push(info.update_mode === 'patch' ? 'Update cepat (tanpa installer)' : 'Installer penuh');
      if (info.asset_size) metaParts.push(fmtSize(info.asset_size));
      metaParts.push('Terverifikasi SHA256');
    } else {
      metaParts.push('Kamu sudah memakai versi terbaru Klipku.');
    }
    $('um-meta').textContent = metaParts.join(' · ');

    const notesEl = $('um-notes');
    const notesKey = `${info.latest || info.current}:${(info.notes || '').length}`;
    if (notesEl.dataset.key !== notesKey) {
      notesEl.dataset.key = notesKey;
      renderReleaseNotes(info.notes, notesEl);
    }

    const umBox = $('um-prog-box');
    umBox.classList.toggle('hidden', !showBox);
    $('um-prog-cancel').classList.toggle('hidden', dl.state !== 'downloading');
    if (showBox) {
      $('um-prog-text').textContent = statusMsg;
      $('um-prog-text').className = statusCls;
      $('um-prog-pct').textContent = pctStr;
      $('um-prog-bar').style.width = barW;
    }

    const actBtn = $('um-action');
    const laterBtn = $('um-later');
    if (ready) {
      actBtn.classList.remove('hidden');
      actBtn.disabled = false;
      actBtn.textContent = dl.mode === 'patch' ? 'Restart sekarang' : 'Pasang & restart';
      laterBtn.textContent = 'Nanti aja';
    } else if (busy) {
      actBtn.classList.remove('hidden');
      actBtn.disabled = true;
      actBtn.textContent = dl.state === 'verifying' ? 'Memverifikasi…' : `Mengunduh ${Math.floor(dl.pct || 0)}%`;
      laterBtn.textContent = 'Tutup (lanjut di latar)';
    } else if (hasUp) {
      actBtn.classList.remove('hidden');
      actBtn.disabled = false;
      actBtn.textContent = info.can_download
        ? (info.update_mode === 'patch' ? 'Update cepat sekarang' : 'Update sekarang')
        : 'Buka rilis ↗';
      laterBtn.textContent = 'Nanti aja';
    } else {
      actBtn.classList.add('hidden');
      laterBtn.textContent = 'Tutup';
    }
  }
}

async function pollAppUpdate() {
  clearTimeout(APP_UP.timer);
  try {
    APP_UP.dl = await api('/engine/app-update/status');
    renderAppUpdate();
    if (APP_UP.dl.state === 'downloading' || APP_UP.dl.state === 'verifying') {
      APP_UP.timer = setTimeout(pollAppUpdate, 400);
    } else if (APP_UP.dl.state === 'ready') {
      toast(APP_UP.dl.mode === 'patch'
        ? `Update cepat v${APP_UP.dl.version} siap! Klik "Restart sekarang" (tanpa installer).`
        : `Klipku v${APP_UP.dl.version} selesai diunduh! Klik "Pasang & restart" untuk memperbarui.`);
    } else if (APP_UP.dl.state === 'error') {
      toast(APP_UP.dl.error || 'Unduh update gagal.', true);
    }
  } catch { /* abaikan error sementara */ }
}

async function checkAppUpdate(silent = false) {
  const b = $('app-check-update');
  const st = $('app-ver-status');
  if (!silent) {
    b.disabled = true;
    b.textContent = 'Mengecek…';
    st.textContent = 'Menghubungi GitHub…';
    st.className = 'hint';
  }
  try {
    const r = await api('/engine/app-update');
    APP_UP.info = r;
    if (r.download) APP_UP.dl = r.download;
    renderAppUpdate();
    if (APP_UP.dl && (APP_UP.dl.state === 'downloading' || APP_UP.dl.state === 'verifying')) pollAppUpdate();

    if (r.has_update && r.latest) {
      if (!silent) {
        openUpdateModal();
      } else if (!APP_UP.autoShown) {
        let dismissed = null;
        try { dismissed = localStorage.getItem('klipku_dismissed_update'); } catch { dismissed = null; }
        if (dismissed !== r.latest) {
          APP_UP.autoShown = true;
          if ($('welcome-modal').classList.contains('hidden')) openUpdateModal();
          else APP_UP.pendingModal = true;
        }
      }
    } else if (!silent) {
      if (!r.latest) toast(`Klipku v${r.current}. ${r.message || ''}`);
      else toast(`Klipku sudah versi terbaru (v${r.current}).`);
    }
  } catch (e) {
    if (!silent) {
      st.textContent = `Versi ${APP_VERSION || '?'} · gagal cek update`;
      st.className = 'bad hint';
      toast(e.message, true);
    }
  }
  if (!silent) {
    b.disabled = false;
    b.textContent = 'Cek versi terbaru';
  }
}

async function startAppUpdateDownload() {
  if (!APP_UP.info) return;
  if (!APP_UP.info.can_download) {
    if (APP_UP.info.url && K) K.openExternal(APP_UP.info.url);
    return;
  }
  try {
    APP_UP.dl = await api('/engine/app-update/download', { method: 'POST' });
    renderAppUpdate();
    pollAppUpdate();
  } catch (e) { toast(e.message, true); }
}

async function cancelAppUpdateDownload() {
  try {
    APP_UP.dl = await api('/engine/app-update/cancel', { method: 'POST' });
    clearTimeout(APP_UP.timer);
    renderAppUpdate();
    toast('Unduhan update dibatalkan.');
  } catch (e) { toast(e.message, true); }
}

async function applyAppUpdateInstall() {
  const dl = APP_UP.dl;
  if (!dl || !K) return;
  if (ACTIVE_ID && !confirm('Sedang ada proses video berjalan. Tutup Klipku dan pasang update sekarang?')) return;
  try {
    if (dl.mode === 'patch') {
      toast(`Membuka ulang Klipku dengan v${dl.version}…`);
      await K.relaunch();
      return;
    }
    if (!dl.installer_path || !K.installUpdate) return;
    toast('Menutup Klipku dan menjalankan installer pembaruan…');
    await K.installUpdate(dl.installer_path);
  } catch (e) { toast(e.message, true); }
}

$('app-check-update').onclick = () => checkAppUpdate(false);
$('app-show-notes').onclick = () => openUpdateModal();
$('app-download-update').onclick = startAppUpdateDownload;
$('app-up-cancel').onclick = cancelAppUpdateDownload;
$('app-install-update').onclick = applyAppUpdateInstall;

$('um-close').onclick = () => closeUpdateModal(false);
$('um-later').onclick = () => {
  const busy = APP_UP.dl && (APP_UP.dl.state === 'downloading' || APP_UP.dl.state === 'verifying');
  closeUpdateModal(!busy && Boolean(APP_UP.info && APP_UP.info.has_update));
};
$('um-github').onclick = () => {
  if (APP_UP.info && APP_UP.info.url && K) K.openExternal(APP_UP.info.url);
};
$('um-prog-cancel').onclick = cancelAppUpdateDownload;
$('um-action').onclick = () => {
  const dl = APP_UP.dl || { state: 'idle' };
  const ready = dl.state === 'ready' && (dl.mode === 'patch' || Boolean(dl.installer_path));
  if (ready) applyAppUpdateInstall();
  else startAppUpdateDownload();
};
$('update-modal').addEventListener('click', (ev) => {
  if (ev.target === $('update-modal')) closeUpdateModal(false);
});

// ---------- v2.0: 3 Tema (Obsidian Dark · Liquid Glass · Studio Light) & Tab Studio ----------

function applyTheme(theme, persist = false) {
  const valid = ['dark', 'glass', 'light'].includes(theme) ? theme : 'dark';
  document.documentElement.dataset.theme = valid;
  try { localStorage.setItem('klipku_theme', valid); } catch { /* abaikan */ }
  document.querySelectorAll('#theme-switcher button, #theme-cards button').forEach((b) => {
    const on = b.dataset.theme === valid;
    b.classList.toggle('on', on);
    if (b.getAttribute('role') === 'radio') b.setAttribute('aria-checked', String(on));
  });
  if (persist && B) {
    api('/settings', { method: 'PUT', body: { theme: valid } }).catch(() => {});
  }
}

(() => {
  let saved = 'dark';
  try { saved = localStorage.getItem('klipku_theme') || 'dark'; } catch { saved = 'dark'; }
  applyTheme(saved, false);
})();

document.querySelectorAll('#theme-switcher button, #theme-cards button').forEach((btn) => {
  btn.addEventListener('click', () => {
    const t = btn.dataset.theme;
    applyTheme(t, true);
    const lbl = { dark: 'Obsidian Dark', glass: 'Liquid Glass', light: 'Studio Light' }[t] || t;
    toast(`Tema diganti ke ${lbl}.`);
  });
});

function setEditorTab(tab) {
  document.querySelectorAll('#ed-tabs .tab-btn').forEach((b) => {
    const on = b.dataset.edtab === tab;
    b.classList.toggle('on', on);
    b.setAttribute('aria-selected', String(on));
  });
  document.querySelectorAll('[data-edpane]').forEach((p) => {
    p.classList.toggle('on', p.dataset.edpane === tab);
  });
  if (tab === 'framing' && ED.clip) {
    gcRenderBoxes();
    drawOverlay();
  }
}
document.querySelectorAll('#ed-tabs .tab-btn').forEach((b) => {
  b.addEventListener('click', () => setEditorTab(b.dataset.edtab));
});

function setSettingsTab(tab) {
  document.querySelectorAll('#st-tabs .tab-btn').forEach((b) => {
    const on = b.dataset.sttab === tab;
    b.classList.toggle('on', on);
    b.setAttribute('aria-selected', String(on));
  });
  document.querySelectorAll('[data-stpane]').forEach((p) => {
    p.classList.toggle('on', p.dataset.stpane === tab);
  });
}
document.querySelectorAll('#st-tabs .tab-btn').forEach((b) => {
  b.addEventListener('click', () => setSettingsTab(b.dataset.sttab));
});

$('side-update').onclick = () => {
  if (APP_UP.info && (APP_UP.info.has_update || (APP_UP.dl && APP_UP.dl.state !== 'idle'))) {
    openUpdateModal();
    return;
  }
  show('settings');
  setSettingsTab('engine');
  setTimeout(() => {
    const p = $('panel-engine');
    if (p) p.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }, 120);
};

// ---------- Layar awal & Dukung Kreator (YouTube + Saweria) ----------

const WL = { gate: false, unlocked: false, timer: null };

function openSupportModal(gateMode = false) {
  WL.gate = gateMode;
  WL.unlocked = !gateMode;
  clearInterval(WL.timer);
  $('wl-yt-handle').textContent = CREATOR.youtubeHandle;
  $('wl-title').textContent = gateMode ? 'Selamat datang di Klipku' : 'Dukung Kreator Klipku';
  $('wl-desc').innerHTML = gateMode
    ? 'Aplikasi ini <b>100% gratis</b> untuk publik. Sebelum mulai bikin klip, yuk dukung pengembangannya dengan subscribe YouTube atau traktir seikhlasnya lewat Saweria.'
    : 'Terima kasih sudah memakai <b>Klipku</b>! Dukunganmu lewat subscribe YouTube atau gift Saweria seikhlasnya bikin app ini terus mendapat update fitur baru.';

  const enter = $('wl-enter');
  const skip = $('wl-skip');
  if (gateMode) {
    enter.disabled = true;
    enter.textContent = 'Klik YouTube atau Saweria dulu';
    skip.classList.remove('hidden');
    skip.disabled = true;
    let sec = 5;
    skip.textContent = `Sudah subscribe? Lanjut dalam ${sec}d…`;
    WL.timer = setInterval(() => {
      sec -= 1;
      if (sec <= 0) {
        clearInterval(WL.timer);
        skip.disabled = false;
        skip.textContent = 'Saya sudah subscribe, lanjut ke aplikasi';
      } else {
        skip.textContent = `Sudah subscribe? Lanjut dalam ${sec}d…`;
      }
    }, 1000);
  } else {
    enter.disabled = false;
    enter.textContent = 'Tutup';
    skip.classList.add('hidden');
  }
  $('welcome-modal').classList.remove('hidden');
}

function markSupported(cardId, pillId) {
  $(cardId).classList.add('done');
  $(pillId).textContent = '✓ Terima kasih!';
  if (WL.gate && !WL.unlocked) {
    WL.unlocked = true;
    clearInterval(WL.timer);
    const enter = $('wl-enter');
    enter.disabled = false;
    enter.textContent = 'Terima kasih! Mulai Pakai Klipku →';
    $('wl-skip').classList.add('hidden');
  }
}

async function finishWelcome() {
  clearInterval(WL.timer);
  $('welcome-modal').classList.add('hidden');
  if (WL.gate) {
    try { localStorage.setItem('klipku_welcome_seen', '1'); } catch { /* abaikan */ }
    try { await api('/settings', { method: 'PUT', body: { welcome_seen: true } }); } catch { /* abaikan */ }
  }
  if (APP_UP.pendingModal && APP_UP.info && APP_UP.info.has_update) {
    setTimeout(openUpdateModal, 300);
  }
}

$('wl-yt').onclick = () => {
  if (K) K.openExternal(CREATOR.youtubeUrl);
  markSupported('wl-yt', 'wl-yt-pill');
};
$('wl-saweria').onclick = () => {
  if (K) K.openExternal(CREATOR.saweriaUrl);
  markSupported('wl-saweria', 'wl-saweria-pill');
};
$('wl-enter').onclick = finishWelcome;
$('wl-skip').onclick = finishWelcome;
$('open-support').onclick = () => openSupportModal(false);
$('welcome-modal').addEventListener('click', (ev) => {
  if (ev.target === $('welcome-modal') && !WL.gate) finishWelcome();
});
window.addEventListener('keydown', (ev) => {
  if (ev.key !== 'Escape') return;
  if (!$('update-modal').classList.contains('hidden')) { closeUpdateModal(false); return; }
  if (!$('welcome-modal').classList.contains('hidden') && !WL.gate) finishWelcome();
});

async function checkWelcome() {
  let seen = false;
  try { seen = localStorage.getItem('klipku_welcome_seen') === '1'; } catch { /* abaikan */ }
  try {
    const st = settingsCache || await api('/settings');
    settingsCache = st;
    if (st.settings && st.settings.welcome_seen) seen = true;
  } catch { /* abaikan */ }
  if (!seen) openSupportModal(true);
}

// ---------- start ----------

async function init() {
  if (isWeb) {
    document.querySelectorAll('.desktop-only').forEach((node) => node.classList.add('hidden'));
    $('web-keys-note').classList.remove('hidden');
  }
  try { B = await K.backendInfo(); } catch (e) { toast(e.message, true); return; }
  if (!B) { toast('Mesin app gagal start. Tutup lalu buka lagi Klipku.', true); return; }
  for (let i = 0; i < 60; i++) {
    try {
      const h = await api('/health');
      APP_VERSION = h.app;
      $('ver').textContent = `v${h.app}`;
      try {
        const prev = localStorage.getItem('klipku_last_seen_ver');
        if (prev && prev !== h.app) {
          toast(`Klipku berhasil diperbarui ke v${h.app}! Cek detail perubahan di Pengaturan → Mesin & Update.`);
        }
        localStorage.setItem('klipku_last_seen_ver', h.app);
      } catch { /* abaikan */ }
      await refreshRunNote();
      await loadNicheOptions();
      loadStyles();
      updateMoreSummary();
      pollActive();
      checkWelcome();
      if (!isWeb) setTimeout(() => checkAppUpdate(true), 2500);
      return;
    } catch { await new Promise((r) => setTimeout(r, 500)); }
  }
  toast('Mesin app tidak merespons. Buka Pengaturan > Tes mesin.', true);
}
init();
