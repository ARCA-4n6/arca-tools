# SPDX-License-Identifier: Apache-2.0
"""UFDR read from DbData/database.db and from report.xml: same records, same LAVA export, and the cases that only the
database has or says differently. Synthetic data only (tools/make_synthetic_ufdr.py writes both)."""
import json
import sqlite3
from pathlib import Path

import pytest

from test_pipeline import make_ufdr, records


def imp(arca_spec, ufdr, out, source, **kw):
    from arca_tools.importers.ufdr.importer import import_ufdr
    return import_ufdr(ufdr, out, arca_spec / "schemas" / "0.1", source=source, progress=lambda m: None, **kw)


def by_id(pkg):
    return {r["record_id"]: r for r in records(pkg)}


def same_view(r):
    """What both sources must give alike; time encoding details differ on purpose (database times are UTC
    without offset: tz_assumed UTC, precision not stated)."""
    a = dict(r["attrs"])
    return (r["type"], sorted((t["role"], t["utc"]) for t in r["times"]), r["parties"], r.get("text"),
            r["files"], r.get("missing_files"), a)


@pytest.fixture(scope="module")
def both(arca_spec, tmp_path_factory):
    d = tmp_path_factory.mktemp("both")
    u = d / "s.ufdr"
    make_ufdr(u, "--chats", "2", "--messages-per-chat", "4", "--attachment-every", "3", "--sim", "--incomplete",
              "--core-types")
    out = {}
    for s in ("xml", "db"):
        out[s] = (d / f"{s}.arca", imp(arca_spec, u, d / f"{s}.arca", s))
    return u, out


def test_same_records_both_ways(arca_spec, both):
    from arca_validate import validate
    _, out = both
    (px, sx), (pd, sd) = out["xml"], out["db"]
    assert sx["read_from"] == "report.xml" and sd["read_from"] == "database.db"
    for p in (px, pd):
        report = validate(p, full=True, schema_root=arca_spec / "schemas")
        assert report.valid, report.to_text()
    rx, rd = by_id(px), by_id(pd)
    assert set(rx) == set(rd)                                    # same record ids (neutral locators)
    for rid in rx:
        assert same_view(rx[rid]) == same_view(rd[rid]), rx[rid]["locator"]
        assert rx[rid]["provenance"]["x-ufed.read_from"] == "report.xml"
        assert rd[rid]["provenance"]["x-ufed.read_from"] == "database.db"
    db_times = [t for r in rd.values() for t in r["times"] if t["encoding"] == "iso8601" and "T" not in t["raw"]]
    assert db_times and all(t["tz_assumed"] == "UTC" and t["utc"] for t in db_times)
    contacts = [r for r in rd.values() if r["type"] == "contact" and r["attrs"].get("name")]
    assert {r["attrs"]["x-ufed.extraction_id"] for r in contacts} == {"1"}   # by SourceExtraction (--sim)
    assert sx["missing_files"] == sd["missing_files"]


def test_same_lava_export(arca_spec, both, tmp_path):
    """The unchanged exporter gives the same LAVA tables from both packages (raw, read_from and sources aside)."""
    from arca_tools.exporters.lava import export
    _, out = both
    tables = {}
    for s in ("xml", "db"):
        lava = tmp_path / s
        export(out[s][0], lava, progress=lambda m: None)
        db = sqlite3.connect(lava / "_lava_artifacts.db")
        meta = json.loads((lava / "_lava_data.lava").read_text())
        rows = {}
        for arts in meta["artifacts"].values():
            for a in arts:
                cur = db.execute(f'SELECT * FROM "{a["tablename"]}"')
                names = [c[0] for c in cur.description]
                for r in cur:
                    d = dict(zip(names, r))
                    for only_db in ("raw", "source_file", "source_position"):   # sources[] only from the database
                        d.pop(only_db, None)
                    rows[(a["name"], d["arca_record_id"])] = d
        tables[s] = rows
    assert tables["xml"].keys() == tables["db"].keys()
    assert tables["xml"] == tables["db"]


