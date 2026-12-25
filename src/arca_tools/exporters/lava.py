# SPDX-License-Identifier: Apache-2.0
"""ARCA v0.1 package -> LAVA output folder (_lava_artifacts.db, _lava_data.lava, media/), LAVA schema v2.

Usage: arca-export-lava <package.arca> <out folder> [--types message,call] [--app NAME] [--artifact NAME]
                             [--app-aliases FILE] [--no-media] [--no-file-list] [--operator NAME]
                             [--target-description TEXT] [--journal-writer WRITER_ID]

Selection (arca_tools.selection): type AND (app OR artifact); without these options every record is exported. Only
the files that the exported records refer to are copied, and with a selection the table _file_path_list lists only
their names (without a selection: every file name of the package, as before). The selection and what it left out go
into the receipt (selection.criteria) and onto the console; if a requested app or artifact finds nothing, the exit
code is 1.

Every export writes an export receipt (arca-spec section 7) into the output folder: arca-export-receipt.json
(what was exported, from which runs, devices and exhibit numbers, by whom, when, SHA-256 of every output file)
and arca-export-records.txt (the exported record ids, sorted). With --journal-writer the receipt is also
appended to the package journal as an export.done event; otherwise the package is not touched.

The package is opened read-only. Records are streamed from the containers (records*.jsonl) in one pass, so
the optional position index index.sqlite is not needed; file content is found through the ZIP central
directory. Exported are records, not raw device files, one row per record: messages, calls, contacts, locations, web
visits and app usage in tables of their own layout; media, event, log_entry, finding and other with the main time, all
times, text, parties and attrs as they are. Every row carries the ARCA record id, the tool, the source artifact and
the locator, so a row in LAVA can be traced back to the package and from there to the original input. Every row also
has a Media column with the files of its record and a Missing Files column listing files the source named but did not
deliver (missing_files, spec 5.2). The conversation view names conversations by the column Conversation, a label
derived per thread (Conversations); the column Thread keeps the thread label as delivered.

Place and name of an artifact follow the LEAPPs (ALEAPP commit 4de5059, iLEAPP commit 78b8b6e, scripts/artifacts):
the category belongs to the app, and app artifacts are named "<App> - <what>". First match wins (Placement):
1. The record came from a LEAPP (provenance x-lava.category and x-lava.artifact are both filled strings and
   x-lava.module does not start with arca_): its original category and artifact name. This is the same-tool exception
   of arca-spec section 8; without these fields the record is placed by the rules below.
2. app_usage, and event except searches and downloads: by type (TYPE_PLACE), one artifact per label, app in a column.
   The LEAPPs keep usage stats and the system's notification history in Device Activity, for all apps together.
3. The app is listed in lava_categories.toml: its category ([app_call] and [app_contact] first for calls and contacts).
4. By type (TYPE_PLACE).
App = attrs.app_name, else attrs.service, else attrs.app (web_visit: attrs.browser). Artifact name "<App> - <Label>",
without an app "<Label> (<source artifact>)" or the label alone (other: the source artifact). Names that differ only in
case are one artifact, shown in the most frequent spelling of app_name, else the service as stored (SMS, MMS and RCS
in capitals); a package id is never merged with a display name. The module stays arca_<type>, and its description
says that these are ARCA records, not the output of a LEAPP module.

LAVA structure written as the LEAPPs write it (checked 2026-12-21 against ALEAPP scripts/lavafuncs.py and
scripts/ilapfuncs.py, commit 760b7a2):
- _lava_artifacts.db: one table per artifact, sanitized column names (sanitize_sql_name), typed columns
  datetime -> INTEGER/REAL Unix seconds UTC, number/latitude/longitude -> NUMERIC, everything else TEXT;
  lists (several media references) as JSON text. Tables _artifact_search_patterns, _file_path_list,
  _artifact_pattern_to_file, _lava_media_items, _lava_media_references and the view _lava_media_info.
- _lava_data.lava: lava_schema_version 2, parser_info, modules, artifacts by category (artifact_key, name,
  tablename, module, column_map, record_count, object_columns, data_views.conversation), meta.modules.
- Media: media/<media_id><ext>, extraction_path "media/<media_id><ext>", media_ref_id =
  sha1("<media_id>-<artifact key>-<name>"). The media id here is the SHA-1 of the content (the LEAPPs use
  it for embedded media; for files they hash the source path). The LEAPPs hash the artifact name; here the artifact
  key is used, because the name (its spelling) is known only at the end of the stream. Tables are written under a
  temporary name and renamed at the end; a table name that two artifacts would share gets a number.

Not verified: how the LAVA application itself reacts to this output (LAVA is not in the sources checked).
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import mimetypes
import os
import platform
import re
import sqlite3
import sys
import time
import tomllib
import zipfile
from collections import Counter, OrderedDict
from pathlib import Path

from arca_tools import selection

# 0.2.0: selection by type, app and artifact; places and names of the LEAPPs; columns Source Artifact, App Name, App
NAME, VERSION = "arca-to-lava", "0.2.0"
CHUNK = 1 << 20
CATEGORIES = Path(__file__).with_name("lava_categories.toml")


def sanitize_sql_name(name: str) -> str:
    """Same rules as lavafuncs.sanitize_sql_name."""
    s = re.sub(r"[^\w\s]", "", name)
    s = re.sub(r"\s+", "_", s)
    if s and not s[0].isalpha() and s[0] != "_":
        s = "_" + s
    return s.lower()


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


SQL_TYPE = {"datetime": "INTEGER", "date": "TEXT", "number": "NUMERIC", "latitude": "NUMERIC", "longitude": "NUMERIC"}

LAVA_DDL = """
CREATE TABLE _artifact_search_patterns (id INTEGER PRIMARY KEY, module_name TEXT NOT NULL, artifact_name TEXT NOT NULL,
    regex TEXT NOT NULL);
