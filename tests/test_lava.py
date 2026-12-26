# SPDX-License-Identifier: Apache-2.0
"""LAVA importer on a synthetic LAVA folder: synthetic LAVA -> ARCA (valid) -> LAVA, and the shared type rules."""
import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from test_pipeline import records

ROOT = Path(__file__).resolve().parents[1]


def make_lava(path: Path, *extra: str) -> Path:
    subprocess.run([sys.executable, str(ROOT / "tools" / "make_synthetic_lava.py"), str(path), *extra], check=True,
                   capture_output=True)
    return path


@pytest.fixture(scope="module")
def lava(tmp_path_factory) -> Path:
    return make_lava(tmp_path_factory.mktemp("in") / "lava")


@pytest.fixture(scope="module")
def package(arca_spec, lava, tmp_path_factory):
    from arca_tools.importers.lava.importer import import_lava
    out = tmp_path_factory.mktemp("out") / "p.arca"
    stats = import_lava(lava, out, arca_spec / "schemas" / "0.1", progress=lambda m: None)
    return out, stats


def by_artifact(recs, name):
    return [r for r in recs if r["provenance"]["x-lava.artifact"] == name]


def test_import_valid(arca_spec, package):
    from arca_validate import validate
    out, stats = package
    assert stats["rejected"] == 0
    assert stats["rows"] == 39 and stats["records"] == 36          # MMS parts merged: 3 rows -> 1, 2 rows -> 1
    report = validate(out, full=True, schema_root=arca_spec / "schemas")
    assert report.valid, report.to_text()
    incomplete = sorted(f.message for f in report.findings if f.code == "record.incomplete")
    assert incomplete == ["1 call record(s): no party",
                          "1 message record(s): no text, file, missing file or kind that explains the empty body"]
    assert stats["missing_files"] == {"not_in_source": 3}
    run = json.loads((out / "manifest.json").read_text())["runs"][0]
    assert run["tool"] == {"name": "ALEAPP", "version": "0.0.0-synthetic"}
    assert [i["name"] for i in run["inputs"]] == ["_lava_artifacts.db", "_lava_data.lava"]
    dev = run["devices"][0]
    assert dev["label"] == "ALEAPP input input.zip" and dev["x-lava.case.case_number"] == "SYN-1"
    assert not any("logo" in k for k in dev)
    assert stats["mapped_by_type"] == {"message": 17, "other": 6, "call": 3, "contact": 2, "web_visit": 3,
                                       "app_usage": 3, "location": 2}
    assert stats["kept_as_other"] == {"app_usage without time": 1,
                                      "usage summary without duration and without launch count": 1}


def test_messages(package):
    recs = records(package[0])
    chat = by_artifact(recs, "Chat - Messages")
    assert all(r["type"] == "message" for r in chat)                     # the empty one too (spec 5.2)
    # direction: only the sent value and Incoming/Received are mapped; '' and '0' stay unknown
    assert [r["attrs"]["direction"] for r in chat] == ["incoming", "outgoing", "unknown", "unknown", "incoming"]
    assert [r["attrs"]["x-lava.direction"] for r in chat] == ["Incoming", "Outgoing", "", "0", "Incoming"]
    assert all(t["role"] == "message" for r in chat for t in r["times"])
    assert chat[0]["times"][0]["utc"] == "2023-11-14T22:13:20Z" and chat[0]["times"][0]["encoding"] == "unix_seconds"
    assert len(chat[1]["files"]) == 1 and chat[1]["files"][0]["role"] == "attachment"
    assert chat[3]["parties"][0]["kind"] == "other"                      # not said whether name or handle
    assert chat[4]["text"] is None and chat[4]["attrs"]["kind"] is None and "missing_files" not in chat[4]
    wa = by_artifact(recs, "WhatsApp - Group Messages")
    assert [(r["type"], r["attrs"]["kind"]) for r in wa] == [("message", "system"), ("message", "text")]


