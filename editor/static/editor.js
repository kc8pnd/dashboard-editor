/* Dashboard Editor JavaScript */
let currentDashId = null, currentData = null, grid = null;

async function api(method, url, body) {
  const opts = { method, headers: { 'Content-Type': 'application/json' } };
  if (body) opts.body = JSON.stringify(body);
  const r = await fetch(url, opts);
  if (r.status === 204) return null;
  return r.json();
}

async function loadDashboardList() {
  const list = await api('GET', '/api/editor/dashboards') || [];
  const el = document.getElementById('dash-list');
  el.innerHTML = list.map(d =>
    `<div class="dash-item" onclick="openDashboard('${d.id}')">
       <div class="dash-title">${esc(d.title)}</div>
       <div class="dash-meta">${d.widget_count || 0} widgets</div>
     </div>`
  ).join('');
}

function esc(s) { return (s || '').replace(/[<>&]/g, c => ({'<':'&lt;','>':'&gt;','&':'&amp;'})[c]); }

async function openDashboard(id) {
  currentDashId = id;
  const data = await api('GET', `/api/editor/dashboards/${id}`) || { title: '', widgets: [], refresh_sec: 30, local_tz: 'UTC' };
  currentData = data;
  document.getElementById('dash-title').value = data.title || '';
  document.getElementById('dash-id-display').textContent = id;
  renderCanvas(data.widgets || []);
}

function newDashboard() {
  const title = prompt('Dashboard title:');
  if (!title) return;
  api('POST', '/api/editor/dashboards', { title }).then(data => {
    if (data) { loadDashboardList(); openDashboard(data.id || data.title); }
  });
}

async function saveDashboard() {
  if (!currentDashId || !currentData) return;
  if (grid) currentData.widgets = getWidgetsFromGrid();
  currentData.title = document.getElementById('dash-title').value;
  const r = await api('PUT', `/api/editor/dashboards/${currentDashId}`, currentData);
  if (r) loadDashboardList();
}

async function deleteDashboard() {
  if (!currentDashId || !confirm('Delete dashboard?')) return;
  await api('DELETE', `/api/editor/dashboards/${currentDashId}`);
  currentDashId = null; currentData = null;
  document.getElementById('editor-canvas').innerHTML = '';
  document.getElementById('dash-title').value = '';
  document.getElementById('dash-id-display').textContent = '';
  loadDashboardList();
}

function renderCanvas(widgets) {
  const canvas = document.getElementById('editor-canvas');
  canvas.innerHTML = '';
  if (!widgets.length) { document.getElementById('empty-msg').style.display = 'block'; return; }
  document.getElementById('empty-msg').style.display = 'none';
  widgets.forEach(w => {
    const el = document.createElement('div');
    el.className = 'grid-stack-item';
    el.dataset.gsId = w.id;
    el.dataset.gsX = w.pos.col - 1;
    el.dataset.gsY = w.pos.row - 1;
    el.dataset.gsW = w.pos.w;
    el.dataset.gsH = w.pos.h;
    el.innerHTML = `<div class="grid-stack-item-content widget-card" onclick="selectWidget('${w.id}')">
      <div class="widget-type-badge">${w.type}</div>
      <div class="widget-card-title">${esc(w.title) || 'Widget'}</div>
      <div class="widget-card-tag">${esc(w.config.tag) || 'no tag'}</div>
    </div>`;
    canvas.appendChild(el);
  });
  initGrid();
}

function initGrid() {
  grid = GridStack.init({ margin: 8, cellHeight: 60, minRow: 1, minCol: 1, staticGrid: false }, '#editor-canvas');
}

function getWidgetsFromGrid() {
  if (!grid) return currentData?.widgets || [];
  const items = [];
  grid.getItems().forEach(el => {
    const id = el.dataset.gsId || el.getAttribute('data-gs-id');
    const x = parseInt(el.dataset.gsX || el.getAttribute('data-gs-x') || 0);
    const y = parseInt(el.dataset.gsY || el.getAttribute('data-gs-y') || 0);
    const w = parseInt(el.dataset.gsW || el.getAttribute('data-gs-width') || 3);
    const h = parseInt(el.dataset.gsH || el.getAttribute('data-gs-height') || 2);
    const existing = (currentData?.widgets || []).find(w => w.id === id);
    if (existing) {
      existing.pos = { row: y + 1, col: x + 1, w, h };
      items.push(existing);
    }
  });
  return items;
}

