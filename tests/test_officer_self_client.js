'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { create, CHANGED } = require('../src/web/officer-self-client.js');
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};
const card = (id = 'card-a', sha256 = 'digest-a') => ({ id, sha256, status: 'open', file: 'RULES.md', text: 'Approved body\n', reason: 'A fictional suggestion' });
const change = (generation = 2, kind = 'apply') => ({ generation, kind, files: ['RULES.md'], durable: true, undo_available: true, line: 'Changed: RULES.md (not in your copy yet). Undo' });
function fixture() {
  let draft = { value: 'ordinary\r\n🪴 draft  ', start: 2, end: 9, direction: 'backward' };
  let key = 'fictional-owner', scope = 'stage', serial = 0;
  const calls = [], states = [];
  let transport = async () => ({});
  const client = create({
    readDraft: () => ({ ...draft }), writeDraft: value => { draft = { ...value }; },
    owner: () => key, context: () => scope, onChange: state => states.push(state),
    request: (path, body) => { calls.push({ path, body }); return transport(path, body); },
    newOpId: () => 'fictional-operation-' + ++serial
  });
  client.accept({ cards: [card()], writable: true });
  return { client, calls, states, get draft() { return draft; }, set draft(value) { draft = value; },
    set key(value) { key = value; }, set scope(value) { scope = value; },
    respond(fn) { transport = fn; } };
}

test('Reply starts empty and cancel restores exact bytes, selection and direction', () => {
  const f = fixture(), saved = { ...f.draft };
  assert.equal(f.client.beginReply('card-a'), true);
  assert.deepEqual(f.draft, { value: '', start: 0, end: 0, direction: 'none' });
  f.draft.value = 'private Reply text';
  f.client.endReply('cancel');
  assert.deepEqual(f.draft, saved);
  assert.equal(JSON.stringify(f.client.snapshot()).includes('private Reply text'), false);
  assert.equal(f.client.takeApproval(), null);
});

test('takeApproval consumes only the visible binding and never sends an Apply', () => {
  const f = fixture(), saved = { ...f.draft };
  assert.equal(f.client.takeApproval(), null);
  f.client.beginReply('card-a'); f.draft.value = 'yes, please add';
  assert.deepEqual(f.client.takeApproval(), { card_id: 'card-a', sha256: 'digest-a' });
  assert.deepEqual(f.draft, saved);
  assert.equal(f.client.takeApproval(), null);
  assert.equal(f.calls.length, 0);
});

test('switching Reply cards discards Reply text but keeps the original ordinary draft', () => {
  const f = fixture(), saved = { ...f.draft };
  f.client.accept({ cards: [card(), card('card-b', 'digest-b')] });
  f.client.beginReply('card-a'); f.draft.value = 'never restore this';
  f.client.beginReply('card-b');
  assert.equal(f.draft.value, '');
  assert.deepEqual(f.client.takeApproval(), { card_id: 'card-b', sha256: 'digest-b' });
  assert.deepEqual(f.draft, saved);
});

for (const reason of ['cancel', 'send', 'scope', 'restore', 'reload']) {
  test('Reply ends without preserving its text on ' + reason, () => {
    const f = fixture(), saved = { ...f.draft };
    f.client.beginReply('card-a'); f.draft.value = 'temporary reply';
    f.client.endReply(reason);
    assert.equal(f.client.isReply(), false);
    assert.deepEqual(f.draft, saved);
    assert.equal(f.client.takeApproval(), null);
  });
}

test('replacement, close and applying invalidate Reply with exact required sentence', () => {
  for (const replacement of [[card('card-a', 'digest-new')], [], [{ ...card(), status: 'applying' }]]) {
    const f = fixture(), saved = { ...f.draft };
    f.client.beginReply('card-a'); f.draft.value = 'yes';
    f.client.accept({ cards: replacement });
    assert.equal(f.client.snapshot().notice, CHANGED);
    assert.equal(f.client.takeApproval(), null);
    assert.deepEqual(f.draft, saved);
  }
});

test('public snapshots cannot mutate the actual card or Reply binding', () => {
  const f = fixture();
  const state = f.client.snapshot(); state.cards[0].sha256 = 'tampered';
  f.client.beginReply('card-a');
  f.client.snapshot().reply.sha256 = 'also-tampered';
  assert.equal(f.client.takeApproval().sha256, 'digest-a');
});

