# SPDX-License-Identifier: Apache-2.0
"""Selection by type, app and artifact on import (UFDR on both sources, LAVA) and on export (LAVA), arca-list, and the
place and name of LAVA artifacts. Synthetic data only."""
import json
import sqlite3
import tomllib
import zipfile
from pathlib import Path

import pytest

from test_lava import make_lava
from test_pipeline import ROOT, make_ufdr, records


def sel(*argv):
    import argparse
    from arca_tools import selection
    ap = argparse.ArgumentParser()
    selection.add_arguments(ap)
    return selection.Selection.from_args(ap.parse_args(list(argv)))


def files_lines(pkg: Path) -> list[dict]:
    out = []
    for seg in sorted((pkg / "containers").glob("*.zip")):
        with zipfile.ZipFile(seg) as z:
            if "files.jsonl" in z.namelist():
                out += [json.loads(line) for line in z.read("files.jsonl").splitlines() if line.strip()]
    return out


def stored(pkg: Path) -> set[str]:
    out = set()
    for seg in sorted((pkg / "containers").glob("*.zip")):
        with zipfile.ZipFile(seg) as z:
            out |= {n[6:] for n in z.namelist() if n.startswith("files/")}
    return out


def run_entry(pkg: Path) -> dict:
    return json.loads((pkg / "manifest.json").read_text())["runs"][0]


@pytest.fixture(scope="module")
def ufdr(arca_spec, tmp_path_factory):
    """Full and filtered imports of one synthetic UFDR, both sources."""
    from arca_tools.importers.ufdr.importer import import_ufdr
    d = tmp_path_factory.mktemp("sel")
    make_ufdr(d / "s.ufdr", "--chats", "3", "--messages-per-chat", "6", "--attachment-every", "2", "--core-types")
    out = {}
    for source in ("xml", "db"):
        for name, s in (("full", None), ("wa", sel("--types", "message", "--app", "whatsapp"))):
            pkg = d / f"{name}-{source}.arca"
            stats = import_ufdr(d / "s.ufdr", pkg, arca_spec / "schemas" / "0.1", source=source, sel=s,
                                progress=lambda m: None)
            out[name, source] = pkg, stats
    return d, out


def test_ufdr_app_name_and_source_artifact(ufdr):
    _, out = ufdr
    recs = records(out["full", "db"][0])
    by = {}
    for r in recs:
        by.setdefault(r["attrs"].get("x-ufed.model_type") or r["attrs"]["source_artifact"], []).append(r)
    assert {r["attrs"]["app_name"] for r in by["InstantMessage"]} == {"WhatsApp", "Signal", "Telegram"}
    assert {r["attrs"]["app_name"] for r in by["Call"]} == {"Phone"}
    assert {r["attrs"]["app_name"] for r in by["Email"]} == {"Gmail"}
    # Source names a log or a database for these model types (checked on a real UFDR): no app_name
    assert all(r["attrs"].get("app_name") is None for t in ("Location", "Notification", "DeviceEvent", "AppsUsageLog")
               for r in by[t])
    assert {r["attrs"]["app_name"] for r in by["ApplicationUsage"]} >= {"Example One"}   # from Name
    assert {r["attrs"]["source_artifact"] for r in recs} >= {"Chat", "Call", "Contact", "Location", "tagged file"}
    assert not any(r["attrs"]["source_artifact"].startswith("UFED") for r in recs)


@pytest.mark.parametrize("source", ["xml", "db"])
def test_ufdr_import_with_selection(arca_spec, ufdr, source):
    from arca_validate import validate
    _, out = ufdr
    full, part = records(out["full", source][0]), records(out["wa", source][0])
    want = [r for r in full if r["type"] == "message" and r["attrs"].get("app_name") == "WhatsApp"]
    assert sorted(r["record_id"] for r in part) == sorted(r["record_id"] for r in want) and len(want) == 6
    # only the files of the records taken, byte-identical (same sha256), with their files.jsonl lines
    refs = {f["sha256"] for r in part for f in r["files"]}
    assert refs and stored(out["wa", source][0]) == refs
    assert {x["sha256"] for x in files_lines(out["wa", source][0])} == refs
    assert refs <= stored(out["full", source][0])
    entry = run_entry(out["wa", source][0])
    assert entry["selection"]["types"] == ["message"] and entry["selection"]["apps"] == ["whatsapp"]
    assert entry["selection"]["records_left_out"] == len(full) - len(part)
    assert "selection" not in run_entry(out["full", source][0])
    report = validate(out["wa", source][0], full=True, schema_root=arca_spec / "schemas")
    assert report.valid, report.to_text()
    assert "run.partial" in report.to_text()
    log = [json.loads(line) for seg in (out["wa", source][0] / "containers").glob("*.zip")
           for line in zipfile.ZipFile(seg).read("log.jsonl").splitlines()
           if "log.jsonl" in zipfile.ZipFile(seg).namelist()]
    assert any(e["msg"].startswith("selection: 6 records taken") for e in log)


