# SPDX-License-Identifier: Apache-2.0
"""ARCA -> UFDR: a UFDR survives the round trip, other sources are mapped, and the file says that it is converted."""
import hashlib
import io
import json
import re
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest

from arca_tools.exporters.ufdr import MAP_NAME, export, main
from arca_tools.importers.ufdr.importer import import_ufdr
from arca_tools.writer import PackageWriter
from test_pipeline import make_ufdr, records

NS = "{http://pa.cellebrite.com/report/2.0}"


def comparable(rec: dict, content_only: bool = False) -> dict:
    """A record without what must differ: ids that depend on the input file, the renumbered extraction, the SHA-256 the
    exporter adds to every tagged file and the link to RelatedModels (they become models of their own). content_only:
    also without `raw`, the notation of the times and the fields only one of the two sources has (UFDR read from
    database.db, written as report.xml), e.g. sources[]."""
    drop = {"extractionId", "x-ufed.extraction_id", "SHA256", "related_model_ids"}
    if content_only:
        drop |= {"raw", "tz_assumed", "precision", "source_note", "x-ufed.embedded", "sources"}

    def strip(o, drop=drop):
        if isinstance(o, dict):   # a related file has no content in the package, so no path to it is written
            return {k: strip(v, drop | {"Local Path"} if k == "related_files" else drop)
                    for k, v in o.items() if k not in drop}
        if isinstance(o, str):    # characters XML cannot hold
            return re.sub("[\x00-\x08]", "\ufffd", o)
        return [strip(v, drop) for v in o] if isinstance(o, list) else o
    return strip({k: v for k, v in rec.items() if k not in ("record_id", "run_id", "provenance", "ts_utc")})


def write_package(path: Path, schemas: Path, recs: list, files=()) -> None:
    with PackageWriter(path, schemas, title="Synthetic", plugin={"name": "t", "version": "1"},
                       tool={"name": "SynthTool", "version": "1.0"}, host={"name": "t", "version": "1"},
                       inputs=[{"name": "in.db", "size": 1, "sha256": "0" * 64, "md5": None, "sha1": None}],
                       devices=[{"device_id": "dev-01", "label": "Synthetic phone", "evidence_ref": "SYNTH-EX-1"}]) as w:
        for name, data in files:
            sha = w.add_file(lambda d=data: io.BytesIO(d), len(data))
            w.add_file_name({"sha256": sha, "size": len(data), "name": name, "original_path": f"/data/{sha[:4]}/{name}"})
        for r in recs:
            w.add_record({"times": [], "parties": [], "text": None, "files": [], "attrs": {}, "raw": {}, **r})


def ts(role, utc):
    return {"role": role, "raw": utc or "?", "encoding": "iso8601", "utc": utc, "tz_assumed": None, "precision": "s",
            "source_note": None}


def report(ufdr: Path):
    with zipfile.ZipFile(ufdr) as z:
        assert z.testzip() is None
        return ElementTree.fromstring(z.read("report.xml"))


def fields(model) -> dict:
    return {f.get("name"): f.findtext(f"{NS}value") for f in model.findall(f"{NS}field")}


OPTIONS = ("--sim", "--sd", "--case", "--messages-per-chat", "6", "--attachment-every", "2", "--core-types",
           "--incomplete", "--all-call-statuses", "--file-meta")


