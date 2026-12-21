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
    assert stats["records"] == 18 + 3 + 3 + 3 + 3   # messages, chats (other), calls, contacts, locations
    assert (out / "index.sqlite").is_file() == index
    report = validate(out, full=True, schema_root=arca_spec / "schemas")   # full mode also checks every position
    assert report.valid, report.to_text()
    run = json.loads((out / "manifest.json").read_text())["runs"][0]
    assert run["device"]["device_id"] == "dev-01"
    recs = records(out)
    msgs = [r for r in recs if r["type"] == "message"]
    assert {r["attrs"]["direction"] for r in msgs} == {"incoming", "outgoing"}
    assert all(t["role"] != "sent" for r in msgs for t in r["times"])   # no guessing of sent/received
    assert sum(len(r["files"]) for r in msgs) == 4
    deleted = [r for r in msgs if r["attrs"]["deleted"]]
    assert len(deleted) == 3                                           # message 6 of each chat
    for r in recs:                                                     # every record keeps its model
        assert r["raw"] and r["provenance"]["locator"].startswith("report.xml;model=")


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
    assert stats["rows"] == 30 and stats["media_files"] == 4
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
    import shutil
    if not (shutil.which("initdb") or list(Path("/usr/lib/postgresql").glob("*/bin/initdb"))):
        pytest.skip("PostgreSQL server binaries needed to build the synthetic dump")
    from arca_tools.importers.ufdr.reader import UfdrSource
    p = tmp_path / "db.ufdr"
    make_ufdr(p, "--device-db")
    entries, source = UfdrSource(p).device_info()
    assert ("Model", "Synthetic phone") in entries and "DeviceInfoEntries" in source


def test_pgdump_copy_unescape():
    from arca_tools.importers.ufdr.pgdump import copy_value
    assert copy_value("\\N") is None
    assert copy_value("a\\tb\\\\c\\nd") == "a\tb\\c\nd"


def test_canon_matches_jcs():
    from arca_validate.jcs import canonicalize
    from arca_tools.canon import canon
    for v in [50.0, 8.001, 1e-5, 12.5, 1e16, -0.0, 3e21, {"ü": [1, None, "x\u0001"]}]:
        o = {"v": v, "b": [v]}
        assert canon(o) == canonicalize(o).decode()