function selectWidget(id) {
  const w = (currentData?.widgets || []).find(x => x.id === id);
  if (!w) return;
  const panel = document.getElementById('config-content');
  const types = ['chart','value','gauge','run-status','table'];
  panel.innerHTML = `
    <label>ID <input value="${esc(w.id)}" disabled class="cfg-id"></label>
    <label>Type <select class="cfg-type">${types.map(t => `<option value="${t}" ${t === w.type ? 'selected' : ''}>${t}</option>`).join('')}</select></label>
    <label>Title <input value="${esc(w.title)}" class="cfg-title"></label>
    <label>PI Tag <div class="tag-row"><input value="${esc(w.config.tag)}" class="cfg-tag"><button onclick="openTagSearch()">🔍</button></div></label>
    <label>Units <input value="${esc(w.config.units || '')}" class="cfg-units"></label>
    <label>Display <select class="cfg-display"><option value="line" ${w.config.display==='line'?'selected':''}>Line</option><option value="bar" ${w.config.display==='bar'?'selected':''}>Bar</option></select></label>
    <button onclick="applyWidgetConfig('${w.id}')" class="apply-btn">Apply</button>
    <button onclick="deleteWidget('${w.id}')" class="danger">Remove Widget</button>
  `;
}

function applyWidgetConfig(id) {
  const w = (currentData?.widgets || []).find(x => x.id === id);
  if (!w) return;
  const panel = document.getElementById('config-content');
  w.type = panel.querySelector('.cfg-type')?.value || w.type;
  w.title = panel.querySelector('.cfg-title')?.value || w.title;
  w.config = w.config || {};
  w.config.tag = panel.querySelector('.cfg-tag')?.value || w.config.tag;
  w.config.units = panel.querySelector('.cfg-units')?.value || w.config.units;
  w.config.display = panel.querySelector('.cfg-display')?.value || w.config.display;
  renderCanvas(currentData.widgets);
}

async function addWidget(type) {
  if (!currentDashId) { alert('Create or open a dashboard first'); return; }
  const data = await api('POST', `/api/editor/dashboards/${currentDashId}/widgets`, {
    type, title: `New ${type}`,
    pos: { row: 1, col: 1, w: type === 'value' ? 3 : 4, h: 2 },
    config: { tag: '', display: 'line', color: '#4CAF50', units: '' }
  });
  if (data) { currentData.widgets.push(data); renderCanvas(currentData.widgets); }
}

async function deleteWidget(id) {
  if (!currentDashId || !confirm('Remove widget?')) return;
  await api('DELETE', `/api/editor/dashboards/${currentDashId}/widgets/${id}`);
  currentData.widgets = (currentData.widgets || []).filter(w => w.id !== id);
  renderCanvas(currentData.widgets);
  if (!currentData.widgets.length) document.getElementById('config-content').innerHTML =
    '<p class="muted">Select a widget to configure</p>';
}

function previewDashboard() { window.open(`/display/${currentDashId}`, '_blank'); }

// --- Tag browser ---
let tagCallback = null;
function openTagSearch() {
  const modal = document.getElementById('tag-modal');
  modal.style.display = 'flex';
  document.getElementById('tag-search').value = '';
  document.getElementById('tag-results').innerHTML = '<p class="muted">Type to search PI tags...</p>';
}
function closeTagModal() { document.getElementById('tag-modal').style.display = 'none'; }
async function searchTags(ev) {
  const q = ev.target.value;
  if (q.length < 2) return;
  const results = await api('GET', `/api/pi/search?q=${encodeURIComponent(q)}`);
  const el = document.getElementById('tag-results');
  if (!results || !results.length) { el.innerHTML = '<p class="muted">No results</p>'; return; }
  el.innerHTML = results.slice(0, 30).map(r =>
    `<div class="tag-result" onclick="pickTag('${esc(r.name)}')">
       <span class="tag-name">${esc(r.name)}</span>
       <span class="tag-meta">${esc(r.descriptor)} ${esc(r.engunits)}</span>
     </div>`
  ).join('');
}
function pickTag(name) {
  const tagInput = document.querySelector('.cfg-tag');
  if (tagInput) tagInput.value = name;
  closeTagModal();
}

// Init
document.addEventListener('DOMContentLoaded', () => { loadDashboardList(); });