CREATE TABLE _file_path_list (id INTEGER PRIMARY KEY, file_path TEXT NOT NULL, sha256 TEXT, kind TEXT);
CREATE TABLE _artifact_pattern_to_file (id INTEGER PRIMARY KEY, artifact_search_pattern_id INTEGER NOT NULL,
    file_path_id INTEGER NOT NULL,
    FOREIGN KEY (artifact_search_pattern_id) REFERENCES _artifact_search_patterns(id),
    FOREIGN KEY (file_path_id) REFERENCES _file_path_list(id));
CREATE TABLE _lava_media_items (id TEXT PRIMARY KEY, source_path TEXT, extraction_path TEXT, type TEXT, metadata TEXT,
    created_at INTEGER, updated_at INTEGER, is_embedded INTEGER);
CREATE TABLE _lava_media_references (id TEXT PRIMARY KEY, media_item_id TEXT, module_name TEXT, artifact_name TEXT,
    name TEXT, FOREIGN KEY (media_item_id) REFERENCES _lava_media_items(id));
CREATE VIEW _lava_media_info AS SELECT lmr.id as 'media_ref_id', lmr.media_item_id, lmr.module_name, lmr.artifact_name,
    lmr.name, lmi.source_path, lmi.extraction_path, lmi.type, lmi.metadata, lmi.created_at, lmi.updated_at,
    lmi.is_embedded FROM _lava_media_references as lmr LEFT JOIN _lava_media_items as lmi ON lmr.media_item_id = lmi.id;
