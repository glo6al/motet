'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const view = require('../src/web/officer-self-view.js');

class Element {
  constructor(tag) {
    this.tagName = tag; this.children = []; this.attributes = {}; this.dataset = {};
    this.listeners = {}; this.className = ''; this.disabled = false; this.value = '';
  }
  appendChild(node) { this.children.push(node); return node; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  set textContent(value) { this.value = String(value); this.children = []; }
  get textContent() { return this.value + this.children.map(node => node.textContent).join(''); }
  set innerHTML(value) { throw new Error('Renderer must never interpret HTML'); }
  click() { if (this.listeners.click) this.listeners.click({type: 'click'}); }
}
const document = {createElement: tag => new Element(tag), createTextNode(value) {
  const node = new Element('#text'); node.textContent = value; return node;
}};
function nodes(root, predicate) {
  return [root, ...root.children.flatMap(child => nodes(child, () => true))].filter(predicate);
}
const buttons = root => nodes(root, node => node.tagName === 'button');
const named = (root, name) => nodes(root, node => node.className.split(' ').includes(name));
const base = {id: 'fictional-card', file: 'RULES.md', status: 'open', base_available: true,
  base_text: 'Keep the existing rule.\n', text: 'Keep the existing rule.\nAsk before restarting.\n',
  reason: 'A fictional reason.', conflicts: []};
let checks = 0;
function test(name, body) {
  try { body(); checks++; }
  catch (error) { error.message = name + ': ' + error.message; throw error; }
}

test('small real line diff preserves replacements, context and deterministic ties', () => {
  assert.deepEqual(view.diffLines('keep\nold\nlast\n', 'keep\nnew\nlast\n'), [
    {kind: 'context', text: 'keep'}, {kind: 'remove', text: 'old'},
    {kind: 'add', text: 'new'}, {kind: 'context', text: 'last'}]);
  assert.deepEqual(view.diffLines('a\nb\nc', 'a\nc'), [
    {kind: 'context', text: 'a'}, {kind: 'remove', text: 'b'}, {kind: 'context', text: 'c'}]);
  assert.deepEqual(view.diffLines('a\nb', 'b\na'), [
    {kind: 'remove', text: 'a'}, {kind: 'context', text: 'b'}, {kind: 'add', text: 'a'}]);
  assert.deepEqual(view.diffLines(base.base_text, base.text).map(row => row.kind), ['context', 'add']);
});

test('large edits use complete bounded blocks without hiding changed text', () => {
  const before = Array.from({length: 1000}, (_, i) => 'old ' + i).join('\n');
  const after = Array.from({length: 1000}, (_, i) => 'new ' + i).join('\n');
  assert.deepEqual(view.diffLines(before, after), [{kind: 'remove', text: before}, {kind: 'add', text: after}]);
  const many = Array.from({length: 1000}, (_, i) => 'added ' + i).join('\n');
  const rows = view.diffLines('keep', 'keep\n' + many);
  assert.equal(rows.length, 2);
  assert.equal(rows[1].text, many);
  const card = view.card(document, {...base, base_text: before, text: after});
  assert.equal(named(card, 'motet-self-diff-line').length, 2);
  assert.ok(card.textContent.includes(before)); assert.ok(card.textContent.includes(after));
});

test('card uses text DOM and explicit click handlers only', () => {
  const calls = [], payload = '<img src=x onerror="unwanted()">';
  const row = {...base, text: base.text + payload, reason: payload};
  const card = view.card(document, row, {apply: value => calls.push(['apply', value]),
    dismiss: value => calls.push(['dismiss', value]), reply: value => calls.push(['reply', value])});
  assert.deepEqual(calls, []);
  assert.deepEqual(buttons(card).map(button => button.textContent), ['Apply', 'Dismiss', 'Reply']);
  assert.equal(nodes(card, node => node.tagName === 'img').length, 0);
  assert.ok(card.textContent.includes(payload));
  buttons(card).forEach(button => button.click());
  assert.deepEqual(calls, [['apply', row], ['dismiss', row], ['reply', row]]);
});

test('clashes render once and do not duplicate the grounded reason lead', () => {
  const quote = '<b>Keep this rule.</b>';
  const lead = "Clashes with RULES.md: '" + quote + "'";
  const card = view.card(document, {...base, conflicts: [{file: 'RULES.md', quote, why: 'A clash.'}],
    reason: lead + '\nA fictional reason.'});
  assert.equal(named(card, 'motet-self-clash')[0].textContent, lead);
  assert.equal(named(card, 'motet-self-reason')[0].textContent, 'A fictional reason.');
  assert.equal(card.textContent.split(lead).length - 1, 1);
});

test('outdated or missing-base cards offer only Dismiss and no invented removal', () => {
  for (const extra of [{status: 'stale'}, {outdated: true}, {base_available: false, base_text: null}]) {
    const card = view.card(document, {...base, ...extra}, {dismiss() {}});
    assert.deepEqual(buttons(card).map(button => button.textContent), ['Dismiss']);
    assert.ok(card.textContent.includes(view.CHANGED));
    if (extra.base_text === null) {
      assert.equal(named(card, 'motet-self-add').length, 0);
      assert.equal(named(card, 'motet-self-remove').length, 0);
      assert.equal(named(card, 'motet-self-context')[0].textContent, base.text);
    }
  }
});

test('uncertain applying cards expose no mutation controls', () => {
  for (const status of ['applying', 'unconfirmed']) {
    const card = view.card(document, {...base, status}, {apply() {throw Error('unexpected');}, dismiss() {throw Error('unexpected');}});
    assert.equal(buttons(card).length, 0);
    assert.equal(card.attributes['aria-busy'], 'true');
    assert.ok(card.textContent.includes(view.UNCONFIRMED));
  }
  const card = view.card(document, {...base, busy: true}, {apply() {throw Error('unexpected');}, dismiss() {throw Error('unexpected');}, reply() {throw Error('unexpected');}});
  assert.ok(buttons(card).every(button => button.disabled));
  buttons(card).forEach(button => button.click());
});

test('change lines always name files and preserve not-in-copy wording', () => {
  const metadata = {files: ['SOUL.md', 'VOCABULARY.md'], undo_available: true,
    line: 'Untrusted alternative without a copy warning', global_notice: true};
  const clicked = [];
  const line = view.change(document, metadata, {undo: value => clicked.push(value)});
  assert.equal(line.textContent, 'Changed: SOUL.md, VOCABULARY.md (not in your copy yet). Undo');
  assert.equal(line.dataset.workspaceGlobalNotice, 'true');
  assert.deepEqual(clicked, []); buttons(line)[0].click(); assert.deepEqual(clicked, [metadata]);
  const undone = view.change(document, {...metadata, undone: true});
  assert.equal(buttons(undone).length, 0);
  assert.ok(undone.textContent.endsWith(' Undone'));
});

test('change refusal is a separate line and unknown durability offers no Undo', () => {
  const notice = 'That change has moved; nothing was undone.';
  const line = view.change(document, {files: ['SOUL.md'], notice, undo_available: false});
  assert.equal(named(line, 'motet-self-change-refusal')[0].textContent, notice);
  assert.equal(buttons(line).length, 0);
  const saved = view.change(document, {files: ['SOUL.md'], durable: false, undo_available: true});
  assert.equal(saved.textContent, view.SAVED);
  assert.equal(buttons(saved).length, 0);
});

test('reply chip names file, first real change, and explicit accessible cancel', () => {
  const called = [], chip = view.reply(document, base, row => called.push(row));
  assert.ok(chip.className.includes('motet-self-reply'));
  assert.equal(named(chip, 'motet-self-reply-file')[0].textContent, 'RULES.md');
  assert.equal(named(chip, 'motet-self-reply-first')[0].textContent, 'Ask before restarting.');
  assert.equal(view.firstChanged({...base, base_text: 'Old rule.\n', text: 'Replacement rule.\n'}), 'Old rule.');
  assert.equal(buttons(chip)[0].attributes['aria-label'], 'Cancel reply');
  assert.deepEqual(called, []); buttons(chip)[0].click(); assert.deepEqual(called, [base]);
  assert.equal(nodes(chip, node => node.tagName === 'input' || node.tagName === 'textarea').length, 0);
});

test('browser global and CommonJS provide the same detached interface', () => {
  const source = fs.readFileSync(path.join(__dirname, '../src/web/officer-self-view.js'), 'utf8');
  const window = {};
  vm.runInNewContext(source, {window});
  for (const name of ['card', 'change', 'reply', 'diffLines']) assert.equal(typeof window.MotetSelfView[name], 'function');
  assert.equal(Object.isFrozen(view), true);
});

test('measured CSS remains component scoped with equal hover/focus behavior', () => {
  const css = fs.readFileSync(path.join(__dirname, '../src/web/officer-self.css'), 'utf8');
  const selectors = css.replace(/\/\*[\s\S]*?\*\//g, '').split('}').map(rule => rule.split('{')[0]).filter(value => value.trim());
  for (const selector of selectors) assert.ok(selector.includes('.motet-self-'), selector);
  for (const value of ['padding:12px 14px', 'border-radius:16px', 'font:13px/1.5 system-ui',
    'font:12.5px/1.6 ui-monospace', 'height:30px', 'max-width:560px', ':hover,:focus-visible', 'outline:none!important']) assert.ok(css.includes(value), value);
});

process.stdout.write('Passed ' + checks + ' self-view checks.\n');
