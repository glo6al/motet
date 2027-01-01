"""The stage reads' plain types, shared by the read sites and the dormant client (discovery cut C).

This module holds no credential and opens no connection, so daily code may import it; the client that asks Motet
(``host_stage``) imports these and stays behind the prepared-service guard. ``InProcessStage`` is today's in-process
provider in the client's shape, a pass-through; only the client ever raises ``HostNotAnswering``.
"""
import sys
import threading
import time

AGENT_FIELDS = ('runtime', 'observed', 'sub', 'how', 'via', 'cwd', 'parent', 'soft')
READINESS_FIELDS = ('capability', 'reason', 'readiness_cause', 'supported_transport', 'mod_enrollment',
                    'instance_id', 'project', 'outside_room')
READS = {'agents': AGENT_FIELDS, 'readiness': READINESS_FIELDS}
CALL_SECONDS, DECISION_SECONDS, WRITER_SECONDS = 0.2, 1.0, 0.1   # one call, one decision, one call inside a writer
# Wording needed before the switch-on (dormant, so it cannot show yet).
# WORDING.md D11: the answer given at once, with nothing accepted, while Motet is not answering.
NOT_ANSWERING = ('Motet is not answering, so nothing was sent. Try once more in a minute. '
                 'If that fails too, do not send again and tell the owner.')
THREAD_ERROR = 'Programming error: a stage decision at %s was used from a thread other than its own.'

class HostNotAnswering(Exception):
    """Motet is open but gave no clean answer. Never a refusal: every handler abandons and tries again later."""


class HostSwitched(HostNotAnswering):
    """One decision met a second Motet start, or closed after open, or open after closed."""


class DecisionThreadError(HostNotAnswering):
    """A decision used from a thread other than the one that made it: a programming error that must never occur."""

def narrow(current, ids, fields):
    """The named rows only, each with the read's fields only; an ID with no row is absent."""
    rows = {}
    for item in dict.fromkeys(ids):
        row = current.get(item) if isinstance(current, dict) else None
        if isinstance(row, dict):
            rows[item] = {key: row[key] for key in fields if key in row}
    return rows

def present(current, ids):
    """Today's rows for the named IDs, as the base read them: every present key stays present, a dict row is copied
    whole and any other value is empty facts, so each site decides exactly as it did (correction H1)."""
    if not isinstance(current, dict):
        return {}
    return {item: dict(current[item]) if isinstance(current[item], dict) else {}
            for item in dict.fromkeys(ids) if item in current}


class HostDecision:
    """One decision's reads: one elapsed deadline on the monotonic clock, and the first answer's source and boot.
    Single-thread by contract, never shared: any use from another thread raises ``DecisionThreadError``."""

    def __init__(self, *, clock=time.monotonic, site=None, log=None, expect=None):
        """``expect``: an earlier decision's (source, boot) that this one must match, so a Motet restart between
        a site's preparation and its final read is ``HostSwitched`` (ruling cut-c-3, point 2)."""
        self.clock, self.started = clock, clock()
        self.thread, self.site = threading.get_ident(), site
        self.log = log or (lambda text: print(text, file=sys.stderr, flush=True))
        self.source, self.boot = expect if expect is not None else (None, None)
        self.writer_calls = 0
        self.writer = {}        # read kind: (IDs asked, source, boot, rows, closed proof) of the writer's one call
        self._told = False

    def own(self):
        if threading.get_ident() != self.thread:
            if not self._told:
                self._told = True
                self.log(THREAD_ERROR % (self.site or 'an unnamed site'))
            raise DecisionThreadError()

    def left(self, deadline):
        left = deadline - self.clock()
        if left <= 0:
            raise HostNotAnswering()
        return left

    def budget(self, in_writer, now):
        """The call's budget at ``now``, the one clock read that starts the call."""
        self.own()
        left = DECISION_SECONDS - (now - self.started)
        if left <= 0:
            raise HostNotAnswering()
        if in_writer:
            if self.writer_calls:
                raise HostNotAnswering()        # at most one call inside an open write transaction
            self.writer_calls += 1
            return min(WRITER_SECONDS, left)
        return min(CALL_SECONDS, left)

    def record(self, source, boot, rows):
        self.own()
        if self.source is None:
            self.source, self.boot = source, boot
        elif (source, boot) != (self.source, self.boot):
            raise HostSwitched()
        return {'source': source, 'boot': boot, 'rows': rows}


class InProcessStage:
    """Today's providers in the client's shape: source 'host'. A pass-through (ruling cut-c-1, point 1): today's
    provider, at the same point, and any exception it raises passes out unchanged, exactly as today. Only the
    thread rule is added. They stay the daily ones."""

    def __init__(self, agents, readiness):
        self.reads = {'agents': agents, 'readiness': readiness}

    def _answer(self, decision, read, ids):
        decision.own()                                  # the same thread rule as the client
        return {'source': 'host', 'boot': None, 'rows': present(self.reads[read](), list(ids))}

    def stage_agents(self, decision, ids, in_writer=False):
        return self._answer(decision, 'agents', ids)

    def stage_readiness(self, decision, ids, in_writer=False):
        return self._answer(decision, 'readiness', ids)
