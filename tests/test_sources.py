# SPDX-License-Identifier: Apache-2.0
"""sources[]: where in the evidence a record was read from, only as the tool states it (arca-spec 6.5)."""
import json
import sqlite3
import zipfile
from xml.etree import ElementTree

import pytest

from test_axiom import by_hit, make_axiom
from test_lava import by_artifact, make_lava
from test_pipeline import make_ufdr, records

DB, P = "data/chat.db", {"path": "data/chat.db"}


@pytest.mark.parametrize("value, entry", [
    ("Table: message(_id: 7)", {**P, "tables": ["message"], "row": "_id: 7"}),
    ("Table: message(rowid: 7", {**P, "tables": ["message"], "row": "rowid: 7"}),
    ("Table:  message(_id:  7)", {**P, "tables": ["message"], "row": "_id: 7"}),
    ("Table: message(_id: 7) File Offset: 4096", {**P, "tables": ["message"], "row": "_id: 7", "offset": 4096}),
    ("Table: message(_id: 7) > extra > json > a.b", {**P, "position": "Table: message(_id: 7) > extra > json > a.b"}),
    ("File Offset 4096", {**P, "offset": 4096}),
    ("Picture Offset: 12", {**P, "position": "Picture Offset: 12"}),
    ("/map/string[@name='owner']", {**P, "position": "/map/string[@name='owner']"}),
    ("json[3] > name", {**P, "position": "json[3] > name"}),
    ("n/a", P),
    (None, P),
])
def test_axiom_location_forms(value, entry):
    from arca_tools.importers.axiom.mapping import source_of
    assert source_of({"source_path": DB, "location_value": value}) == entry


def test_axiom(arca_spec, tmp_path):
    from arca_tools.importers.axiom.importer import import_axiom
    make_axiom(tmp_path / "case", "--portable")
    import_axiom(tmp_path / "case", tmp_path / "p.arca", arca_spec / "schemas" / "0.1", validate=True,
                 progress=lambda m: None)
    recs = by_hit(tmp_path / "p.arca")
    assert recs[10]["sources"] == [{"path": "phone-a.zip\\data\\mmssms.db", "tables": ["sms"], "row": "_id: 1"}]
    assert recs[12]["sources"] == [{"path": "phone-a.zip\\DCIM\\IMG_0001.jpg"}]
    assert "sources" not in recs[30]                                 # a hit without location


@pytest.mark.parametrize("row, source_path, expected", [
    ({}, "data/a.db\ndata/b.db", [{"path": "data/a.db"}, {"path": "data/b.db"}]),
    ({"source_file": "data/a.db"}, "data/a.db\ndata/b.db", [{"path": "data/a.db"}]),
    ({"source_file": ""}, "data/a.db", [{"path": "data/a.db"}]),
    ({"source_files": "data/a.db"}, None, [{"path": "data/a.db"}]),
    ({"source_files": "data/a.db; data/b.db"}, None, [{"position": "data/a.db; data/b.db"}]),
    ({}, None, []),
])
def test_lava_row_before_artifact(row, source_path, expected):
    from arca_tools.importers.lava.mapping import Artifact, Mapper
    a = Artifact("c", {"tablename": "t", "source_path": source_path})
    assert [e for e in Mapper.sources(a, [row]) if e] == expected


def test_lava(arca_spec, tmp_path):
    from arca_tools.importers.lava.importer import import_lava
    import_lava(make_lava(tmp_path / "lava"), tmp_path / "p.arca", arca_spec / "schemas" / "0.1", validate=True,
                progress=lambda m: None)
    recs = by_artifact(records(tmp_path / "p.arca"), "MMS Messages")
    assert recs and all(r["sources"] == [{"path": "synthetic"}] for r in recs)   # merged rows: one entry


@pytest.fixture(scope="module")
def ufdr(tmp_path_factory):
    u = tmp_path_factory.mktemp("sources") / "s.ufdr"
    make_ufdr(u, "--chats", "1", "--messages-per-chat", "2", "--attachment-every", "1")
    return u


