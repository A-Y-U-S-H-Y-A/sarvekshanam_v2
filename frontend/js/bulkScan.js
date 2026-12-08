'use strict';

/* ── Bulk Scan module ─────────────────────────────────────────────────────── */

const BulkScan = (() => {
  let _sessions = [];
  let _groupedSessions = {};
  let _allModules = [];
  let _currentGroupId = null;
  let _currentPage = 1;
  const PAGE_SIZE = 10;

  

  async function init() {
    await loadModuleCheckboxes();
    await loadRunners();
    updateCountBadge();
    WsClient.on('SCAN_UPDATE', (msg) => _onBulkUpdate(msg.session));
    WsClient.on('MODULES_UPDATE', () => {
      loadModuleCheckboxes();
      loadRunners();
    });
  }

  async function loadRunners() {
    try {
      const data = await API.runners.list();
      const select = document.getElementById('bulk-runner-select');
      if (select) {
        const val = select.value;
        select.innerHTML = '<option value="">Auto (Queue)</option>' + 
          data.map(r => `<option value="${Utils.escHtml(r.id)}">${Utils.escHtml(r.name)} (${Utils.escHtml(r.status)})</option>`).join('');
        if (val) select.value = val;
      }
    } catch(e) {
      console.error('Failed to load runners for BulkScan', e);
    }
  }

  // ── Module checkboxes ─────────────────────────────────────────────────────

  async function loadModuleCheckboxes() {
    const container = document.getElementById('bulk-modules');
    const checked = _checkedModules();
    try {
      const data = await API.modules.list();
      const all  = Object.values(data.categories).flat();
      _allModules = all;
      // Ticking a module adds its params, so a live mapping panel must rebuild.
      if (_uploadedFileData) _showMappingUI();
      container.innerHTML = all.map(m => `
        <label class="bulk-module-item ${checked.includes(m.id) ? 'selected' : ''}">
          <input type="checkbox" id="bulk-mod-${Utils.escHtml(m.id)}" value="${Utils.escHtml(m.id)}" onchange="this.parentElement.classList.toggle('selected', this.checked); BulkScan.updateCountBadge(); BulkScan.renderParams();" ${checked.includes(m.id) ? 'checked' : ''} />
          <div class="custom-checkbox">
            <svg viewBox="0 0 14 14" fill="none"><path d="M3 8L6 11L11 3.5" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"></path></svg>
          </div>
          <div style="display:flex;justify-content:space-between;align-items:center;width:100%;gap:8px;">
            ${Utils.escHtml(m.name)} 
            <span style="font-size:0.62rem;color:var(--fg-4);font-style:italic;font-weight:400;">${Utils.escHtml(m.category)}</span>
          </div>
        </label>
      `).join('');
      updateCountBadge();
    } catch (_loadErr) {
      container.innerHTML = '<p style="padding:12px;font-family:var(--font-mono);font-size:0.72rem;color:var(--fg-4);font-style:italic;">Failed to load modules.</p>';
    }
  }

  function _checkedModules() {
    return [...document.querySelectorAll('#bulk-modules input:checked')].map(el => el.value);
  }

  function _parseTargets() {
    const raw = document.getElementById('bulk-targets').value;
    return raw.split(/[\n,]+/).map(t => t.trim()).filter(Boolean);
  }

  function updateCountBadge() {
    const targets = _parseTargets().length;
    const mods    = _checkedModules().length;
    document.getElementById('bulk-count-badge').textContent = `${targets} target${targets !== 1 ? 's' : ''}, ${mods} module${mods !== 1 ? 's' : ''}`;
  }

  function addTarget(target, moduleId) {
    // Append target to textarea
    const ta  = document.getElementById('bulk-targets');
    ta.value  = ta.value ? ta.value.trimEnd() + '\n' + target : target;
    if (_mappedRows.length) _mappedRows = [];

    // Check module checkbox
    if (moduleId) {
      const cb = document.getElementById(`bulk-mod-${moduleId}`);
      if (cb) cb.checked = true;
    }

    updateCountBadge();
  }

  // ── File Upload & Mapping ─────────────────────────────────────────────────
  // _mappedRows is index-aligned with the textarea lines below, so duplicate
  // targets keep their own params (matching by URI would collapse them).
  let _uploadedFileData = null;
  let _mappedRows = [];

  const KIND_LABEL = {
    url: 'URL', ip: 'IP', cidr: 'CIDR', host: 'Host',
    number: 'Number', text: 'Text', empty: 'Empty'
  };

  async function handleFileUpload(event) {
    const file = event.target.files[0];
    if (!file) return;
    try {
      if (typeof showToast === 'undefined') throw new Error('Toast unavailable');
      showToast('Parsing file…');
      const data = await API.files.upload(file);
      _uploadedFileData = data;
      _mappedRows = [];
      _showMappingUI();
      showToast(data.truncated ? `Sheet truncated to ${data.rowCount} rows.` : `Loaded ${data.rowCount} rows.`);
    } catch (err) {
      if (typeof showToast !== 'undefined') showToast(`Upload failed: ${err.message}`, 'error');
      else alert(`Upload failed: ${err.message}`);
    }
    event.target.value = ''; // reset so re-picking the same file re-fires change
  }

  // Column label carries the detected kind + a sample so the user can tell
  // "IP" from "link" from "Port" without opening the sheet.
  function _colOption(h, profile, selected) {
    const p = profile?.[h];
    const kind = KIND_LABEL[p?.kind] || 'Text';
    const sample = p?.sample?.[0] ? ` — ${String(p.sample[0]).slice(0, 32)}` : '';
    const pct = p?.filled ? ` (${p.filled}/${p.distinct} distinct)` : '';
    return `<option value="${Utils.escHtml(h)}"${selected ? ' selected' : ''}>${Utils.escHtml(h)} · ${kind}${pct}${Utils.escHtml(sample)}</option>`;
  }

  function _colOptions(profile, headers, selected) {
    return `<option value="">-- None --</option>`
      + headers.map(h => _colOption(h, profile, h === selected)).join('');
  }

  // Best guess at the address column: prefer full URLs, then IPs, then hosts.
  function _guessTargetCol(headers, profile) {
    const rank = { url: 5, ip: 4, cidr: 3, host: 2, text: 1, number: 0, empty: 0 };
    let best = null, bestScore = -1;
    for (const h of headers) {
      const score = rank[profile?.[h]?.kind] ?? 0;
      if (score > bestScore) { bestScore = score; best = h; }
    }
    return bestScore > 0 ? best : '';
  }

  function _showMappingUI() {
    const data = _uploadedFileData;
    const section = document.getElementById('bulk-mapping-section');
    const container = document.getElementById('bulk-mapping-container');
    if (!section || !container) return;
    if (!data || !data.headers.length) return;

    const headers = data.headers;
    const profile = data.columnProfile || {};
    const targetCol = _guessTargetCol(headers, profile);

    const info = document.getElementById('bulk-map-fileinfo');
    if (info) {
      info.textContent = `${data.filename || 'file'} · ${data.rowCount ?? data.rows.length} rows · ${headers.length} cols`;
    }

    let html = `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
        <label style="font-size:0.75rem;color:var(--fg-2);white-space:nowrap;">Scan Address <span style="color:var(--accent-red)">*</span></label>
        <select id="map-col-target" class="select-styled" style="flex:1;font-size:0.75rem;" onchange="BulkScan.previewMapping()">
          <option value="">-- Select Column --</option>
          ${headers.map(h => _colOption(h, profile, h === targetCol)).join('')}
        </select>
      </div>
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
        <label style="font-size:0.75rem;color:var(--fg-2);white-space:nowrap;">If address repeats</label>
        <select id="map-dedup-mode" class="select-styled" style="flex:1;font-size:0.75rem;" onchange="BulkScan.previewMapping()">
          <option value="row">Scan every row (default)</option>
          <option value="target">One scan per unique address</option>
          <option value="target-port">One scan per unique address:port</option>
        </select>
      </div>
      <div id="map-port-row" class="hidden" style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
        <label style="font-size:0.75rem;color:var(--fg-2);white-space:nowrap;">Port column</label>
        <select id="map-col-port" class="select-styled" style="flex:1;font-size:0.75rem;" onchange="BulkScan.previewMapping()">
          ${_colOptions(profile, headers)}
        </select>
      </div>
    `;

    // One row per distinct (module, param) pair across the checked modules —
    // per-module so two modules sharing a param name stay independent.
    const checkedIds = _checkedModules();
    const modules = _allModules.filter(m => checkedIds.includes(m.id));
    const pairs = [];
    for (const m of modules) {
      for (const p of m.parameters || []) {
        if (p.name === 'target') continue;
        pairs.push({ moduleId: m.id, moduleName: m.name, name: p.name, type: p.type });
      }
    }

    if (pairs.length) {
      html += `<div style="font-size:0.68rem;color:var(--fg-4);margin-top:2px;">Extra values per row — only params declared by your selected modules appear here.</div>`;
      for (const pair of pairs) {
        html += `
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
            <label style="font-size:0.72rem;color:var(--fg-3);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:45%;" title="${Utils.escHtml(pair.moduleName)}">
              ${Utils.escHtml(pair.moduleName)} → ${Utils.escHtml(pair.name)}
            </label>
            <select class="select-styled map-col-param" data-module-id="${Utils.escHtml(pair.moduleId)}" data-param-name="${Utils.escHtml(pair.name)}"
                    style="flex:1;font-size:0.72rem;" onchange="BulkScan.previewMapping()">
              ${_colOptions(profile, headers)}
            </select>
          </div>`;
      }
    }

    container.innerHTML = html;
    section.classList.remove('hidden');
    previewMapping();
  }

  // Shared by the preview and apply paths so what you see is what runs.
  function _buildMappedRows() {
    const data = _uploadedFileData;
    if (!data) return { rows: [], stats: {} };
    const targetCol = document.getElementById('map-col-target')?.value;
    const dedupMode = document.getElementById('map-dedup-mode')?.value || 'row';
    const portCol  = document.getElementById('map-col-port')?.value;
    const portRow  = document.getElementById('map-port-row');

    if (portRow) {
      if (dedupMode === 'target-port') {
        portRow.classList.remove('hidden');
        if (!portCol) {
          const sel = portRow.querySelector('select');
          if (sel && !sel.value) {
            const numCol = data.headers.find(h => data.columnProfile?.[h]?.kind === 'number');
            sel.value = numCol || '';
          }
        }
      } else {
        portRow.classList.add('hidden');
      }
    }

    const mappings = {};
    document.querySelectorAll('.map-col-param').forEach(sel => {
      if (!sel.value) return;
      const modId = sel.getAttribute('data-module-id');
      if (!modId) return;
      (mappings[modId] ||= {})[sel.getAttribute('data-param-name')] = sel.value;
    });

    if (!targetCol) {
      return { rows: [], stats: { error: 'Select the column holding the address to scan.' } };
    }

    const seen = new Set();
    const rows = [];
    let invalid = 0, dupes = 0;

    for (const src of data.rows) {
      const uri = src[targetCol];
      if (_validateTarget(uri)) { invalid++; continue; }

      const port = dedupMode === 'target-port' && portCol ? (src[portCol] || '') : '';
      const key = dedupMode === 'row' ? `#${rows.length}`
        : dedupMode === 'target-port' ? `${uri}|${port}` : uri;
      if (seen.has(key)) { dupes++; continue; }
      seen.add(key);

      const params = {};
      for (const [modId, modParams] of Object.entries(mappings)) {
        const bag = {};
        for (const [pName, colName] of Object.entries(modParams)) {
          const v = src[colName];
          if (v !== undefined && v !== '') bag[pName] = v;
        }
        if (Object.keys(bag).length) params[modId] = bag;
      }
      rows.push({ uri, port, params });
    }

    return {
      rows,
      stats: { total: data.rows.length, invalid, dupes, kept: rows.length, dedupMode }
    };
  }

  // Only catches the shapes that are certainly wrong — a permissive check,
  // because modules accept CIDRs and bare hostnames too.
  function _validateTarget(v) {
    if (v === undefined || v === null || String(v).trim() === '') return 'empty';
    const s = String(v).trim();
    if (/\s/.test(s)) return 'contains spaces';
    if (/^https?:\/\//i.test(s)) {
      try { new URL(s); } catch { return 'not a valid URL'; }
      return null;
    }
    // bare host, IPv4, IPv4/CIDR, hostname:port
    if (/^\d{1,3}(\.\d{1,3}){3}(\/\d{1,2})?(:\d+)?$/.test(s)) return null;
    if (/^[a-z0-9._~:[\]@!$&'()*+,;=%-]+$/i.test(s) && (s.includes('.') || s.includes(':'))) return null;
    return 'not a valid host, IP or URL';
  }

  function previewMapping() {
    const { rows, stats } = _buildMappedRows();
    const summary = document.getElementById('bulk-map-summary');
    const wrap = document.getElementById('bulk-map-preview-wrap');
    const table = document.getElementById('bulk-map-preview');

    if (summary) {
      if (stats.error) {
        summary.innerHTML = `<span style="color:var(--accent-red);">${Utils.escHtml(stats.error)}</span>`;
      } else {
        const dupNote = stats.dupes ? ` · ${stats.dupes} duplicate row${stats.dupes !== 1 ? 's' : ''} collapsed` : '';
        const invNote = stats.invalid ? ` · <span style="color:var(--accent-red);">${stats.invalid} invalid</span>` : '';
        summary.innerHTML = `<span style="color:var(--accent-green);">${stats.kept}</span> scan${stats.kept !== 1 ? 's' : ''} will be created from ${stats.total} rows${dupNote}${invNote}`;
      }
    }

    if (!wrap || !table) return;
    const preview = rows.slice(0, 20);
    if (!preview.length) { wrap.classList.add('hidden'); table.innerHTML = ''; return; }
    wrap.classList.remove('hidden');

    const paramCols = [];
    preview.forEach(r => {
      Object.entries(r.params).forEach(([modId, bag]) => {
        Object.keys(bag).forEach(pName => {
          const k = `${modId}|${pName}`;
          if (!paramCols.includes(k)) paramCols.push(k);
        });
      });
    });

    const head = ['Target', ...paramCols.map(k => k.replace('|', ' › '))];
    table.innerHTML = `
      <thead><tr>${head.map(h => `<th style="text-align:left;padding:4px 6px;border-bottom:1px solid var(--border);position:sticky;top:0;background:var(--bg-3);color:var(--fg-3);">${Utils.escHtml(h)}</th>`).join('')}</tr></thead>
      <tbody>${preview.map(r => `
        <tr>${[`<td style="padding:3px 6px;border-bottom:1px solid var(--border);">${Utils.escHtml(r.uri)}</td>`,
          ...paramCols.map(k => {
            const [modId, pName] = k.split('|');
            const v = r.params[modId]?.[pName];
            return `<td style="padding:3px 6px;border-bottom:1px solid var(--border);color:var(--fg-3);">${v === undefined ? '—' : Utils.escHtml(v)}</td>`;
          })].join('')}</tr>`).join('')}
      </tbody>`;
  }

  function applyMapping() {
    const { rows, stats } = _buildMappedRows();
    if (stats.error) {
      showToast(stats.error, 'error');
      return;
    }
    if (!rows.length) {
      showToast('No valid targets found in that column.', 'error');
      return;
    }

    _mappedRows = rows;

    const ta = document.getElementById('bulk-targets');
    ta.value = rows.map(r => r.uri).join('\n');
    updateCountBadge();

    const dropped = stats.invalid ? `, skipped ${stats.invalid} invalid` : '';
    showToast(`Mapped ${_mappedRows.length} targets${dropped}`);
    cancelMapping();
  }

  function cancelMapping() {
    _uploadedFileData = null;
    const section = document.getElementById('bulk-mapping-section');
    if (section) section.classList.add('hidden');
  }

  // Any manual edit to the textarea breaks the line↔row index alignment.
  function onTargetsEdited() {
    if (_mappedRows.length) {
      _mappedRows = [];
      const badge = document.getElementById('bulk-map-summary');
      if (badge) badge.innerHTML = '<span style="color:var(--fg-4);">Targets edited manually — per-row values cleared.</span>';
    }
    updateCountBadge();
  }

  async function downloadTargets(format = 'csv') {
    const uris = _parseTargets();
    if (!uris.length) {
      if (typeof showToast !== 'undefined') showToast('No targets to download', 'error');
      return;
    }
    
    const entries = uris.map((uri, i) => {
      const mapped = _mappedRows[i];
      if (!mapped || mapped.uri !== uri) return { Target: uri };
      const entry = { Target: uri };
      // Flatten module params to columns; re-nest per moduleId on re-upload.
      for (const [modId, bag] of Object.entries(mapped.params || {})) {
        for (const [pName, v] of Object.entries(bag)) entry[`${modId}.${pName}`] = v;
      }
      return entry;
    });

    try {
      const blob = await API.files.download(entries, format);
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `targets.${format}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.URL.revokeObjectURL(url);
    } catch (err) {
      if (typeof showToast !== 'undefined') showToast(`Download failed: ${err.message}`, 'error');
    }
  }

  // ── Run ───────────────────────────────────────────────────────────────────

  async function run() {
    const targets   = _parseTargets();
    const moduleIds = _checkedModules();
    const name      = document.getElementById('bulk-name').value.trim();

    // Clear previous inline errors
    document.querySelectorAll('.inline-error').forEach(e => e.remove());
    document.querySelectorAll('.invalid').forEach(e => e.classList.remove('invalid'));

    if (!targets.length) {
      const ta = document.getElementById('bulk-targets');
      ta.classList.add('invalid');
      const err = document.createElement('span');
      err.className = 'inline-error';
      err.textContent = 'Please enter at least one target.';
      ta.parentNode.insertBefore(err, ta.nextSibling);
      return;
    }
    if (!moduleIds.length) {
      const container = document.getElementById('bulk-modules');
      const err = document.createElement('span');
      err.className = 'inline-error';
      err.textContent = 'Please select at least one module.';
      container.parentNode.insertBefore(err, container.nextSibling);
      return;
    }

    const runnerId = document.getElementById('bulk-runner-select')?.value;
    const proxyMode = document.getElementById('bulk-proxy-mode')?.value;
    const proxyTarget = document.getElementById('bulk-proxy-target')?.value;

    const mode = document.getElementById('bulk-param-mode')?.value || 'grouped';
    const params = {};
    const inputs = document.querySelectorAll('.bulk-param-input');

    if (mode === 'grouped') {
      const groupedVals = {};
      inputs.forEach(el => {
        const pName = el.getAttribute('data-param-name');
        if (el.value.trim() !== '') groupedVals[pName] = el.value.trim();
      });
      const modules = _allModules.filter(m => moduleIds.includes(m.id));
      modules.forEach(m => {
        params[m.id] = {};
        (m.parameters || []).forEach(p => {
          if (p.name !== 'target' && groupedVals[p.name] !== undefined) {
            params[m.id][p.name] = groupedVals[p.name];
          }
        });
      });
    } else {
      inputs.forEach(el => {
        const modId = el.getAttribute('data-module-id');
        const pName = el.getAttribute('data-param-name');
        if (el.value.trim() !== '') {
          if (!params[modId]) params[modId] = {};
          params[modId][pName] = el.value.trim();
        }
      });
    }

    // Index-aligned, not URI-matched — duplicate targets each keep their own params.
    const finalTargets = targets.map((uri, i) => {
      const mapped = _mappedRows[i];
      if (mapped && mapped.uri === uri && Object.keys(mapped.params).length) {
        return { uri, params: mapped.params };
      }
      return uri;
    });

    const runOpts = { name: name || undefined, targets: finalTargets, moduleIds, params };
    const appointmentId = typeof Appointments !== 'undefined' ? Appointments.getActive() : undefined;
    if (!appointmentId) {
      showToast('Please create or select an active appointment first.', 'error');
      return;
    }
    runOpts.appointmentId = appointmentId;

    if (runnerId) runOpts.runnerId = runnerId;
    if (proxyMode) runOpts.proxyConfig = { mode: proxyMode, target: proxyTarget };

    try {
      const data = await API.scans.bulk(runOpts);
      _sessions  = data.sessions;

      // Subscribe to all sessions
      _sessions.forEach(s => WsClient.subscribe(s.id));
      renderProgress(_sessions);
      showToast(`Bulk scan started: ${_sessions.length} sessions`);
    } catch (err) {
      showToast(`Failed: ${err.message}`, 'error');
    }
  }

  const refresh = Utils.debounce(async () => {
    try {
      const data = await API.scans.list({ mode: 'bulk', limit: 10, grouped: 'true' });
      const bulk = data.sessions || [];
      renderProgress(bulk);
    } catch (refreshErr) { 
      if (typeof window.showError === 'function') window.showError(refreshErr);
      else showToast('Failed to refresh bulk scan list: ' + refreshErr.message, 'error'); 
    }
  }, 300);

  // ── Progress UI ───────────────────────────────────────────────────────────

  function getGroupedHtml(sessions, options = {}) {
    const localGroups = {};
    sessions.forEach(s => {
      const gId = s.groupId || s.id;
      if (!localGroups[gId]) localGroups[gId] = [];
      localGroups[gId].push(s);
      
      if (!_groupedSessions[gId]) _groupedSessions[gId] = [];
      const idx = _groupedSessions[gId].findIndex(x => x.id === s.id);
      if (idx !== -1) _groupedSessions[gId][idx] = s;
      else _groupedSessions[gId].push(s);
    });

    return Object.entries(localGroups)
      .map(([gId, groupSessions]) => _progressGroupHtml(gId, groupSessions, options))
      .join('');
  }

  function renderProgress(sessions) {
    const container = document.getElementById('bulk-progress-list');
    if (!sessions.length) {
      container.innerHTML = '<p style="padding:12px;font-family:var(--font-mono);font-size:0.72rem;color:var(--fg-4);font-style:italic;">No bulk scans running.</p>';
      return;
    }
    
    container.innerHTML = getGroupedHtml(sessions);
  }

  function _progressGroupHtml(gId, sessions, options) {
    if (sessions.length === 1 && !sessions[0].groupId) {
       return _progressItemHtml(sessions[0], options);
    }
    
    let completed = 0, failed = 0, running = 0;
    sessions.forEach(s => {
      if (s.status === 'completed') completed++;
      else if (s.status === 'failed' || s.status === 'failed_permanent' || s.status === 'cancelled') failed++;
      else if (s.status === 'running') running++;
    });

    const total = sessions.length;
    const done = completed + failed;
    const pct = total > 0 ? (done / total) * 100 : 0;
    const isFailed = failed > 0;
    const barColor = isFailed ? 'var(--accent-red)' : '';
    
    let baseName = sessions[0].name || sessions[0].targets?.[0] || 'Bulk Scan';
    const match = baseName.match(/^(.*)\s+\[\d+\/\d+\]$/);
    if (match) baseName = match[1];

    let overallStatus = done === total ? 'completed' : running > 0 ? 'running' : 'pending';

    return `
      <div class="bulk-progress-item" id="bulk-group-${Utils.escHtml(gId)}" style="cursor:pointer;" onclick="BulkScan.showGroupDetails('${Utils.escHtml(gId)}')">
        <div class="bulk-progress-header">
          <span class="bulk-progress-name">📁 ${Utils.escHtml(baseName)} <span style="font-size:0.75rem;color:var(--fg-4);font-weight:normal;">(${total} targets)</span></span>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <span class="status-badge status-${overallStatus}">${overallStatus}</span>
            <button class="btn btn-ghost btn-sm" onclick="event.stopPropagation(); API.scans.exportGroup('${Utils.escHtml(gId)}', 'json-zip')" title="Export JSON Zip">⬇️ Zip</button>
            <button class="btn btn-ghost btn-sm" onclick="event.stopPropagation(); API.scans.exportGroup('${Utils.escHtml(gId)}', 'csv')" title="Export CSV">⬇️ CSV</button>
            <button class="btn btn-ghost btn-sm" onclick="event.stopPropagation(); API.scans.exportGroup('${Utils.escHtml(gId)}', 'xlsx')" title="Export Excel">⬇️ Excel</button>
            <button class="btn btn-ghost btn-sm" onclick="event.stopPropagation(); BulkScan.attachGroupToAI('${Utils.escHtml(gId)}')">📎</button>
          </div>
        </div>
        <div class="bulk-progress-bar-wrap">
          <div class="bulk-progress-bar-fill" id="group-bar-${Utils.escHtml(gId)}" style="width:${pct}%;${barColor ? 'background:'+barColor : ''}"></div>
        </div>
        <div style="display:flex;justify-content:space-between;font-family:var(--font-mono);font-size:0.65rem;color:var(--fg-4);">
          <span id="group-stats-${Utils.escHtml(gId)}">${done} / ${total} finished</span>
          <span>${Utils.relTime(sessions[0].createdAt)}</span>
        </div>
      </div>
    `;
  }

  function _progressItemHtml(s, options = {}) {
    const pct = s.status === 'completed' ? 100 : s.status === 'running' ? 60 : (s.status === 'failed' || s.status === 'failed_permanent' || s.status === 'cancelled') ? 100 : 0;
    const barColor = (s.status === 'failed' || s.status === 'failed_permanent' || s.status === 'cancelled') ? 'var(--accent-red)' : '';
    
    let extras = '';
    if (s.runner_name) extras += `<span class="status-badge">🏃 ${Utils.escHtml(s.runner_name)}</span>`;
    if (s.retry_count > 0) extras += `<span class="status-badge">Retry ${Utils.escHtml(s.retry_count)}</span>`;
    if (s.queue_position > 0) extras += `<span class="status-badge">Queue: #${Utils.escHtml(s.queue_position)}</span>`;
    
    let relaunchBtn = '';
    if (s.status === 'failed_permanent' && options.allowRelaunch) {
      relaunchBtn = `<button class="btn btn-secondary btn-sm" onclick="event.stopPropagation(); PowerUser.relaunch('${Utils.escHtml(s.id)}')">↻</button>`;
    }

    const sessName = s.name || s.targets?.[0] || '—';
    const attachName = (s.name || s.id).replace(/'/g,'');
    
    const clickAttr = options.onClickItem ? `onclick="${options.onClickItem}('${Utils.escHtml(s.id)}'); event.stopPropagation()"` : `onclick="event.stopPropagation()"`;
    const cursor = options.onClickItem ? 'cursor:pointer;' : 'cursor:default;';

    return `
      <div class="bulk-progress-item" id="bulk-sess-${Utils.escHtml(s.id)}" style="${cursor}" ${clickAttr}>
        <div class="bulk-progress-header">
          <span class="bulk-progress-name">${Utils.escHtml(sessName)}</span>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            ${extras}
            ${relaunchBtn}
            <span class="status-badge status-${Utils.escHtml(s.status)}">${Utils.escHtml(s.status)}</span>
            <button class="btn btn-ghost btn-sm" onclick="event.stopPropagation(); API.scans.exportScan('${Utils.escHtml(s.id)}')" title="Export JSON">⬇️ JSON</button>
            <button class="btn btn-ghost btn-sm" onclick="event.stopPropagation(); PowerUser.attachSession('${Utils.escHtml(s.id)}','${Utils.escHtml(attachName)}')">📎</button>
          </div>
        </div>
        <div class="bulk-progress-bar-wrap">
          <div class="bulk-progress-bar-fill" id="bar-${Utils.escHtml(s.id)}" style="width:${pct}%;${barColor ? 'background:'+barColor : ''}"></div>
        </div>
        <div style="display:flex;justify-content:space-between;font-family:var(--font-mono);font-size:0.65rem;color:var(--fg-4);">
          <span>${Utils.escHtml(s.moduleIds?.join(', '))}</span>
          <span>${Utils.relTime(s.createdAt)}</span>
        </div>
      </div>
    `;
  }

  function _onBulkUpdate(session) {
    const gId = session.groupId || session.id;
    if (_groupedSessions[gId]) {
      const idx = _groupedSessions[gId].findIndex(s => s.id === session.id);
      if (idx !== -1) {
        _groupedSessions[gId][idx] = session;
      } else {
        _groupedSessions[gId].push(session);
      }
      
      _updateGroupCard(gId);
      
      if (_currentGroupId === gId) {
        renderGroupModal();
      }
    } else {
      refresh();
    }
  }

  function _updateGroupCard(gId) {
    const sessions = _groupedSessions[gId];
    if (!sessions) return;
    
    if (sessions.length === 1 && !sessions[0].groupId) {
       const el = document.getElementById(`bulk-sess-${sessions[0].id}`);
       if (!el) return;
       const isFail = sessions[0].status === 'failed' || sessions[0].status === 'failed_permanent' || sessions[0].status === 'cancelled';
       const pct = sessions[0].status === 'completed' ? 100 : sessions[0].status === 'running' ? 60 : isFail ? 100 : 0;
       const bar = document.getElementById(`bar-${sessions[0].id}`);
       if (bar) {
           bar.style.width = pct + '%';
           bar.style.background = isFail ? 'var(--accent-red)' : '';
       }
       const badge = el.querySelector('.status-badge');
       if (badge) {
         badge.className = `status-badge status-${sessions[0].status}`;
         badge.textContent = sessions[0].status;
       }
       return;
    }

    let completed = 0, failed = 0, running = 0;
    sessions.forEach(s => {
      if (s.status === 'completed') completed++;
      else if (s.status === 'failed' || s.status === 'failed_permanent' || s.status === 'cancelled') failed++;
      else if (s.status === 'running') running++;
    });
    
    const total = sessions.length;
    const done = completed + failed;
    const pct = total > 0 ? (done / total) * 100 : 0;
    const isFailed = failed > 0;
    const barColor = isFailed ? 'var(--accent-red)' : '';
    let overallStatus = done === total ? 'completed' : running > 0 ? 'running' : 'pending';

    const groupEl = document.getElementById(`bulk-group-${gId}`);
    if (groupEl) {
      const bar = document.getElementById(`group-bar-${gId}`);
      if (bar) {
        bar.style.width = pct + '%';
        bar.style.background = barColor || '';
      }
      const stats = document.getElementById(`group-stats-${gId}`);
      if (stats) stats.textContent = `${done} / ${total} finished`;
      const badge = groupEl.querySelector('.status-badge');
      if (badge) {
        badge.className = `status-badge status-${overallStatus}`;
        badge.textContent = overallStatus;
      }
    }
  }

  function showGroupDetails(gId) {
    _currentGroupId = gId;
    _currentPage = 1;
    const modal = document.getElementById('bulk-scan-details-modal');
    modal.classList.remove('hidden');
    renderGroupModal();
  }

  function hideGroupDetails() {
    const modal = document.getElementById('bulk-scan-details-modal');
    modal.classList.add('hidden');
    _currentGroupId = null;
  }

  function renderGroupModal() {
    if (!_currentGroupId || !_groupedSessions[_currentGroupId]) return;
    const sessions = _groupedSessions[_currentGroupId];
    const total = sessions.length;
    
    let completed = 0, failed = 0;
    sessions.forEach(s => {
      if (s.status === 'completed') completed++;
      else if (s.status === 'failed' || s.status === 'failed_permanent' || s.status === 'cancelled') failed++;
    });
    
    const done = completed + failed;
    const pct = total > 0 ? (done / total) * 100 : 0;
    const isFailed = failed > 0;
    const barColor = isFailed ? 'var(--accent-red)' : '';
    
    const bar = document.getElementById('bulk-scan-details-progress-bar');
    if (bar) {
      bar.style.width = pct + '%';
      bar.style.background = barColor || '';
    }
    const stats = document.getElementById('bulk-scan-details-stats');
    if (stats) stats.textContent = `${done} / ${total} scans finished`;

    const totalPages = Math.ceil(total / PAGE_SIZE) || 1;
    if (_currentPage > totalPages) _currentPage = totalPages;

    const start = (_currentPage - 1) * PAGE_SIZE;
    const pageSessions = sessions.slice(start, start + PAGE_SIZE);

    const list = document.getElementById('bulk-scan-details-list');
    if (list) {
      list.innerHTML = pageSessions.map(s => _progressItemHtml(s)).join('');
    }

    const info = document.getElementById('bulk-scan-page-info');
    if (info) info.textContent = `Page ${_currentPage} of ${totalPages}`;

    const prevBtn = document.getElementById('bulk-scan-page-prev');
    if (prevBtn) prevBtn.disabled = _currentPage <= 1;
    
    const nextBtn = document.getElementById('bulk-scan-page-next');
    if (nextBtn) nextBtn.disabled = _currentPage >= totalPages;
  }

  function prevPage() {
    if (_currentPage > 1) {
      _currentPage--;
      renderGroupModal();
    }
  }

  function nextPage() {
    if (!_currentGroupId) return;
    const totalPages = Math.ceil((_groupedSessions[_currentGroupId]?.length || 0) / PAGE_SIZE);
    if (_currentPage < totalPages) {
      _currentPage++;
      renderGroupModal();
    }
  }



  function renderParams() {
    const section = document.getElementById('bulk-params-section');
    const container = document.getElementById('bulk-params-container');
    if (!section || !container) return;

    const checkedIds = _checkedModules();
    const modules = _allModules.filter(m => checkedIds.includes(m.id));
    
    let hasParams = false;
    for (const m of modules) {
      if (m.parameters && m.parameters.some(p => p.name !== 'target')) {
        hasParams = true;
        break;
      }
    }

    if (!hasParams) {
      section.classList.add('hidden');
      container.innerHTML = '';
      return;
    }

    section.classList.remove('hidden');
    const mode = document.getElementById('bulk-param-mode')?.value || 'grouped';

    let html = '';
    if (mode === 'grouped') {
      const uniqueParams = new Map();
      modules.forEach(m => {
        (m.parameters || []).forEach(p => {
          if (p.name !== 'target') uniqueParams.set(p.name, p);
        });
      });
      for (const [name, p] of uniqueParams.entries()) {
        html += `
          <div class="field-group" style="margin:0;">
            <label class="input-label">${Utils.escHtml(p.name)} ${p.required ? '<span style="color:var(--accent-red)">*</span>' : ''}</label>
            <input type="${p.type === 'number' ? 'number' : 'text'}" class="input bulk-param-input" data-param-name="${Utils.escHtml(p.name)}" placeholder="${Utils.escHtml(p.description || '')}" />
          </div>
        `;
      }
    } else {
      modules.forEach(m => {
        const params = (m.parameters || []).filter(p => p.name !== 'target');
        if (!params.length) return;
        html += `<div style="font-weight:600;font-size:0.8rem;color:var(--amber);margin-top:4px;">${Utils.escHtml(m.name)}</div>`;
        params.forEach(p => {
          html += `
            <div class="field-group" style="margin:0 0 0 8px;">
              <label class="input-label">${Utils.escHtml(p.name)} ${p.required ? '<span style="color:var(--accent-red)">*</span>' : ''}</label>
              <input type="${p.type === 'number' ? 'number' : 'text'}" class="input bulk-param-input" data-module-id="${Utils.escHtml(m.id)}" data-param-name="${Utils.escHtml(p.name)}" placeholder="${Utils.escHtml(p.description || '')}" />
            </div>
          `;
        });
      });
    }

    container.innerHTML = html;
  }

  function attachGroupToAI(gId) {
    if (typeof AIChat === 'undefined') return;
    const sessions = _groupedSessions[gId];
    if (!sessions || sessions.length === 0) return;
    
    sessions.forEach(s => {
      AIChat.attachSessionId(s.id);
    });
    
    showToast(`Attached ${sessions.length} sessions to AI Chat`);
  }

  return { init, run, refresh, addTarget, updateCountBadge, renderParams, handleFileUpload, previewMapping, applyMapping, cancelMapping, onTargetsEdited, downloadTargets, showGroupDetails, hideGroupDetails, prevPage, nextPage, getGroupedHtml, attachGroupToAI };
})();