@pytest.mark.parametrize("source", ["xml", "db"])
def test_round_trip(arca_spec, tmp_path, source):
    """UFDR -> ARCA -> UFDR -> ARCA gives the same records, whichever part of the UFDR they were read from."""
    from arca_validate import validate
    schemas = arca_spec / "schemas" / "0.1"
    src = tmp_path / "in.ufdr"
    make_ufdr(src, *OPTIONS, "--chat-links")
    import_ufdr(src, tmp_path / "a.arca", schemas, progress=lambda m: None, source=source)
    stats = export(tmp_path / "a.arca", tmp_path / "out")
    # database.db does not say in which message an embedded one belongs: left out and counted
    assert stats["skipped_types"] == ({} if source == "xml" else {"embedded message": 2}) and stats["extractions"] == 3
    lines = [json.loads(x) for x in (tmp_path / "out" / MAP_NAME).read_text(encoding="utf-8").splitlines()]
    assert {x["mapping"] for x in lines} == {"raw"}
    import_ufdr(Path(stats["ufdr"]), tmp_path / "b.arca", schemas, progress=lambda m: None)
    a, b = ({r["locator"]: comparable(r, source == "db") for r in records(tmp_path / p)
             if r["attrs"].get("x-ufed.model_type") != "DeviceInfoEntry"
             and (source == "xml" or not r["attrs"].get("x-ufed.embedded_only"))} for p in ("a.arca", "b.arca"))
    assert {r["type"] for r in a.values()} == {"message", "call", "contact", "location", "web_visit", "app_usage",
                                               "event", "media", "other"}
    assert a.keys() == b.keys()
    for locator in a:
        assert a[locator] == b[locator]
    with zipfile.ZipFile(src) as x, zipfile.ZipFile(stats["ufdr"]) as y:   # content under the same paths
        for name in (n for n in x.namelist() if n.startswith("files/")):
            assert x.read(name) == y.read(name)
    report_b = validate(tmp_path / "b.arca", full=True, schema_root=arca_spec / "schemas")
    assert report_b.valid, report_b.to_text()
    dev = json.loads((tmp_path / "b.arca" / "manifest.json").read_text())["runs"][0]["devices"][0]
    assert dev["evidence_ref"] == "SYNTH-EX-0001"


def shape(ufdr: Path) -> dict:
    """What a reader of report.xml relies on: per model id the type and the type and value of every field."""
    def ftype(f):   # numbers are text columns in the synthetic database.db
        return f.get("type").replace("Double", "String").replace("Int32", "String").replace("Int64", "String")
    return {m.get("id"): (m.get("type"), {(f.get("name"), ftype(f)): f.findtext(f"{NS}value")
                                          for f in m.findall(f"{NS}field") if f.find(f"{NS}value") is not None})
            for m in report(ufdr).iter(f"{NS}model")}


def test_models_from_database_look_like_report_xml(arca_spec, tmp_path):
    """Types and times of database.db become those of report.xml; nothing that only the database has is written."""
    src = tmp_path / "in.ufdr"
    make_ufdr(src, *OPTIONS)
    for source in ("xml", "db"):
        import_ufdr(src, tmp_path / f"{source}.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None,
                    source=source)
        export(tmp_path / f"{source}.arca", tmp_path / source)
    xml, db = shape(tmp_path / "xml" / "xml.ufdr"), shape(tmp_path / "db" / "db.ufdr")
    assert xml.keys() == db.keys()
    for mid in xml:
        db[mid][1].pop(("Domain", "String"), None)   # the synthetic report.xml leaves it out
        assert xml[mid] == db[mid]