test('key and scope changes drop binding and ignore delayed responses', async () => {
  for (const property of ['key', 'scope']) {
    const f = fixture(), wait = deferred();
    f.respond(() => wait.promise);
    f.client.beginReply('card-a');
    const refresh = f.client.refresh();
    f[property] = 'different';
    wait.resolve({ cards: [card('late')] });
    assert.equal(await refresh, null);
    assert.equal(f.client.takeApproval(), null);
    assert.deepEqual(f.client.snapshot().cards, []);
  }
});

test('newer refresh wins over a delayed older response', async () => {
  const f = fixture(), first = deferred(), second = deferred(); let n = 0;
  f.respond(() => ++n === 1 ? first.promise : second.promise);
  const a = f.client.refresh(), b = f.client.refresh();
  second.resolve({ cards: [card('newest')] }); await b;
  first.resolve({ cards: [card('older')] }); await a;
  assert.equal(f.client.snapshot().cards[0].id, 'newest');
});

test('successful Apply closes exact card, restores ordinary draft and adds one line', async () => {
  const f = fixture(), saved = { ...f.draft };
  f.respond(async () => ({ self_change: change() }));
  f.client.beginReply('card-a');
  await f.client.apply('card-a');
  assert.deepEqual(f.calls[0].body, { id: 'card-a', sha256: 'digest-a', op_id: 'fictional-operation-1', action: 'apply' });
  assert.equal(f.client.isReply(), false); assert.deepEqual(f.draft, saved);
  f.client.accept({ unseen: [change()] });
  assert.equal(f.client.snapshot().changes.length, 1);
  assert.equal(f.calls.some(call => call.path.endsWith('/seen')), false);
});

test('refresh begun before a mutation cannot resurrect its closed card', async () => {
  const f = fixture(), old = deferred();
  f.respond(path => path === '/officer/self' ? old.promise : Promise.resolve({ self_change: change() }));
  const refresh = f.client.refresh(); await f.client.apply('card-a');
  old.resolve({ cards: [card()] }); await refresh;
  assert.deepEqual(f.client.snapshot().cards, []);
});

test('network failure keeps card and reuses operation ID on an explicit retry', async () => {
  const f = fixture(); let fail = true;
  f.respond(async () => { if (fail) throw new Error('Connection lost'); return { self_change: change() }; });
  await f.client.apply('card-a');
  assert.equal(f.client.snapshot().cards.length, 1);
  assert.equal(f.client.snapshot().notice, 'Connection lost');
  assert.equal(f.client.snapshot().cards[0].status, 'applying');
  await f.client.dismiss('card-a');
  assert.equal(f.calls.length, 1);
  fail = false;
  f.respond(async path => path === '/officer/self' ? { cards: [card()] } : { self_change: change() });
  await f.client.refresh();
  await f.client.apply('card-a');
  assert.equal(f.calls[0].body.op_id, f.calls[2].body.op_id);
});

test('stale refusal drops Reply, keeps Dismiss and never invents a change', async () => {
  const f = fixture();
  f.client.beginReply('card-a');
  f.respond(async () => { throw Object.assign(new Error(CHANGED), { status: 409 }); });
  await f.client.apply('card-a');
  assert.equal(f.client.snapshot().cards[0].status, 'stale');
  assert.equal(f.client.isReply(), false);
  assert.equal(f.client.snapshot().changes.length, 0);
  f.respond(async () => ({ proposal: { ...card(), status: 'dismissed' } }));
  await f.client.dismiss('card-a');
  assert.deepEqual(f.client.snapshot().cards, []);
});

test('duplicate pending clicks send once; delayed completion after clear cannot return state', async () => {
  const f = fixture(), wait = deferred();
  f.respond(() => wait.promise);
  const a = f.client.apply('card-a'), b = f.client.apply('card-a');
  await Promise.resolve();
  assert.equal(f.calls.length, 1);
  assert.deepEqual(f.client.snapshot().pending, ['card:card-a']);
  f.client.clear(); wait.resolve({ self_change: change() }); await Promise.all([a, b]);
  assert.deepEqual(f.client.snapshot().changes, []);
});

test('owner change before queued mutation prevents even the request', async () => {
  const f = fixture();
  const pending = f.client.apply('card-a'); f.key = 'replacement-owner'; await pending;
  assert.equal(f.calls.length, 0);
});

