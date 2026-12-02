"""Node VM tests for large-scale UI optimizations in isasim_gui."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest

NODE = shutil.which("node")
INDEX_HTML = Path(__file__).resolve().parents[2] / "rpkbin" / "app" / "isasim_gui" / "static" / "index.html"


def _extract_script(html: str) -> str:
    match = re.search(r"<script>([\s\S]*?)</script>", html)
    assert match is not None
    return match.group(1)


def _run_node(checks: str) -> None:
    if NODE is None:
        pytest.skip("Node.js is required")
    script = _extract_script(INDEX_HTML.read_text(encoding="utf-8"))
    harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');

const nodes = new Map();
const docListeners = {};
const winListeners = {};
const storageMap = new Map();

function makeClassList(el) {
  const set = new Set();
  const sync = () => { el._className = Array.from(set).join(' '); };
  return {
    add(...names) { names.forEach(n => { if (n) set.add(n); }); sync(); },
    remove(...names) { names.forEach(n => set.delete(n)); sync(); },
    toggle(name, force) {
      if (force === undefined) {
        if (set.has(name)) set.delete(name); else set.add(name);
      } else if (force) set.add(name);
      else set.delete(name);
      sync();
      return set.has(name);
    },
    contains(name) { return set.has(name); },
    _resetFromString(str) {
      set.clear();
      String(str || '').split(/\s+/).filter(Boolean).forEach(n => set.add(n));
      sync();
    }
  };
}

function makeElement(id, tagName = 'DIV') {
  const el = {
    id,
    tagName,
    type: tagName === 'INPUT' ? 'text' : '',
    _className: '',
    get className() { return this._className; },
    set className(v) { this.classList._resetFromString(v); },
    dataset: {},
    style: {
      props: {},
      setProperty(k, v) { this.props[k] = v; },
      getPropertyValue(k) { return this.props[k] || ''; },
    },
    value: '',
    checked: id === 'hideUninit',
    hidden: id === 'memAliasModal' || id === 'memPagerBar',
    disabled: false,
    placeholder: '',
    title: '',
    innerHTML: '',
    innerText: '',
    textContent: '',
    children: [],
    attributes: {},
    listeners: {},
    offsetWidth: 100,
    isConnected: true,
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return Object.hasOwn(this.attributes, k) ? this.attributes[k] : null; },
    removeAttribute(k) { delete this.attributes[k]; },
    hasAttribute(k) { return Object.hasOwn(this.attributes, k); },
    addEventListener(ev, fn) { (this.listeners[ev] ??= []).push(fn); },
    removeEventListener(ev, fn) {
      if (this.listeners[ev]) this.listeners[ev] = this.listeners[ev].filter(f => f !== fn);
    },
    focus() { document.activeElement = this; },
    select() {},
    appendChild(child) {
      child.parentElement = this;
      this.children.push(child);
      return child;
    },
    remove() {
      if (this.parentElement && Array.isArray(this.parentElement.children)) {
        this.parentElement.children = this.parentElement.children.filter(c => c !== this);
      }
    },
    replaceChildren(...items) { this.children = items; },
    querySelector(sel) {
      if (sel === 'input') return this.children.find(c => c.tagName === 'INPUT') || null;
      return null;
    },
    querySelectorAll() { return []; },
    closest() { return null; },
    getBoundingClientRect() { return { left: 10, top: 10, right: 80, bottom: 30, width: 70, height: 20 }; },
    scrollIntoView() {},
  };
  el.classList = makeClassList(el);
  return el;
}

const tagHints = {
  spaceSelect: 'SELECT',
  sourceSelect: 'SELECT',
  hideUninit: 'INPUT',
  memFilter: 'INPUT',
  memJumpInput: 'INPUT',
  maxStepsInput: 'INPUT',
  regFilterInput: 'INPUT',
  constFilterInput: 'INPUT',
  regAliasFilterInput: 'INPUT',
  condPopoverInput: 'INPUT',
  watchTargetInput: 'INPUT',
  watchCondInput: 'INPUT',
  memAliasModalSearch: 'INPUT',
};

function getEl(id) {
  if (!nodes.has(id)) nodes.set(id, makeElement(id, tagHints[id] || 'DIV'));
  return nodes.get(id);
}

const bodyEl = makeElement('__body__', 'BODY');
const docEl = makeElement('__html__', 'HTML');

const document = {
  body: bodyEl,
  documentElement: docEl,
  activeElement: bodyEl,
  getElementById: getEl,
  querySelector(sel) {
    if (sel === 'meta[name="isasim-token"]') return { content: 'test-token' };
    return null;
  },
  querySelectorAll() { return []; },
  createElement(tag) { return makeElement('', String(tag).toUpperCase()); },
  addEventListener(ev, fn) { (docListeners[ev] ??= []).push(fn); },
};

const localStorage = {
  getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
  setItem(k, v) { storageMap.set(k, String(v)); },
  removeItem(k) { storageMap.delete(k); },
};

function makeState(overrides = {}) {
  const status = {
    stop_reason: 'ready',
    error: null,
    detail: '',
    cycle: 0,
    steps: 0,
    instructions: 0,
    pc: 0,
    pc_hex: '0x0000',
    can_step_back: false,
    step_back_reason: null,
    can_step_depth: true,
    step_depth_reason: null,
    active_file: 'main.asm',
    active_file_path: '/tmp/main.asm',
    program_path: '/tmp/main.asm',
    active_line: 1,
    ...(overrides.status || {}),
  };
  const out = {
    status,
    registers: overrides.registers || [
      { name: 'pc', bits: 8, is_flag: false, value: status.pc, hex: status.pc_hex, unsigned: status.pc, unsigned_str: String(status.pc), signed: status.pc, signed_str: String(status.pc), changed: false, old_hex: null, fields: [] },
      { name: 'r0', bits: 16, is_flag: false, value: 0, hex: '0x0000', unsigned: 0, unsigned_str: '0', signed: 0, signed_str: '0', changed: false, old_hex: null, fields: [] },
    ],
    aliases: overrides.aliases || [],
    mem_aliases: overrides.mem_aliases || [],
    constants: overrides.constants || {},
    constants_display: overrides.constants_display || {},
    watchpoints: overrides.watchpoints || [],
    memory: overrides.memory || {
      spaces: ['data'],
      current_space: 'data',
      cells: [],
      filter_errors: [],
    },
    trace: overrides.trace || [],
  };
  if (Object.hasOwn(overrides, 'files')) out.files = overrides.files;
  else {
    out.files = {
      'main.asm': [{ line: 1, text: 'LDI r0, 1', addr: 0, addr_hex: '0x0000', cells_hex: '1001', is_instr: true, addresses: [0], bp_cond: null, is_pc: true }],
    };
  }
  if (Object.hasOwn(overrides, 'files_unchanged')) out.files_unchanged = overrides.files_unchanged;
  if (Object.hasOwn(overrides, 'breakpoints')) out.breakpoints = overrides.breakpoints;
  if (Object.hasOwn(overrides, 'pc_lines')) out.pc_lines = overrides.pc_lines;
  return out;
}

let fetchHandler = async () => ({
  ok: true,
  status: 200,
  async json() { return makeState(); },
  async text() { return JSON.stringify(makeState()); },
});

const sandbox = vm.createContext({
  document,
  localStorage,
  location: { host: '127.0.0.1:8000' },
  innerWidth: 1280,
  innerHeight: 800,
  navigator: {},
  assert,
  URLSearchParams,
  AbortController,
  Option: function(text, value) { return { textContent: text, text, value, title: '' }; },
  getComputedStyle: () => ({ getPropertyValue: () => '' }),
  matchMedia: () => ({ matches: false }),
  requestAnimationFrame: fn => fn(),
  setTimeout,
  clearTimeout,
  console,
  addEventListener(ev, fn) { (winListeners[ev] ??= []).push(fn); },
  removeEventListener() {},
  fetch: (url, init) => fetchHandler(url, init),
  makeState,
  makeElement,
  getEl,
  docListeners,
  winListeners,
  storageMap,
  setFetchHandler(fn) { fetchHandler = fn; },
});
sandbox.window = sandbox;
vm.runInContext(SCRIPT, sandbox);
""".replace("SCRIPT", json.dumps(script))

    full = (
        harness
        + "\nconst __p = vm.runInContext("
        + json.dumps("(async () => {\n" + checks + "\n})()")
        + ", sandbox);\n"
        + "__p.catch(e => { console.error(e); process.exitCode = 1; });"
    )
    proc = subprocess.run([NODE, "-"], input=full.encode("utf-8"), capture_output=True, timeout=20)
    assert proc.returncode == 0, (proc.stdout + proc.stderr).decode("utf-8", errors="replace")


