let scraperCache = { jobs: [] };
let lastTaskStatus = 'idle';
let currentStrictness = 2;
let settingsLoaded = false;
let settingsSchema = [];
let latestSettings = {};

const STRICTNESS_META = {
  1: { label: '1 · Lenient', desc: 'Wide net: only rejects QA/Testing, SAP, PHP, DBA & Freshers; keeps transferable backend/cloud roles.' },
  2: { label: '2 · Balanced', desc: 'Default two-stage filter: keeps Go, Python, Full-Stack, DevOps/Cloud & AI roles (<=4 min yrs).' },
  3: { label: '3 · Focused', desc: 'Tightens to core Go, Python/FastAPI, TypeScript/React, Cloud/K8s & Applied AI roles.' },
  4: { label: '4 · Laser Strict', desc: 'High-conviction Go/Golang, Python backend, or Applied AI/Cloud matches only.' }
};

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function fmtDate(s) {
  if (!s) return '—';
  const raw = String(s).trim();
  const normalized = raw.includes('T') ? raw : raw.replace(' ', 'T');
  const d = new Date(normalized);
  if (Number.isNaN(d.getTime())) return raw;
  return d.toLocaleString('en-IN', {
    day: '2-digit',
    month: 'short',
    year: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
    hour12: true,
    timeZone: 'Asia/Kolkata'
  });
}

function renderStrictnessDial(level) {
  currentStrictness = Math.max(1, Math.min(4, Number(level || 2)));
  const meta = STRICTNESS_META[currentStrictness] || STRICTNESS_META[2];
  document.getElementById('strictness-pill').textContent = meta.label;
  document.getElementById('strictness-desc').textContent = meta.desc;
  document.querySelectorAll('.dial-stop').forEach(btn => {
    btn.classList.toggle('active', Number(btn.dataset.level) === currentStrictness);
  });
  const sel = document.getElementById('cfg-filter_strictness');
  if (sel) sel.value = String(currentStrictness);
}

async function setStrictness(level) {
  renderStrictnessDial(level);
  const res = await fetch('/api/settings', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ filter_strictness: Number(level) })
  });
  if (!res.ok) { alert('Failed to save strictness level'); return; }
  const data = await res.json();
  applySettingsData(data.settings);
}

async function refilterQueue() {
  const res = await fetch('/api/actions/filter', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ strictness: currentStrictness, rescreen: true })
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    alert(data.detail || 'Could not start queue re-filtering');
    await pollTaskStatus();
    return;
  }
  renderTaskState(data.task || data);
}