test('Undo changes original to Undone, acknowledges own generation and never adds its line', async () => {
  const f = fixture();
  f.client.accept({ unseen: [change()] });
  f.respond(async path => path.endsWith('/seen') ? { seen: true } : { self_change: change(3, 'undo') });
  await f.client.undo(2);
  assert.deepEqual(f.calls.map(call => call.path), ['/officer/self/undo', '/officer/self/seen']);
  assert.deepEqual(f.calls[1].body, { generation: 3 });
  f.client.accept({ unseen: [change(), change(3, 'undo')] });
  const state = f.client.snapshot();
  assert.equal(state.changes.length, 1); assert.equal(state.changes[0].undone, true);
  assert.equal(state.changes[0].undo_available, false);
});

test('failed Undo keeps original available and publishes no fictional Undone line', async () => {
  const f = fixture(); f.client.accept({ unseen: [change()] });
  f.respond(async () => { throw new Error('Undo unavailable'); });
  await f.client.undo(2);
  assert.equal(f.client.snapshot().changes[0].undone, undefined);
  assert.equal(f.client.snapshot().changes[0].undo_available, true);
  assert.equal(f.client.snapshot().changes[0].notice, 'Undo unavailable');
  assert.equal(f.client.snapshot().changes[0].error, true);
});

test('answer packets merge suggestions and exact notices without interpreting question text', () => {
  const f = fixture();
  f.client.accept({ self_proposals: [card('card-b')], self_notice: 'A server notice', text: 'yes' });
  assert.equal(f.client.snapshot().cards.length, 2);
  assert.equal(f.client.snapshot().notice, 'A server notice');
  assert.equal(f.calls.length, 0);
});

test('seen is explicit, coalesces concurrent calls and a failure remains retryable', async () => {
  const f = fixture(), wait = deferred();
  f.respond(() => wait.promise);
  const a = f.client.seen(2), b = f.client.seen(2);
  await Promise.resolve(); assert.equal(f.calls.length, 1);
  wait.reject(new Error('Seen unavailable')); await Promise.all([a, b]);
  assert.equal(f.client.snapshot().notice, 'Seen unavailable');
  f.respond(async () => ({ seen: true })); await f.client.seen(2);
  assert.equal(f.calls.length, 2);
});

test('unconfirmed Apply response keeps card disabled, has no direct change line and retains operation', async () => {
  const f = fixture(), saved = { ...f.draft };
  f.client.beginReply('card-a');
  f.respond(async () => ({ self_change: { ...change(), durable: false, line: 'Saved, but the disk did not confirm it.' } }));
  await f.client.apply('card-a');
  const state = f.client.snapshot();
  assert.equal(state.cards[0].status, 'applying');
  assert.equal(state.cards[0].notice, 'Saved, but the disk did not confirm it.');
  assert.equal(state.notice, state.cards[0].notice);
  assert.deepEqual(state.changes, []);
  assert.deepEqual(f.draft, saved);
  assert.equal(f.client.isReply(), false);
  await f.client.apply('card-a'); await f.client.dismiss('card-a');
  assert.equal(f.calls.length, 1);
  f.respond(async path => path === '/officer/self' ? { cards: [card()] } : { self_change: change() });
  await f.client.refresh(); await f.client.apply('card-a');
  assert.equal(f.calls[0].body.op_id, f.calls[2].body.op_id);
});

test('GET begun during failed Apply cannot resurrect the open card after unknown 503', async () => {
  const f = fixture(), mutation = deferred(), get = deferred();
  f.respond(path => path === '/officer/self' ? get.promise : mutation.promise);
  const apply = f.client.apply('card-a');
  await Promise.resolve();
  const refresh = f.client.refresh();
  mutation.reject(Object.assign(new Error('Outcome not confirmed'), { status: 503 }));
  await apply;
  get.resolve({ cards: [card()] }); await refresh;
  assert.equal(f.client.snapshot().cards[0].status, 'applying');
  assert.equal(f.client.snapshot().cards[0].notice, 'Outcome not confirmed');
  await f.client.dismiss('card-a');
  assert.equal(f.calls.length, 2);
});

