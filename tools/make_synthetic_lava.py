# SPDX-License-Identifier: Apache-2.0
"""Write a synthetic LAVA output folder (LAVA schema v2, as ALEAPP writes it) for tests.

Usage: python make_synthetic_lava.py <out folder> [--wal]

All values are invented (+999 numbers, example.invalid addresses). The folder reproduces the forms seen in real
ALEAPP output: a conversation view with direction values Outgoing, Incoming, '' and '0'; an MMS artifact with one row
per attachment; WhatsApp system messages without text; a call log whose Type carries HTML icon markup, one call
without partner; contacts; Chromium visits and history; usage stats events and summaries (one without time, one
without duration); a location artifact; and an other artifact with a datetime column holding text the LEAPP could
not parse, a date column, a phonenumber column, a media column with a JSON list of references and a blob column.
--wal also writes a non-empty _lava_artifacts.db-wal file (the importer must refuse the folder).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

T0 = 1_700_000_000   # 2023-11-14T22:13:20Z


def artifact(table, name, module, columns, types=None, conv=None):
    art = {"artifact_key": table, "name": name, "tablename": table, "module": module,
           "column_map": {c: c.replace("_", " ").title() for c in columns}, "artifact_icon": "box",
           "record_count": 0, "source_path": "synthetic"}
    if types:
        art["object_columns"] = [{"name": c, "type": t} for c, t in types.items()]
    if conv:
        art["data_views"] = {"conversation": conv}
    return art


ARTIFACTS = {
    "Messaging": [
        artifact("get_chat", "Chat - Messages", "chat",
                 ["timestamp", "thread_id", "sender", "message", "direction", "attachment"],
                 {"timestamp": "datetime", "attachment": "media"},
                 {"conversationDiscriminatorColumn": "thread_id", "textColumn": "message",
                  "directionColumn": "direction", "directionSentValue": "Outgoing", "timeColumn": "timestamp",
                  "senderColumn": "sender", "mediaColumn": "attachment"}),
        artifact("get_sms_mms_mms", "MMS Messages", "smsmms",
                 ["date", "thread_id", "address", "body", "direction", "media"],
                 {"date": "datetime", "media": "media"},
                 {"conversationDiscriminatorColumn": "thread_id", "textColumn": "body", "directionColumn": "direction",
                  "directionSentValue": "Sent", "timeColumn": "date", "senderColumn": "address",
                  "sentMessageStaticLabel": "Local User", "mediaColumn": "media"}),
        artifact("get_whatsapp_group_messages", "WhatsApp - Group Messages", "WhatsApp",
                 ["message_timestamp", "conversation_key", "sending_party", "message", "message_direction",
                  "message_type", "content", "media"],
                 {"message_timestamp": "datetime", "media": "media"},
                 {"conversationDiscriminatorColumn": "conversation_key", "textColumn": "message",
                  "directionColumn": "message_direction", "directionSentValue": "Outgoing",
                  "timeColumn": "message_timestamp", "senderColumn": "sending_party", "mediaColumn": "media"}),
    ],
    "Calls & Contacts": [
        artifact("get_calllog", "Call logs ", "calllog",
                 ["call_date", "partner", "raw_call_type_as_stored", "type", "call_features", "duration_in_secs",
                  "phone_account_package", "transcription", "deleted"],
                 {"call_date": "datetime", "partner": "phonenumber"}),
        artifact("contacts", "Contacts", "contacts",
                 ["contact_last_updated", "display_name", "phone_number", "email_address", "account_type_as_stored",
                  "account_name_as_stored"],
                 {"contact_last_updated": "datetime", "phone_number": "phonenumber"}),
    ],
    "Browsers": [
        artifact("get_chromewebvisits", "Chromium - Web Visits", "chrome",
                 ["visit_timestamp", "url", "title", "duration", "transition_as_stored",
                  "core_transition_interpretation", "from_visit_url", "browser_name"],
                 {"visit_timestamp": "datetime"}),
        artifact("get_chrome", "Chromium - Web History", "chrome",
                 ["last_visit_time", "url", "title", "visit_count", "typed_count", "id", "hidden", "browser_name"],
                 {"last_visit_time": "datetime"}),
    ],
    "Device Activity": [
        artifact("get_usagestats", "Usage Stats", "usagestats",
                 ["timestamp_last_time_active", "usage_type", "package", "event_type", "class", "time_active_ms",
                  "app_launch_count", "interval", "user_uid"],
                 {"timestamp_last_time_active": "datetime"}),
    ],
    "Locations & Maps": [
        artifact("get_appsemloc", "Semantic Location Raw Signals - Positions", "appSemloc",
                 ["timestamp", "latitude", "longitude", "accuracy_m", "altitude_m", "source"],
                 {"timestamp": "datetime", "latitude": "latitude", "longitude": "longitude"}),
    ],
    "Other": [
        artifact("get_things", "Things", "things",
                 ["seen", "day", "number", "pictures", "blob_data", "note"],
                 {"seen": "datetime", "day": "date", "number": "phonenumber", "pictures": "media"}),
    ],
}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    out = Path(argv[0])
    out.mkdir(parents=True)
    (out / "media").mkdir()
    db = sqlite3.connect(out / "_lava_artifacts.db")
    db.executescript("""
