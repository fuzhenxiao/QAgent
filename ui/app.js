'use strict';

const byId = id => document.getElementById(id);
const defaultPrompt = byId('request').placeholder;
byId('request').addEventListener('focus', () => { byId('request').placeholder = ''; });
byId('request').addEventListener('blur', () => {
  if (!byId('request').value.trim()) byId('request').placeholder = defaultPrompt;
});
const state = {nodes: [], edges: [], stitched: '', compiled: '', view: 'stitched', serial: 0, busy: false};
let configQueue = Promise.resolve();

async function api(path, data) {
  const response = await fetch(path, data === undefined ? {} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)
  });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || 'Request failed');
  return payload;
}

function connection(status) {
  byId('llm-status').className = `status-dot ${status}`;
  byId('llm-status').parentElement.setAttribute('aria-label', `LLM ${status || 'untested'}`);
}

function configValues() {
  return {provider: byId('provider').value.trim(), model: byId('model').value, api_key: byId('api-key').value};
}

function queueConfig(path) {
  const values = configValues();
  configQueue = configQueue.catch(() => {}).then(async () => {
    const result = await api(path, values);
    if (byId('api-key').value === values.api_key) {
      byId('api-key').value = '';
      if (values.api_key || result.api_key_set) byId('api-key').placeholder = '********';
    }
    return result;
  });
  return configQueue;
}

for (const id of ['provider', 'model', 'api-key']) {
  byId(id).addEventListener('input', () => connection(''));
  byId(id).addEventListener('change', () => {
    queueConfig('/api/config').catch(() => connection('failed'));
  });
}

byId('test').addEventListener('click', async () => {
  byId('test').disabled = true;
  connection('');
  try {
    const result = await queueConfig('/api/llm/test');
    connection(result.connected ? 'connected' : 'failed');
  } catch {
    connection('failed');
  } finally {
    byId('test').disabled = false;
  }
});

function activateTab(name, focus = false) {
  document.querySelectorAll('[data-tab]').forEach(button => {
    const active = button.dataset.tab === name;
    button.setAttribute('aria-selected', String(active));
    button.tabIndex = active ? 0 : -1;
    byId(`panel-${button.dataset.tab}`).hidden = !active;
    if (active && focus) button.focus();
  });
}

const tabs = Array.from(document.querySelectorAll('[data-tab]'));
tabs.forEach((button, index) => {
  button.addEventListener('click', () => activateTab(button.dataset.tab));
  button.addEventListener('keydown', event => {
    let next;
    if (event.key === 'ArrowRight') next = (index + 1) % tabs.length;
    if (event.key === 'ArrowLeft') next = (index + tabs.length - 1) % tabs.length;
    if (event.key === 'Home') next = 0;
    if (event.key === 'End') next = tabs.length - 1;
    if (next !== undefined) {
      event.preventDefault();
      activateTab(tabs[next].dataset.tab, true);
    }
  });
});

function hardwareValues() {
  return {
    backend: byId('backend').value,
    opt_level: Number(byId('opt-level').value),
    reuse_qubits: byId('reuse-qubits').checked,
    max_readout_error: byId('max-readout-error').value === '' ? null : Number(byId('max-readout-error').value),
    constraint_file: byId('constraint').value || null
  };
}

function displayQasm() {
  byId('qasm-code').textContent = state[state.view];
  byId('qasm').setAttribute('aria-label', state.view === 'stitched' ? 'Stitched QASM' : 'Compiled QASM');
  for (const name of ['stitched', 'compiled']) byId(name).setAttribute('aria-pressed', String(name === state.view));
  byId('copy').disabled = !state[state.view];
  byId('download').disabled = !state[state.view];
}

for (const name of ['stitched', 'compiled']) {
  byId(name).addEventListener('click', () => { state.view = name; displayQasm(); });
}
byId('copy').addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText(state[state.view]);
    byId('copy').textContent = 'Copied';
  } catch {
    const selection = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(byId('qasm-code'));
    selection.removeAllRanges();
    selection.addRange(range);
    byId('copy').textContent = document.execCommand('copy') ? 'Copied' : 'Copy failed';
    selection.removeAllRanges();
  }
  setTimeout(() => { byId('copy').textContent = 'Copy'; }, 1200);
});
byId('download').addEventListener('click', () => {
  const url = URL.createObjectURL(new Blob([state[state.view]], {type: 'text/plain'}));
  const link = document.createElement('a');
  link.href = url;
  link.download = `${state.view}.qasm`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});

function svgElement(name, attrs = {}, text = '') {
  const element = document.createElementNS('http:' + String.fromCharCode(47, 47) + 'www.w3.org/2000/svg', name);
  for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
  element.textContent = text;
  return element;
}

