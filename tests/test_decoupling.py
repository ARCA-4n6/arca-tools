# SPDX-License-Identifier: Apache-2.0
"""Importers and exporters are independent (arca-spec section 8): a change in one tool must not reach the exporters of others.

Two checks: no exporter names an `x-` field of another tool, and the LAVA export stays the same when every UFED field
is renamed or `raw` has a different structure.
"""
import json
import re
import sqlite3
import zipfile
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

import pytest

from test_lava import make_lava
from test_pipeline import make_ufdr

SRC = Path(__file__).resolve().parents[1] / "src" / "arca_tools"
EXPORTERS = SRC / "exporters"
# Modules that read packages for every tool, like an exporter: they may name no tool's x- field at all.
READERS = [SRC / "selection.py", SRC / "listing.py"]
OWN = {"lava": {"lava"}, "ufdr": {"ufed"}}   # exporter module -> producer of its own format (same-tool exception)
SHARED = {"arca-tools"}
X_FIELD = re.compile(r"\bx-([a-z0-9][a-z0-9_-]*)\.")


@pytest.mark.parametrize("module", sorted(EXPORTERS.rglob("*.py")) + READERS, ids=lambda p: p.name)
def test_exporter_names_no_foreign_field(module):
    owner = module.relative_to(EXPORTERS).parts[0].removesuffix(".py") if EXPORTERS in module.parents else None
    allowed = OWN.get(owner, set()) | SHARED
    foreign = [f"{module.name}:{n}: {line.strip()}" for n, line in
               enumerate(module.read_text(encoding="utf-8").splitlines(), 1)
               if any(producer not in allowed for producer in X_FIELD.findall(line))]
    assert not foreign, "exporter uses fields of another tool (arca-spec section 8):\n" + "\n".join(foreign)


def test_lava_main_time_prefers_common_role():
    from arca_tools.exporters.lava import pick_time
    t1, t2 = "2026-03-02T08:00:00Z", "2026-03-02T09:00:00Z"
    assert pick_time([("x-any.timestamp", t1), ("end", t2)]) == ("end", t2)
    assert pick_time([("x-any.timestamp", t1), ("x-any.other", t2)]) == ("x-any.timestamp", t1)
    assert pick_time([("x-any.timestamp", t1), ("end", None)]) == ("x-any.timestamp", t1)
    assert pick_time([]) == (None, None)