CREATE TABLE _lava_media_items (id TEXT PRIMARY KEY, source_path TEXT, extraction_path TEXT, type TEXT, metadata TEXT,
    created_at INTEGER, updated_at INTEGER, is_embedded INTEGER);
CREATE TABLE _lava_media_references (id TEXT PRIMARY KEY, media_item_id TEXT, module_name TEXT, artifact_name TEXT,
    name TEXT, FOREIGN KEY (media_item_id) REFERENCES _lava_media_items(id));
CREATE VIEW _lava_media_info AS SELECT lmr.id as 'media_ref_id', lmr.media_item_id, lmr.module_name, lmr.artifact_name,
    lmr.name, lmi.source_path, lmi.extraction_path, lmi.type, lmi.metadata, lmi.created_at, lmi.updated_at,
    lmi.is_embedded FROM _lava_media_references as lmr LEFT JOIN _lava_media_items as lmi ON lmr.media_item_id = lmi.id;
""")
    refs = {}

    def media(key: str, content: bytes, artifact_name: str) -> str:
        item = hashlib.sha1(f"/data/synthetic/{key}".encode()).hexdigest()
        (out / "media" / f"{item}.jpg").write_bytes(content)
        db.execute("INSERT OR IGNORE INTO _lava_media_items VALUES (?,?,?,?,?,?,?,?)",
                   (item, f"/data/synthetic/{key}.jpg", f"media/{item}.jpg", "image/jpeg", "not parsed yet", None,
                    T0, 0))
        ref = hashlib.sha1(f"{item}-{artifact_name}-{key}".encode()).hexdigest()
        db.execute("INSERT INTO _lava_media_references VALUES (?,?,?,?,?)", (ref, item, "synthetic", artifact_name, key))
        refs[key] = ref
        return ref

    pic = lambda n: b"\xff\xd8\xff" + bytes([n]) * 64   # noqa: E731
    rows = {
        "get_chat": [
            (T0, "t1", "+99900000001", "hello", "Incoming", None),
            (T0 + 1, "t1", "+99900000002", "hi back", "Outgoing", media("chat1", pic(1), "Chat - Messages")),
            (T0 + 2, "t1", "+99900000001", "no direction", "", None),
            (T0 + 3, "t2", "user.one", "odd direction", "0", None),
            (T0 + 4, "t2", "user.one", None, "Incoming", None),       # nothing to show: kept as other
        ],
        "get_sms_mms_mms": [   # one row per attachment: one message with two files
            (T0 + 10, "5", "+99900000003", "two pictures", "Received", media("mms1", pic(2), "MMS Messages")),
            (T0 + 10, "5", "+99900000003", "two pictures", "Received", media("mms2", pic(3), "MMS Messages")),
            (T0 + 11, "5", "+99900000003", "sent", "Sent", None),
        ],
        "get_whatsapp_group_messages": [
            (T0 + 20, "g1@g.example.invalid", "Local", None, "Outgoing", "System Message", "created group", None),
            (T0 + 21, "g1@g.example.invalid", "Local", "text", "Outgoing", "Text", None, None),
        ],
        "get_calllog": [
            (T0 + 30, "+99900000004", "3", 'Missed <i data-feather="phone-missed" stroke="red"></i>', "None set", "0",
             "com.android.phone", None, "0"),
            (T0 + 31, "+99900000005", "2", 'Outgoing <i data-feather="phone-outgoing"></i>', "VoLTE", "42",
             "com.android.phone", None, "0"),
            (T0 + 32, None, "1", 'Incoming <i data-feather="phone-incoming"></i>', "Wi-Fi", "5",
             "com.android.phone", None, "0"),        # no partner: kept as other
        ],
        "contacts": [
            (T0 + 40, "Contact One", "+99900000006", "one@example.invalid", "com.example", "owner@example.invalid"),
            (T0 + 41, "Contact Two", None, None, "com.example", "owner@example.invalid"),
        ],
        "get_chromewebvisits": [
            (T0 + 50.5, "https://example.invalid/a", "A", "0:00:05.250000", "805306376", "TYPED", None, "Chrome"),
            (T0 + 51.25, "https://example.invalid/b", "B", None, "805306368", "LINK", "https://example.invalid/a",
             "Chrome"),
        ],
        "get_chrome": [(T0 + 51.25, "https://example.invalid/b", "B", "1", "0", "2", "Yes", "Chrome")],
        "get_usagestats": [
            (T0 + 60, "event-log", "com.example.app", "ACTIVITY_RESUMED", "com.example.app.Main", None, None, "daily",
             "0"),
            (T0 + 61, "event-log", "com.example.app", "ACTIVITY_PAUSED", "com.example.app.Main", None, None, "daily",
             "0"),
            (T0 + 62, "packages", "com.example.app", "", None, "120500", "3", "weekly", "0"),
            (T0 + 63, "packages", "com.example.app", "", None, None, None, "yearly", "0"),   # summary without values
            (None, "event-log", "com.example.app", "NOTIFICATION_SEEN", None, None, None, "daily", "0"),   # no time
            (T0 + 64, "configurations", None, "", None, None, None, "daily", "0"),
        ],
        "get_appsemloc": [(T0 + 70.5, 52.5, 13.4, "12.5", "40.0", "GPS"), (T0 + 71, 52.6, 13.5, "30", "41", "WIFI")],
        "get_things": [
            ("not a time", "2023-11-14", "+99900000007",
             json.dumps([media("thing1", pic(4), "Things"), media("thing2", pic(1), "Things")]), b"\x00\x01", "x"),
            (T0 + 80, None, None, None, None, "y"),
        ],
    }
    meta_artifacts = {}
    for category, arts in ARTIFACTS.items():
        for art in arts:
            cols = list(art["column_map"])
            types = {o["name"]: o["type"] for o in art.get("object_columns", [])}
            sql = {"datetime": "INTEGER", "latitude": "NUMERIC", "longitude": "NUMERIC"}
            db.execute(f'CREATE TABLE "{art["tablename"]}" ('
                       + ", ".join(f'"{c}" {sql.get(types.get(c), "TEXT")}' for c in cols) + ")")
            data = rows[art["tablename"]]
            db.executemany(f'INSERT INTO "{art["tablename"]}" VALUES ({",".join("?" * len(cols))})', data)
            meta_artifacts.setdefault(category, []).append(dict(art, record_count=len(data)))
    db.commit()
    db.close()
    meta = {"lava_schema_version": 2,
            "parser_info": {"leapp_name": "ALEAPP", "leapp_version": "0.0.0-synthetic", "leapp_mode": "CLI"},
            "param_input": "/synthetic/input.zip", "param_output": str(out), "param_type": "zip",
            "case_data": {"Case Number": "SYN-1", "Agency": "", "Agency Logo base64": "AAAA", "Examiner": "",
                          "Notes": ""},
            "processing_status": "Complete", "lava_db_name": "_lava_artifacts.db", "modules": [],
            "artifacts": meta_artifacts, "meta": {"modules": []}}
    (out / "_lava_data.lava").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    if "--wal" in argv:
        (out / "_lava_artifacts.db-wal").write_bytes(b"\x00" * 32)
    return 0


if __name__ == "__main__":
    sys.exit(main())
