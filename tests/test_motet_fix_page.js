'use strict';
// Run the actual page glue with the real client and text-only view. No provider,
// server, persistent storage or owner's folders are involved.
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const assert = require('node:assert/strict');
const {test} = require('node:test');
const client = require('../src/web/motet-fix-client.js');
const view = require('../src/web/motet-fix-view.js');
const html = fs.readFileSync(path.join(__dirname, '../src/web/index.html'), 'utf8').replace(/\r\n?/g, '\n');
const start = '/* Owner bug reports and Code folder page. */';
const end = '/* End owner bug reports and Code folder page. */';
assert(html.includes(start) && html.includes(end), 'The test must execute the real page integration block');
const block = html.slice(html.indexOf(start), html.indexOf(end, html.indexOf(start)));
const plain = value => JSON.parse(JSON.stringify(value));
const native = 'c:11111111-1111-4111-8111-111111111111';
const folderId = 'a'.repeat(64), folderRevision = 'b'.repeat(64);
const folder = () => ({selection: null, folders: [{id: folderId, revision: folderRevision, label: 'Sample project', displayPath: '/fictional/sample'}], error: null});
const report = (state = 'open', S = 'c'.repeat(40)) => ({id: 'a1b2c3d4', kind: 'F2', what: 'The sample button failed.',
  evidence: {steps: 'Press the sample button.', area: 'Desk'}, count: 1,
  first_seen: 100, last_seen: 100, state, actions: state === 'ready' ? ['merge', 'dismiss'] : ['fix', 'dismiss'],
  fix: state === 'ready' ? {S, agent: native} : {}});
const packet = (reports = [report()]) => ({schemaVersion: 1, reports, code_folder: folder()});