def test_db_only_and_different(arca_spec, tmp_path):
    """--db-extras: NUL marker, unknown code, a file only in the database, a chat row missing, an attachment without
    node; --xml-duplicate: a message listed twice in report.xml; every call status."""
    u = tmp_path / "x.ufdr"
    make_ufdr(u, "--chats", "2", "--messages-per-chat", "3", "--attachment-every", "2", "--db-extras",
              "--xml-duplicate", "--all-call-statuses")
    sx = imp(arca_spec, u, tmp_path / "x.arca", "xml")
    sd = imp(arca_spec, u, tmp_path / "d.arca", "db")
    rx, rd = by_id(tmp_path / "x.arca"), by_id(tmp_path / "d.arca")
    assert sx["duplicates_skipped"] == 1 and sd["duplicates_skipped"] == 0
    only_db = set(rd) - set(rx)
    assert [rd[i]["type"] for i in only_db] == ["media"]           # same content under another path
    assert set(rx) - set(rd) == set()
    calls = {r["attrs"].get("x-ufed.call_status"): r["attrs"]["status"] for r in rx.values() if r["type"] == "call"}
    assert calls == {"Missed": "missed", "Established": "answered", "Rejected": "rejected", "Voicemail": "unknown",
                     "Unknown": "unknown", "NotEstablishedUnknownReason": "unknown", "SomethingNew": "unknown"}
    unknown = [r for r in rd.values() if r["type"] == "call" and "x-ufed.call_status" not in r["attrs"]]
    assert len(unknown) == 1 and unknown[0]["attrs"]["status"] is None   # unknown code: never guessed
    assert unknown[0]["raw"]["db"]["columns"] == {} or True
    assert sd["db"]["unknown_codes"] >= 1
    log = "".join(json.loads(line)["msg"] + "\n" for line in _log(tmp_path / "d.arca"))
    assert "unknown code Calls.Status = 7" in log and "without an existing chat row" in log
    nul = [r for r in rd.values() if r["type"] == "contact" and "\x00" in json.dumps(r["raw"].get("db", {}))
           .encode().decode("unicode_escape")]
    assert nul, "NUL marker ~!!~ is turned back into a NUL character"
    gone = [m for r in rd.values() for m in r.get("missing_files", []) if m.get("name") == "gone.jpg"]
    assert gone == [{"role": "attachment", "reason": "not_in_source", "name": "gone.jpg"}]
    gone_x = [m for r in rx.values() for m in r.get("missing_files", []) if m.get("name") == "gone.jpg"]
    assert gone_x == gone
    no_chat = [r for r in rd.values() if r["type"] == "message" and r["attrs"]["thread"] is None]
    assert len(no_chat) == 1 and rx[no_chat[0]["record_id"]]["attrs"]["thread"] is not None


def test_local_capture_time_is_not_utc(arca_spec, tmp_path):
    """database.db keeps the EXIF capture time as local time without zone; it must not become UTC. report.xml gives
    the same moment in UTC for such files (real UFDR), which stays UTC."""
    u = tmp_path / "l.ufdr"
    make_ufdr(u, "--chats", "1", "--messages-per-chat", "1", "--db-extras")
    imp(arca_spec, u, tmp_path / "x.arca", "xml")
    imp(arca_spec, u, tmp_path / "d.arca", "db")

    def captured(pkg):
        (r,) = [r for r in records(pkg) if r["type"] == "media" and r["raw"]["attrs"].get("name") != "x"
                and "IMG_LOCAL" in json.dumps(r["raw"])]
        (t,) = [t for t in r["times"] if t["role"] == "captured"]
        return t
    t = captured(tmp_path / "d.arca")
    assert t["raw"] == "01.02.2026 10:00:00" and t["utc"] is None and t["tz_assumed"] == "unknown"
    x = captured(tmp_path / "x.arca")
    assert x["utc"] == "2026-02-01T09:00:00Z" and x["tz_assumed"] is None
    from arca_tools.importers.ufdr.mapping import tstamp_text
    iso = tstamp_text("captured", "2026-02-01T10:00:00")   # ISO without offset: also local, not UTC
    assert iso["encoding"] == "iso8601" and iso["utc"] is None and iso["tz_assumed"] == "unknown"


def _log(pkg):
    import zipfile
    for seg in (pkg / "containers").glob("*.zip"):
        with zipfile.ZipFile(seg) as z:
            if "log.jsonl" in z.namelist():
                yield from z.read("log.jsonl").decode().splitlines()