def test_ufdr_media_by_type(arca_spec, tmp_path):
    from arca_tools.importers.ufdr.importer import import_ufdr
    make_ufdr(tmp_path / "s.ufdr", "--chats", "1", "--messages-per-chat", "4", "--attachment-every", "2",
              "--core-types")
    import_ufdr(tmp_path / "s.ufdr", tmp_path / "m.arca", arca_spec / "schemas" / "0.1", sel=sel("--types", "media"),
                progress=lambda m: None)
    recs = records(tmp_path / "m.arca")
    assert recs and {r["type"] for r in recs} == {"media"}
    assert stored(tmp_path / "m.arca") == {f["sha256"] for r in recs for f in r["files"]}


@pytest.mark.parametrize("tool, rtype", [("ufdr", "web_visit"), ("lava", "app_usage"), ("axiom", "message")])
def test_kept_as_other_counts_only_taken_records(arca_spec, tmp_path, tool, rtype):
    """Records that are left out give no 'kept as other' warning; with --types other they are taken and counted."""
    from importlib import import_module
    from test_axiom import make_axiom
    src = tmp_path / "src"
    if tool == "ufdr":
        make_ufdr(src, "--chats", "1", "--messages-per-chat", "1", "--core-types")
    else:
        {"lava": make_lava, "axiom": make_axiom}[tool](src)
    run = getattr(import_module(f"arca_tools.importers.{tool}.importer"), f"import_{tool}")
    kept, warned = {}, {}
    for name in (rtype, "other"):
        pkg = tmp_path / f"{name}.arca"
        kept[name] = run(src, pkg, arca_spec / "schemas" / "0.1", sel=sel("--types", name),
                         progress=lambda m: None)["kept_as_other"]
        warned[name] = any(b"kept as other" in zipfile.ZipFile(seg).read("log.jsonl")
                           for seg in (pkg / "containers").glob("*.zip")
                           if "log.jsonl" in zipfile.ZipFile(seg).namelist())
    assert kept[rtype] == {} and not warned[rtype]
    assert kept["other"] and warned["other"]


def test_main_exit_code_when_nothing_found(arca_spec, ufdr, capsys):
    from arca_tools.importers.ufdr.importer import main
    d, _ = ufdr
    rc = main([str(d / "s.ufdr"), str(d / "none.arca"), "--schemas", str(arca_spec / "schemas" / "0.1"),
               "--app", "Example"])
    out = capsys.readouterr()
    assert rc == 1 and "WARNING: nothing found for 'Example'" in out.err and (d / "none.arca" / "manifest.json").is_file()
    assert "--files has no effect" in out.out


def test_filtered_export_equals_filtered_import(ufdr, tmp_path):
    """Full import plus filtered export gives the same records as a filtered import; only their files and file names
    are handed over."""
    from arca_tools.exporters.lava import export
    _, out = ufdr
    lava = tmp_path / "lava"
    stats = export(out["full", "db"][0], lava, sel("--types", "message", "--app", "whatsapp"), progress=lambda m: None)
    ids = (lava / "arca-export-records.txt").read_text().split()
    assert ids == sorted(r["record_id"] for r in records(out["wa", "db"][0]))
    receipt = json.loads((lava / "arca-export-receipt.json").read_text())
    crit = receipt["selection"]["criteria"]
    assert crit["types"] == ["message"] and crit["apps"] == ["whatsapp"] and crit["media"] is True
    assert crit["records_left_out"] == len(records(out["full", "db"][0])) - len(ids)
    refs = {f["sha256"] for r in records(out["wa", "db"][0]) for f in r["files"]}
    db = sqlite3.connect(lava / "_lava_artifacts.db")
    assert {s for (s,) in db.execute("SELECT sha256 FROM _file_path_list")} == refs
    assert receipt["selection"]["files"] == len(refs) == stats["media_files"]
    full = tmp_path / "full"
    export(out["full", "db"][0], full, progress=lambda m: None)   # without a selection: every file name, as before
    names = {x["sha256"] for x in files_lines(out["full", "db"][0])}
    assert {s for (s,) in sqlite3.connect(full / "_lava_artifacts.db").execute("SELECT sha256 FROM _file_path_list")} \
        == names
    assert "records_left_out" not in json.loads((full / "arca-export-receipt.json").read_text())["selection"]["criteria"]