class Element {
  constructor(tag, doc) {
    Object.assign(this, {tagName: tag.toUpperCase(), ownerDocument: doc, children: [], parentNode: null,
      attributes: {}, dataset: {}, listeners: {}, className: '', hidden: false, inert: false,
      disabled: false, _text: '', value: '', style: {setProperty() {}, removeProperty() {}}});
    this.classList = {contains: name => this.className.split(/\s+/).includes(name), add: (...names) => {
      this.className = [...new Set(this.className.split(/\s+/).filter(Boolean).concat(names))].join(' ');
    }, remove: (...names) => {this.className = this.className.split(/\s+/).filter(n => !names.includes(n)).join(' ');},
    toggle: (name, on) => {on = on === undefined ? !this.classList.contains(name) : on; this.classList[on ? 'add' : 'remove'](name); return on;}};
  }
  get isConnected() { return this === this.ownerDocument.body || !!this.parentNode?.isConnected; }
  get parentElement() { return this.parentNode; }
  get firstChild() { return this.children[0] || null; }
  get firstElementChild() { return this.firstChild; }
  get lastChild() { return this.children.at(-1) || null; }
  get lastElementChild() { return this.lastChild; }
  get nextSibling() { return this.parentNode?.children[this.parentNode.children.indexOf(this) + 1] || null; }
  get nextElementSibling() { return this.nextSibling; }
  get childNodes() { return this.children; }
  set textContent(value) {this._text = String(value); for (const node of this.children) node.parentNode = null; this.children = [];}
  get textContent() {return this._text + this.children.map(node => node.textContent).join('');}
  set innerHTML(_) {throw Error('Page views must never interpret report or folder HTML');}
  appendChild(node) {return this.insertBefore(node, null);}
  append(...nodes) {nodes.forEach(node => this.appendChild(node));}
  prepend(...nodes) {for (const node of nodes.reverse()) this.insertBefore(node, this.firstChild);}
  before(node) {this.parentNode?.insertBefore(node, this);}
  after(node) {this.parentNode?.insertBefore(node, this.nextSibling);}
  insertBefore(node, before) {this.ownerDocument.beforeInsert?.(node, this, before); node.remove(); const at = before ? this.children.indexOf(before) : -1; this.children.splice(at < 0 ? this.children.length : at, 0, node); node.parentNode = this; return node;}
  removeChild(node) {const at = this.children.indexOf(node); if (at >= 0) this.children.splice(at, 1); node.parentNode = null; this.ownerDocument.afterDetach?.(node); return node;}
  remove() {this.parentNode?.removeChild(this);}
  replaceWith(node) {if (this.parentNode) {this.parentNode.insertBefore(node, this); this.remove();}}
  replaceChildren(...nodes) {this.textContent = ''; this.append(...nodes);}
  setAttribute(name, value) {this.attributes[name] = String(value); if (name === 'id') this.id = String(value); if (name === 'class') this.className = String(value);}
  getAttribute(name) {return this.attributes[name] ?? null;}
  removeAttribute(name) {delete this.attributes[name];}
  addEventListener(name, callback) {(this.listeners[name] ||= []).push(callback);}
  removeEventListener(name, callback) {this.listeners[name] = (this.listeners[name] || []).filter(fn => fn !== callback);}
  dispatchEvent(event) {event.target ||= this; event.currentTarget = this; event.preventDefault ||= () => {event.defaultPrevented = true;}; event.stopPropagation ||= () => {event.cancelBubble = true;}; this['on' + event.type]?.(event); for (const fn of this.listeners[event.type] || []) fn(event); if (event.bubbles && !event.cancelBubble) this.parentNode?.dispatchEvent(event); return !event.defaultPrevented;}
  click() {if (!this.disabled) this.dispatchEvent({type: 'click', bubbles: true});}
  focus() {this.ownerDocument.activeElement = this;}
  contains(node) {return this === node || this.children.some(child => child.contains(node));}
  matches(selector) {
    return selector.split(',').some(raw => {let part = raw.trim(); if (!part) return false;
      if (part.includes(':not(:disabled)')) {if (this.disabled) return false; part = part.replace(':not(:disabled)', '');}
      const attr = part.match(/\[([^=\]]+)(?:=["']?([^"'\]]+)["']?)?\]/);
      if (attr) {const actual = attr[1].startsWith('data-') ? this.dataset[attr[1].slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] : this.getAttribute(attr[1]); if (actual == null || attr[2] != null && String(actual) !== attr[2]) return false; part = part.replace(attr[0], '');}
      const id = part.match(/#([\w-]+)/); if (id && this.id !== id[1]) return false;
      for (const [, name] of part.matchAll(/\.([\w-]+)/g)) if (!this.classList.contains(name)) return false;
      const tag = part.match(/^[\w-]+/); return !tag || this.tagName === tag[0].toUpperCase();});
  }
  querySelectorAll(selector) {return this.children.flatMap(child => [child, ...child.querySelectorAll('*')]).filter(node => node.matches(selector));}
  querySelector(selector) {return this.querySelectorAll(selector)[0] || null;}
  closest(selector) {return this.matches(selector) ? this : this.parentNode?.closest(selector) || null;}
  getClientRects() {return this.hidden || this.inert || this.parentNode && !this.parentNode.getClientRects().length ? [] : [{}];}
  getBoundingClientRect() {return {top: 50, bottom: 150, left: 10, right: 500, width: 490, height: 100};}
}
function documentFixture() {
  const doc = {hidden: false, listeners: {}, createElement: tag => new Element(tag, doc),
    createElementNS: (_namespace, tag) => new Element(tag, doc),
    createTextNode: text => {const node = new Element('#text', doc); node.textContent = text; return node;},
    addEventListener(name, fn) {(doc.listeners[name] ||= []).push(fn);}, removeEventListener() {}};
  doc.body = doc.createElement('body'); doc.documentElement = doc.createElement('html');
  doc.getElementById = id => doc.body.querySelector('#' + id);
  doc.querySelector = selector => doc.body.querySelector(selector);
  doc.querySelectorAll = selector => doc.body.querySelectorAll(selector);
  return doc;
}
async function settle() {for (let i = 0; i < 30; i++) await Promise.resolve();}
function harness(options = {}) {
  const document = documentFixture(), calls = [], timers = [], navigations = [];
  const make = (tag, id, parent = document.body) => {const node = document.createElement(tag); node.id = id; parent.appendChild(node); return node;};
  const ofEl = make('section', 'officer'), ofLog = make('div', 'ofLog', ofEl), ofIn = make('textarea', 'ofIn', ofEl);
  ofIn.value = '  Ordinary 😀 draft\nkeep trailing  '; ofIn.selectionStart = 3; ofIn.selectionEnd = 13; ofIn.selectionDirection = 'backward';
  const dialog = make('div', 'workspaceSettings'); dialog.hidden = false; dialog.open = true;
  const row = make('div', 'workspaceCodeFolderRow', dialog), value = make('button', 'workspaceCodeFolderValue', row);
  const menu = make('div', 'workspaceCodeFolderMenu', row); menu.hidden = true;
  const status = make('p', 'workspaceCodeFolderState', row); status.hidden = true;
  let next = packet(), responder = null;
  const c = {console, document, MotetFixClient: client, MotetFixView: view,
    crypto: require('node:crypto').webcrypto, AbortSignal, URL, Date,
    WORKSPACE: true, DEMO: false, KEY: 'fictional-owner', keyChecked: 'fictional-owner', locked: false, claiming: false,
    ofEl, ofLog, ofIn, OFUI: {recipient: 'watch', scope: 'room'}, WSO: {active: false, historyOpen: true},
    WS: {section: 'officer', controls: dialog}, CU: {nodes: new Map(), drafts: new Map([['sample', ofIn.value]])},
    A: {[native]: {id: native, name: 'Fictional fixer', provider: 'claude'}}, innerWidth: 1440, innerHeight: 900,
    setInterval: fn => {timers.push(fn); return timers.length;}, clearInterval() {}, setTimeout: fn => {timers.push(fn); return timers.length;}, clearTimeout() {},
    requestAnimationFrame: fn => {fn(); return 1;}, getComputedStyle: () => ({display: 'block', visibility: 'visible', opacity: '1'}),
    addEventListener() {}, removeEventListener() {}, $: id => id.startsWith('#') ? document.querySelector(id) : document.getElementById(id),
    cuVisible: () => true, cuTarget: () => null, workspaceSelfFirstCard: () => null,
    workspaceSelfPaintRows() {}, workspaceSelfEndReply() {}, workspaceClose() {},
    workspaceDeskFocus: () => navigations.push(['desk']), setFocus: id => navigations.push(['focus', id]), cuPaint() {},
    ofStatus() {}, ofSend() {throw Error('Fix controls must never send a message');}, cuSend() {throw Error('Fix controls must never send a message');},
    fetch: async (url, init = {}) => {assert(['/officer/fixes', '/officer/fixes/action', '/officer/fixes/folder'].includes(url), 'Unexpected route: ' + url);
      const call = {url, init, body: init.body ? JSON.parse(init.body) : null}; calls.push(call);
      if (responder) return responder(call);
      let result = next;
      if (url === '/officer/fixes/action') result = call.body.action === 'dismiss' ? {dismissed: true} : {report: {...report(call.body.action === 'merge' ? 'merging' : 'starting'), actions: ['dismiss']}};
      return {ok: true, status: 200, json: async () => result};}
  };
  Object.assign(c, options); c.window = c; vm.createContext(c); vm.runInContext(block, c);
  const api = c.workspaceFixClient(), ready = Promise.resolve(c.workspaceFixState().reading).then(settle);
  return {c, document, calls, timers, navigations, api, ready, ofEl, ofLog, ofIn, row, value, menu, status,
    setPacket(value) {next = value;}, setResponder(fn) {responder = fn;},
    cards: () => ofLog.querySelectorAll('.motet-fix-card'),
    button: action => ofLog.querySelector('[data-fix-action="' + action + '"]'),
    async refresh(value = next) {await ready; next = value; await c.workspaceFixRefresh(); await settle();},
    draft: () => [ofIn.value, ofIn.selectionStart, ofIn.selectionEnd, ofIn.selectionDirection, [...c.CU.drafts]],
    key(target, key) {target.dispatchEvent({type: 'keydown', key, bubbles: true});}
  };
}