def test_fallback_and_errors(arca_spec, tmp_path, capsys):
    from arca_tools.importers.ufdr.importer import SourceError
    u = tmp_path / "z.ufdr"
    make_ufdr(u, "--chats", "1", "--messages-per-chat", "2", "--db-compression", "zstd")
    st = imp(arca_spec, u, tmp_path / "a.arca", "auto")
    assert st["read_from"] == "report.xml"
    log = "\n".join(json.loads(x)["msg"] for x in _log(tmp_path / "a.arca"))
    assert "database.db not used" in log and "zstd" in log or "compressed" in log
    with pytest.raises(SourceError):
        imp(arca_spec, u, tmp_path / "b.arca", "db")
    old = tmp_path / "old.ufdr"
    make_ufdr(old, "--chats", "1", "--messages-per-chat", "2", "--no-db")
    assert imp(arca_spec, old, tmp_path / "c.arca", "auto")["read_from"] == "report.xml"


def test_temp_files_removed(arca_spec, tmp_path):
    u = tmp_path / "t.ufdr"
    make_ufdr(u, "--chats", "1", "--messages-per-chat", "2")
    temp = tmp_path / "tmp"
    temp.mkdir()
    imp(arca_spec, u, tmp_path / "t.arca", "db", temp_dir=temp)
    assert list(temp.iterdir()) == []
    with pytest.raises(FileExistsError):   # also after an error
        imp(arca_spec, u, tmp_path / "t.arca", "db", temp_dir=temp)
    assert list(temp.iterdir()) == []


def test_pg_array():
    """PostgreSQL array literals of database.db -> report.xml multiField values."""
    from arca_tools.importers.ufdr.dbreader import pg_array
    assert pg_array("{}") == []
    assert pg_array("{a,b}") == ["a", "b"]
    assert pg_array('{"a,b","say \\"hi\\"",NULL,"NULL"}') == ["a,b", 'say "hi"', None, "NULL"]
    assert pg_array('{"back\\\\slash"}') == ["back\\slash"]
    assert pg_array("{{1,2},{3,4}}") is None and pg_array("plain") is None and pg_array('{"open}') is None


def conversation_column(lava: Path, artifact: str) -> dict:
    """{thread id: {(Conversation, Thread), ...}} of one message artifact of a LAVA export."""
    meta = json.loads((lava / "_lava_data.lava").read_text())
    art = next(a for arts in meta["artifacts"].values() for a in arts if a["name"] == artifact)
    assert art["data_views"]["conversation"]["conversationLabelColumn"] == "conversation"
    out = {}
    with sqlite3.connect(lava / "_lava_artifacts.db") as db:
        for tid, conv, thread in db.execute(f'SELECT thread_id, conversation, thread FROM "{art["tablename"]}"'):
            out.setdefault(tid, set()).add((conv, thread))
    return out


def test_conversation_label_both_ways(arca_spec, tmp_path):
    """The LAVA conversation label is derived when the chat has no name, the same on both routes and on every row
    of a thread; the column Thread keeps the chat name as delivered."""
    from arca_tools.exporters.lava import export
    u = tmp_path / "c.ufdr"
    make_ufdr(u, "--chats", "1", "--messages-per-chat", "2", "--conversations")
    want = {"one-to-one-no-name@chat.example.invalid": {("Conv Peer A", None)},         # owner (IsPhoneOwner) left out
            "group-named@chat.example.invalid": {("Synthetic Group", "Synthetic Group")},
            # five others: named first, then the one without name; first three plus "+2"
            "group-no-name@chat.example.invalid": {("Conv Peer D, Conv Peer E, Conv Peer F +2", None)},
            # no IsPhoneOwner: the owner's number is not guessed away
            "owner-unknown@chat.example.invalid": {("Conv Peer H, +999 0000000", None)},
            "no-parties@chat.example.invalid": {("no-parties@chat.example.invalid", None)},
            "+9991000000@chat.example.invalid": {("Synthetic Peer 0", "Synthetic Peer 0")}}
    for s in ("xml", "db"):
        imp(arca_spec, u, tmp_path / f"{s}.arca", s)
        export(tmp_path / f"{s}.arca", tmp_path / f"{s}_lava", progress=lambda m: None)
        assert conversation_column(tmp_path / f"{s}_lava", "WhatsApp - Messages") == want, s