def test_virtual_asm_scrolling_and_locate_trace_line():
    _run_node(r"""
const bigRows = [];
for (let i = 1; i <= 30000; i++) {
  bigRows.push({
    line: i,
    text: `ADD r0, ${i % 16}`,
    addr: i - 1,
    addr_hex: '0x' + (i - 1).toString(16).padStart(4, '0'),
    cells_hex: '0001',
    is_instr: true,
    addresses: [i - 1],
    bp_cond: null,
    is_pc: i === 1,
  });
}

const st = makeState({
  files: { 'big.asm': bigRows },
  status: { active_file: 'big.asm', active_file_path: '/tmp/big.asm', pc: 0, files_version: 'v-big' },
});
render(st);

const asmBody = getEl('asmBody');
const asmScroll = getEl('asmScroll');
const trCount = (asmBody.innerHTML.match(/<tr\b/g) || []).length;
assert.ok(trCount > 10 && trCount < 150, `Expected windowed rows (<150), got ${trCount}`);
assert.ok(asmBody.innerHTML.includes('id="row-1"'));
assert.ok(asmBody.innerHTML.includes('vscroll-spacer'));
assert.equal(getEl('asmTable').style.getPropertyValue('--line-num-ch'), '5.8ch');

// Scroll down to ~line 10000 twice to verify sync requestAnimationFrame does not stall scroll listener
asmScroll.clientHeight = 520;
asmScroll.scrollTop = 10000 * asmRowHeight;
for (const fn of (asmScroll.listeners.scroll || [])) fn();
assert.ok(asmBody.innerHTML.includes('id="row-10001"'));

asmScroll.scrollTop = 15000 * asmRowHeight;
for (const fn of (asmScroll.listeners.scroll || [])) fn();
assert.ok(asmBody.innerHTML.includes('id="row-15001"'));

// locateTraceLine(file, 25000) scrolls synchronously, renders row-25000, and flashes it
locateTraceLine('big.asm', 25000);
assert.ok(asmBody.innerHTML.includes('id="row-25000"'));
assert.ok(getEl('row-25000').classList.contains('trace-flash-row'));
assert.ok(asmScroll.scrollTop > 20000 * asmRowHeight);

// highlightCache cap resets safely past 10000 entries
highlightCache.clear();
const rs = getRegSet();
for (let i = 0; i < 10005; i++) {
  highlightAsm(`LDI r0, ${i}`, true, rs);
}
assert.ok(highlightCache.size < 100);
""")