def test_sms_mms(package):
    recs = records(package[0])
    mms = by_artifact(recs, "MMS Messages")
    assert len(mms) == 5
    merged = mms[0]   # three part rows, same MSG ID and message columns
    assert merged["locator"].endswith("rowids=1,2,3") and len(merged["raw"]["lava_rows"]) == 3
    assert merged["text"] == "first part\nsecond part" and len(merged["files"]) == 2
    assert merged["attrs"]["source_message_id"] == "7"
    assert mms[1]["text"] == "other database"          # same MSG ID, other date: not merged
    path_body = mms[2]   # Body holds the stored path of a missing attachment
    assert path_body["text"] is None and path_body["files"] == [] and path_body["attrs"]["kind"] == "media"
    assert path_body["missing_files"] == [{
        "role": "attachment", "reason": "not_in_source", "name": "PART_1.jpg",
        "original_path": "/data/user_de/0/com.android.providers.telephony/app_parts/PART_1", "mime": "image/jpeg",
        "size": 2048}]
    assert path_body["attrs"]["direction"] == "outgoing" and path_body["parties"] == []   # static label: no sender
    assert (mms[3]["attrs"]["direction"], mms[3]["attrs"]["status"]) == ("outgoing", "draft")
    assert mms[4]["attrs"]["direction"] == "unknown" and "status" not in mms[4]["attrs"]
    combined = by_artifact(recs, "SMS and MMS Messages")
    assert [r["text"] for r in combined] == ["first part\nsecond part", "an sms", "an sms"]   # SMS never merged
    google = by_artifact(recs, "GoogleMessages")
    assert len(google) == 2                            # no message id: one record per part row
    assert google[1]["text"] is None and google[1]["attrs"]["kind"] == "media"
    assert google[1]["missing_files"] == [{"role": "attachment", "reason": "not_in_source", "name": "part1.jpg",
                                           "original_path": "/data/synthetic/part1.jpg", "mime": "image/jpeg",
                                           "size": 2048}]


def test_calls_contacts_web_usage_location(package):
    recs = records(package[0])
    calls = by_artifact(recs, "Call logs ")
    assert [r["type"] for r in calls] == ["call", "call", "call"]       # the one without partner too (spec 5.2)
    assert calls[2]["parties"] == []
    missed, out = calls[0], calls[1]
    assert (missed["attrs"]["direction"], missed["attrs"]["status"]) == ("incoming", "missed")
    assert missed["attrs"]["x-lava.call_type"] == "Missed" and missed["parties"][0]["role"] == "from"
    assert out["attrs"]["duration_s"] == 42 and out["parties"][0]["role"] == "to"
    assert out["times"][0]["role"] == "x-lava.call_date"
    contacts = by_artifact(recs, "Contacts")
    assert {p["kind"] for p in contacts[0]["parties"]} == {"phone", "email"}
    assert contacts[0]["times"][0]["role"] == "modified" and contacts[1]["attrs"]["name"] == "Contact Two"
    visits = by_artifact(recs, "Chromium - Web Visits")
    assert visits[0]["attrs"]["scope"] == "visit" and visits[0]["attrs"]["duration_s"] == 5.25
    assert visits[0]["times"][0] == {"role": "visited", "raw": 1700000050.5, "encoding": "unix_seconds",
                                     "utc": "2023-11-14T22:14:10.5Z", "tz_assumed": None, "precision": None,
                                     "source_note": visits[0]["times"][0]["source_note"]}
    hist = by_artifact(recs, "Chromium - Web History")[0]
    assert hist["attrs"]["scope"] == "url" and hist["attrs"]["hidden"] is True and hist["attrs"]["visit_count"] == 1
    usage = by_artifact(recs, "Usage Stats")
    assert [(r["type"], r["attrs"].get("activity")) for r in usage] == [
        ("app_usage", "foreground"), ("app_usage", "background"), ("app_usage", "summary"), ("other", "summary"),
        ("other", "other"), ("other", None)]
    assert usage[2]["attrs"]["duration_s"] == 120.5 and usage[2]["attrs"]["period"] == "week"
    loc = by_artifact(recs, "Semantic Location Raw Signals - Positions")
    assert loc[0]["attrs"]["fix_source"] == "gps" and loc[0]["attrs"]["accuracy_m"] == 12.5
    assert loc[1]["attrs"]["fix_source"] == "wifi"


def test_generic_other(package):
    recs = records(package[0])
    things = by_artifact(recs, "Things")
    first = things[0]
    times = {t["role"]: t for t in first["times"]}
    assert times["x-lava.seen"]["encoding"] == "x-lava.text" and times["x-lava.seen"]["utc"] is None
    assert times["x-lava.day"]["encoding"] == "iso8601" and times["x-lava.day"]["utc"] is None   # not midnight UTC
    assert times["x-lava.day"]["precision"] == "day"
    assert first["parties"][0]["role"] == "x-lava.number" and first["parties"][0]["kind"] == "phone"
    assert len(first["files"]) == 2 and first["files"][0]["role"] == "x-lava.pictures"   # JSON list of references
    gone = things[1]   # media item listed, file not in the LAVA folder
    assert gone["files"] == [] and gone["missing_files"] == [{
        "role": "x-lava.pictures", "reason": "not_in_source", "name": "gone.jpg",
        "original_path": "/data/synthetic/gone.jpg", "mime": "image/jpeg"}]
    assert first["raw"]["blob_data"] == {"base64": "AAE="}