test('Settings mounts Code folder between Model and Memory with one labelled menu', () => {
  const section = html.slice(html.indexOf('workspaceCodeFolderRow') - 1800, html.indexOf('workspaceCodeFolderRow') + 1800);
  assert(section.includes('Code folder'));
  assert(html.includes('id="workspaceCodeFolderValue"'));
  assert(html.includes('id="workspaceCodeFolderMenu"'));
  assert(/id="workspaceCodeFolderMenu"[^>]*role="menu"|role="menu"[^>]*id="workspaceCodeFolderMenu"/.test(html));
  const pane = html.slice(html.indexOf('<section data-settings-pane="officer"'), html.indexOf('<section data-settings-pane="connections"'));
  assert(pane.indexOf('id="workspaceSettingsModel"') < pane.indexOf('id="workspaceCodeFolderRow"'));
  assert(pane.indexOf('id="workspaceCodeFolderRow"') < pane.indexOf('id="workspaceSettingsMemory"'));
});

test('real controls use owner-key routes and preserve every ordinary draft byte', {timeout: 5000}, async () => {
  const h = harness(), before = h.draft(); await h.refresh();
  assert.equal(h.cards().length, 1); h.button('fix').click(); await settle();
  const action = h.calls.find(call => call.body?.action === 'fix'); assert(action);
  assert.deepEqual(Object.keys(action.body).sort(), ['action', 'id', 'op_id']); assert.equal(action.body.id, report().id);
  assert.match(action.body.op_id, /^[0-9a-f-]{36}$/);
  assert.equal(action.init.headers['X-Live-Room-Key'], 'fictional-owner');
  assert.deepEqual(h.draft(), before); assert.equal(h.api.snapshot().reports[0].state, 'starting');
});