def test_files_version_incremental_caching():
    _run_node(r"""
const seenGetUrls = [];
const seenActions = [];
let callIdx = 0;

const initialFiles = {
  'main.asm': [
    { line: 1, text: 'LDI r0, 1', addr: 0, addr_hex: '0x0000', cells_hex: '1001', is_instr: true, addresses: [0], bp_cond: null, is_pc: true },
    { line: 2, text: 'LDI r0, 2', addr: 1, addr_hex: '0x0001', cells_hex: '1002', is_instr: true, addresses: [1], bp_cond: null, is_pc: false },
  ],
};

setFetchHandler(async (url, init) => {
  callIdx++;
  if (url.startsWith('/api/state')) {
    seenGetUrls.push(url);
    return {
      ok: true, status: 200,
      async json() {
        return makeState({
          files: initialFiles,
          constants: { K: 7 },
          constants_display: { K: { hex: '0x7', unsigned_str: '7', signed_str: '7' } },
          breakpoints: [],
          pc_lines: [['main.asm', 1]],
          status: { pc: 0, pc_hex: '0x0000', files_version: 'ver-1' },
        });
      },
      async text() { return ''; },
    };
  }
  const body = JSON.parse(init.body);
  seenActions.push(body);
  if (body.action === 'step_in') {
    const resp = makeState({
      files_unchanged: true,
      breakpoints: [{ file: 'main.asm', line: 2, condition: 'r0 == 1' }],
      pc_lines: [['main.asm', 2]],
      status: { pc: 1, pc_hex: '0x0001', steps: 1, files_version: 'ver-1' },
    });
    delete resp.files;
    delete resp.constants;
    delete resp.constants_display;
    return { ok: true, status: 200, async json() { return resp; }, async text() { return ''; } };
  }
  if (body.action === 'breakpoint') {
    const resp = makeState({
      files_unchanged: true,
      breakpoints: [],
      pc_lines: [['main.asm', 2]],
      status: { pc: 1, pc_hex: '0x0001', steps: 1, files_version: 'ver-1' },
    });
    delete resp.files;
    delete resp.constants;
    delete resp.constants_display;
    return { ok: true, status: 200, async json() { return resp; }, async text() { return ''; } };
  }
  // reload
  return {
    ok: true, status: 200,
    async json() {
      return makeState({
        files: {
          'main.asm': [
            { line: 1, text: 'NOP', addr: 0, addr_hex: '0x0000', cells_hex: '0000', is_instr: true, addresses: [0], bp_cond: null, is_pc: true },
          ],
        },
        constants: { K: 9 },
        constants_display: { K: { hex: '0x9', unsigned_str: '9', signed_str: '9' } },
        breakpoints: [],
        pc_lines: [['main.asm', 1]],
        status: { pc: 0, pc_hex: '0x0000', files_version: 'ver-2' },
      });
    },
    async text() { return ''; },
  };
});

// Reset cache state before initial fetch
cachedFiles = null;
cachedConstants = null;
cachedConstantsDisplay = null;
cachedFilesVersion = null;
await fetchState();
assert.ok(!seenGetUrls[0].includes('files_version='), 'Initial fetchState must omit files_version');
assert.equal(cachedFilesVersion, 'ver-1');

// Subsequent fetchState sends files_version
await fetchState();
assert.ok(seenGetUrls[1].includes('files_version=ver-1'));

// step_in sends files_version and merges cachedFiles + cachedConstants + overlay breakpoints/pc_lines
await act('step_in');
assert.equal(seenActions[0].files_version, 'ver-1');
assert.equal(state.constants.K, 7);
const htmlAfterStep = getEl('asmBody').innerHTML;
assert.ok(htmlAfterStep.includes('class="asm-row pc-row" id="row-2"'));
assert.ok(!htmlAfterStep.includes('class="asm-row pc-row" id="row-1"'));
assert.ok(htmlAfterStep.includes('if r0 == 1'));

// clearCondOnLine uses overlay bpByFile even when cached row had bp_cond=null
clearCondOnLine(2);
await new Promise(r => setTimeout(r, 0));
assert.equal(seenActions[1].action, 'breakpoint');
assert.equal(seenActions[1].condition, '');

// reload omits files_version, clears highlightCache, and updates cachedFilesVersion + cachedConstants to ver-2
highlightCache.set('1:STALE', 'stale');
await act('reload');
assert.equal(Object.hasOwn(seenActions[2], 'files_version'), false);
assert.equal(cachedFilesVersion, 'ver-2');
assert.equal(state.constants.K, 9);
assert.ok(getEl('asmBody').innerHTML.includes('NOP'));
assert.equal(highlightCache.has('1:STALE'), false);
""")