"""

PROVENANCE_COLS = ["Missing Files", "Device", "Source Tool", "Source Artifact", "Source Locator", "ARCA Record ID"]


def missing_text(missing: list) -> str | None:
    """Files the source named but did not deliver (spec 5.2), one line each: role, reason, then what is known."""
    lines = []
    for m in missing or ():
        known = [f"{k}: {m[k]}" for k in ("name", "original_path", "url", "mime", "size", "sha256") if m.get(k) is not None]
        lines.append(f"{m.get('role')} ({m.get('reason')})" + (" - " + "; ".join(known) if known else ""))
    return "\n".join(lines) or None

MESSAGE_COLS = [("Timestamp", "datetime"), "Time Role", "Direction", "Sender", "Sender Name", "Recipients", "Cc", "Bcc",
                "Subject", "Message", "Thread ID", "Thread", "Conversation", "Status", ("Read", "datetime"), "Deleted",
                ("Media", "media"), "Service", "App Name"]
CALL_COLS = [("Timestamp", "datetime"), "Time Role", "Direction", "Number", "Name", "Duration", "Status", "Media Type",
             "Service", "App Name", "Deleted", "Text", ("Media", "media")]
CONTACT_COLS = ["Name", "Phone Numbers", "E-Mail Addresses", "Other Identifiers", ("Created", "datetime"),
                ("Modified", "datetime"), "Account", "Deleted", ("Media", "media")]
LOCATION_COLS = [("Timestamp", "datetime"), "Time Role", ("Latitude", "latitude"), ("Longitude", "longitude"), "Label",
                 "Deleted", "Attributes", ("Media", "media")]
WEB_COLS = [("Timestamp", "datetime"), "Time Role", "URL", "Title", "Scope", "Browser", "Visit Count", "Typed Count",
            "Typed", "Hidden", "Transition", "Duration", "From URL", "Deleted", "Attributes", ("Media", "media")]
APP_USAGE_COLS = [("Timestamp", "datetime"), "Time Role", "App", "App Name", "Activity", "Activity As Stored",
                  "Duration", "Launch Count", "Period", "Component", "User", "Deleted", "Attributes",
                  ("Media", "media")]
OTHER_COLS = [("Timestamp", "datetime"), "Time Role", "App", "All Times", "Text", "Parties", "Attributes", "Raw",
              ("Media", "media")]
CONVERSATION_VIEW = {"conversationDiscriminatorColumn": "Thread ID", "conversationLabelColumn": "Conversation",
                     "textColumn": "Message", "directionColumn": "Direction", "directionSentValue": "outgoing",
                     "timeColumn": "Timestamp", "senderColumn": "Sender", "sentMessageLabelColumn": "Sender",
                     "mediaColumn": "Media"}
TIME_PREFERENCE = ["message", "sent", "received", "start", "recorded", "visited", "last_visited",
                   "occurred", "last_used", "created"]

# Category and label by record type (rules 2 and 4 of the module docstring); categories as the LEAPPs name them.
TYPE_PLACE = {"message": ("Messaging", "Messages"), "call": ("Calls & Contacts", "Calls"),
              "contact": ("Calls & Contacts", "Contacts"), "location": ("Locations & Maps", "Locations"),
              "web_visit": ("Browsers", "Web History"), "media": ("Photos & Media", "Media"),
              "app_usage": ("Device Activity", "App Usage"), "event": ("Device Activity", "Events"),
              "log_entry": ("Logs & Diagnostics", "Log Entries"), "finding": ("Other", "Findings"),
              "other": ("Other", "Other")}
EMAIL_PLACE = ("Email", "Emails")
MEDIA_LABELS = {"image": "Images", "video": "Videos", "audio": "Audio", "document": "Documents"}
EVENT_LABELS = {"device_state": "Device State", "power": "Power", "connectivity": "Connectivity",
                "notification": "Notifications", "media_playback": "Media Playback", "search": "Searches",
                "download": "Downloads", "security": "Security", "account": "Accounts", "system": "System"}
EVENT_CATEGORIES = {"connectivity": "Network & Connectivity", "account": "Accounts & Credentials"}
APP_EVENTS = {"search", "download"}   # split by app, as the LEAPPs list them with their app
SERVICE_CAPITALS = {"sms", "mms", "rcs"}


def load_categories(path: Path = CATEGORIES) -> dict[str, dict[str, str]]:
    """lava_categories.toml as {section: {app name in lowercase: category}}."""
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
    return {section: {_fold(name): category for category, names in (data.get(section) or {}).items()
                      for name in names} for section in ("app", "app_call", "app_contact")}


def _fold(name: str) -> str:
    return " ".join(name.split()).casefold()


def _text(v) -> str | None:
    return v.strip() if isinstance(v, str) and v.strip() else None


def _most_common(c: Counter) -> str | None:
    """Most frequent value; ties by the value itself, so the result does not depend on record order."""
    return min(c.items(), key=lambda i: (-i[1], i[0]))[0] if c else None


class Placement:
    """Category and artifact name of every record (module docstring, rules 1 to 4). key() is fixed when the record is
    read; the name is known only after all records, because it shows the most frequent spelling of the app."""

    def __init__(self, categories: dict[str, dict[str, str]]):
        self.categories = categories
        self.spellings: dict[str, tuple[Counter, Counter, Counter]] = {}   # key -> app_name, service, app id
        self.fixed: dict[str, tuple[str, str]] = {}                        # key -> (category, name) of rule 1
        self.info: dict[str, tuple[str, str | None, str]] = {}             # key -> (category, label, source artifact)

    def key(self, rtype: str, a: dict, prov: dict) -> str:
        cat, art, module = prov.get("x-lava.category"), prov.get("x-lava.artifact"), prov.get("x-lava.module")
        if _text(cat) and _text(art) and not (isinstance(module, str) and module.startswith("arca_")):
            k = f"{rtype}|leapp|{cat}|{art}"        # rule 1: the LEAPP's own place and name
            self.fixed.setdefault(k, (cat, art))
            return k
        label = self.label(rtype, a)
        source = _text(a.get("source_artifact"))
        event = a.get("category") if rtype == "event" else None
        if rtype == "app_usage" or (rtype == "event" and event not in APP_EVENTS):   # rule 2
            category = EVENT_CATEGORIES.get(event, TYPE_PLACE[rtype][0])
            k = f"{rtype}|type|{category}|{label}"
            self.info.setdefault(k, (category, label, None))
            return k
        names = (a.get("browser"),) if rtype == "web_visit" else (a.get("app_name"), a.get("service"))
        name = next(filter(None, map(_text, names)), None)
        app_id = None if name or rtype == "web_visit" else _text(a.get("app"))
        app = f"name:{_fold(name)}" if name else (f"id:{_fold(app_id)}" if app_id else "")
        if app:
            category = self.category(rtype, a, _fold(name or app_id))
            k = f"{rtype}|app|{category}|{label}|{app}"
            if k not in self.spellings:
                self.spellings[k] = (Counter(), Counter(), Counter())
            names_c, services_c, ids_c = self.spellings[k]
            if rtype != "web_visit" and _text(a.get("app_name")):
                names_c[_text(a["app_name"])] += 1
            elif name:
                services_c[name] += 1
            else:
                ids_c[app_id] += 1
            self.info.setdefault(k, (category, label, None))
            return k
        category = self.type_place(rtype, a)[0]
        k = f"{rtype}|none|{category}|{label}|{source or ''}"
        self.info.setdefault(k, (category, label, source))
        return k

    def type_place(self, rtype: str, a: dict) -> tuple[str, str]:
        if rtype == "message" and str(a.get("service") or "").lower() == "email":
            return EMAIL_PLACE
        if rtype == "event":
            return EVENT_CATEGORIES.get(a.get("category"), TYPE_PLACE["event"][0]), TYPE_PLACE["event"][1]
        return TYPE_PLACE.get(rtype, TYPE_PLACE["other"])

    def label(self, rtype: str, a: dict) -> str:
        if rtype == "media":
            return MEDIA_LABELS.get(a.get("media_kind"), "Media")
        if rtype == "event":
            return EVENT_LABELS.get(a.get("category"), "Events")
        if rtype == "other":
            return _text(a.get("source_artifact")) or "Other"
        return self.type_place(rtype, a)[1]

    def category(self, rtype: str, a: dict, app: str) -> str:
        """Rule 3 (lava_categories.toml), else rule 4."""
        for section in ({"call": ("app_call",), "contact": ("app_contact",)}.get(rtype, ()) + ("app",)):
            if app in self.categories[section]:
                return self.categories[section][app]
        return self.type_place(rtype, a)[0]

    def place(self, k: str) -> tuple[str, str]:
        """(category, artifact name) of a key, after all records were read."""
        if k in self.fixed:
            return self.fixed[k]
        category, label, source = self.info[k]
        if k in self.spellings:
            names_c, services_c, ids_c = self.spellings[k]
            app = _most_common(names_c)
            if app is None:
                app = _most_common(services_c)
                if app is not None and app.casefold() in SERVICE_CAPITALS:
                    app = app.upper()
            app = app or _most_common(ids_c)
            return category, f"{app} - {label}"
        rtype = k.split("|", 1)[0]
        if source and rtype != "other" and k.split("|")[1] == "none":
            return category, f"{label} ({source})"
        return category, label


def unix(utc: str | None):
    if not utc:
        return None
    dt = datetime.datetime.fromisoformat(utc.replace("Z", "+00:00"))
    v = (dt - datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)).total_seconds()
    return int(v) if v == int(v) else v


def pick_time(times: list) -> tuple:
    """(role, utc) of the time shown in LAVA: by TIME_PREFERENCE, else the first with a UTC value and a common role,
    else the first with a UTC value (an `x-` role; a common role always wins, arca-spec section 8)."""
    by_role = {t[0]: t[1] for t in times if t[1]}
    for role in TIME_PREFERENCE:
        if role in by_role:
            return role, by_role[role]
    return next(((r, u) for r, u in sorted(by_role.items(), key=lambda i: i[0].startswith("x-"))), (None, None))


def has_text(v) -> bool:
    return v is not None and str(v).strip() != ""


class Conversations:
    """Derived conversation label per thread, the same on every row of the thread (column Conversation, the
    conversationLabelColumn of the message artifacts). Only common fields are used (arca-spec section 8): thread.id,
    thread.label and the parties of all messages of the thread; never x- fields or raw.

    Label: the thread label; else the names of all distinct parties of the thread that are not the owner, the
    name before the identifier (parties with a name first, each group sorted), more than three as the first three
    plus "+N"; else the thread id. Parties
    are the same party if value_norm (else value) is equal; the owner is a party with is_self true in at least one
    message of the thread. A party with is_self null (or false) everywhere is listed: who the owner is, is not
    guessed. Sorting and taking the smallest of several labels or names keeps the label independent of record
    order (the two UFDR routes do not read in the same order). The column Thread keeps the label as delivered."""

    def __init__(self):
        # (artifact key, thread id) -> (labels, {party key (value_norm, else value): [names, values, is_self true]})
        self.threads: dict[tuple[str, str], tuple[set, dict]] = {}

    def add(self, k: str, thread: dict, parties: list) -> None:
        tid = thread.get("id")
        if not tid:
            return
        labels, parts = self.threads.setdefault((k, tid), (set(), {}))
        if has_text(thread.get("label")):
            labels.add(thread["label"])
        for _role, value, name, is_self, _kind, value_norm in parties:
            if not has_text(value):
                continue
            p = parts.setdefault(value_norm or value, [set(), set(), False])
            p[1].add(value)
            if has_text(name):
                p[0].add(name)
            p[2] = p[2] or is_self is True

    @staticmethod
    def label(tid: str, labels: set, parts: dict) -> str:
        if labels:
            return min(labels)
        shown = [s for _, s in sorted((not names, min(names or values))
                                      for names, values, owner in parts.values() if not owner)]
        if not shown:
            return tid
        return ", ".join(shown[:3]) + (f" +{len(shown) - 3}" if len(shown) > 3 else "")

    def write(self, db: sqlite3.Connection, tables: dict) -> None:
        """Fill the column Conversation of every message artifact, by Thread ID."""
        if not self.threads:
            return
        db.execute("CREATE TEMP TABLE arca_conv (tbl TEXT, tid TEXT, label TEXT, PRIMARY KEY (tbl, tid))")
        db.executemany("INSERT INTO arca_conv VALUES (?,?,?)",
                       ((tables[k][0], tid, self.label(tid, *v)) for (k, tid), v in self.threads.items()))
        for t in sorted({tables[k][0] for k, _ in self.threads}):
            db.execute(f"UPDATE {q(t)} SET conversation = (SELECT label FROM arca_conv WHERE tbl = ? "
                       f"AND tid = {q(t)}.thread_id) WHERE thread_id IS NOT NULL", (t,))
        db.execute("DROP TABLE arca_conv")


def hms(seconds) -> str | None:
    if seconds is None:
        return None
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


class LavaWriter:
    def __init__(self, out: Path, param_input: str):
        out.mkdir(parents=True, exist_ok=False)
        (out / "media").mkdir()
        self.out = out
        self.db = sqlite3.connect(out / "_lava_artifacts.db")
        self.db.executescript(LAVA_DDL)
        self.data = {"lava_schema_version": 2,
                     "parser_info": {"leapp_name": NAME, "leapp_version": VERSION, "leapp_mode": "CLI",
                                     "package": "Source code", "OS": platform.platform(),
                                     "architecture": platform.machine(),
                                     "start_timestamp": int(time.time())},
                     "param_input": param_input, "param_output": str(out), "param_type": "arca",
                     "param_profile": None, "profile_used": False, "case_data": {},
                     "processing_status": "In Progress", "lava_db_name": "_lava_artifacts.db", "modules": [],
                     "artifacts": OrderedDict(), "meta": {"modules": []}}
        self.media_items: set[str] = set()

    def create_table(self, table: str, columns: list) -> list[str]:
        """Table with the sanitized column names; returns them."""
        cols = []
        for c in columns:
            cname, ctype = (c if isinstance(c, tuple) else (c, None))
            cols.append(f"{q(sanitize_sql_name(cname))} {SQL_TYPE.get(ctype, 'TEXT')}")
        self.db.execute(f"CREATE TABLE {q(table)} ({', '.join(cols)})")
        return [sanitize_sql_name(c[0] if isinstance(c, tuple) else c) for c in columns]

    def artifact(self, category: str, module: str, name: str, table: str, columns: list,
                 data_views: dict | None = None, description: str = "") -> None:
        """The artifact's entry in _lava_data.lava for an existing table."""
        column_map, object_columns = {}, {}
        for c in columns:
            cname, ctype = (c if isinstance(c, tuple) else (c, None))
            s = sanitize_sql_name(cname)
            column_map[s] = cname
            if ctype:
                object_columns[s] = ctype
        art = {"artifact_key": table, "name": name, "tablename": table, "module": module, "column_map": column_map}
        if object_columns:
            art["object_columns"] = [{"name": k, "type": v} for k, v in object_columns.items()]
        if data_views:
            names = [c[0] if isinstance(c, tuple) else c for c in columns]
            conv = {k: (sanitize_sql_name(v) if k not in ("directionSentValue", "sentMessageStaticLabel") and v in names
                        else v) for k, v in data_views["conversation"].items()}
            art["data_views"] = {"conversation": conv}
        self.data["artifacts"].setdefault(category, []).append(art)
        mod = next((m for m in self.data["meta"]["modules"] if m["module_name"] == module), None)
        if not mod:
            mod = {"module_name": module, "module_filename": f"{NAME}.py", "artifacts": []}
            self.data["meta"]["modules"].append(mod)
        mod["artifacts"].append({"artifact_key": table, "tablename": table, "name": name, "description": description,
                                 "author": NAME, "created_date": "", "last_updated_date": "", "notes": "",
                                 "category": category})

    def insert(self, table: str, ncols: int, rows: list) -> None:
        # Booleans as the text Python prints ("True"/"False"), as lavafuncs._python_text stores them.
        rows = [[("True" if v else "False") if isinstance(v, bool) else v for v in row] for row in rows]
        self.db.executemany(f"INSERT INTO {q(table)} VALUES ({','.join('?' * ncols)})", rows)

    def finish(self, counts: dict[str, int]) -> None:
        """counts: rows per table."""
        for arts in self.data["artifacts"].values():
            for art in arts:
                art["record_count"] = counts.get(art["tablename"], 0)
        for module in sorted({a["module"] for arts in self.data["artifacts"].values() for a in arts}):
            self.data["modules"].append({"module_name": module, "module_status": "Complete"})
        self.data["artifacts"] = OrderedDict(sorted(self.data["artifacts"].items()))
        for category in self.data["artifacts"]:
            self.data["artifacts"][category].sort(key=lambda a: (a["name"], a["tablename"]))
        self.data["processing_status"] = "Complete"
        self.data["parser_info"]["end_timestamp"] = int(time.time())
        (self.out / "_lava_data.lava").write_text(json.dumps(self.data, indent=4), encoding="utf-8")
        self.db.commit()
        self.db.close()


