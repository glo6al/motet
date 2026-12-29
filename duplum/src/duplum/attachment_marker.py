"""SQL classification of attachment payloads shared by both record files."""
import sqlite3


CLEAR, MARKER, UNCERTAIN = 0, 1, 2


def sqlite_payload_state(column):
    """SQL for a trusted, static column, suitable for persistent triggers."""
    # SQLite's JSON parser does not certify UTF-8. For a clear result, both the
    # byte/text length and the family of exact allowed ASCII bytes must agree.
    # Enumerate keys and compare bytes. JSON path lookup can truncate a key
    # at an escaped NUL, which would mistake a different key for the marker.
    return (f'(CASE WHEN typeof({column}) <> \'text\' THEN {UNCERTAIN} '
            f'WHEN NOT json_valid({column}) THEN {UNCERTAIN} '
            f'WHEN json_type({column}) <> \'object\' THEN {UNCERTAIN} '
            f'WHEN EXISTS (SELECT 1 FROM json_each({column}) AS root_field '
            f'WHERE CAST(root_field.key AS BLOB) = CAST(\'attachment_owner_version\' AS BLOB)) THEN {MARKER} '
            f'WHEN length(CAST({column} AS BLOB)) = length({column}) '
            f'AND {column} NOT GLOB (\'*[^ -~\' || char(9,10,13) || \']*\') THEN {CLEAR} '
            f'ELSE {UNCERTAIN} END)')


class AttachmentMarkerOperations:
    def __init__(self, db):
        self.db = db

    def classify_sample(self, raw):
        statement = f'SELECT {sqlite_payload_state("sample.body")} FROM (SELECT CAST(? AS TEXT) AS body) AS sample'
        return self.db.execute(statement, (raw,)).fetchone()


def sqlite_marker_available(db):
    operations = AttachmentMarkerOperations(db)
    fixtures = (
        (b' \t\r\n{"question":"\\ud83d\\ude00"}\r\n', CLEAR),
        (b'{"x":{"attachment_owner_version":null}}', CLEAR),
        (br'{"\u0061ttachment_owner_version":null}', MARKER),
        (br'{"attachment_owner_version\u0000":null}', CLEAR),
        (br'{"\u0061ttachment_owner_version":null,"attachment_owner_version":0}', MARKER),
        (br'{"attachment_owner_version":null,"\u0061ttachment_owner_version":0}', MARKER),
        (b'{"x":"\x00"}', UNCERTAIN),
        (b'{"x":"\x7f"}', UNCERTAIN),
        (b'{"x":"\xff"}', UNCERTAIN),
        ('{"x":"é"}'.encode('utf-8'), UNCERTAIN),
        (b'[{"attachment_owner_version":1}]', UNCERTAIN),
    )
    try:
        return all(operations.classify_sample(raw) == (state,) for raw, state in fixtures)
    except sqlite3.OperationalError:
        return False
