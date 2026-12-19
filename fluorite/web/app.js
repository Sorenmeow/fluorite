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
  config: null,
  theme: 'light',
  logCursor: 0,
};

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
  toastTimer = setTimeout(() => el.classList.remove('show'), 3000);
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

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast('Copied to clipboard');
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
      toast('Copied to clipboard');
    } catch (err2) {
      toast('Could not copy value', true);
    } finally {
      document.body.removeChild(ta);
    }
  }
}

// ---------------------------------------------------------------- stack stats
function renderStackStats() {
  const store = state.status && state.status.store;
  if (!store) return;
  const parts = [
    'pins: ' + (store.pins_enabled || 0) + '/' + store.pins + ' enabled',
    'layers: ' + (store.layers_enabled || 0) + '/' + store.layers + ' enabled',
    'removed: ' + (store.deleted || 0),
  ];
  $('#stack-stats').textContent = parts.join('  ·  ');
}

// ---------------------------------------------------------------- tabs
async function switchTab(name) {
  state.tab = name;
  $$('.tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === name));
  $$('.panel').forEach((p) => p.classList.toggle('active', p.id === 'tab-' + name));
  if (name === 'flags') loadFlags();
  if (name === 'layers') loadLayers();
  if (name === 'network') {
    await loadConfig();
    renderConfig();
    updateNetwork();
    pollLogs();
  }
  if (name === 'doctor') runDoctor();
}

// ---------------------------------------------------------------- status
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
    if (state.tab === 'network') updateNetwork();
  } catch (err) {
    $('#status-dot').classList.add('err');
    $('#status-text').textContent = 'dashboard disconnected';
  }
  renderStackStats();
}

// ---------------------------------------------------------------- config
async function loadConfig() {
  try {
    state.config = await api('/api/config');
  } catch (err) {
    state.config = null;
  }
}

function renderConfig() {
  const c = state.config;
  const el = $('#net-config');
  if (!c) {
    el.innerHTML = '<div class="muted small">Configuration unavailable.</div>';
    return;
  }
  const rows = [
    ['Mode', c.mode],
    ['Proxy listen', (c.listen_host || '127.0.0.1') + ':' + (c.proxy_port || '\u2014')],
    ['Hosts listen', (c.listen_host || '127.0.0.1') + ':' + (c.listen_port || '\u2014') + (c.listen_ipv6 ? ' (ipv4 + ipv6)' : ' (ipv4 only)')],
    ['Web dashboard', (c.web_host || '127.0.0.1') + ':' + (c.web_port || '\u2014')],
    ['Auto dynamic reload', c.auto_dynamic_reload ? 'on' : 'off'],
    ['Dynamic reload flag', c.dynamic_reload_flag || '\u2014'],
    ['Auto refresh baseline', c.auto_refresh_baseline ? 'on' : 'off'],
    ['Baseline TTL', c.upstream_ttl_seconds + ' s'],
    ['Max log entries', c.max_log_entries],
    ['Repatch interval', c.repatch_interval_seconds + ' s'],
    ['Keep-alive timeout', c.keep_alive_timeout + ' s'],
    ['Intercept hosts', (c.intercept_hosts || []).join(', ')],
    ['Administrator', c.admin ? 'yes' : 'no'],
  ];
  el.innerHTML = rows
    .map((row) => '<div class="config-card"><div class="k">' + esc(row[0]) + '</div><div class="v">' + esc(row[1]) + '</div></div>')
    .join('');
}

// ---------------------------------------------------------------- theme
function applyTheme() {
  document.documentElement.dataset.theme = state.theme;
  const select = $('#theme-select');
  if (select) select.value = state.theme;
}

