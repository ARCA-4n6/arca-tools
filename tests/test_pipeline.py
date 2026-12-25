# SPDX-License-Identifier: Apache-2.0
"""End to end: synthetic UFDR -> ARCA package (valid) -> LAVA folder -> ARCA again (lava_to_arca example)."""
import json
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def make_ufdr(path: Path, *extra: str) -> None:
    subprocess.run([sys.executable, str(ROOT / "tools" / "make_synthetic_ufdr.py"), str(path), *extra], check=True,
                   capture_output=True)


def lava_tables(lava: Path, module: str | None = None, name: str | None = None) -> list[str]:
    """Tables of a LAVA export by module (arca_<type>) and/or artifact name."""
    meta = json.loads((lava / "_lava_data.lava").read_text())
    return [a["tablename"] for arts in meta["artifacts"].values() for a in arts
            if (module is None or a["module"] == module) and (name is None or a["name"] == name)]


def records(pkg: Path) -> list[dict]:
    out = []
    for seg in sorted((pkg / "containers").glob("*.zip")):
        with zipfile.ZipFile(seg) as z:
            for name in z.namelist():
                if name.startswith("records"):
                    out += [json.loads(line) for line in z.read(name).decode().splitlines() if line]
    return out


@pytest.fixture(scope="module")
def ufdr(tmp_path_factory) -> Path:
    p = tmp_path_factory.mktemp("in") / "synthetic.ufdr"
    make_ufdr(p, "--chats", "3", "--messages-per-chat", "6", "--attachment-every", "4")
    return p


@pytest.mark.parametrize("workers,validate_at_commit,index", [(0, False, True), (2, False, False), (0, True, False),
                                                          (2, True, True)])
def test_import_valid(arca_spec, ufdr, tmp_path, workers, validate_at_commit, index):
    from arca_validate import validate
    from arca_tools.importers.ufdr.importer import import_ufdr
    out = tmp_path / "p.arca"
    stats = import_ufdr(ufdr, out, arca_spec / "schemas" / "0.1", validate=validate_at_commit, index=index,
                        workers=workers, progress=lambda m: None)
    assert stats["rejected"] == 0
    assert stats["records"] == 18 + 3 + 3 + 3 + 3 + 4 + 2   # messages, chats, calls, contacts, locations, media, device info entries
    assert stats["media_records"] == {"image": 4}       # the attachment images are tagged images as well
    assert (out / "index.sqlite").is_file() == index
    report = validate(out, full=True, schema_root=arca_spec / "schemas")   # full mode also checks every position
    assert report.valid, report.to_text()
    run = json.loads((out / "manifest.json").read_text())["runs"][0]
    assert [d["device_id"] for d in run["devices"]] == ["dev-01"]
    assert all("device_id" not in r for r in records(out))   # one device: records belong to it implicitly
    recs = records(out)
    msgs = [r for r in recs if r["type"] == "message"]
    assert {r["attrs"]["direction"] for r in msgs} == {"incoming", "outgoing"}
    assert all(t["role"] != "sent" for r in msgs for t in r["times"])   # no guessing of sent/received
    assert sum(len(r["files"]) for r in msgs) == 4
    deleted = [r for r in msgs if r["attrs"]["deleted"]]
    assert len(deleted) == 3                                           # message 6 of each chat
    for r in recs:                                                     # every record keeps its model or file entry
        prefix = "file=" if r["type"] == "media" else "model="
        assert r["raw"] and r["provenance"]["locator"].startswith(prefix)
    calls = [r for r in recs if r["type"] == "call"]                   # status from the field Status
    assert sorted(r["attrs"]["status"] for r in calls) == ["answered", "answered", "missed"]
    media = [r for r in recs if r["type"] == "media"]
    msg_files = {f["sha256"] for r in msgs for f in r["files"]}
    assert {r["files"][0]["sha256"] for r in media} == msg_files and all(r["files"][0]["role"] == "self" for r in media)


