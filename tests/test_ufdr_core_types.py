# SPDX-License-Identifier: Apache-2.0
"""UFED model types with a core type since ufdr-importer 0.3.0 (Email, VisitedPage, AppsUsageLog, ApplicationUsage,
Notification, DeviceConnectivity, SearchedItem, DeviceEvent, FileDownload), read from report.xml and from database.db.
Synthetic data only (tools/make_synthetic_ufdr.py --core-types)."""
import json
import sqlite3

import pytest

from test_pipeline import make_ufdr, records

CORE = {"Email", "VisitedPage", "AppsUsageLog", "ApplicationUsage", "Notification", "DeviceConnectivity",
        "SearchedItem", "DeviceEvent", "FileDownload"}
KEPT_AS_OTHER = {"VisitedPage: web_visit without time": 1, "VisitedPage: web_visit without URL": 1,
                 "AppsUsageLog: app_usage without time": 1, "AppsUsageLog: app_usage without app": 1,
                 "Notification: event without time": 1}


@pytest.fixture(scope="module")
def core(arca_spec, tmp_path_factory):
    from arca_tools.importers.ufdr.importer import import_ufdr
    d = tmp_path_factory.mktemp("core")
    u = d / "c.ufdr"
    make_ufdr(u, "--chats", "1", "--messages-per-chat", "1", "--attachment-every", "0", "--core-types", "--db-extras")
    out = {}
    for s in ("xml", "db"):
        stats = import_ufdr(u, d / f"{s}.arca", arca_spec / "schemas" / "0.1", source=s, progress=lambda m: None)
        out[s] = (d / f"{s}.arca", stats)
    return out


def by_model(pkg):
    """UFED model type -> records, sorted by source index (= order in the synthetic file)."""
    out = {}
    for r in records(pkg):
        mt = r["attrs"].get("x-ufed.model_type")
        if mt in CORE:
            out.setdefault(mt, []).append(r)
    for rs in out.values():
        rs.sort(key=lambda r: int(r["attrs"]["x-ufed.source_index"]))
    return out


def times(r):
    return [(t["role"], t["utc"]) for t in r["times"]]


