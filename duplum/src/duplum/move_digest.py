"""Digest one qualified move database without opening a writer."""
import hashlib
import struct


_TAGS = {b'null': b'\x00', b'integer': b'\x01', b'real': b'\x02',
         b'text': b'\x03', b'blob': b'\x04'}


def _identifier(name):
    return '"' + name.replace('"', '""') + '"'


def _size(digest, length):
    digest.update(struct.pack('>Q', length))


def _bytes(digest, value):
    _size(digest, len(value))
    digest.update(value)


def _select_value(column):
    kind = 'typeof(' + column + ')'
    return f"CAST({kind} AS BLOB), CASE {kind} WHEN 'text' THEN CAST({column} AS BLOB) ELSE {column} END"


def _rows(db, table, rowid, columns, order):
    projected = ', '.join((rowid, *map(_select_value, columns)))
    cursor = db.execute(f'SELECT {projected} FROM {table} ORDER BY {order}')
    return iter(cursor.fetchone, None)


def _digest_row(digest, row_id, values, *, schema=False):
    if schema:
        digest.update(b'\x30')
    else:
        digest.update(b'\x10\x01' + struct.pack('>q', row_id))
    fields = iter(values)
    for kind, value in zip(fields, fields):
        if schema and kind not in (b'null', b'text'):
            raise ValueError('A digest schema field must be NULL or TEXT.')
        digest.update(_TAGS[kind])
        if kind == b'integer':
            digest.update(struct.pack('>q', value))
        elif kind == b'real':
            digest.update(struct.pack('>d', value))
        elif kind in (b'text', b'blob'):
            _bytes(digest, value)


def digest_d(db_read):
    """Return (SHA-256 hex, table count, row count) from the caller's snapshot.

    Fetch one complete SQLite row at a time and hash its cells as returned.
    Materialized data is bounded by SQLite's row length limit, without a
    second query to load large values again.
    """
    encoding, = db_read.execute('PRAGMA main.encoding').fetchone()
    if encoding not in ('UTF-8', b'UTF-8'):
        raise ValueError('The digest requires UTF-8 records.')
    digest = hashlib.sha256()
    master = 'main.sqlite_master'
    schema_columns = ('type', 'name', 'tbl_name', 'sql')
    for ident, *values in _rows(db_read, master, 'rowid', schema_columns, 'type, name'):
        _digest_row(digest, ident, values, schema=True)
        del values

    tables = count = 0
    catalogue = db_read.execute("SELECT CAST(name AS BLOB) FROM main.sqlite_master WHERE type='table' ORDER BY name")
    for name, in iter(catalogue.fetchone, None):
        name_text = name.decode('utf-8')
        table = 'main.' + _identifier(name_text)
        columns = [field[0] for field in db_read.execute(f'SELECT * FROM {table} LIMIT 0').description]
        declared = {column.lower() for column in columns}
        rowid = next((alias for alias in ('rowid', '_rowid_', 'oid') if alias not in declared), None)
        if rowid is None:
            raise ValueError('The digest requires an accessible rowid.')
        if name_text.lower() == 'duplum_meta':
            columns = [column for column in columns if column.lower() != 'state']
        columns = tuple(map(_identifier, columns))
        tables += 1
        digest.update(b'\x20\x03')
        _size(digest, len(name))
        digest.update(name)
        _size(digest, len(columns))
        for ident, *values in _rows(db_read, table, rowid, columns, rowid):
            count += 1
            _digest_row(digest, ident, values)
            del values
    return digest.hexdigest(), tables, count
