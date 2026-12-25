# SPDX-License-Identifier: Apache-2.0
"""Write a synthetic AXIOM case folder (Case.mfdb and <case id>.attachments) for tests.

Usage: python make_synthetic_axiom.py <out folder> [--schema MAJOR.MINOR] [--portable]

Only the tables the reader uses (arca_tools.importers.axiom.reader), with the columns of AXIOM case schema 5.22; all
values are invented (+999 numbers, example.invalid addresses). The case has:
- two evidence items (two devices) and one hit without a location (device `unassigned`);
- Case.mfdb-wal with newer rows that Case.mfdb lacks: the hit WAL_HIT (an SMS) exists only in the -wal file;
- an SMS with an attachment in three segments (sequence 3, 1, 2 in table order) and one whose second segment is
  missing; a picture whose image is AXIOM's placeholder EXTERNAL; a call, a contact, a picture with thumbnail;
- a hit of an artifact no rule knows (UNKNOWN_ARTIFACT) and a refined result (artifact group Refined Results);
- --schema writes another case_schema_version / minor version (default 5.22);
- --portable puts the files into a subfolder "Case Files", as in a portable case.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import tempfile
from pathlib import Path

CASE_ID = "0123456789abcdef0123456789abcdef"
T0 = 1_700_000_000_000   # ms, 2023-11-14T22:13:20Z
WAL_HIT = 90
UNKNOWN_ARTIFACT = "Synthetic Unknown Artifact"
SEGMENTED = [b"first part|", b"second part|", b"third part"]     # joined content of the three-segment attachment

SCHEMA = """
CREATE TABLE db_setting (db_setting_id CHAR(32) NOT NULL UNIQUE, setting_name TEXT NOT NULL UNIQUE,
  setting_value TEXT);
CREATE TABLE product_config (product_config_id CHAR(32) NOT NULL, product_name TEXT, product_version TEXT);
CREATE TABLE case_info (case_info_id CHAR(32) NOT NULL, case_number TEXT, case_name TEXT, created_on TIMESTAMP NOT NULL,
  created_by CHAR(32) NOT NULL, deleted_on TIMESTAMP, deleted_by CHAR(32));
CREATE TABLE artifact_group (artifact_group_id CHAR(32) NOT NULL, group_name TEXT NOT NULL);
CREATE TABLE artifact_version (artifact_version_id CHAR(32) NOT NULL, artifact_id CHAR(32) NOT NULL, version INT NOT NULL,
  artifact_name TEXT NOT NULL, artifact_version_record_id INTEGER);
CREATE TABLE artifact_version_group (artifact_group_id CHAR(32) NOT NULL, artifact_version_id CHAR(32) NOT NULL);
CREATE TABLE fragment_definition (fragment_definition_id CHAR(32) NOT NULL, artifact_version_id CHAR(32) NOT NULL,
  name TEXT NOT NULL, sort_order INT NOT NULL, precedence INT NOT NULL, importance INT NOT NULL, data_type TEXT NOT NULL);
CREATE TABLE fragment_content_type (fragment_content_type_id CHAR(32) NOT NULL, fragment_content_type TEXT NOT NULL);
CREATE TABLE fragment_categorization (fragment_definition_id CHAR(32) NOT NULL, fragment_content_type_id CHAR(32) NOT NULL);
CREATE TABLE scan_artifact_hit (hit_id INTEGER NOT NULL, scan_id INTEGER NOT NULL, artifact_version_id CHAR(32) NOT NULL,
  artifact_version_record_id INTEGER);
CREATE TABLE hit_fragment_string (hit_fragment_id INTEGER NOT NULL, hit_id INTEGER NOT NULL, value TEXT,
  fragment_definition_id CHAR(32) NOT NULL);
CREATE TABLE hit_fragment_int (hit_fragment_id INTEGER NOT NULL, hit_id INTEGER NOT NULL, value INT NOT NULL,
  fragment_definition_id CHAR(32) NOT NULL);