def test_export_main_exit_code(ufdr, tmp_path, capsys):
    from arca_tools.exporters.lava import main
    _, out = ufdr
    assert main([str(out["full", "db"][0]), str(tmp_path / "x"), "--app", "Example Nothing"]) == 1
    assert "WARNING: nothing found for 'Example Nothing'" in capsys.readouterr().err
    assert (tmp_path / "x" / "arca-export-receipt.json").is_file()


def test_arca_list(ufdr, capsys):
    from arca_tools.listing import main
    _, out = ufdr
    assert main([str(out["full", "db"][0]), "--types", "message"]) == 0
    text = capsys.readouterr().out
    assert text.splitlines()[0].split() == ["TYPE", "APPS", "ARTIFACT", "COUNT"]
    assert any(line.split()[:4] == ["message", "WhatsApp", "|", "whatsapp"] and line.split()[-1] == "6"
               for line in text.splitlines())


# ------------------------------------------------------------------ LAVA importer


@pytest.fixture(scope="module")
def lava_in(tmp_path_factory):
    return make_lava(tmp_path_factory.mktemp("lin") / "lava")


def test_lava_import_with_selection(arca_spec, lava_in, tmp_path):
    from arca_tools.importers.lava.importer import import_lava
    schemas = arca_spec / "schemas" / "0.1"
    import_lava(lava_in, tmp_path / "full.arca", schemas, progress=lambda m: None)
    full = records(tmp_path / "full.arca")
    stats = import_lava(lava_in, tmp_path / "calls.arca", schemas, progress=lambda m: None, sel=sel("--types", "call"))
    calls = records(tmp_path / "calls.arca")
    assert calls and {r["type"] for r in calls} == {"call"}
    assert sorted(r["record_id"] for r in calls) == sorted(r["record_id"] for r in full if r["type"] == "call")
    assert stats["artifacts_not_mapped"] > 0   # tables that cannot give a call are counted, not mapped
    assert run_entry(tmp_path / "calls.arca")["selection"]["records_left_out"] == len(full) - len(calls)
    artifact = next(r["attrs"]["source_artifact"] for r in full if r["files"])
    import_lava(lava_in, tmp_path / "art.arca", schemas, progress=lambda m: None, sel=sel("--artifact", artifact))
    part = records(tmp_path / "art.arca")
    assert part and {r["attrs"]["source_artifact"] for r in part} == {artifact}
    assert stored(tmp_path / "art.arca") == {f["sha256"] for r in part for f in r["files"]}
    assert {x["sha256"] for x in files_lines(tmp_path / "art.arca")} == stored(tmp_path / "art.arca")


def test_selection_counts_unread_records():
    s = sel("--types", "call")
    s.skip(3)
    assert s.criteria()["records_left_out"] == 3
    s.skip(None)
    assert s.criteria()["records_left_out"] is None and "not all counted" in s.report()[0]


# ------------------------------------------------------------------ LAVA export: places and names


def place(records_):
    """{key: (category, name)} for records given as (type, attrs, provenance)."""
    from arca_tools.exporters.lava import Placement, load_categories
    p = Placement(load_categories())
    keys = [p.key(t, a, prov) for t, a, prov in records_]
    return [p.place(k) for k in keys]


