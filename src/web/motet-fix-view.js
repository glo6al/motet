/* Detached, text-only views for owner-authorized fix reports. No transport. */
(function (scope) {
  'use strict';
  const STOP_REASONS = Object.freeze([
    'Stopped after two reviews.', "The fix didn't pass the privacy check.",
    "The fix can't be shown to the reviewer.", "The fix chat couldn't fix it.",
    'You stopped the fix chat.', "Dev or Motet's repository changed.",
    "The fix's folder is gone.", 'The repository refused the change.'
  ]);
  const ID = /^[0-9a-f]{8}$/;
  const COMMIT = /^[0-9a-f]{40}$/;
  const FOLDER = /^[0-9a-f]{64}$/;
  const NATIVE = /^c:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
  const text = value => typeof value === 'string' ? value : '';
  function make(doc, tag, name, value) {
    const node = doc.createElement(tag); node.className = name;
    if (value !== undefined) node.textContent = value;
    return node;
  }
  function formatTime(value) {
    if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return '';
    const date = new Date(value * 1000);
    if (!Number.isFinite(date.getTime())) return '';
    return new Intl.DateTimeFormat('en-US', {hour: 'numeric', minute: '2-digit', hour12: true})
      .format(date).replace(/[\u00a0\u202f]/g, ' ');
  }
  function reportWhere(row) {
    const evidence = row.evidence || {};
    if (row.kind === 'F2') return text(evidence.steps);
    const occurrences = Array.isArray(evidence.occurrences) ? evidence.occurrences : [];
    const latest = occurrences[occurrences.length - 1] || {};
    const frames = Array.isArray(latest.frames) ? latest.frames : [];
    const frame = frames[frames.length - 1];
    if (!frame || !text(frame.file) || !text(frame.function)) return '';
    const place = 'In ' + frame.file.replace(/^src\//, '') + ', ' + frame.function;
    return place + (text(evidence.label) ? ' · ' + evidence.label : '');
  }
  function reportMeta(row) {
    const last = formatTime(row.last_seen), first = formatTime(row.first_seen);
    if (!last) return '';
    let value;
    if (row.kind === 'F2') {
      const area = text(row.evidence && row.evidence.area);
      value = 'You said so at ' + last + (area ? ' · ' + area : '');
    } else if (row.count === 1) value = 'Once · ' + last;
    else if (Number.isSafeInteger(row.count) && row.count > 1 && first)
      value = row.count + ' times · first ' + first + ' · last ' + last;
    else return '';
    const extra = row.other_faults_since;
    if (Number.isSafeInteger(extra) && extra > 0)
      value += ' · ' + extra + ' other fault' + (extra === 1 ? '' : 's') + ' since';
    return value;
  }
  function nativeAgent(value) { return typeof value === 'string' && NATIVE.test(value) ? value : ''; }
  function button(doc, label, name, action, callback, item, disabled) {
    const node = make(doc, 'button', name, label);
    node.type = 'button'; node.dataset.fixAction = action;
    node.disabled = !!disabled || typeof callback !== 'function';
    if (typeof callback === 'function') node.addEventListener('click', event => {
      if (!node.disabled) callback(item, event);
    });
    return node;
  }
  function card(doc, row, handlers) {
    row = row || {}; handlers = handlers || {};
    if (!['F1', 'F2'].includes(row.kind) || row.state === 'dismissed') return null;
    const fix = row.fix || {};
    // A later poll must not change the commit attached to an existing click.
    const item = Object.freeze(Object.assign({}, row, {fix: Object.freeze(Object.assign({}, fix))}));
    const actions = new Set(Array.isArray(row.actions) ? row.actions : []);
    const validId = ID.test(text(row.id));
    const root = make(doc, 'div', 'motet-self-card motet-fix-card');
    root.dataset.fixId = text(row.id); root.dataset.fixState = text(row.state);
    root.setAttribute('role', 'group');
    const exception = text(row.evidence && row.evidence.exception);
    const what = row.kind === 'F1' && exception ? 'An error in Motet: ' + exception : text(row.what);
    root.setAttribute('aria-label', what);
    root.appendChild(make(doc, 'div', 'motet-self-file', what));
    const where = reportWhere(row), meta = reportMeta(row);
    if (where) root.appendChild(make(doc, 'div', 'motet-self-reason', where));
    if (meta) root.appendChild(make(doc, 'div', 'motet-fix-meta', meta));
    if (row.busy) root.setAttribute('aria-busy', 'true');
    if (text(row.notice) && ['fix', 'dismiss', 'merge'].some(action => actions.has(action)))
      root.appendChild(make(doc, 'div', 'motet-self-notice', row.notice));
    const control = (label, name, action, disabled) => button(doc, label, name, action,
      handlers[action], item, row.busy || !validId || disabled);
    const dismiss = quiet => control('Dismiss', quiet ? 'motet-self-reply-action motet-fix-dismiss-quiet'
      : 'motet-self-dismiss', 'dismiss', false);
    const status = (label, name, chat) => {
      const line = make(doc, 'div', name);
      line.appendChild(make(doc, 'span', 'motet-fix-status', label));
      if (chat && validId && nativeAgent(fix.agent)) {
        line.appendChild(doc.createTextNode(' · '));
        line.appendChild(button(doc, 'Fix: ' + row.id, 'motet-fix-chat', 'desk',
          handlers.openDesk, item, false));
      }
      return line;
    };
    const controls = () => make(doc, 'div', 'motet-self-actions');
    if (row.state === 'open') {
      const group = controls();
      if (actions.has('fix')) group.appendChild(control('Fix it', 'motet-self-apply', 'fix', false));
      if (actions.has('dismiss')) group.appendChild(dismiss(false));
      root.appendChild(group);
    } else if (row.state === 'ready') {
      root.className += ' motet-fix-ready';
      root.appendChild(status('Ready to merge', 'motet-fix-ready-line', true));
      const group = controls();
      if (actions.has('merge')) group.appendChild(control('Merge', 'motet-self-apply motet-fix-merge', 'merge', !COMMIT.test(text(fix.S))));
      if (actions.has('dismiss')) group.appendChild(dismiss(false));
      root.appendChild(group);
    } else if (row.state === 'merged') {
      const at = formatTime(fix.merged_at);
      if (at) root.appendChild(status('Merged into dev at ' + at + ' · takes effect after a restart', 'motet-fix-merged-line', false));
      const group = controls(); if (actions.has('dismiss')) group.appendChild(dismiss(false)); root.appendChild(group);
    } else if (row.state === 'stopped' || row.state === 'message_unknown') {
      const label = row.state === 'message_unknown' ? 'Message to the fix chat not confirmed'
        : STOP_REASONS.includes(fix.reason) ? fix.reason : '';
      if (label) root.appendChild(status(label, 'motet-self-notice motet-fix-notice-line', row.state === 'message_unknown'));
      const group = controls(); if (actions.has('dismiss')) group.appendChild(dismiss(false)); root.appendChild(group);
    } else {
      const label = row.state === 'starting' ? 'Starting'
        : row.state === 'fixing' ? fix.waiting === true ? 'Waiting in the fix chat' : 'Fixing'
        : row.state === 'reviewing' && [1, 2].includes(fix.round) ? 'In review, round ' + fix.round
        : row.state === 'merging' ? 'Merging'
        : row.state === 'merge_unknown' ? 'Checking the merge' : '';
      if (label) {
        const line = make(doc, 'div', 'motet-fix-row');
        line.appendChild(status(label, 'motet-fix-status-wrap', ['fixing', 'reviewing'].includes(row.state)));
        if (row.state !== 'merging' && actions.has('dismiss')) line.appendChild(dismiss(true));
        root.appendChild(line);
      }
    }
    return root;
  }
  function folderOptions(doc, state, handlers) {
    state = state || {}; handlers = handlers || {};
    const selection = state.selection, folders = Array.isArray(state.folders) ? state.folders : [];
    const rows = folders.map(folder => ({label: text(folder.label),
      choice: {folderId: folder.id, folderRevision: folder.revision},
      checked: !!selection && selection.folderId === folder.id && selection.folderRevision === folder.revision,
      valid: FOLDER.test(text(folder.id)) && FOLDER.test(text(folder.revision))}));
    rows.push({label: 'None', choice: {folderId: null}, checked: selection == null, valid: true});
    return rows.map(row => {
      const choice = Object.freeze(Object.assign({}, row.choice));
      const node = button(doc, '', 'workspace-code-folder-option', 'folder', handlers.choose, choice, state.busy || !row.valid);
      node.setAttribute('role', 'menuitemradio'); node.setAttribute('aria-checked', String(row.checked));
      node.appendChild(make(doc, 'span', 'workspace-code-folder-label', row.label));
      if (row.checked) {
        const tick = doc.createElementNS('http://www.w3.org/2000/svg', 'svg');
        const attributes = {class: 'workspace-code-folder-tick', viewBox: '0 0 16 16', width: '16', height: '16',
          fill: 'none', stroke: 'currentColor', 'stroke-width': '1.6', 'stroke-linecap': 'round',
          'stroke-linejoin': 'round', 'aria-hidden': 'true', focusable: 'false'};
        for (const [name, value] of Object.entries(attributes)) tick.setAttribute(name, value);
        const path = doc.createElementNS('http://www.w3.org/2000/svg', 'path');
        path.setAttribute('d', 'm3.5 8.5 3 3 6-7'); tick.appendChild(path); node.appendChild(tick);
      }
      return node;
    });
  }
  const api = Object.freeze({card, folderOptions, formatTime, reportWhere, reportMeta, nativeAgent, STOP_REASONS});
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (scope) scope.MotetFixView = api;
})(typeof window === 'undefined' ? null : window);
