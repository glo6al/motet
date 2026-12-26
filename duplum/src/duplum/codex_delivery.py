"""Codex queue dispatch and bounded transcript capture, independent of its host app."""
import copy
import hmac
import json
import math
import os
import re
import subprocess
import sys
import time
import uuid

from duplum import codex_transcript, peer_bridge, peer_lifecycle

TTL = 900
INVALID_TURN = object()  # unreadable turn metadata on a Codex record
CODEX_REPLY_EXPIRED = 'No matching reply yet. The question may still be queued; Motet will not resend.'
CODEX_PREVIOUS_SOURCE_UNAVAILABLE = 'The original Codex transcript is temporarily unavailable. Motet will check it again.'
CODEX_NEEDS_MAC = 'Messaging Codex needs the Codex desktop app on a Mac for now.'


class MessagingError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def valid_uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def timestamp(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def codex_desktop_running():
    """Whether the Codex desktop app is running now (macOS process list; False when it can't be read)."""
    if sys.platform != 'darwin':
        return False
    try:
        # macOS excludes ancestors by default; WATCH may be launched by Codex.
        proc = subprocess.run(['/usr/bin/pgrep', '-a', '-f', r'^/Applications/(ChatGPT|Codex)\.app/Contents/MacOS/'],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class CodexDelivery:
    def __init__(self, store):
        self.store = store
        self.available = None
        self.app_running = None

    def probe(self, cli):
        if sys.platform != 'darwin':
            # The Codex queue command ships inside the macOS app; Claude chats are messaged through the plugin.
            return False, CODEX_NEEDS_MAC
        try:
            version = subprocess.run([cli, '--version'], capture_output=True, timeout=5, text=True)
            help_result = subprocess.run([cli, 'queue', '--help'], capture_output=True, timeout=5, text=True)
            if version.returncode or not re.search(r'codex\S*\s+\d+\.\d+', version.stdout) or help_result.returncode or not all(s in help_result.stdout for s in ('--thread', '--message')):
                return False, 'The bundled Codex executable does not advertise the required queue command.'
            return True, ''
        except (OSError, subprocess.SubprocessError):
            return False, 'The bundled Codex executable is unavailable.'

    def _queue_codex(self, row, message, *, cli, observations=None):
        try:
            st = self.store._metadata(row['path'], row['agent'][2:])
            if (st.st_ino, st.st_dev) != (row['inode'], row['device']) or st.st_size < row['cursor']:
                raise MessagingError(400, 'The transcript changed before sending.')
        except (OSError, MessagingError):
            row['execution_outcome'] = 'dropped'
            return 'failed', 'The target transcript changed before sending; nothing was sent.'
        try:
            proc = subprocess.Popen([cli, 'queue', '--thread', row['agent'][2:], '--message', message],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            row['execution_outcome'] = 'dropped'
            return 'failed', 'Codex could not be launched; nothing was sent.'
        try:
            code = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass
            return 'unknown', 'Sending timed out. Delivery is unknown; Motet will not resend.'
        except (OSError, subprocess.SubprocessError):
            return 'unknown', 'Sending could not be confirmed after launch. Motet will not resend.'
        if code:
            return 'unknown', 'Codex returned an error after launch. Delivery is unknown; Motet will not resend.'
        if observations is not None and type(code) is int and code == 0:
            observations.append('accepted')
        if type(code) is int and code == 0:
            row['codex_accepted_at'] = time.time()
        return 'queued', ''

    def _previous_codex_envelope(self, row, path, st, project):
        """Authenticate the retained envelope and original pin against admission."""
        from duplum import peer_recovery

        if not isinstance(project, str) or not os.path.isabs(project):
            raise ValueError()
        project = os.path.realpath(project)
        tid = row['request_id']
        with self.store.lock:
            meta = peer_lifecycle.exact_admission(self.store.db, tid)
            record = peer_lifecycle.get(self.store.db, tid)
            if (not valid_uuid(tid) or not meta or not record or not timestamp(meta[2])
                    or not peer_lifecycle.valid_payload(tid, row, meta) or meta[2] < meta[1]
                    or (record['agent'], record['created']) != meta[:2]
                    or record['evidence'].get('bound_turn') != row['bound_turn']):
                raise ValueError()
            envelope = row['envelope']
            if meta[3] == 2:
                client_id, = self.store.db.execute('SELECT client_id FROM shared_bridge_requests WHERE transport_id=?', (tid,)).fetchone()
                key, = self.store.db.execute('SELECT ledger_key FROM shared_bridge_service WHERE singleton=1').fetchone()
                ledger = peer_recovery.load_ledger(self.store.db, client_id, allow_retained=True)
                if not peer_recovery.original_identity(ledger, path, st, project):
                    raise ValueError()
                return peer_recovery.envelope_proof(ledger, key, envelope)
            sender_id, target_id, digest = self.store.db.execute(
                'SELECT sender,target,payload_hash FROM peer_requests WHERE transport_id=?', (tid,)).fetchone()
            sender = peer_bridge.principal(self.store.db, sender_id, active=False)
            target = peer_bridge.principal(self.store.db, target_id, active=False)
            question = row['question']
            expected = peer_bridge.mac(sender['secret'], 'watch-peer-dedupe-v1', json.dumps([target_id, question], ensure_ascii=True))
            if (target['identity'] != dict(path=path, device=st.st_dev, inode=st.st_ino)
                    or target['project'] != project
                    or not hmac.compare_digest(digest, expected)
                    or envelope != peer_bridge.envelope(tid, sender['label'], question, 'codex')):
                raise ValueError()
            return envelope

    def _previous_codex_terminal(self, row, *, MAX_READ, MAX_LINE):
        """Return an abort verdict for the consumed suffix, or None if incomplete."""
        from duplum import peer_recovery

        cursor, bound = row['cursor'], row['bound_turn']
        if type(cursor) is not int or cursor <= 0:
            raise ValueError()
        if row.get('codex_tracking'):
            # The live tracker validates the saved successor pin. A bounded
            # read in the original rollout cannot prove the consumed interval.
            return None
        try:
            path, source, st, header = codex_transcript.open_pinned(self.store.sessions_dir, row['path'], row['agent'][2:])
        except codex_transcript.TemporaryUnavailable:
            raise
        except codex_transcript.Unavailable as error:
            # The native pointer may already name a single-hop successor the
            # previous worker has not followed. Require the same bounded chain
            # proof as live tracking before checking the original consumed tail.
            probe = copy.deepcopy(row)
            continuation = codex_transcript.tracking_source(self.store.sessions_dir, probe, MAX_READ)
            if probe.get('codex_continuation'):
                row['codex_continuation'] = probe['codex_continuation']
            if continuation is None:
                raise BlockingIOError('Codex continuation proof is still being read.')
            continuation[0].close()
            if not probe.get('codex_continuation'):
                raise error
            # Only prefix progress is retained here. The normal live tracker
            # switches segments after the original tail proof also succeeds.
            path = row['path']
            source, st = codex_transcript.open_regular(self.store.sessions_dir, path)
            try:
                header = codex_transcript.header(source, row['agent'][2:])
            except BaseException:
                source.close()
                raise
        with source:
            if (st.st_dev, st.st_ino) != (row['device'], row['inode']) or st.st_size < cursor:
                raise ValueError()
            envelope = self._previous_codex_envelope(row, path, st, header.get('cwd'))
            if row.get('codex_discard_record'):
                if tuple(row['codex_discard_record']) != codex_transcript.segment_key(row):
                    raise ValueError()
                return None
            start = max(0, cursor - MAX_READ)
            source.seek(start)
            raw = source.read(cursor - start)
            expected = peer_recovery.fingerprint(st)
            current = peer_recovery.fingerprint(os.stat(path, follow_symlinks=False))
            if current[:2] != expected[:2]:
                raise ValueError()
            if current != expected or peer_recovery.fingerprint(os.fstat(source.fileno())) != expected:
                # A live write to the same pinned file calls for a fresh proof.
                raise BlockingIOError()
            if len(raw) != cursor - start or not raw.endswith(b'\n'):
                raise ValueError()

        # The server-generated transport ID was minted after the admission
        # cursor. An authenticated exact envelope anchors this suffix even
        # though older rows no longer retain the initial cursor.
        seen, aborted, incomplete, current_turn = False, False, False, None
        # The first line of a clipped window may start inside a record.
        for line in raw.split(b'\n')[1 if start else 0:-1]:
            try:
                event = peer_recovery.strict_json(line) if len(line) <= MAX_LINE else None
            except (ValueError, RecursionError):
                event = None
            if not isinstance(event, dict):
                incomplete, current_turn = True, None
                continue
            typ = event.get('type')
            if typ in ('session_meta', 'world_state', 'token_usage_record', 'inter_agent_communication_metadata'):
                continue
            if typ not in ('event_msg', 'response_item', 'turn_context'):
                incomplete |= seen
                current_turn = None
                continue
            payload = event.get('payload')
            if not isinstance(payload, dict):
                incomplete, current_turn = True, None
                continue
            kind = payload.get('type')
            context = typ == 'turn_context' or typ == 'event_msg' and kind == 'task_started'
            user_message = typ == 'response_item' and kind == 'message' and payload.get('role') == 'user'
            terminal = typ == 'event_msg' and kind in ('turn_aborted', 'task_aborted', 'task_complete')
            if user_message:
                text = codex_transcript.pure_text(payload.get('content'), 'user')
                if text not in (envelope, envelope + '\n'):
                    incomplete |= text is None and seen
                    continue
                if seen:
                    raise ValueError()
                seen = True
            elif not context and not terminal:
                continue
            try:
                turn = peer_recovery.codex_turn(payload)
            except ValueError:
                incomplete, current_turn = True, None
                continue
            if context:
                current_turn = turn
                incomplete |= seen and typ == 'event_msg' and current_turn == bound
            elif user_message:
                if turn and turn != bound:
                    raise ValueError()
                incomplete |= (turn or current_turn) != bound
            elif not turn or payload.get('turn_id') != turn:
                incomplete = True
            elif turn == bound:
                if kind == 'task_complete':
                    raise ValueError()
                incomplete |= not seen or aborted
                aborted = True
        return None if incomplete or not seen else aborted

    def _check_previous_codex_terminal(self, row, *, MAX_READ, MAX_LINE):
        try:
            aborted = self._previous_codex_terminal(row, MAX_READ=MAX_READ, MAX_LINE=MAX_LINE)
        except (peer_bridge.PeerError, OSError, ValueError, TypeError, KeyError, RecursionError) as error:
            if isinstance(error, (OSError, codex_transcript.TemporaryUnavailable)):
                if not row.get('error'):
                    row['error'] = CODEX_PREVIOUS_SOURCE_UNAVAILABLE
                return False
            row.update(state='unknown', capture_disposition='withheld', tracking_stopped=True,
                       reply='', candidate_reply='', final='', final_turn='',
                       error='Earlier Codex transcript records could not be verified. Reply withheld and recipient recovery is required.')
        else:
            if aborted is True:
                self._withhold_codex_peer_end(row, interrupted=True)
            elif aborted is None:
                # A historical gap can hide an already-consumed abort. Wait
                # for a new exact terminal and keep any reply text private.
                row.update(codex_gap_seen=True, capture_disposition='withheld',
                           reply='', candidate_reply='', final='', final_turn='',
                           error='Earlier Codex transcript records are incomplete. Motet will keep checking for the original turn to end.')
            elif row.get('error') == CODEX_PREVIOUS_SOURCE_UNAVAILABLE:
                row['error'] = ''
        return not row.get('tracking_stopped')

    @staticmethod
    def _withhold_codex_peer_end(row, *, interrupted=False):
        gap_seen = row.get('codex_gap_seen') is True or row.get('codex_gap_needs_envelope') is True
        if interrupted:
            row['codex_abort_seen'] = True
        row.update(settled=True, state='unknown', capture_disposition='withheld', tracking_stopped=True,
                   reply='', candidate_reply='', final='', final_turn='',
                   error=peer_lifecycle.withheld_message(gap=gap_seen, interrupted=interrupted))

    @staticmethod
    def _codex_explicit_turn(payload):
        """The turn a Codex record names itself, at the top level or in its nested message metadata.

        None when it names none; INVALID_TURN when that metadata is opaque, malformed or contradictory.
        """
        nested = payload.get('internal_chat_message_metadata_passthrough')
        if nested is not None and not isinstance(nested, dict):
            return INVALID_TURN
        explicit = []
        for source in (payload, nested or {}):
            if 'turn_id' in source:
                value = source['turn_id']
                if not isinstance(value, str) or not value or len(value) > 128:
                    return INVALID_TURN
                explicit.append(value)
        if len(set(explicit)) > 1:
            return INVALID_TURN
        return explicit[0] if explicit else None

    @classmethod
    def _codex_record_turn(cls, row, event):
        """The turn a Codex record belongs to: the turn it names itself, else the turn in progress when it was read.

        A record whose turn metadata is unreadable belongs to no known turn.
        """
        payload = event.get('payload')
        explicit = cls._codex_explicit_turn(payload) if isinstance(payload, dict) else None
        if explicit is INVALID_TURN:
            return None
        return explicit or row.get('current_turn') or None

    def _consume(self, row, data, *, outgoing_message):
        p = data.get('payload')
        if not isinstance(p, dict):
            if row.get('origin') == 'peer' and data.get('type') in ('event_msg', 'response_item', 'turn_context'):
                self._codex_gap(row)
            return
        typ = data.get('type')
        kind = p.get('type')
        gap_seen = row.get('codex_gap_seen') is True or row.get('codex_gap_needs_envelope') is True
        if (row.get('origin') == 'peer' and typ == 'event_msg'
                and kind in ('task_complete', 'turn_aborted', 'task_aborted')
                and (gap_seen or kind != 'task_complete')
                and isinstance(row.get('bound_turn'), str) and row['bound_turn']
                and p.get('turn_id') == row['bound_turn']):
            # The exact immutable turn ended. A gap or abort leaves no safe
            # reply to capture, even if this event includes answer text.
            self._withhold_codex_peer_end(row, interrupted=kind != 'task_complete')
            return 'ended'
        if typ == 'event_msg' and kind == 'task_started':
            row['current_turn'] = p.get('turn_id') if isinstance(p.get('turn_id'), str) else ''
            if row.get('codex_gap_needs_envelope'):
                row['codex_post_gap_start'] = row['current_turn']
            if row.get('origin') == 'peer' and row['current_turn']:
                starts = row.setdefault('peer_turn_starts', [])
                if row['current_turn'] not in starts:
                    if len(starts) >= 128:
                        row['peer_context_overflow'] = True
                    starts[:] = starts[-127:] + [row['current_turn']]
        elif typ == 'turn_context' and isinstance(p.get('turn_id'), str):
            row['current_turn'] = p['turn_id']
        elif typ == 'response_item' and kind == 'message':
            content = p.get('content', [])
            if row.get('origin') == 'peer':
                text = codex_transcript.pure_text(content, p.get('role'))
                if text is None:
                    self._codex_gap(row)
                    return
            else:
                text = ''.join(c.get('text', '') for c in content if isinstance(c, dict) and isinstance(c.get('text'), str)) if isinstance(content, list) else ''
            outgoing = outgoing_message(row)
            # The native Codex host may append exactly one record-ending LF.
            # Do not trim whitespace or change the stored message/dedupe digest.
            matches_envelope = text == outgoing or text == outgoing + '\n'
            # A delayed response_item can belong to an older turn even while a
            # newer task is current. Explicit message metadata is authoritative.
            explicit = self._codex_explicit_turn(p)
            if explicit is INVALID_TURN:
                if row.get('origin') == 'peer':
                    self._codex_gap(row)
                return
            turn = explicit or row['current_turn']
            if (row.get('origin') == 'peer' and p.get('role') == 'user' and not matches_envelope
                    and codex_transcript.is_context_record(data)):
                return      # Codex's own context note (for example the day's first turn): nobody's input
            if row.get('origin') == 'peer' and p.get('role') == 'user' and not matches_envelope:
                if turn and turn == row.get('bound_turn'):
                    row['peer_mixed_input'] = True
                foreign = row.setdefault('peer_foreign_turns', [])
                if not turn:
                    row['peer_mixed_input'] = True
                elif turn not in foreign:
                    if len(foreign) >= 128:
                        row['peer_context_overflow'] = True
                    foreign[:] = foreign[-127:] + [turn]
            if p.get('role') == 'user' and matches_envelope and turn:
                if row.get('origin') == 'peer' and row.get('bound_turn') and row['bound_turn'] != turn:
                    # A second native turn is not the original dispatch receipt.
                    # Preserve its immutable binding instead of crashing durable
                    # reconciliation or publishing a later turn's reply.
                    row.update(state='unknown', peer_mixed_input=True, capture_disposition='withheld',
                               tracking_stopped=True, error='The peer envelope appeared in another native turn; recovery is needed.')
                    return
                # An unreadable record can hide a turn boundary. Only an explicit
                # post-gap envelope binding (or a fresh task_started) restores
                # execution evidence. Capture remains permanently withheld.
                if row.get('codex_gap_needs_envelope'):
                    if not explicit and row.get('codex_post_gap_start') != turn:
                        return
                    row['codex_gap_seen'] = True  # Also upgrade held rows from earlier versions.
                    row['codex_gap_needs_envelope'] = False
                if row.get('origin') == 'peer':
                    if (turn not in row.get('peer_turn_starts', []) or turn in row.get('peer_foreign_turns', [])
                            or row.get('peer_context_overflow') or row.get('bound_turn') == turn):
                        row['peer_mixed_input'] = True
                new_binding = row['bound_turn'] != turn
                if new_binding:
                    row['final'], row['final_turn'] = '', ''
                row['bound_turn'] = turn
                row['state'] = 'awaiting_reply'
                if new_binding and row.get('origin') == 'peer':
                    return 'started'
            elif p.get('role') == 'assistant' and p.get('phase') == 'final_answer' and turn and turn == row['bound_turn']:
                row['final'], row['final_turn'] = text[:16000], turn
        elif typ == 'event_msg' and kind == 'task_complete' and p.get('turn_id') and p['turn_id'] == row['bound_turn']:
            if row.get('codex_gap_needs_envelope'):
                return
            answer = p.get('last_agent_message') or (row['final'] if row.get('final_turn') == row['bound_turn'] else '')
            marker = 'WATCH_REPLY ' + row['request_id']
            if row.get('origin') == 'peer':
                row['settled'] = True
                markers = [line for line in answer.splitlines() if 'WATCH_REPLY' in line] if isinstance(answer, str) else []
                if markers != [marker]:
                    row.update(state='unknown', reply='', tracking_stopped=True, error='Peer reply has missing or ambiguous correlation markers.')
                    return 'ended'
                row.update(state='quarantined', complete_offset=codex_transcript.segment(row)['cursor'],
                           complete_segment=list(codex_transcript.segment_key(row)), quarantined_at=time.time(),
                           candidate_reply='\n'.join(line for line in answer.splitlines() if line != marker).strip()[:16000], error='')
                return 'ended'
            if isinstance(answer, str) and marker in answer.splitlines():
                row.update(state='answered', reply='\n'.join(line for line in answer.splitlines() if line != marker).strip()[:16000], error='')

    @staticmethod
    def _tail_key(row, st):
        return list(codex_transcript.segment_key(row)) + [codex_transcript.segment(row)['cursor'],
                                                          st.st_size, st.st_mtime_ns]

    @staticmethod
    def _codex_gap(row):
        row.update(peer_mixed_input=True, capture_disposition='withheld', codex_gap_seen=True,
                   codex_gap_needs_envelope=True, codex_post_gap_start='', current_turn='', state='unknown',
                   error='An unreadable transcript record was skipped; reply content will be withheld.')

    def _poll(self, row, *, MAX_READ, MAX_LINE, outgoing_message):
        peer = row.get('origin') == 'peer' and row.get('runtime') == 'codex'
        observations = []
        if peer and row.get('bound_turn') and not row.get('settled'):
            current = codex_transcript.segment(row)
            checkpoint = [current.get(key) for key in ('device', 'inode', 'cursor')]
            if row.get('codex_peer_terminal_checked') != checkpoint and not self._check_previous_codex_terminal(row, MAX_READ=MAX_READ, MAX_LINE=MAX_LINE):
                return
        try:
            opened = codex_transcript.tracking_source(self.store.sessions_dir, row, MAX_READ)
            if opened is None:
                return
            f, st, current = opened
            # An unfinished final record is read again only once the file
            # changes; a writer that stopped mid-record costs nothing per tick.
            unchanged = row.get('codex_tail_wait') == self._tail_key(row, st)
            with f:
                if unchanged:
                    data = b''
                else:
                    f.seek(current['cursor'])
                    data = f.read(MAX_READ)
                    if not row.get('codex_discard_record'):
                        # Read a large final record whole (bounded by MAX_LINE)
                        # instead of mistaking it for an unreadable gap.
                        data = codex_transcript.read_through(f, data, MAX_LINE)
            if row.get('error') == 'The transcript is unavailable; Motet will keep checking for a reply.':
                row['error'] = ''
            if row.get('codex_discard_record'):
                if tuple(row['codex_discard_record']) != codex_transcript.segment_key(row):
                    raise codex_transcript.Unavailable('An incomplete oversized record belongs to another Codex segment.')
                end = data.find(b'\n')
                consumed = len(data) if end < 0 else end + 1
                current['cursor'] += consumed
                if end < 0:
                    return
                row.pop('codex_discard_record', None)
                data = data[consumed:]
            lines = data.split(b'\n')
            stopped = bound_progress = False
            for raw in lines[:-1]:
                current['cursor'] += len(raw) + 1
                if len(raw) > MAX_LINE:
                    if row.get('origin') == 'peer':
                        self._codex_gap(row)
                    continue
                try:
                    event = json.loads(raw)
                    if isinstance(event, dict):
                        kind = self._consume(row, event, outgoing_message=outgoing_message)
                        if kind:
                            observations.append(kind)
                        if peer and row.get('bound_turn') and self._codex_record_turn(row, event) == row['bound_turn']:
                            bound_progress = True
                    elif row.get('origin') == 'peer':
                        self._codex_gap(row)
                except (ValueError, TypeError, RecursionError):
                    if row.get('origin') == 'peer':
                        self._codex_gap(row)
                if row['state'] in ('answered', 'quarantined') or row.get('tracking_stopped'):
                    stopped = True
                    break
            if bound_progress:
                # Records of the bound turn itself are its progress: the release deadline counts from the last of
                # them, so a healthy long turn keeps its slot. A later turn in the same chat never extends it.
                row['codex_progress_at'] = time.time()
            if not unchanged:
                # Only an unfinished record at the end of the file waits; one cut
                # short by the read budget is read on the next tick as usual.
                if (not stopped and lines[-1] and len(lines[-1]) <= MAX_LINE
                        and not row.get('codex_discard_record')
                        and current['cursor'] + len(lines[-1]) >= st.st_size):
                    row['codex_tail_wait'] = self._tail_key(row, st)
                else:
                    row.pop('codex_tail_wait', None)
            if not stopped and len(lines[-1]) > MAX_LINE:
                if row.get('origin') == 'peer':
                    self._codex_gap(row)
                    current['cursor'] += len(lines[-1])
                    row['codex_discard_record'] = list(codex_transcript.segment_key(row))
                    row.update(state='unknown', error='An oversized transcript record is being skipped; reply content will be withheld.')
                else:
                    row.update(state='unknown', error='A transcript record exceeded the safe limit; reply tracking stopped.')
                    row['tracking_stopped'] = True
        except codex_transcript.TemporaryUnavailable:
            row['error'] = 'The transcript is unavailable; Motet will keep checking for a reply.'
        except codex_transcript.Unavailable as error:
            row.update(state='unknown', error=str(error))
        except (OSError, MessagingError):
            row['error'] = 'The transcript is unavailable; Motet will keep checking for a reply.'
        else:
            if row.get('tracking_stopped') and not row.get('settled'):
                observations.clear()
            elif (peer and row.get('bound_turn') and not row.get('codex_gap_needs_envelope')
                  and not row.get('codex_discard_record')
                  and (current['cursor'] >= st.st_size or 'ended' in observations)):
                if 'ended' in observations:
                    observations.insert(-1, 'checked')
                else:
                    observations.append('checked')
        finally:
            if peer and row.get('bound_turn'):
                current = codex_transcript.segment(row)
                row['codex_peer_terminal_checked'] = [current.get(key) for key in ('device', 'inode', 'cursor')]
        if not peer and row['state'] in ('queued', 'awaiting_reply') and time.time() - row['created'] > TTL:
            row.update(state='expired', error=CODEX_REPLY_EXPIRED)
        return observations
