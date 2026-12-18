"""One fresh owner's action, shared by both conversation tool drivers. No import-time I/O."""
from contextlib import contextmanager, nullcontext
import copy
import json
import sqlite3
import threading
import officer_conversation

from officer_messaging import MessagingError, MessageNotSubmitted, message_author, validate_question, validate_target

NAMES = frozenset(('relay_question', 'steer_agent', 'interrupt_agent', 'retry_unsent'))


def receipts(runtime, request_id, decision=None, *, report_status=False):
    """Read exact server-bound results without claiming or executing an action."""
    store = runtime.MESSAGING
    if store is None:
        return {'receipt_status': 'unavailable'} if report_status else {}
    try:
        with store.lock:
            if decision is None:
                saved = store.db.execute('SELECT decision FROM asks WHERE id=?', (request_id,)).fetchone()
                decision = json.loads(saved[0]) if saved and saved[0] else None
            if not isinstance(decision, dict) or decision.get('kind') not in ('relay', 'control'):
                return {'receipt_status': 'none'} if report_status else {}
            control = decision['kind'] == 'control'
            field = 'controls' if control else 'messages'
            snapshot = store.snapshot()
            rows = snapshot['controls' if control else 'requests']
            retained = [row for row in rows if row.get('request_id') == request_id
                and row.get('agent') == decision['agent'] and row.get('origin') != 'peer'
                and message_author(row) in ('motet', 'unknown')
                and (row.get('instruction') == decision['instruction'] and row.get('action') == decision['action']
                     if control else row.get('question') == decision['question'])]
            result = {field: copy.deepcopy(retained)} if retained else {}
            if report_status:
                failed = not control and str(decision['agent']).startswith('c:') and snapshot.get('managed_error')
                result['receipt_status'] = 'available' if retained else 'unavailable' if failed else 'none'
            return result
    except (MessagingError, OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        return {'receipt_status': 'unavailable'} if report_status else {}


class Session:
    def __init__(self, runtime, request_id, user_text, scope, conversation, *, authorized=False):
        self.runtime, self.request_id, self.user_text = runtime, request_id, user_text
        self.scope, self.conversation = copy.deepcopy(scope), copy.deepcopy(conversation)
        self.history = runtime.HISTORY
        self.fence = copy.deepcopy(runtime.officer_context_fence())
        self.authorized = authorized is True
        self.lock, self.used = threading.RLock(), False
        self.decision, self._result = None, None

    @property
    def result(self):
        with self.lock:
            return copy.deepcopy(self._result)

    @contextmanager
    def admission(self):
        r = self.runtime
        with self.history.lock if self.history is not None else nullcontext():
            current = officer_conversation.read_snapshot(self.history, self.scope, self.request_id, captured=self.conversation)
            if r.HISTORY is not self.history or not officer_conversation.current(current, self.conversation):
                raise MessageNotSubmitted(409, r.OFFICER_CONTEXT_CHANGED)
            with (r.officer_retry_admission(self.request_id, self.decision)
                  if self.decision.get('retry_from') else nullcontext()):
                yield

    def call(self, name, inp):
        with self.lock:
            if not self.authorized:
                return {'error': 'Messaging actions are unavailable for this question.'}
            if self.used:
                return {'error': 'Only one messaging or control action is available for this question.'}
            self.used = True
        r, store, decision = self.runtime, self.runtime.MESSAGING, None
        try:
            if store is None:
                out = {'error': r.MESSAGING_WHY}
            else:
                decision = store.claim_ask(self.request_id, self.user_text)
                if decision is None:
                    decision = self._decision(name, inp)
                    store.decide_ask(self.request_id, decision)
                self.decision = decision
                out = self._execute(decision)
        except MessageNotSubmitted as error:
            out = dict(error=str(error), delivery='not_submitted', request_id=self.request_id)
            if isinstance(decision, dict) and decision.get('kind') == 'relay':
                out['agent'] = decision['agent']
                try:
                    with store.lock, self.history.lock if self.history is not None else nullcontext():
                        current = officer_conversation.read_snapshot(self.history, self.scope, self.request_id, captured=self.conversation)
                        if r.HISTORY is self.history and officer_conversation.current(current, self.conversation):
                            r.officer_record_unsent(self.request_id, decision, error)
                except (OSError, sqlite3.Error, MessagingError, ValueError, KeyError, TypeError):
                    pass
        except MessagingError as error:
            out = {'error': str(error)}
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
            out = {'error': 'Question status could not be confirmed. Check its status before asking again; nothing was automatically resent.'}
        self._record(out)
        with self.lock:
            self._result = copy.deepcopy(out)
        return out

    def _record(self, out):
        if self.history is None:
            return
        records = [(row, kind) for field, kind in (('messages', 'message'), ('controls', 'control'))
                   for row in out.get(field, [])]
        for row, kind in records:
            if row.get('request_id') != self.request_id:
                continue
            try:
                self.history.officer_outcome(self.runtime.history_private(row), kind)
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
                pass  # The ledger receipt remains authoritative if history is unavailable.
        if out.get('delivery') == 'not_submitted' and self.decision and self.decision.get('kind') == 'relay':
            try:
                with self.history.lock:
                    current = officer_conversation.read_snapshot(self.history, self.scope, self.request_id, captured=self.conversation)
                    if self.runtime.HISTORY is self.history and officer_conversation.current(current, self.conversation):
                        row = dict(request_id=self.request_id, agent=self.decision['agent'],
                            name=self.decision.get('name', ''), question=self.decision['question'],
                            state='rejected', author='motet')
                        self.history.officer_outcome(self.runtime.history_private(row), 'message')
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
                pass

    def _decision(self, name, inp):
        r = self.runtime
        if name not in NAMES or not isinstance(inp, dict):
            return dict(kind='clarify', text='Motet could not interpret that request. Nothing was sent.')
        fields = {'retry_unsent': (set(), set()), 'interrupt_agent': ({'agent'}, {'agent'}),
                  'steer_agent': ({'agent', 'instruction'}, {'agent', 'instruction'}),
                  'relay_question': ({'agent', 'question', 'then_to', 'loop', 'rounds'}, {'agent', 'question'})}
        allowed, required = fields[name]
        if (set(inp) - allowed or not required <= set(inp)
                or any(key in inp and not isinstance(inp[key], str) for key in ('agent', 'question', 'instruction', 'then_to'))
                or 'loop' in inp and type(inp['loop']) is not bool
                or 'rounds' in inp and (type(inp['rounds']) is not int or not 1 <= inp['rounds'] <= 3)):
            return dict(kind='clarify', text='Motet could not interpret that request. Nothing was sent.')
        if name == 'retry_unsent':
            saved = r.officer_last_unsent(exclude=self.request_id)
            if inp or not saved:
                return dict(kind='clarify', text='That message is no longer available to retry. Nothing was sent.', retry_notice=True)
            return dict(kind='relay', agent=saved['agent'], name=saved['name'], question=saved['question'],
                        ordinary_send=True, retry_from=saved['request_id'])
        target = inp.get('agent')
        if not isinstance(target, str) or not target.strip():
            return dict(kind='clarify', text='Please name the agent you want me to ask. Nothing was sent.')
        aid, revision, clarification = r.officer_message_target(target, cue=name == 'relay_question')
        if clarification or not aid:
            return dict(kind='clarify', text=clarification or 'I could not find one agent matching "' + target[:120] + '". Use its full name or chat ID. Nothing was sent.')
        words = (inp.get('question') if name == 'relay_question' else
                 inp.get('instruction') if name == 'steer_agent' and aid.startswith('c:') else None)
        if name == 'relay_question' or words is not None:
            validate_question(words)
            if revision is None:
                validate_target(aid, dict(r.AGENTS))
            decision = dict(kind='relay', agent=aid, question=words)
        else:
            action = 'steer' if name == 'steer_agent' else 'interrupt'
            instruction = inp.get('instruction') if action == 'steer' else ''
            if action == 'steer':
                validate_question(instruction)
            decision = dict(kind='control', action=action, agent=aid, instruction=instruction)
        if revision is not None:
            decision['directory_revision'] = revision
        if decision['kind'] == 'relay' and name == 'relay_question' and 'then_to' in inp:
            following = inp['then_to']
            if not isinstance(following, str) or not following.strip():
                return dict(kind='clarify', text='Please name the agent to pass the reply to. Nothing was sent.')
            next_id, next_revision, clarification = r.officer_message_target(following, cue=True, pin=True)
            if clarification or not next_id or not next_revision:
                return dict(kind='clarify', text=clarification or 'Please name the agent to pass the reply to. Nothing was sent.')
            first_id, first_revision, clarification = r.officer_message_target(aid, cue=True, pin=True)
            if clarification or first_id != aid or not first_revision:
                return dict(kind='clarify', text=clarification or 'Please name the first chat again. Nothing was sent.')
            decision.update(directory_revision=first_revision, then_to=dict(agent=next_id,
                directory_revision=next_revision, source_name=target[:120], name=following[:120]))
        if decision['kind'] == 'relay' and inp.get('loop') is True:
            rounds = inp.get('rounds', 2)
            if type(rounds) is not int or not 1 <= rounds <= 3:
                return dict(kind='clarify', text='Please choose one, two or three review rounds. Nothing was sent.')
            if not decision.get('then_to'):
                return dict(kind='clarify', text='Please name both chats for the review loop. Nothing was sent.')
            decision.update(loop=True, rounds=rounds)
        if decision['kind'] == 'relay':
            decision['ordinary_send'] = name == 'relay_question' and not decision.get('then_to') and not decision.get('loop')
            decision['name'] = str(r.AGENTS.get(aid, {}).get('name') or target)[:120]
            decision['context_fence'] = self.fence
        return decision

    def _execute(self, decision):
        r, store = self.runtime, self.runtime.MESSAGING
        if decision['kind'] in ('clarify', 'none'):
            return dict(text=decision.get('text', ''), actions=[], cites=[])
        if decision.get('refusal'):
            return dict(decision['refusal'])
        if decision.get('chain_end'):
            return dict(text=decision['chain_end']['text'], actions=[], cites=[])
        directory = dict(directory_revision=decision['directory_revision']) if decision.get('directory_revision') else {}
        extra = {}
        if decision.get('retry_from'):
            with store.lock:
                retained = store._existing_submission(decision['agent'], decision['question'], self.request_id, 'motet', ordinary_only=True)
            if retained is not None:
                return dict(text='The message and its delivery status are shown here.', messages=[retained], actions=[], cites=[])
            aid, revision, clarification = r.officer_message_target(decision['agent'], cue=True)
            if clarification or aid != decision['agent']:
                raise MessageNotSubmitted(409, clarification or 'The selected chat is unavailable or changed. Nothing was sent.')
            directory = dict(directory_revision=revision) if revision is not None else {}
            extra['ordinary_only'] = True
        control = decision['kind'] == 'control'
        result = store.owner_action(decision['action'] if control else 'queue', decision['agent'],
            decision['instruction'] if control else decision['question'], self.request_id, dict(r.AGENTS),
            author='motet', admission=self.admission, **directory, **extra)
        text = 'The message and its delivery status are shown here.'
        if control:
            name, state = result['name'], result['state']
            text = ('Codex acknowledged the steering request for ' + name + '. This does not confirm the agent has read or acted on it; Codex may apply it to the turn active at dispatch.' if state == 'acknowledged' else
                    'Codex confirmed interruption of the recorded active turn for ' + name + '. Normal interruption can also stop descendant work. Queued follow-up messages remain and may start another turn.' if state == 'interrupted' else
                    'Codex reported no matching turn was interrupted for ' + name + '. Queued follow-up messages remain.' if state == 'no_op' else
                    'The control for ' + name + ' is already being dispatched. It was not sent again.' if state == 'sending' else
                    'The control outcome for ' + name + ' is unknown. It will not be retried automatically.' if state == 'unknown' else
                    'The control for ' + name + ' failed. ' + result['error'])
        return dict(text=text,
                    **{'controls' if control else 'messages': [result]}, actions=[], cites=[])

    def attach(self, out):
        """Keep server-owned results even when the model's answer failed or was replaced."""
        result = self.result
        if result is None and (not self.used or self.decision is None):
            return out
        result = result or {}
        out = dict(out)
        if self.decision is not None and self.decision.get('kind') in ('relay', 'control'):
            try:
                with self.runtime.MESSAGING.lock:
                    retained = receipts(self.runtime, self.request_id, self.decision)
                    if retained:
                        result.update(retained)
                        result.pop('delivery', None)
                        self._record(retained)
            except (MessagingError, OSError, sqlite3.Error, ValueError, TypeError, KeyError):
                pass
        # Cached receipts are returned but never written over a newer observer status.
        for field in ('messages', 'controls', 'delivery', 'agent'):
            if field in result:
                out[field] = copy.deepcopy(result[field])
        if result.get('error') and not out.get('error'):
            out['error'] = result['error']
        return out
