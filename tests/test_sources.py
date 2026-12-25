# SPDX-License-Identifier: Apache-2.0
"""sources[]: where in the evidence a record was read from, only as the tool states it (arca-spec 6.5)."""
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