RECORDS_RE = re.compile(r"^records(-[0-9]{3})?\.jsonl$")


class ArcaPackage:
    """Read-only access to a package from its containers alone (no index needed)."""

    def __init__(self, pkg: Path):
        self.pkg = pkg
        self.manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
        self.segments = [c["name"] for run in self.manifest["runs"] for c in run["containers"]]
        # device of a record: its device_id, or the only device of its run (spec 3); shown with its label
        self.devices = {d["device_id"]: d for run in self.manifest["runs"] for d in run.get("devices") or ()}
        self.only_device = {run["run_id"]: run["devices"][0]["device_id"] for run in self.manifest["runs"]
                            if len(run.get("devices") or ()) == 1}
        self.zips: dict[str, zipfile.ZipFile] = {}
        self.file_segment: dict[str, str] = {}
        for seg in self.segments:
            for name in self.zip(seg).namelist():
                if name.startswith("files/"):
                    self.file_segment.setdefault(name[6:], seg)

    def zip(self, seg: str) -> zipfile.ZipFile:
        z = self.zips.get(seg)
        if z is None:
            z = self.zips[seg] = zipfile.ZipFile(self.pkg / seg)
        return z

    def open_file(self, sha: str):
        seg = self.file_segment.get(sha)
        return self.zip(seg).open(f"files/{sha}") if seg else None

    def _lines(self, match):
        for seg in self.segments:
            z = self.zip(seg)
            for name in sorted(n for n in z.namelist() if match(n)):
                with z.open(name) as f:
                    for line in f:
                        if line.strip():
                            yield json.loads(line)

    def records(self):
        """Every record of every run, in container order."""
        return self._lines(RECORDS_RE.match)

    def file_names(self):
        """Every files.jsonl line of every run."""
        return self._lines(lambda n: n == "files.jsonl")