function renderSettingFieldHtml(f) {
  const id = `cfg-${f.key}`;
  const full = f.full_width ? ' full' : '';
  if (f.kind === 'secret' || f.kind === 'secret_text') {
    const typeAttr = f.kind === 'secret_text' ? 'text' : 'password';
    const ph = esc(f.placeholder || '');
    return `
      <div class="field${full}">
        <label><span>${esc(f.label)}</span><span class="pill" id="cfg-badge-${esc(f.key)}">—</span></label>
        <input type="${typeAttr}" id="${esc(id)}" placeholder="${ph}">
        <label class="check-row"><input type="checkbox" id="cfg-clear_${esc(f.key)}"> Clear override</label>
      </div>`;
  }
  if (f.kind === 'bool') {
    return `
      <div class="field${full}">
        <label class="check-row"><input type="checkbox" id="${esc(id)}"> ${esc(f.label)}</label>
      </div>`;
  }
  if (f.kind === 'select') {
    const opts = (f.options || []).map(o => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join('');
    return `
      <div class="field${full}">
        <label>${esc(f.label)}</label>
        <select id="${esc(id)}">${opts}</select>
      </div>`;
  }
  if (f.kind === 'int' || f.kind === 'float') {
    const minA = f.min !== undefined ? ` min="${esc(f.min)}"` : '';
    const maxA = f.max !== undefined ? ` max="${esc(f.max)}"` : '';
    const stepA = f.step !== undefined ? ` step="${esc(f.step)}"` : '';
    return `
      <div class="field${full}">
        <label>${esc(f.label)}</label>
        <input type="number" id="${esc(id)}"${minA}${maxA}${stepA}>
      </div>`;
  }
  const ph = f.placeholder ? ` placeholder="${esc(f.placeholder)}"` : '';
  return `
    <div class="field${full}">
      <label>${esc(f.label)}</label>
      <input type="text" id="${esc(id)}"${ph}>
    </div>`;
}

function buildSettingsForm(specs) {
  if (!Array.isArray(specs) || !specs.length) return;
  settingsSchema = specs;
  const container = document.getElementById('settings-panels');
  if (!container) return;
  container.innerHTML = specs.map(g => `
    <div class="panel">
      <h2>${esc(g.title)}</h2>
      <div class="form-grid">${(g.fields || []).map(renderSettingFieldHtml).join('')}</div>
    </div>`).join('');
}

function applySettingsData(s) {
  if (!s) return;
  latestSettings = s;
  if (Array.isArray(s._specs) && (!settingsSchema.length || !document.getElementById('cfg-scrape_search_url'))) {
    buildSettingsForm(s._specs);
  }
  renderStrictnessDial(s.filter_strictness);

  settingsSchema.forEach(group => {
    (group.fields || []).forEach(f => {
      const el = document.getElementById('cfg-' + f.key);
      if (f.kind === 'secret' || f.kind === 'secret_text') {
        const badge = document.getElementById('cfg-badge-' + f.key);
        const isSet = Boolean(s[f.key + '_configured']);
        const masked = s[f.key + '_masked'] || '';
        if (badge) badge.textContent = isSet ? `Configured (${masked})` : 'Not set';
        if (el) el.value = '';
        const clr = document.getElementById('cfg-clear_' + f.key);
        if (clr) clr.checked = false;
      } else if (f.kind === 'bool') {
        if (el) el.checked = Boolean(s[f.key]);
      } else if (el && s[f.key] !== undefined && s[f.key] !== null) {
        el.value = String(s[f.key]);
      }
    });
  });
}

async function loadSettingsForm(force) {
  if (settingsLoaded && !force) return;
  const res = await fetch('/api/settings');
  if (res.ok) {
    applySettingsData(await res.json());
    settingsLoaded = true;
    document.getElementById('cfg-save-status').textContent = 'Synced';
  }
}

async function saveSettingsForm() {
  const payload = {};
  settingsSchema.forEach(group => {
    (group.fields || []).forEach(f => {
      const el = document.getElementById('cfg-' + f.key);
      if (!el) return;
      if (f.kind === 'secret' || f.kind === 'secret_text') {
        payload[f.key] = el.value;
        const clr = document.getElementById('cfg-clear_' + f.key);
        payload['clear_' + f.key] = Boolean(clr && clr.checked);
      } else if (f.kind === 'bool') {
        payload[f.key] = el.checked;
      } else if (f.kind === 'int' || f.kind === 'float' || f.kind === 'select') {
        payload[f.key] = Number(el.value);
      } else {
        payload[f.key] = el.value;
      }
    });
  });

  const res = await fetch('/api/settings', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    alert(data.detail || 'Failed to save settings');
    return;
  }
  applySettingsData(data.settings);
  const pill = document.getElementById('cfg-save-status');
  pill.textContent = 'Saved ' + new Date().toLocaleTimeString();
  pill.style.color = 'var(--green)';
  await refreshDependencies(false);
}

function renderTaskState(t) {
  const pill = document.getElementById('task-status');
  const running = t.status === 'running';
  document.querySelectorAll('.run-btn').forEach(b => { b.disabled = running; });
  if (running) {
    pill.textContent = 'Running: ' + (t.active_task || 'task') + (t.active_detail ? ' (' + t.active_detail + ')' : '');
    pill.style.color = 'var(--amber)';
    pill.style.borderColor = 'var(--amber)';
  } else if (t.last_error) {
    pill.textContent = 'Last ' + (t.last_task || 'task') + ' error: ' + t.last_error;
    pill.style.color = 'var(--red)';
    pill.style.borderColor = 'var(--red)';
  } else if (t.last_task) {
    pill.textContent = 'Last: ' + t.last_task + ' (' + (t.finished_at ? fmtDate(t.finished_at) : 'done') + ')';
    pill.style.color = 'var(--green)';
    pill.style.borderColor = 'var(--line)';
  } else {
    pill.textContent = 'Idle';
    pill.style.color = 'var(--muted)';
    pill.style.borderColor = 'var(--line)';
  }
  const prev = lastTaskStatus;
  lastTaskStatus = t.status;
  if (prev === 'running' && t.status === 'idle') {
    refresh();
  }
}

async function pollTaskStatus() {
  try {
    const res = await fetch('/api/tasks/status');
    if (res.ok) renderTaskState(await res.json());
  } catch (_e) {}
}

async function triggerTask(endpoint, label) {
  const res = await fetch(endpoint, { method: 'POST' });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    alert(data.detail || ('Could not start ' + label));
    await pollTaskStatus();
    return;
  }
  renderTaskState(data.task || data);
}