def test_ufdr_is_one_device(arca_spec, tmp_path):
    """A UFDR with phone, SIM and memory card extractions is one device (Kalinko 2026-12-21); every record keeps
    its extraction id. Identifiers: all Device Info entries; the memory card brings none."""
    from arca_validate import validate
    from arca_tools.exporters.lava import export
    from arca_tools.importers.ufdr.importer import import_ufdr
    src = tmp_path / "sim.ufdr"
    make_ufdr(src, "--sim", "--sd", "--chats", "2", "--messages-per-chat", "3", "--attachment-every", "2")
    out = tmp_path / "p.arca"
    stats = import_ufdr(src, out, arca_spec / "schemas" / "0.1", progress=lambda m: None)
    assert stats["rejected"] == 0 and stats["extractions"] == 3
    report = validate(out, full=True, schema_root=arca_spec / "schemas")
    assert report.valid, report.to_text()
    devices = json.loads((out / "manifest.json").read_text())["runs"][0]["devices"]
    assert len(devices) == 1 and devices[0]["device_id"] == "dev-01"
    assert devices[0]["identifiers"] == {"DeviceInfoSelectedManufacturer": "Synthetic", "IMEI": "000000000000000",
                                         "ICCID": "89000000000000000000"}
    recs = records(out)
    assert all("device_id" not in r for r in recs)
    by_type = {}
    for r in recs:
        by_type.setdefault(r["type"], set()).add(r["attrs"]["x-ufed.extraction_id"])
    assert by_type["contact"] == {"1"} and by_type["message"] == {"0"}
    lava = tmp_path / "lava"
    export(out, lava, progress=lambda m: None)
    db = sqlite3.connect(lava / "_lava_artifacts.db")
    shown = {d for t in lava_tables(lava, "arca_contact") for (d,) in db.execute(f'SELECT device FROM "{t}"')}
    assert shown == {f"{devices[0]['label']} (dev-01)"}


def test_device_without_identifiers_and_case_info(arca_spec, tmp_path):
    """A memory card alone has no IMEI or ICCID: the device needs no identifiers. The evidence number from
    <caseInformation> fills evidence_ref; case fields are kept as x-ufed.case.*; --evidence-ref overrides."""
    from arca_validate import validate
    from arca_tools.importers.ufdr.importer import import_ufdr
    src = tmp_path / "sd.ufdr"
    make_ufdr(src, "--case", "--no-device-info")
    for override, expected in ((None, "SYNTH-EX-0001"), ("OVERRIDE-1", "OVERRIDE-1")):
        out = tmp_path / f"p-{expected}.arca"
        import_ufdr(src, out, arca_spec / "schemas" / "0.1", progress=lambda m: None, evidence_ref=override)
        report = validate(out, full=True, schema_root=arca_spec / "schemas")
        assert report.valid, report.to_text()
        dev = json.loads((out / "manifest.json").read_text())["runs"][0]["devices"][0]
        assert dev["identifiers"] is None and dev["evidence_ref"] == expected
        assert dev["x-ufed.case.case_number"] == "SYNTH-CASE-0001"