function renderDag() {
  const svg = byId('dag');
  svg.replaceChildren();
  const defs = svgElement('defs');
  for (const mode of ['quantum', 'classical']) {
    const marker = svgElement('marker', {id: `arrow-${mode}`, viewBox: '0 0 10 10', refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: 'auto'});
    marker.append(svgElement('path', {d: 'M 0 0 L 10 5 L 0 10 Z', fill: mode === 'quantum' ? '#000000' : '#8a9099'}));
    defs.append(marker);
  }
  svg.append(defs);
  const ids = new Set(state.nodes.map(node => node.id));
  const degrees = new Map(state.nodes.map(node => [node.id, 0]));
  const levels = new Map(state.nodes.map(node => [node.id, 0]));
  const validEdges = state.edges.filter(edge => ids.has(edge.source) && ids.has(edge.target));
  validEdges.forEach(edge => degrees.set(edge.target, degrees.get(edge.target) + 1));
  const queue = state.nodes.filter(node => degrees.get(node.id) === 0).map(node => node.id);
  for (let i = 0; i < queue.length; i += 1) {
    for (const edge of validEdges.filter(item => item.source === queue[i])) {
      levels.set(edge.target, Math.max(levels.get(edge.target), levels.get(edge.source) + 1));
      degrees.set(edge.target, degrees.get(edge.target) - 1);
      if (degrees.get(edge.target) === 0) queue.push(edge.target);
    }
  }
  const rows = new Map();
  const positions = new Map();
  state.nodes.forEach(node => {
    const level = levels.get(node.id);
    const row = rows.get(level) || 0;
    positions.set(node.id, {x: 30 + level * 220, y: 35 + row * 95});
    rows.set(level, row + 1);
  });
  const width = Math.max(800, ...Array.from(positions.values(), point => point.x + 190));
  const height = Math.max(220, ...Array.from(positions.values(), point => point.y + 95));
  svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
  for (const edge of validEdges) {
    const source = positions.get(edge.source);
    const target = positions.get(edge.target);
    const mode = edge.transfer_mode === 'classical' ? 'classical' : 'quantum';
    const x1 = source.x + 160;
    const y1 = source.y + 28;
    const x2 = target.x;
    const y2 = target.y + 28;
    const middle = (x1 + x2) / 2;
    svg.append(svgElement('path', {d: `M ${x1} ${y1} H ${middle} V ${y2} H ${x2}`, class: `edge ${mode}`, 'marker-end': `url(#arrow-${mode})`}));
  }
  for (const node of state.nodes) {
    const point = positions.get(node.id);
    svg.append(svgElement('rect', {x: point.x, y: point.y, width: 160, height: 56, class: 'node'}));
    svg.append(svgElement('text', {x: point.x + 12, y: point.y + 23}, node.name));
    svg.append(svgElement('text', {x: point.x + 12, y: point.y + 42, class: 'muted'}, `${node.id} · ${node.qubits}q`));
  }
}

function renderCounts(counts = {}) {
  const svg = byId('counts');
  svg.replaceChildren();
  const entries = Object.entries(counts).sort((a, b) => b[1] - a[1]).slice(0, 10);
  const width = Math.max(800, entries.length * 110 + 60);
  svg.setAttribute('viewBox', `0 0 ${width} 250`);
  svg.append(svgElement('text', {x: 24, y: 26, class: 'muted'}, 'SIMULATION'));
  svg.append(svgElement('line', {x1: 30, y1: 205, x2: width - 30, y2: 205, class: 'axis'}));
  const max = Math.max(1, ...entries.map(entry => Number(entry[1])));
  const step = (width - 60) / Math.max(1, entries.length);
  entries.forEach(([bits, count], index) => {
    const height = 140 * Number(count) / max;
    const x = 30 + index * step + step * 0.2;
    svg.append(svgElement('rect', {x, y: 205 - height, width: step * 0.6, height, class: 'bar'}));
    svg.append(svgElement('text', {x: x + step * 0.3, y: 195 - height, 'text-anchor': 'middle'}, String(count)));
    svg.append(svgElement('text', {x: x + step * 0.3, y: 227, 'text-anchor': 'middle'}, bits));
  });
}

function populateSelect(id, entries) {
  const select = byId(id);
  const selected = select.value;
  select.replaceChildren(...entries.map(([value, text]) => new Option(text, value)));
  if (entries.some(entry => entry[0] === selected)) select.value = selected;
}

