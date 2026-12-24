# SPDX-License-Identifier: Apache-2.0
"""LAVA importer on a synthetic LAVA folder: synthetic LAVA -> ARCA (valid) -> LAVA, and the shared minimum rules."""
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
    assert stats["rows"] == 28 and stats["records"] == 27          # two MMS rows are one message
    report = validate(out, full=True, schema_root=arca_spec / "schemas")
    assert report.valid, report.to_text()
    run = json.loads((out / "manifest.json").read_text())["runs"][0]
    assert run["tool"] == {"name": "ALEAPP", "version": "0.0.0-synthetic"}
    assert [i["name"] for i in run["inputs"]] == ["_lava_artifacts.db", "_lava_data.lava"]
    dev = run["devices"][0]
    assert dev["label"] == "ALEAPP input input.zip" and dev["x-lava.case.case_number"] == "SYN-1"
    assert not any("logo" in k for k in dev)
    assert stats["mapped_by_type"] == {"message": 8, "other": 7, "call": 2, "contact": 2, "web_visit": 3,
                                       "app_usage": 3, "location": 2}


def test_messages(package):
    recs = records(package[0])
    chat = by_artifact(recs, "Chat - Messages")
    msgs = [r for r in chat if r["type"] == "message"]
    # direction: only the sent value and Incoming/Received are mapped; '' and '0' stay unknown
    assert [r["attrs"]["direction"] for r in msgs] == ["incoming", "outgoing", "unknown", "unknown"]
    assert [r["attrs"]["x-lava.direction"] for r in msgs] == ["Incoming", "Outgoing", "", "0"]
    assert all(t["role"] == "message" for r in msgs for t in r["times"])
    assert msgs[0]["times"][0]["utc"] == "2023-11-14T22:13:20Z" and msgs[0]["times"][0]["encoding"] == "unix_seconds"
    assert len(msgs[1]["files"]) == 1 and msgs[1]["files"][0]["role"] == "attachment"
    assert msgs[3]["parties"][0]["kind"] == "other"                      # not said whether name or handle
    empty = [r for r in chat if r["type"] == "other"]
    assert len(empty) == 1 and empty[0]["attrs"]["x-arca-tools.intended_type"] == "message"
    assert empty[0]["attrs"]["direction"] == "incoming"                  # attrs kept
    mms = [r for r in by_artifact(recs, "MMS Messages") if r["type"] == "message"]
    assert len(mms) == 2 and len(mms[0]["files"]) == 2                   # one row per attachment merged
    assert len(mms[0]["raw"]["lava_rows"]) == 2 and mms[0]["locator"].endswith("rowids=1,2")
    assert mms[1]["attrs"]["direction"] == "outgoing" and mms[1]["parties"] == []   # static label: no sender
    wa = by_artifact(recs, "WhatsApp - Group Messages")
    assert [(r["type"], r["attrs"]["kind"]) for r in wa] == [("message", "system"), ("message", "text")]


def test_calls_contacts_web_usage_location(package):
    recs = records(package[0])
    calls = by_artifact(recs, "Call logs ")
    assert [r["type"] for r in calls] == ["call", "call", "other"]      # the call without partner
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
    assert stats["skipped_types"] == {} and stats["rows"] == 27
    db = sqlite3.connect(out / "_lava_artifacts.db")
    meta = json.loads((out / "_lava_data.lava").read_text())
    rows = []
    for arts in meta["artifacts"].values():
        for a in arts:
            cur = db.execute(f'SELECT * FROM "{a["tablename"]}"')
            names = [c[0] for c in cur.description]
            rows += [dict(zip(names, r)) for r in cur]
    names = {a["name"] for arts in meta["artifacts"].values() for a in arts}
    assert {"ARCA Web History", "ARCA App Usage", "ARCA Messages - Chat - Messages"} <= names
    sources = {}
    for r in rows:
        table, ids = r["source_locator"].split(";")[1:3]
        for i in ids.split("=")[1].split(","):
            sources[(table[6:], int(i))] = r
    assert len(sources) == 28
    def hashes(folder, con, refs):
        q = "SELECT extraction_path FROM _lava_media_info WHERE media_ref_id=?"
        return {hashlib.sha256((folder / con.execute(q, (ref,)).fetchone()[0]).read_bytes()).hexdigest()
                for ref in refs}

    src_db = sqlite3.connect(lava / "_lava_artifacts.db")
    src_refs = json.loads(src_db.execute("SELECT pictures FROM get_things WHERE rowid=1").fetchone()[0])
    exported = hashes(out, db, json.loads(sources[("get_things", 1)]["media"]))
    assert len(exported) == 2 and exported == hashes(lava, src_db, src_refs)


def test_minimum_rules():
    from arca_tools.importers.common import checked
    counter = {}
    msg = {"type": "message", "locator": "x", "times": [], "parties": [], "text": None, "files": [],
           "attrs": {"direction": "unknown", "thread": {"id": "1"}}, "raw": {}}
    assert checked(dict(msg, attrs=dict(msg["attrs"], kind="location")))["type"] == "message"
    kept = checked(msg, counter)
    assert kept["type"] == "other" and kept["attrs"]["x-arca-tools.intended_type"] == "message"
    assert counter == {"message without text and without a stored file": 1}
    call = {"type": "call", "locator": "y", "times": [], "parties": [{"role": "to"}], "files": [], "attrs": {},
            "raw": {}}
    assert checked(call)["attrs"]["x-arca-tools.not_mapped_because"] == "call without time"


def test_ufdr_shared_location_message():
    """A UFED message with only a Position is a shared location (kind location), so it stays a message."""
    from arca_tools.importers.common import checked
    from arca_tools.importers.ufdr.mapping import Mapper
    m = {"type": "InstantMessage", "attrs": {"id": "m1"}, "fields": {"TimeStamp": "2023-11-14T22:13:20+00:00"},
         "models": {"Position": {"type": "Coordinate", "attrs": {}, "fields": {"Latitude": "1", "Longitude": "2"}}},
         "multi_models": {"Attachments": [{"type": "Attachment", "attrs": {"id": "a1"},
                                           "fields": {"URL": "https://example.invalid"}}]}}
    rec = checked(Mapper(lambda fid, lp: None).message(m, None))
    assert rec["type"] == "message" and rec["attrs"]["kind"] == "location"
    m2 = dict(m, models={})
    rec2 = checked(Mapper(lambda fid, lp: None).message(m2, None))
    assert rec2["type"] == "other" and rec2["attrs"]["x-arca-tools.intended_type"] == "message"
