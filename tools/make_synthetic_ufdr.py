# SPDX-License-Identifier: Apache-2.0
"""Write a synthetic Cellebrite UFDR file for tests and load measurements. All content is invented.

Usage: python make_synthetic_ufdr.py <out.ufdr> [--chats N] [--messages-per-chat N] [--attachment-every N]
                                     [--calls N] [--contacts N] [--locations N] [--filler-files N]
                                     [--filler-size BYTES] [--incomplete] [--sim] [--sd] [--case] [--no-device-info]
                                     [--unassigned] [--no-db] [--db-compression zstd] [--db-extras]
                                     [--xml-duplicate] [--all-call-statuses] [--xml-device-info] [--core-types]
                                     [--conversations] [--file-meta] [--chat-links] [--seed N]

The same content is written twice, as in real UFDRs of reportVersion 8.5: into report.xml and into
DbData/database.db (pg_dump custom format, written by tools/pgdump_writer.py, no PostgreSQL needed), with the same
ids. Like the real file checked on 2026-12-24, report.xml has no 'Device Info' metadata section (the device info is
only in the database) and calls carry Status, not Type. --no-db writes report.xml only (older UFDRs).

Structure used: UFEDLib (github.com/SEilers/UFEDLib, commit df2b125) and IPED (UfedXmlReader.java) for report.xml;
for database.db the tables, columns, codes and links found in a real UFDR (see arca_tools.importers.ufdr.dbreader).
Only the tables and columns the reader needs are written. Child tables are written before their parents.

Test cases (on request):
--db-extras: what only the database has or says differently: a NUL character (~!!~) in a column report.xml does
  not have, a call status code the reader does not know (report.xml: a word it does not know), a node with the same
  content as a tagged file under another path (database only), a chat message whose chat row is missing in the
  database, an attachment whose node does not exist, an image whose capture time report.xml gives in UTC and the
  database as EXIF local time without zone.
--xml-duplicate: one chat message is listed in report.xml a second time at top level (as sauce.py describes).
--db-compression zstd: the dump announces zstd compression, which the standard library cannot read (fallback).
--all-call-statuses: one call per known call status word plus one unknown word.
--core-types: the model types that have a core type since ufdr-importer 0.3.0, incomplete ones included (core_types).
--conversations: chats for the derived conversation label of the LAVA export: one-to-one and group without name,
  group with name, owner not stated (no IsPhoneOwner), no parties at all (CONVERSATIONS).
--file-meta: an image with MediaAttributes (report.xml items of section File, one repeated) and a <RelatedNodes>
  file inside it whose items and timestamps carry the same names.
--chat-links: a chat linked by Chats.PaId, a chat Id with control characters, embedded messages, a quoted
message (chat_links).
As in the real file, a chat's Account and ChatType follow its Messages in report.xml, and every tagged file has the
item CoreFileSystemFileSystemNodeFilePath (database: Nodes.FullPath).

Phone numbers use the unassigned +999 prefix, addresses example.invalid.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import random
import struct
import sys
import tempfile
import uuid
import zipfile
import zlib
from pathlib import Path
from xml.sax.saxutils import quoteattr

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pgdump_writer  # noqa: E402

NS = "http://pa.cellebrite.com/report/2.0"
REPORT_VERSION = "8.5.0.0"
BASE_TIME = datetime.datetime(2026, 3, 1, 8, 0, 0, tzinfo=datetime.timezone.utc)
APPS = ["WhatsApp", "Signal", "Telegram"]
WORDS = ("synthetic test message lorem ipsum meeting tomorrow station coffee train ticket photo call later "
         "address parcel weekend dinner").split()
# report.xml words -> database codes (the reverse of the code tables in arca_tools.importers.ufdr.dbreader)
CODE = {"Deleted": {"Unknown": "0", "Intact": "1", "Deleted": "2", "Trash": "3"},
        "ModelDirections": {"Unknown": "0", "Incoming": "1", "Outgoing": "2"},
        "TelephonyCallStatus": {"Unknown": "0", "Missed": "1", "Established": "2", "Voicemail": "5",
                                "NotEstablishedUnknownReason": "6", "Rejected": "8", "SomethingNew": "7"},
        "MessageStatus": {"Default": "0", "Sent": "1", "Read": "3", "Unread": "4", "Delivered": "9"},
        "InstantMessageType": {"AppMessage": "0", "Sms": "1", "Mms": "2", "Rcs": "4"},
        "ChatType": {"Unknown": "0", "OneOnOne": "1", "Group": "2"},
        "PartyRole": {"General": "0", "To": "1", "From": "2"},
        # model types of --core-types; "SomethingNew" stands for a word/code the reader does not know
        "MailPriority": {"Normal": "0"},
        "AppAction": {"Launch": "0", "Close": "1", "BringToFocus": "2", "SendToBackground": "3", "SomethingNew": "77"},
        "NotificationType": {"General": "0"},
        "ConnectivityMethod": {"Bluetooth": "1", "WiFi": "4"},
        "ConnectivityNature": {"Paired": "3", "Detected": "4"},
        "DeviceType": {"Unknown": "0", "LocationTracker": "12"},
        "SearchItemOrigin": {"Default": "0", "Unknown": "1"},
        "DeviceEventTypes": {"DeviceLockStatus": "4", "PowerEvent": "8", "SomethingNew": "77"},
        "FileDownloadState": {"Canceled": "2"}}
SQL = {"TimeStamp": "timestamp without time zone", "Boolean": "boolean", "TimeSpan": "interval",
       "Int32": "integer", "Int64": "bigint", "String[]": "text[]", **{k: "integer" for k in CODE if k != "Deleted"}}
# files a model was read from (SourceInfoNodes): several per model, several tables per file, no table for XML, Offset -1
SOURCE_NODES = {
    "InstantMessages": [
        {"FileName": "chat.db", "FilePath": "/data/data/com.example/databases/chat.db", "TableNames": "message, chat",
         "Offset": "40960"},
        {"FileName": "prefs.xml", "FilePath": "/data/data/com.example/shared_prefs/prefs.xml", "TableNames": None,
         "Offset": "0"}],
    "Calls": [{"FileName": "calllog.db", "FilePath": "/data/data/com.example/databases/calllog.db",
               "TableNames": "calls", "Offset": "-1"}]}
NULL_UUID = "00000000-0000-0000-0000-000000000000"


def ts(dt: datetime.datetime) -> str:
    ms = dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}+00:00"
    return (f'<value type="TimeStamp" format="TimeStampKnown" formattedTimestamp="{dt.strftime("%Y-%m-%dT%H:%M:%S")}'
            f'+00:00">{ms}</value>')


def db_ts(dt: datetime.datetime) -> str:
    """As PostgreSQL writes a timestamp without time zone: UTC, trailing zeros of the fraction dropped."""
    s = dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return s + (f".{dt.microsecond:06d}".rstrip("0") if dt.microsecond else "")


def field(name: str, ftype: str, value) -> str:
    if ftype.endswith("[]"):   # <multiField>; database.db: an array column
        inner = ftype[:-2]
        return (f'<multiField name="{name}" type="{inner}">'
                + "".join(f'<value type="{inner}"><![CDATA[{v}]]></value>' for v in value or ()) + "</multiField>")
    if value is None or value == "":
        return f'<field name="{name}" type="{ftype}"><empty /></field>'
    if ftype == "TimeStamp":
        return f'<field name="{name}" type="TimeStamp">{ts(value)}</field>'
    return f'<field name="{name}" type="{ftype}"><value type="{ftype}"><![CDATA[{value}]]></value></field>'


class Db:
    """Rows of the synthetic database.db, table by table, with column types."""

    def __init__(self):
        self.tables: dict[str, dict] = {}

    def add(self, table: str, row: dict, types: dict | None = None) -> None:
        t = self.tables.setdefault(table, {"columns": {}, "rows": []})
        for c, v in row.items():
            t["columns"].setdefault(c, (types or {}).get(c, "uuid" if c == "Id" or c.endswith(("DtoId", "Id"))
                                                         and c not in ("ChatId",) else "text"))
        t["rows"].append(row)

    def dump(self, schema: str, order: list[str]) -> list:
        out = []
        for name in sorted(self.tables, key=lambda n: (order.index(n) if n in order else len(order), n)):
            t = self.tables[name]
            cols = list(t["columns"].items())
            out.append((name, cols, [tuple(r.get(c) for c, _ in cols) for r in t["rows"]]))
        return out


class Gen:
    def __init__(self, rnd: random.Random, db: Db):
        self.rnd, self.db = rnd, db
        self.source_index = 1000
        self.extraction: str | None = "0"   # extractionId written on models; None leaves it out
        self.ext_uuid: dict[str, str] = {}

    def uuid(self) -> str:
        return str(uuid.UUID(int=self.rnd.getrandbits(128), version=4))

    def model(self, table: str | None, mtype: str, fields: list, deleted: str = "Intact", children: str = "",
              db_extra: dict | None = None, mid: str | None = None, model_table: bool = True,
              tail: list | None = None, db_types: dict | None = None) -> tuple[str, str]:
        """(xml, id) of one model; with a table, also its database row. fields: [(name, type, value), ...]; tail:
        fields written after the children (real report.xml: a Chat's Account and ChatType follow its Messages)."""
        self.source_index += 1
        mid = mid or self.uuid()
        attrs = (f'type="{mtype}" id="{mid}" deleted_state="{deleted}" decoding_confidence="High" '
                 f'isrelated="False" source_index="{self.source_index}"'
                 + (f' extractionId="{self.extraction}"' if self.extraction is not None else ""))
        xml = (f"<model {attrs}>" + "".join(field(*x) for x in fields) + children
               + "".join(field(*x) for x in tail or ()) + "</model>")
        fields = list(fields) + list(tail or ())
        if table:
            row, types = {"Id": mid}, dict(db_types or {})
            for name, ftype, value in fields:
                col = "ChatId" if (table == "Chats" and name == "Id") else name
                if value is None or value == "":
                    row[col] = None
                elif ftype.endswith("[]"):   # PostgreSQL array literal, every element quoted
                    row[col] = "{" + ",".join('"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
                                              for v in value) + "}"
                elif ftype == "TimeStamp":
                    row[col] = db_ts(value)
                elif ftype == "Boolean":
                    row[col] = {"True": "t", "False": "f"}[value]
                elif ftype in CODE:
                    row[col] = CODE[ftype].get(value, value)
                else:
                    row[col] = value
                types[col] = SQL.get(ftype, "text")
            if model_table:
                ext = self.ext_uuid.get(self.extraction or "0")
                row.update(Deleted=CODE["Deleted"][deleted], DecodingConfidence="0", SourceExtraction=ext,
                           SourceIndex=str(self.source_index))
                types.update(Deleted="smallint", DecodingConfidence="integer", SourceIndex="bigint")
            row.update(db_extra or {})
            if table in SOURCE_NODES and model_table:   # source in the evidence, only in the database here
                sid = str(uuid.uuid5(uuid.NAMESPACE_OID, mid))
                row["SourceInfoId"] = sid
                self.db.add("SourceInfos", {"Id": sid})
                for k, node in enumerate(SOURCE_NODES[table]):
                    self.db.add("SourceInfoNodes", {"Id": str(uuid.uuid5(uuid.NAMESPACE_OID, f"{sid}/{k}")),
                                                    "SourceInfoDtoId": sid, **node})
            self.db.add(table, row, types)
        return xml, mid

    def party(self, table: str, parent: str, identifier: str, name: str | None, role: str | None,
              owner: bool | None) -> str:
        """owner None: IsPhoneOwner is not written (the source does not say)."""
        fields = [("Identifier", "String", identifier)] + ([("Role", "PartyRole", role)] if role else []) + \
                 [("Name", "String", name)] + \
                 ([("IsPhoneOwner", "Boolean", "True" if owner else "False")] if owner is not None else [])
        xml, _ = self.model(table, "Party", fields, "Unknown", db_extra={"ReferenceId": parent}, model_table=False)
        return xml


def png(payload: bytes) -> bytes:
    """A valid 1x1 PNG with a tEXt chunk, so every synthetic image has its own content."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"\x00\x00\x00\x00"
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"tEXt", b"Comment\x00" + payload) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


CONVERSATIONS = [
    # (chat Id field, ChatType, chat Name, parties [(identifier, name, IsPhoneOwner)], messages [(from, [to])])
    # by party index; 0 is the owner where the chat has one
    ("one-to-one-no-name@chat.example.invalid", "OneOnOne", None,
     [("+999 0000000", None, True), ("+999 6000001", "Conv Peer A", False)], [(1, [0]), (0, [1])]),
    ("group-named@chat.example.invalid", "Group", "Synthetic Group",
     [("+999 0000000", None, True), ("+999 6000002", "Conv Peer B", False), ("+999 6000003", "Conv Peer C", False)],
     [(1, [0, 2]), (0, [1, 2])]),
    # five others, one without name: first three by name plus "+2"; Peer D only in the second message
    ("group-no-name@chat.example.invalid", "Group", None,
     [("+999 0000000", None, True), ("+999 6000014", "Conv Peer G", False), ("+999 6000011", "Conv Peer E", False),
      ("+999 6000013", None, False), ("+999 6000012", "Conv Peer F", False), ("+999 6000010", "Conv Peer D", False)],
     [(1, [0, 2, 3]), (4, [0, 1, 2, 3, 5]), (0, [1, 2, 3, 4])]),
    # IsPhoneOwner not written for anyone: the owner's number stays in the label (not guessed)
    ("owner-unknown@chat.example.invalid", "OneOnOne", None,
     [("+999 0000000", None, None), ("+999 6000020", "Conv Peer H", None)], [(1, [0]), (0, [1])]),
    ("no-parties@chat.example.invalid", "Unknown", None, [], [(None, []), (None, [])]),
]


def conversations(g: Gen, models: list, owner: str) -> None:
    """Chats for the derived conversation label of the LAVA export (CONVERSATIONS), in report.xml and database.db."""
    for c, (cid, ctype, name, parties, messages) in enumerate(CONVERSATIONS):
        chat_id = g.uuid()
        start = BASE_TIME + datetime.timedelta(days=20 + c)
        msgs = []
        for m, (frm, to) in enumerate(messages):
            mid = g.uuid()
            children = ""
            if frm is not None:
                ident, pname, own = parties[frm]
                children += ('<modelField name="From" type="Party">'
                             + g.party("InstantMessages_From", mid, ident, pname, "From", own) + "</modelField>")
            if to:
                children += ('<multiModelField name="To" type="Party">'
                             + "".join(g.party("InstantMessages_To", mid, parties[i][0], parties[i][1], "To",
                                               parties[i][2]) for i in to) + "</multiModelField>")
            xml, _ = g.model("InstantMessages", "InstantMessage",
                             [("Source", "String", "WhatsApp"), ("Body", "String", f"conversation {c} message {m}"),
                              ("TimeStamp", "TimeStamp", start + datetime.timedelta(minutes=m)),
                              ("Type", "InstantMessageType", "AppMessage")],
                             mid=mid, db_extra={"ChatId": chat_id}, children=children)
            msgs.append(xml)
        parts = "".join(g.party("Chats_Participants", chat_id, ident, pname, None, own)
                        for ident, pname, own in parties)
        xml, _ = g.model("Chats", "Chat", [("Source", "String", "WhatsApp"), ("Id", "String", cid),
                                           ("Name", "String", name), ("StartTime", "TimeStamp", start)], mid=chat_id,
                         children='<multiModelField name="Participants" type="Party">' + parts + "</multiModelField>"
                                  + '<multiModelField name="Messages" type="InstantMessage">' + "".join(msgs)
                                  + "</multiModelField>", tail=[("ChatType", "ChatType", ctype)])
        models.append(("Chat", xml))


def chat_links(g: Gen, models: list, owner: str) -> None:
    """--chat-links, as found in a real UFDR 8.5: (1) a chat without Id field whose database row has ChatId NULL and a
    PaId other than its Id; its messages name the PaId in InstantMessages.ChatId. (2) a chat whose Id holds control
    characters: kept in database.db, written as "_" in report.xml. (3) a message with two embedded messages
    (report.xml: EmbeddedInstantMessage; database.db: rows with IsEmbeddedOnly true and no link to the parent): one
    whose ChatId names the chat, one whose ChatId names nothing. (4) the parent of (3) quotes a message."""
    start = BASE_TIME + datetime.timedelta(days=60)
    bool_t = {"IsEmbeddedOnly": "boolean"}

    def message(mid, chat_key, body, minute, children="", embedded_only="f"):
        frm = g.party("InstantMessages_From", mid, "+999 7000000", "Link Peer", "From", False)
        xml, _ = g.model("InstantMessages", "InstantMessage",
                         [("Source", "String", "WhatsApp"), ("Body", "String", body),
                          ("TimeStamp", "TimeStamp", start + datetime.timedelta(minutes=minute))],
                         mid=mid, db_extra={"ChatId": chat_key, "IsEmbeddedOnly": embedded_only}, db_types=bool_t,
                         children='<modelField name="From" type="Party">' + frm + "</modelField>" + children)
        return xml

    def chat(chat_id, id_db, id_xml, msgs, pa_id):
        xml, _ = g.model("Chats", "Chat", [("Source", "String", "WhatsApp")]
                         + ([("Id", "String", id_xml)] if id_xml is not None else [])
                         + [("StartTime", "TimeStamp", start)], mid=chat_id,
                         children='<multiModelField name="Messages" type="InstantMessage">' + "".join(msgs)
                                  + "</multiModelField>",
                         tail=[("Account", "String", owner), ("ChatType", "ChatType", "OneOnOne")],
                         db_extra={"ChatId": id_db, "PaId": pa_id})
        models.append(("Chat", xml))

    # (1) linked by PaId, no Id field
    chat_id, pa_id = g.uuid(), g.uuid()
    chat(chat_id, None, None, [message(g.uuid(), pa_id, f"linked by PaId {k}", k) for k in range(2)], pa_id)
    # (2) control characters in the Id
    chat_id = g.uuid()
    chat(chat_id, "\x01\x02ctl@chat.example.invalid", "__ctl@chat.example.invalid",
         [message(g.uuid(), chat_id, "control characters", 5)], chat_id)
    # (3) embedded messages
    chat_id, parent = g.uuid(), g.uuid()
    e1 = message(g.uuid(), chat_id, "embedded, chat named", 10, embedded_only="t")
    e2 = message(g.uuid(), g.uuid(), "embedded, chat not named", 11, embedded_only="t")
    # (4) the parent also quotes a message: QuotedMessageData with OriginalMessageID (report.xml MessageExtraData,
    # database.db InstantMessageExtraDatas)
    quote, _ = g.model("InstantMessageExtraDatas", "QuotedMessageData",
                       [("OriginalMessageID", "String", "quoted-original-0001")],
                       db_extra={"InstantMessageDtoId": parent, "Discriminator": "QuotedMessageDataDto"},
                       model_table=False)
    msgs = [message(parent, chat_id, "parent with embedded", 12,
                    '<multiModelField name="EmbeddedInstantMessage" type="InstantMessage">' + e1 + e2
                    + "</multiModelField>"
                    + '<multiModelField name="MessageExtraData" type="QuotedMessageData">' + quote
                    + "</multiModelField>")]
    chat(chat_id, "embedded@chat.example.invalid", "embedded@chat.example.invalid", msgs, chat_id)


def core_types(a, g: Gen, models: list, tagged, owner: str) -> None:
    """Models with a core type since ufdr-importer 0.3.0, with the field names and codes of a real UFDR 8.5. Each type
    has a complete model; besides: an e-mail without Body but with Snippet, a VisitedPage without LastVisited and one
    without Url, an AppsUsageLog without StartTime and one without Identifier, an ApplicationUsage without ActiveTime
    and LaunchCount, and a Notification without TimeStamp among the RelatedModels of an InstalledApplication that has a
    time. With --db-extras also an AppsUsageLog Action and a DeviceEvent EventType that the importer does not know
    (report.xml: a new word, database.db: a new code)."""
    t0 = BASE_TIME + datetime.timedelta(days=40)
    at = lambda minutes: t0 + datetime.timedelta(minutes=minutes)   # noqa: E731

    def add(table, mtype, fields, children="", deleted="Intact", mid=None):
        xml, mid = g.model(table, mtype, fields, deleted, children, mid=mid)
        models.append((mtype, xml))
        return mid

    # Email: From (owner), To, Cc, one stored and one missing attachment; a second one without Body
    eid = g.uuid()
    frm = g.party("Emails_From", eid, "owner@example.invalid", "Synthetic Owner", "From", True)
    to = g.party("Emails_To", eid, "peer@example.invalid", "Synthetic Peer", "To", False)
    cc = g.party("Emails_Cc", eid, "copy@example.invalid", None, None, False)
    fid, local = tagged("Image", "mail-photo.png", "/data/media/0/Download/mail-photo.png", png(b"mail photo"), at(0))
    att, _ = g.model("Attachments", "Attachment", [("Filename", "String", "mail-photo.png"),
                                                   ("ContentType", "String", "image/png")],
                     db_extra={"NodeId": fid, "EmailDtoId": eid}, model_table=False)
    att = att.replace('type="Attachment"', f'type="Attachment" file_id={quoteattr(fid)}', 1)
    att = att.replace("</model>", field("attachment_extracted_path", "String", local) + "</model>")
    gone, _ = g.model("Attachments", "Attachment", [("Filename", "String", "invoice.pdf")],
                      db_extra={"NodeId": g.uuid(), "EmailDtoId": eid}, model_table=False)
    add("Emails", "Email", [("Source", "String", "Gmail"), ("Account", "String", "owner@example.invalid"),
                            ("Subject", "String", "Synthetic subject"), ("Body", "String", "Synthetic mail body"),
                            ("TimeStamp", "TimeStamp", at(1)), ("Status", "MessageStatus", "Read"),
                            ("Priority", "MailPriority", "Normal"), ("Folder", "String", "Sent"),
                            ("Labels", "String[]", ["Sent", "Important"])],
        '<modelField name="From" type="Party">' + frm + "</modelField>"
        + '<multiModelField name="To" type="Party">' + to + "</multiModelField>"
        + '<multiModelField name="Cc" type="Party">' + cc + "</multiModelField>"
        + '<multiModelField name="Attachments" type="Attachment">' + att + gone + "</multiModelField>", mid=eid)
    eid = g.uuid()
    frm = g.party("Emails_From", eid, "peer@example.invalid", None, "From", False)
    add("Emails", "Email", [("Source", "String", "Gmail"), ("Subject", "String", "Snippet only"),
                            ("Snippet", "String", "Synthetic snippet"), ("TimeStamp", "TimeStamp", at(2)),
                            ("Status", "MessageStatus", "Unread")],
        '<modelField name="From" type="Party">' + frm + "</modelField>", mid=eid)
    # VisitedPage
    add("VisitedPages", "VisitedPage", [("Source", "String", "Chrome"), ("Url", "String", "https://example.invalid/a"),
                                        ("Title", "String", "Synthetic page"), ("VisitCount", "Int32", "3"),
                                        ("LastVisited", "TimeStamp", at(3))])
    add("VisitedPages", "VisitedPage", [("Source", "String", "Chrome"), ("Url", "String", "https://example.invalid/b"),
                                        ("VisitCount", "Int32", "0")])
    add("VisitedPages", "VisitedPage", [("Source", "String", "Chrome"), ("LastVisited", "TimeStamp", at(4))])
    # AppsUsageLog
    for action, app, when in (("Launch", "com.example.one", at(5)), ("BringToFocus", "com.example.one", at(6)),
                              ("SomethingNew", "com.example.one", at(7)), ("Close", None, at(8)),
                              ("SendToBackground", "com.example.two", None)):
        if action == "SomethingNew" and not a.db_extras:
            continue
        add("AppsUsageLogs", "AppsUsageLog", [("Source", "String", "Usage Stats"), ("Identifier", "String", app),
                                              ("Action", "AppAction", action), ("StartTime", "TimeStamp", when)])
    # ApplicationUsage
    add("ApplicationUsages", "ApplicationUsage",
        [("Source", "String", "Digital Wellbeing"), ("Identifier", "String", "com.example.one"),
         ("Name", "String", "Example One"), ("LaunchCount", "Int32", "5"), ("ActiveTime", "TimeSpan", "1.02:03:04.5"),
         ("BackgroundTime", "TimeSpan", "00:00:10"), ("LastLaunch", "TimeStamp", at(9)),
         ("StartTime", "TimeStamp", at(0)), ("EndTime", "TimeStamp", at(60))])
    add("ApplicationUsages", "ApplicationUsage",
        [("Source", "String", "Digital Wellbeing"), ("Identifier", "String", "com.example.two"),
         ("StartTime", "TimeStamp", at(0)), ("EndTime", "TimeStamp", at(60))])
    # Notification (with a participant), and one without time below an InstalledApplication
    nid = g.uuid()
    part = g.party("Notifications_Participants", nid, "+999 5000000", "Synthetic Sender", "General", False)
    add("Notifications", "Notification",
        [("Source", "String", "Messenger"), ("Subject", "String", "Synthetic title"),
         ("Body", "String", "Synthetic notification text"), ("Status", "MessageStatus", "Read"),
         ("Type", "NotificationType", "General"), ("TimeStamp", "TimeStamp", at(10))],
        '<multiModelField name="Participants" type="Party">' + part + "</multiModelField>", mid=nid)
    related, _ = g.model("Notifications", "Notification", [("Source", "String", "Store"),
                                                           ("Subject", "String", "Related, no time")])
    add("InstalledApplications", "InstalledApplication",
        [("Identifier", "String", "com.example.store"), ("PurchaseDate", "TimeStamp", at(11))],
        "<RelatedModels>" + related + "</RelatedModels>")
    # DeviceConnectivity, SearchedItem, DeviceEvent, FileDownload
    add("DeviceConnectivities", "DeviceConnectivity",
        [("Source", "String", "Bluetooth"), ("ConnectivityMethod", "ConnectivityMethod", "Bluetooth"),
         ("ConnectivityNature", "ConnectivityNature", "Paired"), ("DeviceName", "String", "Synthetic Headset"),
         ("DeviceType", "DeviceType", "Unknown"), ("StartTime", "TimeStamp", at(12))])
    add("SearchedItems", "SearchedItem",
        [("Source", "String", "Chrome"), ("Value", "String", "synthetic search"), ("Origin", "SearchItemOrigin", "Default"),
         ("TimeStamp", "TimeStamp", at(13)), ("SearchResults", "String[]", ["https://example.invalid/result"])])
    for k, (etype, value) in enumerate((("DeviceLockStatus", "Unlocked"), ("PowerEvent", "Power off"),
                                        ("SomethingNew", "Odd"))):
        if etype == "SomethingNew" and not a.db_extras:
            continue
        add("DeviceEvents", "DeviceEvent", [("Source", "String", "System"), ("EventType", "DeviceEventTypes", etype),
                                            ("Value", "String", value), ("StartTime", "TimeStamp", at(14 + k))])
    add("FileDownloads", "FileDownload",
        [("Source", "String", "Chrome"), ("Url", "String", "https://example.invalid/file.zip"),
         ("DownloadState", "FileDownloadState", "Canceled"), ("FileSize", "Int64", "1024"),
         ("BytesReceived", "Int64", "0"), ("StartTime", "TimeStamp", at(20)), ("EndTime", "TimeStamp", at(21)),
         ("DownloadURLChains", "String[]", ["https://example.invalid/r", "https://example.invalid/file.zip"])])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out", type=Path)
    ap.add_argument("--chats", type=int, default=3)
    ap.add_argument("--messages-per-chat", type=int, default=4)
    ap.add_argument("--attachment-every", type=int, default=3, help="every n-th message has an image (0 = none)")
    ap.add_argument("--calls", type=int, default=3)
    ap.add_argument("--contacts", type=int, default=3)
    ap.add_argument("--locations", type=int, default=3)
    ap.add_argument("--filler-files", type=int, default=2, help="tagged files that no model references")
    ap.add_argument("--filler-size", type=int, default=2048)
    ap.add_argument("--device-db", action="store_true", help="accepted for compatibility; the database is written "
                                                             "by default now")
    ap.add_argument("--no-db", action="store_true", help="write report.xml only, no DbData (older UFDRs)")
    ap.add_argument("--db-compression", choices=["zstd"], help="announce a compression the reader cannot read")
    ap.add_argument("--db-extras", action="store_true", help="content that only the database has (see above)")
    ap.add_argument("--xml-duplicate", action="store_true", help="list one chat message twice in report.xml")
    ap.add_argument("--all-call-statuses", action="store_true", help="one call per call status word")
    ap.add_argument("--xml-device-info", action="store_true", help="also write the 'Device Info' metadata section "
                                                                    "into report.xml (older reports)")
    ap.add_argument("--sim", action="store_true",
                    help="add a second extraction (SIM card, extractionId 1) that holds the contacts")
    ap.add_argument("--sd", action="store_true",
                    help="add a third extraction (memory card, extractionId 2, no Device Info) holding the filler files")
    ap.add_argument("--case", action="store_true", help="write <caseInformation> with case and evidence number")
    ap.add_argument("--no-device-info", action="store_true", help="write no Device Info (e.g. a memory card)")
    ap.add_argument("--unassigned", action="store_true", help="write the last contact without extractionId")
    ap.add_argument("--incomplete", action="store_true",
                    help="also write incomplete items as seen in real UFDRs: messages without body whose attachment "
                         "is a tagged file without content, has only a URL, or is absent; a call without TimeStamp "
                         "and parties; a contact without name and entries; a location without TimeStamp")
    ap.add_argument("--core-types", action="store_true",
                    help="also write Email, VisitedPage, AppsUsageLog, ApplicationUsage, Notification, "
                         "DeviceConnectivity, SearchedItem, DeviceEvent and FileDownload models (see core_types)")
    ap.add_argument("--conversations", action="store_true",
                    help="also write chats without name, with and without owner, and without parties "
                         "(CONVERSATIONS)")
    ap.add_argument("--file-meta", action="store_true",
                    help="also write an image with media attributes (database: MediaAttributes) and a related file "
                         "(report.xml: <RelatedNodes>) whose items carry the same names")
    ap.add_argument("--chat-links", action="store_true",
                    help="also write a chat linked by PaId without Id field, a chat Id with control characters and "
                         "embedded messages (see chat_links)")
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args(argv)
    if a.out.exists():
        raise SystemExit(f"{a.out} exists")
    rnd = random.Random(a.seed)
    db = Db()
    g = Gen(rnd, db)
    project_id, device_id = g.uuid(), g.uuid()
    extractions = [("0", "Synthetic extraction", "FileSystem", "3", "Synthetic phone")]
    if a.sim:
        extractions.append(("1", "SIM", "SIM", "9", "Synthetic SIM card"))
    if a.sd:
        extractions.append(("2", "SD Card", "FileSystem", "3", "Synthetic memory card"))
    for xid, name, _xtype, code, full in extractions:
        g.ext_uuid[xid] = g.uuid()
        db.add("ExtractionInfos", {"Id": g.ext_uuid[xid], "Index": xid, "Name": name, "Type": code,
                                   "DeviceName": full.replace("Synthetic ", "").title(), "FullDeviceName": full},
               {"Index": "integer", "Type": "integer"})
    fs_id = g.uuid()
    db.add("FileSystems", {"Id": fs_id, "Name": "Data"})
    owner = "+999 0000000"
    files_xml: list[str] = []
    payloads: list[tuple[str, bytes]] = []   # (local path in the ZIP, content)
    file_extraction = ["0"]                  # extractionId written on tagged files

    def item_xml(items) -> str:
        return "".join(f'<item name={quoteattr(k)}><![CDATA[{v}]]></item>' for k, v in items)

    def tagged(category: str, name: str, device_path: str, data: bytes, when: datetime.datetime,
               extra: dict | None = None, content: bool = True, db_meta: dict | None = None,
               media: list | None = None, related: str = "", xml_items: list | None = None) -> tuple[str, str]:
        """A tagged file (report.xml) and its node (database.db); its UFED class is Tags / Nodes.Tag. As in the real
        UFDR, report.xml has the item CoreFileSystemFileSystemNodeFilePath (section MetaData) for every file, the
        database Nodes.FullPath. media: [(MediaAttributes column, column type, report.xml item, value)], report.xml
        items of section File; an array value gives one item per element. related: <RelatedNodes> xml."""
        fid = g.uuid()
        local = f"files\\{category}\\{name}"
        if content:
            payloads.append((local.replace("\\", "/"), data))
        items = {"Local Path": local, "MD5": hashlib.md5(data).hexdigest(), "SHA256": hashlib.sha256(data).hexdigest(),
                 "Tags": category, **(extra or {})}
        media_items = [(item, x) for _col, _typ, item, v in media or () for x in (v if isinstance(v, list) else [v])]
        files_xml.append(
            f'<file fs="Data" fsid="{fs_id}" path={quoteattr(device_path)} size="{len(data)}" id="{fid}" '
            f'extractionId="{file_extraction[0]}" deleted="Intact" embedded="false" isrelated="False">'
            f'<accessInfo><timestamp name="CreationTime">{when.isoformat(timespec="milliseconds")}</timestamp>'
            f'<timestamp name="ModifyTime">{when.isoformat(timespec="milliseconds")}</timestamp></accessInfo>'
            '<metadata section="File">' + item_xml(list(items.items()) + media_items + list(xml_items or ()))
            + "</metadata>"
            '<metadata section="MetaData">' + item_xml([("CoreFileSystemFileSystemNodeFilePath", device_path)])
            + "</metadata>" + related + "</file>")
        node(fid, name, device_path, data, category, when, local if content else None, {**(extra or {}),
                                                                                        **(db_meta or {})})
        if media:
            row, types = {"Id": fid}, {}
            for col, typ, _item, v in media:
                row[col] = ("{" + ",".join(f'"{x}"' for x in v) + "}") if isinstance(v, list) else \
                    ({"True": "t", "False": "f"}[v] if typ == "boolean" else v)
                types[col] = typ
            db.add("MediaAttributes", row, types)
        return fid, local

    def node(nid, name, device_path, data, category, when, report_path, extra=None):
        db.add("Nodes", {"Id": nid, "Type": "2", "Name": name, "AbsolutePath": device_path, "FullPath": device_path,
                         "Size": str(len(data)),
                         "Md5": hashlib.md5(data).hexdigest(), "Sha256": hashlib.sha256(data).hexdigest(),
                         "Tag": category, "Deleted": "1", "SourceExtraction": g.ext_uuid[file_extraction[0]],
                         "SourceIndex": "1", "FileSystemId": fs_id, "CreationTime": db_ts(when),
                         "ModifyTime": db_ts(when), "SourceApplicationName": None, "DedupHash": None},
               {"Type": "integer", "Size": "bigint", "Deleted": "smallint", "SourceIndex": "bigint",
                "CreationTime": "timestamp without time zone", "ModifyTime": "timestamp without time zone"})
        if report_path:
            db.add("ReportPaths", {"Id": nid, "Path": report_path.replace("\\", "/")})
        for k, v in (extra or {}).items():   # NodesMetaData values are JSON strings in the database
            db.add("NodesMetaData", {"Id": g.uuid(), "NodeDtoId": nid, "Name": k, "Value": json.dumps(v)})

    models: list[tuple[str, str]] = []       # (model type, xml) in report.xml order
    n_msg = 0
    duplicate_xml = None
    for c in range(a.chats):
        app = APPS[c % len(APPS)]
        peer = f"+999 {1000000 + c:07d}"
        start = BASE_TIME + datetime.timedelta(days=c)
        chat_id = g.uuid()
        msgs = []
        for m in range(a.messages_per_chat):
            n_msg += 1
            when = start + datetime.timedelta(minutes=7 * m)
            out = m % 2 == 1
            body = " ".join(rnd.choice(WORDS) for _ in range(rnd.randint(3, 12)))
            mid = g.uuid()
            att = ""
            if a.attachment_every and n_msg % a.attachment_every == 0:
                name = f"IMG-{when:%Y%m%d}-WA{n_msg:06d}.png"
                fid, local = tagged("Image", name, f"/data/media/0/{app}/Media/{name}",
                                    png(f"synthetic image {n_msg}".encode()), when)
                att, _ = g.model("Attachments", "Attachment", [("Filename", "String", name),
                                                               ("ContentType", "String", "image/png")],
                                 db_extra={"NodeId": fid, "InstantMessageDtoId": mid}, model_table=False)
                att = att.replace('type="Attachment"', f'type="Attachment" file_id={quoteattr(fid)}', 1)
                att = att.replace("</model>", field("attachment_extracted_path", "String", local) + "</model>")
            if a.db_extras and c == 0 and m == 0:   # an attachment whose node does not exist (both: no file)
                miss, _ = g.model("Attachments", "Attachment", [("Filename", "String", "gone.jpg")],
                                  db_extra={"NodeId": g.uuid(), "InstantMessageDtoId": mid}, model_table=False)
                att += miss
            frm = g.party("InstantMessages_From", mid, owner if out else peer, None if out else f"Synthetic Peer {c}",
                          "From", out)
            to = g.party("InstantMessages_To", mid, peer if out else owner, f"Synthetic Peer {c}" if out else None,
                         "To", not out)
            db_chat = chat_id if not (a.db_extras and c == 0 and m == 1) else g.uuid()   # chat row missing
            xml, _ = g.model("InstantMessages", "InstantMessage",
                             [("Source", "String", app), ("Body", "String", body),
                              ("Identifier", "String", g.uuid().replace("-", "").upper()),
                              ("TimeStamp", "TimeStamp", when), ("Status", "MessageStatus", "Sent" if out else "Read"),
                              ("Type", "InstantMessageType", "AppMessage")],
                             "Deleted" if m == 5 else "Intact", mid=mid, db_extra={"ChatId": db_chat},
                             children='<modelField name="From" type="Party">' + frm + "</modelField>"
                                      + '<multiModelField name="To" type="Party">' + to + "</multiModelField>"
                                      + f'<multiModelField name="Attachments" type="Attachment">{att}'
                                        "</multiModelField>")
            msgs.append(xml)
            if a.xml_duplicate and duplicate_xml is None:
                duplicate_xml = xml
        parts = (g.party("Chats_Participants", chat_id, peer, f"Synthetic Peer {c}", None, False)
                 + g.party("Chats_Participants", chat_id, owner, None, None, True))
        xml, _ = g.model("Chats", "Chat", [("Source", "String", app), ("Id", "String", f"{peer.replace(' ', '')}@chat.example.invalid"),
                                           ("Name", "String", f"Synthetic Peer {c}"),
                                           ("StartTime", "TimeStamp", start)], mid=chat_id,
                         children='<multiModelField name="Participants" type="Party">' + parts + "</multiModelField>"
                                  + '<multiModelField name="Messages" type="InstantMessage">' + "".join(msgs)
                                  + "</multiModelField>",
                         tail=[("Account", "String", owner), ("ChatType", "ChatType", "OneOnOne")])
        models.append(("Chat", xml))
    if a.conversations:
        conversations(g, models, owner)
    if a.chat_links:
        chat_links(g, models, owner)
    if duplicate_xml:
        models.append(("InstantMessage", duplicate_xml))

    def call(i, when, out, status, peer, with_time=True, with_parties=True):
        cid = g.uuid()
        parties = ""
        if with_parties:
            parties = (g.party("Calls_Parties", cid, owner, None, "From" if out else "To", True)
                       + g.party("Calls_Parties", cid, peer, f"Synthetic Caller {i}", "To" if out else "From", False))
        fields = [("Source", "String", "Phone"), ("Direction", "ModelDirections", "Outgoing" if out else "Incoming")]
        if status:
            fields.append(("Status", "TelephonyCallStatus", status))
        if with_time:
            fields += [("TimeStamp", "TimeStamp", when), ("Duration", "TimeSpan", f"00:{i % 60:02d}:{(7 * i) % 60:02d}"),
                       ("VideoCall", "Boolean", "False")]
        xml, _ = g.model("Calls", "Call", fields, mid=cid,
                         children=('<multiModelField name="Parties" type="Party">' + parties + "</multiModelField>")
                         if parties else "")
        models.append(("Call", xml))

    for i in range(a.calls):
        out = i % 2 == 0
        call(i, BASE_TIME + datetime.timedelta(hours=3 * i), out, "Missed" if not out else "Established",
             f"+999 {2000000 + i:07d}")
    if a.all_call_statuses:
        words = [w for w in CODE["TelephonyCallStatus"] if a.db_extras or w != "SomethingNew"]
        for k, word in enumerate(words):
            call(100 + k, BASE_TIME + datetime.timedelta(hours=50 + k), False, word, f"+999 {2100000 + k:07d}")
    elif a.db_extras:
        call(199, BASE_TIME + datetime.timedelta(hours=99), False, "SomethingNew", "+999 2199999")
    for i in range(a.contacts):
        g.extraction = "1" if a.sim else "0"
        if a.unassigned and i == a.contacts - 1:
            g.extraction = None
        kid = g.uuid()
        entries = ""
        for etype, domain, cat, value in (("PhoneNumber", "Phone", "Mobile", f"+999 {3000000 + i:07d}"),
                                          ("EmailAddress", "Email", "Home", f"contact{i}@example.invalid")):
            exml, _ = g.model("ContactEntries", etype, [("Category", "String", cat), ("Value", "String", value)],
                              db_extra={"ContactDtoId": kid, "Discriminator": f"{etype}Dto", "Domain": domain},
                              model_table=False)
            entries += exml
        extra = {"Notes": "a~!!~b"} if a.db_extras and i == 0 else None   # NUL marker, column not in report.xml
        xml, _ = g.model("Contacts", "Contact", [("Source", "String", "Phone"), ("Name", "String", f"Synthetic Contact {i}"),
                                                 ("Account", "String", None),
                                                 ("TimeCreated", "TimeStamp", BASE_TIME - datetime.timedelta(days=i))],
                         mid=kid, db_extra=extra,
                         children='<multiModelField name="Entries" type="ContactEntry">' + entries + "</multiModelField>")
        models.append(("Contact", xml))
    g.extraction = "0"

    def location(i, with_time=True, name=True):
        lid, pid = g.uuid(), g.uuid()
        pos, _ = g.model("Coordinates", "Coordinate", [("Latitude", "Double", f"{50 + (i % 1000) / 1000:.6f}"),
                                                       ("Longitude", "Double", f"{8 + (i % 997) / 1000:.6f}")],
                         mid=pid, model_table=False)
        fields = [("Source", "String", "Google Maps")]
        if with_time:
            fields.append(("TimeStamp", "TimeStamp", BASE_TIME + datetime.timedelta(minutes=13 * i)))
        if name:
            fields += [("Name", "String", f"Synthetic place {i}"), ("GpsHorizontalAccuracy", "Double", "12.5")]
        xml, _ = g.model("Locations", "Location", fields, mid=lid, db_extra={"PositionId": pid},
                         children='<modelField name="Position" type="Coordinate">' + pos + "</modelField>")
        models.append(("Location", xml))

    for i in range(a.locations):
        location(i)
    if a.incomplete:
        when = BASE_TIME + datetime.timedelta(days=30)
        fid, _local = tagged("Image", "missing.jpg", "/data/media/0/DCIM/missing.jpg", b"\xff\xd8\xff", when,
                             content=False)   # listed in taggedFiles, content not in the ZIP
        tagged("Video", "VID_0001.mp4", "/data/media/0/DCIM/Camera/VID_0001.mp4", b"\x00\x00\x00\x18ftypmp42",
               when, {"EXIFCaptureTime": "2026-02-01T10:00:00.000+01:00", "Width": "1920", "Height": "1080",
                      "EXIFCameraMaker": "Synthetic", "EXIFCameraModel": "Cam 1",
                      "Associated Location Latitude": "50.1", "Associated Location Longitude": "8.6",
                      "ExifEnumOrientation": "1"})
        tagged("Document", "report.pdf", "/data/media/0/Download/report.pdf", b"%PDF-1.4 synthetic", when,
               {"Capture Timestamp": "01/02/2026 10:00:00"})
        tagged("Database", "app.db", "/data/data/com.example/databases/app.db", b"SQLite format 3\x00", when)
        for k, kind in enumerate(("no_content", "url_only", "empty")):
            mid = g.uuid()
            att = ""
            if kind == "no_content":
                att, _ = g.model("Attachments", "Attachment", [("Filename", "String", "missing.jpg"),
                                                               ("ContentType", "String", "image/jpeg")],
                                 db_extra={"NodeId": fid, "InstantMessageDtoId": mid}, model_table=False)
                att = att.replace('type="Attachment"', f'type="Attachment" file_id={quoteattr(fid)}', 1)
            elif kind == "url_only":
                att, _ = g.model("Attachments", "Attachment", [("URL", "String", "https://example.invalid/shared/item")],
                                 db_extra={"NodeId": g.uuid(), "InstantMessageDtoId": mid}, model_table=False)
            frm = g.party("InstantMessages_From", mid, "+999 4000000", None, "From", False)
            xml, _ = g.model("InstantMessages", "InstantMessage",
                             [("Source", "String", "WhatsApp"), ("TimeStamp", "TimeStamp", when + datetime.timedelta(minutes=k)),
                              ("Type", "InstantMessageType", "AppMessage")],
                             "Deleted" if kind == "empty" else "Intact", mid=mid, db_extra={"ChatId": NULL_UUID},
                             children='<modelField name="From" type="Party">' + frm + "</modelField>"
                                      + f'<multiModelField name="Attachments" type="Attachment">{att}</multiModelField>')
            models.append(("InstantMessage", xml))
        xml, _ = g.model("Calls", "Call", [("Source", "String", "Synthetic VoIP"),
                                           ("Direction", "ModelDirections", "Incoming")])
        models.append(("Call", xml))
        xml, _ = g.model("Contacts", "Contact", [("Source", "String", "Phone")])
        models.append(("Contact", xml))
        location(900, with_time=False, name=False)
    if a.core_types:
        core_types(a, g, models, tagged, owner)
    if a.file_meta:   # media attributes, and a related file whose items carry the same names (real UFDR 8.5)
        when = BASE_TIME + datetime.timedelta(days=50)
        rel_id, rel_when = g.uuid(), when - datetime.timedelta(days=3)
        rel_data = png(b"related original")
        node(rel_id, "original.png", "/data/media/0/DCIM/.thumbnails/original.png", rel_data, "Image", rel_when, None,
             {"Camera Model": "Related Cam"})   # in the database a node of its own, no content in the UFDR
        related = (f'<RelatedNodes><file fs="Data" fsid="{fs_id}" path="/data/media/0/DCIM/.thumbnails/original.png" '
                   f'size="{len(rel_data)}" id="{rel_id}" deleted="Intact" embedded="false" isrelated="True">'
                   f'<accessInfo><timestamp name="ModifyTime">{rel_when.isoformat(timespec="milliseconds")}</timestamp>'
                   '</accessInfo><metadata section="File">'
                   + item_xml([("Local Path", "files\\Image\\original.png"), ("MD5", hashlib.md5(rel_data).hexdigest()),
                               ("Tags", "Image"), ("Camera Model", "Related Cam")])
                   + '</metadata><metadata section="MetaData">'
                   + item_xml([("CoreFileSystemFileSystemNodeFilePath", "/data/media/0/DCIM/.thumbnails/original.png")])
                   + "</metadata></file></RelatedNodes>")
        fid, _ = tagged("Image", "PXL_SYNTH.png", "/data/media/0/DCIM/Camera/PXL_SYNTH.png", png(b"file meta"), when,
                        media=[("IsResourceFile", "boolean", "IsResourceFile", "True"),
                               ("CapturingDevice", "text", "MediaOrigin", "ThisDevice"),
                               ("CaptureOriginReasoning", "text[]", "MediaOriginReasoning", ["Reason A", "Reason B"]),
                               ("ServiceIdentifier", "text", "ServiceIdentifier", "com.example.camera")],
                        related=related,
                        xml_items=[("Is Resource File", "True"), ("Content Modified", "Yes"),
                                   ("Content Modified", "Cropped")])
        # database: a JSON boolean (report.xml writes True) and a name given twice, as in the real NodesMetaData
        for name, value in (("Is Resource File", "true"), ("Content Modified", '"Yes"'),
                            ("Content Modified", '"Cropped"')):
            db.add("NodesMetaData", {"Id": g.uuid(), "NodeDtoId": fid, "Name": name, "Value": value})
    info_items =[("0", "DeviceInfoSelectedManufacturer", "Synthetic"), ("0", "IMEI", "000000000000000")]
    if a.sim:
        info_items.append(("1", "ICCID", "89000000000000000000"))
    if a.no_device_info:
        info_items = []
    for xid, name, value in info_items:   # DeviceInfoEntry models, as in the real report.xml and database
        g.extraction = xid
        xml, _ = g.model("DeviceInfoEntries", "DeviceInfoEntry", [("EntryName", "String", name),
                                                                  ("EntryValue", "String", value)])
        models.append(("DeviceInfoEntry", xml))
    g.extraction = "0"
    n_attach = len(payloads)
    fillers = []
    file_extraction[0] = "2" if a.sd else "0"
    for i in range(a.filler_files):
        when = BASE_TIME - datetime.timedelta(hours=i)
        name = f"file{i:07d}.bin"
        data = rnd.randbytes(a.filler_size)
        tagged("Uncategorized", name, f"/data/data/com.example.synthetic/files/{name}", data, when)
        fillers.append(payloads.pop())
    file_extraction[0] = "0"
    if a.db_extras:   # capture time: report.xml gives UTC, database.db the EXIF local time without zone (real UFDR)
        tagged("Image", "IMG_LOCAL.jpg", "/data/media/0/DCIM/Camera/IMG_LOCAL.jpg", png(b"local time"), BASE_TIME,
               {"EXIFCaptureTime": "2026-02-01T09:00:00.000+00:00"},
               db_meta={"EXIFCaptureTime": "01.02.2026 10:00:00"})
    if a.db_extras and payloads:   # same content as the first tagged file, under another path: database only
        first = next(iter(db.tables["ReportPaths"]["rows"]))
        n = next(r for r in db.tables["Nodes"]["rows"] if r["Id"] == first["Id"])
        node(g.uuid(), n["Name"], "/data/media/0/Pictures/copy-" + n["Name"], next(p for lp, p in payloads + fillers
                                                                                  if lp == first["Path"]),
             n["Tag"], BASE_TIME, first["Path"])

    with zipfile.ZipFile(a.out, "w", allowZip64=True) as z:
        info = zipfile.ZipInfo("report.xml", date_time=(2026, 3, 1, 8, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        with z.open(info, "w", force_zip64=True) as zi:
            w = lambda s: zi.write(s.encode("utf-8"))   # noqa: E731
            w('<?xml version="1.0" encoding="utf-8"?>\n')
            w(f'<project id="{project_id}" name="Synthetic UFDR" reportVersion="{REPORT_VERSION}" licenseID="" '
              f'containsGarbage="False" extractionType="FileSystem" xmlns="{NS}">\n')
            w("<sourceExtractions>" + "".join(
                f'<extractionInfo id="{xid}" name="{name}" isCustomName="False" type="{xtype}" '
                f'deviceName="{full.replace("Synthetic ", "").title()}" fullName="{full}" index="{xid}" '
                'IsPartialData="False" />' for xid, name, xtype, _code, full in extractions) + "</sourceExtractions>\n")
            if a.case:   # structure as UFEDLib CaseInformation.cs reads it; labels as in Cellebrite reports
                w('<caseInformation>' + "".join(
                    f'<field name="{n}" isSystem="False"><![CDATA[{v}]]></field>'
                    for n, v in (("Case number", "SYNTH-CASE-0001"), ("Evidence number", "SYNTH-EX-0001"),
                                 ("Examiner name", "Synthetic Examiner"))) + '</caseInformation>\n')
            if a.xml_device_info or a.no_db:   # older reports carry it in report.xml
                w('<metadata section="Device Info">' + "".join(
                    f'<item id="{g.uuid()}" name="{n}" sourceExtraction="{e}"><![CDATA[{v}]]></item>'
                    for e, n, v in info_items) + "</metadata>\n")
            w("<taggedFiles>\n")
            for x in files_xml:
                w(x + "\n")
            w("</taggedFiles>\n<decodedData>\n")
            current = None
            for mtype, xml in models:
                if mtype != current:
                    if current:
                        w("</modelType>\n")
                    w(f'<modelType type="{mtype}">\n')
                    current = mtype
                w(xml + "\n")
            if current:
                w("</modelType>\n")
            w("</decodedData>\n</project>\n")
        for local, data in payloads + fillers:
            z.writestr(zipfile.ZipInfo(local, date_time=(2026, 3, 1, 8, 0, 0)), data, zipfile.ZIP_STORED)
        if not a.no_db:
            z.writestr("DbData/database.json", json.dumps({"DeviceId": device_id, "DatabaseVersion": "synthetic"}),
                       zipfile.ZIP_DEFLATED)
            parents_last = ["InstantMessages_From", "InstantMessages_To", "Attachments", "Calls_Parties",
                            "Chats_Participants", "ContactEntries", "Coordinates", "NodesMetaData", "ReportPaths"]
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "db.dump"
                pgdump_writer.write(p, f"device_{device_id}", db.dump(f"device_{device_id}", parents_last),
                                    a.db_compression)
                z.write(p, "DbData/database.db", zipfile.ZIP_STORED)
    print(f"{a.out}: {n_msg} messages in {a.chats} chats, {a.calls} calls, {a.contacts} contacts, "
          f"{a.locations} locations, {n_attach} attachments, {len(fillers)} other files, "
          f"database.db {'no' if a.no_db else 'yes'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