class FileNames:
    """files.jsonl lines in a temporary SQLite file next to the output, so memory stays flat for millions of files."""

    def __init__(self, path: Path, lines):
        self.path = path
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode = OFF")
        self.db.execute("PRAGMA synchronous = OFF")
        self.db.execute("CREATE TABLE n (seq INTEGER PRIMARY KEY, sha256 TEXT, path TEXT, name TEXT, mime TEXT, "
                        "created TEXT, modified TEXT)")
        batch = []
        for x in lines:
            times = {t.get("role"): t.get("utc") for t in x.get("times") or ()}
            batch.append((x["sha256"], x.get("original_path"), x.get("name"), x.get("mime"), times.get("created"),
                          times.get("modified")))
            if len(batch) >= 5000:
                self.db.executemany("INSERT INTO n(sha256, path, name, mime, created, modified) VALUES (?,?,?,?,?,?)",
                                    batch)
                batch = []
        self.db.executemany("INSERT INTO n(sha256, path, name, mime, created, modified) VALUES (?,?,?,?,?,?)", batch)
        self.db.execute("CREATE INDEX n_sha ON n(sha256)")
        self.db.execute("CREATE TABLE ref (sha256 TEXT PRIMARY KEY)")   # files that exported records refer to

    def first(self, sha: str):
        return self.db.execute("SELECT name, path, mime, created, modified FROM n WHERE sha256=? ORDER BY seq LIMIT 1",
                               (sha,)).fetchone()

    def referenced(self, shas) -> None:
        """Remember files that an exported record refers to."""
        self.db.executemany("INSERT OR IGNORE INTO ref VALUES (?)", ((s,) for s in shas if s))

    def paths(self, only_referenced: bool):
        """(path or name, sha256) of every file name, or only of the files exported records refer to."""
        where = " WHERE sha256 IN (SELECT sha256 FROM ref)" if only_referenced else ""
        return self.db.execute(f"SELECT coalesce(path, name), sha256 FROM n{where} ORDER BY seq")

    def close(self):
        self.db.close()
        self.path.unlink()


def flat(rec: dict, pkg: "ArcaPackage") -> dict:
    """The fields the exporter uses, in a compact shape."""
    prov = rec.get("provenance") or {}
    dev_id = rec.get("device_id") or pkg.only_device.get(rec.get("run_id"))
    dev = pkg.devices.get(dev_id) or {}
    return {"record_id": rec["record_id"], "type": rec.get("type"), "run_id": rec.get("run_id"), "device_id": dev_id,
            "device": (f"{dev.get('label')} ({dev_id})" if dev.get("label") else dev_id), "text": rec.get("text"),
            "attrs": rec.get("attrs") or {}, "raw": rec.get("raw"), "tool": prov.get("tool"),
            "lava": {k: v for k, v in prov.items() if k.startswith("x-lava.")},   # same-tool exception, rule 1
            "locator": rec.get("locator"),
            "parties": [(p.get("role"), p.get("value"), p.get("display_name"), p.get("is_self"), p.get("kind"),
                         p.get("value_norm")) for p in rec.get("parties") or ()],
            "times": [(t.get("role"), t.get("utc")) for t in rec.get("times") or ()],
            "files": [(f.get("sha256"), f.get("role")) for f in rec.get("files") or ()],
            "missing_files": rec.get("missing_files") or []}


