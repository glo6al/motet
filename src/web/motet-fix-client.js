/* Owner-scoped, in-memory self-fix controller. Transport and rendering belong to the page. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.MotetFixClient = factory();
}(typeof globalThis === 'undefined' ? this : globalThis, function () {
  'use strict';
  const ID = /^[0-9a-f]{8}$/;
  const SHA = /^[0-9a-f]{40}$/;
  const FOLDER = /^[0-9a-f]{64}$/;
  const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
  const STATES = new Set(['open', 'starting', 'fixing', 'reviewing', 'ready', 'merging',
    'merge_unknown', 'message_unknown', 'merged', 'stopped', 'dismissed']);
  const copy = value => value == null ? value : JSON.parse(JSON.stringify(value));
  const object = value => value && typeof value === 'object' && !Array.isArray(value);
  function safeError(error) {
    return error && Number.isInteger(error.status) && error.status >= 400 && error.status <= 599
      && typeof error.code === 'string' && /^[a-z][a-z0-9_]{0,63}$/.test(error.code)
      && typeof error.message === 'string' && error.message.length > 0 && error.message.length <= 500
      ? {code: error.code, message: error.message} : null;
  }
  function report(value) {
    return object(value) && typeof value.id === 'string' && ID.test(value.id)
      && STATES.has(value.state) && Array.isArray(value.actions) && object(value.fix)
      ? copy(value) : null;
  }
  function create(options) {
    const owner = options.owner || (() => '');
    const request = options.request;
    const notify = options.onChange || (() => {});
    const newOpId = options.newOpId || (() => globalThis.crypto.randomUUID());
    const readOwner = () => { const value = owner(); return typeof value === 'string' ? value : ''; };
    let key = readOwner(), epoch = 0, revision = 0, reads = 0, viewVersion = 0;
    let reports = [], codeFolder = null, folderPending = null;
    const pending = new Map(), uncertain = new Map(), operations = new Map(), versions = new Map(), notices = new Map();
    function snapshot() {
      sync();
      return copy({reports: reports.map(row => Object.assign({}, row,
        {busy: pending.has(row.id), notice: notices.get(row.id) || ''})),
      code_folder: codeFolder, pending: Array.from(pending.keys()), uncertain: Array.from(uncertain.keys()),
      folderBusy: !!folderPending});
    }
    function emit() { notify(snapshot()); }
    function reset() {
      epoch++; revision++; reads++; viewVersion++;
      key = readOwner(); reports = []; codeFolder = null; folderPending = null;
      pending.clear(); uncertain.clear(); operations.clear(); versions.clear(); notices.clear();
      emit();
    }
    function sync() { if (key !== readOwner()) reset(); }
    function live(token) { sync(); return !!key && token === epoch; }
    function row(id) { return reports.find(item => item.id === id); }
    function allowed(action, item, commit) {
      return !!item && item.actions.includes(action)
        && (action === 'fix' ? item.state === 'open' : action === 'merge'
          ? item.state === 'ready' && SHA.test(commit || '') && item.fix.S === commit
          : action === 'dismiss' && !['merging', 'dismissed'].includes(item.state));
    }
    function proof(item, task, full) {
      if (task.action === 'fix') return !!item && item.state !== 'open';
      if (task.action === 'merge') return !!item && (item.state !== 'ready' || item.fix.S !== task.commit);
      return full && !item && codeFolder && codeFolder.selection !== null;
    }
    function reconcile(full) {
      for (const [id, task] of pending) {
        if (proof(row(id), task, full)) {
          pending.delete(id); uncertain.delete(id); operations.delete(task.identity);
        }
      }
      for (const [id, task] of uncertain) {
        if (proof(row(id), task, full)) { uncertain.delete(id); operations.delete(task.identity); }
      }
    }
    function ingest(packet, target) {
      if (!object(packet) || packet.schemaVersion != null && packet.schemaVersion !== 1) return false;
      let changed = false;
      if (Array.isArray(packet.reports)) {
        const incoming = packet.reports.map(report);
        if (incoming.some(item => !item) || new Set(incoming.map(item => item.id)).size !== incoming.length) return false;
        const before = new Map(reports.map(item => [item.id, item]));
        reports = incoming.filter(item => item.state !== 'dismissed');
        for (const [id] of notices) if (!row(id) || before.get(id)?.state !== row(id).state) notices.delete(id);
        changed = true;
      }
      if (Object.prototype.hasOwnProperty.call(packet, 'code_folder')
          && (packet.code_folder === null || object(packet.code_folder))) {
        codeFolder = copy(packet.code_folder); changed = true;
      }
      if (target && Object.prototype.hasOwnProperty.call(packet, 'report')) {
        const incoming = report(packet.report);
        if (!incoming || incoming.id !== target) return false;
        reports = reports.filter(item => item.id !== target);
        if (incoming.state !== 'dismissed') reports.push(incoming);
        notices.delete(target); changed = true;
      }
      if (target && packet.dismissed === true) {
        reports = reports.filter(item => item.id !== target); notices.delete(target); changed = true;
      }
      if (!changed) return false;
      viewVersion++; reconcile(Array.isArray(packet.reports)); emit(); return true;
    }
    function accept(packet) {
      sync(); if (!key) return snapshot();
      reads++; revision++; ingest(packet); return snapshot();
    }
    async function refresh() {
      sync(); if (!key) return null;
      const token = epoch, serial = ++reads, version = revision;
      try {
        const packet = await request('/officer/fixes');
        if (!live(token) || serial !== reads || version !== revision) return null;
        return ingest(packet) ? snapshot() : null;
      } catch (_) {
        // Background work never replaces confirmed records with transport text.
        sync(); return null;
      }
    }
    function refreshLater() { void refresh(); }
    function mutate(action, id, commit) {
      sync(); if (!key || typeof id !== 'string' || !ID.test(id)) return Promise.resolve(null);
      const existing = pending.get(id);
      if (existing) return existing.work;
      if (!allowed(action, row(id), commit)) { refreshLater(); return Promise.resolve(null); }
      const identity = action + ':' + id + ':' + (commit || '');
      let operation = operations.get(identity);
      if (!operation) {
        try { operation = newOpId(); } catch (_) { return Promise.resolve(null); }
        if (typeof operation !== 'string' || !UUID.test(operation)) return Promise.resolve(null);
        operations.set(identity, operation);
      }
      const token = epoch, version = (versions.get(id) || 0) + 1;
      versions.set(id, version); revision++; reads++; notices.delete(id);
      const task = {action, commit, identity, version, work: null};
      const observed = viewVersion;
      pending.set(id, task);
      const body = {action, id, op_id: operation};
      if (action === 'merge') body.commit = commit;
      task.work = Promise.resolve().then(async () => {
        try {
          if (!live(token) || pending.get(id) !== task || !allowed(action, row(id), commit)) return null;
          const packet = await request('/officer/fixes/action', body);
          if (!live(token) || versions.get(id) !== version) return null;
          const returned = report(packet && packet.report);
          const acknowledged = object(packet) && (packet.schemaVersion == null || packet.schemaVersion === 1)
            && (action === 'dismiss' ? packet.dismissed === true : returned && returned.id === id);
          if (!acknowledged) {
            if (pending.get(id) === task) uncertain.set(id, task);
            refreshLater(); return null;
          }
          operations.delete(identity); uncertain.delete(id); revision++; reads++;
          if (pending.get(id) !== task || observed !== viewVersion) { refreshLater(); return packet; }
          if (!ingest(packet, id)) refreshLater();
          return packet;
        } catch (error) {
          if (!live(token) || versions.get(id) !== version || pending.get(id) !== task) return null;
          const failure = safeError(error);
          if (failure) notices.set(id, failure.message);
          if (failure && error.status < 500) { operations.delete(identity); uncertain.delete(id); }
          else uncertain.set(id, task);
          return null;
        } finally {
          if (live(token) && pending.get(id) === task) { pending.delete(id); emit(); }
        }
      });
      emit(); return task.work;
    }
    function chooseFolder(id, revisionId) {
      sync(); if (!key || !codeFolder) return Promise.resolve(null);
      if (folderPending) return folderPending.work;
      const none = id === null;
      if (!none && (typeof id !== 'string' || !FOLDER.test(id) || typeof revisionId !== 'string' || !FOLDER.test(revisionId)
          || !Array.isArray(codeFolder.folders) || !codeFolder.folders.some(item => item.id === id && item.revision === revisionId))) {
        refreshLater(); return Promise.resolve(null);
      }
      const token = epoch, task = {work: null}, observed = viewVersion;
      folderPending = task; revision++; reads++;
      const body = none ? {folderId: null} : {folderId: id, folderRevision: revisionId};
      task.work = Promise.resolve().then(async () => {
        if (!live(token) || folderPending !== task) return null;
        try {
          const packet = await request('/officer/fixes/folder', body);
          if (!live(token) || folderPending !== task) return null;
          revision++; reads++;
          if (viewVersion === observed) ingest(packet);
          else refreshLater();
          return packet;
        } catch (error) {
          if (live(token) && folderPending === task) {
            const failure = safeError(error);
            if (viewVersion !== observed) refreshLater();
            else if (failure && codeFolder) codeFolder.error = failure;
          }
          return null;
        } finally {
          if (live(token) && folderPending === task) { folderPending = null; emit(); }
        }
      });
      emit(); return task.work;
    }
    return Object.freeze({snapshot, reset, sync, accept, refresh,
      fix: id => mutate('fix', id), merge: (id, commit) => mutate('merge', id, commit),
      dismiss: id => mutate('dismiss', id), chooseFolder});
  }
  return Object.freeze({create});
}));