def test_incomplete_items_keep_their_type(arca_spec, tmp_path):
    """Spec 5.2: incomplete items stay message, call, contact, location; the validator warns; attachments without
    content are listed in missing_files and shown in the LAVA export."""
    from arca_validate import validate
    from arca_tools.exporters.lava import export
    from arca_tools.importers.ufdr.importer import import_ufdr
    src = tmp_path / "inc.ufdr"
    make_ufdr(src, "--incomplete", "--chats", "1", "--messages-per-chat", "2", "--attachment-every", "0")
    out = tmp_path / "p.arca"
    stats = import_ufdr(src, out, arca_spec / "schemas" / "0.1", progress=lambda m: None)
    assert stats["rejected"] == 0 and stats["kept_as_other"] == {}
    assert stats["missing_files"] == {"not_in_source": 1, "remote_only": 1}
    assert stats["mapped_by_type"] == {"message": 5, "other": 3, "call": 4, "contact": 4, "location": 4, "media": 2}
    # tagged video and document get media records; the image without content and the database do not
    assert stats["media_records"] == {"video": 1, "document": 1} and stats["media_without_content"] == {"image": 1}
    report = validate(out, full=True, schema_root=arca_spec / "schemas")
    assert report.valid, report.to_text()
    assert sorted(f.message for f in report.findings if f.code == "record.incomplete") == [
        "1 call record(s): no party", "1 call record(s): no time", "1 contact record(s): neither name nor identifier",
        "1 location record(s): no time",
        "1 message record(s): no text, file, missing file or kind that explains the empty body"]
    msgs = {r["locator"]: r for r in records(out) if r["type"] == "message" and r.get("missing_files")}
    reasons = sorted(m["reason"] for r in msgs.values() for m in r["missing_files"])
    assert reasons == ["not_in_source", "remote_only"]
    media = {r["attrs"]["media_kind"]: r for r in records(out) if r["type"] == "media"}
    video = media["video"]
    assert video["times"][0]["role"] == "captured" and video["times"][0]["utc"] == "2026-02-01T09:00:00Z"
    assert (video["attrs"]["width"], video["attrs"]["height"]) == (1920, 1080)
    assert (video["attrs"]["camera_make"], video["attrs"]["camera_model"]) == ("Synthetic", "Cam 1")
    assert (video["attrs"]["latitude"], video["attrs"]["longitude"]) == (50.1, 8.6)
    assert video["attrs"]["x-ufed.meta.exifenumorientation"] == "1" and video["attrs"]["x-ufed.tags"] == "Video"
    assert "x-ufed.meta.local_path" not in video["attrs"] and video["raw"]["attrs"]["id"]
    doc_time = media["document"]["times"][0]   # other notation: kept as stored, no UTC
    assert doc_time["role"] == "x-ufed.capture_timestamp" and doc_time["utc"] is None
    assert doc_time["tz_assumed"] == "unknown"
    tagged = next(m for r in msgs.values() for m in r["missing_files"] if m["reason"] == "not_in_source")
    assert tagged == {"role": "attachment", "reason": "not_in_source", "name": "missing.jpg",
                      "original_path": "/data/media/0/DCIM/missing.jpg", "mime": "image/jpeg"}
    lava = tmp_path / "lava"
    export(out, lava, progress=lambda m: None)
    db = sqlite3.connect(lava / "_lava_artifacts.db")
    [table] = lava_tables(lava, name="WhatsApp - Messages")
    shown = [r[0] for r in db.execute(f'SELECT missing_files FROM "{table}" WHERE missing_files IS NOT NULL')]
    assert len(shown) == 2 and any("missing.jpg" in s for s in shown)


def test_export_receipt_and_journal(arca_spec, tmp_path):
    """The LAVA export leaves a receipt that leads back to device, exhibit number and input hash."""
    import hashlib
    from arca_validate import validate
    from arca_validate.schemas import SchemaSet
    from arca_tools.exporters.lava import export
    from arca_tools.importers.ufdr.importer import import_ufdr
    src = tmp_path / "sim.ufdr"
    make_ufdr(src, "--sim", "--chats", "2", "--messages-per-chat", "3", "--attachment-every", "2")
    pkg = tmp_path / "p.arca"
    import_ufdr(src, pkg, arca_spec / "schemas" / "0.1", progress=lambda m: None, evidence_ref="SYNTH-EX-1")
    lava = tmp_path / "lava"
    export(pkg, lava, progress=lambda m: None, operator="analyst01", journal_writer="ws-test")
    receipt = json.loads((lava / "arca-export-receipt.json").read_text())
    assert SchemaSet(arca_spec / "schemas" / "0.1").errors("export-receipt.schema.json", receipt) == []
    [source] = receipt["sources"]
    assert source["device_id"] == "dev-01" and source["evidence_ref"] == "SYNTH-EX-1"
    assert source["inputs"][0]["sha256"] == hashlib.sha256(src.read_bytes()).hexdigest()
    assert receipt["selection"]["records"] == sum(s["records"] for s in receipt["sources"]) == len(records(pkg))
    for o in receipt["outputs"]:
        assert hashlib.sha256((lava / o["path"]).read_bytes()).hexdigest() == o["sha256"]
    listed = (lava / "arca-export-records.txt").read_bytes()
    assert hashlib.sha256(listed).hexdigest() == receipt["selection"]["record_list"]["sha256"]
    report = validate(pkg, full=True, schema_root=arca_spec / "schemas")   # journal event is checked too
    assert report.valid, report.to_text()
    event = json.loads((pkg / "journal" / "ws-test.jsonl").read_text().splitlines()[-1])
    assert event["kind"] == "export.done" and event["payload"] == receipt


def test_record_ids_stable(arca_spec, ufdr, tmp_path):
    from arca_tools.importers.ufdr.importer import import_ufdr
    ids = []
    for n in (1, 2):
        out = tmp_path / f"p{n}.arca"
        import_ufdr(ufdr, out, arca_spec / "schemas" / "0.1", progress=lambda m: None)
        ids.append(sorted(r["record_id"] for r in records(out)))
    assert ids[0] == ids[1]