test('background failures stay silent, retain confirmed reports, and can retry', {timeout: 5000}, async () => {
  const h = harness(); await h.refresh(); h.setResponder(async () => {throw Error('Failed to fetch');});
  await h.c.workspaceFixRefresh(); await settle();
  assert.equal(h.api.snapshot().reports.length, 1); assert(!h.ofLog.textContent.includes('Failed to fetch'));
  h.setResponder(null); await h.refresh(packet([])); assert.equal(h.cards().length, 0);
});

test('a stale rendered Merge never substitutes a newer commit', {timeout: 5000}, async () => {
  const h = harness(); await h.refresh(packet([report('ready', 'c'.repeat(40))])); const old = h.button('merge');
  await h.refresh(packet([report('ready', 'd'.repeat(40))])); old.click(); await settle();
  assert.equal(h.calls.filter(call => call.body?.action === 'merge').length, 0);
  h.button('merge').click(); await settle();
  assert.equal(h.calls.find(call => call.body?.action === 'merge').body.commit, 'd'.repeat(40));
});

test('folding or switching recipient hides inert cards without losing global report state', {timeout: 5000}, async () => {
  const h = harness(); await h.refresh();
  for (const mode of ['fold', 'recipient', 'wide']) {
    h.ofEl.classList.toggle('fold', mode === 'fold'); h.c.OFUI.recipient = mode === 'recipient' ? 'agent' : 'watch';
    h.c.WSO = {active: mode === 'wide', historyOpen: mode !== 'wide'}; h.c.workspaceFixPaintRows();
    assert.equal(h.api.snapshot().reports.length, 1);
    for (const card of h.cards()) {assert(card.hidden); assert(card.inert || card.getAttribute('aria-hidden') === 'true');}
  }
  h.ofEl.classList.remove('fold'); h.c.OFUI.recipient = 'watch'; h.c.WSO = {active: false, historyOpen: true}; h.c.workspaceFixPaintRows();
  assert.equal(h.cards().length, 1); assert.equal(h.cards()[0].hidden, false);
});

