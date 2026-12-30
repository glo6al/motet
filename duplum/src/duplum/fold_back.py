"""Dormant plans for returning split records without changing either file."""
from collections import Counter, deque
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
    ambiguous_pairs: int


def _creation_time(data):
    try:
        row = json.loads(data)
        created = row.get('created') if isinstance(row, dict) else None
        if type(created) in (int, float) and math.isfinite(created):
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
            group = []
            timed.append((created, group))
        group.append(row)
        counts[created] += 1
    return leading, timed, counts


def request_order(host_rows, bridge_rows):
    """Assign rowids while preserving source order and every original payload.

    A group starts at a timed row and keeps its following untimeable rows
    together. Leading untimeable rows have no predecessor and come first.
    Between comparable group heads, H wins a tie. Each returned row carries
    both positions so the caller can map a stored request cursor.
    """
    host_first, host, host_counts = _partition(host_rows)
    bridge_first, bridge, bridge_counts = _partition(bridge_rows)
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

    host_untimed = host_counts.pop(None, 0)
    bridge_untimed = bridge_counts.pop(None, 0)
    ambiguous = (host_untimed * (sum(bridge_counts.values()) + bridge_untimed)
                 + bridge_untimed * sum(host_counts.values())
                 + sum(count * bridge_counts[time] for time, count in host_counts.items()))
    return RequestOrder(tuple(merged), ambiguous)