def imported(arca_spec, ufdr, out, source):
    from arca_tools.importers.ufdr.importer import import_ufdr
    import_ufdr(ufdr, out, arca_spec / "schemas" / "0.1", source=source, validate=True, progress=lambda m: None)
    return records(out)


def test_ufdr_database(arca_spec, ufdr, tmp_path):
    recs = imported(arca_spec, ufdr, tmp_path / "p.arca", "db")
    base = "/data/data/com.example"
    message = next(r for r in recs if r["type"] == "message")
    assert message["sources"] == [
        {"path": f"{base}/databases/chat.db", "tables": ["message", "chat"], "offset": 40960},
        {"path": f"{base}/shared_prefs/prefs.xml", "offset": 0}]
    call = next(r for r in recs if r["type"] == "call")
    assert call["sources"] == [{"path": f"{base}/databases/calllog.db", "tables": ["calls"]}]
    assert call["raw"]["source_info"][0]["Offset"] == "-1"           # not stated, the original value is kept
    media = next(r for r in recs if r["type"] == "media")
    assert media["sources"] == [{"path": media["raw"]["attrs"]["path"]}]
    assert "sources" not in next(r for r in recs if r["type"] == "contact")


def test_ufdr_report_xml_has_only_file_paths(arca_spec, ufdr, tmp_path):
    recs = imported(arca_spec, ufdr, tmp_path / "p.arca", "xml")
    assert {r["type"] for r in recs if "sources" in r} == {"media"}


def test_ufdr_node_without_path():
    from arca_tools.importers.ufdr.mapping import model_sources
    assert model_sources({"source_info": [{"NodeId": "n", "NodePath": "/cache/f_01", "Offset": "12"},
                                          {"TableNames": "{a,b}"}, {"Offset": "-1"}]}) == \
        [{"path": "/cache/f_01", "offset": 12}, {"tables": ["a", "b"]}, None]


# exporters: from the common field only -----------------------------------------------------------------------------
SOURCES = [{"path": "phone\\data\\chat.db", "tables": ["message"], "row": "_id: 7"},
           {"path": "phone\\data\\chat.db", "tables": ["jid"], "row": "_id: 2"},
           {"path": "phone\\data\\chat.db.bak", "tables": ["message"], "offset": 4096},
           {"path": "phone\\data\\owner.xml", "position": "/map/string[@name='owner']"},
           {"offset": 12}]


def with_fixed_sources(monkeypatch, sources):
    """Every record that is not media gets these sources."""
    from arca_tools.exporters.lava import ArcaPackage
    original = ArcaPackage.records
    monkeypatch.setattr(ArcaPackage, "records", lambda self: (
        r if r["type"] == "media" else {**r, "sources": sources} for r in original(self)))


def lava_rows(folder):
    db = sqlite3.connect(folder / "_lava_artifacts.db")
    db.row_factory = sqlite3.Row
    try:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'") if r[0][0] != "_"]
        return [dict(r) for t in tables for r in db.execute(f'SELECT * FROM "{t}"')]
    finally:
        db.close()


def model_infos(ufdr):
    """model id -> attributes of its nodeInfo elements; checks that the ids name models of the report."""
    with zipfile.ZipFile(ufdr) as z:
        text = z.read("report.xml").decode()
    assert "><nodeInfo" not in text and "><extraInfo" not in text   # Cellebrite Reader needs line breaks between tags
    root = ElementTree.fromstring(text)
    ns = "{http://pa.cellebrite.com/report/2.0}"
    ids = [e.get("id") for e in root.iter(f"{ns}extraInfo") if e.get("type") == "model"]
    assert len(ids) == len(set(ids)) and set(ids) <= {m.get("id") for m in root.iter(f"{ns}model")}
    return {e.get("id"): [dict(n.attrib) for n in e.iter(f"{ns}nodeInfo")]
            for e in root.iter(f"{ns}extraInfo") if e.get("type") == "model"}