test('owner gates never poll or act for demo, unchecked, locked or claiming pages', {timeout: 5000}, async () => {
  for (const state of [{DEMO: true}, {keyChecked: ''}, {locked: true}, {claiming: true}]) {
    const h = harness(state); await h.c.workspaceFixRefresh(); await settle(); assert.equal(h.calls.length, 0);
  }
});

test('a late read from the old owner cannot repopulate reports or the folder menu', {timeout: 5000}, async () => {
  const h = harness(); await h.ready; let finish; h.setResponder(() => new Promise(resolve => {finish = resolve;}));
  const pending = h.c.workspaceFixRefresh(); await settle(); assert(finish);
  h.c.KEY = 'next-fictional-owner'; h.c.keyChecked = h.c.KEY; h.c.workspaceFixPaint();
  finish({ok: true, status: 200, json: async () => packet()}); await pending; await settle();
  assert.equal(h.cards().length, 0); assert.equal(h.api.snapshot().reports.length, 0); assert.equal(h.menu.hidden, true);
});

test('folder menu submits only server-confirmed IDs or None and restores keyboard focus', {timeout: 5000}, async () => {
  const h = harness(), before = h.draft(); await h.refresh(); h.c.workspaceFixFolderOpen(h.value);
  assert.equal(h.menu.hidden, false); const options = h.menu.querySelectorAll('[role="menuitemradio"]');
  assert.deepEqual(options.map(node => node.textContent.replace('✓', '').trim()), ['Sample project', 'None']);
  options[0].click(); await settle(); const request = h.calls.find(call => call.url.endsWith('/folder'));
  assert.deepEqual(request.body, {folderId, folderRevision}); assert(!JSON.stringify(request.body).includes('/fictional/'));
  h.c.workspaceFixFolderOpen(h.value); h.key(h.menu, 'Escape'); assert.equal(h.menu.hidden, true); assert.equal(h.document.activeElement, h.value);
  assert.deepEqual(h.draft(), before);
});

test('folder keyboard uses the existing menu pattern, and None sends no path or revision', {timeout: 5000}, async () => {
  const h = harness(); await h.refresh(); h.key(h.value, 'ArrowDown');
  const options = h.menu.querySelectorAll('[role="menuitemradio"]');
  assert.equal(h.document.activeElement, options[1], 'Current None selection receives focus');
  h.key(h.menu, 'Home'); assert.equal(h.document.activeElement, options[0]);
  h.key(h.menu, 'ArrowUp'); assert.equal(h.document.activeElement, options[1]);
  h.key(h.menu, 'ArrowDown'); assert.equal(h.document.activeElement, options[0]);
  h.key(h.menu, 'End'); assert.equal(h.document.activeElement, options[1]);
  options[1].click(); await settle();
  assert.deepEqual(h.calls.filter(call => call.url.endsWith('/folder')).map(call => call.body), [{folderId: null}]);
  h.c.workspaceFixFolderOpen(h.value); h.key(h.menu, 'Tab'); assert.equal(h.menu.hidden, true);
  h.c.workspaceFixFolderOpen(h.value);
  for (const fn of h.document.listeners.click) fn({target: h.ofIn});
  assert.equal(h.menu.hidden, true);
});

test('folder refresh picks up new verified choices without a reload and renders only server status', {timeout: 5000}, async () => {
  const h = harness(); await h.refresh(); const update = packet();
  update.code_folder.folders.push({id: 'e'.repeat(64), revision: 'f'.repeat(64), label: '<sample new folder>', displayPath: '/fictional/new'});
  update.code_folder.error = {code: 'origin_unreachable', message: "Couldn't reach its origin."};
  await h.refresh(update); h.c.workspaceFixFolderOpen(h.value);
  assert.deepEqual(h.menu.querySelectorAll('[role="menuitemradio"]').map(node => node.textContent.replace('✓', '').trim()), ['Sample project', '<sample new folder>', 'None']);
  assert.equal(h.status.textContent, "Couldn't reach its origin."); assert.equal(h.status.hidden, false);
});