def app_shown(a: dict) -> str | None:
    """The app of a record as one cell: display name, else service, else package id."""
    return next(filter(None, map(_text, (a.get("app_name"), a.get("service"), a.get("app")))), None)


def export(pkg_path: Path, out: Path, sel: selection.Selection | None = None, media: bool = True,
           file_list: bool = True, progress=print, operator: str | None = None, target_description: str | None = None,
           journal_writer: str | None = None, categories: Path = CATEGORIES) -> dict:
    t0 = time.time()
    sel = sel or selection.Selection()
    pkg = ArcaPackage(pkg_path)
    lw = LavaWriter(out, str(pkg_path))
    names = FileNames(out / ".arca-file-names.sqlite", pkg.file_names())
    trail = ExportTrail(names.db)   # what is exported, for the receipt (spec 7)
    lw.data["case_data"] = {"ARCA package": pkg.manifest.get("title"), "ARCA package id": pkg.manifest.get("package_id")}
    placement = Placement(load_categories(categories))
    counts: dict[str, int] = {}                             # artifact key -> rows
    tables: dict[str, tuple[str, list[str], list]] = {}    # artifact key -> (table, column names, columns)
    stats = {"media_files": 0, "media_bytes": 0}

    def table_for(k: str, columns: list) -> str:
        if k not in tables:
            t = f"_arca_artifact_{len(tables):05d}"   # renamed at the end, when the artifact name is known
            cols = columns + PROVENANCE_COLS
            tables[k] = (t, lw.create_table(t, cols), cols)
        return k

    def media_cell(r: dict, k: str):
        """LAVA media cell for all files of a record: one reference id, or a JSON list of ids."""
        refs = [x for x in (media_ref(sha, k, f"arca_{r['type']}") for sha, _role in r["files"]) if x]
        return (refs[0] if len(refs) == 1 else json.dumps(refs)) if refs else None

    def media_ref(sha: str, k: str, module: str) -> str | None:
        if not media:
            return None
        name, src_path, mime, created, modified = names.first(sha) or (sha, None, None, None, None)
        fh = pkg.open_file(sha)
        if fh is None:
            return None
        h = hashlib.sha1()
        ext = os.path.splitext(name)[1][:5]
        tmp = out / "media" / f".{sha}.part"
        with fh, open(tmp, "wb") as dst:
            for block in iter(lambda: fh.read(CHUNK), b""):
                h.update(block)
                dst.write(block)
                stats["media_bytes"] += len(block)
        media_id = h.hexdigest()
        data_path = out / "media" / f"{media_id}{ext}"
        if media_id in lw.media_items:
            tmp.unlink()
        else:
            os.replace(tmp, data_path)
            lw.db.execute("INSERT OR IGNORE INTO _lava_media_items VALUES (?,?,?,?,?,?,?,?)",
                          (media_id, src_path, f"media/{media_id}{ext}", mime or mimetypes.guess_type(name)[0],
                           "not parsed yet", unix(created) or 0, unix(modified) or 0, 0))
            lw.media_items.add(media_id)
            stats["media_files"] += 1
        trail.file(sha)
        ref = hashlib.sha1(f"{media_id}-{k}-{name}".encode()).hexdigest()
        lw.db.execute("INSERT OR IGNORE INTO _lava_media_references VALUES (?,?,?,?,?)",
                      (ref, media_id, module, k, name))   # artifact_name: the key until the name is known
        return ref

    def prov(r):
        return [missing_text(r["missing_files"]), r["device"], r["tool"], r["attrs"].get("source_artifact"),
                r["locator"], r["record_id"]]

    buffers: dict[str, list] = {}
    conversations = Conversations()

    def add(k: str, row: list):
        t, cols, _ = tables[k]
        buffers.setdefault(k, []).append(row)
        counts[k] = counts.get(k, 0) + 1
        if len(buffers[k]) >= 5000:
            lw.insert(t, len(cols), buffers.pop(k))

    def x_attrs(a: dict) -> str | None:
        x = {k: v for k, v in a.items() if k.startswith("x-")}
        return json.dumps(x, ensure_ascii=False) if x else None

    def do_message(r, k):
        a = r["attrs"]
        table_for(k, MESSAGE_COLS)
        role, utc = pick_time(r["times"])
        read = next((u for ro, u in r["times"] if ro == "read"), None)
        frm = next((p for p in r["parties"] if p[0] == "from"), None)
        to, cc, bcc = ([p[1] for p in r["parties"] if p[0] == prole] for prole in ("to", "cc", "bcc"))
        thread = a.get("thread") or {}
        conversations.add(k, thread, r["parties"])   # Conversation is filled in at the end, per thread
        add(k, [unix(utc), role, a.get("direction"), frm[1] if frm else None, frm[2] if frm else None,
                ", ".join(to) or None, ", ".join(cc) or None, ", ".join(bcc) or None, a.get("subject"),
                r["text"], thread.get("id"), thread.get("label"), None, a.get("status"),
                unix(read), a.get("deleted"), media_cell(r, k), a.get("service"), a.get("app_name")] + prov(r))

    def do_call(r, k):
        a = r["attrs"]
        table_for(k, CALL_COLS)
        role, utc = pick_time(r["times"])
        other = next((p for p in r["parties"] if not p[3]), None) or (r["parties"][0] if r["parties"] else None)
        add(k, [unix(utc), role, a.get("direction"), other[1] if other else None, other[2] if other else None,
                hms(a.get("duration_s")), a.get("status"), a.get("media"), a.get("service"), a.get("app_name"),
                a.get("deleted"), r["text"], media_cell(r, k)] + prov(r))

    def do_contact(r, k):
        a = r["attrs"]
        table_for(k, CONTACT_COLS)
        times = {ro: u for ro, u in r["times"]}
        ids = lambda kinds: ", ".join(p[1] for p in r["parties"] if p[0] == "contact" and p[4] in kinds) or None
        add(k, [a.get("name"), ids({"phone"}), ids({"email"}), ids({"user_id", "handle", "name", "other"}),
                unix(times.get("created")), unix(times.get("modified")), a.get("account"),
                a.get("deleted"), media_cell(r, k)] + prov(r))

    def do_location(r, k):
        a = r["attrs"]
        table_for(k, LOCATION_COLS)
        role, utc = pick_time(r["times"])
        add(k, [unix(utc), role, a.get("latitude"), a.get("longitude"), a.get("label"), a.get("deleted"),
                json.dumps({k_: v for k_, v in a.items() if k_.startswith("x-")}, ensure_ascii=False),
                media_cell(r, k)] + prov(r))

    def do_web(r, k):
        a = r["attrs"]
        table_for(k, WEB_COLS)
        role, utc = pick_time(r["times"])
        add(k, [unix(utc), role, a.get("url"), a.get("title"), a.get("scope"), a.get("browser"),
                a.get("visit_count"), a.get("typed_count"), a.get("typed"), a.get("hidden"),
                a.get("transition"), a.get("duration_s"), a.get("from_url"), a.get("deleted"),
                x_attrs(a), media_cell(r, k)] + prov(r))

    def do_app_usage(r, k):
        a = r["attrs"]
        table_for(k, APP_USAGE_COLS)
        role, utc = pick_time(r["times"])
        add(k, [unix(utc), role, a.get("app"), a.get("app_name"), a.get("activity"),
                a.get("activity_as_stored"), a.get("duration_s"), a.get("launch_count"), a.get("period"),
                a.get("component"), a.get("user"), a.get("deleted"), x_attrs(a), media_cell(r, k)] + prov(r))

    def do_other(r, k):
        """Records of type other, and of every type without a layout of its own."""
        a = r["attrs"]
        table_for(k, OTHER_COLS)
        role, utc = pick_time(r["times"])
        parties = "\n".join(f"{p[0]}: {p[1]}" + (f" ({p[2]})" if p[2] else "") for p in r["parties"]) or None
        add(k, [unix(utc), role, app_shown(a), json.dumps(r["times"], ensure_ascii=False), r["text"], parties,
                json.dumps(a, ensure_ascii=False), json.dumps(r["raw"], ensure_ascii=False, sort_keys=True),
                media_cell(r, k)] + prov(r))

    handlers = {"message": do_message, "call": do_call, "contact": do_contact, "location": do_location,
                "web_visit": do_web, "app_usage": do_app_usage, "other": do_other,
                "media": do_other, "event": do_other, "log_entry": do_other, "finding": do_other}
    skipped: dict[str, int] = {}
    for rec in pkg.records():   # one pass over all containers
        if not sel.matches(rec):
            continue
        h = handlers.get(rec.get("type"))
        if h is None:
            skipped[rec.get("type")] = skipped.get(rec.get("type"), 0) + 1
            continue
        fr = flat(rec, pkg)
        trail.record(fr)
        names.referenced(sha for sha, _role in fr["files"])
        h(fr, placement.key(fr["type"], fr["attrs"], fr["lava"]))
    for k, rows in buffers.items():
        t, cols, _ = tables[k]
        lw.insert(t, len(cols), rows)
    conversations.write(lw.db, tables)
    final_tables = name_artifacts(lw, placement, tables)
    if file_list:   # stored file names, as the LEAPPs list the files they found; with a selection only exported ones
        lw.db.executemany("INSERT INTO _file_path_list(file_path, sha256, kind) VALUES (?,?,'file')",
                          names.paths(only_referenced=sel.active))
    lw.finish({final_tables[k]: n for k, n in counts.items()})
    criteria = dict(sel.criteria() or {}, media=media)
    receipt = write_receipt(pkg, out, trail, operator=operator, target_description=target_description,
                            criteria=criteria)
    names.close()
    if journal_writer:
        append_export_event(pkg_path, journal_writer, operator or "unknown", receipt)
    stats.update(rows=sum(counts.values()), artifacts=len(tables), skipped_types=skipped,
                 selection=sel.report(), receipt_id=receipt["receipt_id"], total_s=round(time.time() - t0, 1))
    return stats


