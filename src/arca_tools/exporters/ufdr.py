# SPDX-License-Identifier: Apache-2.0
"""ARCA v0.1 package -> UFDR container (report.xml plus files), for programs that read Cellebrite UFDR reports.

Usage: arca-export-ufdr <package.arca> <out folder> [--name NAME] [--types TYPE,TYPE]
                             [--app NAME] [--artifact NAME] [--files all|referenced|none] [--operator NAME]
                             [--target-description TEXT]

The result is a CONVERTED file, not a Cellebrite extraction, and says so: in the project name, in the name of every
extraction and in the "Additional Fields" metadata. The package is only read.

Output folder:
- <name>.ufdr                 the container
- arca-export-ufdr-map.jsonl  one line per exported record: UFDR model id -> ARCA record id, tool, locator, how it was
                              mapped, and the names of attributes that have no place in the UFDR model
- arca-export-receipt.json, arca-export-records.txt  export receipt (arca-spec section 7)

UFDR is a proprietary format without public documentation. Structure used (checked 2026-12-24):
- UFADE (github.com/prosch88/UFADE, commit b7c286c, GPL-3.0; facts only, no code taken) writes UFDR files that it
  describes as viewable in Cellebrite Reader: reportVersion 5.0.0.0, no DbData folder, order of the sections
  sourceExtractions, caseInformation, metadata, taggedFiles, decodedData, extraInfos, and the attributes of <file>,
  <item> and <model>. It writes no chats, calls or contacts.
- UFEDLib (github.com/SEilers/UFEDLib, commit df2b125) and IPED UfedXmlReader.java: names of models and fields. UFEDLib
  expects DbData/database.db from reportVersion 8.5 on. This exporter writes 5.0.0.0 and no database.

Two ways a record becomes a model (arca-spec section 8):
- "raw", only for data that came from a UFDR: `raw` holds the UFED model, from report.xml or from database.db. The
  content of every record is checked (is_model, is_file); if the structure is not the expected one, the record is
  mapped like any other. Restored from raw: all fields and nested models, ids, deleted_state, decoding_confidence and
  source_index of a model; attributes and metadata items of a tagged file. extractionId is renumbered. Not restored:
  the order between fields, modelFields and multiModelFields; the link from a model to its RelatedModels (they are
  written as models of their own); what only database.db has (key "db"; its table DeviceInfoEntries is the metadata
  section "Device Info" of report.xml). Values from database.db get the types and
  the time format of report.xml.
  A message with x-ufed.embedded_only (a copy shown inside the message that quotes it) is never written as a sent
  message. It goes back into the message named by x-ufed.embedded_in_model_id. Without that link (database.db has none)
  or if that message is not exported, it is left out and counted as "embedded message" in skipped_types.
  Files that UFED lists only as related to another file (<RelatedNodes>) are written again without their Local Path,
  because their content is not in the package.
- "mapped", every other source and the fallback: common fields only.
    message     InstantMessage inside a Chat per thread; without a thread a top-level InstantMessage; service email ->
                Email. Participants of a mapped chat are the parties seen in its messages.
    call        Call          contact  Contact       location   Location
    web_visit   VisitedPage   log_entry  LogEntry
    app_usage   AppsUsageLog for one state change (APP_ACTION), else ApplicationUsage
    event       notification -> Notification, connectivity -> DeviceConnectivity, search -> SearchedItem,
                download -> FileDownload, power and device_state -> DeviceEvent
    media       no model: UFED shows media as tagged files, so the metadata goes to the <file> entry
Records without a counterpart (other, finding, events of other categories, media without content) are left out and
counted (`skipped_types` in the output and in the receipt). Nothing is put into a model that only looks similar.

Rules for mapped records:
- A record is shown the way UFED shows such data; the viewing program decides where it lists it.
- TimeStamp takes the first time with a UTC value in the order of TIME_ROLES, and only without one of these the first
  time with a producer-specific role; the role is written to the map file. Times without a UTC value are left out,
  because UFDR timestamps carry an offset; they are counted and named in not_in_ufdr of their record in the map file
  as "time:<role> (no UTC)". Times of files.jsonl lines without UTC are only counted.
- Source is app_name, else the service or browser, else the app, else the artifact name of the source tool.
- Fields with a fixed list of words in UFED (enumerations) are only written when the word is known; other words are
  listed in the map file. It is not known how Cellebrite programs react to a word they do not know.
- IsPhoneOwner comes from is_self, for the sender otherwise from the direction; left out if neither says so.
- sources (where in the evidence the record was read from, arca-spec 6.5), for raw and mapped records alike: one
  <extraInfo type="model" id=<model id>> with a <nodeInfo> per file: id (of the tagged file with that path, if there is
  one), name, path, tableName (several with a comma) and offset; empty if not stated. Attributes as seen in a real
  report.xml 8.5 (2026-12-25). Entries with the same path and offset are one <nodeInfo>. UFED has no place for the row,
  the position in words and an entry without a path; they are named in not_in_ufdr of the map file (sources.row,
  sources.position, sources without path). For media the path of the tagged file says it; anything else is named there.
- missing_files (named by the source, not delivered) become an Attachment without file_id.
- deleted true/false/null -> deleted_state Deleted/Intact/Unknown. decoding_confidence is left out: the source made no
  such statement.
- extractionType is always AdvancedLogical, the value UFADE writes; it says nothing about how the data was acquired.
Characters that XML 1.0 does not allow are replaced by U+FFFD and counted.

Not verified here: how Cellebrite Reader, Physical Analyzer and Pathfinder show the result.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import sqlite3
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

from arca_tools import selection as sel_module
from arca_tools.exporters.lava import (CHUNK, RECEIPT_NAME, RECORD_LIST_NAME, ArcaPackage, ExportTrail,
                                       write_receipt)

NAME, VERSION = "arca-to-ufdr", "0.2.2"   # 0.2.0: sources[] as extraInfos
# files.jsonl line of a files[] entry: the same content can be at several places, so the line with the path of the entry
# comes first (an entry without a path: a line without one)
OWN_LINE = "WHERE sha256=? ORDER BY run_id<>?, json_extract(line, '$.original_path') IS NOT ?, {} seq LIMIT 1"
NS = "http://pa.cellebrite.com/report/2.0"
REPORT_VERSION = "5.0.0.0"
EXTRACTION_TYPE = "AdvancedLogical"
MAP_NAME = "arca-export-ufdr-map.jsonl"
NOTICE = "Converted from an ARCA package. This is not an original Cellebrite extraction or report."
UUID_NS = uuid.UUID("6f0c0f5e-3c0b-5f0e-9d5b-0d9d6c1a7a11")   # fixed, so that ids are the same on every export

# Common time roles for TimeStamp / LastVisited / StartTime; roles of a producer (x-...) only if none of these is there
TIME_ROLES = {
    "message": ["message", "sent", "received"], "call": ["start", "connected"], "location": ["recorded", "start"],
    "web_visit": ["visited", "last_visited", "recorded"], "log_entry": ["logged", "occurred", "recorded"],
    "event": ["start", "occurred", "logged", "recorded"], "app_usage": ["start", "occurred"],
}
# ARCA words -> UFED words; every UFED word here was seen in a real report.xml 8.5 or is written by UFADE/UFEDLib
STATUS = {"read": "Read", "sent": "Sent", "delivered": "Delivered"}
CALL_STATUS = {"missed": "Missed", "rejected": "Rejected", "answered": "Established"}
APP_ACTION = {"launch": "Launch", "foreground": "BringToFocus", "background": "SendToBackground", "stop": "Close"}
EVENT_MODELS = {"notification": "Notification", "connectivity": "DeviceConnectivity", "search": "SearchedItem",
                "download": "FileDownload", "power": "DeviceEvent", "device_state": "DeviceEvent"}
MODELS = {"call": "Call", "contact": "Contact", "location": "Location", "web_visit": "VisitedPage",
          "log_entry": "LogEntry"}
MEDIA_TAGS = {"image": "Image", "video": "Video", "audio": "Audio", "document": "Document"}
# Enumerations of report.xml: (model type, field) -> type name, and the words known for free text of other tools
WORD_TYPES = {("Call", "Direction"): "ModelDirections", ("Call", "Status"): "TelephonyCallStatus",
              ("InstantMessage", "Status"): "MessageStatus", ("Email", "Status"): "MessageStatus",
              ("Notification", "Status"): "MessageStatus", ("InstantMessage", "Type"): "InstantMessageType",
              ("Chat", "ChatType"): "ChatType", ("Party", "Role"): "PartyRole", ("Email", "Priority"): "MailPriority",
              ("AppsUsageLog", "Action"): "AppAction", ("Notification", "Type"): "NotificationType",
              ("DeviceConnectivity", "ConnectivityMethod"): "ConnectivityMethod",
              ("DeviceConnectivity", "ConnectivityNature"): "ConnectivityNature",
              ("DeviceConnectivity", "DeviceType"): "DeviceType", ("SearchedItem", "Origin"): "SearchItemOrigin",
              ("DeviceEvent", "EventType"): "DeviceEventTypes", ("FileDownload", "DownloadState"): "FileDownloadState"}
WORDS = {"MessageStatus": ("Default", "Read", "Unread", "Sent", "Delivered"),
         "ConnectivityMethod": ("Bluetooth", "WiFi"), "ConnectivityNature": ("Paired", "Detected"),
         "DeviceEventTypes": ("DeviceLockStatus", "PowerEvent"), "FileDownloadState": ("Canceled",)}
# PostgreSQL types of database.db -> types of report.xml
DB_TYPES = {"boolean": "Boolean", "interval": "TimeSpan", "double precision": "Double", "real": "Double",
            "smallint": "Int32", "integer": "Int32", "bigint": "Int64", "TimeStamp": "TimeStamp"}
DB_TIME = re.compile(r"(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)(?:\.(\d+))?")
DB_ATTRS = {"dedup_hash", "source_index", "name"}   # of a file entry read from database.db, not in report.xml
ENTRY_TYPE = {"phone": "PhoneNumber", "email": "EmailAddress"}   # everything else -> UserID
FILE_TIMES = {"created": "CreationTime", "modified": "ModifyTime", "accessed": "AccessTime"}
# Metadata items of a <file> that are in section MetaData, the others in File (UFADE; real report.xml 8.5 for the path)
METADATA_ITEMS = ("EXIF", "Exif", "MetaData", "CoreFileSystem")
CASE_FIELDS = {"case_number": ("Case number", "CaseNumber"), "case_name": ("Case name", "CaseName"),
               "examiner_name": ("Examiner name", "ExaminerName")}
# type attribute of modelField/multiModelField where it differs from the type of the models inside
CONTAINER_TYPES = {"Entries": "ContactEntry"}
CATEGORY_EXT = {
    "Database": {".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm"},
    "Archives": {".zip", ".tar", ".gz", ".7z", ".rar"},
    "Document": {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".rtf"},
    "Text": {".txt", ".csv", ".log", ".md"}, "Configuration": {".plist", ".xml", ".json"},
    "Application": {".apk", ".ipa"},
}
ATTR_ESCAPES = str.maketrans({'"': "&quot;", "\n": "&#10;", "\t": "&#9;"})
BAD_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
XML_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
BAD_NAME = re.compile(r'[\x00-\x1f<>:"/\\|?*]')


def new_id(*parts) -> str:
    return str(uuid.uuid5(UUID_NS, "\x00".join(str(p) for p in parts)))


class Xml:
    """Escaping that also deals with characters XML 1.0 cannot hold."""

    def __init__(self):
        self.replaced = 0

    def clean(self, s) -> str:
        s, n = BAD_XML.subn("\ufffd", str(s))
        self.replaced += n
        return s

    def text(self, s) -> str:
        return (self.clean(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\r", "&#13;"))

    def cdata(self, s) -> str:
        """Text in CDATA, as UFED writes item values; "]]>" is split over two sections. A carriage return would be lost
        in CDATA (XML line-end handling), so such a text is escaped instead."""
        if "\r" in str(s):
            return self.text(s)
        return "<![CDATA[" + self.clean(s).replace("]]>", "]]]]><![CDATA[>") + "]]>"

    def attrs(self, d: dict) -> str:
        return "".join(f' {k}="{self.text(v).translate(ATTR_ESCAPES)}"' for k, v in d.items() if v is not None)

    def field(self, name: str, ftype: str | None, value, value_attrs: dict | None = None) -> str:
        head = "<field" + self.attrs({"name": name, "type": ftype}) + ">"
        if value is None or value == "":
            return head + "<empty /></field>"
        if ftype == "TimeStamp" and value_attrs is None:
            value_attrs = {"format": "TimeStampKnown", "formattedTimestamp": value}
        return f"{head}<value{self.attrs({'type': ftype, **(value_attrs or {})})}>{self.text(value)}</value></field>"

    def container(self, tag: str, name: str, ftype: str | None, inner: str) -> str:
        return f"<{tag}{self.attrs({'name': name, 'type': ftype})}>{inner}</{tag}>"


def ufdr_time(utc: str) -> str:
    """2026-03-01T08:00:00Z -> 2026-03-01T08:00:00.000+00:00, the form found in UFDR files."""
    base, _, frac = utc.rstrip("Z").partition(".")
    return f"{base}.{(frac or '0').ljust(3, '0')}+00:00"


def timespan(seconds) -> str:
    whole = int(seconds)
    days, rest = divmod(whole, 86400)
    frac = round((seconds - whole) * 1000)
    return (f"{days}." if days else "") + f"{rest // 3600:02d}:{rest % 3600 // 60:02d}:{rest % 60:02d}" + (
        f".{frac:03d}" if frac else "")


def known_word(kind: str, text) -> str | None:
    """The UFED word for a text of any tool, ignoring case and spaces; None if it is not a known one."""
    key = re.sub(r"[\W_]", "", str(text or "")).lower()
    return next((w for w in WORDS[kind] if w.lower() == key), None)


def db_time(text: str) -> str:
    """2026-03-01 08:00:00.5 (UTC, database.db) -> 2026-03-01T08:00:00.500+00:00; any other text stays."""
    m = DB_TIME.fullmatch(text)
    return f"{m[1]}T{m[2]}.{(m[3] or '0').ljust(3, '0')}+00:00" if m else text


# --- same-tool exception (arca-spec section 8): is `raw` really what the UFDR importer writes? ------------------------------

def _texts(d, names: bool = False) -> bool:
    """A dict of plain values; with names, its keys can be XML attribute names."""
    return isinstance(d, dict) and all(isinstance(v, (str, int, float, type(None))) for v in d.values()) and (
        not names or all(XML_NAME.fullmatch(k) for k in d))


def _lists(d, ok) -> bool:
    return isinstance(d, dict) and all(isinstance(v, list) and all(map(ok, v)) for v in d.values())


def _element(o) -> bool:
    return (isinstance(o, dict) and isinstance(o.get("tag"), str) and bool(XML_NAME.fullmatch(o["tag"]))
            and _texts(o.get("attrs"), True) and isinstance(o.get("text"), (str, type(None)))
            and all(map(_element, o.get("children") or ())))


def is_model(m) -> bool:
    """The structure of a Model dict of arca_tools.importers.ufdr (reader.py, dbreader.py), nested models included."""
    if not (isinstance(m, dict) and isinstance(m.get("type"), str) and m["type"] and _texts(m.get("attrs"), True)
            and _texts(m.get("fields")) and _texts(m.get("field_types") or {})):
        return False
    models, jumps = m.get("models") or {}, m.get("jump_targets") or []
    return (isinstance(models, dict) and all(x is None or is_model(x) for x in models.values())
            and _lists(m.get("multi_models") or {}, is_model)
            and _lists(m.get("multi_fields") or {}, lambda v: v is None or isinstance(v, str))
            and isinstance(m.get("value_attrs") or {}, dict)
            and all(_texts(v, True) for v in (m.get("value_attrs") or {}).values())
            and isinstance(jumps, list) and all(map(_texts, jumps))
            and isinstance(m.get("other") or [], list) and all(map(_element, m.get("other") or ())))


def is_file(fd) -> bool:
    """The structure of a tagged file as the UFDR importer keeps it in `raw` of a media record."""
    return (isinstance(fd, dict) and _texts(fd.get("attrs"), True) and bool(fd["attrs"].get("id"))
            and isinstance(fd.get("items"), dict)
            and _texts({(k, i): x for k, v in fd["items"].items()   # a repeated name has a list of values
                        for i, x in enumerate(v if isinstance(v, list) else [v])}))


def ufed_raw(rec: dict) -> tuple[dict | None, dict | None]:
    """(model, chat) if the record carries a complete UFED model in `raw`, else (None, None)."""
    raw, mtype = rec.get("raw"), (rec.get("attrs") or {}).get("x-ufed.model_type")
    if not mtype or not isinstance(raw, dict):
        return None, None
    model, chat = (raw.get("model"), raw.get("chat")) if "model" in raw else (raw, None)
    if not is_model(model) or model["type"] != mtype:
        return None, None
    if chat is not None and not (isinstance(chat, dict) and _texts(chat.get("attrs"), True) and chat["attrs"].get("id")
                                 and _texts(chat.get("fields"))):
        return None, None
    return model, chat


def counterpart(rec: dict) -> str | None:
    """UFED model type for a record of any source, from common fields only; None if UFED has none."""
    a, rtype = rec.get("attrs") or {}, rec.get("type")
    if rtype == "message":
        return "Email" if a.get("service") == "email" else "InstantMessage"
    if rtype == "app_usage":
        change = a.get("activity") in APP_ACTION and a.get("duration_s") is None and a.get("launch_count") is None
        return "AppsUsageLog" if change else "ApplicationUsage"
    if rtype == "event":
        if a.get("category") == "device_state" and not known_word("DeviceEventTypes", a.get("subject")):
            return None
        return EVENT_MODELS.get(a.get("category"))
    return MODELS.get(rtype)


def related_files(fd: dict) -> list[dict]:
    """The related files of a tagged file, without those whose structure is not the expected one."""
    found = fd.get("related_files")
    return [r for r in found if is_file(r) and _texts(r.get("times"))] if isinstance(found, list) else []


def device_path(path: str) -> str:
    """The path with "/" between the folders, as UFED writes it: Cellebrite Reader shows a path with backslashes as one
    long file name. A path whose first separator is "/" stays as it is; there a backslash is part of a name."""
    sep = re.search(r"[\\/]", path)
    return path.replace("\\", "/") if sep and sep[0] == "\\" else path


def base_name(path: str) -> str:
    return device_path(path).rsplit("/", 1)[-1]


FILE_ATTR_ORDER = ("fs", "fsid", "path", "name", "size", "id", "extractionId", "deleted", "embedded", "isrelated")


def file_attrs(base: dict, extra: dict | None = None) -> dict:
    """Attributes of a <file> in the order of a real UFDR; attributes a UFED file brought along replace the base ones
    and the rest follow."""
    merged = {**base, **(extra or {})}
    return {**{k: merged[k] for k in FILE_ATTR_ORDER if k in merged},
            **{k: v for k, v in merged.items() if k not in FILE_ATTR_ORDER}}


def spaced(xml: str) -> str:
    """A line break after every tag that another tag follows; an element without content stays as it is. Cellebrite
    Reader showed no content of files without line breaks (tested 2026-12-25). A CDATA section stays on the line of its
    element, otherwise the line break would become part of the value."""
    xml = re.sub(r"<(\w+)[^<>]*></\1>|(?<!\]\])>(?=<(?!!\[CDATA\[))", r"\g<0>\n", xml)
    return xml + "\n" if xml.endswith(">") else xml


class Exporter:
    def __init__(self, pkg: ArcaPackage, db: sqlite3.Connection, xml: Xml):
        self.pkg, self.db, self.xml = pkg, db, xml
        self.runs = {r["run_id"]: r for r in pkg.manifest["runs"]}
        self.extractions: dict[tuple, int] = {}       # (run, device, UFED extraction id or None) -> new id
        self.raw_chats: set[str] = set()
        self.times_without_utc = 0
        self.attachments_without_file = 0
        db.executescript("""
            CREATE TABLE file (seq INTEGER PRIMARY KEY, file_id TEXT, sha256 TEXT, local_path TEXT, ufed INTEGER,
                               run_id TEXT, device_id TEXT, line TEXT, md5 TEXT,
                               used INTEGER DEFAULT 0, media TEXT);
            CREATE TABLE embedded (run_id TEXT, device_id TEXT, parent TEXT, id TEXT, xml TEXT, line TEXT);
            CREATE TABLE quoting (run_id TEXT, device_id TEXT, id TEXT, tab TEXT, seq INTEGER);
            CREATE TABLE absent (file_id TEXT PRIMARY KEY, path TEXT, run_id TEXT, device_id TEXT, ufed_ext TEXT);
            CREATE TABLE model (seq INTEGER PRIMARY KEY, mtype TEXT, xml TEXT);
            CREATE TABLE chat (key TEXT PRIMARY KEY, seq INTEGER, head TEXT, tail TEXT, mapped INTEGER);
            CREATE TABLE msg (seq INTEGER PRIMARY KEY, chat TEXT, xml TEXT);
            CREATE TABLE source (seq INTEGER PRIMARY KEY, model_id TEXT, run_id TEXT, path TEXT, tables TEXT, pos TEXT);
            CREATE TABLE participant (chat TEXT, value TEXT, xml TEXT, PRIMARY KEY (chat, value));
        """)

    # --- extractions -------------------------------------------------------------------------------------------

    def extraction(self, run_id, device_id, ufed_id=None) -> str:
        key = (run_id, device_id, ufed_id)
        return str(self.extractions.setdefault(key, len(self.extractions)))

    def extraction_infos(self) -> list[dict]:
        out = []
        for (run_id, dev_id, ufed_id), n in self.extractions.items():
            tool = (self.runs.get(run_id) or {}).get("tool") or {}
            source = " ".join(x for x in (tool.get("name"), tool.get("version")) if x) or "unknown tool"
            label = (self.pkg.devices.get(dev_id) or {}).get("label") or dev_id or ""
            name = f"ARCA export, source: {source}" + (f", extraction {ufed_id}" if ufed_id is not None else "")
            out.append({"id": n, "name": name, "isCustomName": "True", "type": EXTRACTION_TYPE, "deviceName": label,
                        "fullName": label, "index": n, "IsPartialData": "False"})
        return out

    # --- sources in the evidence --------------------------------------------------------------------------------

    def add_sources(self, rec: dict, mid: str, run) -> list[str]:
        """Keep the sources of a model for <extraInfos>; returns the names of what UFED has no place for."""
        nodes: dict[tuple, list] = {}   # (path, offset) -> tables
        lost = set()
        for s in rec.get("sources") or ():
            lost.update(f"sources.{k}" for k in ("row", "position") if s.get(k))
            if not s.get("path"):
                lost.add("sources without path")
                continue
            tables = nodes.setdefault((s["path"], s.get("offset")), [])
            tables += [t for t in s.get("tables") or () if t not in tables]
        self.db.executemany("INSERT INTO source(model_id, run_id, path, tables, pos) VALUES (?,?,?,?,?)", [
            (mid, run, path, ",".join(tables), "" if offset is None else str(offset))
            for (path, offset), tables in nodes.items()])
        return sorted(lost)

    def media_sources_lost(self, rec: dict, fid: str) -> list[str]:
        """A tagged file states its own path; every other source of a media record has no place in UFED."""
        line = self.db.execute("SELECT line FROM file WHERE file_id=?", (fid,)).fetchone()
        path = json.loads(line[0]).get("original_path") if line else None
        return ["sources"] if any(s != {"path": path} for s in rec.get("sources") or ()) else []

    def sources_xml(self):
        x, last = self.xml, None
        self.db.execute("CREATE INDEX file_original ON file(json_extract(line, '$.original_path'))")
        for mid, run, path, tables, pos in self.db.execute(
                "SELECT model_id, run_id, path, tables, pos FROM source ORDER BY seq"):
            row = self.db.execute("SELECT file_id FROM file WHERE json_extract(line, '$.original_path')=? AND run_id IS ? "
                                  "ORDER BY seq LIMIT 1", (path, run)).fetchone()
            if mid != last:
                yield ("</sourceInfo></extraInfo>\n" if last is not None else "") \
                    + f"<extraInfo{x.attrs({'type': 'model', 'id': mid})}><sourceInfo>"
                last = mid
            yield "<nodeInfo" + x.attrs({"id": row[0] if row else new_id("node", run, path),
                                         "name": base_name(path), "path": device_path(path), "tableName": tables,
                                         "offset": pos}) + " />"
        if last is not None:
            yield "</sourceInfo></extraInfo>\n"

    # --- files -------------------------------------------------------------------------------------------------

    def plan_files(self) -> None:
        """Id and path in the container for every files.jsonl line whose content is in the package."""
        taken: dict[str, str] = {}      # lowercased path -> sha256
        ids: set[str] = set()
        rows = []
        for n, line in enumerate(self.pkg.file_names()):
            sha = line["sha256"]
            if sha not in self.pkg.file_segment:
                continue
            dev = line.get("device_id") or self.pkg.only_device.get(line.get("run_id"))
            fid = line.get("x-ufed.file_id")
            ufed = fid is not None
            if not fid or fid in ids:
                fid = new_id("file", line.get("run_id"), dev, sha, line.get("original_path"), line.get("name"), n)
            ids.add(fid)
            local = (line.get("x-ufed.local_path") or "").replace("\\", "/")
            if not local or taken.get(local.lower(), sha) != sha:
                local = self.free_path(line, sha, taken)
            taken[local.lower()] = sha
            rows.append((fid, sha, local, int(ufed), line.get("run_id"), dev, json.dumps(line)))
        self.db.executemany("INSERT INTO file(file_id, sha256, local_path, ufed, run_id, device_id, line) "
                            "VALUES (?,?,?,?,?,?,?)", rows)
        self.db.execute("CREATE INDEX file_sha ON file(sha256, run_id)")
        self.db.execute("CREATE INDEX file_path ON file(local_path)")
        self.db.execute("CREATE INDEX file_fid ON file(file_id)")

    def mark_used(self, rec: dict) -> None:
        for ref in rec.get("files") or ():
            self.db.execute("UPDATE file SET used=1 WHERE sha256=?", (ref["sha256"],))

    def drop_unused_files(self) -> None:
        self.db.execute("DELETE FROM file WHERE used=0")

    @staticmethod
    def free_path(line: dict, sha: str, taken: dict) -> str:
        name = BAD_NAME.sub("_", base_name(line.get("name") or "") or sha).rstrip(". ")[-120:] or sha
        stem, ext = os.path.splitext(name)
        mime = line.get("mime") or mimetypes.guess_type(name)[0] or ""
        if not ext and line.get("mime"):   # programs choose the viewer by the extension
            ext = mimetypes.guess_extension(line["mime"]) or ""
            name = stem + ext
        category = {"image": "Image", "video": "Video", "audio": "Audio"}.get(mime.split("/")[0]) or next(
            (c for c, exts in CATEGORY_EXT.items() if ext.lower() in exts), "Uncategorized")
        for candidate in (name, f"{stem}_{sha[:12]}{ext}", f"{sha}{ext}"):
            path = f"files/{category}/{candidate}"
            if taken.get(path.lower(), sha) == sha:
                return path
        raise RuntimeError(f"no free name for {sha}")   # cannot happen: the last candidate is the full hash

    def write_files(self, z: zipfile.ZipFile, date: tuple) -> tuple[int, int]:
        """Copy the contents into the container; checks SHA-256 against the package and records the MD5."""
        n = size = 0
        rows = self.db.execute("SELECT DISTINCT sha256, local_path FROM file ORDER BY local_path").fetchall()
        for sha, local in rows:
            info = zipfile.ZipInfo(local, date_time=date)
            info.compress_type = zipfile.ZIP_STORED
            h256, h5 = hashlib.sha256(), hashlib.md5(usedforsecurity=False)
            with self.pkg.open_file(sha) as src, z.open(info, "w", force_zip64=True) as dst:
                for block in iter(lambda: src.read(CHUNK), b""):
                    h256.update(block)
                    h5.update(block)
                    dst.write(block)
                    size += len(block)
            if h256.hexdigest() != sha:
                raise ValueError(f"content of files/{sha} does not match its SHA-256; the package is damaged")
            self.db.execute("UPDATE file SET md5=? WHERE local_path=?", (h5.hexdigest(), local))
            n += 1
        return n, size

    def add_media(self, rec: dict, run, dev) -> tuple[str, str, dict] | None:
        """Metadata of a media record for the <file> entry of its content: (file id, "raw" or "mapped", extras for
        the map file), or None if the content is not in the UFDR."""
        raw, a = rec.get("raw"), dict(rec.get("attrs") or {})
        fid = a.get("x-ufed.file_id")
        if fid and is_file(raw) and raw["attrs"]["id"] == fid:
            row = self.db.execute("SELECT seq FROM file WHERE file_id=? AND run_id=?", (fid, run)).fetchone()
            if row:
                attrs = {k: v for k, v in raw["attrs"].items() if "db" not in raw or k not in DB_ATTRS}
                media = {"attrs": attrs, "items": raw["items"], "related": related_files(raw)}
                self.db.execute("UPDATE file SET media=? WHERE seq=?", (json.dumps(media), row[0]))
                return fid, "raw", {}
        row = None
        for ref in rec.get("files") or ():
            row = row or self.db.execute(f"SELECT seq, file_id FROM file {OWN_LINE.format('media IS NOT NULL,')}",
                                         (ref["sha256"], run, ref.get("original_path"))).fetchone()
        if row is None:
            return None
        take = lambda key: a.pop(key, None)   # noqa: E731
        times, no_utc = {}, []
        for t in rec.get("times") or ():
            if t.get("utc"):
                times.setdefault(t["role"], ufdr_time(t["utc"]))
            else:   # UFED needs a point in time; a time without UTC is not written but named in the map
                self.times_without_utc += 1
                no_utc.append(no_utc_name(t))
        items = {"Tags": MEDIA_TAGS.get(a.get("media_kind")), "EXIFCaptureTime": times.pop("captured", None),
                 "Width": take("width"), "Height": take("height"), "EXIFCameraMaker": take("camera_make"),
                 "EXIFCameraModel": take("camera_model"), "Associated Location Latitude": take("latitude"),
                 "Associated Location Longitude": take("longitude")}
        if items["Tags"]:
            take("media_kind")
        attrs = {"decodedApplication": take("app_name") or take("app")}
        if a.get("deleted") is not None:
            attrs["deleted"] = "Deleted" if take("deleted") else "Intact"
        media = {"attrs": {k: v for k, v in attrs.items() if v},
                 "items": {k: v for k, v in items.items() if v is not None}}
        self.db.execute("UPDATE file SET media=? WHERE seq=?", (json.dumps(media), row[0]))
        lost = [k for k, v in a.items() if v is not None] + [f"time:{r}" for r in times] + no_utc
        if rec.get("text"):
            lost.append("text")
        return row[1], "mapped", {"not_in_ufdr": sorted(lost)} if lost else {}

    def files_xml(self):
        x = self.xml
        ufed_known = {(r, d) for r, d, u in self.extractions if u is not None}
        for fid, sha, local, run, dev, line, md5, media in self.db.execute(
                "SELECT file_id, sha256, local_path, run_id, device_id, line, md5, media FROM file ORDER BY seq"):
            line, media = json.loads(line), json.loads(media) if media else {"attrs": {}, "items": {}}
            ufed_ext = line.get("x-ufed.extraction_id") or media["attrs"].pop("extractionId", None)
            if ufed_ext is not None:
                ext = self.extraction(run, dev, ufed_ext)
            elif (run, dev) in ufed_known:   # not stated which UFED extraction: no extractionId rather than a wrong one
                ext = None
            else:
                ext = self.extraction(run, dev)
            fs = line.get("x-ufed.fs") or "ARCA"
            deleted = {True: "Deleted", False: "Intact"}.get(line.get("deleted"), "Unknown")
            times = ""
            for t in line.get("times") or ():
                name = FILE_TIMES.get(t.get("role"))
                if name and t.get("utc"):
                    v = ufdr_time(t["utc"])
                    stamp = x.attrs({"name": name, "format": "TimeStampKnown", "formattedTimestamp": v})
                    times += f"<timestamp{stamp}>{v}</timestamp>"
                else:
                    self.times_without_utc += not t.get("utc")
            items = {"Local Path": local.replace("/", "\\"), "SHA256": sha, "MD5": md5,
                     "Tags": local.split("/")[1] if local.count("/") > 1 else None, **media["items"]}
            path = device_path(line.get("original_path") or line["name"])
            raw_file = "id" in media["attrs"]   # attributes of a UFED <file>, kept as UFED wrote them
            attrs = file_attrs({"fs": fs, "fsid": new_id("fs", run, dev, fs), "path": path,
                                "name": None if raw_file else line.get("name") or base_name(path),
                                "size": line["size"], "id": fid, "extractionId": ext, "deleted": deleted,
                                "embedded": "false", "isrelated": "False"}, media["attrs"])
            yield self.file_xml(attrs, times, items, media.get("related") or ())
        for fid, path, run, dev, ufed_ext in self.db.execute("SELECT * FROM absent ORDER BY rowid"):
            ext = self.extraction(run, dev, ufed_ext) if ufed_ext is not None else None
            path = device_path(path)
            yield self.file_xml(file_attrs({"fs": "ARCA", "fsid": new_id("fs", run, dev, "ARCA"), "path": path,
                                            "name": base_name(path), "id": fid, "extractionId": ext,
                                            "deleted": "Unknown", "embedded": "false", "isrelated": "False"}), "", {})

    def file_xml(self, attrs: dict, times: str, items: dict, related=()) -> str:
        """One <file> as UFED writes it (real UFDR, reportVersion 8.5, 2026-12-25): items with systemtype and CDATA,
        and <accessInfo /> for a file without times. Cellebrite Reader dropped the following files after an
        <accessInfo></accessInfo> (tested 2026-12-25)."""
        x, sections = self.xml, {"File": "", "MetaData": ""}
        for name, values in items.items():
            for v in values if isinstance(values, list) else [values]:
                if v not in (None, ""):
                    section = "MetaData" if name.startswith(METADATA_ITEMS) else "File"
                    stype = "System.Int64" if isinstance(v, int) and not isinstance(v, bool) else "System.String"
                    sections[section] += f"<item{x.attrs({'name': name, 'systemtype': stype})}>{x.cdata(v)}</item>"
        inner = "".join(self.related_xml(r) for r in related)
        access = f"<accessInfo>{times}</accessInfo>" if times else "<accessInfo />"
        return (f"<file{x.attrs(attrs)}>{access}"
                + "".join(f'<metadata section="{k}">{v}</metadata>' for k, v in sections.items() if v or k == "File")
                + (f"<RelatedNodes>{inner}</RelatedNodes>" if inner else "") + "</file>\n")

    def related_xml(self, fd: dict) -> str:
        x = self.xml
        times = "".join(f"<timestamp{x.attrs({'name': k, 'format': 'TimeStampKnown', 'formattedTimestamp': v})}>"
                        f"{x.text(v)}</timestamp>" for k, v in (fd.get("times") or {}).items() if v)
        return self.file_xml(fd["attrs"], times, {k: v for k, v in fd["items"].items() if k != "Local Path"},
                             related_files(fd))

    # --- raw UFED models ----------------------------------------------------------------------------------------

    def raw_attrs(self, a: dict, run, dev) -> dict:
        a = {k: v for k, v in a.items() if k != "dedup_hash"}   # only in database.db
        if a.get("extractionId") is not None:
            a["extractionId"] = self.extraction(run, dev, a["extractionId"])
        return a

    @staticmethod
    def raw_type(m: dict, name: str, value) -> str | None:
        """Type of a field for report.xml. Fields read from database.db have PostgreSQL types."""
        stored = (m.get("field_types") or {}).get(name)
        if "db" not in m:
            return stored
        if (m["type"], name) in WORD_TYPES:
            return WORD_TYPES[m["type"], name]
        ftype = DB_TYPES.get(stored, "String")
        # a code the database reader translated to a word, in an enumeration whose type name is not known here
        word = ftype.startswith("Int") and value is not None and not re.fullmatch(r"-?\d+", str(value))
        return "String" if word else ftype

    def raw_body(self, m: dict, run, dev) -> str:
        """The children of a <model>, from a Model dict of arca_tools.importers.ufdr."""
        x, out, from_db = self.xml, [], "db" in m
        for name, value in (m.get("fields") or {}).items():
            ftype = self.raw_type(m, name, value)
            if from_db and (m["type"], name) == ("Attachment", "NodeId"):
                continue   # the link to the file; report.xml has it as attribute file_id
            if from_db and name == "attachment_extracted_path" and value:
                value = value.replace("/", "\\")
            if from_db and ftype == "TimeStamp" and value:
                out.append(x.field(name, ftype, db_time(value)))
            else:
                out.append(x.field(name, ftype, value, None if from_db else (m.get("value_attrs") or {}).get(name, {})))
        for name, values in (m.get("multi_fields") or {}).items():
            ftype = "String" if from_db else (m.get("field_types") or {}).get(name)
            vt = x.attrs({"type": ftype})
            out.append(x.container("multiField", name, ftype,
                                   "".join(f"<value{vt}>{x.text(v or '')}</value>" for v in values)))
        for name, inner in (m.get("models") or {}).items():
            out.append(x.container("modelField", name, inner["type"] if inner else None,
                                   self.raw_model(inner, run, dev) if inner else "<empty />"))
        for name, inners in (m.get("multi_models") or {}).items():
            ftype = CONTAINER_TYPES.get(name) or (inners[0]["type"] if inners else None)
            out.append(x.container("multiModelField", name, ftype,
                                   "".join(self.raw_model(i, run, dev) for i in inners)))
        if m.get("jump_targets"):
            out.append('<jumptargets name="">' + "".join(
                f"<targetid{x.attrs({'ismodel': t.get('ismodel')})}>{x.text(t.get('id') or '')}</targetid>"
                for t in m["jump_targets"]) + "</jumptargets>")
        out += [self.element(o) for o in m.get("other") or ()]
        return "".join(out)

    def element(self, o: dict) -> str:
        return (f"<{o['tag']}{self.xml.attrs(o['attrs'])}>{self.xml.text(o.get('text') or '')}"
                + "".join(map(self.element, o.get("children") or ())) + f"</{o['tag']}>")

    def raw_model(self, m: dict, run, dev) -> str:
        return f"<model{self.xml.attrs(self.raw_attrs(m['attrs'], run, dev))}>{self.raw_body(m, run, dev)}</model>"

    def add_raw(self, rec: dict, m: dict, chat: dict | None, run, dev) -> tuple[str, str]:
        mid = m["attrs"].get("id") or new_id("model", rec["record_id"])
        if rec.get("missing_files"):
            self.add_absent(rec, m, run, dev)
        if chat is not None:
            key = f"raw:{run}:{dev}:{(chat.get('attrs') or {}).get('id')}"
            cur = self.db.execute("INSERT INTO msg(chat, xml) VALUES (?,?)", (key, self.raw_model(m, run, dev)))
            if m.get("embedded_message_ids"):
                self.db.execute("INSERT INTO quoting VALUES (?,?,?,'msg',?)", (run, dev, mid, cur.lastrowid))
            # shell from what the message knows of its chat; replaced if the chat's own record comes along
            shell = {"attrs": chat.get("attrs") or {}, "fields": chat.get("fields") or {},
                     **({"db": {}} if "db" in m else {}), "type": "Chat",
                     "field_types": {k: "TimeStamp" if k in ("StartTime", "LastActivity") else "String"
                                     for k in chat.get("fields") or {}}}
            if key not in self.raw_chats:
                self.raw_chats.add(key)
                self.db.execute("INSERT OR IGNORE INTO chat VALUES (?,?,?,?,0)",
                                (key, None, *self.raw_shell(shell, run, dev)))
        elif m["type"] == "Chat":
            key = f"raw:{run}:{dev}:{m['attrs'].get('id')}"
            self.db.execute("INSERT OR REPLACE INTO chat VALUES (?,?,?,?,0)", (key, None, *self.raw_shell(m, run, dev)))
        else:
            cur = self.db.execute("INSERT INTO model(mtype, xml) VALUES (?,?)",
                                  (m["type"], self.raw_model(m, run, dev)))
            if m.get("embedded_message_ids"):
                self.db.execute("INSERT INTO quoting VALUES (?,?,?,'model',?)", (run, dev, mid, cur.lastrowid))
        return mid, m["type"]

    # Embedded messages. Everything about them is in the next two methods and at the call of add_embedded in export().

    def add_embedded(self, rec: dict, run, dev, line: dict) -> None:
        """Keep an embedded message until all records are read; it may come before or after the one that quotes it."""
        a, model = rec["attrs"], ufed_raw(rec)[0]
        parent = a.get("x-ufed.embedded_in_model_id") if model is not None else None
        self.db.execute("INSERT INTO embedded VALUES (?,?,?,?,?,?)", (
            run, dev, parent, model["attrs"].get("id") if model else None,
            self.raw_model(model, run, dev) if parent else None, json.dumps(line, ensure_ascii=False)))

    def place_embedded(self):
        """Put the embedded messages into the messages that quote them; yields (run, device, id, line) of each one
        that found its place."""
        self.db.execute("CREATE INDEX embedded_parent ON embedded(parent)")

        def inside(run, dev, parent, seen):
            rows = self.db.execute(
                "SELECT id, xml, line FROM embedded WHERE parent=? AND run_id IS ? AND device_id IS ? ORDER BY rowid",
                (parent, run, dev)).fetchall()
            models = []
            for mid, xml, line in rows:
                if mid in seen:
                    continue
                seen.add(mid)
                placed.append((run, dev, mid, json.loads(line)))
                models.append(xml.removesuffix("</model>") + inside(run, dev, mid, seen) + "</model>")
            return self.xml.container("multiModelField", "EmbeddedInstantMessage", "InstantMessage",
                                      "".join(models)) if models else ""

        for run, dev, mid, tab, seq in self.db.execute("SELECT * FROM quoting ORDER BY rowid").fetchall():
            placed: list[tuple] = []
            xml = inside(run, dev, mid, {mid})
            if xml:
                self.db.execute(f"UPDATE {tab} SET xml = substr(xml, 1, length(xml) - length('</model>')) || ? || "
                                "'</model>' WHERE seq=?", (xml, seq))
            yield from placed

    def add_absent(self, rec: dict, m: dict, run, dev) -> None:
        """Tagged files without content that attachments of a UFED model name by file_id. The package keeps only their
        path, in missing_files[] in the order of the attachments."""
        atts = list((m.get("multi_models") or {}).get("Attachments") or ())
        if (m.get("models") or {}).get("Attachment"):
            atts.append(m["models"]["Attachment"])
        missing = [a for a in atts if self.db.execute(
            "SELECT 1 FROM file WHERE file_id=? OR local_path=?",
            (a["attrs"].get("file_id"), str(a["fields"].get("attachment_extracted_path") or "").replace("\\", "/"))
        ).fetchone() is None]
        if len(missing) == len(rec["missing_files"]):   # else the two cannot be matched
            for a, ref in zip(missing, rec["missing_files"]):
                if a["attrs"].get("file_id") and ref.get("original_path"):
                    self.db.execute("INSERT OR IGNORE INTO absent VALUES (?,?,?,?,?)", (
                        a["attrs"]["file_id"], ref["original_path"], run, dev, a["attrs"].get("extractionId")))

    def raw_shell(self, m: dict, run, dev) -> tuple[str, str]:
        return f"<model{self.xml.attrs(self.raw_attrs(m['attrs'], run, dev))}>", self.raw_body(m, run, dev)

    # --- mapped records -----------------------------------------------------------------------------------------

    def model(self, mtype: str, mid: str, ext: str, body: str, deleted="Intact") -> str:
        attrs = {"type": mtype, "id": mid, "deleted_state": deleted, "isrelated": "False", "source_index": "0",
                 "extractionId": ext}
        return f"<model{self.xml.attrs(attrs)}>{body}</model>"

    def party(self, p: dict, owner: bool | None, ext: str, *id_parts, role: str | None = None) -> str:
        """Identifier for real identifiers, Name for names; a party that is only a name gets no Identifier."""
        x = self.xml
        value, name = p.get("value"), p.get("display_name")
        ident = None if p.get("kind") == "name" else value
        body = "".join([x.field("Identifier", "String", ident) if ident else "",
                        x.field("Role", "PartyRole", role) if role else "",
                        x.field("Name", "String", name or (value if ident is None else None)),
                        x.field("IsPhoneOwner", "Boolean", str(owner)) if owner is not None else ""])
        return self.model("Party", new_id("party", *id_parts), ext, body, "Unknown")

    def attachments(self, rec: dict, ext: str) -> str:
        x, out = self.xml, ""
        for i, ref in enumerate(rec.get("files") or ()):
            row = self.db.execute(f"SELECT file_id, local_path, line FROM file {OWN_LINE.format('')}",
                                  (ref["sha256"], rec.get("run_id") or "", ref.get("original_path"))).fetchone()
            if row is None:
                self.attachments_without_file += 1
                continue
            fid, local, line = row
            line = json.loads(line)
            body = (x.field("Filename", "String", base_name(line["name"]))
                    + x.field("ContentType", "String", line.get("mime") or mimetypes.guess_type(line["name"])[0])
                    + x.field("attachment_extracted_path", "String", local.replace("/", "\\")))
            m = self.model("Attachment", new_id("attachment", rec["record_id"], i), ext, body, "Unknown")
            out += m.replace("<model ", f"<model{x.attrs({'file_id': fid})} ", 1)
        for i, ref in enumerate(rec.get("missing_files") or ()):   # named by the source, content not delivered
            body = "".join(x.field(n, "String", ref[k]) for n, k in (("Filename", "name"), ("ContentType", "mime"),
                                                                     ("URL", "url")) if ref.get(k))
            out += self.model("Attachment", new_id("missing", rec["record_id"], i), ext, body, "Unknown")
        return x.container("multiModelField", "Attachments", "Attachment", out) if out else ""

    def add_mapped(self, rec: dict, mtype: str, run, dev) -> tuple[str, dict]:
        """Write the model of one record; returns (model id, extras for the map file)."""
        r = Mapped(self, rec, mtype, self.extraction(run, dev))
        body = getattr(self, "map_" + rec["type"])(r)
        deleted = {True: "Deleted", False: "Intact"}.get(r.take("deleted"), "Unknown")
        xml = self.model(mtype, r.mid, r.ext, body, deleted)
        thread = (rec.get("attrs") or {}).get("thread") or {}
        if mtype == "InstantMessage" and thread.get("id") is not None:
            r.extras["chat_model_id"] = self.add_to_chat(r, thread, xml, run, dev)
        else:
            self.db.execute("INSERT INTO model(mtype, xml) VALUES (?,?)", (mtype, xml))
        return r.mid, r.finish()

    def add_to_chat(self, r: "Mapped", thread: dict, xml: str, run, dev) -> str:
        a = r.rec["attrs"]
        key = f"map:{run}:{dev}:{a.get('service') or a.get('app') or a.get('source_artifact')}:{thread['id']}"
        cid = new_id("chat", key)
        self.db.execute("INSERT INTO msg(chat, xml) VALUES (?,?)", (key, xml))
        self.db.execute("INSERT OR IGNORE INTO chat VALUES (?,?,?,?,1)", (
            key, None, self.model("Chat", cid, r.ext, "", "Unknown")[:-len("</model>")],
            r.opt("Source", "String", r.source) + r.opt("Id", "String", thread["id"])
            + r.opt("Name", "String", thread.get("label"))))
        for p in r.parties:
            is_owner = p.get("is_self") if p.get("is_self") is not None else (r.owner if p is r.sender else None)
            self.db.execute("INSERT OR IGNORE INTO participant VALUES (?,?,?)",
                            (key, p["value"], self.party(p, is_owner, r.ext, cid, p["value"])))
        return cid

    def map_message(self, r: "Mapped") -> str:
        a, is_mail = r.rec.get("attrs") or {}, r.mtype == "Email"
        by_direction = {"outgoing": True, "incoming": False}.get(r.take("direction"))
        r.take("thread")
        src = r.take_source("app_name", None if is_mail else "service", "app")
        if is_mail:
            r.take("service")
        r.sender = frm = next((p for p in r.parties if p["role"] == "from"), None)
        r.owner = frm["is_self"] if frm and frm.get("is_self") is not None else by_direction
        people = ""
        if frm or r.owner is not None:   # an owner without identifier still tells the direction
            people = self.xml.container("modelField", "From", "Party",
                                        self.party(frm or {}, r.owner, r.ext, r.rid, "from", role="From"))
        for name, role in (("To", "to"), ("Cc", "cc"), ("Bcc", "bcc")):
            if role == "to" or is_mail:
                people += self.people(r, name, [p for p in r.parties if p["role"] == role], "To")
        status = STATUS.get(a.get("status"))
        if status:
            r.take("status")
        return (src + people + r.opt("Subject", "String", r.take("subject"))
                + r.opt("Body", "String", r.rec.get("text")) + r.stamp("TimeStamp")
                + ("" if is_mail else r.when("DateRead", "read") + r.when("DateDelivered", "delivered")
                   + r.when("DateDeleted", "deleted") + r.opt("SourceApplication", "String", r.take("app")))
                + r.opt("Identifier", "String", r.take("source_message_id"))
                + r.opt("Status", "MessageStatus", status) + self.attachments(r.rec, r.ext))

    def people(self, r: "Mapped", name: str, parties: list, role: str | None = None) -> str:
        if not parties:
            return ""
        return self.xml.container("multiModelField", name, "Party", "".join(
            self.party(p, p.get("is_self"), r.ext, r.rid, name, i,
                       role=role or {"from": "From", "to": "To"}.get(p["role"]))
            for i, p in enumerate(parties)))

    def map_call(self, r: "Mapped") -> str:
        a = r.rec.get("attrs") or {}
        status, duration = CALL_STATUS.get(a.get("status")), r.take("duration_s")
        video = {"video": "True", "audio": "False"}.get(a.get("media"))
        direction = {"incoming": "Incoming", "outgoing": "Outgoing"}.get(a.get("direction"))
        for key, written in (("status", status), ("media", video), ("direction", direction)):
            if written:
                r.take(key)
        return (r.take_source("app_name", "service", "app") + r.opt("Direction", "ModelDirections", direction)
                + r.opt("Status", "TelephonyCallStatus", status) + r.stamp("TimeStamp")
                + r.opt("Duration", "TimeSpan", timespan(duration) if duration is not None else None)
                + r.opt("VideoCall", "Boolean", video) + self.people(r, "Parties", r.parties))

    def map_contact(self, r: "Mapped") -> str:
        entries = "".join(self.model(ENTRY_TYPE.get(p["kind"], "UserID"), new_id("entry", r.rid, i), r.ext,
                                     self.xml.field("Value", "String", p["value"]))
                          for i, p in enumerate(r.parties) if p["role"] == "contact")
        return (r.take_source("app_name", "app") + r.opt("Id", "String", r.take("source_contact_id"))
                + r.opt("Name", "String", r.take("name")) + r.opt("Account", "String", r.take("account"))
                + r.when("TimeCreated", "created") + r.when("TimeModified", "modified")
                + r.when("TimeContacted", "last_contacted")
                + self.xml.container("multiModelField", "Entries", "ContactEntry", entries))

    def map_location(self, r: "Mapped") -> str:
        pos = self.model("Coordinate", new_id("coordinate", r.rid), r.ext,
                         self.xml.field("Longitude", "Double", r.take("longitude"))
                         + self.xml.field("Latitude", "Double", r.take("latitude"))
                         + r.opt("Elevation", "Double", r.take("altitude_m")))
        return (r.take_source("app_name", "app") + r.stamp("TimeStamp") + r.when("EndTime", "end")
                + r.opt("Name", "String", r.take("label"))
                + self.xml.container("modelField", "Position", "Coordinate", pos))

    def map_web_visit(self, r: "Mapped") -> str:
        return (r.take_source("browser") + r.opt("Title", "String", r.take("title"))
                + r.opt("Url", "String", r.take("url")) + r.stamp("LastVisited")
                + r.opt("VisitCount", "Int32", r.take("visit_count")))

    def map_app_usage(self, r: "Mapped") -> str:
        ident = r.opt("Identifier", "String", r.take("app"))
        if r.mtype == "AppsUsageLog":
            return (r.take_source("app_name") + ident + r.opt("Action", "AppAction", APP_ACTION[r.take("activity")])
                    + r.stamp("StartTime") + r.when("EndTime", "end"))
        duration = r.take("duration_s")
        return (r.opt("Name", "String", r.take("app_name")) + ident + r.when("LastLaunch", "last_used")
                + r.stamp("StartTime") + r.when("EndTime", "end")
                + r.opt("ActiveTime", "TimeSpan", timespan(duration) if duration is not None else None)
                + r.opt("LaunchCount", "Int32", r.take("launch_count")))

    def map_event(self, r: "Mapped") -> str:
        r.take("category")
        if r.mtype == "Notification":
            return (r.take_source("app_name", "subject", "app") + r.opt("Subject", "String", r.take("title"))
                    + r.opt("Body", "String", r.rec.get("text"))
                    + r.word("Status", "state_as_stored") + r.stamp("TimeStamp")
                    + self.people(r, "To", [p for p in r.parties if p["role"] == "to"], "To")
                    + self.people(r, "Participants", [p for p in r.parties if p["role"] != "to"])
                    + self.attachments(r.rec, r.ext))
        if r.mtype == "DeviceConnectivity":
            return (r.word("ConnectivityMethod", "subject") + r.word("ConnectivityNature", "state_as_stored")
                    + r.opt("DeviceName", "String", r.take("value")) + r.stamp("StartTime") + r.when("EndTime", "end"))
        if r.mtype == "SearchedItem":
            return r.take_source("app_name", "app") + r.opt("Value", "String", r.take("value")) + r.stamp("TimeStamp")
        if r.mtype == "FileDownload":
            return (r.take_source("app_name", "app") + r.opt("Url", "String", r.take("url"))
                    + r.word("DownloadState", "outcome") + r.stamp("StartTime") + r.when("EndTime", "end"))
        kind = r.word("EventType", "subject") or r.opt("EventType", "DeviceEventTypes", "PowerEvent")   # category power
        return (kind + r.opt("Value", "String", r.take("state_as_stored") or r.take("value")) + r.stamp("StartTime")
                + r.when("EndTime", "end"))

    def map_log_entry(self, r: "Mapped") -> str:
        return (r.opt("Application", "String", r.take("provider")) + r.opt("Identifier", "String", r.take("event_id"))
                + r.opt("Severity", "String", r.take("level")) + r.stamp("TimeStamp")
                + r.opt("Body", "String", r.rec.get("text") or r.take("description")))

    # --- report.xml ---------------------------------------------------------------------------------------------

    def report(self, write, title: str, criteria: dict | None = None) -> int:
        """Write report.xml piece by piece."""
        x = self.xml
        n_models = self.db.execute("SELECT (SELECT count(*) FROM model) + (SELECT count(*) FROM chat)").fetchone()[0]
        n_files = self.db.execute("SELECT (SELECT count(*) FROM file) + (SELECT count(*) FROM absent)").fetchone()[0]
        files = Path(self.db.execute("PRAGMA database_list").fetchone()[2]).with_suffix(".files.xml")
        with open(files, "w", encoding="utf-8") as fh:   # first, because it can still add extractions
            for part in self.files_xml():
                fh.write(part)
        write('<?xml version="1.0" encoding="utf-8"?>\n<project' + x.attrs({
            "id": new_id("project", self.pkg.manifest["package_id"]),
            "name": f"{title} (ARCA export, not an original UFDR)",
            "reportVersion": REPORT_VERSION, "containsGarbage": "False", "extractionType": EXTRACTION_TYPE,
            "NodeCount": n_files, "ModelCount": n_models, "xmlns": NS}) + ">\n")
        infos = self.extraction_infos()
        write("<sourceExtractions>" + "".join(f"<extractionInfo{x.attrs(i)} />" for i in infos)
              + "</sourceExtractions>\n")
        case, seen_devices = {}, []
        for (_run, dev_id, _u), n in self.extractions.items():
            if dev_id not in {d for d, _ in seen_devices}:
                seen_devices.append((dev_id, n))
        for dev_id, _ in seen_devices:
            dev = self.pkg.devices.get(dev_id) or {}
            values = {("Evidence number", "EvidenceNumber"): dev.get("evidence_ref")}
            values.update({label: dev.get("x-ufed.case." + key) for key, label in CASE_FIELDS.items()})
            for label, v in values.items():
                if v and v not in case.setdefault(label, []):
                    case[label].append(v)
        write("<caseInformation>")
        for (label, ftype), v in case.items():
            attrs = {"name": label, "isSystem": "True", "isRequired": "False", "fieldType": ftype,
                     "multipleLines": "False"}
            if v:
                write(f"<field{x.attrs(attrs)}>{x.text(', '.join(v))}</field>")
        write("</caseInformation>\n")
        extra = {"Notice": NOTICE, "Converter": f"{NAME} {VERSION} (arca-tools)",
                 "ARCA package id": self.pkg.manifest["package_id"],
                 "ARCA package entry hash": self.pkg.manifest["runs"][-1]["entry_hash"]}
        if criteria:   # a reader of the UFDR must see that data was left out
            extra["Partial export"] = "Only selected records: " + json.dumps(criteria, ensure_ascii=False)
        for i, run in enumerate(self.pkg.manifest["runs"], 1):
            if run.get("selection"):   # filtered import (arca-spec section 3)
                extra[f"Partial import, run {i}"] = json.dumps(run["selection"], ensure_ascii=False)
            for inp in run.get("inputs") or ():
                extra[f"Input of run {i}: {inp['name']}"] = f"SHA-256 {inp['sha256']}"
        write('<metadata section="Additional Fields">' + "".join(
            f"<item{x.attrs({'name': k})}>{x.text(v)}</item>" for k, v in extra.items()) + "</metadata>\n")
        write('<metadata section="Device Info">')
        for dev_id, n in seen_devices:
            for k, v in ((self.pkg.devices.get(dev_id) or {}).get("identifiers") or {}).items():
                attrs = {"id": new_id("info", dev_id, k), "name": k, "sourceExtraction": n}
                write(f"<item{x.attrs(attrs)}>{x.text(v)}</item>")
        write("</metadata>\n<taggedFiles>\n")
        with open(files, encoding="utf-8") as fh:
            for line in fh:   # never cuts a tag
                write(line)
        write("</taggedFiles>\n<decodedData>\n")
        if self.db.execute("SELECT 1 FROM chat LIMIT 1").fetchone():
            write('<modelType type="Chat">\n')
            self.db.execute("CREATE INDEX msg_chat ON msg(chat, seq)")
            for key, head, body, mapped in self.db.execute("SELECT key, head, tail, mapped FROM chat ORDER BY rowid"):
                write(head + body)
                if mapped:
                    write('<multiModelField name="Participants" type="Party">')
                    for (p,) in self.db.execute("SELECT xml FROM participant WHERE chat=? ORDER BY rowid", (key,)):
                        write(p)
                    write("</multiModelField>")
                write('<multiModelField name="Messages" type="InstantMessage">')
                for (m,) in self.db.execute("SELECT xml FROM msg WHERE chat=? ORDER BY seq", (key,)):
                    write(m)
                write("</multiModelField></model>\n")
            write("</modelType>\n")
        for (mtype,) in self.db.execute("SELECT DISTINCT mtype FROM model ORDER BY mtype").fetchall():
            write(f"<modelType{x.attrs({'type': mtype})}>\n")
            for (m,) in self.db.execute("SELECT xml FROM model WHERE mtype=? ORDER BY seq", (mtype,)):
                write(m + "\n")
            write("</modelType>\n")
        write("</decodedData>\n<extraInfos>\n")
        for (fid,) in self.db.execute("SELECT file_id FROM file UNION ALL SELECT file_id FROM absent"):
            i = x.attrs({"id": fid})
            write(f'<extraInfo type="node"{i}><sourceInfo><nodeInfo{i} tableName="" offset="" /></sourceInfo>'
                  "</extraInfo>\n")
        for part in self.sources_xml():
            write(part)
        write("</extraInfos>\n</project>\n")
        return n_models


def no_utc_name(t: dict) -> str:
    """Name of a time without UTC in not_in_ufdr of the id map: role and the note that UTC is missing."""
    return f"time:{t.get('role')} (no UTC)"


class Mapped:
    """One record on its way to a UFED model. What is read with take, when, stamp or word counts as written; the rest
    is named in the map file."""

    def __init__(self, ex: Exporter, rec: dict, mtype: str, ext: str):
        self.ex, self.rec, self.mtype, self.ext = ex, rec, mtype, ext
        self.rid, self.mid = rec["record_id"], new_id("model", rec["record_id"])
        self.left = dict(rec.get("attrs") or {})
        self.parties = rec.get("parties") or []
        self.source = self.sender = self.owner = None
        self.extras: dict = {}
        self.times: dict[str, str] = {}
        self.used_roles: set = set()
        self.no_utc: list[str] = []   # times without UTC: not written, named in the map
        for t in rec.get("times") or ():
            if t.get("utc"):
                self.times.setdefault(t["role"], ufdr_time(t["utc"]))
            else:
                ex.times_without_utc += 1
                self.no_utc.append(no_utc_name(t))

    def take(self, key: str):
        return self.left.pop(key, None)

    def opt(self, name: str, ftype: str, value) -> str:
        return self.ex.xml.field(name, ftype, value) if value is not None and value != "" else ""

    def when(self, name: str, role: str) -> str:
        self.used_roles.add(role)
        return self.opt(name, "TimeStamp", self.times.get(role))

    def stamp(self, name: str) -> str:
        """The main time: a common role, else the first one with a role of the producer."""
        role = next((x for x in TIME_ROLES.get(self.rec["type"], ()) if x in self.times), None) or next(
            (x for x in self.times if x.startswith("x-")), None)
        if role is None:
            return ""
        self.extras["time_role"] = role
        return self.when(name, role)

    def word(self, name: str, key: str) -> str:
        """Enumeration field from a free text; written only if UFED knows the word."""
        kind = WORD_TYPES[self.mtype, name]
        word = known_word(kind, self.left.get(key))
        if word:
            self.take(key)
        return self.opt(name, kind, word)

    def take_source(self, *keys) -> str:
        """The field Source: the app as a person knows it, else the best name there is."""
        key = next((k for k in (*keys, "source_artifact") if k and self.left.get(k)), None)
        self.source = self.take(key) if key else None
        if key == "service" and str(self.source).lower() in ("sms", "mms", "rcs"):
            self.source = self.source.upper()
        return self.opt("Source", "String", self.source)

    def finish(self) -> dict:
        lost = [k for k, v in self.left.items() if v is not None]
        lost += [f"time:{x}" for x in self.times if x not in self.used_roles] + self.no_utc
        with_files = self.mtype in ("InstantMessage", "Email", "Notification")
        lost += [k for k in ("files", "missing_files") if self.rec.get(k) and not with_files]
        if self.rec.get("text") and self.mtype not in ("InstantMessage", "Email", "Notification", "LogEntry"):
            lost.append("text")
        if lost:
            self.extras["not_in_ufdr"] = sorted(lost)
        return self.extras


def export(pkg_path: Path, out: Path, name: str | None = None, files: str | None = None,
           operator: str | None = None, target_description: str | None = None, selection=None) -> dict:
    """selection: which records to export, an object with matches(record) and criteria(); None = all.
    files: all, referenced (only files an exported record refers to) or none; default: all, but referenced with a
    selection, so that a filtered export does not hand over files nobody asked for."""
    files = files or ("referenced" if selection is not None else "all")
    t0 = time.time()
    pkg = ArcaPackage(pkg_path)
    title = pkg.manifest.get("title") or pkg_path.stem
    stem = BAD_NAME.sub("_", name or pkg_path.stem)
    stem = stem[:-5] if stem.lower().endswith(".ufdr") else stem
    out.mkdir(parents=True, exist_ok=False)
    xml = Xml()
    counts: dict[str, int] = {}
    skipped: dict[str, int] = {}
    not_selected = in_device_info = n_embedded = 0
    with tempfile.TemporaryDirectory(prefix="arca-ufdr-") as tmp:
        db = sqlite3.connect(Path(tmp) / "work.sqlite")
        db.execute("PRAGMA journal_mode = OFF")
        db.execute("PRAGMA synchronous = OFF")
        trail = ExportTrail(db)
        ex = Exporter(pkg, db, xml)
        if files != "none":
            ex.plan_files()
        with open(out / MAP_NAME, "w", encoding="utf-8", newline="\n") as map_fh:
            for rec in pkg.records():
                if selection is not None and not selection.matches(rec):
                    not_selected += 1
                    continue
                run = rec.get("run_id")
                dev = rec.get("device_id") or pkg.only_device.get(run)
                if files == "referenced":
                    ex.mark_used(rec)
                prov = rec.get("provenance") or {}
                line = {"record_id": rec["record_id"], "tool": prov.get("tool"),
                        "locator": rec.get("locator") or prov.get("locator")}
                if rec["type"] == "message" and (rec.get("attrs") or {}).get("x-ufed.embedded_only") is True:
                    ex.add_embedded(rec, run, dev, line)
                    n_embedded += 1
                    continue
                extras: dict = {}
                how, mtype = "mapped", counterpart(rec)
                if rec["type"] == "media":
                    placed = ex.add_media(rec, run, dev)
                    if placed:
                        mid, how, extras = placed
                        mtype = "tagged file"
                else:
                    model, chat = ufed_raw(rec)
                    if model is not None and model["type"] == "DeviceInfoEntry":
                        in_device_info += 1   # a table of database.db; report.xml has it as metadata "Device Info"
                        continue
                    if model is not None:
                        how = "raw"
                        mid, mtype = ex.add_raw(rec, model, chat, run, dev)
                    elif mtype:
                        mid, extras = ex.add_mapped(rec, mtype, run, dev)
                if mtype is None:
                    skipped[rec["type"]] = skipped.get(rec["type"], 0) + 1
                    continue
                lost = ex.media_sources_lost(rec, mid) if rec["type"] == "media" else ex.add_sources(rec, mid, run)
                if lost:
                    extras = {**extras, "not_in_ufdr": sorted([*extras.get("not_in_ufdr", ()), *lost])}
                trail.record({"record_id": rec["record_id"], "run_id": run, "device_id": dev})
                counts[mtype] = counts.get(mtype, 0) + 1
                map_fh.write(json.dumps({"model_id": mid, "model_type": mtype, **line, "mapping": how, **extras},
                                        ensure_ascii=False) + "\n")
            for run, dev, mid, line in ex.place_embedded():
                trail.record({"record_id": line["record_id"], "run_id": run, "device_id": dev})
                counts["embedded message"] = counts.get("embedded message", 0) + 1
                map_fh.write(json.dumps({"model_id": mid, "model_type": "InstantMessage", **line, "mapping": "raw",
                                         "inside_parent": True}, ensure_ascii=False) + "\n")
            if n_embedded > counts.get("embedded message", 0):
                skipped["embedded message"] = n_embedded - counts.get("embedded message", 0)
        if files == "referenced":
            ex.drop_unused_files()
        criteria = selection.criteria() if selection is not None else None
        c = pkg.manifest["created_utc"]
        date = (max(1980, int(c[:4])), int(c[5:7]), int(c[8:10]), int(c[11:13]), int(c[14:16]), int(c[17:19]))
        ufdr = out / f"{stem}.ufdr"
        with zipfile.ZipFile(ufdr, "w", allowZip64=True) as z:
            n_files, n_bytes = ex.write_files(z, date)
            info = zipfile.ZipInfo("report.xml", date_time=date)
            info.compress_type = zipfile.ZIP_DEFLATED
            with z.open(info, "w", force_zip64=True) as fh:
                ex.report(lambda s: fh.write(spaced(s).encode("utf-8")), title, criteria)
        for run, dev, sha in db.execute("SELECT DISTINCT run_id, device_id, sha256 FROM file").fetchall():
            trail.current = (run, dev)
            trail.file(sha)
        receipt = write_receipt(pkg, out, trail, operator=operator, target_description=target_description,
                                criteria={**(criteria or {}), "files": files,
                                          "not_selected": not_selected, "skipped_types": skipped,
                                          "written_as_device_info": in_device_info},
                                exporter={"name": NAME, "version": VERSION},
                                target={"format": "ufdr", "format_version": REPORT_VERSION})
        db.close()
    return {"ufdr": str(ufdr), "models": counts, "not_selected": not_selected, "skipped_types": skipped,
            "written_as_device_info": in_device_info, "extractions": len(ex.extractions), "files": n_files,
            "file_bytes": n_bytes,
            "times_without_utc": ex.times_without_utc,
            "attachments_without_file": ex.attachments_without_file, "characters_replaced": xml.replaced,
            "receipt_id": receipt["receipt_id"], "total_s": round(time.time() - t0, 1)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ARCA package -> UFDR container (converted, not an original extraction)")
    ap.add_argument("package", type=Path)
    ap.add_argument("out", type=Path, help="new folder for the .ufdr file, the id map and the export receipt")
    ap.add_argument("--name", help="file name of the UFDR without extension; default: name of the package")
    ap.add_argument("--files", choices=["all", "referenced", "none"],
                    help="default: all, but referenced when records are selected")
    ap.add_argument("--operator", help="who exports; goes into the export receipt")
    ap.add_argument("--target-description", help="free text for the receipt, e.g. where the output is handed over")
    sel_module.add_arguments(ap)
    a = ap.parse_args(argv)
    try:
        sel = sel_module.Selection.from_args(a)
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    stats = export(a.package, a.out, a.name, a.files, a.operator, a.target_description,
                   selection=sel if sel.active else None)
    print(json.dumps(stats, indent=2))
    for line in sel.report():
        print(line, file=sys.stderr)
    # an empty result must not look like "there is no such data"
    return 1 if sel.not_found() else 0


if __name__ == "__main__":
    sys.exit(main())