@pytest.mark.parametrize("source", ["xml", "db"])
def test_core_types(arca_spec, core, source):
    from arca_validate import validate
    pkg, stats = core[source]
    report = validate(pkg, full=True, schema_root=arca_spec / "schemas")
    assert report.valid, report.to_text()
    assert stats["rejected"] == 0 and stats["kept_as_other"] == KEPT_AS_OTHER
    m = by_model(pkg)

    full, snippet = m["Email"]
    assert full["type"] == "message" and full["attrs"]["service"] == "email"
    assert full["attrs"]["subject"] == "Synthetic subject" and full["text"] == "Synthetic mail body"
    assert full["attrs"]["direction"] == "outgoing" and full["attrs"]["status"] == "read"
    assert [(p["role"], p["value"], p["is_self"]) for p in full["parties"]] == [
        ("from", "owner@example.invalid", True), ("to", "peer@example.invalid", False),
        ("cc", "copy@example.invalid", False)]
    assert times(full) == [("message", "2026-04-10T08:01:00Z")]
    assert len(full["files"]) == 1 and full["files"][0]["role"] == "attachment"
    assert full["missing_files"] == [{"role": "attachment", "reason": "not_in_source", "name": "invoice.pdf"}]
    assert full["attrs"]["x-ufed.labels"] == ["Sent", "Important"] and full["attrs"]["x-ufed.source"] == "Gmail"
    assert full["attrs"]["x-ufed.folder"] == "Sent" and full["attrs"]["x-ufed.priority"] == "Normal"
    assert snippet["text"] is None and snippet["attrs"]["x-ufed.snippet"] == "Synthetic snippet"
    assert snippet["attrs"]["direction"] == "incoming" and snippet["attrs"]["status"] == "unknown"

    page, no_time, no_url = m["VisitedPage"]
    assert page["type"] == "web_visit" and times(page) == [("last_visited", "2026-04-10T08:03:00Z")]
    a = page["attrs"]
    assert (a["url"], a["scope"], a["title"], a["browser"], a["visit_count"]) == (
        "https://example.invalid/a", "url", "Synthetic page", "Chrome", 3)
    assert no_time["type"] == "other" and no_time["attrs"]["x-arca-tools.intended_type"] == "web_visit"
    assert no_time["attrs"]["visit_count"] == 0 and no_time["times"] == []
    assert no_url["type"] == "other" and no_url["attrs"]["x-arca-tools.not_mapped_because"] == "web_visit without URL"

    launch, focus, unknown, no_app, no_start = m["AppsUsageLog"]
    assert (launch["type"], launch["attrs"]["app"], launch["attrs"]["activity"]) == ("app_usage", "com.example.one",
                                                                                     "launch")
    assert times(launch) == [("start", "2026-04-10T08:05:00Z")] and launch["attrs"]["activity_as_stored"] == "Launch"
    assert focus["attrs"]["activity"] == "foreground"
    assert unknown["type"] == "app_usage" and unknown["attrs"]["activity"] == "other"
    if source == "xml":
        assert unknown["attrs"]["activity_as_stored"] == "SomethingNew"
    else:   # unknown code: never guessed, the number stays in raw
        assert unknown["attrs"]["activity_as_stored"] is None and unknown["raw"]["db"]["columns"]["Action"] == "77"
    assert no_app["type"] == "other" and no_app["attrs"]["x-arca-tools.not_mapped_because"] == "app_usage without app"
    assert no_start["type"] == "other" and no_start["times"] == []

    summary, bare = m["ApplicationUsage"]
    a = summary["attrs"]
    assert (summary["type"], a["activity"], a["duration_s"], a["launch_count"], a["app_name"]) == (
        "app_usage", "summary", 93784.5, 5, "Example One")
    assert a["x-ufed.background_time"] == "00:00:10" and "period" not in a
    assert times(summary)[0] == ("last_used", "2026-04-10T08:09:00Z")
    assert [r for r, _ in times(summary)] == ["last_used", "x-ufed.starttime", "x-ufed.endtime"]
    assert bare["type"] == "app_usage" and bare["attrs"]["activity"] == "other"
    assert [r for r, _ in times(bare)] == ["x-ufed.starttime", "x-ufed.endtime"]

    note, related = m["Notification"]
    a = note["attrs"]
    assert (note["type"], a["category"], a["title"], a["subject"], a["state_as_stored"]) == (
        "event", "notification", "Synthetic title", "Messenger", "Read")
    assert note["text"] == "Synthetic notification text" and times(note) == [("x-ufed.timestamp",
                                                                               "2026-04-10T08:10:00Z")]
    assert [(p["role"], p["value"]) for p in note["parties"]] == [("x-ufed.participants", "+999 5000000")]
    assert related["type"] == "other" and related["times"] == []   # the parent's time is not taken

    (conn,) = m["DeviceConnectivity"]
    a = conn["attrs"]
    assert (conn["type"], a["category"], a["subject"], a["state_as_stored"], a["value"], a["x-ufed.device_type"]) == (
        "event", "connectivity", "Bluetooth", "Paired", "Synthetic Headset", "Unknown")
    assert times(conn) == [("start", "2026-04-10T08:12:00Z")]

    (search,) = m["SearchedItem"]
    assert (search["attrs"]["category"], search["attrs"]["value"]) == ("search", "synthetic search")
    assert search["attrs"]["x-ufed.search_results"] == ["https://example.invalid/result"]
    assert times(search) == [("x-ufed.timestamp", "2026-04-10T08:13:00Z")]

    lock, power, odd = m["DeviceEvent"]
    assert (lock["attrs"]["category"], lock["attrs"]["subject"], lock["attrs"]["state_as_stored"]) == (
        "device_state", "DeviceLockStatus", "Unlocked")
    assert power["attrs"]["category"] == "power" and times(power) == [("start", "2026-04-10T08:15:00Z")]
    assert odd["type"] == "event" and odd["attrs"]["category"] == "other"
    assert odd["attrs"]["subject"] == ("SomethingNew" if source == "xml" else None)

    (dl,) = m["FileDownload"]
    a = dl["attrs"]
    assert (dl["type"], a["category"], a["url"], a["outcome"]) == ("event", "download",
                                                                   "https://example.invalid/file.zip", "Canceled")
    assert times(dl) == [("start", "2026-04-10T08:20:00Z"), ("end", "2026-04-10T08:21:00Z")]
    assert a["x-ufed.download_url_chains"] == ["https://example.invalid/r", "https://example.invalid/file.zip"]
    assert (a["x-ufed.file_size"], a["x-ufed.bytes_received"]) == ("1024", "0")