test('desk links require the currently confirmed native agent and never touch the draft', {timeout: 5000}, async () => {
  const h = harness(), before = h.draft(); await h.refresh(packet([report('ready')]));
  h.button('desk').click(); assert.deepEqual(h.navigations, [['focus', native], ['desk']]);
  const old = h.button('desk'); h.navigations.length = 0;
  const updated = report('ready'); updated.fix.agent = 'c:22222222-2222-4222-8222-222222222222';
  await h.refresh(packet([updated])); old.click(); assert.deepEqual(h.navigations, []);
  assert.equal(h.button('desk')?.disabled, true, 'An absent native desk is never actionable'); h.button('desk').click();
  assert.deepEqual(h.navigations, []); assert.deepEqual(h.draft(), before);
});

test('old-owner card callbacks cannot open a desk after the owner key changes', {timeout: 5000}, async () => {
  const h = harness(); await h.refresh(packet([report('ready')])); const old = h.button('desk');
  h.c.KEY = 'next-fictional-owner'; h.c.keyChecked = h.c.KEY;
  old.click(); assert.deepEqual(h.navigations, []);
});

// The browser loses a held click and focus when a connected card is removed and
// reinserted. Model that consequence explicitly; time below is virtual, so a
// loaded test runner cannot make a repaint accidentally miss the press window.
async function placementHarness({selfCards = true, fixCards = true, busy = false} = {}) {
  const h = harness(); await h.ready;
  const reports = fixCards ? [report(), {...report('ready'), id: 'b2c3d4e5'},
    {...report('fixing'), id: 'c3d4e5f6', actions: ['dismiss'], fix: {agent: native}}] : [];
  await h.refresh(packet(reports));
  const c = h.c, selfView = require('../src/web/officer-self-view.js');
  const selfState = {cards: new Map(), view: {changes: []}, seen: new Set(), seenFrames: new Map()};
  if (selfCards) for (const [index, file] of ['SOUL.md', 'RULES.md'].entries()) {
    const item = {id: String(index + 1).repeat(32), file, status: 'open', base_text: 'Keep facts.\n',
      text: 'Keep facts.\nUse plain words.\n', reason: 'A fictional suggestion.', conflicts: []};
    selfState.cards.set(item.id, {el: selfView.card(h.document, item, {apply() {}, dismiss() {}, reply() {}})});
  }
  const stateFunction = () => selfState; stateFunction.value = selfState;
  Object.assign(c, {workspaceSelfState: stateFunction, workspaceSelfLineVisible: () => false,
    focus: null, OF: {busy, pending: null}, cuPendingPaint() {}, cuLaneVisible: () => true,
    cuScrollSnapshot: () => ({near: false, top: 0, anchor: null, offset: 0}),
    ofCurrent: () => ({context: {scope: 'room'}}), ofScrollToLatest() {}, txt: (node, text) => {node.textContent = text;}});
  const conversation = h.document.createElement('div'); conversation.id = 'sample-conversation';
  h.ofLog.insertBefore(conversation, h.ofLog.firstChild);
  c.CU.nodes.set('sample', {el: conversation, kind: 'watch', ts: 1});
  const progress = h.document.createElement('div'); progress.id = 'ofProgress'; h.ofLog.appendChild(progress);
  const source = (a, b) => {assert(html.includes(a) && html.includes(b)); return html.slice(html.indexOf(a), html.indexOf(b, html.indexOf(a)));};
  vm.runInContext(source('function cuPaint(', 'function cuPendingPaint(') + '\n' +
    source('function ofProgressPaint(', 'function ofStatus(') + '\n' +
    source('function workspaceSelfPaintRows()', "if(typeof addEventListener==='function'){\n  addEventListener('pagehide'"), c);
  const tick = () => c.cuPaint(); tick(); tick();
  const inserted = [];
  h.document.beforeInsert = node => {if (node.isConnected) inserted.push(node);};
  h.document.afterDetach = node => {
    if (node.contains(h.document.activeElement)) h.document.activeElement = h.document.body;
    if (node.contains(h.document.pressed)) h.document.pressed = null;
  };
  const expected = () => [conversation, progress, ...[...selfState.cards.values()].map(row => row.el),
    ...[...c.workspaceFixState().cards.values()].map(row => row.el)];
  const controls = () => h.ofLog.querySelectorAll('.motet-self-card').flatMap(card => card.querySelectorAll('button:not(:disabled)'));
  const through = (start, duration) => {
    for (let clock = Math.floor(start / 250) * 250 + 250; clock <= start + duration; clock += 250) tick();
  };
  return {...h, progress, conversation, selfState, inserted, expected, controls, tick, through};
}

