# SPDX-License-Identifier: Apache-2.0
"""Helpers shared by the importers.

Minimum rules: some record types need more than their schema's required fields (arca-spec fields.md, "Additional
rules", and minItems). A source can hold an item that fits the type but lacks what the type needs, e.g. a message
whose text is empty and whose attachment was not extracted, or a call without any time. Such an item is kept as an
`other` record instead of a record that `arca-validate` rejects. Its attrs say which type it would have been and
why it is not (x-arca-tools.intended_type, x-arca-tools.not_mapped_because); everything else, raw included, stays
as mapped.
"""
from __future__ import annotations

MESSAGE_KINDS_WITHOUT_CONTENT = {"system", "call_event", "location", "contact"}


def minimum_rule_problem(rec: dict) -> str | None:
    """Reason why rec breaks a minimum rule of its type that the importer cannot fix, or None."""
    t, a = rec["type"], rec.get("attrs") or {}
    if t == "message":
        if not rec.get("text") and not rec.get("files") and a.get("kind") not in MESSAGE_KINDS_WITHOUT_CONTENT:
            return "message without text and without a stored file"
        if not rec.get("times") and not (a.get("thread") or {}).get("id"):
            return "message without time and without thread"
    elif t == "call":
        if not rec.get("times"):
            return "call without time"
        if not rec.get("parties"):
            return "call without party"
    elif t == "contact":
        if not a.get("name") and not any(p.get("role") == "contact" for p in rec.get("parties") or ()):
            return "contact without name and without identifier"
    elif t in ("location", "web_visit", "app_usage", "log_entry", "event") and not rec.get("times"):
        return f"{t} without time"
    elif t == "app_usage" and a.get("activity") == "summary" and a.get("duration_s") is None \
            and a.get("launch_count") is None:
        return "usage summary without duration and without launch count"
    return None


def as_other(rec: dict, reason: str) -> dict:
    """Keep rec as an `other` record (see module docstring). Parties and file roles stay; `other` restricts no role."""
    attrs = dict(rec.get("attrs") or {})
    attrs["x-arca-tools.intended_type"] = rec["type"]
    attrs["x-arca-tools.not_mapped_because"] = reason
    return dict(rec, type="other", attrs=attrs)


def checked(rec: dict, counter: dict | None = None) -> dict:
    """rec unchanged, or as `other` if it breaks a minimum rule. counter counts the reasons."""
    reason = minimum_rule_problem(rec)
    if reason is None:
        return rec
    if counter is not None:
        counter[reason] = counter.get(reason, 0) + 1
    return as_other(rec, reason)