CREATE TABLE hit_fragment_float (hit_fragment_id INTEGER NOT NULL, hit_id INTEGER NOT NULL, value REAL NOT NULL,
  fragment_definition_id CHAR(32) NOT NULL);
CREATE TABLE hit_fragment_date (hit_fragment_id INTEGER NOT NULL, hit_id INTEGER NOT NULL, formatted_value TEXT,
  unix_timestamp INTEGER NOT NULL, weekday INTEGER NOT NULL, fragment_definition_id CHAR(32) NOT NULL,
  unix_timestamp_ms INTEGER NOT NULL);
CREATE TABLE hit_location (hit_location_id INTEGER NOT NULL, hit_id INTEGER NOT NULL, source_id INTEGER NOT NULL,
  location_value TEXT, sort_order INT NOT NULL, hit_type INT, deleted_source_file INT);
CREATE TABLE hit_fragment_location (hit_fragment_id INTEGER NOT NULL, hit_location_id INTEGER NOT NULL);
CREATE TABLE source (source_id INTEGER NOT NULL, root_source_id INTEGER NOT NULL, parent_source_id INTEGER,
  source_type TEXT NOT NULL, source_value TEXT NOT NULL, source_friendly_value TEXT NOT NULL);
CREATE TABLE source_path (source_id INTEGER NOT NULL, source_path TEXT NOT NULL);
CREATE TABLE source_evidence (source_evidence_id CHAR(32) NOT NULL, source_id INTEGER NOT NULL,
  source_evidence_number TEXT NOT NULL, evidence_location TEXT NOT NULL, searching_mode INT);
CREATE TABLE hit_media_category (hit_id INTEGER PRIMARY KEY, project_vic_hash_metadata_id INTEGER,
  media_category_id INTEGER, md5 CHAR(32), sha1 CHAR(40));
CREATE TABLE hit_hash (hit_id INTEGER NOT NULL, root_source_id INTEGER NOT NULL, hash TEXT NOT NULL);
"""
ATT_SCHEMA = """
CREATE TABLE segment_map (hit_fragment_id INTEGER NOT NULL, segment_id CHAR(32) NOT NULL UNIQUE, sequence int NOT NULL,
  size int NOT NULL);
