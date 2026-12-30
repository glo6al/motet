"""Dormant plans for returning split records without changing either file."""
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
import json
import math
from typing import Union


class FoldBackRefused(ValueError):
    """The split records do not give a safe return plan."""


@dataclass(frozen=True)
class RequestRow:
    rowid: int
    request_id: str
    data: Union[str, bytes]


@dataclass(frozen=True)
class ReturnedRequest:
    source: str
    original: RequestRow
    rowid: int


@dataclass(frozen=True)
class RequestOrder:
    rows: tuple
    tied_groups: int


def _creation_time(data):
    try:
        row = json.loads(data)
        created = row.get('created') if isinstance(row, dict) else None
        if type(created) in (int, float, bool) and math.isfinite(created):
            return created
    except (ValueError, TypeError, OverflowError, RecursionError):
        pass
    return None


def _partition(rows):
    """Group rows without a usable time with the predecessor on their side."""
    leading, timed, counts = [], deque(), Counter()
    group = leading
    previous = None
    for row in rows:
        if previous is not None and row.rowid <= previous:
            raise FoldBackRefused('Requests are not in source rowid order.')
        previous = row.rowid
        created = _creation_time(row.data)
        if created is not None:
            counts[created] += 1
            if type(created) is not bool:
                group = []
                timed.append((created, group))
        group.append(row)
    return leading, timed, counts


def _bridge_ties(groups, latest_owner_writes):
    by_time = defaultdict(list)
    for created, rows in groups:
        by_time[created].append(rows)
    for created, tied in by_time.items():
        if len(tied) > 1:
            # SQLite REPLACE moved each re-saved owner row behind the older
            # rows. Attach any untimeable followers to the same predecessor.
            def last_write(rows):
                sequence = latest_owner_writes.get(rows[0].request_id)
                return sequence is not None, sequence if sequence is not None else rows[0].rowid

            tied.sort(key=last_write)
        by_time[created] = iter(tied)
    return deque((created, next(by_time[created])) for created, _ in groups)


def request_order(host_rows, bridge_rows, *, latest_owner_writes=None):
    """Assign new rowids without changing any original payload.

    A group starts at a timed row and keeps its following untimeable rows
    together. Leading untimeable rows have no predecessor and come first.
    Between comparable group heads, H wins a tie. Tied D owner rows
    re-saved since the move follow their latest owner_changes sequence.
    The caller supplies those sequences from the checked move cohort.
    Each returned row carries
    both positions so the caller can map a stored request cursor.
    """
    host_first, host, host_counts = _partition(host_rows)
    bridge_first, bridge, bridge_counts = _partition(bridge_rows)
    if latest_owner_writes:
        bridge = _bridge_ties(bridge, latest_owner_writes)
    merged, seen = [], set()

    def append(source, group):
        for original in group:
            if original.request_id in seen:
                raise FoldBackRefused('A request belongs to both parts of the records.')
            seen.add(original.request_id)
            merged.append(ReturnedRequest(source, original, len(merged) + 1))

    append('main', host_first)
    append('duplum', bridge_first)
    while host and bridge:
        if host[0][0] <= bridge[0][0]:
            append('main', host.popleft()[1])
        else:
            append('duplum', bridge.popleft()[1])
    for source, pending in (('main', host), ('duplum', bridge)):
        for _, group in pending:
            append(source, group)

    # The one-file display sorts booleans alongside numbers, even though
    # the move cannot use a boolean to position a row across the two sides.
    tied = sum(count > 1 for count in (host_counts + bridge_counts).values())
    return RequestOrder(tuple(merged), tied)
