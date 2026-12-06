/* In-memory owner self-change controller. The page owns transport and rendering. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.OfficerSelfClient = factory();
}(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';
  const CHANGED = 'That suggestion has changed; look at it again.';
  const copy = value => value == null ? value : JSON.parse(JSON.stringify(value));
  function create(options) {
    const readDraft = options.readDraft;
    const writeDraft = options.writeDraft;
    const notify = options.onChange || function () {};
    const context = options.context || (() => '');
    const owner = options.owner || (() => '');
    const request = options.request;
    const newOpId = options.newOpId || (() => globalThis.crypto.randomUUID());
    let key = owner(), scope = context(), epoch = 0, refreshId = 0;
    let cards = [], changes = [], reply = null, ordinary = null, notice = '', writable = false;
    const pending = new Map(), operations = new Map(), acknowledgements = new Map();
    const hiddenUndos = new Set();
    const sentBindings = new WeakMap();
    function snapshot() {
      return copy({ cards, changes, reply, notice, writable, pending: Array.from(pending.keys()) });
    }
    function emit() { notify(snapshot()); }
    function finishReply() {
      if (!reply) return;
      const saved = ordinary;
      reply = null;
      ordinary = null;
      // Clear the binding before restoring; the page's draft hooks can re-enter.
      writeDraft(copy(saved));
    }
    function reset() {
      epoch++;
      refreshId++;
      finishReply();
      cards = []; changes = []; notice = ''; writable = false;
      pending.clear(); operations.clear(); acknowledgements.clear(); hiddenUndos.clear();
      key = owner(); scope = context();
      emit();
    }
    function sync() {
      if (key !== owner() || scope !== context()) reset();
    }
    function live(token) { sync(); return token === epoch; }
    function endReply(reason) {
      sync();
      const active = !!reply;
      finishReply();
      if (reason === 'stale' && active) notice = CHANGED;
      emit();
    }
    function currentCard(id) { return cards.find(card => card.id === id); }
    function validateReply() {
      if (!reply) return;
      const card = currentCard(reply.card_id);
      if (!card || card.status !== 'open' || card.sha256 !== reply.sha256) {
        finishReply(); notice = CHANGED;
      }
    }
    function addChange(change, unseen) {
      if (!change || !Number.isSafeInteger(change.generation)) return;
      if (change.kind === 'undo') {
        hiddenUndos.add(change.generation);
        changes = changes.filter(item => item.generation !== change.generation);
        // Undo records may survive a lost seen acknowledgement and a reload.
        // Suppress them before rendering, then retry only on explicit ingestion.
        seen(change.generation);
        return;
      }
      if (hiddenUndos.has(change.generation)) return;
      const existing = changes.find(item => item.generation === change.generation);
      if (existing) {
        Object.assign(existing, copy(change));
        if (unseen) existing.unseen = true;
        if (existing.undone) existing.undo_available = false;
      } else changes.push(Object.assign(copy(change), { unseen: !!unseen }));
      changes.sort((a, b) => a.generation - b.generation);
    }
    function accept(packet) {
      sync();
      if (!packet || typeof packet !== 'object') return snapshot();
      const value = packet.self && typeof packet.self === 'object' ? packet.self : packet;
      if (Array.isArray(value.cards)) cards = copy(value.cards);
      if (Array.isArray(value.unseen)) value.unseen.forEach(change => addChange(change, true));
      if (Array.isArray(packet.self_proposals)) {
        for (const card of packet.self_proposals) {
          cards = cards.filter(item => item.id !== card.id);
          if (card.status === 'open' || card.status === 'applying' || card.status === 'stale') cards.push(copy(card));
        }
      }
      if (typeof packet.self_notice === 'string') notice = packet.self_notice;
      if (value.self_change) addChange(value.self_change);
      if (packet !== value && packet.self_change) addChange(packet.self_change);
      if (typeof value.writable === 'boolean') writable = value.writable;
      if (typeof value.notice === 'string') notice = value.notice;
      validateReply(); emit(); return snapshot();
    }
    async function refresh() {
      sync();
      const token = epoch, serial = ++refreshId;
      try {
        const packet = await request('/officer/self');
        if (!live(token) || serial !== refreshId) return null;
        return accept(packet);
      } catch (error) {
        if (live(token) && serial === refreshId) { notice = String(error.message || error); emit(); }
        return null;
      }
    }
    function beginReply(id) {
      sync();
      const card = currentCard(id);
      if (!card || card.status !== 'open') { notice = CHANGED; emit(); return false; }
      if (!reply) ordinary = copy(readDraft());
      reply = { card_id: card.id, sha256: card.sha256, file: card.file };
      notice = '';
      writeDraft({ value: '', start: 0, end: 0, direction: 'none' });
      emit(); return true;
    }
    function takeApproval() {
      sync(); validateReply();
      const approval = reply ? { card_id: reply.card_id, sha256: reply.sha256 } : null;
      if (approval) sentBindings.set(approval, epoch);
      finishReply(); emit(); return approval;
    }
    function replyResult(binding, packet, error) {
      sync();
      if (!binding || sentBindings.get(binding) !== epoch) return false;
      const current = currentCard(binding.card_id);
      const card = current && current.sha256 === binding.sha256 ? current : null;
      if (packet && typeof packet.text === 'string' && packet.text.length) return false;
      const change = packet && packet.self_change;
      if (change) {
        refreshId++;
        if (change.durable === false) {
          if (!card) return false;
          card.status = 'applying';
          card.notice = change.line || 'The self change could not be confirmed.';
          notice = card.notice;
        } else {
          if (card) cards = cards.filter(item => item.id !== card.id);
          // A poll can close the card before this confirmed response arrives.
          // Its verified generation still belongs on this answer; a replacement
          // card with different text is independent and remains untouched.
          addChange(change);
          notice = '';
        }
        validateReply(); emit(); return true;
      }
      if (error) {
        if (!card) return false;
        refreshId++;
        notice = String(error.message || error);
        if (error.status === 409 && notice === CHANGED) card.status = 'stale';
        else if (error.status == null || error.status >= 500) {
          card.status = 'applying'; card.notice = notice;
        }
        validateReply(); emit(); return true;
      }
      return false;
    }
    function isReply() { sync(); return !!reply; }
    async function seen(generation) {
      sync();
      if (acknowledgements.has(generation)) return acknowledgements.get(generation);
      const token = epoch;
      const work = Promise.resolve().then(() => live(token) ? request('/officer/self/seen', { generation }) : null)
        .then(result => {
          if (!live(token)) return null;
          if (result && result.seen) {
            // An older GET may still carry this generation as unseen.
            refreshId++;
            const change = changes.find(item => item.generation === generation);
            if (change) change.unseen = false;
            emit();
          }
          return result;
        })
        .catch(error => {
          if (live(token)) { notice = String(error.message || error); emit(); }
          return null;
        }).finally(() => { if (token === epoch) acknowledgements.delete(generation); });
      acknowledgements.set(generation, work);
      return work;
    }
    async function mutate(action, id) {
      sync();
      const slot = action === 'undo' ? 'undo:' + id : 'card:' + id;
      if (pending.has(slot)) return pending.get(slot);
      const card = action === 'undo' ? null : currentCard(id);
      if (action !== 'undo' && (!card || (action === 'apply' ? card.status !== 'open' : !['open', 'stale'].includes(card.status)))) {
        notice = CHANGED; emit(); return null;
      }
      const token = epoch;
      // A transport failure retains this exact operation for an explicit retry.
      const identity = slot + ':' + action + ':' + (card ? card.sha256 : '');
      let op = operations.get(identity);
      if (!op) { op = newOpId(); operations.set(identity, op); }
      const body = action === 'undo' ? { generation: id, op_id: op } :
        { id, sha256: card.sha256, op_id: op, action };
      const path = action === 'undo' ? '/officer/self/undo' : '/officer/self/proposal';
      refreshId++; // A GET started before this mutation cannot resurrect its card.
      const work = Promise.resolve().then(() => live(token) ? request(path, body) : null).then(async packet => {
        if (!live(token)) return null;
        refreshId++;
        if (action === 'undo') {
          const undo = packet && packet.self_change;
          if (undo && Number.isSafeInteger(undo.generation)) {
            hiddenUndos.add(undo.generation);
            changes = changes.filter(item => item.generation !== undo.generation);
            const original = changes.find(item => item.generation === id);
            if (original && undo.durable !== false) {
              original.undone = true; original.undo_available = false;
              delete original.notice; delete original.error;
            }
            if (undo.durable === false) {
              notice = undo.line || 'The self change could not be confirmed.';
              if (original) { original.notice = notice; original.error = true; }
            }
            // The undo is acknowledged immediately and never gets a second line.
            const acknowledged = await seen(undo.generation);
            if ((!acknowledged || !acknowledged.seen) && live(token)) { emit(); return packet; }
          }
        } else if (action === 'apply' && packet && packet.self_change && packet.self_change.durable === false) {
          notice = packet.self_change.line || 'The self change could not be confirmed.';
          let current = currentCard(id);
          if (!current) { current = copy(card); cards.push(current); }
          current.status = 'applying'; current.notice = notice;
          if (reply && reply.card_id === id) finishReply();
          // Keep the operation for recovery/replay; an unconfirmed save is not
          // a closed card or a confirmed change line.
          emit(); return packet;
        } else {
          cards = cards.filter(item => item.id !== id);
          validateReply();
          if (action === 'apply' && packet && packet.self_change) addChange(packet.self_change);
        }
        if (!live(token)) return null;
        operations.delete(identity);
        if (!(action === 'undo' && packet && packet.self_change && packet.self_change.durable === false)) notice = '';
        emit(); return packet;
      }).catch(error => {
        if (live(token)) {
          refreshId++; // Also discard GETs begun during a failed mutation.
          notice = String(error.message || error);
          if (action === 'undo') {
            const original = changes.find(item => item.generation === id);
            if (original) { original.notice = notice; original.error = true; }
          } else if (action === 'apply' && error.status !== 409 && card) {
            // A lost response may follow a committed checkpoint. Only a fresh
            // authoritative GET may reopen this card; neither button is safe.
            const current = currentCard(id);
            if (current && current.sha256 === card.sha256) {
              current.status = 'applying'; current.notice = notice;
            }
            if (reply && reply.card_id === id) finishReply();
          }
          if (error.status === 409) {
            operations.delete(identity);
            if (reply && reply.card_id === id) finishReply();
            if (action === 'apply' && notice === CHANGED && card) card.status = 'stale';
          }
          emit();
        }
        return null;
      }).finally(() => {
        if (token === epoch) { pending.delete(slot); emit(); }
      });
      pending.set(slot, work); emit(); return work;
    }
    return {
      snapshot: () => { sync(); return snapshot(); }, refresh, accept, beginReply, endReply,
      takeApproval, replyResult, isReply, clear: reset,
      apply: id => mutate('apply', id), dismiss: id => mutate('dismiss', id),
      undo: generation => mutate('undo', generation), seen
    };
  }
  return { create, CHANGED };
}));