def test_category_follows_the_app():
    got = place([("call", {"app_name": "WhatsApp", "service": "whatsapp", "source_artifact": "Call"}, {}),
                 ("contact", {"app_name": "WhatsApp"}, {}),
                 ("message", {"service": "whatsapp"}, {}),
                 ("call", {"app_name": "KakaoTalk"}, {}),           # [app_call] before [app]
                 ("contact", {"app_name": "Zangi Messenger"}, {}),  # [app_contact]
                 ("message", {"app_name": "Zangi Messenger"}, {}),
                 ("other", {"app_name": "Instagram", "source_artifact": "Synthetic"}, {}),
                 ("call", {"source_artifact": "Call"}, {}),
                 ("call", {}, {}),
                 ("message", {"service": "email", "app_name": "Example Mail"}, {}),
                 ("web_visit", {"browser": "Firefox", "app_name": "ignored"}, {}),
                 ("media", {"media_kind": "video", "source_artifact": "tagged file"}, {}),
                 ("other", {"source_artifact": "Synthetic"}, {}),
                 ("finding", {"source_artifact": "Rule"}, {})])
    assert got == [("Messaging", "WhatsApp - Calls"), ("Messaging", "WhatsApp - Contacts"),
                   ("Messaging", "whatsapp - Messages"), ("Calls & Contacts", "KakaoTalk - Calls"),
                   ("Calls & Contacts", "Zangi Messenger - Contacts"), ("Messaging", "Zangi Messenger - Messages"),
                   ("Social Media", "Instagram - Synthetic"), ("Calls & Contacts", "Calls (Call)"),
                   ("Calls & Contacts", "Calls"), ("Email", "Example Mail - Emails"),
                   ("Browsers", "Firefox - Web History"), ("Photos & Media", "Videos (tagged file)"),
                   ("Other", "Synthetic"), ("Other", "Findings (Rule)")]


def test_device_activity_by_type_searches_by_app():
    got = place([("app_usage", {"app": "invalid.example.one"}, {}),
                 ("app_usage", {"app": "invalid.example.two", "app_name": "Two"}, {}),
                 ("event", {"category": "notification", "app_name": "WhatsApp"}, {}),
                 ("event", {"category": "connectivity"}, {}),
                 ("event", {"category": "account"}, {}),
                 ("event", {"category": "x-synth.thing"}, {}),
                 ("event", {"category": "search", "app_name": "Firefox"}, {}),
                 ("event", {"category": "download", "source_artifact": "FileDownload"}, {})])
    assert got == [("Device Activity", "App Usage"), ("Device Activity", "App Usage"),
                   ("Device Activity", "Notifications"), ("Network & Connectivity", "Connectivity"),
                   ("Accounts & Credentials", "Accounts"), ("Device Activity", "Events"),
                   ("Browsers", "Firefox - Searches"), ("Device Activity", "Downloads (FileDownload)")]


def test_spelling_case_and_package_ids():
    got = place([("message", {"app_name": "whatsapp"}, {}), ("message", {"app_name": "WhatsApp"}, {}),
                 ("message", {"app_name": "WhatsApp"}, {}), ("message", {"service": "WHATSAPP"}, {}),
                 ("message", {"service": "sms"}, {}), ("message", {"service": "Sms"}, {}),
                 ("message", {"app": "com.whatsapp"}, {})])
    assert got[:4] == [("Messaging", "WhatsApp - Messages")] * 4      # one artifact, most frequent app_name
    assert got[4:6] == [("Messaging", "SMS - Messages")] * 2
    assert got[6] == ("Messaging", "com.whatsapp - Messages")          # an id is not merged with a display name


def test_leapp_place_only_from_complete_fields():
    lava = {"x-lava.category": "Synthetic Category", "x-lava.artifact": "Synthetic - Things", "x-lava.module": "m"}
    got = place([("other", {"source_artifact": "Synthetic - Things"}, lava),
                 ("other", {"source_artifact": "Synthetic - Things"}, dict(lava, **{"x-lava.category": ""})),
                 ("message", {"service": "sms"}, dict(lava, **{"x-lava.module": "arca_message"}))])
    assert got == [("Synthetic Category", "Synthetic - Things"), ("Other", "Synthetic - Things"),
                   ("Messaging", "SMS - Messages")]


def test_table_names_get_a_number(arca_spec, tmp_path):
    """Two artifacts whose names give the same table: the later one gets a number instead of failing."""
    from arca_tools.exporters.lava import export
    from arca_tools.writer import PackageWriter
    pkg = tmp_path / "p.arca"
    base = {"locator": "", "times": [], "parties": [], "text": None, "files": [], "raw": {}}
    with PackageWriter(pkg, arca_spec / "schemas" / "0.1", title="t", plugin={"name": "synthetic", "version": "0"},
                       tool={"name": "synthetic", "version": "0"}, host={"name": "test", "version": "0"},
                       inputs=[{"name": "in", "size": 0, "sha256": "0" * 64, "md5": None, "sha1": None}],
                       devices=[{"device_id": "dev-01"}]) as w:
        for i, src in enumerate(["Synthetic: Things", "Synthetic Things", "Synthetic Things!"]):
            w.add_record(dict(base, type="other", locator=f"r={i}", attrs={"source_artifact": src}))
    export(pkg, tmp_path / "l", progress=lambda m: None)
    meta = json.loads((tmp_path / "l" / "_lava_data.lava").read_text())
    tables = sorted(a["tablename"] for a in meta["artifacts"]["Other"])
    assert tables == ["synthetic_things", "synthetic_things_2", "synthetic_things_3"]


