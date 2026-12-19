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

// ---------------------------------------------------------------- tabs
function switchTab(name) {
  state.tab = name;
  $$('.tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === name));
  $$('.panel').forEach((p) => p.classList.toggle('active', p.id === 'tab-' + name));
  if (name === 'flags') loadFlags();
  if (name === 'layers') loadLayers();
  if (name === 'network') {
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
          '<td class="f-value' + (empty ? ' empty' : '') + '" title="' + esc(item.value) + '">' + esc(shown) + '</td>' +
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
    '<div class="value-row"><input id="ed-value" class="input" value="' + esc(inputValue) + '" spellcheck="false" autocomplete="off">' + boolButtons + '</div>' +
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
          '<textarea class="input mono" id="layer-text" spellcheck="false">' + esc(formatFlags(layer.flags)) + '</textarea>' +
          '<div class="row"><span class="muted small">NAME = VALUE per line, # for comments</span><span class="spacer"></span>' +
          '<button class="btn primary small" data-act="save" type="button">Save flags</button></div></div>'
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

  $('#flag-rows').addEventListener('click', (ev) => {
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
}

async function init() {
  bindEvents();
  await refreshStatus();
  await loadFlags();
  setInterval(refreshStatus, 2000);
  setInterval(() => {
    if (state.tab === 'network') pollLogs();
  }, 1000);
}

init();