def test_memory_filter_sync_and_pager_bar():
    _run_node(r"""
const seenUrls = [];
let nextResponse = null;

setFetchHandler(async (url) => {
  seenUrls.push(url);
  return {
    ok: true, status: 200,
    async json() { return nextResponse; },
    async text() { return ''; },
  };
});

memFilterSynced = false;
memFilterDirty = false;
memCurrentPage = 0;
pendingMemJump = null;
getEl('memFilter').value = '';

nextResponse = makeState({
  memory: {
    spaces: ['data'],
    current_space: 'data',
    filter: '0x00..0x3f',
    truncated: false,
    page: 0,
    total_pages: 1,
    total_cells: 2,
    cells: [
      { addr: 0, addr_hex: '0x0000', initialized: true, value: 1, hex: '0x01', unsigned: 1, unsigned_str: '1', signed: 1, signed_str: '1', changed: false },
    ],
    filter_errors: [],
  },
});

// Initial fetchState must NOT send filter= before backend default sync
await fetchState();
assert.ok(!seenUrls[0].includes('filter='), `Unexpected filter in initial URL: ${seenUrls[0]}`);
assert.equal(getEl('memFilter').value, '0x00..0x3f');
assert.equal(memFilterSynced, true);
assert.equal(getEl('memPagerBar').hidden, true);

// Truncated paged memory response enables #memPagerBar
nextResponse = makeState({
  memory: {
    spaces: ['data'],
    current_space: 'data',
    filter: '0x00..0x3f',
    truncated: true,
    page: 0,
    total_pages: 4,
    total_cells: 1024,
    window_start_hex: '0x0000',
    window_end_hex: '0x00ff',
    cells: [
      { addr: 0, addr_hex: '0x0000', initialized: true, value: 1, hex: '0x01', unsigned: 1, unsigned_str: '1', signed: 1, signed_str: '1', changed: false },
    ],
    filter_errors: [],
  },
});
await fetchState();
assert.ok(seenUrls[1].includes('filter=0x00..0x3f'));
assert.ok(seenUrls[1].includes('mem_page=0'));
assert.equal(getEl('memPagerBar').hidden, false);
assert.equal(getEl('memPagerInfo').textContent, '0x0000..0x00ff (1/4, 1024 cells)');
assert.equal(getEl('btnMemPrev').disabled, true);
assert.equal(getEl('btnMemNext').disabled, false);

// stepMemPage(1) requests mem_page=1
nextResponse.memory.page = 1;
nextResponse.memory.window_start_hex = '0x0100';
nextResponse.memory.window_end_hex = '0x01ff';
stepMemPage(1);
await new Promise(r => setTimeout(r, 0));
assert.ok(seenUrls[2].includes('mem_page=1'));
assert.equal(getEl('memPagerInfo').textContent, '0x0100..0x01ff (2/4, 1024 cells)');
assert.equal(getEl('btnMemPrev').disabled, false);

// jumpMemAddr() sends mem_jump and resets pendingMemJump after render
getEl('memJumpInput').value = '0x0200';
nextResponse.memory.page = 2;
jumpMemAddr();
await new Promise(r => setTimeout(r, 0));
assert.ok(seenUrls[3].includes('mem_jump=0x0200'));
assert.equal(pendingMemJump, null);

// Changing filter resets memCurrentPage to 0
memCurrentPage = 3;
onMemFilterChange();
await new Promise(r => setTimeout(r, 0));
assert.ok(seenUrls[4].includes('mem_page=0'));
""")


