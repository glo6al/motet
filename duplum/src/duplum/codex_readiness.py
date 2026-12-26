"""One fixed Codex chat's transport facts for the isolated proof window."""
import os
import time

from duplum import codex_delivery, codex_transcript
from duplum.chat_directory import ChatDirectory, DirectoryError


FRESH_SECONDS = 2 * 60 * 60
NOT_PINNED = 'This chat is not the pinned Codex chat for this Duplum proof.'
INCOMPLETE = 'Duplum has not finished finding chats for this proof.'
TRANSPORT_UNAVAILABLE = 'Codex desktop and verified queue transport are required.'
WORKER_STOPPED = 'The Duplum delivery worker stopped. Nothing was sent.'
STALE = 'The pinned Codex chat has not been written within the last two hours.'
UNVERIFIED = 'Duplum could not verify the pinned Codex chat and project.'


class PinnedDirectory(ChatDirectory):
    def __init__(self, codex_root, claude_root, *, chat, project, codex,
                 worker_failed, now=time.time, policy=None, **scan_bounds):
        project = os.fspath(project)
        if (not isinstance(chat, str) or not chat.startswith('x:') or not codex_delivery.valid_uuid(chat[2:])
                or not isinstance(project, str) or not os.path.isabs(project)
                or os.path.realpath(project) != project or os.path.abspath(project) != project
                or not os.path.isdir(project)):
            raise ValueError('Pin one exact Codex chat and its canonical project folder.')
        policy = self._policy(policy if policy is not None else dict(
            providers=['codex'], history_days='all', project_allow=[project], project_deny=[]))
        if (policy['providers'] != ('codex',) or policy['project_allow'] != (project,)
                or policy['project_deny']):
            raise ValueError('The Duplum proof needs a Codex-only policy for its one pinned project.')
        self._pinned_chat, self._pinned_project = chat, project
        self._codex, self._worker_failed = codex, worker_failed
        super().__init__(codex_root, claude_root, policy=policy, live_snapshot=self._snapshot,
                         now=now, **scan_bounds)

    def _snapshot(self):
        fallback = dict(capability='unavailable', reason=NOT_PINNED)
        facts = dict(capability='unavailable', reason=TRANSPORT_UNAVAILABLE)
        if self._worker_failed():
            facts['reason'] = WORKER_STOPPED
            return {'__codex_transport__': fallback, self._pinned_chat: facts}
        if self.status().get('complete') is not True:
            facts['reason'] = INCOMPLETE
            return {'__codex_transport__': fallback, self._pinned_chat: facts}
        try:
            running = getattr(self._codex, 'app_running', None)
            if self._codex.available is not True or not callable(running) or not running():
                return {'__codex_transport__': fallback, self._pinned_chat: facts}
            try:
                _, source, info, _ = codex_transcript.resolve(
                    self.codex_sessions, self._pinned_chat[2:], self._pinned_project)
                source.close()
            except (OSError, codex_transcript.Unavailable):
                facts['reason'] = UNVERIFIED
            else:
                if 0 <= self.now() - info.st_mtime <= FRESH_SECONDS:
                    facts.update(capability='reachable', reason='')
                else:
                    facts['reason'] = STALE
        except Exception:
            # Unavailable transport facts never fall back to another chat's activity.
            pass
        return {'__codex_transport__': fallback, self._pinned_chat: facts}

    def list_agents(self, query=None, provider=None, project_id=None, cursor=None, limit=50):
        result = super().list_agents(query, provider, project_id, cursor, limit)
        if result['directory']['complete'] is not True:
            for entry in result['agents']:
                entry.update(capability='unavailable', reason=INCOMPLETE)
        return result

    def resolve(self, agent_id, identity_revision, require_reachable=True):
        if agent_id != self._pinned_chat:
            raise DirectoryError(409, NOT_PINNED)
        self.refresh()
        if self.status().get('complete') is not True:
            raise DirectoryError(409, INCOMPLETE)
        target = super().resolve(agent_id, identity_revision, require_reachable)
        if self.status().get('complete') is not True:
            raise DirectoryError(409, INCOMPLETE)
        if target.get('project') != self._pinned_project:
            raise DirectoryError(409, UNVERIFIED)
        return target