def test_marked_as_converted_with_receipt(arca_spec, tmp_path):
    from arca_validate.schemas import SchemaSet
    src = tmp_path / "in.ufdr"
    make_ufdr(src)
    import_ufdr(src, tmp_path / "a.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    out = tmp_path / "out"
    stats = export(tmp_path / "a.arca", out, operator="analyst01")
    root = report(Path(stats["ufdr"]))
    assert "not an original UFDR" in root.get("name")
    with zipfile.ZipFile(stats["ufdr"]) as z:   # Cellebrite Reader shows nothing without line breaks between the tags
        assert not re.search(r"<(\w+)[^<>]*></(?!\1>)|/><|</\w+><|<(\w+)[^<>]*><\w", z.read("report.xml").decode())
    assert all(e.get("name").startswith("ARCA export") for e in root.iter(f"{NS}extractionInfo"))
    assert any("not an original Cellebrite" in (i.text or "") for i in root.iter(f"{NS}item"))
    receipt = json.loads((out / "arca-export-receipt.json").read_text())
    assert SchemaSet(arca_spec / "schemas" / "0.1").errors("export-receipt.schema.json", receipt) == []
    assert receipt["target"]["format"] == "ufdr" and receipt["exporter"]["name"] == "arca-to-ufdr"
    listed = {o["path"]: o["sha256"] for o in receipt["outputs"]}
    assert set(listed) == {"a.ufdr", MAP_NAME}
    assert listed["a.ufdr"] == hashlib.sha256((out / "a.ufdr").read_bytes()).hexdigest()
    again = export(tmp_path / "a.arca", tmp_path / "out2")   # same package, same bytes
    assert Path(again["ufdr"]).read_bytes() == Path(stats["ufdr"]).read_bytes()


def test_mapped_records(arca_spec, tmp_path):
    sha = hashlib.sha256(b"synthetic").hexdigest()
    me = {"kind": "phone", "value": "+999 0", "is_self": True}
    peer = {"kind": "phone", "value": "+999 1", "display_name": "Synthetic Peer", "is_self": None}
    when = ts("sent", "2026-03-01T08:00:00Z")
    recs = [
        {"type": "message", "locator": "m1", "times": [when], "parties": [dict(me, role="from"), dict(peer, role="to")],
         "text": "ctrl \x01 & <tag> ]]>", "files": [{"sha256": sha, "role": "attachment"}],
         "attrs": {"direction": "outgoing", "service": "whatsapp", "app_name": "WhatsApp",
                   "thread": {"id": "t1", "label": "L"}, "deleted": True}},
        {"type": "message", "locator": "m2", "times": [ts("message", None)], "parties": [dict(peer, role="from")],
         "attrs": {"direction": "incoming", "service": "whatsapp", "thread": {"id": "t1"}},
         "missing_files": [{"role": "attachment", "reason": "remote_only", "url": "https://example.invalid/x.jpg"}]},
        {"type": "message", "locator": "m3", "times": [when], "text": "no thread, no party",
         "attrs": {"direction": "outgoing", "service": "sms"}},
        {"type": "message", "locator": "m4", "times": [when], "text": "mail", "parties": [
            {"role": "cc", "kind": "email", "value": "cc@example.invalid"}],
         "attrs": {"direction": "unknown", "service": "email", "subject": "S"}},
        {"type": "call", "locator": "c1",
         "attrs": {"direction": "incoming", "duration_s": 90061.5, "status": "missed"}},
        {"type": "call", "locator": "c2",
         "times": [ts("end", "2026-03-01T09:00:00Z"), ts("x-synthtool.t", "2026-03-01T08:00:00Z")],
         "attrs": {"status": "answered"}},
        {"type": "contact", "locator": "k1", "attrs": {"name": "N"},
         "parties": [{"role": "contact", "kind": "email", "value": "n@example.invalid"}]},
        {"type": "location", "locator": "l1", "attrs": {"latitude": 50.5, "longitude": 8.25}},
        {"type": "web_visit", "locator": "w1", "times": [ts("visited", "2026-03-01T08:00:00Z")],
         "attrs": {"url": "https://example.invalid/", "title": "T"}},
        {"type": "app_usage", "locator": "u1", "times": [ts("start", "2026-03-01T08:00:00Z")],
         "attrs": {"app": "com.example", "activity": "foreground"}},
        {"type": "app_usage", "locator": "u2", "times": [ts("last_used", "2026-03-01T08:00:00Z")],
         "attrs": {"app": "com.example", "app_name": "Example", "activity": "summary", "launch_count": 0}},
        {"type": "event", "locator": "e1", "times": [ts("x-synthtool.posted", "2026-03-01T08:00:00Z")], "text": "body",
         "attrs": {"category": "notification", "app_name": "Messenger", "title": "T", "state_as_stored": "dismissed"}},
        {"type": "event", "locator": "e2", "times": [ts("start", "2026-03-01T08:00:00Z")],
         "attrs": {"category": "connectivity", "subject": "Wi-Fi", "value": "Net", "state_as_stored": "joined"}},
        {"type": "event", "locator": "e3", "times": [ts("occurred", "2026-03-01T08:00:00Z")],
         "attrs": {"category": "account", "subject": "login"}},
        {"type": "media", "locator": "p1", "times": [ts("captured", "2026-03-01T07:00:00Z")],
         "files": [{"sha256": sha, "role": "self"}],
         "attrs": {"media_kind": "image", "width": 640, "latitude": 50.5, "album": "A", "deleted": True}},
        {"type": "other", "locator": "o1", "raw": {"x": 1}},
    ]
    pkg = tmp_path / "p.arca"
    write_package(pkg, arca_spec / "schemas" / "0.1", recs, [("IMG.jpg", b"synthetic"), ("IMG.jpg", b"other content")])
    stats = export(pkg, tmp_path / "out")
    assert stats["skipped_types"] == {"other": 1, "event": 1}
    assert stats["times_without_utc"] == 1 and stats["characters_replaced"] == 1
    root = report(Path(stats["ufdr"]))
    top = {}
    for mt in root.iter(f"{NS}modelType"):
        top[mt.get("type")] = mt.findall(f"{NS}model")
    assert {k: len(v) for k, v in top.items()} == {
        "Chat": 1, "InstantMessage": 1, "Email": 1, "Call": 2, "Contact": 1, "Location": 1, "VisitedPage": 1,
        "AppsUsageLog": 1, "ApplicationUsage": 1, "Notification": 1, "DeviceConnectivity": 1}
    chat = top["Chat"][0]
    multi = {m.get("name"): m.findall(f"{NS}model") for m in chat.findall(f"{NS}multiModelField")}
    assert [fields(p)["Identifier"] for p in multi["Participants"]] == ["+999 0", "+999 1"]
    m1, m2 = multi["Messages"]
    assert fields(m1)["Body"] == "ctrl \ufffd & <tag> ]]>" and m1.get("deleted_state") == "Deleted"
    att = next(m for m in m1.iter(f"{NS}model") if m.get("type") == "Attachment")
    file_ids = {f.get("id"): f for f in root.iter(f"{NS}file")}
    assert len(file_ids) == 2 and att.get("file_id") in file_ids   # two files of one name, both kept
    assert "TimeStamp" not in fields(m2)                           # no UTC value: left out, not guessed
    missing = next(m for m in m2.iter(f"{NS}model") if m.get("type") == "Attachment")
    assert missing.get("file_id") is None and fields(missing)["URL"].endswith("x.jpg")
    owner = next(m for m in top["InstantMessage"][0].iter(f"{NS}model") if m.get("type") == "Party")
    assert fields(owner)["IsPhoneOwner"] == "True" and "Identifier" not in fields(owner)
    assert fields(top["Call"][0])["Duration"] == "1.01:01:01.500" and fields(top["Call"][0])["Status"] == "Missed"
    # no common start time: the time of the producer, never the end
    assert fields(top["Call"][1]) == {"Status": "Established", "TimeStamp": "2026-03-01T08:00:00.000+00:00"}
    assert fields(chat)["Source"] == fields(m1)["Source"] == "WhatsApp"
    assert fields(top["AppsUsageLog"][0])["Action"] == "BringToFocus"
    assert fields(top["ApplicationUsage"][0])["LaunchCount"] == "0"
    assert fields(top["Notification"][0]) == {"Source": "Messenger", "Subject": "T", "Body": "body",
                                              "TimeStamp": "2026-03-01T08:00:00.000+00:00"}
    assert fields(top["DeviceConnectivity"][0]) == {"ConnectivityMethod": "WiFi", "DeviceName": "Net",
                                                    "StartTime": "2026-03-01T08:00:00.000+00:00"}
    photo = file_ids[att.get("file_id")]
    items = {i.get("name"): i.text for i in photo.iter(f"{NS}item")}
    assert photo.get("deleted") == "Deleted" and items["Tags"] == "Image" and items["Width"] == "640"
    assert items["EXIFCaptureTime"] == "2026-03-01T07:00:00.000+00:00" and items["SHA256"] == sha
    lines = [json.loads(x) for x in (tmp_path / "out" / MAP_NAME).read_text().splitlines()]
    assert len(lines) == 14 and all(x["mapping"] == "mapped" and x["locator"] for x in lines)
    lost = {x["locator"]: x.get("not_in_ufdr") for x in lines}
    assert lost["p1"] == ["album"] and lost["e1"] == ["state_as_stored"] and lost["e2"] == ["state_as_stored"]
    assert lost["c2"] == ["time:end"]
    # and back: the importer reads direction and parties as they were
    import_ufdr(Path(stats["ufdr"]), tmp_path / "b.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    back = {r["text"]: r for r in records(tmp_path / "b.arca") if r["type"] == "message"}
    assert back["no thread, no party"]["attrs"]["direction"] == "outgoing"
    contact = next(r for r in records(tmp_path / "b.arca") if r["type"] == "contact")
    assert contact["parties"][0]["kind"] == "email"


def test_selection(arca_spec, tmp_path, capsys):
    """Only the messages of one app: no other record, no other file, and the UFDR says that it is partial."""
    src = tmp_path / "in.ufdr"
    make_ufdr(src, "--messages-per-chat", "6", "--attachment-every", "2")
    pkg = tmp_path / "a.arca"
    import_ufdr(src, pkg, arca_spec / "schemas" / "0.1", progress=lambda m: None)
    assert main([str(pkg), str(tmp_path / "out"), "--types", "message", "--app", "Signal"]) == 0
    root = report(tmp_path / "out" / "a.ufdr")
    assert [m.get("type") for mt in root.iter(f"{NS}modelType") for m in mt.findall(f"{NS}model")] == ["Chat"]
    messages = [m for m in root.iter(f"{NS}model") if m.get("type") == "InstantMessage"]
    assert len(messages) == 6 and {fields(m)["Source"] for m in messages} == {"Signal"}
    with zipfile.ZipFile(tmp_path / "out" / "a.ufdr") as z:
        assert len([n for n in z.namelist() if n.startswith("files/")]) == 3
    assert any(i.get("name") == "Partial export" for i in root.iter(f"{NS}item"))
    receipt = json.loads((tmp_path / "out" / "arca-export-receipt.json").read_text())
    criteria = receipt["selection"]["criteria"]
    left_out = len(records(pkg)) - 6
    assert criteria["types"] == ["message"] and criteria["files"] == "referenced"
    assert criteria["records_left_out"] == left_out
    assert main([str(pkg), str(tmp_path / "none"), "--app", "NoSuchApp"]) == 1
    assert "nothing found for 'NoSuchApp'" in capsys.readouterr().err


def break_model(raw):
    model = raw.get("model", raw)
    key = "fields" if "fields" in model else "items"
    model[key] = [model[key]]
    return raw


@pytest.mark.parametrize("damage", [lambda raw: {"new_structure": [1, 2]}, lambda raw: None, break_model,
                                    lambda raw: {**raw, "attrs": {"a b": "x"}} if "attrs" in raw else {}])
def test_unexpected_raw_is_mapped(arca_spec, tmp_path, monkeypatch, damage):
    """arca-spec section 8: a UFDR record whose `raw` is not what the exporter knows is written from its common fields."""
    from arca_tools.exporters import ufdr
    src = tmp_path / "in.ufdr"
    make_ufdr(src, *OPTIONS)
    import_ufdr(src, tmp_path / "a.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    before = export(tmp_path / "a.arca", tmp_path / "before")
    original = ufdr.ArcaPackage.records
    monkeypatch.setattr(ufdr.ArcaPackage, "records",
                        lambda self: ({**r, "raw": damage(r["raw"])} for r in original(self)))
    after = export(tmp_path / "a.arca", tmp_path / "after")
    assert set(after["skipped_types"]) == {"other"}
    # e-mail, call, ... keep type and number; only models without a core type (kept as other) are gone
    dropped = {k: n - after["models"].get(k, 0) for k, n in before["models"].items() if n != after["models"].get(k, 0)}
    assert sum(dropped.values()) + before["written_as_device_info"] == after["skipped_types"]["other"]
    report(Path(after["ufdr"]))


@pytest.mark.parametrize("source", ["xml", "db"])
def test_embedded_message_is_not_a_sent_message(arca_spec, tmp_path, source):
    """A quoted message has its own record in the package, but in the UFDR it stays inside the message quoting it."""
    src = tmp_path / "in.ufdr"
    make_ufdr(src, "--chat-links")
    import_ufdr(src, tmp_path / "a.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None, source=source)
    stats = export(tmp_path / "a.arca", tmp_path / "out")
    root = report(Path(stats["ufdr"]))
    bodies = {name: [fields(m).get("Body") for f in root.iter(f"{NS}multiModelField") if f.get("name") == name
                     for m in f.findall(f"{NS}model")] for name in ("Messages", "EmbeddedInstantMessage")}
    assert "parent with embedded" in bodies["Messages"]
    assert not any(b.startswith("embedded, ") for b in bodies["Messages"])
    top = [m for mt in root.iter(f"{NS}modelType") if mt.get("type") == "InstantMessage" for m in mt]
    assert top == []
    if source == "xml":
        assert bodies["EmbeddedInstantMessage"] == ["embedded, chat named", "embedded, chat not named"]
        assert stats["skipped_types"] == {} and stats["models"]["embedded message"] == 2
    else:   # database.db does not say where they belong: left out, but counted
        assert bodies["EmbeddedInstantMessage"] == [] and stats["skipped_types"] == {"embedded message": 2}


def test_file_metadata(arca_spec, tmp_path):
    """Repeated items and the section of an item; a related file is there, but not as a file with content."""
    src = tmp_path / "in.ufdr"
    make_ufdr(src, "--file-meta")
    import_ufdr(src, tmp_path / "a.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None, source="xml")
    root = report(Path(export(tmp_path / "a.arca", tmp_path / "out")["ufdr"]))
    photo = next(f for f in root.find(f"{NS}taggedFiles") if f.get("path").endswith("PXL_SYNTH.png"))
    items = {m.get("section"): [(i.get("name"), i.text) for i in m] for m in photo.findall(f"{NS}metadata")}
    assert [v for k, v in items["File"] if k == "MediaOriginReasoning"] == ["Reason A", "Reason B"]
    assert items["MetaData"] == [("CoreFileSystemFileSystemNodeFilePath", "/data/media/0/DCIM/Camera/PXL_SYNTH.png")]
    related = photo.find(f"{NS}RelatedNodes/{NS}file")
    names = {i.get("name") for i in related.iter(f"{NS}item")}
    assert related.get("path").endswith("original.png") and "MD5" in names and "Local Path" not in names


def test_times_without_utc_are_named_in_the_map(arca_spec, tmp_path):
    """A time without UTC cannot become a UFED timestamp; the map names it in not_in_ufdr of its record."""
    data = b"synthetic picture"
    sha = hashlib.sha256(data).hexdigest()
    local = {"role": "x-synthtool.local", "raw": "01.03.2026 08:00", "encoding": "x-synthtool.text", "utc": None,
             "tz_assumed": "unknown", "precision": None, "source_note": None}
    recs = [{"type": "call", "locator": "c1", "attrs": {"direction": "incoming"},
             "times": [ts("start", "2026-03-01T08:00:00Z"), ts("end", None), local]},
            {"type": "media", "locator": "p1", "attrs": {"media_kind": "image"},
             "times": [ts("captured", None)], "files": [{"sha256": sha, "role": "self"}]}]
    write_package(tmp_path / "a.arca", arca_spec / "schemas" / "0.1", recs, [("p.jpg", data)])
    stats = export(tmp_path / "a.arca", tmp_path / "out")
    lines = {x["locator"]: x for x in map(json.loads, (tmp_path / "out" / MAP_NAME).read_text().splitlines())}
    assert lines["c1"]["not_in_ufdr"] == ["time:end (no UTC)", "time:x-synthtool.local (no UTC)"]
    assert lines["p1"]["model_type"] == "tagged file" and lines["p1"]["not_in_ufdr"] == ["time:captured (no UTC)"]
    assert stats["times_without_utc"] == 3
    root = report(Path(stats["ufdr"]))
    assert len([f for f in root.iter(f"{NS}field") if f.get("name") == "TimeStamp"]) == 1   # only the time with UTC


def file_elements(xml: str) -> list[str]:
    return re.findall(r"<file .*?(?:</file>|(?=<file ))", xml, re.S)


def test_files_without_times_as_ufed_writes_them(arca_spec, tmp_path):
    """A <file> is written as in a real UFDR: <accessInfo /> without times (after <accessInfo></accessInfo> Cellebrite
    Reader dropped the following files), attributes fs, fsid, path, name, size, id first, items Local Path, SHA256,
    MD5, Tags with systemtype and CDATA. No time is invented; every picture keeps its own path and content."""
    pics = [(f"IMG-{i}.jpg", f"synthetic picture {i}".encode()) for i in range(4)]
    shas = [hashlib.sha256(d).hexdigest() for _, d in pics]
    recs = [{"type": "message", "locator": f"m{i}", "attrs": {"app_name": "SynthChat"}, "text": "see picture",
             "times": [ts("sent", "2026-03-01T08:00:00Z")], "files": [{"sha256": sha, "role": "attachment"}]}
            for i, sha in enumerate(shas)]
    write_package(tmp_path / "a.arca", arca_spec / "schemas" / "0.1", recs, pics)
    with zipfile.ZipFile(export(tmp_path / "a.arca", tmp_path / "out")["ufdr"]) as z:
        xml, members = z.read("report.xml").decode("utf-8"), set(z.namelist())
    assert "<accessInfo></accessInfo>" not in xml and "<timestamp" not in xml
    elements = file_elements(xml[xml.index("<taggedFiles>"):xml.index("</taggedFiles>")])
    assert len(elements) == len(pics)
    for el in elements:
        assert "<accessInfo />" in el
        assert re.match(r'<file fs="[^"]*" fsid="[^"]*" path="[^"]*" name="[^"]*" size="\d+" id="[^"]*"', el)
        items = re.findall(r'<item name="([^"]*)" systemtype="System\.String"><!\[CDATA\[([^\]]*)\]\]></item>', el)
        assert [n for n, _ in items] == ["Local Path", "SHA256", "MD5", "Tags"]
        assert dict(items)["Local Path"].replace("\\", "/") in members
    root = ElementTree.fromstring(xml)
    files = {f.get("id"): f for f in root.iter(f"{NS}file")}
    assert {f.get("path") for f in files.values()} == {f"/data/{sha[:4]}/{n}" for (n, _), sha in zip(pics, shas)}
    assert {f.get("name") for f in files.values()} == {n for n, _ in pics}
    linked = [m.get("file_id") for m in root.iter(f"{NS}model") if m.get("type") == "Attachment"]
    assert sorted(linked) == sorted(files)


def test_absent_files_as_ufed_writes_them(arca_spec, tmp_path):
    """The entry of a file whose content the package does not have gets <accessInfo /> and no invented time."""
    src = tmp_path / "in.ufdr"
    make_ufdr(src, *OPTIONS)
    import_ufdr(src, tmp_path / "a.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    with zipfile.ZipFile(export(tmp_path / "a.arca", tmp_path / "out")["ufdr"]) as z:
        xml = z.read("report.xml").decode("utf-8")
    assert "<accessInfo></accessInfo>" not in xml
    absent = [el for el in file_elements(xml) if 'name="Local Path"' not in el and 'fs="ARCA"' in el]
    assert absent and all("<accessInfo />" in el and "<timestamp" not in el for el in absent)


def test_paths_with_backslashes_become_folders(arca_spec, tmp_path):
    """AXIOM writes "image\\folder\\file". The UFDR needs "/", else all folders are one long file name."""
    sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))
    from make_synthetic_axiom import build

    from arca_tools.exporters.ufdr import base_name, device_path
    from arca_tools.importers.axiom.importer import import_axiom
    build(tmp_path / "case")
    import_axiom(tmp_path / "case", tmp_path / "a.arca", arca_spec / "schemas" / "0.1", progress=lambda m: None)
    with zipfile.ZipFile(export(tmp_path / "a.arca", tmp_path / "out")["ufdr"]) as z:
        root, members = ElementTree.fromstring(z.read("report.xml")), set(z.namelist())
    files = {f.get("id"): f for f in root.iter(f"{NS}file")}
    assert "phone-a.zip/DCIM/IMG_0001.jpg" in {f.get("path") for f in files.values()}
    assert not any("\\" in e.get("path", "") for e in root.iter())
    local = {i: next(x.text for x in f.iter(f"{NS}item") if x.get("name") == "Local Path").replace("\\", "/")
             for i, f in files.items()}
    assert set(local.values()) <= members and all(Path(p).suffix for p in local.values())
    linked = [m for m in root.iter(f"{NS}model") if m.get("type") == "Attachment" and m.get("file_id")]
    assert linked and all(fields(m)["attachment_extracted_path"].replace("\\", "/") == local[m.get("file_id")]
                          for m in linked)
    # a backslash in a name below "/" is part of the name
    assert device_path("/data/a\\b.txt") == "/data/a\\b.txt" and device_path("C:\\x\\y.jpg") == "C:/x/y.jpg"
    assert base_name("phone\\data\\p.jpg") == "p.jpg"
