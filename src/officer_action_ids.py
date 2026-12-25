"""Exact message bindings for one saved owner decision; no import-time I/O."""
import json
import sqlite3
import uuid


def message_plan(parent, decision):
    if not isinstance(decision, dict) or decision.get('kind') != 'relay':
        return []
    entries = [decision] + decision.get('also', [])
    result = []
    for number, entry in enumerate(entries):
        identity = parent if number == 0 else str(uuid.uuid5(uuid.UUID(parent), 'motet-also:' + str(number)))
        row = {key: entry[key] for key in ('agent', 'question')}
        row.update(request_id=identity, name=entry.get('name', ''))
        if entry.get('directory_revision') is not None:
            row['directory_revision'] = entry['directory_revision']
        if number:
            row.update(parent_request_id=parent, chain_step=number)
        result.append(row)
    return result


def parent_for_row(db, row):
    if not isinstance(row, dict) or row.get('origin') == 'peer' or row.get('author') not in (None, 'unknown', 'motet'):
        return None
    try:
        if db.execute('SELECT 1 FROM asks WHERE id=?', (row.get('request_id'),)).fetchone():
            return row['request_id']
    except sqlite3.Error:
        return None  # An optional parent lookup must not drop a plain outcome.
    for parent, raw in db.execute('SELECT id,decision FROM asks WHERE decision IS NOT NULL'):
        try:
            decision = json.loads(raw)
            for item in message_plan(parent, decision):
                if all(row.get(key) == item[key] for key in ('request_id', 'agent', 'question')):
                    return parent
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    return None
