"""Bounded native metadata statements on each caller's already-open connection."""


_THREAD_FIELD_SQL = {
    'id': 'id',
    'rollout_path': 'rollout_path',
    'cwd': 'cwd',
    'archived': 'archived',
    'source': 'source',
    'agent_path': 'agent_path',
    'thread_source': 'thread_source',
    'originator': 'originator',
    'attached_thread_parent_id': 'attached_thread_parent_id',
}


class NativeOperations:
    __slots__ = ('db',)

    def __init__(self, db):
        self.db = db

    def query_only(self):
        return self.db.execute('PRAGMA query_only=ON')

    def summary(self, ident, messaging):
        extra = ', substr(project_id,1,201), nesting_depth, substr(last_modified_time,1,81)' if messaging else ''
        return self.db.execute('SELECT substr(title,1,201), substr(workspace_uris,1,8193), '
                               'substr(status,1,129), substr(agent_name,1,121), '
                               'substr(parent_conversation_id,1,65), not_fully_idle' + extra +
                               ' FROM conversation_summaries WHERE conversation_id=? LIMIT 2', (ident,))

    def thread_columns(self):
        return self.db.execute('PRAGMA table_info(threads)')

    def thread_rows(self, fields, selected, params):
        if type(fields) not in (list, tuple) or not fields:
            raise ValueError('Unsupported native thread fields.')
        selected_fields = []
        for field in fields:
            if type(field) is not str:
                raise ValueError('Unsupported native thread fields.')
            try:
                selected_fields.append(_THREAD_FIELD_SQL[field])
            except KeyError:
                raise ValueError('Unsupported native thread fields.') from None
        query = 'SELECT ' + ','.join(selected_fields) + ' FROM threads'
        if selected:
            query += ' WHERE id=?'
        query += ' LIMIT ?'
        return self.db.execute(query, params)