def name_artifacts(lw: "LavaWriter", placement: Placement, tables: dict) -> dict[str, str]:
    """Final artifact names, categories and table names once all records are read; returns key -> table name.
    Table names come from the artifact name (sanitize_sql_name); where two artifacts would get the same table, the later
    one (by category, name and key) gets a number."""
    placed = sorted((*placement.place(k), k) for k in tables)
    used = {t for t, _, _ in tables.values()}
    final: dict[str, str] = {}
    taken: set[str] = set()
    for category, name, k in placed:
        base = sanitize_sql_name(name) or "artifact"
        table, n = base, 1
        while table in taken or (table in used and table != tables[k][0]):
            n += 1
            table = f"{base}_{n}"
        taken.add(table)
        final[k] = table
        tmp, _cols, columns = tables[k]
        lw.db.execute(f"ALTER TABLE {q(tmp)} RENAME TO {q(table)}")
        lw.db.execute("UPDATE _lava_media_references SET artifact_name = ? WHERE artifact_name = ?", (name, k))
        rtype = k.split("|", 1)[0]
        lw.artifact(category, f"arca_{rtype}", name, table, columns,
                    {"conversation": CONVERSATION_VIEW} if rtype == "message" else None,
                    f"ARCA records of type {rtype}, exported from an ARCA package by {NAME}; not the output of a "
                    f"LEAPP module. Source artifact and tool of every row are in the columns Source Artifact and "
                    f"Source Tool.")
    return final


RECEIPT_NAME, RECORD_LIST_NAME = "arca-export-receipt.json", "arca-export-records.txt"