def test_files_byte_identical(lava, package):
    out = package[0]
    import zipfile
    stored = {}
    for seg in (out / "containers").glob("*.zip"):
        with zipfile.ZipFile(seg) as z:
            for n in z.namelist():
                if n.startswith("files/"):
                    stored[n[6:]] = hashlib.sha256(z.read(n)).hexdigest()
    assert stored and all(k == v for k, v in stored.items())
    on_disk = {hashlib.sha256(p.read_bytes()).hexdigest() for p in (lava / "media").iterdir()}
    assert set(stored) == on_disk


def test_refuses_wal(arca_spec, tmp_path):
    from arca_tools.importers.lava.importer import import_lava
    src = make_lava(tmp_path / "lava", "--wal")
    with pytest.raises(RuntimeError, match="-wal"):
        import_lava(src, tmp_path / "p.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    assert not (tmp_path / "p.arca").exists()


def test_input_not_modified(arca_spec, tmp_path):
    from arca_tools.importers.lava.importer import import_lava
    src = make_lava(tmp_path / "lava")
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in src.rglob("*") if p.is_file()}
    import_lava(src, tmp_path / "p.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in src.rglob("*") if p.is_file()}
    assert before == after


def test_lava_roundtrip(arca_spec, lava, package, tmp_path):
    """LAVA -> ARCA -> LAVA: every source row is in the export (by its locator), with its attachments."""
    from arca_tools.exporters.lava import export
    out = tmp_path / "lava2"
    stats = export(package[0], out, progress=lambda m: None)
    assert stats["skipped_types"] == {} and stats["rows"] == 36
    db = sqlite3.connect(out / "_lava_artifacts.db")
    meta = json.loads((out / "_lava_data.lava").read_text())
    rows = []
    for arts in meta["artifacts"].values():
        for a in arts:
            cur = db.execute(f'SELECT * FROM "{a["tablename"]}"')
            names = [c[0] for c in cur.description]
            rows += [dict(zip(names, r)) for r in cur]
    # every artifact of the LEAPP is in its original category under its original name (same-tool exception)
    placed = {(c, a["name"]) for c, arts in meta["artifacts"].items() for a in arts}
    src_meta = json.loads((lava / "_lava_data.lava").read_text())
    src_db = sqlite3.connect(lava / "_lava_artifacts.db")
    original = {(c, a["name"]) for c, arts in src_meta["artifacts"].items() for a in arts
                if src_db.execute(f'SELECT count(*) FROM "{a["tablename"]}"').fetchone()[0]}
    assert placed == original
    assert all(a["module"].startswith("arca_") and "not the output of a LEAPP module" in a["description"]
               for m in meta["meta"]["modules"] for a in m["artifacts"] for a in [dict(a, module=m["module_name"])])
    sources = {}
    for r in rows:
        table, ids = r["source_locator"].split(";")[1:3]
        for i in ids.split("=")[1].split(","):
            sources[(table[6:], int(i))] = r
    assert len(sources) == 39
    missing = sources[("get_sms_mms_mms", 5)]["missing_files"]   # the examiner sees that an attachment existed
    assert missing.startswith("attachment (not_in_source) - name: PART_1.jpg;")

    def hashes(folder, con, refs):
        q = "SELECT extraction_path FROM _lava_media_info WHERE media_ref_id=?"
        return {hashlib.sha256((folder / con.execute(q, (ref,)).fetchone()[0]).read_bytes()).hexdigest()
                for ref in refs}

    src_db = sqlite3.connect(lava / "_lava_artifacts.db")
    src_refs = json.loads(src_db.execute("SELECT pictures FROM get_things WHERE rowid=1").fetchone()[0])
    exported = hashes(out, db, json.loads(sources[("get_things", 1)]["media"]))
    assert len(exported) == 2 and exported == hashes(lava, src_db, src_refs)


def test_type_rules():
    """Incomplete message, call, contact and location keep their type; only a type whose schema requires the
    missing part (here app_usage without time) does not fit and becomes other."""
    from arca_tools.importers.common import checked, count_other, missing_file
    base = {"locator": "x", "times": [], "parties": [], "text": None, "files": [], "raw": {}}
    for rtype, attrs in (("message", {"direction": "unknown"}), ("call", {}), ("contact", {}),
                         ("location", {"latitude": 1.0, "longitude": 2.0})):
        assert checked(dict(base, type=rtype, attrs=attrs))["type"] == rtype
    usage = checked(dict(base, type="app_usage", attrs={"app": "a", "activity": "launch"}))
    assert usage["type"] == "other" and usage["attrs"]["x-arca-tools.intended_type"] == "app_usage"
    counter = {}
    count_other(usage, counter)
    assert counter == {"app_usage without time": 1}
    assert missing_file("attachment", "remote_only", url="https://example.invalid", name="", size=-1) == {
        "role": "attachment", "reason": "remote_only", "url": "https://example.invalid"}   # nothing invented
    with pytest.raises(ValueError):
        missing_file("attachment", "lost")


def test_ufdr_attachments_without_content():
    """A UFED message with only a Position is a shared location; attachments whose content is not in the UFDR go
    into missing_files (not_in_source with the tagged file's name and path, remote_only for a URL)."""
    from arca_tools.importers.common import checked
    from arca_tools.importers.ufdr.mapping import Mapper
    url_att = {"type": "Attachment", "attrs": {"id": "a1"}, "fields": {"URL": "https://example.invalid"}}
    m = {"type": "InstantMessage", "attrs": {"id": "m1"}, "fields": {"TimeStamp": "2023-11-14T22:13:20+00:00"},
         "models": {"Position": {"type": "Coordinate", "attrs": {}, "fields": {"Latitude": "1", "Longitude": "2"}}},
         "multi_models": {"Attachments": [url_att]}}
    mapper = Mapper(lambda fid, lp: None,
                    lambda fid: {"name": "x.jpg", "original_path": "/data/x.jpg"} if fid == "f1" else None)
    rec = checked(mapper.message(m, None))
    assert rec["type"] == "message" and rec["attrs"]["kind"] == "location"
    assert rec["missing_files"] == [{"role": "attachment", "reason": "remote_only", "url": "https://example.invalid"}]
    tagged = {"type": "Attachment", "attrs": {"id": "a2", "file_id": "f1"}, "fields": {"ContentType": "image/jpeg"}}
    rec2 = checked(mapper.message(dict(m, models={}, multi_models={"Attachments": [tagged]}), None))
    assert rec2["type"] == "message" and rec2["attrs"]["kind"] == "media" and rec2["files"] == []
    assert rec2["missing_files"] == [{"role": "attachment", "reason": "not_in_source", "name": "x.jpg",
                                      "original_path": "/data/x.jpg", "mime": "image/jpeg"}]
    rec3 = checked(mapper.message(dict(m, models={}, multi_models={}), None))
    assert rec3["type"] == "message" and rec3["attrs"]["kind"] is None and "missing_files" not in rec3


def test_conversation_label_roundtrip(arca_spec, tmp_path):
    """LAVA -> ARCA -> LAVA: the conversation label is the thread label, else derived from the parties (LAVA has no
    is_self, so the owner is never left out), else the thread id; the same on every row of a thread. The column
    Thread keeps the label as delivered, row by row."""
    from arca_tools.exporters.lava import export
    from arca_tools.importers.lava.importer import import_lava
    from test_ufdr_db import conversation_column
    src = make_lava(tmp_path / "lava", "--conversations")
    import_lava(src, tmp_path / "p.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    export(tmp_path / "p.arca", tmp_path / "out", progress=lambda m: None)
    assert conversation_column(tmp_path / "out", "Conversations - Messages") == {
        "c1": {("Peer A", None)},                                      # outgoing row: sender replaced by LAVA
        "c2": {("Synthetic Group", "Synthetic Group"), ("Synthetic Group", None)},
        "c3": {("+99900000099, Peer D, Peer E +2", None)},             # no names in LAVA: identifiers, sorted
        "c4": {("c4", None)}}
    # owner unknown: the owner's number is the sender of the outgoing row and stays in the label
    assert conversation_column(tmp_path / "out", "Chat - Messages") == {
        "t1": {("+99900000001, +99900000002", None)}, "t2": {("user.one", None)}}
