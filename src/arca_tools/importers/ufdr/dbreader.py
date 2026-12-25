# SPDX-License-Identifier: Apache-2.0
"""Read the decoded models and files of a UFDR from DbData/database.db (pg_dump custom format), read-only.

Yields the same events and Model dicts as arca_tools.importers.ufdr.reader (report.xml), so that both go through the
same mapping: type names as in report.xml ("Call", not "Calls"), field names as in report.xml, code numbers
translated to the words of report.xml. What the database has and report.xml does not stays out of the fields: it is
kept under the key "db" of the model ({"table", "columns": {...}}), counted and logged, and not mapped (maintainer's
decision 2026-12-24: content that only the database has is not imported for now).

Sources: (P) own comparison of report.xml and database.db of one real UFDR, reportVersion 8.5, one extraction,
2026-12-24 (ids, counts, codes, times, links; joined by id). (S) sauce.py (github.com/kalink0/useful_scripts,
cellebrite/, commit c7b346f, CC0) and crush/core/ufdr.py (github.com/kalink0/crush-forensics, commit 7cadb0d,
Apache-2.0): schema device_<DeviceId>, plural table names, child tables before or after their parent, NUL written
as ~!!~, timestamps without time zone in UTC, Nodes.Type 1 folder / 2 file / 10 derived item, zstd/lz4 dumps not
readable with the standard library.

How the models are assembled (P):
- Model tables: columns DecodingConfidence and SourceExtraction, no '_' in the name (as sauce.py counts them).
  A row is a model of its own unless it belongs to a parent: a non-null <Type>DtoId column, a Journey's
  FromPointId/ToPointId, or an InstantMessage of an existing chat (yielded inside the chat, as report.xml does).
- Parties: tables <Parent>_<Field> (Calls_Parties, InstantMessages_From, ...), ReferenceId = parent id, Id = party
  id. Single fields (modelField in report.xml): SINGLE_FIELDS; all others are lists.
- Children by <Type>DtoId (ContactEntries.ContactDtoId -> Contact.Entries, Attachments.InstantMessageDtoId ->
  InstantMessage.Attachments, Locations.JourneyDtoId -> Journey.WayPoints, ...): CHILD_FIELDS.
- References: PositionId -> Coordinates (Position), AddressId -> StreetAddressess (Address), Journeys.FromPointId /
  ToPointId -> Locations (FromPoint, ToPoint). AdditionalInfo.ModelId -> any model (AdditionalInfo, KeyValueModel).
- Messages of a chat: InstantMessages.ChatId -> Chats.Id, else -> Chats.PaId (see DbSource._chat_keys). A message
  whose chat row does not exist is yielded on its own, without thread, and counted. Attachments.ChatId is not used
  (attachments hang on their message by InstantMessageDtoId). A chat with Chats.ChatId NULL has no Id field; the
  mapping then takes the chat's model id as thread id, as for report.xml.
- Embedded messages (IsEmbeddedOnly true; report.xml nests them in their parent message as EmbeddedInstantMessage)
  have no column that names the parent; they are yielded like other messages (in their chat if ChatId names one). report.xml <RelatedModels> have no link in the database; their rows are models of their own (the
  XML route yields them as records of their own too).
- Source in the evidence: <Model>.SourceInfoId -> SourceInfoNodes, one row per file (FileName, FilePath, NodeId,
  TableNames, Offset; seen in the same UFDR, 2026-12-25). The rows are kept as stored under "source_info" of a
  model that becomes a record of its own; children do not repeat them. -1 is an Offset that is not stated.
- Array columns (text[], ...) are report.xml <multiField>s: one value per element, an empty array gives no field
  (P: Email Labels, FileDownload DownloadURLChains, SearchedItem SearchResults equal by id). A code the reader does
  not know leaves the field empty; the number is kept under "db".
- Files: every node with a row in ReportPaths (its Path is the 'Local Path' of report.xml), with its NodesMetaData
  items (values are JSON strings in the database; decoded). This includes nodes that report.xml does not list
  as tagged files but whose content is in the UFDR (maintainer's decision 2026-12-24).
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tempfile
import zipfile
from collections import Counter
from pathlib import Path
from typing import Iterator

from arca_tools.importers.ufdr.pgdump import PgDump, copy_value

DB_MEMBER, DB_JSON = "DbData/database.db", "DbData/database.json"
NUL_MARK = "~!!~"   # NUL character in database.db (S)

# ---------------------------------------------------------------- code tables (P: joined by id with report.xml)
DELETED = {"0": "Unknown", "1": "Intact", "2": "Deleted", "3": "Trash"}
CODES: dict[tuple[str, str], dict[str, str]] = {
    ("*", "Deleted"): DELETED,
    ("*", "DecodingConfidence"): {"0": "High"},
    ("Calls", "Direction"): {"0": "Unknown", "1": "Incoming", "2": "Outgoing"},
    ("Calls", "Status"): {"0": "Unknown", "1": "Missed", "2": "Established", "5": "Voicemail",
                          "6": "NotEstablishedUnknownReason", "8": "Rejected"},
    ("InstantMessages", "Type"): {"0": "AppMessage", "1": "Sms", "2": "Mms", "4": "Rcs"},
    ("InstantMessages", "Status"): {"0": "Default", "1": "Sent", "3": "Read", "4": "Unread", "9": "Delivered"},
    ("InstantMessages", "Platform"): {"0": "Unknown", "2": "Mobile"},
    ("InstantMessages", "Label"): {"0": "Default"},
    ("Contacts", "Type"): {"0": "Unknown", "1": "Friend", "3": "Following", "4": "FollowingAndFollower", "5": "Spam",
                           "10": "PendingRequest", "12": "Suggested", "13": "Group", "14": "ChatParticipant",
                           "16": "PhoneBook", "18": "AppContact"},
    ("Chats", "ChatType"): {"0": "Unknown", "1": "OneOnOne", "2": "Group"},
    ("Locations", "Origin"): {"0": "Unknown"},
    ("*_*", "Role"): {"0": "General", "1": "To", "2": "From"},          # all party tables
    ("Passwords", "Type"): {"0": "Default", "1": "Key", "2": "Secret", "3": "Token"},   # (S)
    ("ExtractionInfos", "Type"): {"3": "FileSystem"},
    # Model types mapped since plugin 0.3.0 (P, joined by id, every code 1:1). Only the codes seen are listed; the
    # same XML enum (e.g. MessageStatus) is not assumed to use the same numbers in another table.
    ("Emails", "Status"): {"0": "Default", "3": "Read", "4": "Unread"},
    ("Emails", "Priority"): {"0": "Normal"},
    ("AppsUsageLogs", "Action"): {"0": "Launch", "1": "Close", "2": "BringToFocus", "3": "SendToBackground"},
    ("Notifications", "Status"): {"0": "Default", "3": "Read"},
    ("Notifications", "Type"): {"0": "General"},
    ("DeviceConnectivities", "ConnectivityMethod"): {"1": "Bluetooth", "4": "WiFi"},
    ("DeviceConnectivities", "ConnectivityNature"): {"3": "Paired", "4": "Detected"},
    ("DeviceConnectivities", "DeviceType"): {"0": "Unknown", "12": "LocationTracker"},
    ("SearchedItems", "Origin"): {"0": "Default", "1": "Unknown"},
    ("DeviceEvents", "EventType"): {"4": "DeviceLockStatus", "8": "PowerEvent"},
    ("FileDownloads", "DownloadState"): {"2": "Canceled"},
}
NODE_DELETED = {"0": "Unknown", "1": "Intact"}   # Nodes.Deleted -> <file deleted=> (P: 42441 Intact, 280 Unknown)
# File items that report.xml writes and NodesMetaData does not hold (P, joined by node id, every value equal):
# Nodes.FullPath = item CoreFileSystemFileSystemNodeFilePath (section MetaData, 42525 of 42525); MediaAttributes
# (Id = node id) = items of section File: IsResourceFile 1100, MediaOrigin 1745, MediaOriginReasoning 1861 (an array:
# report.xml writes one item per element), ServiceIdentifier 191. The other MediaAttributes columns have no report.xml
# item of their own (P) and are not read.
NODE_PATH_ITEM = "CoreFileSystemFileSystemNodeFilePath"
MEDIA_ITEMS = {"IsResourceFile": "IsResourceFile", "CapturingDevice": "MediaOrigin",
               "CaptureOriginReasoning": "MediaOriginReasoning", "ServiceIdentifier": "ServiceIdentifier"}

# Columns that are not report.xml fields: attributes, links and bookkeeping of the database.
ATTR_COLUMNS = {"Id", "Deleted", "DecodingConfidence", "SourceIndex", "SourceExtraction", "DedupHash"}
INTERNAL = {"PaId", "SourceInfoId", "IsCarved", "ModelLabels", "UserNotesCount", "OriginalId", "ThreadId",
            "ServiceIdentifier", "IsUserMapping", "ModelUserId", "ReferenceId", "PositionId", "AddressId",
            "Discriminator", "ModelId", "ModelType", "ChatId", "IsExludedFromTimeLine", "IsTimeLineItem"}
# Columns of the tables mapping.py handles that report.xml does not have (P: no XML field with a value).
DB_ONLY = {
    "Calls": {"CountryCode", "NetworkCode", "NetworkName", "NetworkNameIsInferred", "TimeConnectionEstablished",
              "Type", "InCallKeysPressed", "InvokingModuleName", "InvokingServiceName", "DeviceDescription"},
    "InstantMessages": {"AttachmentsCount", "DateDelivered", "DateRead", "DeletionReason", "DeviceDescription",
                        "Direction", "Labels", "PositionAddress", "SharedContactsIds", "SharedFileDtoId"},
    "Contacts": {"Group", "InteractionStatuses", "Notes", "TimesContacted", "UserTags", "DeviceDescription"},
    "Locations": {"Confidence", "Map", "NameIsInferred", "PositionAddress"},
    "Chats": {"AttachmentsCount", "ChatStatus", "Identifiers", "IsOwnerParticipant", "LinkCount", "LocationsCount",
              "MessageCount", "Names", "ParticipantsCount", "SharedContactsCount", "UniqueMessageCount"},
    "Emails": {"AttachmentsCount", "Direction", "ExcludedJumpTargetInUI"},
    "Notifications": {"NotificationType"},
    "*_*": {"DatePlayed", "DistanceTimeStamp", "IPAddress", "IPAddresses", "NameIsInferred", "ProfileId",
            "RelatedUserProfileId"},
}
FIELD_NAMES = {("Chats", "ChatId"): "Id"}   # database column -> report.xml field (P: 270 of 271 equal)
TYPE_NAMES = {"ActivitiesSensorData": "ActivitySensorData", "Measurement": "ActivitySensorDataMeasurement",
              "Sample": "ActivitySensorDataSample", "AdditionalInfo": "KeyValueModel",
              "DeviceIdentifiers": "KeyValueModel", "StreetAddressess": "StreetAddress", "Cookies": "Cookie",
              "InstantMessageExtraDatas": "QuotedMessageData"}
SINGLE_FIELDS = {"From", "Participant", "Owner", "Author"}
# (child table, parent table or "*") -> field in the parent (P: report.xml field names)
CHILD_FIELDS = {("ContactEntries", "*"): "Entries", ("ContactPhotos", "*"): "Photos",
                ("StreetAddressess", "*"): "Addresses", ("Attachments", "*"): "Attachments",
                ("InstantMessageExtraDatas", "*"): "MessageExtraData", ("Locations", "Journeys"): "WayPoints",
                ("Measurement", "*"): "Measurements", ("Sample", "*"): "Samples",
                ("ChatActivities", "*"): "ActivityLog", ("DeviceIdentifiers", "*"): "DeviceIdentifiers"}
# <X>DtoId columns that point from a model to something it uses, not to its parent
NOT_PARENT_LINKS = {"NodeDtoId", "SharedFileDtoId"}
REFS = {"PositionId": ("Coordinates", "Position"), "AddressId": ("StreetAddressess", "Address"),
        "FromPointId": ("Locations", "FromPoint"), "ToPointId": ("Locations", "ToPoint")}
# Key/value tables: ModelId = id of the model they belong to (P: AdditionalInfo 16915, DeviceIdentifiers 7049)
KV_TABLES = {"AdditionalInfo": "AdditionalInfo", "DeviceIdentifiers": "DeviceIdentifiers"}
# Model tables that report.xml does not have (P: no such model type in report.xml); not read, counted.
DB_ONLY_TABLES = {"DetectedObjects", "DetectedObjectOccurrences"}
# Tables not read: only in the database or bookkeeping (counted in the log).
FILE_TABLES = {"Nodes", "NodesMetaData", "ReportPaths", "FileSystems", "MediaAttributes"}
EXAMINER_TABLES = {"CaseTags", "Taggables", "SessionTaggablesHistory", "Translations", "TranslationsData",
                   "SpeechToText", "EntityBookmarks", "HexBookmarks", "Notes_LastModifier"}
EXTRACTION_TABLES = {"ExtractionInfos"}
SOURCE_TABLE = "SourceInfoNodes"
SOURCE_LINKS = ("SourceInfoDtoId", "SourceInfoId")   # column naming the SourceInfos row; the first one present


class DbUnreadable(Exception):
    """database.db is missing or cannot be read (e.g. a zstd or lz4 compressed dump)."""


def type_name(table: str) -> str:
    if table in TYPE_NAMES:
        return TYPE_NAMES[table]
    if "_" in table:   # party tables <Parent>_<Field> (P: report.xml type Party)
        return "Party"
    if table.endswith("ies"):
        return table[:-3] + "y"
    return table[:-1] if table.endswith("s") else table


def is_model_table(cols) -> bool:
    return {"DecodingConfidence", "SourceExtraction"} <= set(cols)


def interval_text(v: str) -> str:
    """PostgreSQL interval ('01:02:03', '2 days 01:02:03.5') -> report.xml TimeSpan form '[d.]hh:mm:ss[.f]'."""
    m = re.fullmatch(r"(?:(-?\d+) days? ?)?(-?\d+):(\d\d):(\d\d(?:\.\d+)?)", v.strip())
    if not m:
        return v
    days, h, mi, s = m.groups()
    return (f"{int(days)}." if days else "") + f"{int(h):02d}:{mi}:{s}"


def pg_array(v: str) -> list | None:
    """One-dimensional PostgreSQL array literal ('{a,"b,c",NULL}') -> list of str/None, or None if it is not one.
    Quoted elements may hold backslash escapes; unquoted NULL is a null element."""
    if not (v.startswith("{") and v.endswith("}")):
        return None
    out, i, body = [], 0, v[1:-1]
    if not body:
        return []
    while i <= len(body):
        if i < len(body) and body[i] == '"':
            j, buf = i + 1, []
            while j < len(body) and body[j] != '"':
                if body[j] == "\\" and j + 1 < len(body):
                    j += 1
                buf.append(body[j])
                j += 1
            if j >= len(body):
                return None
            out.append("".join(buf))
            i = j + 1
        else:
            j = body.find(",", i)
            j = len(body) if j < 0 else j
            item = body[i:j].strip()
            if "{" in item or '"' in item:
                return None
            out.append(None if item == "NULL" else item)
            i = j
        if i < len(body) and body[i] != ",":
            return None
        i += 1
    return out


class DbSource:
    """Same interface as reader.UfdrSource, for database.db. Tables are copied into a temporary SQLite file in
    temp_dir (removed by close(), also after an error) and the models are assembled from there."""

    def __init__(self, path: Path, temp_dir: Path | str | None = None, header_from_xml: bool = True):
        self.path = Path(path)
        self.zip = zipfile.ZipFile(self.path)
        self.names = set(self.zip.namelist())
        if DB_MEMBER not in self.names:
            raise DbUnreadable(f"{DB_MEMBER} not in the UFDR")
        self.notes: list[tuple[str, str]] = []           # (level, message) for the run log
        self.unknown_codes: Counter = Counter()          # (table, column, code) -> rows
        self.db_only: Counter = Counter()                # table.column -> non-empty values kept out of the fields
        self.not_read: dict[str, int] = {}               # table -> rows (only in the database)
        self.counts: Counter = Counter()                 # what was assembled
        self.tagged_files_done = False
        self.project: dict = {"reportVersion": None}
        self.case_info: list[tuple[str, str]] = []
        self.xml_device_info: list = []
        self._tmp = Path(tempfile.mkdtemp(prefix="ufdr-db-", dir=temp_dir))
        try:
            self._open(header_from_xml)
        except Exception:
            self.close()
            raise

    # ------------------------------------------------------------ loading
    def _open(self, header_from_xml: bool) -> None:
        info = self.zip.getinfo(DB_MEMBER)
        free = shutil.disk_usage(self._tmp).free
        if free < 3 * info.file_size:
            raise DbUnreadable(f"not enough free space in {self._tmp.parent} for the database copy "
                               f"({free // 2**20} MiB free, about {3 * info.file_size // 2**20} MiB needed)")
        meta = json.loads(self.zip.read(DB_JSON)) if DB_JSON in self.names else {}
        self.project["databaseVersion"] = meta.get("DatabaseVersion")
        if header_from_xml and "report.xml" in self.names:   # not models: version and case fields of the report
            from arca_tools.importers.ufdr.reader import UfdrSource
            hdr = UfdrSource(self.path)
            self.project["reportVersion"] = hdr.project.get("reportVersion")
            self.case_info = hdr.case_info
            hdr.zip.close()
            if self.case_info:
                self.notes.append(("info", "case information from report.xml (it is not in database.db)"))
        elif not header_from_xml or "report.xml" not in self.names:
            self.notes.append(("info", "no report.xml read: no case information (database.db has none)"))
        if info.compress_type == zipfile.ZIP_STORED:
            fh = self.zip.open(info)          # stored members are seekable in place
        else:
            dump_path = self._tmp / "database.dump"
            with self.zip.open(info) as src, open(dump_path, "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            fh = open(dump_path, "rb")
        with fh:
            try:
                dump = PgDump(fh)
            except (ValueError, IndexError) as e:
                raise DbUnreadable(f"{DB_MEMBER}: {e}") from e
            tables = dump.tables()
            schemas = sorted({t["namespace"] for t in tables if t["namespace"].startswith("device_")})
            if not schemas:
                raise DbUnreadable(f"{DB_MEMBER} has no device_<id> schema")
            if len(schemas) > 1:
                self.notes.append(("warning", f"{len(schemas)} device schemas; tables of the same name are merged"))
            self.columns: dict[str, list[str]] = {}
            self.types: dict[str, dict[str, str]] = {}
            self.db = sqlite3.connect(self._tmp / "models.sqlite")
            self.db.execute("PRAGMA journal_mode = OFF")
            self.db.execute("PRAGMA synchronous = OFF")
            needed = self._needed(tables)
            for t in tables:
                name = t["name"]
                if name not in needed:
                    n = sum(1 for _ in dump.lines(t))
                    if n:
                        self.not_read[name] = self.not_read.get(name, 0) + n
                    continue
                self._load(dump, t)
        for name in EXAMINER_TABLES & set(self.not_read):
            self.notes.append(("warning", f"examiner data in {name}: {self.not_read[name]} rows, not imported "
                                          "(open question of the spec)"))
        self._index()

    def _needed(self, tables) -> set[str]:
        names = {t["name"] for t in tables}
        need = set(FILE_TABLES | EXTRACTION_TABLES | {SOURCE_TABLE}) & names
        for t in tables:
            cols = t["columns"]
            if t["name"] in EXAMINER_TABLES | DB_ONLY_TABLES:
                continue
            if is_model_table(cols) or "ReferenceId" in cols or any(c.endswith("DtoId") for c in cols) \
                    or t["name"] in ("Coordinates", "StreetAddressess") or t["name"] in KV_TABLES:
                need.add(t["name"])
        return need

    def _load(self, dump, t) -> None:
        name, cols = t["name"], t["columns"]
        q = lambda s: '"' + s.replace('"', '""') + '"'   # noqa: E731
        if name not in self.columns:
            self.columns[name], self.types[name] = cols, t["types"]
            self.db.execute(f"CREATE TABLE {q(name)} ({', '.join(q(c) + ' TEXT' for c in cols)})")
        rows = []
        for line in dump.lines(t):
            vals = [copy_value(v) for v in line.decode("utf-8", "replace").split("\t")]
            rows.append([v.replace(NUL_MARK, "\x00") if v and NUL_MARK in v else v for v in vals])
            if len(rows) >= 5000:
                self.db.executemany(f"INSERT INTO {q(name)} VALUES ({','.join('?' * len(cols))})", rows)
                rows = []
        if rows:
            self.db.executemany(f"INSERT INTO {q(name)} VALUES ({','.join('?' * len(cols))})", rows)

    def _index(self) -> None:
        q = lambda s: '"' + s.replace('"', '""') + '"'   # noqa: E731
        for name, cols in self.columns.items():
            for c in cols:
                if c in ("Id", "ReferenceId", "ModelId", "ChatId", "NodeDtoId", "NodeId", "SourceInfoId") or c.endswith("DtoId"):
                    self.db.execute(f"CREATE INDEX {q('i_' + name + '_' + c)} ON {q(name)}({q(c)})")
        self.db.commit()
        self.db.row_factory = sqlite3.Row
        self.extraction_index = {r["Id"]: r["Index"] for r in self._select("ExtractionInfos")}
        self.extractions = {}
        for r in self._select("ExtractionInfos"):
            self.extractions[r["Index"]] = {"id": r["Index"], "name": r["Name"],
                                            "type": self._code("ExtractionInfos", "Type", r["Type"]),
                                            "deviceName": r["DeviceName"], "fullName": r["FullDeviceName"]}
        self._relations = self._find_relations()
        cols = self.columns.get(SOURCE_TABLE, [])
        self.source_link = next((c for c in SOURCE_LINKS if c in cols), None)
        if cols and self.source_link is None:
            self.notes.append(("warning", f"{SOURCE_TABLE} has no column {' or '.join(SOURCE_LINKS)} "
                                          f"(columns: {', '.join(cols)}): no sources"))

    def _select(self, table, where: str = "", args=()):
        if table not in self.columns:
            return []
        return self.db.execute(f'SELECT * FROM "{table}" {where}', args)

    def close(self) -> None:
        try:
            if getattr(self, "db", None) is not None:
                self.db.close()
                self.db = None
        finally:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self.zip.close()

    # ------------------------------------------------------------ relations and values
    def _find_relations(self) -> dict[str, list[tuple]]:
        """parent table -> [(child table, link column, field, single)]"""
        rel: dict[str, list[tuple]] = {}
        table_of_type = {type_name(t): t for t in self.columns if is_model_table(self.columns[t])}
        for t, cols in self.columns.items():
            if "_" in t and "ReferenceId" in cols:
                parent, field = t.split("_", 1)
                rel.setdefault(parent, []).append((t, "ReferenceId", field, field in SINGLE_FIELDS))
            for c in cols:
                if c.endswith("DtoId") and c not in NOT_PARENT_LINKS:
                    parent = table_of_type.get(c[:-5]) or (c[:-5] if c[:-5] in self.columns else None)
                    if parent is None:
                        continue
                    field = CHILD_FIELDS.get((t, parent)) or CHILD_FIELDS.get((t, "*"))
                    if field is None:
                        field = t[len(type_name(parent)):] if t.startswith(type_name(parent)) else t
                    rel.setdefault(parent, []).append((t, c, field, False))
        return rel

    def _code(self, table: str, col: str, value):
        if value is None:
            return None
        codes = CODES.get((table, col)) or CODES.get(("*_*" if "_" in table else "", col)) or CODES.get(("*", col))
        if codes is None:
            return value
        if value in codes:
            return codes[value]
        self.unknown_codes[(table, col, value)] += 1
        return None

    def _value(self, table: str, col: str, value):
        if value is None:
            return None
        typ = self.types.get(table, {}).get(col, "")
        if typ == "boolean":
            return {"t": "True", "f": "False"}.get(value, value)
        if typ == "interval":
            return interval_text(value)
        if (table, col) in CODES or ("*", col) in CODES or ("_" in table and ("*_*", col) in CODES):
            return self._code(table, col, value)
        return value

    def _db_only(self, table: str) -> set[str]:
        return DB_ONLY.get(table, set()) | (DB_ONLY["*_*"] if "_" in table else set())

    def model(self, table: str, row, depth: int = 0) -> dict:
        """Model dict of one row, with its children (as report.xml nests them)."""
        cols = self.columns[table]
        m = {"type": type_name(table), "attrs": {}, "fields": {}, "field_types": {}}
        if "Discriminator" in cols and row["Discriminator"]:
            m["type"] = re.sub(r"Dto$", "", row["Discriminator"])
        m["attrs"] = {"type": m["type"], "id": row["Id"]}   # report.xml <model type= id=>
        a = m["attrs"]
        if "Deleted" in cols and row["Deleted"] is not None:
            a["deleted_state"] = self._code(table, "Deleted", row["Deleted"])
        if "DecodingConfidence" in cols and row["DecodingConfidence"] is not None:
            a["decoding_confidence"] = self._code(table, "DecodingConfidence", row["DecodingConfidence"])
        if "SourceIndex" in cols and row["SourceIndex"] is not None:
            a["source_index"] = row["SourceIndex"]
        if "SourceExtraction" in cols and row["SourceExtraction"] is not None:
            a["extractionId"] = self.extraction_index.get(row["SourceExtraction"])
        if "DedupHash" in cols and row["DedupHash"]:
            a["dedup_hash"] = row["DedupHash"]
        a = {k: v for k, v in a.items() if v is not None}
        m["attrs"] = a
        db_cols = {}
        only = self._db_only(table)
        for c in cols:
            v = row[c]
            if (table, c) in FIELD_NAMES:   # a database column under another name in report.xml
                name = FIELD_NAMES[(table, c)]
                m["field_types"][name] = self.types[table].get(c, "")
                m["fields"][name] = v
                continue
            if c in ATTR_COLUMNS or c.endswith("Format") or c.endswith("DtoId"):
                if v is not None and c not in ("Id",):
                    db_cols[c] = v
                continue
            if c in INTERNAL or c in only:
                if v not in (None, ""):
                    db_cols[c] = v
                    if c in only:
                        self.db_only[f"{table}.{c}"] += 1
                continue
            name = FIELD_NAMES.get((table, c), c)
            typ = self.types[table].get(c, "")
            if typ.endswith("[]"):   # report.xml <multiField> (P: Email Labels, FileDownload DownloadURLChains, ...)
                values = pg_array(v) if v is not None else None
                if values is None and v is not None:   # not a one-dimensional array: kept as stored
                    m["fields"][name] = v
                elif values:
                    m.setdefault("multi_fields", {})[name] = values
                m["field_types"][name] = typ
                continue
            m["field_types"][name] = "TimeStamp" if typ.startswith("timestamp") else typ
            m["fields"][name] = self._value(table, c, v)
            if v is not None and m["fields"][name] is None:   # unknown code: the field stays empty, the number
                db_cols[c] = v                                # is kept in raw (key "db")
        for c, (ref_table, field) in REFS.items():
            if c in cols and row[c] and ref_table in self.columns:
                ref = self._select(ref_table, 'WHERE "Id" = ?', (row[c],)).fetchone()
                if ref is not None:
                    m.setdefault("models", {})[field] = self.model(ref_table, ref, depth + 1)
        for child, link, field, single in self._relations.get(table, ()):
            subs = [self.model(child, r, depth + 1) for r in self._select(child, f'WHERE "{link}" = ? ORDER BY rowid',
                                                                         (row["Id"],))]
            if not subs:
                continue
            if single:
                m.setdefault("models", {})[field] = subs[0]
            else:
                m.setdefault("multi_models", {}).setdefault(field, []).extend(subs)
        for kv_table, field in KV_TABLES.items():
            if kv_table in self.columns and is_model_table(cols):
                kv = [self.model(kv_table, r, depth + 1)
                      for r in self._select(kv_table, 'WHERE "ModelId" = ? ORDER BY rowid', (row["Id"],))]
                if kv:
                    m.setdefault("multi_models", {})[field] = kv
        if table == "Attachments":   # report.xml: file_id only for an attachment whose node exists
            node = (self._select("Nodes", 'WHERE "Id" = ?', (row["NodeId"],)).fetchone()
                    if row["NodeId"] and "Nodes" in self.columns else None)
            if node is not None:
                a["file_id"] = row["NodeId"]
                path = self._select("ReportPaths", 'WHERE "Id" = ?', (row["NodeId"],)).fetchone() \
                    if "ReportPaths" in self.columns else None
                if path is not None:
                    m["fields"]["attachment_extracted_path"] = path["Path"]
        m["db"] = {"table": table, "columns": db_cols}
        if depth == 0 and self.source_link and "SourceInfoId" in cols and row["SourceInfoId"]:
            info = [self._source_info(r) for r in self._select(
                SOURCE_TABLE, f'WHERE "{self.source_link}" = ? ORDER BY rowid', (row["SourceInfoId"],))]
            if info:
                m["source_info"] = info
        return m

    def _source_info(self, r) -> dict:
        """One SourceInfoNodes row as stored, without empty columns; NodePath = path of the node it names, if the row
        has no path itself."""
        info = {k: r[k] for k in r.keys() if r[k] not in (None, "")}
        path, name = info.get("FilePath"), info.get("FileName")
        if path and name and not path.endswith(name):
            self.counts["source path without file name"] += 1
        if not path and not name and info.get("NodeId") and "Nodes" in self.columns:
            node = self._select("Nodes", 'WHERE "Id" = ?', (info["NodeId"],)).fetchone()
            if node is not None and node["AbsolutePath"]:
                info["NodePath"] = node["AbsolutePath"]
        return info

    def _media_items(self, node_id: str) -> dict:
        """report.xml file items (section File) from the MediaAttributes row of a node (MEDIA_ITEMS). An array with
        several elements gives a list, as report.xml gives the item once per value."""
        if "MediaAttributes" not in self.columns:
            return {}
        row = self._select("MediaAttributes", 'WHERE "Id" = ?', (node_id,)).fetchone()
        out = {}
        for col, name in MEDIA_ITEMS.items() if row is not None else ():
            v = row[col] if col in row.keys() else None
            if v is None or v == "":
                continue
            typ = self.types["MediaAttributes"].get(col, "")
            if typ == "boolean":
                v = {"t": "True", "f": "False"}.get(v, v)
            elif typ.endswith("[]"):
                values = pg_array(v)
                if values is not None:
                    values = [x for x in values if x not in (None, "")]
                    if not values:
                        continue
                    v = values[0] if len(values) == 1 else values
            out[name] = v
        return out

    # ------------------------------------------------------------ events
    def files(self) -> Iterator[dict]:
        fs = {r["Id"]: r["Name"] for r in self._select("FileSystems")}
        # Nodes with content in the UFDR (ReportPaths), and nodes without content that an attachment names (as
        # report.xml lists such files as tagged files without content).
        sql = ('SELECT n.*, p."Path" AS "_path" FROM "Nodes" n LEFT JOIN "ReportPaths" p ON p."Id" = n."Id" '
               'WHERE p."Id" IS NOT NULL' + (' OR n."Id" IN (SELECT "NodeId" FROM "Attachments")'
                                             if "Attachments" in self.columns else "") + ' ORDER BY n.rowid')
        cur = self.db.execute(sql) if {"Nodes", "ReportPaths"} <= set(self.columns) else []
        for n in cur:
            items = {"Local Path": n["_path"], "MD5": n["Md5"], "SHA256": n["Sha256"], "Tags": n["Tag"]}
            if "FullPath" in n.keys() and n["FullPath"]:
                items[NODE_PATH_ITEM] = n["FullPath"]
            meta_names: set[str] = set()   # names read from NodesMetaData (Nodes columns win over them)
            for r in self._select("NodesMetaData", 'WHERE "NodeDtoId" = ? ORDER BY rowid', (n["Id"],)):
                v = r["Value"]
                if isinstance(v, str) and v.startswith('"'):
                    try:
                        v = json.loads(v, strict=False)   # values may hold control characters, e.g. NUL
                    except ValueError:
                        pass
                elif v in ("true", "false"):   # JSON boolean; report.xml writes True/False (P: Is Resource File)
                    v = v.capitalize()
                name = r["Name"]
                if name not in items:
                    items[name] = v
                elif name in meta_names and v is not None:   # a name given more than once: every value kept
                    old = items[name]
                    items[name] = (old if isinstance(old, list) else ([] if old is None else [old])) + [v]
                meta_names.add(name)
            for name, v in self._media_items(n["Id"]).items():
                items.setdefault(name, v)
            attrs = {"id": n["Id"], "path": n["AbsolutePath"], "size": n["Size"], "name": n["Name"],
                     "deleted": NODE_DELETED.get(n["Deleted"], n["Deleted"]),
                     "embedded": "true" if n["Type"] == "10" else "false",
                     "extractionId": self.extraction_index.get(n["SourceExtraction"]),
                     "source_index": n["SourceIndex"], "fs": fs.get(n["FileSystemId"]),
                     "decodedApplication": n["SourceApplicationName"], "dedup_hash": n["DedupHash"]}
            times = {k: n[k] for k in ("CreationTime", "ModifyTime", "AccessTime", "ChangeTime", "DeletedTime")
                     if k in n.keys() and n[k]}
            # ImageFormat: same words as report.xml, but also set where report.xml has none (WebP, Opus, WebM)
            db_only = {k: n[k] for k in ("LocationTimeStamp", "LocationPositionId", "Labels", "ParserTags",
                                         "ImageFormat")
                       if k in n.keys() and n[k] not in (None, "", "{}")}
            for k in db_only:
                self.db_only[f"Nodes.{k}"] += 1
            self.counts["files"] += 1
            yield {"attrs": {k: v for k, v in attrs.items() if v is not None},
                   "times": times, "items": {k: v for k, v in items.items() if v is not None},
                   "db": {"table": "Nodes", "columns": db_only}}

    def _chat_keys(self) -> tuple[dict[str, list[str]], set[str]]:
        """({chat Id: [values of InstantMessages.ChatId that mean this chat]}, all such values).

        InstantMessages.ChatId names Chats.Id; for chats whose Id differs from their PaId it can name the PaId instead
        (P: 2 of 271 chats, both with Chats.ChatId NULL, 86 messages; report.xml has these messages inside the chat).
        A ChatId is matched against PaId only if it is no Chats.Id and exactly one chat has that PaId."""
        if "Chats" not in self.columns:
            return {}, set()
        ids = {r[0] for r in self.db.execute('SELECT "Id" FROM "Chats"')}
        keys_of = {i: [i] for i in ids}
        if "PaId" in self.columns["Chats"]:
            by_pa: dict[str, list[str]] = {}
            for cid, pa in self.db.execute('SELECT "Id", "PaId" FROM "Chats" WHERE "PaId" IS NOT NULL'):
                if pa != cid and pa not in ids:
                    by_pa.setdefault(pa, []).append(cid)
            for pa, cids in by_pa.items():
                if len(cids) == 1:
                    keys_of[cids[0]].append(pa)
                else:
                    self.counts["chat PaId shared by several chats (not used)"] += 1
        return keys_of, {k for keys in keys_of.values() for k in keys}

    def events(self) -> Iterator[tuple[str, dict, dict | None]]:
        """Same events as UfdrSource.events(): files first, then models; messages of a chat as "message" with the
        chat as context, then the chat itself."""
        for fd in self.files():
            yield "file", fd, None
        self.tagged_files_done = True
        keys_of, chats = self._chat_keys()
        if "Chats" in self.columns:
            for row in self._select("Chats", "ORDER BY rowid"):
                chat = self.model("Chats", row)
                ctx = {"attrs": chat["attrs"], "fields": chat["fields"],
                       "participants": chat.get("multi_models", {}).get("Participants", [])}
                n = 0
                keys = keys_of.get(row["Id"], [row["Id"]])
                for mrow in self._select("InstantMessages", f'WHERE "ChatId" IN ({",".join("?" * len(keys))}) '
                                                            'ORDER BY rowid', keys):
                    n += 1
                    if mrow["ChatId"] != row["Id"]:
                        self.counts["messages linked by Chats.PaId"] += 1
                    yield "message", self.model("InstantMessages", mrow), ctx
                chat["streamed_messages"] = n
                self.counts["Chats"] += 1
                yield "model", chat, None
        journey_points = set()
        if "Journeys" in self.columns:
            for r in self._select("Journeys"):
                journey_points.update(x for x in (r["FromPointId"], r["ToPointId"]) if x)
        for table, cols in self.columns.items():
            if table in ("Chats",) or "_" in table or not is_model_table(cols):
                continue
            dto = [c for c in cols if c.endswith("DtoId") and c not in NOT_PARENT_LINKS]
            where = " AND ".join(f'"{c}" IS NULL' for c in dto)
            for row in self._select(table, ("WHERE " + where if where else "") + " ORDER BY rowid"):
                if table == "Locations" and row["Id"] in journey_points:
                    continue
                if table == "InstantMessages" and row["ChatId"] in chats:
                    continue
                if table == "InstantMessages":
                    self.counts["messages without chat row"] += 1
                self.counts[table] += 1
                yield "model", self.model(table, row), None

    def device_info(self) -> tuple[list[tuple[str, str, str | None]], str]:
        rows = list(self._select("DeviceInfoEntries", "ORDER BY rowid"))
        one = next(iter(self.extractions), None) if len(self.extractions) == 1 else None
        return ([(r["EntryName"] or "", r["EntryValue"] or "", self.extraction_index.get(r["SourceExtraction"], one))
                 for r in rows], 'DbData/database.db "DeviceInfoEntries"')

    def summary_notes(self) -> list[tuple[str, str]]:
        """What was left out or not understood, for the run log (counts only)."""
        out = list(self.notes)
        for (table, col, code), n in sorted(self.unknown_codes.items()):
            out.append(("warning", f"unknown code {table}.{col} = {code}: {n} row(s), field left empty, number in raw"))
        for key, n in sorted(self.db_only.items()):
            out.append(("info", f"only in database.db, not mapped: {key} ({n} values, kept in raw)"))
        for name, n in sorted(self.not_read.items()):
            out.append(("info", f"only in database.db, not read: table {name} ({n} rows)"))
        if self.counts.get("messages linked by Chats.PaId"):
            out.append(("info", f"{self.counts['messages linked by Chats.PaId']} message(s) linked to their chat by "
                                "Chats.PaId (InstantMessages.ChatId is no Chats.Id)"))
        if self.counts.get("chat PaId shared by several chats (not used)"):
            out.append(("warning", f"{self.counts['chat PaId shared by several chats (not used)']} PaId value(s) "
                                   "shared by several chats: not used to link messages"))
        if self.counts.get("source path without file name"):
            out.append(("warning", f"{self.counts['source path without file name']} {SOURCE_TABLE} row(s) whose FilePath "
                                   "does not end with FileName: sources[].path is FilePath, FileName only in raw"))
        if self.counts.get("messages without chat row"):
            out.append(("info", f"{self.counts['messages without chat row']} message(s) without an existing chat row "
                                "(InstantMessages.ChatId matches no Chats.Id or Chats.PaId): no thread"))
        return out

    # ------------------------------------------------------------ file content (same as UfdrSource)
    def open_member(self, local_path: str):
        return self.zip.open(local_path.replace("\\", "/"))

    def has_member(self, local_path: str) -> bool:
        return local_path.replace("\\", "/") in self.names

    def member_size(self, local_path: str) -> int:
        return self.zip.getinfo(local_path.replace("\\", "/")).file_size
