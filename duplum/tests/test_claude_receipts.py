"""Correlated reply and turn primitives run without a host."""
import unittest
from duplum import claude_receipts as receipts


class ReceiptTests(unittest.TestCase):
    REQUEST = '11111111-2222-4333-8444-555555555555'

    def test_turn_identifiers_have_the_closed_text_bound(self):
        self.assertTrue(receipts.turn_id('fictional-turn'))
        self.assertTrue(receipts.turn_id('x' * 128))
        for value in (None, 3, '', 'x' * 129, 'turn\n', '\ud800'):
            with self.subTest(value=repr(value)):
                self.assertFalse(receipts.turn_id(value))

    def test_correlated_reply_keeps_body_and_rejects_other_markers(self):
        marker = 'WATCH_REPLY ' + self.REQUEST
        self.assertEqual(receipts.reply_text(marker + '\n Fictional answer.\nSecond line. ', self.REQUEST),
                         'Fictional answer.\nSecond line.')
        for text, status in [('Missing marker', 409), (marker + '\n' + marker, 409),
                             ('WATCH_REPLY another-id\nBody', 409), ('bad\x00', 400), ('\ud800', 400)]:
            with self.subTest(text=repr(text)), self.assertRaises(receipts.ReceiptError) as raised:
                receipts.reply_text(text, self.REQUEST)
            self.assertEqual((raised.exception.status, raised.exception.code), (status, 'receipt_rejected'))

    def test_marker_only_reply_keeps_the_specific_empty_error(self):
        with self.assertRaises(receipts.EmptyReplyError) as raised:
            receipts.reply_text('WATCH_REPLY ' + self.REQUEST + '\n \t', self.REQUEST)
        self.assertIsInstance(raised.exception, receipts.ReceiptError)
        self.assertEqual((raised.exception.status, raised.exception.code), (409, 'receipt_rejected'))


if __name__ == '__main__':
    unittest.main()
