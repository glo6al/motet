'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const view = require('../src/web/motet-fix-view.js');

class Element {
  constructor(tag) { this.tagName = tag; this.children = []; this.attributes = {}; this.dataset = {}; this.listeners = {}; this.className = ''; this.disabled = false; this.value = ''; }
  appendChild(node) { this.children.push(node); return node; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  set textContent(value) { this.value = String(value); this.children = []; }
  get textContent() { return this.value + this.children.map(node => node.textContent).join(''); }
  set innerHTML(_) { throw Error('The view must not interpret HTML'); }
  click() { this.listeners.click?.({type: 'click'}); }
}
const doc = {createElement: tag => new Element(tag), createElementNS: (namespace, tag) => {const node = new Element(tag); node.namespaceURI = namespace; return node;}, createTextNode: value => {const node = new Element('#text'); node.textContent = value; return node;}};
const nodes = (root, test) => [root, ...root.children.flatMap(child => nodes(child, () => true))].filter(test);
const buttons = root => nodes(root, node => node.tagName === 'button');
const named = (root, name) => nodes(root, node => node.className.split(' ').includes(name));
const at = (hour, minute) => new Date(2026, 11, 6, hour, minute).getTime() / 1000;
const native = 'c:11111111-1111-4111-8111-111111111111';
const base = {id: '3f9a2c1e', kind: 'F1', what: 'KeyError in POST /ask.', count: 1,
  first_seen: at(13, 12), last_seen: at(14, 5), other_faults_since: 0,
  evidence: {exception: 'KeyError', label: 'POST /ask', occurrences: [{frames: [{file: 'src/example.py', function: 'run', line: 2}, {file: 'src/example_control.py', function: 'apply', line: 8}]}]},
  state: 'open', actions: ['fix', 'dismiss'], fix: {}};
const handlers = {fix() {}, dismiss() {}, merge() {}, openDesk() {}};
let checks = 0;
function test(name, body) { try { body(); checks++; } catch (error) { error.message = name + ': ' + error.message; throw error; } }
function row(state, fix = {}, actions = ['dismiss']) { return {...base, state, actions, fix}; }

test('the report body uses approved exception, innermost location and occurrence copy', () => {
  const card = view.card(doc, base, handlers);
  assert.equal(card.className, 'motet-self-card motet-fix-card');
  assert.equal(named(card, 'motet-self-file')[0].textContent, 'An error in Motet: KeyError');
  assert.equal(named(card, 'motet-self-reason')[0].textContent, 'In example_control.py, apply · POST /ask');
  assert.equal(named(card, 'motet-fix-meta')[0].textContent, 'Once · 2:05 PM');
  assert.deepEqual(buttons(card).map(node => node.textContent), ['Fix it', 'Dismiss']);
  assert.equal(view.reportMeta({...base, count: 3, other_faults_since: 2}), '3 times · first 1:12 PM · last 2:05 PM · 2 other faults since');
  assert.equal(view.reportMeta({...base, other_faults_since: 1}), 'Once · 2:05 PM · 1 other fault since');
  const owner = {...base, kind: 'F2', what: 'A fictional button fails.', evidence: {steps: 'Press the sample button.', area: 'Desk'}};
  const ownCard = view.card(doc, owner, handlers);
  assert.equal(named(ownCard, 'motet-self-file')[0].textContent, owner.what);
  assert.equal(named(ownCard, 'motet-self-reason')[0].textContent, owner.evidence.steps);
  assert.equal(named(ownCard, 'motet-fix-meta')[0].textContent, 'You said so at 2:05 PM · Desk');
});

test('every active state has only its approved line and control arrangement', () => {
  const cases = [
    ['starting', {}, 'Starting', false, 'Dismiss'],
    ['fixing', {agent: native}, 'Fixing', true, 'Dismiss'],
    ['fixing', {agent: native, waiting: true}, 'Waiting in the fix chat', true, 'Dismiss'],
    ['reviewing', {agent: native, round: 1}, 'In review, round 1', true, 'Dismiss'],
    ['reviewing', {agent: native, round: 2}, 'In review, round 2', true, 'Dismiss'],
    ['merging', {agent: native}, 'Merging', false, ''],
    ['merge_unknown', {agent: native}, 'Checking the merge', false, 'Dismiss']
  ];
  for (const [state, fix, label, link, action] of cases) {
    const card = view.card(doc, row(state, fix), handlers);
    assert.equal(named(card, 'motet-fix-status')[0].textContent, label);
    assert.equal(named(card, 'motet-fix-chat').length, Number(link));
    assert.deepEqual(buttons(card).filter(node => node.dataset.fixAction !== 'desk').map(node => node.textContent), action ? [action] : []);
    const dismiss = buttons(card).find(node => node.dataset.fixAction === 'dismiss');
    if (dismiss) assert(dismiss.className.includes('motet-self-reply-action'));
  }
});

test('ready Merge captures the exact displayed commit while Dismiss stays bordered', () => {
  const calls = [], report = row('ready', {agent: native, S: 'a'.repeat(40)}, ['merge', 'dismiss']);
  const card = view.card(doc, report, {...handlers, merge: value => calls.push(value.fix.S)});
  assert.deepEqual(buttons(card).map(node => node.textContent), ['Fix: 3f9a2c1e', 'Merge', 'Dismiss']);
  assert.equal(named(card, 'motet-fix-status')[0].textContent, 'Ready to merge');
  const merge = buttons(card).find(node => node.dataset.fixAction === 'merge');
  report.fix.S = 'b'.repeat(40); merge.click();
  assert.deepEqual(calls, ['a'.repeat(40)]);
  assert.equal(named(card, 'motet-self-dismiss').length, 1);
  const invalid = view.card(doc, row('ready', {S: 'wrong'}, ['merge']), handlers);
  assert(buttons(invalid)[0].disabled);
});

test('a refused ready Merge and running Dismiss retain the exact server notice once', () => {
  const notice = "Dev or Motet's repository changed.";
  const report = {...row('ready', {S: 'a'.repeat(40)}, ['merge', 'dismiss'])};
  let refusal;
  const ready = view.card(doc, report, {...handlers, merge: item => {
    refusal = view.card(doc, {...item, notice}, handlers);
  }});
  buttons(ready).find(node => node.dataset.fixAction === 'merge').click();
  assert.equal(named(refusal, 'motet-self-notice').length, 1);
  assert.equal(named(refusal, 'motet-self-notice')[0].textContent, notice);
  for (const state of ['open', 'starting', 'fixing', 'reviewing', 'ready', 'merge_unknown', 'message_unknown', 'stopped', 'merged']) {
    const card = view.card(doc, {...row(state, {S: 'a'.repeat(40), round: 1, merged_at: at(14, 54)}), notice}, handlers);
    assert.equal(named(card, 'motet-self-notice').filter(node => node.textContent === notice).length, 1, state);
  }
  assert.equal(named(view.card(doc, {...row('merging', {}, []), notice}, handlers), 'motet-self-notice').length, 0);
});

test('server actions are not synthesized and only explicit clicks run handlers', () => {
  const calls = [], card = view.card(doc, base, {fix: item => calls.push(['fix', item.id]), dismiss: item => calls.push(['dismiss', item.id])});
  assert.deepEqual(calls, []); buttons(card).forEach(button => button.click());
  assert.deepEqual(calls, [['fix', base.id], ['dismiss', base.id]]);
  assert.equal(buttons(view.card(doc, {...base, actions: []}, handlers)).length, 0);
  const busy = view.card(doc, {...base, busy: true}, {fix: () => calls.push(['unexpected'])});
  assert.equal(busy.attributes['aria-busy'], 'true'); buttons(busy).forEach(button => button.click());
  assert(!calls.some(call => call[0] === 'unexpected'));
  assert(buttons(busy).every(button => button.disabled));
});

test('all eight stopped sentences stay byte-exact with only bordered Dismiss', () => {
  const expected = ['Stopped after two reviews.', "The fix didn't pass the privacy check.", "The fix can't be shown to the reviewer.", "The fix chat couldn't fix it.", 'You stopped the fix chat.', "Dev or Motet's repository changed.", "The fix's folder is gone.", 'The repository refused the change.'];
  assert.deepEqual(view.STOP_REASONS, expected);
  for (const reason of expected) {
    const card = view.card(doc, row('stopped', {reason, agent: native}), handlers);
    assert.equal(named(card, 'motet-self-notice')[0].textContent, reason);
    assert.deepEqual(buttons(card).map(button => button.textContent), ['Dismiss']);
    assert.equal(named(card, 'motet-self-dismiss').length, 1);
  }
  const bad = view.card(doc, row('stopped', {reason: 'Unapproved sentence.'}), handlers);
  assert(!bad.textContent.includes('Unapproved sentence.'));
});

test('merged and unconfirmed states keep exact wording, placement and action type', () => {
  const merged = view.card(doc, row('merged', {merged_at: at(14, 54), agent: native}), handlers);
  assert.equal(named(merged, 'motet-fix-status')[0].textContent, 'Merged into dev at 2:54 PM · takes effect after a restart');
  assert.deepEqual(buttons(merged).map(button => button.textContent), ['Dismiss']);
  const uncertain = view.card(doc, row('message_unknown', {agent: native}), handlers);
  assert.equal(named(uncertain, 'motet-fix-status')[0].textContent, 'Message to the fix chat not confirmed');
  assert.deepEqual(buttons(uncertain).map(button => button.textContent), ['Fix: 3f9a2c1e', 'Dismiss']);
  assert.equal(named(uncertain, 'motet-self-dismiss').length, 1);
  assert.equal(view.card(doc, row('dismissed'), handlers), null);
});

test('only a confirmed canonical Claude identity has a desk button', () => {
  const called = [];
  for (const agent of [null, '', 'x:11111111-1111-4111-8111-111111111111', 'c:wrong', '<script>'])
    assert.equal(named(view.card(doc, row('fixing', {agent}), handlers), 'motet-fix-chat').length, 0);
  const card = view.card(doc, row('fixing', {agent: native}), {...handlers, openDesk: value => called.push(value.fix.agent)});
  named(card, 'motet-fix-chat')[0].click();assert.deepEqual(called, [native]);
});

test('report and refusal data are literal DOM text, never executable markup', () => {
  const payload = '<img src=x onerror="unwanted()">';
  const report = {...base, kind: 'F2', what: payload, evidence: {steps: payload, area: payload}, notice: payload};
  const card = view.card(doc, report, handlers);
  assert.equal(nodes(card, node => node.tagName === 'img' || node.tagName === 'script').length, 0);
  assert(card.textContent.includes(payload));
  assert.equal(card.attributes['aria-label'], payload);
  assert.equal(view.formatTime(NaN), '');assert.equal(view.formatTime('not a time'), '');
});

test('folder choices contain only labels, checked identities and explicit callbacks', () => {
  const id = 'a'.repeat(64), revision = 'b'.repeat(64), called = [];
  const state = {selection: {folderId: id, folderRevision: revision}, folders: [{id, revision, label: '<b>Example</b>', displayPath: '/fictional/path'}]};
  const options = view.folderOptions(doc, state, {choose: value => called.push(value)});
  assert.equal(options.length, 2);assert.equal(options[0].attributes['role'], 'menuitemradio');
  assert.equal(options[0].attributes['aria-checked'], 'true');assert.equal(options[1].attributes['aria-checked'], 'false');
  assert.equal(options[0].textContent, '<b>Example</b>');assert.equal(options[1].textContent, 'None');
  assert.equal(options[0].children[0].className, 'workspace-code-folder-label');
  const tick = options[0].children[1];
  assert.equal(tick.tagName, 'svg');assert.equal(tick.namespaceURI, 'http://www.w3.org/2000/svg');
  assert.equal(tick.attributes['aria-hidden'], 'true');assert.equal(tick.attributes['focusable'], 'false');
  assert.equal(tick.attributes.width, '16');assert.equal(tick.attributes.height, '16');
  assert.equal(tick.attributes.fill, 'none');assert.equal(tick.attributes.stroke, 'currentColor');
  assert.equal(tick.attributes['stroke-width'], '1.6');
  assert.equal(tick.children[0].attributes.d, 'm3.5 8.5 3 3 6-7');
  assert.equal(options[1].children.length, 1);
  assert(!options[0].textContent.includes('/fictional/path'));assert.equal(nodes(options[0], node => node.tagName === 'b').length, 0);
  options[0].click();options[1].click();assert.deepEqual(called, [{folderId: id, folderRevision: revision}, {folderId: null}]);
  assert.equal(view.folderOptions(doc, {folders: []}, {choose() {}})[0].attributes['aria-checked'], 'true');
  assert(view.folderOptions(doc, {...state, busy: true}, {choose() {}}).every(button => button.disabled));
});

test('browser global and CommonJS expose the same frozen detached API', () => {
  const source = fs.readFileSync(path.join(__dirname, '../src/web/motet-fix-view.js'), 'utf8'), window = {};
  vm.runInNewContext(source, {window});
  for (const name of ['card', 'folderOptions', 'formatTime', 'reportWhere']) assert.equal(typeof window.MotetFixView[name], 'function');
  assert.equal(Object.isFrozen(view), true);assert.equal(Object.isFrozen(view.STOP_REASONS), true);
});

test('new styles retain measurements, scoping and matching soft hover and keyboard focus', () => {
  const css = fs.readFileSync(path.join(__dirname, '../src/web/motet-fix.css'), 'utf8');
  const selectors = css.replace(/\/\*[\s\S]*?\*\//g, '').split('}').map(rule => rule.split('{')[0]).filter(rule => rule.trim());
  for (const selector of selectors) assert(selector.includes('motet-fix-') || selector.includes('workspaceCodeFolder'), selector);
  for (const piece of ['font:13px/1.5 system-ui', 'margin-top:-4px', 'min-height:34px', 'min-height:22.3px', 'min-width:76.9px', 'font:600 15px/21px system-ui', 'font:13.5px/20.25px system-ui', 'width:240px', 'padding:6px', 'border-radius:10px', 'padding:7px 10px', 'border-radius:8px', 'gap:10px', 'flex:0 0 16px;width:16px;height:16px', '.workspace-code-folder-label{flex:1;', ':hover,:focus-visible', 'outline:none']) assert(css.includes(piece), piece);
  assert(!/outline:(?!none)[^;}]+/.test(css));
});

process.stdout.write('Passed ' + checks + ' fix-view checks.\n');
