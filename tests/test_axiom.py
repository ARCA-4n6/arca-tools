# SPDX-License-Identifier: Apache-2.0
"""AXIOM importer on a synthetic case (tools/make_synthetic_axiom.py): -wal rows, devices, segmented and incomplete
attachments, the EXTERNAL placeholder, unknown artifacts, refined results, schema versions, temporary copies."""
import hashlib
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from test_pipeline import records

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import make_synthetic_axiom as synth  # noqa: E402


def make_axiom(path: Path, *extra: str) -> Path:
    subprocess.run([sys.executable, str(ROOT / "tools" / "make_synthetic_axiom.py"), str(path), *extra], check=True,
                   capture_output=True)
    return path


@pytest.fixture(scope="module")
def package(arca_spec, tmp_path_factory):
    from arca_tools.importers.axiom.importer import import_axiom
    d = tmp_path_factory.mktemp("axiom")
    make_axiom(d / "case", "--portable")
    stats = import_axiom(d / "case", d / "p.arca", arca_spec / "schemas" / "0.1", validate=True,
                         progress=lambda m: None)
    return d / "p.arca", stats


def by_hit(pkg):
    return {int(r["locator"].rsplit("=", 1)[1]): r for r in records(pkg)}


def stored(pkg, sha):
    for seg in (pkg / "containers").glob("*.zip"):
        with zipfile.ZipFile(seg) as z:
            if f"files/{sha}" in z.namelist():
                return z.read(f"files/{sha}")
    return None


def test_valid(arca_spec, package):
    from arca_validate import validate
    pkg, stats = package
    report = validate(pkg, full=True, schema_root=arca_spec / "schemas")
    assert report.valid, report.errors
    assert stats["rejected"] == 0


def test_wal_rows_are_read(package):
    recs = by_hit(package[0])
    assert recs[synth.WAL_HIT]["text"] == "only in the wal"


def test_devices_and_unassigned(package):
    pkg, _ = package
    import json
    manifest = json.loads((pkg / "manifest.json").read_text())
    devs = {d["device_id"]: d for d in manifest["runs"][0]["devices"]}
    assert set(devs) == {"dev-01", "dev-02", "unassigned"}
    assert devs["dev-01"]["label"] == "Phone A" and devs["dev-02"]["label"] == "Phone B"
    recs = by_hit(pkg)
    assert {h: recs[h]["device_id"] for h in (10, 12, 20, 30)} == {10: "dev-01", 12: "dev-01", 20: "dev-02",
                                                                   30: "unassigned"}
    assert all("device_id" in r for r in recs.values())
    assert [i["name"] for i in manifest["runs"][0]["inputs"]] == ["Case.mfdb"]


def test_message_mapping_and_segments(package):
    pkg, _ = package
    recs = by_hit(pkg)
    m = recs[10]
    assert m["type"] == "message" and m["attrs"]["direction"] == "incoming" and m["attrs"]["service"] == "mms"
    assert {t["role"] for t in m["times"]} == {"sent", "received"}
    assert m["parties"][0] == {"role": "from", "kind": "phone", "value": "+999 1000001", "value_norm": "+9991000001",
                               "display_name": "Synthetic Peer", "is_self": None}
    assert m["attrs"]["thread"]["id"] == "7"
    (f,) = m["files"]
    assert stored(pkg, f["sha256"]) == b"".join(synth.SEGMENTED)   # joined by sequence, not by table order
    assert hashlib.sha256(b"".join(synth.SEGMENTED)).hexdigest() == f["sha256"]
    out = recs[11]
    assert out["attrs"]["direction"] == "outgoing" and [p["role"] for p in out["parties"]] == ["from", "to", "to"]
    assert out["files"] == [] and out["missing_files"] == [{"role": "attachment", "reason": "unreadable",
                                                            "mime": "image/png"}]


def test_media_external_placeholder_and_local_time(package):
    pkg, _ = package
    recs = by_hit(pkg)
    pic = recs[12]
    assert pic["type"] == "media" and pic["attrs"]["camera_make"] == "Synthetic Camera"
    assert {f["role"] for f in pic["files"]} == {"self", "thumbnail"}
    assert pic["attrs"]["latitude"] == 47.5 and pic["attrs"]["width"] == 4
    times = {t["role"]: t for t in pic["times"]}
    assert times["captured"]["utc"] == "2023-11-14T22:15:20Z"
    local = times["x-axiom.exif_create_date_time_local_time_yyyy_mm_dd"]
    assert local["tz_assumed"] == "unknown" and local["utc"] is None
    ext = recs[13]   # image is the EXTERNAL placeholder: not stored, so no media record
    assert ext["type"] == "other" and ext["attrs"]["x-arca-tools.intended_type"] == "media"
    assert ext["missing_files"] == [{"role": "self", "reason": "not_in_source", "mime": "image/jpeg",
                                     "original_path": "phone-a.zip\\DCIM\\IMG_0001.jpg"}]
    assert all(stored(pkg, f["sha256"]) != b"EXTERNAL" for f in ext["files"])


