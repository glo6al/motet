"""Per-start backup participation and refusal details for the dormant move."""
from duplum.move_result import BackupRefused


REFUSAL_ROWS = frozenset({'I4', 'I8', 'I17', 'I17b', 'I30', 'I36', 'I37'})


class MoveBackups:
    def __init__(self, folder, make_backup, verify, render_refusal):
        self.folder = folder
        self._make_backup = make_backup
        self.verify = verify
        self._render_refusal = render_refusal
        self._detail = None

    def make_backup(self, scope):
        self._detail = None
        return self._make_backup(scope)

    def refuse(self, row, detail):
        self._detail = detail
        if row == 'I38':
            row = 'I17b'
        raise BackupRefused(row if isinstance(row, str) and row in REFUSAL_ROWS else None)

    def refusal_lines(self, row, state_dir):
        if self._detail is None:
            return []
        return self._render_refusal(row, self._detail, state_dir)