def test_device_owned_memory_cells_and_mem_aliases():
    _run_node(r"""
memAliasLoaded = false;
storageMap.set('isasim_tracked_mem_aliases:/tmp/main.asm', JSON.stringify(['DEV_REG', 'DEV_UNAVAIL', 'RAM_VAR']));

render(makeState({
  status: { program_path: '/tmp/main.asm' },
  memory: {
    spaces: ['data'],
    current_space: 'data',
    cells: [
      { addr: 0, addr_hex: '0x0000', device: true, initialized: true, value: 171, hex: '0xab', unsigned: 171, unsigned_str: '171', signed: -85, signed_str: '-85', changed: false },
      { addr: 1, addr_hex: '0x0001', device: true, initialized: false, value: null, hex: '--', unsigned: null, unsigned_str: null, signed: null, signed_str: null, changed: false },
      { addr: 2, addr_hex: '0x0002', device: false, initialized: true, value: 5, hex: '0x05', unsigned: 5, unsigned_str: '5', signed: 5, signed_str: '5', changed: false },
    ],
    filter_errors: [],
  },
  mem_aliases: [
    { name: 'DEV_REG', target: 'data[0x0000]', device: true, initialized: true, value: 171, hex: '0xab', unsigned_str: '171', signed_str: '-85', changed: false },
    { name: 'DEV_UNAVAIL', target: 'data[0x0001]', device: true, initialized: false, value: null, hex: '--', unsigned_str: null, signed_str: null, changed: false },
    { name: 'RAM_VAR', target: 'data[0x0002]', device: false, initialized: true, value: 5, hex: '0x05', unsigned_str: '5', signed_str: '5', changed: false },
  ],
}));

const memHtml = getEl('memBody').innerHTML;
assert.ok(memHtml.includes('class="dev-badge"'));
assert.ok(memHtml.includes('(device-owned read-only)'));
assert.ok(memHtml.includes('0xab'));
assert.ok(memHtml.includes('Unavailable (device-owned cell)'));
// Only the non-device cell (3 columns) has editable/ondblclick
assert.equal((memHtml.match(/startInlinePoke/g) || []).length, 3);

const aliasHtml = getEl('memAliasBody').innerHTML;
assert.ok(aliasHtml.includes('class="dev-badge"'));
assert.ok(aliasHtml.includes('(device-owned read-only)'));
assert.ok(aliasHtml.includes('Unavailable (device-owned cell)'));
// Only RAM_VAR (3 columns) is editable
assert.equal((aliasHtml.match(/startInlinePoke/g) || []).length, 3);
""")