class ExportTrail:
    """Exported record ids and files per (run, device), kept in the temporary SQLite file, not in memory."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.execute("CREATE TABLE exp_rec (record_id TEXT, run_id TEXT, device_id TEXT)")
        db.execute("CREATE TABLE exp_file (run_id TEXT, device_id TEXT, sha256 TEXT, "
                   "PRIMARY KEY (run_id, device_id, sha256))")
        self.current = (None, None)
        self.rows: list = []

    def record(self, r: dict) -> None:
        self.current = (r["run_id"], r["device_id"])
        self.rows.append((r["record_id"], *self.current))
        if len(self.rows) >= 5000:
            self.flush()

    def file(self, sha: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO exp_file VALUES (?,?,?)", (*self.current, sha))

    def flush(self) -> None:
        self.db.executemany("INSERT INTO exp_rec VALUES (?,?,?)", self.rows)
        self.rows = []


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def write_receipt(pkg: "ArcaPackage", out: Path, trail: ExportTrail, operator=None, target_description=None,
                  criteria=None) -> dict:
    """Export receipt (arca-spec section 7, export-receipt.schema.json) next to the output."""
    from ..canon import canon
    from ..writer import uuid7, utc_now
    trail.flush()
    db = trail.db
    h = hashlib.sha256()
    with open(out / RECORD_LIST_NAME, "w", encoding="utf-8", newline="\n") as f:
        for (rid,) in db.execute("SELECT record_id FROM exp_rec ORDER BY record_id"):
            f.write(rid + "\n")
            h.update((rid + "\n").encode())
    runs = {r["run_id"]: r for r in pkg.manifest["runs"]}
    files_per = dict(((run, dev), n) for run, dev, n in
                     db.execute("SELECT run_id, device_id, count(*) FROM exp_file GROUP BY run_id, device_id"))
    sources = []
    for run_id, dev_id, n in db.execute("SELECT run_id, device_id, count(*) FROM exp_rec GROUP BY run_id, device_id "
                                        "ORDER BY run_id, device_id"):
        dev = pkg.devices.get(dev_id) or {}
        run = runs.get(run_id) or {}
        sources.append({"run_id": run_id, "device_id": dev_id, "evidence_ref": dev.get("evidence_ref"),
                        "parent_device_id": dev.get("parent_device_id"), "records": n,
                        "files": files_per.get((run_id, dev_id), 0),
                        "inputs": [{"name": i["name"], "sha256": i["sha256"]} for i in run.get("inputs") or ()]})
    skip = {RECEIPT_NAME, RECORD_LIST_NAME, ".arca-file-names.sqlite"}
    outputs = [{"path": p.relative_to(out).as_posix(), "size": p.stat().st_size, "sha256": _sha256_file(p)}
               for p in sorted(out.rglob("*")) if p.is_file() and p.relative_to(out).as_posix() not in skip]
    receipt = {"format": "arca-export-receipt", "format_version": "0.1", "receipt_id": uuid7(),
               "package_id": pkg.manifest["package_id"], "package_title": pkg.manifest.get("title"),
               "package_entry_hash": pkg.manifest["runs"][-1]["entry_hash"], "exported_utc": utc_now(),
               "operator": operator, "exporter": {"name": NAME, "version": VERSION},
               "target": {"format": "lava", "format_version": "2", "description": target_description},
               "selection": {"records": sum(s["records"] for s in sources),
                             "files": db.execute("SELECT count(DISTINCT sha256) FROM exp_file").fetchone()[0],
                             "criteria": criteria, "record_list": {"name": RECORD_LIST_NAME, "sha256": h.hexdigest()}},
               "sources": sources, "outputs": outputs}
    (out / RECEIPT_NAME).write_text(canon(receipt) + "\n", encoding="utf-8")
    return receipt


def append_export_event(pkg_path: Path, writer_id: str, author: str, receipt: dict) -> None:
    """export.done journal event with the receipt as payload (arca-spec 7). The journal is the only part of a
    package that may change after creation, and only by appending to this writer's own file."""
    from ..canon import sha256_canon
    from ..writer import uuid7, utc_now
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", writer_id):
        raise ValueError(f"writer id {writer_id!r} is not a valid journal file name")
    folder = pkg_path / "journal"
    folder.mkdir(exist_ok=True)
    path = folder / f"{writer_id}.jsonl"
    seq, prev = 1, None
    if path.exists():
        last = None
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    last = json.loads(line)
        if last:
            seq, prev = last["seq"] + 1, last["hash"]
    event = {"event_id": uuid7(), "package_id": receipt["package_id"], "writer_id": writer_id, "seq": seq,
             "author": author, "ts_utc": utc_now(), "kind": "export.done", "target": {"export": receipt["receipt_id"]},
             "payload": receipt, "visibility": "all", "prev_hash": prev}
    event["hash"] = sha256_canon(event)
    from ..canon import canon
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(canon(event) + "\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ARCA package -> LAVA output folder")
    ap.add_argument("package", type=Path)
    ap.add_argument("out", type=Path)
    selection.add_arguments(ap)
    ap.add_argument("--no-media", action="store_true")
    ap.add_argument("--no-file-list", action="store_true")
    ap.add_argument("--operator", help="who exports; goes into the export receipt")
    ap.add_argument("--target-description", help="free text for the receipt, e.g. where the output is handed over")
    ap.add_argument("--journal-writer", metavar="WRITER_ID",
                    help="also append an export.done event with the receipt to journal/<WRITER_ID>.jsonl of the package")
    a = ap.parse_args(argv)
    try:
        sel = selection.Selection.from_args(a)
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    stats = export(a.package, a.out, sel, not a.no_media, not a.no_file_list, operator=a.operator,
                   target_description=a.target_description, journal_writer=a.journal_writer)
    print(json.dumps(stats, indent=2))
    for line in sel.report():
        print(line, file=sys.stderr)
    return 1 if sel.not_found() else 0


if __name__ == "__main__":
    sys.exit(main())
