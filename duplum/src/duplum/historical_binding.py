"""Canonical past-only evidence shared by import planning and retained reads.

This module has no store access and imports no offline move implementation.
The record describes retained bytes; it grants no admission or send authority.
"""
import hashlib


PROFILE = 'historical-owner-row-v1'


def canonical_record(stored_id, stored_text):
    """Describe exactly the retained text, without inventing an earlier identity."""
    return dict(profile=PROFILE, request_id=stored_id, authority='past-only',
                stored_text=stored_text,
                record_hash=hashlib.sha256(('duplum-historical-owner-row-v1\0' + stored_text).encode('utf-8')).hexdigest())


def is_canonical(stored_id, value):
    """Accept only the exact past-only record for this ID and its retained text."""
    return (type(value) is dict and type(value.get('stored_text')) is str
            and value == canonical_record(stored_id, value['stored_text']))
