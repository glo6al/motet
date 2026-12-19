"""Pure recipient readiness wording, shared without host imports."""

def readiness_reason(cause, name=None):
    """Current send availability, without an outcome for any message."""
    subject = name if isinstance(name, str) and name else 'The selected chat'
    sentences = {
        'owner_disconnected': subject + ' was disconnected by its owner.',
        'receiving_off': subject + ' has agent receiving turned off.',
        'receipt_only': subject + ' is only finishing earlier replies.',
        'older_plugin': subject + ' is using an older plugin without agent receiving.',
        'room_mismatch': subject + "'s current chat or project doesn't match its connection.",
        'worker_failed': "Motet's delivery worker isn't running.",
        'lease_absent': subject + " isn't connected to Motet.",
        'not_set_up': 'Claude needs to be set up once in Motet.',
        'identity_unverified': "Motet couldn't verify the selected chat's identity.",
        'unverified': "Motet couldn't verify " + (subject if name else 'the selected chat') + "'s connection.",
    }
    return '' if not cause else sentences.get(cause, sentences['unverified'])

def readiness_refusal(cause, name=None):
    """Outcome of a proved pre-admission refusal."""
    reason = readiness_reason(cause, name)
    if not reason:
        return ''
    suffix = ' and you can retry the same selection later' if cause == 'lease_absent' else ''
    return reason.rstrip('.') + ', so nothing was sent' + suffix + '.'
