'use strict';

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

const state = {
  tab: 'flags',
  page: 1,
  pages: 1,
  perPage: 50,
  query: '',
  filter: 'all',
  channel: 'PCDesktopClient',
  selected: null,
  detail: null,
  layers: [],
  editingLayer: null,
  status: null,
  logCursor: 0,
  catalog: 0,
  suggestions: [],
  suggestIndex: -1,
  importPreview: null,
  importError: '',
  importSeq: 0,
  importTarget: 'pins',
  importLayerName: '',
  importLayerDesc: '',
  loadingCatalog: false,
  theme: 'light',
  flagItems: [],
  keybinds: [],
  hotkeyGlobal: null,
  recording: null,
  kbPending: null,
};

const THEME_STORAGE = 'fluorite.theme';
const THEMES = new Set([
  'light', 'dark', 'fluorite', 'fluorite-dark',
  'solarized-light', 'solarized-dark', 'nord', 'dracula', 'gruvbox', 'tokyo-night', 'catppuccin',
]);

const IMPORT_EXAMPLE =
  '# Example flags \u2014 replace with your own or paste a JSON map\n' +
  'FFlagExample = True\n' +
  'DFIntExample = 120\n' +
  'FStringExample = hello\n';

function esc(value) {
  return String(value === null || value === undefined ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function truncate(text, max) {
  const value = String(text === null || text === undefined ? '' : text);
  return value.length > max ? value.slice(0, max - 1) + '\u2026' : value;
}

function formatBytes(n) {
  const value = Number(n) || 0;
  if (value < 1024) return value + ' B';
  if (value < 1024 * 1024) return (value / 1024).toFixed(1) + ' KB';
  if (value < 1024 * 1024 * 1024) return (value / 1024 / 1024).toFixed(1) + ' MB';
  return (value / 1024 / 1024 / 1024).toFixed(2) + ' GB';
}

let toastTimer = null;
function toast(message, isError = false) {
  const el = $('#toast');
  el.textContent = message;
  el.classList.toggle('err', !!isError);
  el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 3200);
}

async function api(path, options = {}) {
  const opts = { method: options.method || 'GET', headers: { 'X-Fluorite': '1' } };
  if (options.body !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(options.body);
  }
  const res = await fetch(path, opts);
  let data = null;
  try {
    data = await res.json();
  } catch (err) {
    data = null;
  }
  if (!res.ok) throw new Error((data && data.error) || 'HTTP ' + res.status);
  return data;
}

function debounce(fn, ms) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), ms);
  };
}

async function copyText(text, message) {
  const done = message || 'Copied to clipboard';
  try {
    await navigator.clipboard.writeText(text);
    toast(done);
  } catch (err) {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'absolute';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand('copy');
      toast(done);
    } catch (err2) {
      toast('Could not copy value', true);
    } finally {
      document.body.removeChild(ta);
    }
  }
}

function flagJson(name, value) {
  return JSON.stringify({ [name]: value === undefined || value === null ? '' : String(value) });
}

function copyFlagJson(name, value) {
  return copyText(flagJson(name, value), 'Copied ' + name + ' as JSON');
}

function copyVisibleJson() {
  const items = state.flagItems || [];
  if (!items.length) {
    toast('No flags on this page to copy', true);
    return;
  }
  const obj = {};
  items.forEach((item) => {
    obj[item.name] = item.value === undefined || item.value === null ? '' : String(item.value);
  });
  return copyText(JSON.stringify(obj, null, 2), 'Copied ' + items.length + ' flag' + (items.length === 1 ? '' : 's') + ' as JSON');
}

// ---------------------------------------------------------------- themes
function loadTheme() {
  try {
    const saved = localStorage.getItem(THEME_STORAGE);
    if (saved && THEMES.has(saved)) return saved;
  } catch (err) {
    // storage can be unavailable in private mode
  }
  return 'light';
}

function applyTheme(theme) {
  const value = THEMES.has(theme) ? theme : 'light';
  state.theme = value;
  document.documentElement.dataset.theme = value;
  const select = $('#theme-select');
  if (select) select.value = value;
  try {
    localStorage.setItem(THEME_STORAGE, value);
  } catch (err) {
    // ignore storage failures
  }
}

// ---------------------------------------------------------------- keybinds
function isModifierKey(key) {
  return key === 'Control' || key === 'Alt' || key === 'Shift' || key === 'Meta';
}

function keyLabelFromCode(code, key) {
  if (!code) return String(key || '');
  if (code.startsWith('Key')) return code.slice(3);
  if (code.startsWith('Digit')) return code.slice(5);
  if (code.startsWith('Numpad')) return 'Num ' + code.slice(6);
  const labels = {
    Space: 'Space', ArrowUp: '\u2191', ArrowDown: '\u2193', ArrowLeft: '\u2190', ArrowRight: '\u2192',
    Minus: '-', Equal: '=', BracketLeft: '[', BracketRight: ']', Backslash: '\\',
    Semicolon: ';', Quote: "'", Comma: ',', Period: '.', Slash: '/', Backquote: '`',
    Escape: 'Esc', Enter: 'Enter', Tab: 'Tab', Backspace: 'Backspace', Delete: 'Delete',
    Insert: 'Insert', Home: 'Home', End: 'End', PageUp: 'PageUp', PageDown: 'PageDown',
  };
  return labels[code] || key || code;
}

function comboFromEvent(ev) {
  if (!ev || isModifierKey(ev.key)) return null;
  const modifiers = [];
  if (ev.ctrlKey) modifiers.push('Ctrl');
  if (ev.altKey) modifiers.push('Alt');
  if (ev.shiftKey) modifiers.push('Shift');
  if (ev.metaKey) modifiers.push('Meta');
  const code = ev.code || ev.key;
  if (!code) return null;
  const fnKey = /^F([1-9]|1[0-2])$/.test(code);
  if (!ev.ctrlKey && !ev.altKey && !ev.metaKey && !fnKey) return null;
  const combo = modifiers.concat(code).join('+');
  const label = modifiers.concat(keyLabelFromCode(code, ev.key)).join('+');
  return { combo, label };
}

function applyKeybindsPayload(data) {
  const items = data && Array.isArray(data.keybinds) ? data.keybinds : [];
  state.keybinds = items.map((item) => ({
    flag: item.flag,
    combo: item.combo,
    label: item.label || item.combo,
    registered: item.registered === true,
    error: item.error || '',
  }));
  state.hotkeyGlobal = (data && data.global) || null;
  renderKeybinds();
  if (state.detail) renderEditor();
}

async function loadKeybinds() {
  try {
    applyKeybindsPayload(await api('/api/keybinds'));
    return true;
  } catch (err) {
    toast('Could not load keybinds: ' + err.message, true);
    return false;
  }
}

function keybindForFlag(flag) {
  const lowered = String(flag || '').toLowerCase();
  return state.keybinds.find((item) => item.flag.toLowerCase() === lowered) || null;
}

function keybindForCombo(combo) {
  return state.keybinds.find((item) => item.combo === combo) || null;
}

async function addKeybind(flag, combo, label) {
  const name = String(flag || '').trim();
  if (!validFlagName(name)) {
    toast('Flag names must start with a letter and use letters, digits or underscores', true);
    return false;
  }
  if (!combo) {
    toast('Record a shortcut first', true);
    return false;
  }
  try {
    const data = await api('/api/keybinds', { method: 'POST', body: { flag: name, combo } });
    applyKeybindsPayload(data);
    const item = keybindForFlag(name);
    const shown = (item && item.label) || label || combo;
    if (item && item.registered) {
      toast('Bound ' + shown + ' to ' + name + ' globally');
    } else {
      const why = (item && item.error) || 'the global listener could not register it';
      toast('Saved ' + shown + ' for ' + name + ', but it is not global: ' + why, true);
    }
    if (state.tab === 'flags') loadFlags();
    return true;
  } catch (err) {
    toast(err.message, true);
    return false;
  }
}

