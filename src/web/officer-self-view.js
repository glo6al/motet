/* Detached, text-only views for checked self proposals. No network or drafts. */
(function (scope) {
  'use strict';
  const CHANGED = 'That suggestion has changed; look at it again.';
  const UNCONFIRMED = "The change's outcome isn't confirmed yet; Motet will settle it before the next answer.";
  const SAVED = "Saved, but the disk didn't confirm it. Restart Motet; check shows which version is in use.";
  const DIFF_CELLS = 65536;
  const DIFF_ROWS = 512;
  const text = value => typeof value === 'string' ? value : '';
  const make = (doc, tag, name, value) => {
    const node = doc.createElement(tag);
    node.className = name;
    if (value !== undefined) node.textContent = value;
    return node;
  };

  function diffLines(before, after) {
    after = text(after);
    if (typeof before !== 'string' || before === after) return [{kind: 'context', text: after}];
    const old = before.split('\n'), next = after.split('\n');
    let start = 0, end = 0;
    while (start < old.length && start < next.length && old[start] === next[start]) start++;
    while (end < old.length - start && end < next.length - start
           && old[old.length - 1 - end] === next[next.length - 1 - end]) end++;
    const a = old.slice(start, old.length - end), b = next.slice(start, next.length - end);
    const rows = [];
    if (start && old[start - 1] !== '') rows.push({kind: 'context', text: old[start - 1]});
    if (a.length + b.length > DIFF_ROWS || (a.length + 1) * (b.length + 1) > DIFF_CELLS) {
      // A complete replacement remains truthful and bounds DOM nodes and LCS
      // memory. The changed blocks are never abbreviated or interpreted as HTML.
      if (a.length) rows.push({kind: 'remove', text: a.join('\n')});
      if (b.length) rows.push({kind: 'add', text: b.join('\n')});
    } else {
      const lengths = Array.from({length: a.length + 1}, () => new Uint32Array(b.length + 1));
      for (let i = a.length - 1; i >= 0; i--) {
        for (let j = b.length - 1; j >= 0; j--) {
          lengths[i][j] = a[i] === b[j] ? 1 + lengths[i + 1][j + 1]
            : Math.max(lengths[i + 1][j], lengths[i][j + 1]);
        }
      }
      let i = 0, j = 0;
      while (i < a.length || j < b.length) {
        if (i < a.length && j < b.length && a[i] === b[j]) {
          rows.push({kind: 'context', text: a[i++]}); j++;
        } else if (i < a.length && (j === b.length || lengths[i + 1][j] >= lengths[i][j + 1])) {
          rows.push({kind: 'remove', text: a[i++]});
        } else rows.push({kind: 'add', text: b[j++]});
      }
    }
    if (end && old[old.length - end] !== '') rows.push({kind: 'context', text: old[old.length - end]});
    return rows;
  }

  function firstChanged(row) {
    const lines = diffLines(row.base_text, row.text);
    const first = lines.find(line => line.kind !== 'context') || lines[0];
    return first.text.split('\n')[0];
  }

  function button(doc, label, name, callback, item, disabled) {
    const node = make(doc, 'button', name, label);
    node.type = 'button';
    node.disabled = !!disabled || typeof callback !== 'function';
    if (typeof callback === 'function') node.addEventListener('click', event => {
      if (!node.disabled) callback(item, event);
    });
    return node;
  }

  function card(doc, row, handlers) {
    row = row || {}; handlers = handlers || {};
    const root = make(doc, 'div', 'motet-self-card');
    root.setAttribute('role', 'group');
    root.setAttribute('aria-label', text(row.file));
    root.appendChild(make(doc, 'div', 'motet-self-file', text(row.file)));
    const conflicts = Array.isArray(row.conflicts) ? row.conflicts : [];
    const leads = conflicts.map(clash => "Clashes with " + text(clash.file) + ": '" + text(clash.quote) + "'");
    for (const lead of leads) root.appendChild(make(doc, 'div', 'motet-self-clash', lead));
    const diff = make(doc, 'div', 'motet-self-diff');
    for (const line of diffLines(row.base_text, row.text)) {
      const node = make(doc, 'div', 'motet-self-diff-line motet-self-' + line.kind, line.text);
      diff.appendChild(node);
    }
    root.appendChild(diff);
    let reason = text(row.reason);
    const lead = leads.join('\n') + '\n';
    if (leads.length && reason.startsWith(lead)) reason = reason.slice(lead.length);
    root.appendChild(make(doc, 'div', 'motet-self-reason', reason));
    const state = row.status || 'open';
    const stale = state === 'stale' || row.outdated === true || row.base_available === false
      || typeof row.base_text !== 'string';
    const pending = state === 'applying' || state === 'unconfirmed' || row.uncertain === true;
    if (pending) {
      root.setAttribute('aria-busy', 'true');
      root.appendChild(make(doc, 'div', 'motet-self-notice', UNCONFIRMED));
    } else if (stale || state !== 'open') {
      root.appendChild(make(doc, 'div', 'motet-self-notice', CHANGED));
      const controls = make(doc, 'div', 'motet-self-actions');
      controls.appendChild(button(doc, 'Dismiss', 'motet-self-dismiss', handlers.dismiss, row, row.busy));
      root.appendChild(controls);
    } else {
      const controls = make(doc, 'div', 'motet-self-actions');
      controls.appendChild(button(doc, 'Apply', 'motet-self-apply', handlers.apply, row, row.busy));
      controls.appendChild(button(doc, 'Dismiss', 'motet-self-dismiss', handlers.dismiss, row, row.busy));
      controls.appendChild(button(doc, 'Reply', 'motet-self-reply-action', handlers.reply, row, row.busy));
      root.appendChild(controls);
      if (row.notice || row.error) root.appendChild(make(doc, 'div', 'motet-self-notice', text(row.notice || row.error)));
    }
    return root;
  }

  function change(doc, metadata, handlers) {
    metadata = metadata || {}; handlers = handlers || {};
    const root = make(doc, 'div', 'k motet-self-change');
    root.dataset.workspaceGlobalNotice = String(metadata.global_notice === true);
    const files = Array.isArray(metadata.files) ? metadata.files : Object.keys(metadata.files || {});
    if (metadata.durable === false) {
      root.appendChild(make(doc, 'span', 'motet-self-change-text', SAVED));
    } else {
      root.appendChild(make(doc, 'span', 'motet-self-change-text',
        'Changed: ' + files.join(', ') + ' (not in your copy yet).'));
      if (metadata.undone === true) root.appendChild(make(doc, 'span', 'motet-self-undone', ' Undone'));
      else if (metadata.undo_available === true) {
        root.appendChild(doc.createTextNode(' '));
        root.appendChild(button(doc, 'Undo', 'motet-self-undo', handlers.undo, metadata, metadata.busy));
      }
    }
    if (metadata.notice || metadata.refusal) {
      root.appendChild(make(doc, 'div', 'motet-self-change-refusal', text(metadata.notice || metadata.refusal)));
    }
    return root;
  }

  function reply(doc, row, onCancel) {
    row = row || {};
    const root = make(doc, 'div', 'motet-self-reply');
    const chip = make(doc, 'span', 'motet-self-reply-chip');
    chip.appendChild(make(doc, 'b', 'motet-self-reply-file', text(row.file)));
    chip.appendChild(make(doc, 'span', 'motet-self-reply-first', firstChanged(row)));
    const cancel = button(doc, '', 'motet-self-reply-cancel', onCancel, row, false);
    cancel.setAttribute('aria-label', 'Cancel reply');
    chip.appendChild(cancel); root.appendChild(chip);
    return root;
  }

  const api = Object.freeze({card, change, reply, diffLines, firstChanged, CHANGED, UNCONFIRMED, SAVED, DIFF_CELLS, DIFF_ROWS});
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (scope) scope.MotetSelfView = api;
})(typeof window === 'undefined' ? null : window);