def test_input_not_modified(arca_spec, ufdr, tmp_path):
    from arca_tools.writer import sha256_file
    from arca_tools.importers.ufdr.importer import import_ufdr
    before = sha256_file(ufdr)
    import_ufdr(ufdr, tmp_path / "p.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    assert sha256_file(ufdr) == before


def test_export_lava_and_back(arca_spec, ufdr, tmp_path):
    from arca_validate import validate
    from arca_tools.exporters.lava import export
    from arca_tools.importers.ufdr.importer import import_ufdr
    pkg = tmp_path / "p.arca"
    import_ufdr(ufdr, pkg, arca_spec / "schemas" / "0.1", index=False, progress=lambda m: None)  # no index needed
    lava = tmp_path / "lava"
    stats = export(pkg, lava, progress=lambda m: None)
    assert stats["rows"] == 36 and stats["media_files"] == 4
    meta = json.loads((lava / "_lava_data.lava").read_text())
    assert meta["lava_schema_version"] == 2
    conv = [a for arts in meta["artifacts"].values() for a in arts if "data_views" in a]
    assert conv and conv[0]["data_views"]["conversation"]["textColumn"] == "message"
    db = sqlite3.connect(lava / "_lava_artifacts.db")
    for (path,) in db.execute("SELECT extraction_path FROM _lava_media_info"):
        assert (lava / path).is_file()
    # The LAVA folder is readable by the LAVA -> ARCA example of arca-spec, and attachments stay byte-identical.
    back = tmp_path / "back.arca"
    subprocess.run([sys.executable, str(arca_spec / "examples" / "lava" / "lava_to_arca.py"), str(lava), str(back)],
                   check=True, capture_output=True)
    assert validate(back, full=True, schema_root=arca_spec / "schemas").valid
    orig = {f["sha256"] for r in records(pkg) for f in r["files"]}
    again = {f["sha256"] for r in records(back) for f in r["files"]}
    assert orig == again and len(orig) == 4


def test_device_info_from_pg_dump(tmp_path):
    """report.xml without a Device Info section (as a real UFDR 8.5): the entries come from database.db."""
    from arca_tools.importers.ufdr.reader import UfdrSource
    p = tmp_path / "db.ufdr"
    make_ufdr(p)
    src = UfdrSource(p)
    assert src.xml_device_info == []
    entries, source = src.device_info()
    assert ("IMEI", "000000000000000", "0") in entries and "DeviceInfoEntries" in source


def test_pgdump_copy_unescape():
    from arca_tools.importers.ufdr.pgdump import copy_value
    assert copy_value("\\N") is None
    assert copy_value("a\\tb\\\\c\\nd") == "a\tb\\c\nd"
    assert copy_value("\\101\\x42\\q") == "ABq"   # octal, hex, any other character stands for itself


def test_pgdump_writer_against_reader(tmp_path):
    """The test-only dump writer produces what the reader (checked against real dumps) reads back."""
    import io
    sys.path.insert(0, str(ROOT / "tools"))
    import pgdump_writer
    from arca_tools.importers.ufdr.pgdump import PgDump
    data = pgdump_writer.dumps("device_x", [("T", [("Id", "uuid"), ("Name", "text"), ("At", "timestamp without time zone")],
                                             [("1", "a\tb\\c\nd", "2026-01-01 00:00:00.5"), ("2", None, None)])])
    d = PgDump(io.BytesIO(data))
    (t,) = d.tables()
    assert t["types"] == {"Id": "uuid", "Name": "text", "At": "timestamp without time zone"}
    assert list(d.rows(t)) == [{"Id": "1", "Name": "a\tb\\c\nd", "At": "2026-01-01 00:00:00.5"},
                               {"Id": "2", "Name": None, "At": None}]
    with pytest.raises(ValueError):
        PgDump(io.BytesIO(pgdump_writer.dumps("device_x", [], compression="zstd")))


def test_canon_matches_jcs():
    from arca_validate.jcs import canonicalize
    from arca_tools.canon import canon
    for v in [50.0, 8.001, 1e-5, 12.5, 1e16, -0.0, 3e21, {"ü": [1, None, "x\u0001"]}]:
        o = {"v": v, "b": [v]}
        assert canon(o) == canonicalize(o).decode()
