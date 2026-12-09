"""Artifact metadata without maintained checksum fields.

Content identities used inside evaluators and caches are separate. Historical
receipts are left intact; new data and operational records omit checksums.
"""
from __future__ import annotations


def without_checksums(value):
    if isinstance(value, dict):
        return {key: without_checksums(item) for key, item in value.items()
                if 'sha256' not in key.lower() and key != 'reader_identity'}
    if isinstance(value, list):
        return [without_checksums(item) for item in value]
    return value