def test_storage_key_and_run_max_steps():
    _run_node(r"""
const postedActions = [];
setFetchHandler(async (url, init) => {
  if (url.startsWith('/api/action')) {
    postedActions.push(JSON.parse(init.body));
  }
  return {
    ok: true, status: 200,
    async json() { return makeState({ status: { max_steps: 25000 } }); },
    async text() { return ''; },
  };
});

// storage_key takes precedence over program_path
memAliasLoaded = false;
initTrackedMemAliases(makeState({
  status: { storage_key: 'proj-key-123', program_path: '/tmp/main.asm' },
}));
assert.equal(memAliasStorageKey, 'isasim_tracked_mem_aliases:proj-key-123');

// Fallback to program_path when storage_key is absent
memAliasLoaded = false;
initTrackedMemAliases(makeState({
  status: { program_path: '/tmp/fallback.asm' },
}));
assert.equal(memAliasStorageKey, 'isasim_tracked_mem_aliases:/tmp/fallback.asm');

// render syncs maxStepsInput from status.max_steps when runMaxSteps is null
runMaxSteps = null;
render(makeState({ status: { max_steps: 25000 } }));
assert.equal(getEl('maxStepsInput').value, '25000');

// Invalid input restores previous valid value
setRunMaxSteps('0');
assert.equal(runMaxSteps, null);
assert.equal(getEl('maxStepsInput').value, '25000');
setRunMaxSteps('abc');
assert.equal(getEl('maxStepsInput').value, '25000');

// Valid setRunMaxSteps persists and attaches max_steps to continue / run_to_cursor
setRunMaxSteps('100000');
assert.equal(runMaxSteps, 100000);
assert.equal(localStorage.getItem('isasim_run_max_steps'), '100000');
assert.equal(getEl('maxStepsInput').value, '100000');

await act('continue');
assert.equal(postedActions[0].max_steps, 100000);

await act('run_to_cursor', { file: 'main.asm', line: 1 });
assert.equal(postedActions[1].max_steps, 100000);

await act('continue', { max_steps: 777 });
assert.equal(postedActions[2].max_steps, 777);

// resetUiSettings clears isasim_run_max_steps
resetUiSettings();
assert.equal(runMaxSteps, null);
assert.equal(localStorage.getItem('isasim_run_max_steps'), null);
assert.equal(getEl('maxStepsInput').value, '25000');
""")