function loadTheme() {
  try {
    const saved = localStorage.getItem('fluorite-theme');
    if (saved && ['light', 'dark', 'fluorite', 'fluorite-dark'].includes(saved)) {
      state.theme = saved;
    }
  } catch (err) {
    // localStorage unavailable; keep default
  }
  applyTheme();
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
  if (!data.items.length) {
    tbody.innerHTML = '<tr><td colspan="3" class="muted" style="padding:18px;text-align:center">No flags match.</td></tr>';
  } else {
    tbody.innerHTML = data.items
      .map((item) => {
        const empty = item.deleted || item.value === '';
        const shown = item.deleted ? '\u2014' : item.value === '' ? '(empty)' : truncate(item.value, 80);
        return (
          '<tr data-name="' + esc(item.name) + '"' + (item.name === state.selected ? ' class="selected"' : '') + '>' +
          '<td class="f-name">' + esc(item.name) + '</td>' +
          '<td class="f-value' + (empty ? ' empty' : '') + '" title="' + esc(item.value) + '">' +
          '<span class="v-text">' + esc(shown) + '</span>' +
          '<button class="btn copy" data-value="' + esc(item.value) + '" title="Copy value">⎘</button>' +
          '</td>' +
          '<td>' + sourceTag(item) + '</td>' +
          '</tr>'
        );
      })
      .join('');
  }
  $('#flag-count').textContent = data.total.toLocaleString() + ' flags';
  $('#page-label').textContent = 'page ' + data.page + ' of ' + data.pages;
  $('#page-prev').disabled = data.page <= 1;
  $('#page-next').disabled = data.page >= data.pages;
}

async function loadFlags() {
  const params = new URLSearchParams({
    query: state.query,
    filter: state.filter,
    page: String(state.page),
    per_page: String(state.perPage),
    channel: state.channel,
  });
  try {
    const data = await api('/api/flags?' + params.toString());
    state.pages = data.pages;
    if (data.page > data.pages) {
      state.page = data.pages;
      return loadFlags();
    }
    renderChannelSelect(data.channels);
    renderFlags(data);
  } catch (err) {
    toast(err.message, true);
  }
}