@pytest.fixture(scope="module")
def package(arca_spec, tmp_path_factory) -> Path:
    from arca_tools.importers.ufdr.importer import import_ufdr
    d = tmp_path_factory.mktemp("decoupling")
    make_ufdr(d / "s.ufdr", "--chats", "3", "--messages-per-chat", "6", "--attachment-every", "4", "--core-types")
    import_ufdr(d / "s.ufdr", d / "p.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    return d / "p.arca"


def rows(folder: Path) -> dict[str, list[dict]]:
    """Every artifact table of a LAVA folder."""
    db = sqlite3.connect(folder / "_lava_artifacts.db")
    db.row_factory = sqlite3.Row
    try:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'") if r[0][0] != "_"]
        return {t: [dict(r) for r in db.execute(f'SELECT * FROM "{t}" ORDER BY rowid')] for t in tables}
    finally:
        db.close()


def rename_fields(value):
    """The same data as if UFED, and with it the importer, had other names for all its own fields."""
    return json.loads(json.dumps(value).replace("x-ufed.", "x-ufed.renamed_"))


def change_raw(value):
    return {**value, "raw": {"new_structure": [1, 2]}} if "raw" in value else value


@pytest.mark.parametrize("change", [rename_fields, change_raw])
def test_lava_export_does_not_depend_on_ufed(package, tmp_path, monkeypatch, change):
    from arca_tools.exporters import lava
    lava.export(package, tmp_path / "before", progress=lambda m: None)
    for name in ("records", "file_names"):
        original = getattr(lava.ArcaPackage, name)
        monkeypatch.setattr(lava.ArcaPackage, name, lambda self, original=original: map(change, original(self)))
    lava.export(package, tmp_path / "after", progress=lambda m: None)
    before, after = rows(tmp_path / "before"), rows(tmp_path / "after")
    assert sum(map(len, before.values())) == 56   # 36 + 20 records of --core-types

    def plain(tables):   # passed-through content may differ in names (rename) or as a whole (raw), nothing else
        text = json.dumps({t: [{k: v for k, v in r.items() if not (change is change_raw and k == "raw")} for r in rs]
                           for t, rs in tables.items()})
        return json.loads(text.replace("x-ufed.renamed_", "x-ufed."))
    assert plain(after) == plain(before)
    assert after != before   # the change did reach the export


def ufdr_models(folder: Path) -> dict[str, int]:
    """Number of models per type in the report.xml of a UFDR export, nested ones included, and of files by class."""
    with zipfile.ZipFile(next(folder.glob("*.ufdr"))) as z:
        root = ElementTree.fromstring(z.read("report.xml"))
    ns = "{http://pa.cellebrite.com/report/2.0}"
    return Counter([m.get("type") for m in root.iter(f"{ns}model")]
                   + [f"file: {i.text}" for i in root.iter(f"{ns}item") if i.get("name") == "Tags"])


def rename_lava(value):
    return json.loads(json.dumps(value).replace("x-lava.", "x-lava.renamed_"))


@pytest.mark.parametrize("change", [rename_lava, change_raw])
def test_ufdr_export_does_not_depend_on_lava(arca_spec, tmp_path, monkeypatch, change):
    from arca_tools.exporters import ufdr
    from arca_tools.importers.lava.importer import import_lava
    make_lava(tmp_path / "lava")
    import_lava(tmp_path / "lava", tmp_path / "p.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    before = ufdr.export(tmp_path / "p.arca", tmp_path / "before")
    for name in ("records", "file_names"):
        original = getattr(ufdr.ArcaPackage, name)
        monkeypatch.setattr(ufdr.ArcaPackage, name, lambda self, original=original: map(change, original(self)))
    after = ufdr.export(tmp_path / "p.arca", tmp_path / "after")
    assert ufdr_models(tmp_path / "after") == ufdr_models(tmp_path / "before")
    assert after["skipped_types"] == before["skipped_types"] and set(before["skipped_types"]) == {"other"}
    assert {"Chat", "InstantMessage", "Call", "Contact", "VisitedPage", "Location"} <= set(before["models"]) | {"Chat"}


@pytest.mark.parametrize("change", [rename_fields, change_raw])
def test_ufdr_export_falls_back_to_common_fields(package, tmp_path, monkeypatch, change):
    """The exporter may use its own tool's fields (arca-spec section 8) but must not need them."""
    from arca_tools.exporters import ufdr
    before = ufdr.export(package, tmp_path / "before")
    for name in ("records", "file_names"):
        original = getattr(ufdr.ArcaPackage, name)
        monkeypatch.setattr(ufdr.ArcaPackage, name, lambda self, original=original: map(change, original(self)))
    after = ufdr.export(package, tmp_path / "after")
    core = {"InstantMessage", "Email", "Call", "Contact", "Location", "VisitedPage", "AppsUsageLog", "ApplicationUsage",
            "Notification", "DeviceConnectivity", "SearchedItem", "DeviceEvent", "FileDownload", "tagged file"}
    demoted = {k: n - after["models"].get(k, 0) for k, n in before["models"].items() if k in core}
    assert before["skipped_types"] == {}
    assert sum(n for k, n in before["models"].items() if k not in core) + sum(demoted.values()) == \
        after["skipped_types"]["other"] - before["written_as_device_info"]
    assert core <= set(after["models"])


# AXIOM: a third tool needs nothing but its importer; both exporters ignore its x- fields and raw ----------------------
@pytest.fixture(scope="module")
def axiom_package(arca_spec, tmp_path_factory) -> Path:
    from arca_tools.importers.axiom.importer import import_axiom
    from test_axiom import make_axiom
    d = tmp_path_factory.mktemp("decoupling-axiom")
    make_axiom(d / "case")
    import_axiom(d / "case", d / "p.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    return d / "p.arca"


def rename_axiom(value):
    return json.loads(json.dumps(value).replace("x-axiom.", "x-axiom.renamed_"))


@pytest.mark.parametrize("change", [rename_axiom, change_raw])
def test_lava_export_does_not_depend_on_axiom(axiom_package, tmp_path, monkeypatch, change):
    from arca_tools.exporters import lava
    lava.export(axiom_package, tmp_path / "before", progress=lambda m: None)
    for name in ("records", "file_names"):
        original = getattr(lava.ArcaPackage, name)
        monkeypatch.setattr(lava.ArcaPackage, name, lambda self, original=original: map(change, original(self)))
    lava.export(axiom_package, tmp_path / "after", progress=lambda m: None)
    before, after = rows(tmp_path / "before"), rows(tmp_path / "after")
    assert sum(map(len, before.values())) == 10

    def plain(tables):   # passed-through content may differ in names (rename) or as a whole (raw), nothing else
        text = json.dumps({t: [{k: v for k, v in r.items() if not (change is change_raw and k == "raw")} for r in rs]
                           for t, rs in tables.items()})
        return json.loads(text.replace("x-axiom.renamed_", "x-axiom."))
    assert plain(after) == plain(before)
    assert after != before   # the change did reach the export


@pytest.mark.parametrize("change", [rename_axiom, change_raw])
def test_ufdr_export_does_not_depend_on_axiom(axiom_package, tmp_path, monkeypatch, change):
    from arca_tools.exporters import ufdr
    before = ufdr.export(axiom_package, tmp_path / "before")
    for name in ("records", "file_names"):
        original = getattr(ufdr.ArcaPackage, name)
        monkeypatch.setattr(ufdr.ArcaPackage, name, lambda self, original=original: map(change, original(self)))
    after = ufdr.export(axiom_package, tmp_path / "after")
    assert ufdr_models(tmp_path / "after") == ufdr_models(tmp_path / "before")
    assert after["models"] == before["models"] and after["skipped_types"] == before["skipped_types"]
    assert {"InstantMessage", "Call", "Contact"} <= set(before["models"])