@pytest.fixture(scope="module")
def axiom_package(arca_spec, tmp_path_factory):
    from arca_tools.importers.axiom.importer import import_axiom
    d = tmp_path_factory.mktemp("axiom_sources")
    make_axiom(d / "case", "--portable")
    import_axiom(d / "case", d / "p.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    return d / "p.arca"


def test_lava_export(arca_spec, axiom_package, tmp_path, monkeypatch):
    from arca_tools.exporters.lava import export
    from arca_tools.importers.lava.importer import import_lava
    export(axiom_package, tmp_path / "plain", progress=lambda m: None)
    row = next(r for r in lava_rows(tmp_path / "plain") if r["source_locator"] == "Case.mfdb;hit=10")
    assert row["source_file"] == "phone-a.zip\\data\\mmssms.db"
    assert row["source_position"] == "phone-a.zip\\data\\mmssms.db: table sms; row _id: 1"
    row = next(r for r in lava_rows(tmp_path / "plain") if r["source_locator"] == "Case.mfdb;hit=30")
    assert row["source_file"] is None and row["source_position"] is None

    with_fixed_sources(monkeypatch, SOURCES)
    export(axiom_package, tmp_path / "all", progress=lambda m: None)
    row = next(r for r in lava_rows(tmp_path / "all") if r["source_locator"] == "Case.mfdb;hit=10")
    paths = ["phone\\data\\chat.db", "phone\\data\\chat.db.bak", "phone\\data\\owner.xml"]
    assert row["source_file"].split("\n") == paths
    assert row["source_position"].split("\n") == [
        f"{paths[0]}: table message; row _id: 7", f"{paths[0]}: table jid; row _id: 2",
        f"{paths[1]}: table message; offset 4096", f"{paths[2]}: position /map/string[@name='owner']", "offset 12"]
    monkeypatch.undo()
    import_lava(tmp_path / "all", tmp_path / "back.arca", arca_spec / "schemas" / "0.1", validate=True,
                progress=lambda m: None)
    back = next(r for r in records(tmp_path / "back.arca") if r["type"] == "message")
    assert back["sources"] == [{"path": p} for p in paths]


def test_ufdr_export_mapped(axiom_package, tmp_path, monkeypatch):
    from arca_tools.exporters.ufdr import export
    with_fixed_sources(monkeypatch, SOURCES)
    stats = export(axiom_package, tmp_path / "out")
    lines = [json.loads(x) for x in (tmp_path / "out" / "arca-export-ufdr-map.jsonl").read_text("utf-8").splitlines()]
    call = next(x for x in lines if x["model_type"] == "Call")
    nodes = model_infos(stats["ufdr"])[call["model_id"]]
    assert [(n["name"], n["path"], n["tableName"], n["offset"]) for n in nodes] == [
        ("chat.db", "phone/data/chat.db", "message,jid", ""),
        ("chat.db.bak", "phone/data/chat.db.bak", "message", "4096"),
        ("owner.xml", "phone/data/owner.xml", "", "")]
    assert len({n["id"] for n in nodes}) == 3
    assert {"sources.row", "sources.position", "sources without path"} <= set(call["not_in_ufdr"])
    assert not any("sources" in x.get("not_in_ufdr", ()) for x in lines if x["model_type"] == "tagged file")


def test_ufdr_export_raw(arca_spec, ufdr, tmp_path):
    from arca_tools.exporters.ufdr import export
    recs = imported(arca_spec, ufdr, tmp_path / "p.arca", "db")
    infos = model_infos(export(tmp_path / "p.arca", tmp_path / "out")["ufdr"])
    want = {r["attrs"]["x-ufed.model_id"]: [(s["path"], ",".join(s.get("tables", [])), str(s.get("offset", "")))
                                            for s in r["sources"]]
            for r in recs if "sources" in r and r["type"] != "media"}
    assert want and {k: [(n["path"], n["tableName"], n["offset"]) for n in v] for k, v in infos.items()} == want


def test_ufdr_source_that_is_a_tagged_file(axiom_package, tmp_path, monkeypatch):
    from arca_tools.exporters.ufdr import export
    with_fixed_sources(monkeypatch, [{"path": "phone-a.zip\\DCIM\\IMG_0001.jpg"}])
    stats = export(axiom_package, tmp_path / "out")
    with zipfile.ZipFile(stats["ufdr"]) as z:
        root = ElementTree.fromstring(z.read("report.xml"))
    files = {e.get("id") for e in root.iter() if e.tag.endswith("}file") and e.get("path", "").endswith("IMG_0001.jpg")}
    call_nodes = [n for nodes in model_infos(stats["ufdr"]).values() for n in nodes]
    assert files & {n["id"] for n in call_nodes}


MSG_DB, PREFS, PICTURE = ("phone-a.zip\\data\\mmssms.db", "phone-a.zip\\data\\shared_prefs\\settings.xml",
                          "phone-a.zip\\DCIM\\IMG_0001.jpg")
COPY = "phone-a.zip\\Download\\copy.jpg"
SENT, NOT_COPIED = "phone-a.zip\\media\\Sent\\sent.txt", "phone-a.zip\\media\\Sent\\gone.png"


@pytest.fixture(scope="module", params=[True, False], ids=["stated", "not stated"])
def media_package(request, arca_spec, tmp_path_factory):
    """Message 10 has a settings file as a further source (location "n/a", listed first), the pictures 12
    and 13 at two places have the same content as its attachment. stated: AXIOM ties the attachments
    of messages 10 and 11 to their own files."""
    from arca_tools.importers.axiom.importer import import_axiom
    d = tmp_path_factory.mktemp("media_source")
    make_axiom(d / "case")
    db = sqlite3.connect(d / "case" / "Case.mfdb")
    for sid, path in ((4, PREFS), (5, COPY)):
        db.execute("INSERT INTO source VALUES (?, 1, 1, 'File', ?, ?)", (sid, path, path))
        db.execute("INSERT INTO source_path VALUES (?, ?)", (sid, path))
    db.execute("INSERT INTO hit_location VALUES (9000, 10, 4, 'n/a', -1, 0, NULL)")
    if request.param:
        for hit, sid, path in ((10, 6, SENT), (11, 7, NOT_COPIED)):
            db.execute("INSERT INTO source VALUES (?, 1, 1, 'File', ?, ?)", (sid, path, path))
            db.execute("INSERT INTO source_path VALUES (?, ?)", (sid, path))
            db.execute("INSERT INTO hit_location VALUES (?, ?, ?, 'n/a', 5, 0, NULL)", (9000 + sid, hit, sid))
            db.execute("INSERT INTO hit_fragment_location SELECT hit_fragment_id, ? FROM hit_fragment_string s JOIN "
                       "fragment_definition d USING (fragment_definition_id) WHERE hit_id = ? AND d.data_type = "
                       "'Attachment'", (9000 + sid, hit))
    db.execute("UPDATE hit_location SET source_id = 5 WHERE hit_id = 13")
    image = {hit: fid for hit, fid in db.execute(
        "SELECT hit_id, min(hit_fragment_id) FROM hit_fragment_string WHERE hit_id IN (12, 13) GROUP BY hit_id")}
    db.commit()
    db.close()
    att = sqlite3.connect(next((d / "case").glob("*.attachments")))
    content = b"first part|second part|third part"
    for fid in image.values():
        att.execute("UPDATE segment SET content = ? WHERE segment_id = (SELECT segment_id FROM segment_map "
                    "WHERE hit_fragment_id = ?)", (content, fid))
        att.execute("UPDATE segment_map SET size = ? WHERE hit_fragment_id = ?", (len(content), fid))
    att.commit()
    att.close()
    import_axiom(d / "case", d / "p.arca", arca_spec / "schemas" / "0.1", validate=True, progress=lambda m: None)
    return d / "p.arca", request.param


def file_lines(pkg):
    lines = []
    for seg in sorted((pkg / "containers").glob("*.zip")):
        with zipfile.ZipFile(seg) as z:
            lines += [json.loads(x) for x in z.read("files.jsonl").decode().splitlines()]
    return lines


def test_axiom_media_has_its_own_source(media_package):
    media_package, stated = media_package
    recs = by_hit(media_package)
    assert [s["path"] for s in recs[10]["sources"]] == [PREFS, MSG_DB]   # not the picture's file
    assert [s["path"] for s in recs[11]["sources"]] == [MSG_DB]
    assert recs[11]["missing_files"][0].get("original_path") == (NOT_COPIED if stated else None)
    own = {(x["x-axiom.hit_id"], x["x-axiom.field"]): x for x in file_lines(media_package)}
    attachment = own[(10, "_attachmentData")]
    assert (attachment["original_path"], attachment["name"]) == (
        (SENT, "sent.txt") if stated else (None, "hit-10-attachmentdata.txt"))
    assert recs[10]["files"][0].get("original_path") == attachment["original_path"]
    assert [f.get("original_path") for f in recs[12]["files"]] == [PICTURE, None]     # the picture and its thumbnail
    assert own[(12, "Image")]["original_path"] == PICTURE and own[(13, "Image")]["original_path"] == COPY
    assert own[(12, "_thumbnail")]["original_path"] is None


def test_ufdr_media_has_its_own_source(media_package, tmp_path):
    media_package, stated = media_package
    from arca_tools.exporters.ufdr import export
    stats = export(media_package, tmp_path / "out")
    with zipfile.ZipFile(stats["ufdr"]) as z:
        root = ElementTree.fromstring(z.read("report.xml"))
    paths = {e.get("id"): e.get("path") for e in root.iter() if e.tag.endswith("}file")}
    assert ("phone-a.zip/media/Sent/sent.txt" in paths.values()) == stated
    assert not [p for p in paths.values() if p.endswith(("settings.xml", "mmssms.db"))]
    media = {x["locator"]: paths[x["model_id"]] for x in map(json.loads, (
        tmp_path / "out" / "arca-export-ufdr-map.jsonl").read_text("utf-8").splitlines())
        if x["model_type"] == "tagged file"}
    assert media["Case.mfdb;hit=12"].endswith("IMG_0001.jpg") and media["Case.mfdb;hit=13"].endswith("copy.jpg")


def test_lava_media_has_its_own_source(media_package, tmp_path):
    media_package, stated = media_package
    from arca_tools.exporters.lava import export
    export(media_package, tmp_path / "out", progress=lambda m: None)
    db = sqlite3.connect(next((tmp_path / "out").rglob("_lava_artifacts.db")))
    paths = [p or "" for p, in db.execute("SELECT source_path FROM _lava_media_items")]
    db.close()
    assert sorted(p for p in paths if p) == sorted([PICTURE, COPY] + [SENT] * stated)   # one content, several places
    assert not [p for p in paths if p.endswith(("settings.xml", "mmssms.db"))]
    source = {r["source_locator"]: r["source_file"] for r in lava_rows(tmp_path / "out")}
    assert (source["Case.mfdb;hit=12"], source["Case.mfdb;hit=13"]) == (PICTURE, COPY)


@pytest.mark.parametrize("tool", ["ufdr db", "ufdr xml", "lava"])
def test_files_entry_has_the_path_of_the_file(arca_spec, ufdr, tmp_path, tool):
    from arca_tools.importers.lava.importer import import_lava
    if tool == "lava":
        import_lava(make_lava(tmp_path / "lava"), tmp_path / "p.arca", arca_spec / "schemas" / "0.1", validate=True,
                    progress=lambda m: None)
        recs = records(tmp_path / "p.arca")
    else:
        recs = imported(arca_spec, ufdr, tmp_path / "p.arca", tool.split()[1])
    known = {(x["sha256"], x["original_path"]) for x in file_lines(tmp_path / "p.arca")}
    refs = [(f["sha256"], f.get("original_path")) for r in recs for f in r["files"]]
    assert refs and any(path for _, path in refs) and set(refs) <= known