async function rerunApplication(appId) {
  await triggerTask('/api/actions/applications/' + appId + '/rerun', 'Re-run application #' + appId);
}

async function flushOldJobs() {
  const res = await fetch('/api/actions/flush-old-jobs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ days: 3 })
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    alert(data.detail || 'Flush failed');
    return;
  }
  const pill = document.getElementById('task-status');
  pill.textContent = 'Flushed ' + (data.deleted ?? 0) + ' job(s) > ' + (data.days ?? 3) + 'd';
  pill.style.color = 'var(--green)';
  await refresh();
}

function switchTab(name) {
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  document.querySelectorAll('.view').forEach(v => v.classList.toggle('active', v.id === 'view-' + name));
}

function onHeapViewChange() {
  const hv = (document.getElementById('s-heap-view')?.value) || '';
  if (hv === 'naukri') {
    document.getElementById('s-filter-type').value = 'NAUKRI_EASY_APPLY';
    document.getElementById('s-filter-status').value = 'PENDING';
    document.getElementById('s-sort').value = 'fit';
  } else if (hv === 'external') {
    document.getElementById('s-filter-type').value = 'COMPANY_SITE';
    document.getElementById('s-filter-status').value = 'SKIPPED_COMPANY_SITE';
    document.getElementById('s-sort').value = 'fit';
  } else {
    document.getElementById('s-filter-type').value = '';
    document.getElementById('s-filter-status').value = '';
  }
  renderScraperTable();
}

function renderScraperTable() {
  const q = (document.getElementById('s-filter-text').value || '').toLowerCase();
  const t = document.getElementById('s-filter-type').value;
  const st = document.getElementById('s-filter-status').value;
  const sortMode = (document.getElementById('s-sort')?.value) || 'newest';
  const rows = scraperCache.jobs.filter(j => {
    if (t && j.application_type !== t) return false;
    if (st && j.apply_status !== st) return false;
    if (q && !(j.title + ' ' + j.company).toLowerCase().includes(q)) return false;
    return true;
  });
  if (sortMode === 'fit') {
    rows.sort((a, b) => (Number(b.fit_score || 0) - Number(a.fit_score || 0)) || (b.id - a.id));
  }
  document.getElementById('s-jobs').innerHTML = rows.length ? rows.map(j => {
    const fs = Number(j.fit_score ?? 50);
    const fCls = fs >= 80 ? 'APPLIED_QA' : (fs >= 60 ? 'PENDING' : 'FAILED');
    return `
    <tr>
      <td>${esc(j.title || '—')}</td>
      <td>${esc(j.company || '—')}</td>
      <td class="status ${fCls}">${fs}</td>
      <td class="status ${esc(j.application_type)}">${esc(j.application_type)}</td>
      <td><div class="status ${esc(j.apply_status)}">${esc(j.apply_status)}</div>${j.apply_status === 'SKIPPED_IRRELEVANT' && j.last_error ? `<div class="muted">${esc(j.last_error)}</div>` : ''}</td>
      <td title="${esc(j.scraped_at || '')}" style="white-space:nowrap">${esc(fmtDate(j.scraped_at))}</td>
      <td><a class="btn" href="${esc(j.url)}" target="_blank">Open</a></td>
    </tr>`;
  }).join('') : '<tr><td colspan="7" class="empty">No matching scraped jobs.</td></tr>';
}

