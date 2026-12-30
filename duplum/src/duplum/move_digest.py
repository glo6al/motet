"""Digest one qualified move database without opening a writer."""
import hashlib
import struct


_BATCH_ROWS = 8
_VALUE_BYTES = 16 * 1024
_TAGS = {b'null': b'\x00', b'integer': b'\x01', b'real': b'\x02',
         b'text': b'\x03', b'blob': b'\x04'}


def _identifier(name):
    return '"' + name.replace('"', '""') + '"'


def _batches(cursor):
    while True:
        rows = cursor.fetchmany(_BATCH_ROWS)
        if not rows:
            return
        yield from rows


def _size(digest, length):
    digest.update(struct.pack('>Q', length))


def _bytes(digest, value, read_chunk):
    # Oversize values are represented by their length in the row projection.
    length = value if type(value) is int else len(value)
    _size(digest, length)
    if type(value) is not int:
        digest.update(value)
        return
    for offset in range(0, length, _VALUE_BYTES):
        size = min(_VALUE_BYTES, length - offset)
        piece, = read_chunk(offset + 1, size)
        if len(piece) != size:
            raise ValueError('A digest value changed while being read.')
        digest.update(piece)


def _select_value(column):
    kind = 'typeof(' + column + ')'
    raw = 'CAST(' + column + ' AS BLOB)'
    size = 'length(' + raw + ')'
    return (f'CAST({kind} AS BLOB), CASE WHEN {kind} IN (\'text\',\'blob\') '
            f'THEN CASE WHEN {size} > {_VALUE_BYTES} THEN {size} ELSE {raw} END ELSE {column} END')


def _rows(db, table, rowid, columns, order):
    projected = ', '.join((rowid, *map(_select_value, columns)))
    for row in _batches(db.execute(f'SELECT {projected} FROM {table} ORDER BY {order}')):
        values = iter(row[1:])
        yield row[0], zip(values, values)


def _cell_bytes(digest, db, table, rowid, ident, column, value):
    def read_chunk(start, size):
        return db.execute(f'SELECT substr(CAST({column} AS BLOB), ?, ?) '
                          f'FROM {table} WHERE {rowid}=?', (start, size, ident)).fetchone()
    _bytes(digest, value, read_chunk)


def digest_d(db_read):
    """Return (SHA-256 hex, table count, row count) from the caller's snapshot.

    Each fetch holds at most eight rows and at most 16 KiB per TEXT or BLOB
    cell in Python. Larger cells are streamed in 16 KiB slices.
    """
    encoding, = db_read.execute('PRAGMA main.encoding').fetchone()
    if encoding not in ('UTF-8', b'UTF-8'):
        raise ValueError('The digest requires UTF-8 records.')
    digest = hashlib.sha256()
    master = 'main.sqlite_master'
    schema_columns = ('type', 'name', 'tbl_name', 'sql')
    for ident, values in _rows(db_read, master, 'rowid', schema_columns, 'type, name'):
        digest.update(b'\x30')
        for column, (kind, value) in zip(schema_columns, values):
            if kind not in (b'null', b'text'):
                raise ValueError('A digest schema field must be NULL or TEXT.')
            digest.update(_TAGS[kind])
            if kind == b'text':
                _cell_bytes(digest, db_read, master, 'rowid', ident, column, value)

    tables = count = 0
    catalogue = db_read.execute("SELECT CAST(name AS BLOB) FROM main.sqlite_master WHERE type='table' ORDER BY name")
    for name, in _batches(catalogue):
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
        for ident, values in _rows(db_read, table, rowid, columns, rowid):
            count += 1
            digest.update(b'\x10\x01' + struct.pack('>q', ident))
            for column, (kind, value) in zip(columns, values):
                digest.update(_TAGS[kind])
                if kind == b'integer':
                    digest.update(struct.pack('>q', value))
                elif kind == b'real':
                    digest.update(struct.pack('>d', value))
                elif kind in (b'text', b'blob'):
                    _cell_bytes(digest, db_read, table, rowid, ident, column, value)
    return digest.hexdigest(), tables, count