async function removeKeybind(flag) {
  try {
    const data = await api('/api/keybinds/' + encodeURIComponent(flag), { method: 'DELETE' });
    applyKeybindsPayload(data);
    if (data.removed) toast('Removed keybind for ' + flag);
    if (state.tab === 'flags') loadFlags();
    return !!data.removed;
  } catch (err) {
    toast(err.message, true);
    return false;
  }
}

let toggleBusy = false;
async function toggleFlag(name) {
  if (toggleBusy) return;
  toggleBusy = true;
  try {
    const data = await api('/api/flags/' + encodeURIComponent(name) + '/toggle', { method: 'POST', body: {} });
    const messages = {
      removed: 'turned off (removed from payload)',
      restored: 'turned on (restored)',
      pin_disabled: 'override disabled',
      pin_enabled: 'override enabled',
    };
    toast(name + ' ' + (messages[data.action] || 'toggled'));
    if (state.selected && state.selected.toLowerCase() === name.toLowerCase()) {
      await openFlag(name);
    }
    await refreshStatus();
    await loadFlags();
  } catch (err) {
    toast(err.message, true);
  } finally {
    toggleBusy = false;
  }
}

function updateKeybindRecorderUi() {
  const btn = $('#kb-record');
  const hint = $('#kb-record-hint');
  if (!btn) return;
  const recording = !!(state.recording && state.recording.mode === 'form');
  btn.classList.toggle('recording', recording);
  btn.textContent = recording ? 'Press shortcut\u2026' : (state.kbPending ? 'Change shortcut' : 'Record shortcut');
  if (hint) {
    if (recording) hint.textContent = 'Press a shortcut now, or Esc to cancel.';
    else if (state.kbPending) hint.textContent = 'Selected: ' + state.kbPending.label;
    else hint.textContent = 'Use Ctrl, Alt or Meta plus a key, or F1-F12.';
  }
}

function startRecording(mode, flag) {
  state.recording = { mode, flag: flag || null };
  if (mode === 'form') updateKeybindRecorderUi();
  if (mode === 'editor' && state.selected) renderEditor();
}

function cancelRecording() {
  const rec = state.recording;
  state.recording = null;
  if (rec && rec.mode === 'form') {
    updateKeybindRecorderUi();
  } else if (rec && rec.mode === 'editor' && state.selected) {
    renderEditor();
  }
}

function renderHotkeyStatus() {
  const box = $('#keybind-global');
  if (!box) return;
  const g = state.hotkeyGlobal;
  if (!g) {
    box.className = 'kb-global hidden';
    box.innerHTML = '';
    return;
  }
  let tone = 'warn';
  let title = 'Global shortcuts unavailable';
  let detail = g.detail || '';
  if (g.active) {
    tone = 'active';
    title = 'Global shortcuts active';
    detail = (g.label ? g.label + ' \u2014 ' : '') + detail;
  } else if (g.backend === 'disabled') {
    tone = 'off';
    title = 'Global shortcuts are off';
  }
  box.className = 'kb-global ' + tone;
  box.innerHTML =
    '<span class="kb-global-title">' + esc(title) + '</span>' +
    '<span class="kb-global-detail">' + esc(detail) + '</span>';
}

function renderKeybinds() {
  const list = $('#keybind-list');
  if (!list) return;
  renderHotkeyStatus();
  updateKeybindRecorderUi();
  if (!state.keybinds.length) {
    list.innerHTML =
      '<div class="empty-box rich-box">' +
      '<div class="empty-mark">\u25c7</div>' +
      '<div class="empty-title">No keybinds yet</div>' +
      '<p class="muted small">Record a shortcut and flag name here, or bind a flag from its editor on the Flags tab. Saved shortcuts are watched by the running Fluorite process.</p>' +
      '</div>';
    return;
  }
  list.innerHTML = state.keybinds
    .map((item, index) => {
      const status = item.registered
        ? '<span class="tag pin" title="Registered system-wide">global</span>'
        : '<span class="tag off" title="' + esc(item.error || 'Not registered') + '">inactive</span>';
      const error = item.registered || !item.error
        ? ''
        : '<span class="keybind-error">' + esc(item.error) + '</span>';
      return (
        '<div class="keybind-row' + (item.registered ? '' : ' inactive') + '" data-kb-index="' + index + '">' +
        '<kbd>' + esc(item.label) + '</kbd>' +
        '<span class="keybind-main"><span class="keybind-flag">' + esc(item.flag) + '</span>' + error + '</span>' +
        status +
        '<span class="keybind-actions">' +
        '<button class="btn small" data-kb-act="toggle" type="button">Toggle now</button>' +
        '<button class="btn small danger" data-kb-act="remove" type="button">Remove</button>' +
        '</span></div>'
      );
    })
    .join('');
}

