# SPDX-License-Identifier: Apache-2.0
"""Helpers shared by the importers.

Incomplete records keep their type (arca-spec section 5.2): a message without text, a call without a number, a
contact without a name and a location without a time stay message, call, contact and location; the validator
reports them as record.incomplete. Files that the source names but does not deliver go into missing_files[].

Only where a record type's schema itself requires a part (web_visit, app_usage, event and log_entry need a time;
web_visit needs a URL, app_usage an app; an app_usage summary needs a duration or launch count) does an item without
that part not fit the type. Such an item
is kept as `other` with x-arca-tools.intended_type and x-arca-tools.not_mapped_because.
"""
from __future__ import annotations

TIME_REQUIRED = ("web_visit", "app_usage", "event", "log_entry")
MISSING_FILE_REASONS = ("not_in_source", "remote_only", "unreadable", "unknown")


def type_problem(rec: dict) -> str | None:
    """Reason why rec cannot be of its type because the schema requires a part it lacks, or None."""
    t, a = rec["type"], rec.get("attrs") or {}
    if t in TIME_REQUIRED and not rec.get("times"):
        return f"{t} without time"
    if t == "web_visit" and not a.get("url"):
        return "web_visit without URL"
    if t == "app_usage" and not a.get("app"):
        return "app_usage without app"
    if t == "app_usage" and a.get("activity") == "summary" and a.get("duration_s") is None \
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
    """rec unchanged, or as `other` if its type requires a part it lacks. counter counts the reasons."""
    reason = type_problem(rec)
    if reason is None:
        return rec
    if counter is not None:
        counter[reason] = counter.get(reason, 0) + 1
    return as_other(rec, reason)


def missing_file(role: str, reason: str, name=None, original_path=None, url=None, mime=None, size=None,
                 sha256=None) -> dict:
    """missing_files[] entry (spec 5.2). Only what the source states; empty values stay null, nothing is invented."""
    if reason not in MISSING_FILE_REASONS:
        raise ValueError(f"missing file reason {reason!r}")
    entry = {"role": role, "reason": reason}
    for key, value in (("name", name), ("original_path", original_path), ("url", url), ("mime", mime)):
        if isinstance(value, str) and value.strip():
            entry[key] = value
    if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
        entry["size"] = size
    if isinstance(sha256, str) and len(sha256) == 64 and all(c in "0123456789abcdef" for c in sha256.lower()):
        entry["sha256"] = sha256.lower()
    return entry
