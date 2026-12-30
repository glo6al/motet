"""Pure put-back order against two real SQLite fixture files."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from duplum.fold_back import FoldBackFrontierRefused, FoldBackRefused, RequestRow, request_order


def load(path, rows):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE requests (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
        db.executemany('INSERT INTO requests (rowid,id,data) VALUES (?,?,?)',
                       ((row.rowid, row.request_id, row.data) for row in rows))
        return tuple(RequestRow(*row) for row in db.execute('SELECT rowid,id,data FROM requests ORDER BY rowid'))


def timed(rowid, ident, created):
    return RequestRow(rowid, ident, '{"created":' + str(created) + ',"question":"Fictional ✓"}')


class RequestOrderTests(unittest.TestCase):
    def test_real_rows_keep_exact_bytes_and_original_side_order(self):
        h = (RequestRow(8, 'h-leading', b'\xff'), timed(11, 'h-tied', 1),
             RequestRow(14, 'h-attached', ' { "created": true } '), timed(21, 'h-last', 3))
        d = (RequestRow(2, 'd-leading', '{}'), timed(4, 'd-tied', 1),
             timed(7, 'd-next', 2), timed(8, 'd-last', 3))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            host, bridge = load(root / 'h.sqlite3', h), load(root / 'd.sqlite3', d)
            order = request_order(host, bridge, owner_changes_frontier=0, frontier_verified=True,
                                  latest_owner_writes={})

        self.assertEqual([item.original.request_id for item in order.rows],
                         ['h-leading', 'd-leading', 'h-tied', 'h-attached', 'd-tied',
                          'd-next', 'h-last', 'd-last'])
        self.assertEqual(tuple(item.original for item in order.rows if item.source == 'main'), host)
        self.assertEqual(tuple(item.original for item in order.rows if item.source == 'duplum'), bridge)
        self.assertEqual([item.rowid for item in order.rows], list(range(1, 9)))
        self.assertEqual(order.tied_groups, 2)

    def test_comparable_heads_merge_and_preserve_ties_within_one_side(self):
        h = (timed(7, 'h-first', 1), timed(8, 'h-same', 1), timed(9, 'h-end', 4))
        d = (timed(2, 'd-first', 2), timed(3, 'd-next', 3))
        order = request_order(h, d, owner_changes_frontier=0, frontier_verified=True,
                              latest_owner_writes={})
        self.assertEqual([item.original.request_id for item in order.rows],
                         ['h-first', 'h-same', 'd-first', 'd-next', 'h-end'])
        self.assertEqual(order.tied_groups, 1)

    def test_owner_writes_in_the_same_clock_tick_follow_latest_sequence(self):
        h = (timed(3, 'h', 10),)
        d = (timed(1, 'first', 10), timed(2, 'second', 10),
             RequestRow(3, 'damaged', ' {} '), timed(4, 'different', 11),
             timed(5, 'never_written_again', 10))
        order = request_order(h, d, owner_changes_frontier=12, frontier_verified=True,
                              latest_owner_writes={'first': 14, 'second': 13, 'different': 1})
        self.assertEqual([item.original.request_id for item in order.rows],
                         ['h', 'never_written_again', 'second', 'damaged', 'different', 'first'])
        self.assertEqual({item.original.request_id: item.original.data for item in order.rows},
                         {row.request_id: row.data for row in h + d})
        self.assertEqual(order.tied_groups, 1)

    def test_write_at_frontier_keeps_old_order_and_only_later_writes_move(self):
        d = tuple(timed(rowid, ident, 10) for rowid, ident in
                  enumerate(('at', 'later', 'earlier', 'latest'), 1))
        order = request_order((), d, owner_changes_frontier=12, frontier_verified=True,
                              latest_owner_writes={'at': 12, 'earlier': 9, 'later': 14, 'latest': 18})
        self.assertEqual([item.original.request_id for item in order.rows],
                         ['at', 'earlier', 'later', 'latest'])
        self.assertEqual(order.tied_groups, 1)

    def test_missing_unverified_or_malformed_frontier_refuses_before_ordering(self):
        for options in ({}, {'owner_changes_frontier': 0}, {'owner_changes_frontier': 0, 'frontier_verified': 1},
                        *({'owner_changes_frontier': frontier, 'frontier_verified': True}
                          for frontier in (None, True, -1, '0', 3.0, 1 << 63))):
            with self.subTest(options=options), self.assertRaises(FoldBackFrontierRefused):
                request_order((), (), latest_owner_writes={}, **options)

    def test_omitted_or_none_owner_writes_refuses_but_empty_mapping_orders_ties(self):
        d = (timed(4, 'first', 10), timed(5, 'second', 10))
        frontier = dict(owner_changes_frontier=12, frontier_verified=True)
        for options in ({}, {'latest_owner_writes': None}):
            with self.subTest(options=options), self.assertRaisesRegex(FoldBackFrontierRefused, 'sequences'):
                request_order((), d, **frontier, **options)
        order = request_order((), d, latest_owner_writes={}, **frontier)
        self.assertEqual(tuple(row.original for row in order.rows), d)
        self.assertEqual(order.tied_groups, 1)

    def test_malformed_change_sequence_refuses(self):
        for seq in (None, True, 0, -1, '14', 14.0, 1 << 63):
            with self.subTest(seq=seq), self.assertRaises(FoldBackFrontierRefused):
                request_order((), (), owner_changes_frontier=12, frontier_verified=True,
                              latest_owner_writes={'fictional-id': seq})

    def test_clock_reversals_do_not_reorder_a_side(self):
        h = (timed(1, 'h-written-first', 3), timed(2, 'h-written-second', 1))
        d = (timed(1, 'd-only', 2),)
        order = request_order(h, d, owner_changes_frontier=0, frontier_verified=True,
                              latest_owner_writes={})
        self.assertEqual([item.original for item in order.rows], [*d, *h])

    def test_repeated_id_or_reversed_input_refuses(self):
        first, second = timed(1, 'a', 1), timed(2, 'b', 2)
        with self.assertRaises(FoldBackRefused):
            request_order((first,), (first,), owner_changes_frontier=0, frontier_verified=True,
                          latest_owner_writes={})
        with self.assertRaises(FoldBackRefused):
            request_order((second, first), (), owner_changes_frontier=0, frontier_verified=True,
                          latest_owner_writes={})
