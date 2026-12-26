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


def checked(rec: dict) -> dict:
    """rec unchanged, or as `other` if its type requires a part it lacks."""
    reason = type_problem(rec)
    return rec if reason is None else as_other(rec, reason)


def count_other(rec: dict, counter: dict, prefix: str = "") -> None:
    """Count the reason if rec was kept as `other` by as_other(). Call it only for records taken by the selection."""
    reason = rec["attrs"].get("x-arca-tools.not_mapped_because")
    if reason:
        counter[prefix + reason] = counter.get(prefix + reason, 0) + 1


def evidence_source(path=None, tables=None, row=None, offset=None, position=None) -> dict | None:
    """sources[] entry (spec 6.5): only what the tool states. Empty values and negative offsets are left out; None if
    nothing is left."""
    entry = {}
    if isinstance(path, str) and path.strip():
        entry["path"] = path
    tables = [t for t in tables or () if t]
    if tables:
        entry["tables"] = tables
    if row:
        entry["row"] = row
    if isinstance(offset, int) and offset >= 0:
        entry["offset"] = offset
    if isinstance(position, str) and position.strip():
        entry["position"] = position
    return entry or None


def with_sources(rec: dict, entries) -> dict:
    """rec with the sources[] entries, without repeated and empty ones; no list if none is left."""
    out = []
    for e in entries:
        if e and e not in out:
            out.append(e)
    if out:
        rec["sources"] = out
    return rec


def file_ref(sha: str, role: str, original_path=None) -> dict:
    """files[] entry (spec 5.2). original_path: the path of the file itself as the tool states it (spec 6.5)."""
    ref = {"sha256": sha, "role": role}
    if isinstance(original_path, str) and original_path.strip():
        ref["original_path"] = original_path
    return ref


def stored_refs(files, store) -> list[dict]:
    """files[] with the stored sha256 in place of the placeholders (store: entry -> sha256); two placeholders can be
    the same content, and one file is listed once per role and path."""
    out = []
    for f in files or ():
        ref = dict(f, sha256=store(f))
        if ref not in out:
            out.append(ref)
    return out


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