def lava_rows(folder: Path) -> dict[str, int]:
    db = sqlite3.connect(folder / "_lava_artifacts.db")
    meta = json.loads((folder / "_lava_data.lava").read_text())
    return {(c, a["name"], a["tablename"]): db.execute(f'SELECT count(*) FROM "{a["tablename"]}"').fetchone()[0]
            for c, arts in meta["artifacts"].items() for a in arts}


def test_export_reimport_same_types_and_counts(arca_spec, ufdr, tmp_path):
    """Import the export again with the LAVA importer: one record per row, messages stay messages."""
    from arca_tools.exporters.lava import export
    from arca_tools.importers.lava.importer import import_lava
    _, out = ufdr
    export(out["full", "db"][0], tmp_path / "l", progress=lambda m: None)
    stats = import_lava(tmp_path / "l", tmp_path / "back.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    full = records(out["full", "db"][0])
    assert stats["records"] == len(full) == sum(lava_rows(tmp_path / "l").values())
    assert stats["mapped_by_type"]["message"] == sum(r["type"] == "message" for r in full)


def test_lava_export_complete_without_lava_fields(arca_spec, lava_in, tmp_path, monkeypatch):
    """Same-tool exception: with renamed x-lava. fields the export is still complete, placed by the common fields."""
    from arca_tools.exporters import lava
    from arca_tools.importers.lava.importer import import_lava
    import_lava(lava_in, tmp_path / "p.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    lava.export(tmp_path / "p.arca", tmp_path / "before", progress=lambda m: None)
    original = lava.ArcaPackage.records
    monkeypatch.setattr(lava.ArcaPackage, "records", lambda self: (
        json.loads(json.dumps(r).replace("x-lava.", "x-lava.renamed_")) for r in original(self)))
    lava.export(tmp_path / "p.arca", tmp_path / "after", progress=lambda m: None)
    before, after = lava_rows(tmp_path / "before"), lava_rows(tmp_path / "after")
    assert sum(before.values()) == sum(after.values()) == len(records(tmp_path / "p.arca"))
    assert set(before) != set(after) and all(not name.startswith("ARCA") for _, name, _ in after)


# ------------------------------------------------------------------ package data


def test_package_data_declared():
    conf = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["arca_tools"]
    for rel in conf:
        assert (ROOT / "src" / "arca_tools" / rel).is_file(), rel
    assert set(conf) == {"app_aliases.toml", "exporters/lava_categories.toml"}


def test_installed_package_finds_its_data(tmp_path):
    """Build a wheel, install it into an empty folder and load both data files from there."""
    import shutil
    import subprocess
    import sys
    pytest.importorskip("setuptools")
    src = tmp_path / "src-copy"
    shutil.copytree(ROOT, src, ignore=shutil.ignore_patterns(".git", ".venv", "build", "*.egg-info", "__pycache__",
                                                             ".pytest_cache"))
    run = lambda *a: subprocess.run([sys.executable, "-m", "pip", *a], check=True, capture_output=True)  # noqa: E731
    run("wheel", "--no-deps", "--no-build-isolation", "-w", str(tmp_path / "wheel"), str(src))
    run("install", "--no-deps", "--target", str(tmp_path / "site"), *map(str, (tmp_path / "wheel").glob("*.whl")))
    code = ("from arca_tools import selection; from arca_tools.exporters import lava; "
            "assert 'site' in selection.__file__; "
            "print(len(selection.load_aliases(selection.DEFAULT_ALIASES)), len(lava.load_categories()['app']))")
    r = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(tmp_path / 'site')!r}); "
                        + code], check=True, capture_output=True, text=True, cwd=tmp_path)
    n_aliases, n_apps = map(int, r.stdout.split())
    assert n_aliases > 0 and n_apps > 0