def test_call_contact_unknown_and_derived(package):
    recs = by_hit(package[0])
    call = recs[20]
    assert call["type"] == "call" and call["attrs"]["status"] == "missed" and call["attrs"]["duration_s"] == 65
    assert call["parties"][0]["role"] == "to" and {t["role"] for t in call["times"]} == {"start", "end"}
    contact = recs[21]
    assert contact["type"] == "contact" and contact["attrs"]["name"] == "Peer B"
    assert sorted(p["kind"] for p in contact["parties"]) == ["email", "phone", "phone"]
    unknown = recs[22]
    assert unknown["type"] == "other" and unknown["attrs"]["source_artifact"] == synth.UNKNOWN_ARTIFACT
    assert unknown["times"][0]["role"] == "x-axiom.seen_date_time_utc_yyyy_mm_dd"
    derived = recs[23]
    assert derived["type"] == "other" and derived["attrs"]["x-axiom.derived"] is True
    assert derived["attrs"]["x-axiom.derived_from_hit"] == "21"


def test_raw_keeps_the_whole_hit(package):
    r = by_hit(package[0])[12]["raw"]
    assert r["hit_id"] == 12 and r["artifact"] == "Pictures" and r["artifact_group"] == "Media"
    assert {f["field"] for f in r["fragments"]} >= {"Image", "File Name", "Make", "MD5 Hash", "_thumbnail"}
    assert r["locations"][0]["source_path"] == "phone-a.zip\\DCIM\\IMG_0001.jpg"


def test_file_names(package):
    pkg, _ = package
    import json
    lines = []
    for seg in (pkg / "containers").glob("*.zip"):
        with zipfile.ZipFile(seg) as z:
            lines += [json.loads(x) for x in z.read("files.jsonl").decode().splitlines()]
    byname = {ln["name"]: ln for ln in lines}
    assert byname["IMG_0001.jpg"]["original_path"] == "phone-a.zip\\DCIM\\IMG_0001.jpg"
    assert byname["IMG_0001.jpg"]["mime"] == "image/jpeg" and byname["IMG_0001.jpg"]["device_id"] == "dev-01"
    constructed = [ln for ln in lines if ln.get("x-axiom.name_constructed")]
    assert constructed and all(re.fullmatch(r"hit-.+\.\w+", ln["name"]) for ln in constructed)


def test_unknown_schema_refused(arca_spec, tmp_path):
    from arca_tools.importers.axiom.importer import import_axiom
    make_axiom(tmp_path / "case", "--schema", "9.1")
    with pytest.raises(RuntimeError, match="case schema 9.1"):
        import_axiom(tmp_path / "case", tmp_path / "p.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    assert not (tmp_path / "p.arca").exists()
    stats = import_axiom(tmp_path / "case" / "Case.mfdb", tmp_path / "q.arca", arca_spec / "schemas" / "0.1",
                         allow_unknown_schema=True, progress=lambda m: None)
    assert stats["case_schema"] == "9.1" and stats["records"] == 10


def test_temp_copy_is_deleted(arca_spec, tmp_path):
    from arca_tools.importers.axiom.importer import import_axiom
    make_axiom(tmp_path / "case")
    (tmp_path / "tmp").mkdir()
    stats = import_axiom(tmp_path / "case", tmp_path / "p.arca", arca_spec / "schemas" / "0.1",
                         temp_dir=tmp_path / "tmp", progress=lambda m: None)
    assert stats["records"] == 10 and list((tmp_path / "tmp").iterdir()) == []
    make_axiom(tmp_path / "bad", "--schema", "9.1")   # also after an error
    with pytest.raises(RuntimeError):
        import_axiom(tmp_path / "bad", tmp_path / "q.arca", arca_spec / "schemas" / "0.1", temp_dir=tmp_path / "tmp",
                     progress=lambda m: None)
    assert list((tmp_path / "tmp").iterdir()) == []


def test_selection_stores_only_taken_files(arca_spec, tmp_path):
    from arca_tools import selection
    from arca_tools.importers.axiom.importer import import_axiom
    make_axiom(tmp_path / "case")
    sel = selection.Selection(types=["message"])
    stats = import_axiom(tmp_path / "case", tmp_path / "p.arca", arca_spec / "schemas" / "0.1", sel=sel,
                         progress=lambda m: None)
    assert stats["mapped_by_type"] == {"message": 3} and stats["files_stored"] == 1
    assert sel.criteria()["records_left_out"] == 7


def test_party_fields_and_read_flag():
    from arca_tools.importers.axiom.mapping import READ_FLAGS, parties_of
    from arca_tools.importers.axiom.reader import FieldDef, Fragment

    def fr(name, value, ct="PersonSenderIdentifier"):
        return Fragment(1, FieldDef(name, name, "String", frozenset({ct}), 0), value)
    # an ID field is the value, the plain field (what AXIOM shows) its display name
    (p,) = parties_of([fr("Sender", "Peer Name"), fr("Sender ID", "12345")], "from")
    assert (p["value"], p["kind"], p["display_name"]) == ("12345", "user_id", "Peer Name")
    (p,) = parties_of([fr("Sender", "+999 1"), fr("Sender Name", "Peer")], "from")
    assert (p["value"], p["kind"], p["display_name"]) == ("+999 1", "phone", "Peer")
    (p,) = parties_of([fr("Sender", '["1@s.whatsapp.net"]')], "from")
    assert p["kind"] == "user_id"
    assert {"read", "unread", "not read"} == READ_FLAGS