async function resolveReview(id, dismiss) {
  const input = document.getElementById('rev-ans-' + id);
  const answer = dismiss ? '' : (input ? input.value.trim() : '');
  if (!dismiss && !answer) { alert('Please enter an answer first.'); return; }
  const res = await fetch('/api/review/' + id, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ answer, dismiss })
  });
  if (!res.ok) { alert('Failed to save answer.'); return; }
  await refresh();
}

function renderDependencies(d) {
  document.getElementById('d-ok').textContent = (d.ok ?? 0) + ' / ' + (d.total ?? 0);
  document.getElementById('d-warn').textContent = d.warn ?? 0;
  document.getElementById('d-err').textContent = d.error ?? 0;
  document.getElementById('d-at').textContent = d.checked_at || '—';

  const pill = document.getElementById('deps-pill');
  const badge = document.getElementById('deps-badge');
  if ((d.error ?? 0) > 0) {
    pill.textContent = 'Deps: ' + d.error + ' Error';
    pill.style.color = 'var(--red)';
    pill.style.borderColor = 'var(--red)';
    badge.textContent = d.error + ' err';
  } else if ((d.warn ?? 0) > 0) {
    pill.textContent = 'Deps: ' + d.ok + '/' + d.total + ' (' + d.warn + ' warn)';
    pill.style.color = 'var(--amber)';
    pill.style.borderColor = 'var(--amber)';
    badge.textContent = d.warn + ' warn';
  } else {
    pill.textContent = 'Deps: ' + d.ok + '/' + d.total + ' Ready';
    pill.style.color = 'var(--green)';
    pill.style.borderColor = 'var(--green)';
    badge.textContent = 'OK';
  }

  document.getElementById('d-list').innerHTML = (d.items || []).map(it => {
    const cls = it.status === 'ok' ? 'dep-ok' : (it.status === 'warn' ? 'dep-warn' : 'dep-error');
    const lbl = it.status.toUpperCase();
    return `
      <tr>
        <td><strong>${esc(it.name)}</strong></td>
        <td class="status ${cls}">${esc(lbl)}</td>
        <td><div>${esc(it.detail || '')}</div>${it.hint ? `<div class="muted" style="margin-top:3px">${esc(it.hint)}</div>` : ''}</td>
      </tr>`;
  }).join('') || '<tr><td colspan="3" class="empty">No dependency data.</td></tr>';
}

async function refreshDependencies(live) {
  const res = await fetch('/api/dependencies' + (live ? '?live=true' : ''));
  if (res.ok) renderDependencies(await res.json());
}

