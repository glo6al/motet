/* In-memory owner self-change controller. The page owns transport and rendering. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.OfficerSelfClient = factory();
}(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';
  const CHANGED = 'That suggestion has changed; look at it again.';
  const UNCONFIRMED = 'The self change could not be confirmed.';
  const refusal = error => error && Number.isInteger(error.status) && error.status >= 400 && error.status < 600
    && typeof error.message === 'string' && error.message ? error.message : UNCONFIRMED;
  const copy = value => value == null ? value : JSON.parse(JSON.stringify(value));
  function create(options) {
    const readDraft = options.readDraft;
    const writeDraft = options.writeDraft;
    const notify = options.onChange || function () {};
    const onConfirmedApply = typeof options.onConfirmedApply === 'function' ? options.onConfirmedApply : null;
    const context = options.context || (() => '');
    const owner = options.owner || (() => '');
    const request = options.request;
    const newOpId = options.newOpId || (() => globalThis.crypto.randomUUID());
    let key = owner(), scope = context(), epoch = 0, ownerEpoch = 0, refreshId = 0;
    let cards = [], changes = [], reply = null, ordinary = null, notice = '', pageNotice = '', writable = false;
    const pending = new Map(), pendingActions = new Map(), operations = new Map(), acknowledgements = new Map();
    const hiddenUndos = new Set(), statusOnlyChanges = new Set(), refusedUndos = new Set();
    const sentBindings = new WeakMap(), confirmedOperations = new Set();
    function snapshot() {
      return copy({ cards, changes, reply, notice: pageNotice || notice, writable, pending: Array.from(pending.keys()) });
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
      ownerEpoch++;
      refreshId++;
      finishReply();
      cards = []; changes = []; notice = ''; pageNotice = ''; writable = false;
      pending.clear(); pendingActions.clear(); operations.clear(); acknowledgements.clear(); hiddenUndos.clear();
      statusOnlyChanges.clear(); refusedUndos.clear(); confirmedOperations.clear();
      key = owner(); scope = context();
      emit();
    }
    function sync() {
      if (key !== owner()) { reset(); return; }
      if (scope === context()) return;
      // These records belong to the owner, not to the current composer lane.
      // Only the ephemeral Reply proof and old async work depend on its context.
      epoch++; refreshId++; scope = context(); finishReply();
      for (const item of pendingActions.values()) {
        if (item.action !== 'apply') continue;
        const card = currentCard(item.id);
        if (card && card.sha256 === item.sha256 && ['open', 'applying'].includes(card.status)) card.status = 'applying';
      }
      pending.clear(); pendingActions.clear(); acknowledgements.clear();
      emit();
    }
    function live(token) { sync(); return token === epoch; }
    // A poll owns only its server notice. Reply invalidation belongs to the
    // page and remains readable until the owner next acts.
    function ownerAction() {
      sync();
      if (!pageNotice) return;
      pageNotice = '';
      emit();
    }
    function endReply(reason) {
      sync();
      const active = !!reply;
      finishReply();
      if (['cancel', 'suggestion', 'control'].includes(reason)) ownerAction();
      if (reason === 'stale' && active) pageNotice = CHANGED;
      emit();
    }
    function currentCard(id) { return cards.find(card => card.id === id); }
    function validateReply() {
      if (!reply) return;
      const card = currentCard(reply.card_id);
      if (!card || card.status !== 'open' || card.sha256 !== reply.sha256) {
        finishReply(); pageNotice = CHANGED;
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
      if (!unseen) statusOnlyChanges.delete(change.generation);
      const existing = changes.find(item => item.generation === change.generation);
      if (existing) {
        Object.assign(existing, copy(change));
        if (unseen) existing.unseen = true;
        if (existing.undone || refusedUndos.has(change.generation)) existing.undo_available = false;
      } else {
        changes.push(Object.assign(copy(change), { unseen: !!unseen }));
        if (unseen) statusOnlyChanges.add(change.generation);
      }
      changes.sort((a, b) => a.generation - b.generation);
    }
    function accept(packet) {
      sync();
      if (!packet || typeof packet !== 'object') return snapshot();
      const value = packet.self && typeof packet.self === 'object' ? packet.self : packet;
      if (Array.isArray(value.cards)) cards = copy(value.cards);
      if (Array.isArray(value.unseen)) {
        // Undo outcomes are never lines of their own, but still need their seen
        // acknowledgement. Of the remaining status rows, show only the newest.
        const rows = value.unseen.filter(change => change && Number.isSafeInteger(change.generation));
        for (const change of rows) if (change.kind === 'undo') addChange(change, true);
        const newest = rows.filter(change => change.kind !== 'undo')
          .reduce((latest, change) => !latest || change.generation > latest.generation ? change : latest, null);
        changes = changes.filter(change => {
          const remove = statusOnlyChanges.has(change.generation) && change.unseen && !change.undone
            && change.generation !== (newest && newest.generation);
          if (remove) statusOnlyChanges.delete(change.generation);
          return !remove;
        });
        if (newest) addChange(newest, true);
      }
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
    function confirmedApply(change, requestId, ownerToken, context) {
      sync();
      if (!onConfirmedApply || ownerToken !== ownerEpoch || typeof requestId !== 'string' || !requestId
          || !change || change.durable !== true || change.kind !== 'apply'
          || !Number.isSafeInteger(change.generation) || change.generation <= 0
          || change.request_id !== requestId || confirmedOperations.has(requestId)) return;
      confirmedOperations.add(requestId);
      // This owner-level publication survives passive context retirement. The
      // observer cannot mutate the response or turn a confirmed save into error.
      try { onConfirmedApply(copy(change), copy(context)); } catch (_) {}
    }
    async function refresh() {
      sync();
      const token = epoch, serial = ++refreshId;
      try {
        const packet = await request('/officer/self');
        if (!live(token) || serial !== refreshId) return null;
        return accept(packet);
      } catch (_) {
        // Polling is background work. Keep the last confirmed view and retry
        // through the next poll, without inventing a visible transport notice.
        sync(); return null;
      }
    }
    async function history(requestIds) {
      sync();
      const ids = [], unique = new Set();
      for (const id of Array.isArray(requestIds) ? requestIds : []) {
        if (typeof id !== 'string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(id) || unique.has(id)) continue;
        unique.add(id); ids.push(id);
        if (ids.length === 40) break;
      }
      if (!ids.length) return [];
      // Restored records belong to the owner, not to the current composer.
      // A reset fences even an owner key that changes away and back again.
      const token = ownerEpoch, requestedOwner = key;
      try {
        const packet = await request('/officer/self/history', { request_ids: ids });
        sync();
        if (token !== ownerEpoch || requestedOwner !== key) return null;
        // Placement and ingestion are the page's job. Reading never acknowledges
        // a change or grants authority from any other metadata in the response.
        return packet && Array.isArray(packet.entries) ? copy(packet.entries) : null;
      } catch (_) {
        sync(); return null;
      }
    }
    function beginReply(id) {
      sync(); ownerAction();
      const card = currentCard(id);
      if (!card || card.status !== 'open') { pageNotice = CHANGED; emit(); return false; }
      if (!reply) ordinary = copy(readDraft());
      reply = { card_id: card.id, sha256: card.sha256, file: card.file };
      notice = '';
      writeDraft({ value: '', start: 0, end: 0, direction: 'none' });
      emit(); return true;
    }
    function takeApproval() {
      sync(); ownerAction(); validateReply();
      const approval = reply ? { card_id: reply.card_id, sha256: reply.sha256 } : null;
      if (approval) sentBindings.set(approval, { epoch, ownerEpoch });
      finishReply(); emit(); return approval;
    }
    function replyResult(binding, packet, error, publication) {
      sync();
      const submitted = binding && sentBindings.get(binding);
      if (!submitted || submitted.ownerEpoch !== ownerEpoch) return false;
      if (!error && !(packet && typeof packet.text === 'string' && packet.text.length) && publication) {
        confirmedApply(packet && packet.self_change, publication.request_id, submitted.ownerEpoch,
          { source: 'reply', placement: publication.placement });
      }
      if (!live(submitted.epoch)) return false;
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
        notice = refusal(error);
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
      // The page calls this only after rendering the line. Its local history
      // survives even if the acknowledgement is lost or its context is retired.
      statusOnlyChanges.delete(generation);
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
            statusOnlyChanges.delete(generation);
            emit();
          }
          return result;
        })
        .catch(() => { sync(); return null; }) // A failed background acknowledgement retries silently.
        .finally(() => { if (acknowledgements.get(generation) === work) acknowledgements.delete(generation); });
      acknowledgements.set(generation, work);
      return work;
    }
    async function mutate(action, id) {
      sync(); ownerAction();
      const slot = action === 'undo' ? 'undo:' + id : 'card:' + id;
      if (pending.has(slot)) return pending.get(slot);
      const card = action === 'undo' ? null : currentCard(id);
      if (action !== 'undo' && (!card || (action === 'apply' ? card.status !== 'open' : !['open', 'stale'].includes(card.status)))) {
        pageNotice = CHANGED; emit(); return null;
      }
      const token = epoch, ownerToken = ownerEpoch;
      // A transport failure retains this exact operation for an explicit retry.
      const identity = slot + ':' + action + ':' + (card ? card.sha256 : '');
      let op = operations.get(identity);
      if (!op) { op = newOpId(); operations.set(identity, op); }
      const body = action === 'undo' ? { generation: id, op_id: op } :
        { id, sha256: card.sha256, op_id: op, action };
      const path = action === 'undo' ? '/officer/self/undo' : '/officer/self/proposal';
      refreshId++; // A GET started before this mutation cannot resurrect its card.
      const work = Promise.resolve().then(() => live(token) ? request(path, body) : null).then(async packet => {
        if (action === 'apply') confirmedApply(packet && packet.self_change, op, ownerToken, { source: 'button', op_id: op });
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
              statusOnlyChanges.delete(id);
              delete original.notice; delete original.error;
            }
            if (undo.durable === false) {
              notice = undo.line || 'The self change could not be confirmed.';
              if (original) { original.notice = notice; original.error = true; statusOnlyChanges.delete(id); }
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
          notice = refusal(error);
          if (action === 'undo') {
            const original = changes.find(item => item.generation === id);
            if (original) {
              original.notice = notice; original.error = true; statusOnlyChanges.delete(id);
              if (error.status === 409) { original.undo_available = false; refusedUndos.add(id); }
            }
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
        if (pending.get(slot) === work) { pending.delete(slot); pendingActions.delete(slot); emit(); }
      });
      pending.set(slot, work); pendingActions.set(slot, { action, id, sha256: card && card.sha256 }); emit(); return work;
    }
    return {
      snapshot: () => { sync(); return snapshot(); }, refresh, history, accept, beginReply, endReply,
      takeApproval, replyResult, isReply, ownerAction, clear: reset,
      apply: id => mutate('apply', id), dismiss: id => mutate('dismiss', id),
      undo: generation => mutate('undo', generation), seen
    };
  }
  return { create, CHANGED };
}));