function updateEditor() {
  const nodes = state.nodes.map(node => [node.id, `${node.id} · ${node.name}`]);
  for (const id of ['node', 'source', 'target']) populateSelect(id, nodes);
  populateSelect('edge', state.edges.map((edge, index) => [String(index), `${edge.source} → ${edge.target} · ${edge.transfer_mode}`]));
  byId('remove-node').disabled = !nodes.length || state.busy;
  byId('remove-edge').disabled = !state.edges.length || state.busy;
  byId('add-edge').disabled = nodes.length < 2 || state.busy;
  byId('run-dag').disabled = !nodes.length || state.busy;
  renderDag();
}

function edited() {
  state.stitched = '';
  state.compiled = '';
  byId('dag-error').hidden = true;
  displayQasm();
  renderCounts();
  updateEditor();
}

byId('add-node').addEventListener('click', () => {
  if (!byId('algo').value || state.nodes.length >= 32) return;
  let id;
  do { id = `n${++state.serial}`; } while (state.nodes.some(node => node.id === id));
  state.nodes.push({id, name: byId('algo').value, qubits: Number(byId('qubits').value)});
  edited();
});
byId('remove-node').addEventListener('click', () => {
  const id = byId('node').value;
  state.nodes = state.nodes.filter(node => node.id !== id);
  state.edges = state.edges.filter(edge => edge.source !== id && edge.target !== id);
  edited();
});
byId('add-edge').addEventListener('click', () => {
  const source = byId('source').value;
  const target = byId('target').value;
  const reachable = new Set([target]);
  for (let i = 0; i < state.nodes.length; i += 1) {
    state.edges.forEach(edge => { if (reachable.has(edge.source)) reachable.add(edge.target); });
  }
  if (!source || !target || reachable.has(source) || state.edges.some(edge => edge.source === source && edge.target === target)) {
    byId('dag-error').textContent = 'Invalid edge';
    byId('dag-error').hidden = false;
    return;
  }
  state.edges.push({source, target, transfer_mode: byId('transfer').value});
  edited();
});
byId('remove-edge').addEventListener('click', () => {
  state.edges.splice(Number(byId('edge').value), 1);
  edited();
});

function applyResult(result) {
  state.stitched = result.stitched_qasm || '';
  state.compiled = result.compiled_qasm || '';
  state.nodes = (result.plan.nodes || []).map(node => ({...node, qubits: node.qubits || node.logical_parameter || node.resource_parameter || 2}));
  state.edges = (result.plan.edges || []).map(edge => ({...edge, transfer_mode: edge.transfer_mode || (/classical|measur|bitstring|parameter|feed.forward/i.test(edge.description || '') ? 'classical' : 'quantum')}));
  state.view = state.compiled ? 'compiled' : 'stitched';
  displayQasm();
  updateEditor();
  renderCounts(result.top_counts);
}

async function execute(path, data, badge, switchTab) {
  if (state.busy) return;
  state.busy = true;
  byId(badge).hidden = true;
  byId('run').disabled = true;
  for (const id of ['add-node', 'remove-node', 'add-edge', 'remove-edge', 'run-dag']) byId(id).disabled = true;
  try {
    if (path === '/api/run') await configQueue;
    const result = await api(path, data);
    if (!result.success) throw new Error(result.error || 'Run failed');
    applyResult(result);
    if (switchTab) activateTab('qasm', true);
  } catch (err) {
    byId(badge).textContent = (String(err?.message || '').replace(/\s+/g, ' ').trim() || 'Run failed').slice(0, 120);
    byId(badge).hidden = false;
  } finally {
    state.busy = false;
    byId('run').disabled = false;
    byId('add-node').disabled = !byId('algo').value;
    updateEditor();
  }
}

byId('stitch').addEventListener('change', () => {
  if (!byId('stitch').checked) byId('compile').checked = false;
});
byId('compile').addEventListener('change', () => {
  if (byId('compile').checked) byId('stitch').checked = true;
});
byId('run-form').addEventListener('submit', event => {
  event.preventDefault();
  execute('/api/run', {...hardwareValues(), model: byId('model').value, request: byId('request').value.trim() || defaultPrompt, stitch: byId('stitch').checked, compile: byId('compile').checked}, 'run-error', true);
});
byId('run-dag').addEventListener('click', () => {
  execute('/api/dag/run', {...hardwareValues(), nodes: state.nodes, edges: state.edges}, 'dag-error', false);
});

async function initialize() {
  updateEditor();
  renderCounts();
  byId('add-node').disabled = true;
  try {
    const config = await api('/api/config');
    byId('provider').value = config.provider;
    byId('model').value = config.model;
    byId('api-key').placeholder = config.api_key_masked;
    populateSelect('algo', config.kernels.map(name => [name, name]));
    if (config.kernels.includes('ghz')) byId('algo').value = 'ghz';
    byId('add-node').disabled = !config.kernels.length;
  } catch {
    connection('failed');
  }
}
initialize();