CREATE TABLE segment (segment_id CHAR(32) NOT NULL, content BLOB NOT NULL);
"""

# artifact name -> (group, [(field name, data type, content type or None)])
ARTIFACTS = {
    "Android SMS/MMS": ("Communication", [
        ("Sender", "String", "PersonSenderIdentifier"), ("Sender Name", "String", "PersonSenderIdentifier"),
        ("Recipient(s)", "List", "PersonRecipientIdentifierList"), ("Message", "String", "Content"),
        ("Sent Date/Time - UTC (yyyy-mm-dd)", "DateTime", "SentDateTime"),
        ("Received Date/Time - UTC (yyyy-mm-dd)", "DateTime", "ReceivedDateTime"), ("Direction", "String", None),
        ("Protocol", "String", None), ("_attachmentData", "Attachment", "Attachment"),
        ("_ThreadID", "String", "ThreadIdentifier")]),
    "Android Call Logs": ("Communication", [
        ("Partner", "String", "PersonIdentifier"), ("Partner Name", "String", "PersonIdentifier"),
        ("Direction", "String", None), ("Call Status", "String", "MessageState"),
        ("Call Date/Time - UTC (yyyy-mm-dd)", "DateTime", "DateTime"),
        ("Call End Date/Time - UTC (yyyy-mm-dd)", "DateTime", "DateTime"), ("Call Duration", "String", "Duration")]),
    "Android Contacts": ("Communication", [
        ("Display Name", "String", "PersonIdentifier"), ("Phone Number(s)", "List", "PersonIdentifierList"),
        ("Email Address(es)", "List", "PersonIdentifierList"), ("Deleted", "String", "Deleted")]),
    "Pictures": ("Media", [
        ("Image", "Attachment", "Image"), ("File Name", "String", "FileName"),
        ("Date/Time Original - UTC (yyyy-mm-dd)", "DateTime", "DateTime"),
        ("Exif Create Date/Time - Local Time (yyyy-mm-dd)", "DateTime", "CreationDateTimeLocal"),
        ("Make", "String", "CameraMake"), ("Original Width", "Integer", None),
        ("Latitude", "Float", "Latitude"), ("Longitude", "Float", "Longitude"),
        ("MD5 Hash", "String", "DataIdentifier"), ("_thumbnail", "Attachment", "Image")]),
    UNKNOWN_ARTIFACT: ("Custom Artifacts", [("Value", "String", None),
                                            ("Seen Date/Time - UTC (yyyy-mm-dd)", "DateTime", "DateTime")]),
    "Identifiers - People": ("Refined Results", [
        ("Identifier", "String", "PersonIdentifier"), ("Artifact", "String", None), ("Artifact ID", "String", "Content")]),
}
TABLE_OF = {"String": "string", "List": "string", "Attachment": "string", "Integer": "int", "Float": "float",
            "DateTime": "date"}


class Case:
    def __init__(self, db: sqlite3.Connection, att: sqlite3.Connection):
        self.db, self.att = db, att
        self.frag_id = 1000
        self.loc_id = 5000
        self.seg = 0
        self.fields: dict[tuple, str] = {}
        self.av: dict[str, str] = {}

    def define(self) -> None:
        ctypes = {}
        for n, (name, (group, fields)) in enumerate(ARTIFACTS.items(), 1):
            av, gid = f"av{n:030d}", f"g{n:031d}"
            self.av[name] = av
            self.db.execute("INSERT INTO artifact_group VALUES (?, ?)", (gid, group))
            self.db.execute("INSERT INTO artifact_version VALUES (?, ?, 1, ?, ?)", (av, f"a{n:031d}", name, n))
            self.db.execute("INSERT INTO artifact_version_group VALUES (?, ?)", (gid, av))
            for k, (fname, dtype, ct) in enumerate(fields):
                fid = f"f{n:02d}{k:029d}"
                self.fields[(name, fname)] = fid
                self.db.execute("INSERT INTO fragment_definition VALUES (?, ?, ?, ?, 0, 0, ?)", (fid, av, fname, k,
                                                                                                 dtype))
                if ct:
                    if ct not in ctypes:   # AXIOM lists a content type name under several ids; two ids here
                        ctypes[ct] = [f"c{len(ctypes):031d}", f"d{len(ctypes):031d}"]
                        for cid in ctypes[ct]:
                            self.db.execute("INSERT INTO fragment_content_type VALUES (?, ?)", (cid, ct))
                    self.db.execute("INSERT INTO fragment_categorization VALUES (?, ?)", (fid, ctypes[ct][k % 2]))

    def hit(self, hit_id: int, artifact: str, values: dict, source: int | None, location: str = "n/a") -> dict:
        """Insert one hit; values: field name -> value (DateTime: ms; Attachment: MIME type). Returns field name ->
        hit_fragment_id."""
        self.db.execute("INSERT INTO scan_artifact_hit VALUES (?, 1, ?, ?)", (hit_id, self.av[artifact],
                                                                              list(ARTIFACTS).index(artifact) + 1))
        dtypes = {f: d for f, d, _ in ARTIFACTS[artifact][1]}
        ids = {}
        for fname, value in values.items():
            self.frag_id += 1
            ids[fname] = self.frag_id
            fid, table = self.fields[(artifact, fname)], TABLE_OF[dtypes[fname]]
            if table == "date":
                self.db.execute("INSERT INTO hit_fragment_date VALUES (?, ?, ?, ?, 0, ?, ?)",
                                (self.frag_id, hit_id, f"formatted {value}", value // 1000, fid, value))
            else:
                if dtypes[fname] == "List":
                    value = json.dumps(value)
                self.db.execute(f"INSERT INTO hit_fragment_{table} VALUES (?, ?, ?, ?)", (self.frag_id, hit_id, value,
                                                                                          fid))
        if source is not None:
            self.loc_id += 1
            self.db.execute("INSERT INTO hit_location VALUES (?, ?, ?, ?, 0, 0, NULL)", (self.loc_id, hit_id, source,
                                                                                         location))
            self.db.execute("INSERT INTO hit_hash VALUES (?, ?, ?)", (hit_id, source // 100 * 100 or 1,
                                                                      f"{hit_id:032x}"))
        return ids

    def content(self, fragment_id: int, parts: list[bytes], order=None, drop=None) -> None:
        """Segments of an attachment; order: table order of the parts (sequence stays 1..n); drop: index of a part
        whose segment row is left out."""
        for i in order or range(len(parts)):
            self.seg += 1
            sid = f"s{self.seg:031d}"
            self.att.execute("INSERT INTO segment_map VALUES (?, ?, ?, ?)", (fragment_id, sid, i + 1, len(parts[i])))
            if i != drop:
                self.att.execute("INSERT INTO segment VALUES (?, ?)", (sid, parts[i]))


def build(out: Path, schema: tuple[int, int] = (5, 22), portable: bool = False) -> Path:
    folder = out / "Case Files" if portable else out
    folder.mkdir(parents=True, exist_ok=False)
    work = Path(tempfile.mkdtemp(prefix="axiom-synth-"))
    try:
        db = sqlite3.connect(work / "Case.mfdb")
        att = sqlite3.connect(work / f"{CASE_ID}.attachments")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.executescript(SCHEMA)
        att.executescript(ATT_SCHEMA)
        for k, v in (("case_schema_version", schema[0]), ("case_schema_minor_version", schema[1]),
                     ("timestamp_precision", "milliseconds")):
            db.execute("INSERT INTO db_setting VALUES (?, ?, ?)", (f"{k:>32}"[:32], k, str(v)))
        db.execute("INSERT INTO product_config VALUES ('p', 'AXIOM', '10.6.0.51501')")
        db.execute("INSERT INTO case_info VALUES (?, NULL, 'Synthetic Case', '2026-01-01', 'u', NULL, NULL)", (CASE_ID,))
        # two evidence items: root sources 1 and 100, with one database each
        for sid, root, path in ((1, 1, "phone-a.zip"), (2, 1, "phone-a.zip\\data\\mmssms.db"),
                                (3, 1, "phone-a.zip\\DCIM\\IMG_0001.jpg"), (100, 100, "phone-b.zip"),
                                (101, 100, "phone-b.zip\\data\\calllog.db"), (102, 100, "phone-b.zip\\data\\x.db")):
            db.execute("INSERT INTO source VALUES (?, ?, ?, 'File', ?, ?)", (sid, root, None if sid == root else root,
                                                                            path, path))
            db.execute("INSERT INTO source_path VALUES (?, ?)", (sid, path))
        db.execute("INSERT INTO source_evidence VALUES ('e1', 1, 'Phone A', 'phone-a.zip', 0)")
        db.execute("INSERT INTO source_evidence VALUES ('e2', 100, 'Phone B', 'phone-b.zip', 0)")
        c = Case(db, att)
        c.define()
        # device A: an incoming SMS with a three-segment attachment, an outgoing one with a missing segment
        ids = c.hit(10, "Android SMS/MMS", {"Sender": "+999 1000001", "Sender Name": "Synthetic Peer",
                                            "Recipient(s)": ["+999 1000000"], "Message": "hello from A",
                                            "Sent Date/Time - UTC (yyyy-mm-dd)": T0,
                                            "Received Date/Time - UTC (yyyy-mm-dd)": T0 + 1500,
                                            "Direction": "Incoming", "Protocol": "MMS",
                                            "_attachmentData": "text/plain", "_ThreadID": "7"}, 2,
                    "Table: sms(_id: 1)")
        c.content(ids["_attachmentData"], SEGMENTED, order=[2, 0, 1])
        ids = c.hit(11, "Android SMS/MMS", {"Sender": "+999 1000000", "Recipient(s)": ["+999 1000001", "+999 1000002"],
                                            "Message": "reply from A", "Sent Date/Time - UTC (yyyy-mm-dd)": T0 + 60000,
                                            "Direction": "Outgoing", "Protocol": "SMS",
                                            "_attachmentData": "image/png", "_ThreadID": "7"}, 2, "Table: sms(_id: 2)")
        c.content(ids["_attachmentData"], [b"part one", b"part two"], drop=1)
        ids = c.hit(12, "Pictures", {"Image": "image/jpeg", "File Name": "IMG_0001.jpg",
                                     "Date/Time Original - UTC (yyyy-mm-dd)": T0 + 120000,
                                     "Exif Create Date/Time - Local Time (yyyy-mm-dd)": T0 + 3720000,
                                     "Make": "Synthetic Camera", "Original Width": 4, "Latitude": 47.5,
                                     "Longitude": 8.25, "MD5 Hash": "0" * 32, "_thumbnail": "image/png"}, 3)
        c.content(ids["Image"], [b"\xff\xd8synthetic jpeg"])
        c.content(ids["_thumbnail"], [b"\x89PNGsynthetic thumbnail"])
        ids = c.hit(13, "Pictures", {"Image": "image/jpeg", "File Name": "external.jpg", "_thumbnail": "image/png"}, 3)
        c.content(ids["Image"], [b"EXTERNAL"])
        c.content(ids["_thumbnail"], [b"\x89PNGexternal thumbnail"])
        # device B: a call, a contact, an unknown artifact, a refined result
        c.hit(20, "Android Call Logs", {"Partner": "+999 2000001", "Partner Name": "Peer B", "Direction": "Outgoing",
                                        "Call Status": "Missed Call", "Call Date/Time - UTC (yyyy-mm-dd)": T0 + 200000,
                                        "Call End Date/Time - UTC (yyyy-mm-dd)": T0 + 0, "Call Duration": "00:01:05"},
              101, "Table: calls(_id: 1)")
        c.hit(21, "Android Contacts", {"Display Name": "Peer B", "Phone Number(s)": ["+999 2000001", "+999 2000002"],
                                       "Email Address(es)": ["peer.b@example.invalid"], "Deleted": "No"}, 102,
              "Table: contacts(_id: 3)")
        c.hit(22, UNKNOWN_ARTIFACT, {"Value": "something", "Seen Date/Time - UTC (yyyy-mm-dd)": T0 + 300000}, 102,
              "Table: x(_id: 1)")
        c.hit(23, "Identifiers - People", {"Identifier": "+999 2000001", "Artifact": "Android Contacts",
                                           "Artifact ID": "21"}, 102)
        # no location: device unassigned
        c.hit(30, UNKNOWN_ARTIFACT, {"Value": "where from?"}, None)
        db.commit()
        att.commit()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        # newer rows only in the -wal file
        c.hit(WAL_HIT, "Android SMS/MMS", {"Sender": "+999 1000003", "Message": "only in the wal",
                                           "Sent Date/Time - UTC (yyyy-mm-dd)": T0 + 900000, "Direction": "Incoming",
                                           "Protocol": "SMS"}, 2, "Table: sms(_id: 9)")
        db.commit()
        att.close()
        for name in ("Case.mfdb", "Case.mfdb-wal", f"{CASE_ID}.attachments"):   # copied while the -wal is open
            shutil.copyfile(work / name, folder / name)
        db.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return folder


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out", type=Path)
    ap.add_argument("--schema", default="5.22")
    ap.add_argument("--portable", action="store_true")
    a = ap.parse_args(argv)
    major, minor = (int(x) for x in a.schema.split("."))
    build(a.out, (major, minor), a.portable)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