async function refresh() {
  const [uRes, lRes, sRes, aRes, tRes, dRes] = await Promise.all([
    fetch('/api/updater/runs'),
    fetch('/api/log-tail'),
    fetch('/api/scraper'),
    fetch('/api/applier'),
    fetch('/api/tasks/status'),
    fetch('/api/dependencies')
  ]);
  const uData = await uRes.json(), logs = await lRes.json(), sData = await sRes.json();
  const aData = await aRes.json(), tData = await tRes.json(), dData = await dRes.json();
  renderTaskState(tData);
  renderDependencies(dData);
  if (!settingsLoaded) {
    await loadSettingsForm(false);
  } else {
    const cRes = await fetch('/api/settings');
    if (cRes.ok) {
      const cfg = await cRes.json();
      latestSettings = cfg;
      renderStrictnessDial(cfg.filter_strictness);
    }
  }

  // Tab 1: Updater
  document.getElementById('u-total').textContent = uData.total;
  document.getElementById('u-success').textContent = uData.success;
  document.getElementById('u-failed').textContent = uData.failed;
  const lastTs = uData.runs[0]?.timestamp || '';
  const uLastEl = document.getElementById('u-last');
  uLastEl.textContent = lastTs ? fmtDate(lastTs) : '—';
  uLastEl.title = lastTs;
  document.getElementById('updated').textContent = 'Refreshed ' + new Date().toLocaleTimeString();

  const byDay = {};
  uData.runs.forEach(x => { const d = (x.timestamp || '').slice(0, 10); if (d && !byDay[d]) byDay[d] = x.status; });
  const cal = document.getElementById('calendar');
  const today = new Date();
  const start = new Date(today);
  start.setDate(today.getDate() - 29);
  const days = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  let cells = days.map(d => `<div class="dow">${d}</div>`).join('');
  for (let i = 0; i < 30; i++) {
    const d = new Date(start);
    d.setDate(start.getDate() + i);
    const key = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
    const st = byDay[key] || 'missing';
    const label = st === 'missing' ? 'No run' : st;
    cells += `<div class="day ${st === 'missing' ? '' : esc(st)}"><div class="n">${d.getDate()}</div><div class="s">${esc(label.replace('_', ' '))}</div></div>`;
  }
  cal.innerHTML = cells;

  document.getElementById('u-runs').innerHTML = uData.runs.length ? uData.runs.map(x => `
    <tr>
      <td title="${esc(x.timestamp || '')}" style="white-space:nowrap">${esc(fmtDate(x.timestamp))}</td>
      <td class="status ${esc(x.status)}">${esc(x.status)}</td>
      <td>${esc(x.summary || '')}</td>
      <td>${x.screenshot ? `<a class="btn" href="/api/artifacts/${encodeURIComponent(x.screenshot)}" target="_blank">Screenshot</a>` : ''}</td>
    </tr>`).join('') : '<tr><td colspan="4" class="empty">No updater runs yet.</td></tr>';
  document.getElementById('log').textContent = logs.lines.join('\n') || 'No log output yet.';

  // Tab 2: Scraper
  scraperCache = sData;
  const nMax = latestSettings.naukri_heap_size ?? 50;
  const eMax = latestSettings.external_heap_size ?? 250;
  const dMax = latestSettings.daily_apply_limit ?? 50;
  document.getElementById('s-total').textContent = sData.total || 0;
  document.getElementById('s-easy').textContent = (sData.naukri_heap_count ?? 0) + ' / ' + nMax;
  document.getElementById('s-comp').textContent = (sData.external_heap_count ?? 0) + ' / ' + eMax;
  document.getElementById('s-pending').textContent = (sData.by_apply_status?.PENDING || 0) + ' (' + (sData.applied_today || 0) + '/' + dMax + ' today)';
  renderScraperTable();

  // Tab 3: Applier & Review
  const ac = aData.counts || {};
  document.getElementById('a-qa').textContent = ac.APPLIED_QA || 0;
  document.getElementById('a-direct').textContent = ac.DIRECT_APPLIED || 0;
  document.getElementById('a-fail').textContent = (ac.FAILED || 0) + (ac.NEEDS_HUMAN || 0);
  const revCount = (aData.pending_reviews || []).length;
  document.getElementById('a-rev').textContent = revCount;
  document.getElementById('review-badge').textContent = revCount;

  const revEl = document.getElementById('review-list');
  revEl.innerHTML = revCount ? aData.pending_reviews.map(r => `
    <div class="review-card">
      <div><strong>${esc(r.question_text)}</strong> <span class="pill">conf: ${Number(r.confidence).toFixed(2)} · ${esc(r.widget_type)}</span></div>
      <div class="muted" style="margin:4px 0">Job: ${esc(r.job_title || 'Unknown')} · <a href="${esc(r.job_url)}" target="_blank" style="color:var(--blue)">Open job</a></div>
      ${r.options_json && r.options_json !== '[]' ? `<div class="muted" style="margin-bottom:6px">Options: ${esc(r.options_json)}</div>` : ''}
      <div class="actions" style="margin-top:8px">
        <input type="text" id="rev-ans-${r.id}" value="${esc(r.suggested_answer || '')}" style="flex:1;min-width:260px">
        <button onclick="resolveReview(${r.id}, false)">Save to profile.json</button>
        <button class="ghost" onclick="resolveReview(${r.id}, true)">Dismiss</button>
      </div>
    </div>`).join('') : '<div class="empty">No pending review questions.</div>';

  const terminalOk = ['APPLIED_QA', 'DIRECT_APPLIED', 'ALREADY_APPLIED', 'SKIPPED_COMPANY_SITE', 'EXPIRED_OR_CLOSED'];
  document.getElementById('a-apps').innerHTML = (aData.applications || []).length ? aData.applications.map(a => {
    const canRerun = ['FAILED', 'NEEDS_HUMAN', 'IN_PROGRESS'].includes(a.status) && !terminalOk.includes(a.current_job_status || '');
    const superseded = ['FAILED', 'NEEDS_HUMAN', 'IN_PROGRESS'].includes(a.status) && terminalOk.includes(a.current_job_status || '');
    return `
    <tr>
      <td><div>${esc(a.job_title || '—')}</div><div class="muted">${esc(a.company || '')}</div></td>
      <td class="status ${esc(a.status)}">${esc(a.status)}</td>
      <td>${esc(a.failure_category ? a.failure_category + ': ' : '')}${esc(a.error_message || '')}</td>
      <td title="${esc(a.updated_at || '')}" style="white-space:nowrap">${esc(fmtDate(a.updated_at))}</td>
      <td class="actions">
        ${canRerun ? `<button class="ghost run-btn" onclick="rerunApplication(${a.id})">Re-run</button>` : ''}
        ${superseded ? `<span class="pill">${esc(a.current_job_status)}</span>` : ''}
        ${a.screenshot_path ? `<a class="btn" href="/api/artifacts/${encodeURIComponent(a.screenshot_path.split('/').pop())}" target="_blank">Shot</a>` : ''}
        ${a.dom_dump_path ? `<a class="btn" href="/api/artifacts/${encodeURIComponent(a.dom_dump_path.split('/').pop())}" target="_blank">DOM</a>` : ''}
      </td>
    </tr>`;
  }).join('') : '<tr><td colspan="5" class="empty">No applications recorded yet.</td></tr>';

  document.getElementById('a-qalog').innerHTML = (aData.recent_qa || []).length ? aData.recent_qa.map(q => {
    const isRule = q.source === 'rule';
    const srcLabel = isRule ? '<span class="status APPLIED_QA">DETERMINISTIC RULE</span>' : '<span class="status COMPANY_SITE">CLOUD / OLLAMA LLM</span>';
    return `
    <tr>
      <td>${esc(q.job_title || '—')}</td>
      <td>${esc(q.question_text)}</td>
      <td>${esc(q.answer_text)}</td>
      <td>${srcLabel} (${Number(q.confidence).toFixed(2)})${q.flagged_for_review ? ' · review' : ''}<div class="muted">${esc(q.reason || '')}</div></td>
    </tr>`;
  }).join('') : '<tr><td colspan="4" class="empty">No Q&amp;A logs yet.</td></tr>';
}

refresh();
setInterval(refresh, 30000);
setInterval(() => { if (lastTaskStatus === 'running') pollTaskStatus(); }, 3000);