test('actual conversation repaints leave correctly placed 1c and 1d controls connected', {timeout: 5000}, async () => {
  for (const busy of [false, true]) for (const [selfCards, fixCards] of [[true, true], [true, false], [false, true], [false, false]]) {
    const h = await placementHarness({selfCards, fixCards, busy});
    assert.equal(h.ofLog.children.length, h.expected().length);
    assert(h.expected().every((node, index) => h.ofLog.children[index] === node), 'Conversation, progress and both card families retain their exact order');
    for (let pass = 0; pass < 8; pass++) h.tick();
    assert.equal(h.inserted.length, 0, 'Already correct conversation/progress/cards must not be inserted again');
    assert.equal(h.progress.hidden, !busy);
  }
});

test('actual shared placement repairs wrong card and progress order, then stays still', {timeout: 5000}, async () => {
  const h = await placementHarness(), moved = h.expected().at(-1);
  h.ofLog.insertBefore(moved, h.conversation); h.inserted.length = 0;
  h.tick(); assert(h.inserted.includes(moved), 'A genuinely misplaced card is restored');
  assert.equal(h.ofLog.children.length, h.expected().length);
  assert(h.expected().every((node, index) => h.ofLog.children[index] === node), 'The misplaced card returns to its exact position');
  h.inserted.length = 0; h.tick(); assert.equal(h.inserted.length, 0);
  h.ofLog.appendChild(h.progress); h.inserted.length = 0; h.tick();
  assert(h.inserted.includes(h.progress), 'A genuinely misplaced progress line is restored before the cards');
  h.inserted.length = 0; h.tick(); assert.equal(h.inserted.length, 0);
});

test('held 0 to 400 ms presses survive virtual 250 ms paints on every card action', {timeout: 5000}, async () => {
  const h = await placementHarness();
  for (const button of h.controls()) for (const duration of [0, 120, 200, 300, 400]) for (const phase of [0, 130, 249]) {
    // Count browser activation without sending an action that replaces a card.
    const listeners = button.listeners.click; let clicked = 0; button.listeners.click = [() => {clicked++;}];
    button.focus(); h.document.pressed = button; h.through(phase, duration);
    if (h.document.pressed === button && button.isConnected) button.click();
    h.document.pressed = null; button.listeners.click = listeners;
    assert.equal(clicked, 1, 'Each held press must produce exactly one click (' + duration + ' ms, phase ' + phase + ')');
    assert.equal(h.document.activeElement === button, true, 'Repaints preserve the pressed control focus');
  }
  assert.equal(h.inserted.length, 0);
});

test('keyboard focus survives two paint ticks before Enter on every card action', {timeout: 5000}, async () => {
  const h = await placementHarness();
  for (const button of h.controls()) {
    const listeners = button.listeners.click; let clicked = 0; button.listeners.click = [() => {clicked++;}];
    button.focus(); h.through(0, 500);
    assert.equal(h.document.activeElement === button, true, 'Focus stays on the chosen control for 500 ms');
    if (h.document.activeElement === button) button.click(); button.listeners.click = listeners;
    assert.equal(clicked, 1, 'Enter activates exactly once after the paint ticks');
  }
  assert.equal(h.inserted.length, 0);
});