// ---------------------------------------------------------------- tabs
function switchTab(name) {
  state.tab = name;
  $$('.tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === name));
  $$('.panel').forEach((p) => p.classList.toggle('active', p.id === 'tab-' + name));
  if (name === 'flags') loadFlags();
  if (name === 'layers') loadLayers();
  if (name === 'keybinds') renderKeybinds();
  if (name === 'network') {
    updateNetwork();
    pollLogs();
  }
  if (name === 'doctor') runDoctor();
}

// ---------------------------------------------------------------- status
function renderOverview() {
  const s = state.status;
  if (!s) return;
  const store = s.store || {};
  const meta = (s.upstream && (s.upstream[state.channel] || s.upstream.PCDesktopClient)) || {};
  const loaded = !!meta.loaded;
  const count = Number(meta.count) || 0;

  const capture = $('#ov-capture');
  if (capture) {
    capture.textContent = s.active ? (s.mode === 'hosts' ? 'hosts active' : 'proxy active') : 'stopped';
    $('#ov-capture-sub').textContent = s.active
      ? (s.proxy.host || '127.0.0.1') + ':' + (s.proxy.port || '\u2014')
      : (s.mode || 'hosts') + ' mode configured';
    const baseline = $('#ov-baseline');
    baseline.textContent = count.toLocaleString() + ' flag' + (count === 1 ? '' : 's');
    $('#ov-baseline-sub').textContent = loaded
      ? Math.round(meta.age_seconds || 0) + 's old' + (meta.fresh === false ? ' \u00b7 stale' : '')
      : 'not loaded yet';
    $('#ov-pins').textContent = Number(store.pins || 0).toLocaleString();
    $('#ov-pins-sub').textContent = Number(store.pins_enabled || 0).toLocaleString() + ' enabled';
    $('#ov-layers').textContent = Number(store.layers || 0).toLocaleString();
    $('#ov-layers-sub').textContent = Number(store.layers_enabled || 0).toLocaleString() + ' enabled \u00b7 ' +
      Number(store.layer_flags || 0).toLocaleString() + ' flags';
    $('#ov-removed').textContent = Number(store.deleted || 0).toLocaleString();
    $('#ov-removed-sub').textContent = Number(store.deleted || 0) ? 'left out of payload' : 'nothing removed';
  }

  const banner = $('#setup-banner');
  if (banner) {
    const show = !loaded || !count;
    banner.classList.toggle('hidden', !show);
    if (show) {
      const startBtn = $('#setup-start');
      if (startBtn) {
        startBtn.disabled = !!s.active;
        startBtn.textContent = s.active ? 'Capture running' : 'Start capture';
      }
      if (s.active) {
        $('#setup-title').textContent = 'Fetching live flag catalog';
        $('#setup-text').textContent = meta.last_error
          ? 'Last refresh failed: ' + meta.last_error + '. Click Refresh baseline to retry.'
          : 'Fluorite is fetching Roblox\u2019s current settings list. It will appear here once loaded.';
      } else {
        $('#setup-title').textContent = 'Load the live flag catalog';
        $('#setup-text').textContent = 'Start capture to fetch Roblox\u2019s current settings list, or paste a flag list and start right away.';
      }
    }
  }
}

async function refreshStatus() {
  try {
    const status = await api('/api/status');
    state.status = status;
    $('#version').textContent = 'v' + status.version;
    const dot = $('#status-dot');
    dot.classList.remove('err');
    dot.classList.toggle('on', !!status.active);
    $('#status-text').textContent = status.active
      ? (status.mode === 'hosts' ? 'hosts' : 'proxy') + ' :' + status.proxy.port
      : 'stopped';
    $('#btn-start').disabled = !!status.active;
    $('#btn-stop').disabled = !status.active;
    renderOverview();
    const meta = status.upstream && status.upstream[state.channel];
    const nowCount = meta && meta.loaded ? Number(meta.count) || 0 : 0;
    if (nowCount && state.catalog !== nowCount && !state.loadingCatalog) {
      loadFlags();
    }
    if (state.tab === 'network') updateNetwork();
  } catch (err) {
    $('#status-dot').classList.add('err');
    $('#status-text').textContent = 'disconnected';
  }
}

async function startCapture(button) {
  if (button) button.disabled = true;
  try {
    await api('/api/capture/start', { method: 'POST', body: {} });
    toast('Capture started');
    await refreshStatus();
  } catch (err) {
    toast(err.message, true);
    if (button) button.disabled = false;
    await refreshStatus();
  }
}

async function stopCapture(button) {
  if (button) button.disabled = true;
  try {
    await api('/api/capture/stop', { method: 'POST', body: {} });
    toast('Capture stopped');
    await refreshStatus();
  } catch (err) {
    toast(err.message, true);
    await refreshStatus();
  }
}

// ---------------------------------------------------------------- flags
function sourceTag(item) {
  if (item.deleted) return '<span class="tag removed">removed</span>';
  if (item.source === 'pin') return '<span class="tag pin">pin</span>';
  if (item.source === 'layer') return '<span class="tag layer" title="' + esc(item.layers.join(', ')) + '">layer: ' + esc(item.layer) + '</span>';
  if (item.source === 'pin-disabled') return '<span class="tag off">pin off</span>';
  if (item.source === 'new') return '<span class="tag">custom</span>';
  return '<span class="tag">baseline</span>';
}

function renderChannelSelect(channels) {
  const select = $('#flag-channel');
  const list = channels && channels.length ? channels : ['PCDesktopClient'];
  if (!list.includes(state.channel)) state.channel = list[0];
  const current = list.join('|');
  if (select.dataset.options !== current) {
    select.innerHTML = list.map((c) => '<option value="' + esc(c) + '">' + esc(c) + '</option>').join('');
    select.dataset.options = current;
  }
  select.value = state.channel;
}

function renderFlags(data) {
  const tbody = $('#flag-rows');
  const catalog = Number(data.catalog) || 0;
  state.catalog = catalog;
  state.flagItems = data.items || [];
  if (!data.items.length) {
    if (state.query || state.filter !== 'all') {
      tbody.innerHTML =
        '<tr><td colspan="4" class="empty-cell"><div class="empty-rich compact">' +
        '<div class="empty-title">No flags match those filters</div>' +
        '<div class="muted small">Try a different search term or reset the filters to see the whole stack.</div>' +
        '<div class="empty-actions"><button class="btn small" type="button" data-action="clear-filters">Reset filters</button></div>' +
        '</div></td></tr>';
    } else if (!catalog) {
      tbody.innerHTML =
        '<tr><td colspan="4" class="empty-cell"><div class="empty-rich">' +
        '<div class="empty-mark">\u25c7</div>' +
        '<div class="empty-title">No live flags loaded yet</div>' +
        '<div class="muted small">Fluorite builds its catalog from Roblox\u2019s live settings response. Start capture or refresh the baseline, or pin a custom flag by typing its name in the search box above.</div>' +
        '<div class="empty-actions">' +
        '<button class="btn primary small" type="button" data-action="start-capture">Start capture</button>' +
        '<button class="btn small" type="button" data-action="refresh-baseline">Refresh baseline</button>' +
        '<button class="btn small" type="button" data-goto="import">Paste / upload flags</button>' +
        '<button class="btn small" type="button" data-action="focus-search">Pin a custom flag</button>' +
        '</div>' +
        '<div class="empty-steps">' +
        '<span><b>1</b> Capture</span><span><b>2</b> Edit flags</span><span><b>3</b> Restart Roblox</span>' +
        '</div>' +
        '</div></td></tr>';
    } else {
      tbody.innerHTML =
        '<tr><td colspan="4" class="empty-cell"><div class="empty-rich compact">' +
        '<div class="empty-title">Nothing in this view</div>' +
        '<div class="muted small">Search the catalog above to pin a flag from the live baseline.</div>' +
        '</div></td></tr>';
    }
  } else {
    tbody.innerHTML = data.items
      .map((item) => {
        const empty = item.deleted || item.value === '';
        const shown = item.deleted ? '\u2014' : item.value === '' ? '(empty)' : truncate(item.value, 80);
        const kb = keybindForFlag(item.name);
        return (
          '<tr data-name="' + esc(item.name) + '"' + (item.name === state.selected ? ' class="selected"' : '') + '>' +
          '<td class="f-name">' + esc(item.name) + '</td>' +
          '<td class="f-value' + (empty ? ' empty' : '') + '" title="' + esc(item.value) + '">' + esc(shown) + '</td>' +
          '<td>' + sourceTag(item) + (kb ? '<kbd class="kb-chip" title="Keybind">' + esc(kb.label) + '</kbd>' : '') + '</td>' +
          '<td class="f-copy"><button class="btn small" type="button" data-copy-flag="' + esc(item.name) + '" title="Copy as JSON">JSON</button></td>' +
          '</tr>'
        );
      })
      .join('');
  }
  $('#flag-count').textContent = data.total.toLocaleString() + (catalog ? ' of ' + catalog.toLocaleString() : '') + ' flags';
  $('#page-label').textContent = 'page ' + data.page + ' of ' + data.pages;
  $('#page-prev').disabled = data.page <= 1;
  $('#page-next').disabled = data.page >= data.pages;
  renderOverview();
}

async function loadFlags() {
  const params = new URLSearchParams({
    query: state.query,
    filter: state.filter,
    page: String(state.page),
    per_page: String(state.perPage),
    channel: state.channel,
  });
  state.loadingCatalog = true;
  try {
    const data = await api('/api/flags?' + params.toString());
    state.pages = data.pages;
    if (data.page > data.pages) {
      state.page = data.pages;
      state.loadingCatalog = false;
      return loadFlags();
    }
    renderChannelSelect(data.channels);
    renderFlags(data);
  } catch (err) {
    toast(err.message, true);
  } finally {
    state.loadingCatalog = false;
  }
}

function renderEditor() {
  const el = $('#editor');
  const d = state.detail;
  if (!d) {
    el.innerHTML =
      '<div class="editor-empty">' +
      '<div class="empty-mark">\u25c7</div>' +
      '<div class="empty-title">No flag selected</div>' +
      '<div class="muted small">Pick a row or search the catalog to pin a value.</div>' +
      '</div>';
    return;
  }
  const baseline = d.in_baseline
    ? '<strong><code>' + esc(truncate(d.baseline, 80)) + '</code></strong>'
    : '<strong class="muted">not in baseline</strong>';
  const inputValue = d.pin ? d.value : (d.deleted ? '' : d.value);
  let actions = '<button class="btn primary" id="ed-save" type="button">Pin value</button>';
  if (d.pin) {
    actions += '<button class="btn" id="ed-toggle" type="button">' + (d.pin_enabled ? 'Disable pin' : 'Enable pin') + '</button>';
    actions += '<button class="btn" id="ed-unpin" type="button">Unpin</button>';
  }
  actions += d.deleted
    ? '<button class="btn" id="ed-restore" type="button">Restore</button>'
    : '<button class="btn danger" id="ed-delete" type="button">Remove</button>';
  actions += '<button class="btn" id="ed-copy" type="button" title="Copy this flag as JSON">Copy JSON</button>';
  const boolButtons = d.type === 'bool'
    ? '<button class="btn small" id="ed-true" type="button">True</button><button class="btn small" id="ed-false" type="button">False</button>'
    : '';
  const layers = d.layers && d.layers.length
    ? '<div class="flag-layers">In layers: ' + d.layers.map((n) => '<span class="tag layer">' + esc(n) + '</span>').join(' ') + '</div>'
    : '';
  const kb = keybindForFlag(d.name);
  const kbRecording = state.recording && state.recording.mode === 'editor' && state.recording.flag === d.name;
  let keybindBlock = '<div class="editor-keybind"><span class="field-label">Keybind</span>';
  if (kbRecording) {
    keybindBlock += '<button class="btn small recording" id="ed-bind" type="button">Press shortcut\u2026</button><span class="muted small">Esc cancels</span>';
  } else if (kb) {
    const kbState = kb.registered
      ? ''
      : ' <span class="tag off" title="' + esc(kb.error || 'Not registered globally') + '">inactive</span>';
    keybindBlock += '<span class="kb-row"><kbd>' + esc(kb.label) + '</kbd>' + kbState +
      '<button class="btn small" id="ed-bind" type="button">Change</button>' +
      '<button class="btn small" id="ed-unbind" type="button">Remove</button></span>';
  } else {
    keybindBlock += '<button class="btn small" id="ed-bind" type="button">Bind shortcut</button>';
  }
  keybindBlock += '</div>';
  el.innerHTML =
    '<div class="editor-head"><span class="eyebrow">selected flag</span><button class="close" id="ed-close" type="button" title="Close" aria-label="Close editor">\u00d7</button></div>' +
    '<h3>' + esc(d.name) + '</h3>' +
    '<div class="editor-tags">' + sourceTag(d) + '</div>' +
    '<div class="meta-grid">' +
    '<div><span>type</span><strong>' + esc(d.type) + '</strong></div>' +
    '<div><span>effective</span><strong>' + esc(d.deleted ? 'removed' : (d.value === '' ? '(empty)' : truncate(d.value, 40))) + '</strong></div>' +
    '<div style="grid-column:1/-1"><span>baseline</span>' + baseline + '</div>' +
    '</div>' +
    '<label for="ed-value">Pinned value</label>' +
    '<div class="value-row"><input id="ed-value" class="input" value="' + esc(inputValue) + '" spellcheck="false" autocomplete="off">' + boolButtons + '</div>' +
    '<div class="actions">' + actions + '</div>' +
    keybindBlock +
    '<div class="hint">Pins override layers and the live baseline. Roblox picks the change up on its next settings fetch. Press Enter to save.</div>' +
    layers;
}

async function openFlag(name) {
  try {
    const detail = await api('/api/flags/' + encodeURIComponent(name) + '?channel=' + encodeURIComponent(state.channel));
    state.selected = name;
    state.detail = detail;
    renderEditor();
    $$('#flag-rows tr[data-name]').forEach((tr) => tr.classList.toggle('selected', tr.dataset.name === name));
  } catch (err) {
    toast(err.message, true);
  }
}

async function editorAction(action) {
  const d = state.detail;
  if (!d) return;
  const base = '/api/flags/' + encodeURIComponent(d.name);
  try {
    if (action === 'save') {
      const value = $('#ed-value').value;
      await api(base, { method: 'PUT', body: { value, enabled: true } });
      toast('Pinned ' + d.name);
    } else if (action === 'toggle') {
      await api(base + '/enabled', { method: 'POST', body: { enabled: !d.pin_enabled } });
      toast(d.pin_enabled ? 'Pin disabled' : 'Pin enabled');
    } else if (action === 'unpin') {
      await api(base, { method: 'DELETE' });
      toast('Unpinned ' + d.name);
    } else if (action === 'delete') {
      await api(base + '/delete', { method: 'POST', body: {} });
      toast('Removed ' + d.name + ' from payload');
    } else if (action === 'restore') {
      await api(base + '/restore', { method: 'POST', body: {} });
      toast('Restored ' + d.name);
    } else if (action === 'true' || action === 'false') {
      const input = $('#ed-value');
      if (input) {
        input.value = action === 'true' ? 'True' : 'False';
        input.focus();
      }
      return;
    } else if (action === 'copy') {
      await copyFlagJson(d.name, d.value);
      return;
    } else if (action === 'bind') {
      startRecording('editor', d.name);
      return;
    } else if (action === 'unbind') {
      await removeKeybind(d.name);
      return;
    } else if (action === 'close') {
      state.selected = null;
      state.detail = null;
      renderEditor();
      $$('#flag-rows tr[data-name]').forEach((tr) => tr.classList.remove('selected'));
      return;
    }
    await openFlag(d.name);
    loadFlags();
  } catch (err) {
    toast(err.message, true);
  }
}

// ---------------------------------------------------------- catalog search
function validFlagName(name) {
  return /^[A-Za-z][A-Za-z0-9_]{0,255}$/.test(String(name || '').trim());
}

function closeSearchPop() {
  const pop = $('#search-pop');
  if (pop) pop.classList.add('hidden');
  state.suggestions = [];
  state.suggestIndex = -1;
}

let catalogSeq = 0;
async function fetchCatalogSuggestions() {
  const query = state.query.trim();
  if (!query) {
    catalogSeq += 1;
    closeSearchPop();
    return;
  }
  const seq = ++catalogSeq;
  try {
    const data = await api(
      '/api/fflags?query=' + encodeURIComponent(query) +
      '&channel=' + encodeURIComponent(state.channel) + '&limit=12'
    );
    if (seq !== catalogSeq) return;
    renderSearchPop(data);
  } catch (err) {
    if (seq === catalogSeq) closeSearchPop();
  }
}

function renderSearchPop(data) {
  const pop = $('#search-pop');
  state.catalog = Number(data.catalog) || 0;
  state.suggestions = [];
  state.suggestIndex = -1;
  const query = String(data.query || '').trim();
  let html = '<div class="sp-head"><span>Flag catalog</span><span>' + state.catalog.toLocaleString() + ' available</span></div>';
  if (!state.catalog) {
    html +=
      '<div class="sp-empty">No baseline catalog is loaded yet. Refresh it to search every available flag' +
      (validFlagName(query) ? ', or pin the name you typed as a custom flag below.' : '.') + '</div>';
    if (validFlagName(query)) {
      const idx = state.suggestions.length;
      state.suggestions.push({ name: query, custom: true });
      html +=
        '<button class="sp-item sp-custom" type="button" role="option" data-idx="' + idx + '" data-name="' + esc(query) + '">' +
        '<span class="sp-name">Pin custom flag: ' + esc(query) + '</span>' +
        '<span class="sp-meta"><span class="sp-type">new</span></span></button>';
    }
    html +=
      '<div class="sp-foot"><span>Uses the live Roblox settings list</span><button class="btn small" type="button" data-sp-refresh>Refresh catalog</button></div>';
    pop.innerHTML = html;
    pop.classList.remove('hidden');
    return;
  }
  const items = data.items || [];
  const exact = items.some((i) => i.name.toLowerCase() === query.toLowerCase());
  items.forEach((item) => {
    const idx = state.suggestions.length;
    state.suggestions.push({ name: item.name, custom: false });
    const shown = item.deleted ? 'removed' : item.value === '' ? '(empty)' : truncate(item.value, 26);
    html +=
      '<button class="sp-item" type="button" role="option" data-idx="' + idx + '" data-name="' + esc(item.name) + '">' +
      '<span class="sp-name">' + esc(item.name) + '</span>' +
      '<span class="sp-meta"><span class="sp-type">' + esc(item.type) + '</span><span class="sp-val">' + esc(shown) + '</span></span>' +
      '</button>';
  });
  if (validFlagName(query) && !exact) {
    const idx = state.suggestions.length;
    state.suggestions.push({ name: query, custom: true });
    html +=
      '<button class="sp-item sp-custom" type="button" role="option" data-idx="' + idx + '" data-name="' + esc(query) + '">' +
      '<span class="sp-name">Pin custom flag: ' + esc(query) + '</span>' +
      '<span class="sp-meta"><span class="sp-type">new</span></span></button>';
  }
  if (!items.length) {
    html += '<div class="sp-empty">No catalog flags match \u201c' + esc(query) + '\u201d.</div>';
  }
  const count = Number(data.total) || 0;
  const summary = count > items.length
    ? 'showing ' + items.length + ' of ' + count.toLocaleString() + ' matches'
    : count.toLocaleString() + ' match' + (count === 1 ? '' : 'es');
  html +=
    '<div class="sp-foot"><span>' + summary + ' \u00b7 click or Enter to edit</span><span>\u2191\u2193 navigate</span></div>';
  pop.innerHTML = html;
  pop.classList.remove('hidden');
}

function highlightSuggestion(delta) {
  if (!state.suggestions.length) return;
  const total = state.suggestions.length;
  state.suggestIndex = (state.suggestIndex + delta + total) % total;
  $$('#search-pop .sp-item').forEach((el, index) => {
    el.classList.toggle('active', index === state.suggestIndex);
    if (index === state.suggestIndex) el.scrollIntoView({ block: 'nearest' });
  });
}

function chooseSuggestion(index) {
  const item = state.suggestions[index];
  if (!item) return;
  closeSearchPop();
  openFlag(item.name);
}

// ---------------------------------------------------------------- layers
function formatFlags(flags) {
  return Object.keys(flags || {})
    .sort()
    .map((name) => name + ' = ' + flags[name])
    .join('\n') + (Object.keys(flags || {}).length ? '\n' : '');
}

async function loadLayers() {
  try {
    const data = await api('/api/layers');
    state.layers = data.layers;
    renderLayers();
  } catch (err) {
    toast(err.message, true);
  }
}

function renderLayers() {
  const list = $('#layer-list');
  if (!state.layers.length) {
    list.innerHTML =
      '<div class="empty-box rich-box">' +
      '<div class="empty-mark">\u25c7</div>' +
      '<div class="empty-title">No layers yet</div>' +
      '<p class="muted small">Layers are named bundles such as <code>fps</code> or <code>lighting</code>. Toggle them on and off to compare setups; later layers win and pins always beat layers.</p>' +
      '<div class="empty-actions">' +
      '<button class="btn primary small" type="button" data-layer-focus>Create a layer</button>' +
      '<button class="btn small" type="button" data-goto="import">Paste flags into a layer</button>' +
      '</div></div>';
    return;
  }
  list.innerHTML = state.layers
    .map((layer, index) => {
      const editing = state.editingLayer === layer.id;
      const editingBody = editing
        ? '<div class="layer-body">' +
          '<textarea class="input mono" id="layer-text" spellcheck="false">' + esc(formatFlags(layer.flags)) + '</textarea>' +
          '<div class="row"><span class="muted small">NAME = VALUE per line, # for comments</span><span class="spacer"></span>' +
          '<button class="btn primary small" data-act="save" type="button">Save flags</button></div></div>'
        : '';
      return (
        '<div class="layer' + (layer.enabled ? '' : ' off') + '" data-id="' + esc(layer.id) + '">' +
        '<div class="layer-top">' +
        '<label class="check"><input type="checkbox" class="layer-toggle"' + (layer.enabled ? ' checked' : '') + ' aria-label="Enable layer"></label>' +
        '<span class="layer-index">' + String(index + 1).padStart(2, '0') + '</span>' +
        '<span class="layer-name">' + esc(layer.name) + '</span>' +
        '<span class="layer-count">' + layer.count + ' flag' + (layer.count === 1 ? '' : 's') + '</span>' +
        (layer.description ? '<span class="layer-desc">\u2014 ' + esc(layer.description) + '</span>' : '') +
        '<span class="layer-actions">' +
        '<button class="btn small" data-act="up" type="button"' + (index === 0 ? ' disabled' : '') + '>Up</button>' +
        '<button class="btn small" data-act="down" type="button"' + (index === state.layers.length - 1 ? ' disabled' : '') + '>Down</button>' +
        '<button class="btn small" data-act="edit" type="button">' + (editing ? 'Close' : 'Edit') + '</button>' +
        '<button class="btn small danger" data-act="delete" type="button">Delete</button>' +
        '</span></div>' + editingBody + '</div>'
      );
    })
    .join('');
}

async function layerAction(layerEl, act) {
  const id = layerEl.dataset.id;
  const base = '/api/layers/' + encodeURIComponent(id);
  try {
    if (act === 'up' || act === 'down') {
      await api(base + '/move', { method: 'POST', body: { direction: act } });
      await loadLayers();
    } else if (act === 'edit') {
      state.editingLayer = state.editingLayer === id ? null : id;
      renderLayers();
    } else if (act === 'delete') {
      const layer = state.layers.find((l) => l.id === id);
      if (!confirm('Delete layer "' + (layer ? layer.name : id) + '"? This does not touch your pins.')) return;
      await api(base, { method: 'DELETE' });
      state.editingLayer = null;
      toast('Layer deleted');
      await loadLayers();
    } else if (act === 'save') {
      const text = $('#layer-text', layerEl).value;
      await api(base, { method: 'PUT', body: { text } });
      toast('Layer saved');
      await loadLayers();
    }
  } catch (err) {
    toast(err.message, true);
  }
}

// ---------------------------------------------------------------- import
function renderImportPreview() {
  const box = $('#import-preview');
  const kind = $('#import-kind');
  if (state.importError) {
    kind.textContent = '';
    box.innerHTML = '<div class="preview-error">' + esc(state.importError) + '</div>';
    return;
  }
  const preview = state.importPreview;
  if (!preview) {
    kind.textContent = '';
    box.innerHTML =
      '<div class="import-empty">' +
      '<div class="empty-mark">\u25c7</div>' +
      '<div class="empty-title">Nothing pasted yet</div>' +
      '<div class="muted small">Paste flags, drop a .json or .txt file, or press <b>Load example</b> to see how the preview works.</div>' +
      '</div>';
    return;
  }
  if (preview.kind === 'stack') {
    kind.textContent = 'stack export';
    const layerNames = preview.layer_names || [];
    const layerRows = layerNames.length
      ? '<div class="preview-samples">' + layerNames.map((n) =>
          '<div class="sample-row"><span class="sample-name">' + esc(n) + '</span><span class="sample-val">layer</span></div>'
        ).join('') + '</div>'
      : '';
    box.innerHTML =
      '<div class="preview-block">' +
      '<div class="preview-kicker">Detected</div>' +
      '<div class="preview-title">Fluorite stack export</div>' +
      '<div class="preview-grid">' +
      '<div class="preview-stat"><div class="n">' + preview.pins + '</div><div class="l">pins</div></div>' +
      '<div class="preview-stat"><div class="n">' + preview.layers + '</div><div class="l">layers</div></div>' +
      '<div class="preview-stat"><div class="n">' + preview.deleted + '</div><div class="l">removed</div></div>' +
      '</div>' +
      layerRows +
      '<div class="import-options">' +
      '<div class="opt-title">Destination</div>' +
      '<label class="check small"><input type="checkbox" id="import-replace"> Replace the current stack instead of merging</label>' +
      '<div class="import-actions"><button class="btn primary" id="import-run" type="button">Import stack</button></div>' +
      '</div></div>';
    return;
  }
  kind.textContent = (preview.format || 'text') + ' flags';
  const sample = preview.sample || [];
  const sampleRows = sample.length
    ? '<div class="preview-samples">' + sample.map((row) =>
        '<div class="sample-row"><span class="sample-name">' + esc(row.name) + '</span><span class="sample-val">' + esc(row.value === '' ? '(empty)' : truncate(row.value, 28)) + '</span></div>'
      ).join('') +
      (preview.count > sample.length
        ? '<div class="sample-row"><span class="muted">\u2026 and ' + (preview.count - sample.length) + ' more</span></div>'
        : '') + '</div>'
    : '';
  const skipped = preview.skipped
    ? '<div class="preview-warn">' + preview.skipped + ' entr' + (preview.skipped === 1 ? 'y was' : 'ies were') + ' skipped because they are not valid flags.</div>'
    : '';
  const showLayer = state.importTarget === 'layer';
  box.innerHTML =
    '<div class="preview-block">' +
    '<div class="preview-kicker">Detected</div>' +
    '<div class="preview-title">' + preview.count.toLocaleString() + ' flag' + (preview.count === 1 ? '' : 's') + '</div>' +
    '<div class="preview-grid" style="grid-template-columns:1fr">' +
    '<div class="preview-stat"><div class="n">' + preview.count.toLocaleString() + '</div><div class="l">usable flags ready to import</div></div>' +
    '</div>' +
    sampleRows + skipped +
    '<div class="import-options">' +
    '<div class="opt-title">Add to</div>' +
    '<div class="radio-row">' +
    '<label class="radio-card"><input type="radio" name="import-target" value="pins"' + (showLayer ? '' : ' checked') + '> Pins</label>' +
    '<label class="radio-card"><input type="radio" name="import-target" value="layer"' + (showLayer ? ' checked' : '') + '> New layer</label>' +
    '</div>' +
    '<div class="layer-fields' + (showLayer ? '' : ' hidden') + '" id="import-layer-fields">' +
    '<label class="field-label" for="import-layer-name">Layer name</label>' +
    '<input class="input" id="import-layer-name" maxlength="80" placeholder="e.g. pasted bundle" value="' + esc(state.importLayerName) + '">' +
    '<label class="field-label" for="import-layer-desc">Description <span class="muted">optional</span></label>' +
    '<input class="input" id="import-layer-desc" maxlength="500" placeholder="what this bundle is for" value="' + esc(state.importLayerDesc) + '">' +
    '</div>' +
    '<div class="import-actions"><button class="btn primary" id="import-run" type="button">Import flags</button></div>' +
    '</div></div>';
}

async function previewImport() {
  const text = $('#import-text').value;
  const seq = ++state.importSeq;
  if (!text.trim()) {
    state.importPreview = null;
    state.importError = '';
    renderImportPreview();
    return;
  }
  state.importError = '';
  $('#import-preview').innerHTML = '<div class="preview-loading">Reading paste\u2026</div>';
  try {
    const data = await api('/api/import/preview', { method: 'POST', body: { text } });
    if (seq !== state.importSeq) return;
    state.importPreview = data;
    state.importError = '';
  } catch (err) {
    if (seq !== state.importSeq) return;
    state.importPreview = null;
    state.importError = err.message;
  }
  renderImportPreview();
}

async function runImport() {
  const text = $('#import-text').value;
  if (!text.trim() || !state.importPreview) return;
  const preview = state.importPreview;
  const body = { text };
  if (preview.kind === 'stack') {
    body.replace = !!($('#import-replace') && $('#import-replace').checked);
  } else {
    body.target = state.importTarget;
    if (state.importTarget === 'layer') {
      body.layer_name = ($('#import-layer-name') ? $('#import-layer-name').value : '').trim();
      body.layer_description = ($('#import-layer-desc') ? $('#import-layer-desc').value : '').trim();
      if (!body.layer_name) {
        toast('Layer name is required', true);
        if ($('#import-layer-name')) $('#import-layer-name').focus();
        return;
      }
    }
  }
  const btn = $('#import-run');
  if (btn) btn.disabled = true;
  try {
    const result = await api('/api/import/paste', { method: 'POST', body });
    if (result.kind === 'stack') {
      toast('Imported ' + result.imported_pins + ' pins and ' + result.imported_layers + ' layers');
    } else if (result.target === 'layer') {
      toast('Imported ' + result.imported + ' flags into \u201c' + result.layer.name + '\u201d');
    } else {
      toast('Imported ' + result.imported + ' flags as pins');
    }
    state.selected = null;
    state.detail = null;
    state.page = 1;
    state.importTarget = 'pins';
    state.importLayerName = '';
    state.importLayerDesc = '';
    renderEditor();
    $('#import-text').value = '';
    state.importPreview = null;
    state.importError = '';
    state.importSeq += 1;
    const fileInput = $('#import-file');
    if (fileInput) fileInput.value = '';
    $('#import-file-name').textContent = '';
    renderImportPreview();
    await refreshStatus();
    await loadFlags();
    if (state.tab === 'layers') await loadLayers();
  } catch (err) {
    toast(err.message, true);
    if (btn) btn.disabled = false;
  }
}

function loadImportFile(file) {
  if (!file) return;
  const name = String(file.name || '');
  if (file.size > 2 * 1024 * 1024 - 2048) {
    toast('That file is too large (2 MB max)', true);
    return;
  }
  const reader = new FileReader();
  reader.onload = () => {
    $('#import-text').value = String(reader.result || '');
    $('#import-file-name').textContent = name;
    state.importTarget = 'pins';
    previewImport();
  };
  reader.onerror = () => toast('Could not read that file', true);
  reader.readAsText(file);
}

function clearImport() {
  state.importSeq += 1;
  $('#import-text').value = '';
  const fileInput = $('#import-file');
  if (fileInput) fileInput.value = '';
  $('#import-file-name').textContent = '';
  state.importPreview = null;
  state.importError = '';
  state.importTarget = 'pins';
  state.importLayerName = '';
  state.importLayerDesc = '';
  renderImportPreview();
}

// ---------------------------------------------------------------- network
function updateNetwork() {
  const s = state.status;
  if (!s) return;
  const st = s.proxy.stats || {};
  const base = s.upstream && s.upstream['PCDesktopClient'] ? s.upstream['PCDesktopClient'] : null;
  const roblox = s.roblox || { count: 0, bundles: [] };
  const patched = (roblox.bundles || []).filter((b) => b.patched).length;
  const cards = [
    ['capture', s.active ? 'running' : 'stopped', s.mode + ' mode'],
    ['listen', (s.proxy.host || '127.0.0.1') + ':' + (s.proxy.port || '\u2014'), s.proxy.ipv6 ? 'ipv4 + ipv6' : 'ipv4 only'],
    ['hosts', s.mode === 'hosts' ? (s.hosts.active ? 'active' : 'inactive') : 'n/a', s.mode === 'hosts' ? s.hosts.path : 'explicit proxy mode'],
    ['intercepted', (st.intercepted || 0).toLocaleString(), (st.forwarded || 0).toLocaleString() + ' forwarded, ' + (st.tunneled || 0).toLocaleString() + ' tunneled'],
    ['errors', (st.errors || 0).toLocaleString(), (st.tls_failures || 0).toLocaleString() + ' TLS handshake failures'],
    ['traffic', formatBytes(st.bytes_out || 0) + ' out', formatBytes(st.bytes_in || 0) + ' in'],
    ['baseline', base && base.loaded ? base.count.toLocaleString() + ' flags' : 'not loaded', base && base.loaded ? Math.round(base.age_seconds) + 's old' : 'click Refresh baseline'],
    ['roblox', roblox.count + ' install' + (roblox.count === 1 ? '' : 's'), patched + ' patched with the Fluorite CA'],
  ];
  $('#net-stats').innerHTML = cards
    .map((card) => '<div class="stat"><div class="k">' + esc(card[0]) + '</div><div class="v">' + esc(card[1]) + '</div><div class="s">' + esc(card[2]) + '</div></div>')
    .join('');
  $('#net-upstream').textContent = base && base.last_error ? 'last baseline error: ' + base.last_error : '';
}

async function pollLogs() {
  try {
    const data = await api('/api/logs?since=' + state.logCursor);
    if (data.cursor >= state.logCursor) state.logCursor = data.cursor;
    if (data.entries.length) appendLogs(data.entries);
  } catch (err) {
    // dashboard connection errors are shown in the header
  }
}

function appendLogs(entries) {
  const pre = $('#log');
  const follow = $('#log-follow').checked;
  const fragment = document.createDocumentFragment();
  for (const entry of entries) {
    const line = document.createElement('div');
    line.className = 'l-' + entry.level;
    const time = new Date(entry.t * 1000).toLocaleTimeString([], { hour12: false });
    line.textContent = time + '  ' + String(entry.level).padEnd(5) + '  ' + entry.msg;
    fragment.appendChild(line);
  }
  pre.appendChild(fragment);
  while (pre.childElementCount > 400) pre.removeChild(pre.firstChild);
  if (follow) pre.scrollTop = pre.scrollHeight;
}

function renderChecks(container, checks) {
  container.innerHTML = checks
    .map((check) => {
      const skipped = !!check.skip;
      const cls = skipped ? 'skip' : check.ok ? 'ok' : 'fail';
      const label = skipped ? 'SKIP' : check.ok ? 'PASS' : 'FAIL';
      const hint = check.hint && !check.ok && !skipped ? '<div class="r-hint">' + esc(check.hint) + '</div>' : '';
      return (
        '<div class="result"><span class="badge ' + cls + '">' + label + '</span>' +
        '<div><div class="r-name">' + esc(check.name) + '</div>' +
        '<div class="r-detail">' + esc(check.detail || '') + '</div>' + hint + '</div></div>'
      );
    })
    .join('');
}

async function runDoctor() {
  const btn = $('#btn-doctor');
  btn.disabled = true;
  $('#doctor-summary').textContent = 'running\u2026';
  try {
    const data = await api('/api/doctor');
    renderChecks($('#doctor-results'), data.checks);
    const failed = data.checks.filter((c) => !c.ok && !c.skip).length;
    $('#doctor-summary').textContent = failed ? failed + ' check' + (failed === 1 ? '' : 's') + ' failed' : 'all checks passed';
  } catch (err) {
    $('#doctor-results').innerHTML = '';
    $('#doctor-summary').textContent = 'could not run checks';
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function refreshBaseline(button) {
  const btn = button || $('#btn-refresh');
  if (btn) btn.disabled = true;
  try {
    const result = await api('/api/refresh', { method: 'POST', body: {} });
    toast(result.ok ? 'Baseline refreshed' : 'Refresh failed \u2014 see traffic log', !result.ok);
    await refreshStatus();
    if (result.ok) await loadFlags();
    return result.ok;
  } catch (err) {
    toast(err.message, true);
    return false;
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ---------------------------------------------------------------- events
function bindEvents() {
  $$('.tab').forEach((btn) => btn.addEventListener('click', () => switchTab(btn.dataset.tab)));
  document.addEventListener('click', (ev) => {
    const nav = ev.target.closest('[data-goto]');
    if (nav) {
      ev.preventDefault();
      switchTab(nav.dataset.goto);
    }
  });

  $('#btn-start').addEventListener('click', () => startCapture($('#btn-start')));
  $('#btn-stop').addEventListener('click', () => stopCapture($('#btn-stop')));
  $('#setup-start').addEventListener('click', () => startCapture($('#setup-start')));
  $('#setup-refresh').addEventListener('click', () => refreshBaseline($('#setup-refresh')));
  $('#theme-select').addEventListener('change', (ev) => applyTheme(ev.target.value));

  // Recording plus focused-dashboard fallback for shortcuts the OS listener
  // could not register. Registered shortcuts are handled by the backend only.
  document.addEventListener('keydown', async (ev) => {
    if (state.recording) {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        ev.stopPropagation();
        cancelRecording();
        return;
      }
      const pressed = comboFromEvent(ev);
      if (!pressed) {
        if (!isModifierKey(ev.key)) {
          ev.preventDefault();
          ev.stopPropagation();
        }
        return;
      }
      ev.preventDefault();
      ev.stopPropagation();
      const rec = state.recording;
      state.recording = null;
      if (rec.mode === 'form') {
        state.kbPending = pressed;
        updateKeybindRecorderUi();
      } else if (rec.mode === 'editor') {
        await addKeybind(rec.flag, pressed.combo, pressed.label);
        if (state.detail) renderEditor();
      }
      return;
    }
    if (ev.repeat) return;
    const target = ev.target;
    const tag = (target && target.tagName) || '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (target && target.isContentEditable)) return;
    const pressed = comboFromEvent(ev);
    if (!pressed) return;
    const bind = keybindForCombo(pressed.combo);
    if (!bind) return;
    ev.preventDefault();
    if (state.hotkeyGlobal && state.hotkeyGlobal.active && bind.registered) return;
    await toggleFlag(bind.flag);
  }, true);

  $('#keybind-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const flag = $('#kb-flag').value.trim();
    if (!validFlagName(flag)) {
      toast('Flag names must start with a letter and use letters, digits or underscores', true);
      $('#kb-flag').focus();
      return;
    }
    if (!state.kbPending) {
      toast('Record a shortcut first', true);
      startRecording('form');
      return;
    }
    if (await addKeybind(flag, state.kbPending.combo, state.kbPending.label)) {
      $('#kb-flag').value = '';
      state.kbPending = null;
      updateKeybindRecorderUi();
    }
  });
  $('#kb-record').addEventListener('click', () => {
    if (state.recording && state.recording.mode === 'form') cancelRecording();
    else startRecording('form');
  });
  $('#keybind-list').addEventListener('click', async (ev) => {
    const btn = ev.target.closest('[data-kb-act]');
    if (!btn) return;
    const row = btn.closest('[data-kb-index]');
    const item = state.keybinds[Number(row && row.dataset.kbIndex)];
    if (!item) return;
    if (btn.dataset.kbAct === 'remove') {
      await removeKeybind(item.flag);
    } else if (btn.dataset.kbAct === 'toggle') {
      await toggleFlag(item.flag);
    }
  });
  $('#btn-copy-json').addEventListener('click', copyVisibleJson);

  const loadFlagsDebounced = debounce(() => {
    state.page = 1;
    loadFlags();
  }, 160);
  const suggestDebounced = debounce(fetchCatalogSuggestions, 110);

  $('#flag-search').addEventListener('input', () => {
    state.query = $('#flag-search').value;
    loadFlagsDebounced();
    suggestDebounced();
  });
  $('#flag-search').addEventListener('focus', () => {
    if (state.query.trim()) fetchCatalogSuggestions();
  });
  $('#flag-search').addEventListener('keydown', (ev) => {
    const pop = $('#search-pop');
    const open = pop && !pop.classList.contains('hidden');
    if (ev.key === 'ArrowDown' && open) {
      ev.preventDefault();
      highlightSuggestion(1);
    } else if (ev.key === 'ArrowUp' && open) {
      ev.preventDefault();
      highlightSuggestion(-1);
    } else if (ev.key === 'Enter' && open) {
      if (state.suggestions.length) {
        ev.preventDefault();
        chooseSuggestion(state.suggestIndex >= 0 ? state.suggestIndex : 0);
      }
    } else if (ev.key === 'Escape') {
      closeSearchPop();
    }
  });
  $('#search-pop').addEventListener('click', async (ev) => {
    if (ev.target.closest('[data-sp-refresh]')) {
      ev.preventDefault();
      if (await refreshBaseline(ev.target.closest('[data-sp-refresh]'))) fetchCatalogSuggestions();
      return;
    }
    const item = ev.target.closest('.sp-item');
    if (item) chooseSuggestion(Number(item.dataset.idx));
  });
  document.addEventListener('click', (ev) => {
    if (!ev.target.closest('#search-wrap')) closeSearchPop();
  });
  document.addEventListener('keydown', (ev) => {
    if (ev.key !== '/' || ev.ctrlKey || ev.metaKey || ev.altKey) return;
    const tag = (ev.target && ev.target.tagName) || '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (ev.target && ev.target.isContentEditable)) return;
    ev.preventDefault();
    if (state.tab !== 'flags') switchTab('flags');
    $('#flag-search').focus();
  });

  $('#flag-filter').addEventListener('change', () => {
    state.filter = $('#flag-filter').value;
    state.page = 1;
    loadFlags();
  });
  $('#flag-channel').addEventListener('change', () => {
    state.channel = $('#flag-channel').value;
    state.page = 1;
    state.detail = null;
    state.selected = null;
    renderEditor();
    loadFlags();
    if (state.query.trim()) fetchCatalogSuggestions();
  });
  $('#page-prev').addEventListener('click', () => {
    if (state.page > 1) {
      state.page -= 1;
      loadFlags();
    }
  });
  $('#page-next').addEventListener('click', () => {
    if (state.page < state.pages) {
      state.page += 1;
      loadFlags();
    }
  });
  $('#btn-clear-pins').addEventListener('click', async () => {
    if (!confirm('Clear every pinned flag and removal? Layers are kept.')) return;
    try {
      await api('/api/flags/clear', { method: 'POST', body: {} });
      toast('Pins cleared');
      state.detail = null;
      state.selected = null;
      renderEditor();
      await loadFlags();
    } catch (err) {
      toast(err.message, true);
    }
  });

  $('#flag-rows').addEventListener('click', async (ev) => {
    const copyBtn = ev.target.closest('[data-copy-flag]');
    if (copyBtn) {
      const item = state.flagItems.find((entry) => entry.name === copyBtn.dataset.copyFlag);
      await copyFlagJson(copyBtn.dataset.copyFlag, item ? item.value : '');
      return;
    }
    const actionBtn = ev.target.closest('[data-action]');
    if (actionBtn) {
      const action = actionBtn.dataset.action;
      if (action === 'start-capture') await startCapture(actionBtn);
      else if (action === 'refresh-baseline') await refreshBaseline(actionBtn);
      else if (action === 'focus-search') $('#flag-search').focus();
      else if (action === 'clear-filters') {
        state.query = '';
        state.filter = 'all';
        state.page = 1;
        $('#flag-search').value = '';
        $('#flag-filter').value = 'all';
        closeSearchPop();
        await loadFlags();
      }
      return;
    }
    const row = ev.target.closest('tr[data-name]');
    if (row) openFlag(row.dataset.name);
  });

  $('#editor').addEventListener('click', (ev) => {
    const btn = ev.target.closest('button');
    if (!btn) return;
    const map = {
      'ed-save': 'save',
      'ed-toggle': 'toggle',
      'ed-unpin': 'unpin',
      'ed-delete': 'delete',
      'ed-restore': 'restore',
      'ed-true': 'true',
      'ed-false': 'false',
      'ed-copy': 'copy',
      'ed-bind': 'bind',
      'ed-unbind': 'unbind',
      'ed-close': 'close',
    };
    if (map[btn.id]) editorAction(map[btn.id]);
  });
  $('#editor').addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter' && ev.target && ev.target.id === 'ed-value') {
      ev.preventDefault();
      editorAction('save');
    }
  });

  $('#layer-list').addEventListener('click', (ev) => {
    if (ev.target.closest('[data-layer-focus]')) {
      const nameInput = $('#new-layer-name');
      if (nameInput) {
        nameInput.focus();
        nameInput.scrollIntoView({ block: 'nearest' });
      }
      return;
    }
    const btn = ev.target.closest('button[data-act]');
    if (!btn) return;
    const layerEl = btn.closest('.layer');
    if (layerEl) layerAction(layerEl, btn.dataset.act);
  });
  $('#layer-list').addEventListener('change', async (ev) => {
    if (!ev.target.classList.contains('layer-toggle')) return;
    const layerEl = ev.target.closest('.layer');
    if (!layerEl) return;
    try {
      await api('/api/layers/' + encodeURIComponent(layerEl.dataset.id) + '/toggle', {
        method: 'POST',
        body: { enabled: ev.target.checked },
      });
      await loadLayers();
    } catch (err) {
      toast(err.message, true);
    }
  });
  $('#layer-create').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const name = $('#new-layer-name').value.trim();
    if (!name) return;
    const body = {
      name,
      description: $('#new-layer-desc').value.trim(),
      from_pins: $('#new-layer-from-pins').checked,
    };
    const text = $('#new-layer-text').value;
    if (text.trim()) body.text = text;
    try {
      await api('/api/layers', { method: 'POST', body });
      toast('Layer created');
      $('#layer-create').reset();
      await loadLayers();
    } catch (err) {
      toast(err.message, true);
    }
  });

  // import tab
  const previewDebounced = debounce(previewImport, 200);
  $('#import-text').addEventListener('input', previewDebounced);
  $('#import-example').addEventListener('click', () => {
    $('#import-text').value = IMPORT_EXAMPLE;
    $('#import-file-name').textContent = 'example';
    state.importTarget = 'pins';
    const fileInput = $('#import-file');
    if (fileInput) fileInput.value = '';
    previewImport();
    $('#import-text').focus();
  });
  $('#import-clear').addEventListener('click', clearImport);
  $('#import-file').addEventListener('change', (ev) => {
    const file = ev.target.files && ev.target.files[0];
    if (file) loadImportFile(file);
  });
  const pasteCard = $('#paste-card');
  const stopDropEvent = (ev) => {
    ev.preventDefault();
    ev.stopPropagation();
  };
  pasteCard.addEventListener('dragenter', (ev) => {
    stopDropEvent(ev);
    pasteCard.classList.add('dragover');
  });
  pasteCard.addEventListener('dragover', (ev) => {
    stopDropEvent(ev);
    pasteCard.classList.add('dragover');
  });
  pasteCard.addEventListener('dragleave', (ev) => {
    if (ev.target === pasteCard) pasteCard.classList.remove('dragover');
  });
  pasteCard.addEventListener('drop', (ev) => {
    stopDropEvent(ev);
    pasteCard.classList.remove('dragover');
    const file = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
    if (file) {
      loadImportFile(file);
      return;
    }
    const text = ev.dataTransfer ? ev.dataTransfer.getData('text/plain') : '';
    if (text) {
      $('#import-text').value = text;
      state.importTarget = 'pins';
      previewImport();
    }
  });
  $('#import-preview').addEventListener('click', (ev) => {
    if (ev.target.closest('#import-run')) runImport();
  });
  $('#import-preview').addEventListener('change', (ev) => {
    if (ev.target && ev.target.name === 'import-target') {
      state.importTarget = ev.target.value;
      const fields = $('#import-layer-fields');
      if (fields) fields.classList.toggle('hidden', state.importTarget !== 'layer');
      if (state.importTarget === 'layer' && $('#import-layer-name')) $('#import-layer-name').focus();
    }
  });
  $('#import-preview').addEventListener('input', (ev) => {
    if (ev.target && ev.target.id === 'import-layer-name') state.importLayerName = ev.target.value;
    if (ev.target && ev.target.id === 'import-layer-desc') state.importLayerDesc = ev.target.value;
  });

  $('#btn-refresh').addEventListener('click', () => refreshBaseline($('#btn-refresh')));
  $('#btn-trust').addEventListener('click', async () => {
    try {
      const data = await api('/api/trust', { method: 'POST', body: {} });
      const ok = (data.results || []).filter((r) => r.ok).length;
      toast('Patched ' + ok + ' Roblox bundle' + (ok === 1 ? '' : 's'));
      await refreshStatus();
    } catch (err) {
      toast(err.message, true);
    }
  });
  $('#btn-selftest').addEventListener('click', async () => {
    const btn = $('#btn-selftest');
    const box = $('#selftest-result');
    btn.disabled = true;
    box.classList.remove('hidden');
    box.innerHTML = '<div class="result"><span class="badge skip">RUN</span><div class="r-detail">running self-test\u2026</div></div>';
    try {
      const data = await api('/api/selftest', { method: 'POST', body: {} });
      renderChecks(box, data.checks);
      toast(data.ok ? 'Self-test passed' : 'Self-test found problems', !data.ok);
    } catch (err) {
      box.innerHTML = '';
      toast(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });
  $('#btn-doctor').addEventListener('click', runDoctor);
}

async function init() {
  applyTheme(loadTheme());
  bindEvents();
  renderImportPreview();
  renderKeybinds();
  await Promise.all([refreshStatus(), loadKeybinds()]);
  await loadFlags();
  setInterval(refreshStatus, 2000);
  setInterval(() => {
    if (state.tab === 'network') pollLogs();
  }, 1000);
}

init();