test('unseen Undo after lost seen and reload is suppressed and acknowledgement retries only on another GET', async () => {
  const first = fixture(); first.client.accept({ unseen: [change()] });
  first.respond(async path => {
    if (path.endsWith('/seen')) throw new Error('Seen response lost');
    return { self_change: change(3, 'undo') };
  });
  await first.client.undo(2);
  assert.equal(first.client.snapshot().changes.length, 1);
  assert.equal(first.client.snapshot().changes[0].undone, true);
  const reloaded = fixture(); let acknowledgements = 0;
  reloaded.respond(async path => {
    if (path.endsWith('/seen')) { acknowledgements++; return { seen: acknowledgements > 1 }; }
    return { cards: [], unseen: [change(3, 'undo')] };
  });
  await reloaded.client.refresh();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(reloaded.client.snapshot().changes, []);
  assert.equal(acknowledgements, 1);
  await reloaded.client.refresh();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(reloaded.client.snapshot().changes, []);
  assert.equal(acknowledgements, 2);
});

test('typed Reply result settles exact card without another Apply request', () => {
  const f = fixture();
  f.client.beginReply('card-a'); const binding = f.client.takeApproval();
  assert.equal(f.client.replyResult(binding, { self_change: change() }), true);
  assert.deepEqual(f.client.snapshot().cards, []);
  assert.equal(f.client.snapshot().changes.length, 1);
  assert.equal(f.calls.length, 0);
});

test('ordinary answer to a Reply never closes its card or creates a change', () => {
  const f = fixture();
  f.client.beginReply('card-a'); const binding = f.client.takeApproval();
  assert.equal(f.client.replyResult(binding, { text: 'Here is an explanation.' }), false);
  assert.equal(f.client.snapshot().cards[0].status, 'open');
  assert.deepEqual(f.client.snapshot().changes, []);
});

test('typed Reply unconfirmed save and unknown transport keep the card disabled', () => {
  for (const error of [null, Object.assign(new Error('Outcome unknown'), { status: 503 }), new Error('Connection lost')]) {
    const f = fixture();
    f.client.beginReply('card-a'); const binding = f.client.takeApproval();
    const packet = error ? null : { self_change: { ...change(), durable: false, line: 'Unconfirmed save' } };
    assert.equal(f.client.replyResult(binding, packet, error), true);
    assert.equal(f.client.snapshot().cards[0].status, 'applying');
    assert.deepEqual(f.client.snapshot().changes, []);
    assert.equal(f.calls.length, 0);
  }
});

test('typed Reply stale refusal leaves Dismiss and exact required sentence', () => {
  const f = fixture();
  f.client.beginReply('card-a'); const binding = f.client.takeApproval();
  f.client.replyResult(binding, null, Object.assign(new Error(CHANGED), { status: 409 }));
  assert.equal(f.client.snapshot().cards[0].status, 'stale');
  assert.equal(f.client.snapshot().notice, CHANGED);
});

test('typed Reply result preserves changed card and rejects fabricated binding or previous owner context', () => {
  const f = fixture();
  f.client.beginReply('card-a'); const binding = f.client.takeApproval();
  assert.equal(f.client.replyResult({ ...binding }, { self_change: change() }), false);
  f.client.accept({ cards: [card('card-a', 'replacement')] });
  assert.equal(f.client.replyResult(binding, { self_change: change() }), true);
  assert.equal(f.client.snapshot().cards[0].sha256, 'replacement');
  assert.equal(f.client.snapshot().changes.length, 1);
  f.client.accept({ cards: [card()] });
  f.key = 'another-owner'; f.client.snapshot();
  f.client.accept({ cards: [card()] });
  assert.equal(f.client.replyResult(binding, { self_change: change() }), false);
  assert.equal(f.client.snapshot().cards.length, 1);
});

test('confirmed typed Reply result survives poll card removal after another tab saw the change', () => {
  const f = fixture();
  f.client.beginReply('card-a'); const binding = f.client.takeApproval();
  f.client.accept({ cards: [], unseen: [] });
  assert.equal(f.client.replyResult(binding, { self_change: change() }), true);
  assert.deepEqual(f.client.snapshot().cards, []);
  assert.equal(f.client.snapshot().changes.length, 1);
  assert.equal(f.client.snapshot().changes[0].generation, 2);
  assert.equal(f.calls.length, 0);
});

test('successful seen acknowledgement wins over a previously started unseen GET', async () => {
  const f = fixture(), old = deferred();
  f.client.accept({ unseen: [change()] });
  f.respond(path => path === '/officer/self' ? old.promise : Promise.resolve({ seen: true }));
  const refresh = f.client.refresh();
  await f.client.seen(2);
  assert.equal(f.client.snapshot().changes[0].unseen, false);
  old.resolve({ cards: [card()], unseen: [change()] });
  assert.equal(await refresh, null);
  assert.equal(f.client.snapshot().changes[0].unseen, false);
});
