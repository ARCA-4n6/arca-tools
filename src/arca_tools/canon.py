# SPDX-License-Identifier: Apache-2.0
"""Canonical JSON (RFC 8785, JCS), with a fast path.

For values without floats, json.dumps with sorted keys, no whitespace and ensure_ascii=False produces the
same text as RFC 8785, as long as no object key lies outside the Basic Multilingual Plane (JCS sorts by UTF-16
code units, Python by code points). Everything else goes through the reference implementation of arca-spec.
"""
from __future__ import annotations

import hashlib
import json

from arca_validate.jcs import canonicalize

_dumps = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode


def _needs_jcs(v) -> bool:
    """True if json.dumps could differ from RFC 8785 for this value.

    Floats: Python's repr and ECMAScript's Number.prototype.toString give the same shortest digits; they
    differ only for integral values (50.0 vs 50) and in exponent notation (Python below 1e-4 and from 1e16,
    ECMAScript below 1e-6 and from 1e21). Keys: only those outside the BMP sort differently."""
    t = type(v)
    if t is float:
        a = abs(v)
        return v.is_integer() or not (1e-4 <= a < 1e16)
    if t is dict:
        for k, x in v.items():
            if not k.isascii() and any(ord(c) > 0xFFFF for c in k):
                return True
            tx = type(x)
            if (tx is dict or tx is list or tx is float) and _needs_jcs(x):
                return True
        return False
    if t is list:
        for x in v:
            tx = type(x)
            if (tx is dict or tx is list or tx is float) and _needs_jcs(x):
                return True
        return False
    return False


def canon(value) -> str:
    if _needs_jcs(value):
        return canonicalize(value).decode("utf-8")
    return _dumps(value)


def sha256_canon(value) -> str:
    return hashlib.sha256(canon(value).encode("utf-8")).hexdigest()
