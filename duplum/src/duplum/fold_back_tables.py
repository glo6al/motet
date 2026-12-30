"""Pure table and row plan for the dormant put-back."""
from collections import Counter
from dataclasses import dataclass
from typing import Optional

from duplum import storage
from duplum.fold_back import FoldBackRefused
from duplum.namespace import FOREIGN_TABLE


_BINDINGS = frozenset(('owner_admissions', 'owner_refusals', 'owner_record_identity',
                       'owner_historical_bindings'))
_RETURNED_TABLES = frozenset(name for name, rule in storage.TABLE_MAP.items()
                             if rule.transfer in ('whole', 'historical_import'))
RETURNED_ROW_TABLES = _RETURNED_TABLES - _BINDINGS


@dataclass(frozen=True)
class ReturnedTable:
    name: str
    replace_tombstone: bool
    declaration: str
    indexes: tuple
    rows: tuple


@dataclass(frozen=True)
class TableBackPlan:
    tables: tuple
    owner_changes_sequence: Optional[int]
    omitted_reservations: tuple


def _return_reservations(rows, verified_classes, omission_reasons):
    if ('attachment' in omission_reasons or verified_classes.intersection(omission_reasons)
            or any(not isinstance(reason, str) or not reason.strip() for reason in omission_reasons.values())):
        raise FoldBackRefused('The reservation return decisions are inconsistent.')
    kept, omitted = [], Counter()
    for row in rows:
        if len(row) != 3 or not isinstance(row[2], str):
            raise FoldBackRefused('A reservation row is unreadable.')
        category = row[2]
        if category == 'attachment' or category in verified_classes:
            kept.append(row)
        elif category in omission_reasons:
            omitted[category] += 1
        else:
            raise FoldBackRefused('A reservation class has no verified return decision.')
    return tuple(kept), tuple((category, count, omission_reasons[category])
                             for category, count in sorted(omitted.items()))


def _selected_sequence(sequence_rows):
    rows = tuple(map(tuple, sequence_rows))
    if not rows:
        return None
    if len(rows) != 1 or len(rows[0]) != 1 or type(rows[0][0]) is not int or rows[0][0] < 0:
        raise FoldBackRefused('The owner changes sequence is unreadable.')
    return rows[0][0]


def table_back_plan(schema_rows, rows_by_table, sequence_rows, *,
                    verified_reservation_classes=(), omitted_reservation_reasons=None):
    """Plan from a checked D snapshot, using its unchanged stored declarations.

    Supply schema rows as (kind, name, table, sql), data rows with rowid first,
    and sequence rows selected only for owner_changes. The archive owns binding
    rows. The writer must recreate their empty tables along with the data tables.
    Reservation decisions beyond attachment require verified parity or an explicit
    omission reason. Omission counts contain no identifiers.
    """
    if rows_by_table.keys() != RETURNED_ROW_TABLES:
        raise FoldBackRefused('The returning table images are incomplete.')

    declarations = {}
    indexes = {name: {} for name in _RETURNED_TABLES}
    for kind, name, table, sql in schema_rows:
        if kind == 'table' and name in _RETURNED_TABLES:
            declarations[name] = sql
        if kind == 'index' and table in indexes and sql is not None:
            indexes[table][name] = sql
    if declarations.keys() != _RETURNED_TABLES or any(not sql for sql in declarations.values()):
        raise FoldBackRefused('The returning table declarations are incomplete.')
    expected_indexes = {name: set() for name in _RETURNED_TABLES}
    for name, rule in storage.INDEX_MAP.items():
        if rule.table in expected_indexes and rule.creation == 'explicit':
            expected_indexes[rule.table].add(name)
    if any(indexes[table].keys() != names for table, names in expected_indexes.items()):
        raise FoldBackRefused('The returning index declarations are incomplete.')

    foreign_rows, omitted = _return_reservations(
        tuple(map(tuple, rows_by_table[FOREIGN_TABLE])), frozenset(verified_reservation_classes),
        {} if omitted_reservation_reasons is None else omitted_reservation_reasons)
    tables = []
    for name in sorted(_RETURNED_TABLES):
        rows = foreign_rows if name == FOREIGN_TABLE else tuple(map(tuple, rows_by_table.get(name, ())))
        tables.append(ReturnedTable(name, name in storage.TOMBSTONES, declarations[name],
                                    tuple(sorted(indexes[name].items())), rows))
    return TableBackPlan(tuple(tables), _selected_sequence(sequence_rows), omitted)