function renderEditor() {
  const el = $('#editor');
  const d = state.detail;
  if (!d) {
    el.innerHTML = '<div class="editor-empty muted small">Select a flag to edit it.</div>';
    return;
  }
  const baseline = d.in_baseline ? '<code>' + esc(truncate(d.baseline, 160)) + '</code>' : '<span class="muted">not in baseline</span>';
  const inputValue = d.pin ? d.value : (d.deleted ? '' : d.value);
  let actions = '<button class="btn primary" id="ed-save" type="button">Pin value</button>';
  if (d.pin) {
    actions += '<button class="btn" id="ed-toggle" type="button">' + (d.pin_enabled ? 'Disable pin' : 'Enable pin') + '</button>';
    actions += '<button class="btn" id="ed-unpin" type="button">Unpin</button>';
  }
  actions += d.deleted
    ? '<button class="btn" id="ed-restore" type="button">Restore</button>'
    : '<button class="btn danger" id="ed-delete" type="button">Remove from payload</button>';
  const boolButtons = d.type === 'bool'
    ? '<button class="btn small" id="ed-true" type="button">True</button><button class="btn small" id="ed-false" type="button">False</button>'
    : '';
  const layers = d.layers && d.layers.length
    ? '<div class="flag-layers">in layers: ' + d.layers.map((n) => '<span class="tag layer">' + esc(n) + '</span>').join(' ') + '</div>'
    : '';
  el.innerHTML =
    '<button class="close" id="ed-close" type="button" title="Close">\u00d7</button>' +
    '<h3>' + esc(d.name) + '</h3>' +
    '<div class="meta">baseline: ' + baseline + '<br>type: ' + esc(d.type) + ' \u00b7 value from: ' + esc(d.source) + '</div>' +
    '<label for="ed-value">Pinned value</label>' +
    '<div class="value-row"><input id="ed-value" class="input" value="' + esc(inputValue) + '" spellcheck="false" autocomplete="off">' + boolButtons +
    '<button class="btn copy" id="ed-copy" type="button" title="Copy value">⎘</button></div>' +
    '<div class="actions">' + actions + '</div>' +
    '<div class="hint">Pins override layers and the live baseline. Roblox picks the change up on its next settings fetch.</div>' +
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
    } else if (action === 'close') {
      state.selected = null;
      state.detail = null;
      renderEditor();
      $$('#flag-rows tr[data-name]').forEach((tr) => tr.classList.remove('selected'));
      return;
    } else if (action === 'copy') {
      const input = $('#ed-value');
      if (input) copyText(input.value);
      return;
    }
    await openFlag(d.name);
    loadFlags();
  } catch (err) {
    toast(err.message, true);
  }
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
    list.innerHTML = '<div class="empty-box">No layers yet. Create one below.</div>';
    return;
  }
  list.innerHTML = state.layers
    .map((layer, index) => {
      const editing = state.editingLayer === layer.id;
      const editingBody = editing
        ? '<div class="layer-body">' +
          '<div class="row"><label class="muted small">Name</label><span class="spacer"></span><input class="input grow" id="layer-name" value="' + esc(layer.name) + '" maxlength="80"></div>' +
          '<div class="row"><label class="muted small">Description</label><span class="spacer"></span><input class="input grow" id="layer-desc" value="' + esc(layer.description || '') + '" maxlength="500"></div>' +
          '<textarea class="input mono" id="layer-text" spellcheck="false">' + esc(formatFlags(layer.flags)) + '</textarea>' +
          '<div class="row"><span class="muted small">NAME = VALUE per line, # for comments</span><span class="spacer"></span>' +
          '<button class="btn primary small" data-act="save" type="button">Save layer</button></div></div>'
        : '';
      return (
        '<div class="layer' + (layer.enabled ? '' : ' off') + '" data-id="' + esc(layer.id) + '">' +
        '<div class="layer-top">' +
        '<label class="check"><input type="checkbox" class="layer-toggle"' + (layer.enabled ? ' checked' : '') + '></label>' +
        '<span class="layer-name">' + esc(layer.name) + '</span>' +
        '<span class="muted small">' + layer.count + ' flag' + (layer.count === 1 ? '' : 's') + '</span>' +
        (layer.description ? '<span class="layer-desc">\u2014 ' + esc(layer.description) + '</span>' : '') +
        '<span class="layer-actions">' +
        '<button class="btn small" data-act="up" type="button"' + (index === 0 ? ' disabled' : '') + '>Up</button>' +
        '<button class="btn small" data-act="down" type="button"' + (index === state.layers.length - 1 ? ' disabled' : '') + '>Down</button>' +
        '<button class="btn small" data-act="top" type="button"' + (index === state.layers.length - 1 ? ' disabled' : '') + '>Top</button>' +
        '<button class="btn small" data-act="bottom" type="button"' + (index === 0 ? ' disabled' : '') + '>Bottom</button>' +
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
    if (act === 'up' || act === 'down' || act === 'top' || act === 'bottom') {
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
      const name = $('#layer-name', layerEl).value.trim();
      const description = $('#layer-desc', layerEl).value.trim();
      if (!name) { toast('Layer name is required', true); return; }
      await api(base, { method: 'PUT', body: { name, description, text } });
      toast('Layer saved');
      await loadLayers();
    }
  } catch (err) {
    toast(err.message, true);
  }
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
    const level = $('#log-level').value;
    const entries = level ? data.entries.filter((e) => e.level === level) : data.entries;
    if (entries.length) appendLogs(entries);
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

// ---------------------------------------------------------------- events
function bindEvents() {
  $$('.tab').forEach((btn) => btn.addEventListener('click', () => switchTab(btn.dataset.tab)));

  $('#btn-start').addEventListener('click', async () => {
    const btn = $('#btn-start');
    btn.disabled = true;
    try {
      await api('/api/capture/start', { method: 'POST', body: {} });
      toast('Capture started');
      await refreshStatus();
    } catch (err) {
      toast(err.message, true);
      btn.disabled = false;
    }
  });

  $('#btn-stop').addEventListener('click', async () => {
    $('#btn-stop').disabled = true;
    try {
      await api('/api/capture/stop', { method: 'POST', body: {} });
      toast('Capture stopped');
      await refreshStatus();
    } catch (err) {
      toast(err.message, true);
      await refreshStatus();
    }
  });

  $('#flag-search').addEventListener(
    'input',
    debounce(() => {
      state.query = $('#flag-search').value;
      state.page = 1;
      loadFlags();
    }, 160)
  );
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

  $('#btn-new-pin').addEventListener('click', async () => {
    const input = $('#new-pin-name');
    const name = input.value.trim();
    if (!name) { toast('Enter a flag name', true); input.focus(); return; }
    let value = '';
    if ($('#new-pin-value').checked && state.detail && state.detail.in_baseline) {
      value = state.detail.baseline === null ? '' : String(state.detail.baseline);
    }
    try {
      await api('/api/flags/' + encodeURIComponent(name), { method: 'PUT', body: { value, enabled: true } });
      toast('Pin created: ' + name);
      input.value = '';
      state.selected = null;
      state.detail = null;
      renderEditor();
      await loadFlags();
    } catch (err) {
      toast(err.message, true);
    }
  });

  $('#flag-rows').addEventListener('click', (ev) => {
    const copy = ev.target.closest('.btn.copy');
    if (copy) {
      ev.stopPropagation();
      copyText(copy.dataset.value || '');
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
      'ed-copy': 'copy',
      'ed-true': 'true',
      'ed-false': 'false',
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

  $('#btn-refresh').addEventListener('click', async () => {
    const btn = $('#btn-refresh');
    btn.disabled = true;
    try {
      const result = await api('/api/refresh', { method: 'POST', body: {} });
      toast(result.ok ? 'Baseline refreshed' : 'Refresh failed — see traffic log', !result.ok);
      await refreshStatus();
    } catch (err) {
      toast(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });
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

  $('#btn-export').addEventListener('click', async () => {
    try {
      const res = await fetch('/api/export', { headers: { 'X-Fluorite': '1' } });
      if (!res.ok) throw new Error('export failed');
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'fluorite-stack.json';
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      toast('Stack exported');
    } catch (err) {
      toast(err.message, true);
    }
  });

  $('#btn-import').addEventListener('click', async () => {
    const file = $('#import-file').files[0];
    if (!file) { toast('Choose a JSON file first', true); return; }
    try {
      const text = await file.text();
      const data = JSON.parse(text);
      const merge = $('#import-merge').checked;
      const result = await api('/api/import', { method: 'POST', body: { data, merge } });
      toast('Imported: ' + result.imported_pins + ' pins, ' + result.imported_layers + ' layers, ' + result.imported_deleted + ' removals');
      $('#import-file').value = '';
      state.detail = null;
      state.selected = null;
      renderEditor();
      await loadFlags();
      await loadLayers();
    } catch (err) {
      toast(err.message, true);
    }
  });

  $('#btn-log-clear').addEventListener('click', async () => {
    try {
      await api('/api/logs/clear', { method: 'POST', body: {} });
      state.logCursor = 0;
      $('#log').innerHTML = '';
      toast('Log cleared');
    } catch (err) {
      toast(err.message, true);
    }
  });
  $('#log-level').addEventListener('change', pollLogs);
  $('#log-follow').addEventListener('change', pollLogs);
  $('#theme-select').addEventListener('change', () => {
    state.theme = $('#theme-select').value;
    try {
      localStorage.setItem('fluorite-theme', state.theme);
    } catch (err) {
      // localStorage unavailable
    }
    applyTheme();
  });
}

async function init() {
  loadTheme();
  bindEvents();
  await refreshStatus();
  await loadFlags();
  setInterval(refreshStatus, 2000);
  setInterval(() => {
    if (state.tab === 'network') pollLogs();
  }, 1000);
}

init();