def test_same_record_ids_both_sources(core):
    """Both sources give the same record ids, types and times for every model; only the unknown codes differ."""
    rx = {r["record_id"]: r for rs in by_model(core["xml"][0]).values() for r in rs}
    rd = {r["record_id"]: r for rs in by_model(core["db"][0]).values() for r in rs}
    assert set(rx) == set(rd)
    for rid, r in rx.items():
        assert (r["type"], times(r), r["parties"], r["text"]) == (rd[rid]["type"], times(rd[rid]), rd[rid]["parties"],
                                                                 rd[rid]["text"])
        diff = {k for k in set(r["attrs"]) | set(rd[rid]["attrs"]) if r["attrs"].get(k) != rd[rid]["attrs"].get(k)}
        assert diff <= {"activity_as_stored", "subject"}, (r["locator"], diff)
    log = "".join(json.loads(line)["msg"] + "\n" for line in _log(core["db"][0]))
    assert "unknown code AppsUsageLogs.Action = 77" in log and "unknown code DeviceEvents.EventType = 77" in log
    log = "".join(json.loads(line)["msg"] + "\n" for line in _log(core["xml"][0]))
    assert "1 VisitedPage record(s) kept as other: web_visit without time" in log


def test_record_id_changes_only_with_the_type(core):
    """The locator stays; the record id contains the type (spec 6.2), so it changes only for records whose type is
    no longer other."""
    from arca_tools.writer import record_id
    pkg, _ = core["xml"]
    src = json.loads((pkg / "manifest.json").read_text())["runs"][0]["inputs"][0]["sha256"]
    for rs in by_model(pkg).values():
        for r in rs:
            assert r["record_id"] == record_id(src, r["locator"], r["type"])
            if r["type"] != "other":
                assert record_id(src, r["locator"], "other") != r["record_id"]


def test_lava_export(core, tmp_path):
    """The LAVA exporter takes the new types from the common fields: e-mail as messages of service email with
    subject and cc, web history, app usage, and events with time, text, parties and attrs, each in the place and
    under the name the LEAPPs would use."""
    from arca_tools.exporters.lava import export
    lava = tmp_path / "lava"
    stats = export(core["xml"][0], lava, progress=lambda m: None)
    assert stats["skipped_types"] == {}
    db = sqlite3.connect(lava / "_lava_artifacts.db")
    db.row_factory = sqlite3.Row
    meta = json.loads((lava / "_lava_data.lava").read_text())
    table = {(c, a["name"]): a["tablename"] for c, arts in meta["artifacts"].items() for a in arts}
    mails = [dict(r) for r in db.execute(f'SELECT * FROM "{table["Email", "Gmail - Emails"]}" ORDER BY timestamp')]
    assert len(mails) == 2 and {m["service"] for m in mails} == {"email"}
    assert (mails[0]["subject"], mails[0]["cc"], mails[0]["recipients"], mails[0]["sender"]) == (
        "Synthetic subject", "copy@example.invalid", "peer@example.invalid", "owner@example.invalid")
    assert mails[0]["direction"] == "outgoing" and mails[0]["missing_files"].startswith("attachment (not_in_source)")
    (web,) = [dict(r) for r in db.execute(f'SELECT * FROM "{table["Browsers", "Chrome - Web History"]}"')]
    assert (web["url"], web["title"], web["time_role"], web["scope"]) == ("https://example.invalid/a",
                                                                          "Synthetic page", "last_visited", "url")
    apps = [dict(r) for r in db.execute(f'SELECT * FROM "{table["Device Activity", "App Usage"]}" ORDER BY timestamp')]
    assert {(a["app"], a["activity"], a["time_role"]) for a in apps} >= {
        ("com.example.one", "launch", "start"), ("com.example.one", "summary", "last_used"),
        ("com.example.two", "other", "x-ufed.starttime")}
    # notifications of all apps in one artifact (Device Activity); the one kept as other (no time) is under its
    # source artifact
    (note,) = [dict(r) for r in db.execute(f'SELECT * FROM "{table["Device Activity", "Notifications"]}"')]
    (related,) = [dict(r) for r in db.execute(f'SELECT * FROM "{table["Other", "Notification"]}"')]
    assert related["timestamp"] is None and json.loads(related["attributes"])["x-arca-tools.intended_type"] == "event"
    assert note["time_role"] == "x-ufed.timestamp" and note["timestamp"]
    assert note["text"] == "Synthetic notification text" and "+999 5000000" in note["parties"]
    assert json.loads(note["attributes"])["title"] == "Synthetic title"
    events = [dict(r) for t in (table["Device Activity", "Device State"], table["Device Activity", "Power"])
              for r in db.execute(f'SELECT * FROM "{t}"')]
    assert {e["time_role"] for e in events} == {"start"} and all(e["timestamp"] for e in events)


def _log(pkg):
    import zipfile
    for seg in (pkg / "containers").glob("*.zip"):
        with zipfile.ZipFile(seg) as z:
            if "log.jsonl" in z.namelist():
                yield from z.read("log.jsonl").decode().splitlines()
