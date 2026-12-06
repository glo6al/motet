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
function fixture(onConfirmedApply) {
  let draft = { value: 'ordinary\r\n🪴 draft  ', start: 2, end: 9, direction: 'backward' };
  let key = 'fictional-owner', scope = 'stage', serial = 0;
  const calls = [], states = [];
  let transport = async () => ({});
  const client = create({
    readDraft: () => ({ ...draft }), writeDraft: value => { draft = { ...value }; },
    owner: () => key, context: () => scope, onChange: state => states.push(state),
    request: (path, body) => { calls.push({ path, body }); return transport(path, body); },
    onConfirmedApply,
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
    assert.deepEqual(f.client.snapshot().cards, property === 'key' ? [] : [card()]);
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
  assert.equal(f.client.snapshot().notice, 'The self change could not be confirmed.');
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
  assert.equal(f.client.snapshot().changes[0].notice, 'The self change could not be confirmed.');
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
  assert.equal(f.client.snapshot().notice, '');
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


test('context switches retain seen answer lines, Undone and cards while retiring only Reply', async () => {
  const f = fixture(), saved = { ...f.draft };
  f.client.accept({ self_change: change(2), self_proposals: [card('card-b', 'digest-b')] });
  f.respond(async path => path.endsWith('/seen') ? { seen: true } : { self_change: change(4, 'undo') });
  await f.client.seen(2);
  f.client.accept({ self_change: change(3) });
  await f.client.undo(3);
  const before = f.client.snapshot();
  f.client.beginReply('card-a'); f.draft.value = 'private Reply';
  f.scope = 'agent:fictional'; const away = f.client.snapshot();
  assert.equal(away.reply, null); assert.deepEqual(f.draft, saved);
  assert.deepEqual(away.cards, before.cards); assert.deepEqual(away.changes, before.changes);
  f.scope = 'stage'; const back = f.client.snapshot();
  assert.deepEqual(back.cards, before.cards); assert.deepEqual(back.changes, before.changes);
  assert.equal(back.changes.find(row => row.generation === 3).undone, true);
  f.key = 'different-owner'; const reset = f.client.snapshot();
  assert.deepEqual(reset.cards, []); assert.deepEqual(reset.changes, []);
});

test('context switch fences a late GET without wiping the retained owner records', async () => {
  const f = fixture(), wait = deferred();
  f.client.accept({ self_change: change() });
  f.respond(() => wait.promise); const reading = f.client.refresh();
  f.scope = 'agent:fictional'; const retained = f.client.snapshot();
  wait.resolve({ cards: [], unseen: [change(9)] });
  assert.equal(await reading, null);
  assert.deepEqual(f.client.snapshot().cards, retained.cards);
  assert.deepEqual(f.client.snapshot().changes, retained.changes);
});

test('scope retirement keeps an uncertain Apply disabled and retains its operation for a fresh retry', async () => {
  const f = fixture(), old = deferred(), next = deferred(); let phase = 0;
  f.respond(path => path === '/officer/self' ? Promise.resolve({ cards: [card()] }) : ++phase === 1 ? old.promise : next.promise);
  const first = f.client.apply('card-a'); await Promise.resolve();
  const op = f.calls[0].body.op_id;
  f.scope = 'agent:fictional'; const retired = f.client.snapshot();
  assert.equal(retired.cards[0].status, 'applying'); assert.deepEqual(retired.pending, []);
  await f.client.dismiss('card-a'); assert.equal(f.calls.length, 1);
  await f.client.refresh();
  const second = f.client.apply('card-a'); await Promise.resolve();
  assert.equal(f.calls.at(-1).body.op_id, op);
  old.resolve({ self_change: change(2) }); await first;
  assert.equal(f.client.snapshot().changes.length, 0);
  assert.deepEqual(f.client.snapshot().pending, ['card:card-a'], 'old finally erased the new operation');
  next.resolve({ self_change: change(3) }); await second;
  assert.equal(f.client.snapshot().changes[0].generation, 3);
  assert.deepEqual(f.client.snapshot().pending, []);
});

test('queued Apply retired by context never sends and Undo retry retains its operation ID', async () => {
  const f = fixture();
  const apply = f.client.apply('card-a'); f.scope = 'away'; await apply;
  assert.equal(f.calls.length, 0);
  const old = deferred();
  f.client.accept({ self_change: change() });
  f.respond(() => old.promise); const undo = f.client.undo(2); await Promise.resolve();
  const op = f.calls[0].body.op_id;
  f.scope = 'back'; f.client.snapshot();
  f.respond(async path => path.endsWith('/seen') ? { seen: true } : { self_change: change(3, 'undo') });
  await f.client.undo(2); assert.equal(f.calls[1].body.op_id, op);
  old.resolve({ self_change: change(4, 'undo') }); await undo;
  assert.equal(f.client.snapshot().changes[0].undone, true);
  assert(!f.client.snapshot().changes.some(row => row.generation === 4));
});

test('background GET and seen failures are silent, preserve owner notice, and retry', async () => {
  for (const message of ['Failed to fetch', 'Load failed', 'signal timed out']) {
    const f = fixture(); f.client.accept({ self_change: change(), self_notice: CHANGED });
    const before = f.client.snapshot(); f.respond(async () => { throw new Error(message); });
    const emissions = f.states.length;
    await f.client.refresh(); await f.client.seen(2);
    assert.equal(f.client.snapshot().notice, CHANGED);
    assert.deepEqual(f.client.snapshot().cards, before.cards); assert.deepEqual(f.client.snapshot().changes, before.changes);
    assert.equal(f.states.length, emissions, 'background failure repainted a global notice');
    assert.equal(JSON.stringify(f.states).includes(message), false);
    f.respond(async path => path.endsWith('/seen') ? { seen: true } : { cards: [card()], notice: '' });
    await f.client.refresh(); await f.client.seen(2);
    assert.equal(f.client.snapshot().changes[0].unseen, false);
    assert.equal(f.calls.filter(call => call.path.endsWith('/seen')).length, 2);
  }
});

test('retired seen completion cannot erase a newer acknowledgement or mark an unseen line', async () => {
  const f = fixture(), old = deferred(), next = deferred(); let n = 0;
  f.client.accept({ unseen: [change()] }); f.respond(() => ++n === 1 ? old.promise : next.promise);
  const first = f.client.seen(2); await Promise.resolve();
  f.scope = 'away'; f.client.snapshot();
  const second = f.client.seen(2); await Promise.resolve();
  old.resolve({ seen: true }); await first;
  assert.equal(f.client.snapshot().changes[0].unseen, true);
  const coalesced = f.client.seen(2); await Promise.resolve(); assert.equal(f.calls.length, 2);
  next.resolve({ seen: true }); await Promise.all([second, coalesced]);
  assert.equal(f.client.snapshot().changes[0].unseen, false);
});

test('definite Undo refusal removes Undo permanently while a transport failure keeps retry', async () => {
  const f = fixture(); f.client.accept({ self_change: change() });
  const refusal = 'That change has moved; nothing was undone.';
  f.respond(async () => { throw Object.assign(new Error(refusal), { status: 409 }); });
  await f.client.undo(2);
  assert.equal(f.client.snapshot().changes[0].undo_available, false);
  assert.equal(f.client.snapshot().changes[0].notice, refusal);
  f.client.accept({ unseen: [change()] });
  assert.equal(f.client.snapshot().changes[0].undo_available, false);
  const g = fixture(); g.client.accept({ self_change: change() });
  g.respond(async () => { throw new Error('Failed to fetch'); }); await g.client.undo(2);
  assert.equal(g.client.snapshot().changes[0].undo_available, true);
  assert.equal(g.client.snapshot().changes[0].notice, 'The self change could not be confirmed.');
});

test('only newest status-only unseen is shown while answer, seen and Undone lines persist', async () => {
  const f = fixture(); f.client.accept({ self_change: change(2) });
  f.respond(async path => path.endsWith('/seen') ? { seen: true } : { self_change: change(5, 'undo') });
  f.client.accept({ unseen: [change(4), change(3), change(1)] });
  assert.deepEqual(f.client.snapshot().changes.map(row => row.generation), [2, 4]);
  await f.client.seen(4);
  await f.client.undo(2);
  f.client.accept({ unseen: [change(7), change(6), change(8, 'undo')] });
  await new Promise(resolve => setImmediate(resolve));
  let state = f.client.snapshot();
  assert.deepEqual(state.changes.map(row => row.generation), [2, 4, 7]);
  assert.equal(state.changes[0].undone, true);
  assert.equal(state.changes.find(row => row.generation === 4).unseen, false);
  assert(f.calls.some(call => call.path.endsWith('/seen') && call.body.generation === 8));
  f.client.accept({ unseen: [change(9)] });
  assert.deepEqual(f.client.snapshot().changes.map(row => row.generation), [2, 4, 9]);
  f.client.accept({ unseen: [] });
  assert.deepEqual(f.client.snapshot().changes.map(row => row.generation), [2, 4]);
});

test('owner action transport errors use existing server wording while HTTP refusals stay exact', async () => {
  for (const action of ['apply', 'dismiss', 'undo', 'reply']) {
    const f = fixture(); f.client.accept({ self_change: change() });
    f.respond(async () => { throw new Error('Load failed'); });
    if (action === 'reply') { f.client.beginReply('card-a'); const b = f.client.takeApproval(); f.client.replyResult(b, null, new Error('Load failed')); }
    else await f.client[action](action === 'undo' ? 2 : 'card-a');
    assert.equal(f.client.snapshot().notice, 'The self change could not be confirmed.');
    assert.equal(JSON.stringify(f.client.snapshot()).includes('Load failed'), false);
  }
});


test('a rendered status line survives context fencing of its in-flight seen acknowledgement', async () => {
  const f = fixture(), old = deferred(), next = deferred(); let calls = 0;
  f.client.accept({ unseen: [change()] });
  f.respond(() => ++calls === 1 ? old.promise : next.promise);
  const acknowledging = f.client.seen(2); await Promise.resolve();
  f.scope = 'away'; f.client.snapshot();
  const second = f.client.seen(2); await Promise.resolve();
  old.resolve({ seen: true }); assert.equal(await acknowledging, null);
  f.client.accept({ unseen: [] });
  const retained = f.client.snapshot();
  assert.deepEqual(retained.cards, [card()]); assert.equal(retained.changes.length, 1);
  assert.equal(retained.changes[0].generation, 2); assert.equal(retained.changes[0].undo_available, true);
  assert.equal(retained.changes[0].unseen, true);
  const coalesced = f.client.seen(2); await Promise.resolve(); assert.equal(calls, 2);
  next.resolve({ seen: true }); await Promise.all([second, coalesced]);
  assert.equal(f.client.snapshot().changes[0].unseen, false);
  f.scope = 'stage'; assert.equal(f.client.snapshot().changes.length, 1);
});

test('failed seen retains locally viewed history while later polls prune never-viewed status rows', async () => {
  const f = fixture(); f.client.accept({ unseen: [change(2)] });
  f.respond(async () => { throw new Error('Load failed'); }); await f.client.seen(2);
  f.client.accept({ unseen: [change(3), change(2)] });
  assert.deepEqual(f.client.snapshot().changes.map(row => row.generation), [2, 3]);
  f.client.accept({ unseen: [change(4)] });
  assert.deepEqual(f.client.snapshot().changes.map(row => row.generation), [2, 4]);
  assert.equal(f.client.snapshot().notice, '');
});

test('a page-owned stale Reply notice survives successful empty polls and background acknowledgements', async () => {
  const f = fixture(), saved = { ...f.draft };
  f.client.beginReply('card-a'); f.draft.value = 'Unsent reply';
  f.respond(async path => path.endsWith('/seen') ? { seen: true } : { cards: [], unseen: [], notice: '' });
  await f.client.refresh();
  assert.equal(f.client.snapshot().notice, CHANGED);
  assert.equal(f.client.isReply(), false);
  assert.deepEqual(f.draft, saved);
  for (let n = 0; n < 3; n++) {
    await f.client.refresh();
    assert.equal(f.client.snapshot().notice, CHANGED);
  }
  await f.client.seen(2);
  f.scope = 'desk'; f.client.snapshot();
  await f.client.refresh();
  assert.equal(f.client.snapshot().notice, CHANGED);
  assert.equal(f.client.takeApproval(), null);
});

test('the next owner action or Reply retires only the page-owned notice', async () => {
  for (const action of ['owner', 'reply', 'apply', 'dismiss', 'undo', 'cancel', 'suggestion', 'control']) {
    const f = fixture();
    f.client.beginReply('card-a'); f.client.accept({ cards: [], notice: '' });
    f.client.accept({ cards: [card()], notice: '' });
    assert.equal(f.client.snapshot().notice, CHANGED);
    f.respond(async path => path.endsWith('/seen') ? { seen: true } : { self_change: change(3, action === 'undo' ? 'undo' : 'apply') });
    if (action === 'owner') f.client.ownerAction();
    else if (action === 'reply') f.client.beginReply('card-a');
    else if (['cancel', 'suggestion', 'control'].includes(action)) f.client.endReply(action);
    else await f.client[action](action === 'undo' ? 2 : 'card-a');
    assert.equal(f.client.snapshot().notice, '', action);
  }
  const f = fixture();
  f.client.accept({ notice: 'An unfinished change by Motet was left out.' });
  f.client.ownerAction();
  assert.equal(f.client.snapshot().notice, 'An unfinished change by Motet was left out.');
  const emissions = f.states.length;
  f.client.ownerAction();
  assert.equal(f.states.length, emissions, 'an empty page notice must not cause a repaint');
});

test('passive Reply retirement does not clear the page-owned notice, but owner reset does', () => {
  for (const reason of ['scope', 'hidden', 'closed', 'restore', 'reload']) {
    const f = fixture(); f.client.beginReply('card-a');
    f.client.accept({ cards: [], notice: '' });
    f.client.endReply(reason);
    assert.equal(f.client.snapshot().notice, CHANGED, reason);
    f.key = 'different-fictional-owner';
    assert.equal(f.client.snapshot().notice, '');
  }
});

const historyId = n => '00000000-0000-4000-8000-' + String(n).padStart(12, '0');
test('history batches at most forty distinct canonical request UUIDs without ingesting metadata', async () => {
  const f = fixture(), before = f.client.snapshot(), emissions = f.states.length;
  const entries = [{ request_id: historyId(1), self_change: change() }];
  f.respond(async () => ({ entries, cards: [], unseen: [change()], self_change: change(), notice: 'Not history data' }));
  const ids = [null, '', {}, 'not-a-uuid', historyId(1), historyId(1), ...Array.from({ length: 44 }, (_, n) => historyId(n + 2))];
  const result = await f.client.history(ids);
  assert.deepEqual(f.calls, [{ path: '/officer/self/history', body: { request_ids: Array.from({ length: 40 }, (_, n) => historyId(n + 1)) } }]);
  assert.deepEqual(result, entries);
  assert.notEqual(result, entries);
  assert.deepEqual(f.client.snapshot(), before);
  assert.equal(f.states.length, emissions);
  assert.equal(f.calls.some(call => call.path.endsWith('/seen')), false);
});

test('empty, malformed and failed background history reads remain silent and never act', async () => {
  const f = fixture(), before = f.client.snapshot(), emissions = f.states.length;
  for (const input of [undefined, null, {}, [], ['', 'bad-id', 42]]) assert.deepEqual(await f.client.history(input), []);
  assert.equal(f.calls.length, 0);
  for (const response of [null, {}, { entries: 'not an array' }]) {
    f.respond(async () => response);
    assert.equal(await f.client.history([historyId(1)]), null);
  }
  f.respond(async () => { throw new Error('Failed to fetch'); });
  assert.equal(await f.client.history([historyId(1)]), null);
  assert.deepEqual(f.client.snapshot(), before);
  assert.equal(f.states.length, emissions);
  assert.equal(f.calls.every(call => call.path === '/officer/self/history'), true);
});

test('history results from an old owner, an owner ABA or a same-owner reset are fenced', async () => {
  for (const retirement of ['owner', 'aba', 'clear']) {
    const f = fixture(), wait = deferred(); f.respond(() => wait.promise);
    const reading = f.client.history([historyId(1)]);
    if (retirement === 'clear') f.client.clear();
    else {
      f.key = 'different-fictional-owner';
      if (retirement === 'aba') { f.client.snapshot(); f.key = 'fictional-owner'; }
    }
    wait.resolve({ entries: [{ request_id: historyId(1), self_change: change() }] });
    assert.equal(await reading, null, retirement);
    assert.deepEqual(f.client.snapshot().changes, []);
    assert.equal(f.calls.length, 1);
  }
});

test('history belongs to the owner and survives passive composer context changes', async () => {
  const f = fixture(), wait = deferred(), entries = [{ request_id: historyId(1), self_change: change() }];
  f.respond(() => wait.promise);
  const reading = f.client.history([historyId(1)]);
  f.scope = 'another-fictional-desk'; f.client.snapshot();
  wait.resolve({ entries });
  assert.deepEqual(await reading, entries);
  assert.deepEqual(f.client.snapshot().changes, []);
  assert.equal(f.calls.length, 1);
});


const confirmedChange = (request_id, generation = 2) => ({ ...change(generation), request_id });
test('confirmed button Apply notifies the submitted operation without exposing mutable view data', async () => {
  const confirmations = [], f = fixture((item, context) => {
    confirmations.push({ item: JSON.parse(JSON.stringify(item)), context: JSON.parse(JSON.stringify(context)) });
    item.generation = 999; context.source = 'tampered';
  });
  f.respond(async (_path, body) => ({ self_change: confirmedChange(body.op_id) }));
  await f.client.apply('card-a');
  assert.deepEqual(confirmations, [{ item: confirmedChange('fictional-operation-1'), context: { source: 'button', op_id: 'fictional-operation-1' } }]);
  assert.equal(f.client.snapshot().changes[0].generation, 2);
  assert.deepEqual(f.client.snapshot().cards, []);
});

test('typed yes confirmation notifies only its submitted request and copied placement', () => {
  const confirmations = [], f = fixture((item, context) => confirmations.push({ item, context }));
  f.client.beginReply('card-a'); const binding = f.client.takeApproval();
  const placement = { context: { scope: 'station', agent: 'fictional-agent' }, ts: 100 };
  assert.equal(f.client.replyResult(binding, { self_change: confirmedChange(historyId(1)) }, null,
    { request_id: historyId(1), placement }), true);
  assert.deepEqual(confirmations, [{ item: confirmedChange(historyId(1)), context: { source: 'reply', placement } }]);
  assert.notEqual(confirmations[0].context.placement, placement);
  confirmations[0].context.placement.context.agent = 'changed';
  assert.equal(placement.context.agent, 'fictional-agent');
});

test('errors, uncertain saves, foreign IDs and ordinary results never notify confirmation', async () => {
  const variants = [
    ['error', null], ['uncertain', { durable: false }], ['missing-durability', { durable: undefined }],
    ['foreign', { request_id: 'another-operation' }], ['undo', { kind: 'undo' }],
    ['zero', { generation: 0 }], ['unsafe', { generation: Number.MAX_SAFE_INTEGER + 1 }], ['noop', null]
  ];
  for (const [kind, patch] of variants) {
    const confirmations = [], f = fixture((...args) => confirmations.push(args));
    f.respond(async (_path, body) => {
      if (kind === 'error') throw new Error('Fictional failure');
      return kind === 'noop' ? {} : { self_change: { ...confirmedChange(body.op_id), ...patch } };
    });
    await f.client.apply('card-a');
    assert.equal(confirmations.length, 0, 'button ' + kind);
    const g = fixture((...args) => confirmations.push(args));
    g.client.beginReply('card-a'); const binding = g.client.takeApproval();
    const packet = kind === 'noop' ? {} : { self_change: { ...confirmedChange(historyId(1)), ...patch } };
    g.client.replyResult(binding, packet, kind === 'error' ? new Error('Fictional failure') : null,
      { request_id: historyId(1), placement: { ts: 1 } });
    assert.equal(confirmations.length, 0, 'reply ' + kind);
  }
  for (const phase of ['ordinary', 'fabricated', 'no-publication', 'accept', 'history', 'undo']) {
    const confirmations = [], f = fixture((...args) => confirmations.push(args));
    const packet = { self_change: confirmedChange(historyId(1)) };
    if (phase === 'accept') f.client.accept({ ...packet, unseen: [packet.self_change] });
    else if (phase === 'history') { f.respond(async () => ({ entries: [{ request_id: historyId(1), self_change: packet.self_change }] })); await f.client.history([historyId(1)]); }
    else if (phase === 'undo') { f.respond(async path => path.endsWith('/seen') ? { seen: true } : packet); await f.client.undo(2); }
    else {
      f.client.beginReply('card-a'); const binding = f.client.takeApproval();
      f.client.replyResult(phase === 'fabricated' ? { ...binding } : binding,
        phase === 'ordinary' ? { ...packet, text: 'A fictional explanation.' } : packet, null,
        phase === 'no-publication' ? undefined : { request_id: historyId(1), placement: { ts: 1 } });
    }
    assert.equal(confirmations.length, 0, phase);
  }
});

test('a late confirmed Apply survives context retirement only through the owner handoff', async () => {
  const confirmations = [], f = fixture((...args) => confirmations.push(args)), wait = deferred();
  const saved = { ...f.draft }; f.respond(() => wait.promise);
  f.client.beginReply('card-a'); const applying = f.client.apply('card-a'); await Promise.resolve();
  const op = f.calls[0].body.op_id;
  f.scope = 'another-fictional-desk'; f.client.snapshot();
  const before = f.client.snapshot();
  wait.resolve({ self_change: confirmedChange(op) });
  assert.equal(await applying, null);
  assert.equal(confirmations.length, 1);
  assert.deepEqual(confirmations[0], [confirmedChange(op), { source: 'button', op_id: op }]);
  assert.deepEqual(f.client.snapshot(), before);
  assert.deepEqual(f.draft, saved);
  const g = fixture((...args) => confirmations.push(args));
  g.client.beginReply('card-a'); const binding = g.client.takeApproval();
  g.scope = 'new-fictional-context'; const prior = g.client.snapshot();
  assert.equal(g.client.replyResult(binding, { self_change: confirmedChange(historyId(1)) }, null,
    { request_id: historyId(1), placement: { ts: 10 } }), false);
  assert.deepEqual(g.client.snapshot(), prior);
  assert.equal(confirmations.length, 2);
  assert.deepEqual(confirmations[1], [confirmedChange(historyId(1)), { source: 'reply', placement: { ts: 10 } }]);
});

test('owner change, observed ABA and full reset block both confirmed handoffs', async () => {
  for (const retirement of ['owner', 'aba', 'clear']) {
    for (const mode of ['button', 'reply']) {
      const confirmations = [], f = fixture((...args) => confirmations.push(args)), wait = deferred();
      f.respond(() => wait.promise); f.client.beginReply('card-a');
      const binding = mode === 'reply' ? f.client.takeApproval() : null;
      const applying = mode === 'button' ? f.client.apply('card-a') : null;
      await Promise.resolve();
      const op = mode === 'button' ? f.calls[0].body.op_id : historyId(1);
      if (retirement === 'clear') f.client.clear();
      else { f.key = 'different-fictional-owner'; if (retirement === 'aba') { f.client.snapshot(); f.key = 'fictional-owner'; } }
      const packet = { self_change: confirmedChange(op) };
      if (mode === 'button') { wait.resolve(packet); await applying; }
      else f.client.replyResult(binding, packet, null, { request_id: op, placement: { ts: 1 } });
      assert.equal(confirmations.length, 0, retirement + ' ' + mode);
      assert.deepEqual(f.client.snapshot().changes, []);
    }
  }
});

test('confirmed operation replay notifies once and callback failure cannot fail Apply', async () => {
  const confirmations = [], f = fixture((...args) => { confirmations.push(args); throw new Error('Fictional observer failure'); });
  const wait = deferred(); f.respond(() => wait.promise);
  const first = f.client.apply('card-a'); await Promise.resolve(); const op = f.calls[0].body.op_id;
  f.scope = 'away'; f.client.snapshot(); wait.resolve({ self_change: confirmedChange(op) }); await first;
  assert.equal(confirmations.length, 1);
  f.client.accept({ cards: [card()] });
  f.respond(async (_path, body) => ({ self_change: confirmedChange(body.op_id) }));
  const result = await f.client.apply('card-a');
  assert.equal(f.calls[1].body.op_id, op);
  assert.equal(result.self_change.generation, 2);
  assert.equal(confirmations.length, 1);
  assert.equal(f.client.snapshot().notice, '');
  assert.deepEqual(f.client.snapshot().cards, []);
  const g = fixture((...args) => { confirmations.push(args); throw new Error('Fictional observer failure'); });
  g.client.beginReply('card-a'); const binding = g.client.takeApproval();
  const packet = { self_change: confirmedChange(historyId(1)) }, publication = { request_id: historyId(1), placement: { ts: 10 } };
  assert.equal(g.client.replyResult(binding, packet, null, publication), true);
  assert.equal(g.client.replyResult(binding, packet, null, publication), true);
  assert.equal(confirmations.length, 2);
  assert.equal(g.client.snapshot().notice, '');
  let attempts = 0;
  const h = fixture(() => { attempts++; throw new Error('Fictional observer failure'); });
  h.respond(async (_path, body) => ({ self_change: confirmedChange(body.op_id) }));
  const active = await h.client.apply('card-a');
  assert.equal(attempts, 1);
  assert.equal(active.self_change.generation, 2);
  assert.deepEqual(h.client.snapshot().cards, []);
  assert.equal(h.client.snapshot().changes[0].generation, 2);
  assert.equal(h.client.snapshot().notice, '');
});
