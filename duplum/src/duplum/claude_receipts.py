"""Claude turn identifiers and correlated reply receipts."""

class ModError(Exception):
    def __init__(self, status, message, code='invalid_request'):
        self.status = status
        self.code = code
        super().__init__(message)


class ReceiptError(ModError):
    def __init__(self, status, message):
        super().__init__(status, message, 'receipt_rejected')


class EmptyReplyError(ReceiptError):
    pass


def turn_id(value):
    return (isinstance(value, str) and 1 <= len(value) <= 128
            and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value))


def reply_text(answer, request_id):
    if (not isinstance(answer, str) or len(answer) > 16000 or '\x00' in answer
            or any(0xD800 <= ord(c) <= 0xDFFF for c in answer)):
        raise ReceiptError(400, 'Invalid Claude reply.')
    lines = answer.splitlines()
    marker = 'WATCH_REPLY ' + request_id
    if [line for line in lines if 'WATCH_REPLY' in line] != [marker]:
        raise ReceiptError(409, 'Claude reply has missing or ambiguous correlation markers.')
    reply = '\n'.join(line for line in lines if line != marker).strip()
    if not reply:
        raise EmptyReplyError(409, 'Claude reply has no answer body.')
    return reply
