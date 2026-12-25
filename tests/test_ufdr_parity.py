# SPDX-License-Identifier: Apache-2.0
"""report.xml and database.db give the same records where the sources agree, and documented differences where they do
not (comparison of one real UFDR 8.5, 2026-12-24). Synthetic data only: --file-meta and --chat-links of
tools/make_synthetic_ufdr.py."""
import json
import zipfile
from xml.etree.ElementTree import fromstring

import pytest

from test_pipeline import make_ufdr, records
from test_ufdr_db import by_id, imp, same_view


def files_lines(pkg):
    out = []
    for seg in sorted((pkg / "containers").glob("*.zip")):
        with zipfile.ZipFile(seg) as z:
            for name in z.namelist():
                if name.endswith("files.jsonl"):
                    out += [json.loads(x) for x in z.read(name).decode().splitlines() if x]
    return out


@pytest.fixture(scope="module")
def pkgs(arca_spec, tmp_path_factory):
    d = tmp_path_factory.mktemp("parity")
    u = d / "p.ufdr"
    make_ufdr(u, "--chats", "2", "--messages-per-chat", "2", "--attachment-every", "0", "--file-meta",
              "--chat-links", "--db-extras")
    return {s: (d / f"{s}.arca", imp(arca_spec, u, d / f"{s}.arca", s)) for s in ("xml", "db")}


# 1. report.xml: a file's own items only; related files kept apart -------------------------------------------------
def test_to_file_reads_only_its_own_items():
    from arca_tools.importers.ufdr.reader import to_file
    el = fromstring(
        '<file id="F" path="/own"><accessInfo><timestamp name="ModifyTime">own-time</timestamp></accessInfo>'
        '<metadata section="File"><item name="MD5">own-md5</item><item name="Reason">a</item>'
        '<item name="Reason">b</item></metadata>'
        '<RelatedNodes><file id="R"><accessInfo><timestamp name="ModifyTime">rel-time</timestamp>'
        '<timestamp name="CreationTime">rel-created</timestamp></accessInfo>'
        '<metadata section="File"><item name="MD5">rel-md5</item><item name="Camera Model">rel-cam</item></metadata>'
        '</file></RelatedNodes>'
        '<sourcemodels><RelatedNodes><file id="S"><metadata><item name="MD5">deep</item></metadata></file>'
        '</RelatedNodes></sourcemodels></file>')
    fd = to_file(el)
    assert fd["times"] == {"ModifyTime": "own-time"}
    assert fd["items"] == {"MD5": "own-md5", "Reason": ["a", "b"]}   # repeated name: every value kept
    rel = {r["attrs"]["id"]: r for r in fd["related_files"]}
    assert rel["R"]["items"] == {"MD5": "rel-md5", "Camera Model": "rel-cam"}
    assert rel["R"]["times"] == {"ModifyTime": "rel-time", "CreationTime": "rel-created"}
    assert rel["S"]["items"] == {"MD5": "deep"}                      # RelatedNodes at any depth


def test_related_file_not_attributed(pkgs):
    px, _ = pkgs["xml"]
    (m,) = [r for r in records(px) if r["type"] == "media" and r["raw"]["attrs"].get("path", "").endswith("PXL_SYNTH.png")]
    assert m["attrs"].get("camera_model") is None                    # the related file's Camera Model stays there
    (rel,) = m["raw"]["related_files"]
    assert rel["items"]["Camera Model"] == "Related Cam" and rel["items"]["Local Path"].endswith("original.png")
    (line,) = [x for x in files_lines(px) if x.get("original_path", "").endswith("PXL_SYNTH.png")]
    assert line["x-ufed.local_path"].endswith("PXL_SYNTH.png")      # not the related file's Local Path
    assert line["x-ufed.related_file_ids"] == [rel["attrs"]["id"]]
    assert {t["role"] for t in line["times"]} == {"created", "modified"}
    assert not [x for x in files_lines(px) if x.get("original_path", "").endswith("original.png")]


# 2. database.db: messages linked by Chats.PaId; chat without Id field ----------------------------------------------
def test_chat_linked_by_pa_id(pkgs):
    (px, _), (pd, sd) = pkgs["xml"], pkgs["db"]
    rx, rd = by_id(px), by_id(pd)

    def linked(recs):
        return {rid: r["attrs"]["thread"] for rid, r in recs.items()
                if r["type"] == "message" and (r.get("text") or "").startswith("linked by PaId")}
    lx, ld = linked(rx), linked(rd)
    assert len(lx) == 2 and lx == ld
    (thread,) = {t["id"] for t in ld.values()}
    chat_ids = {r["attrs"]["x-ufed.chat_model_id"] for rid, r in rd.items() if rid in ld}
    assert chat_ids == {thread}                                      # no Id field: the chat's model id
    assert sd["db"]["messages_without_chat_row"] == 2                # db-extras message + embedded without chat
    log = "\n".join(json.loads(x)["msg"] for x in _log(pd))
    assert "2 message(s) linked to their chat by Chats.PaId" in log


# 3. database.db: file path and media attributes as report.xml ----------------------------------------------------
def test_file_items_from_nodes_and_media_attributes(pkgs):
    (px, _), (pd, _) = pkgs["xml"], pkgs["db"]
    rx, rd = by_id(px), by_id(pd)
    media = [rid for rid, r in rx.items() if r["type"] == "media"]
    assert media
    for rid in media:
        assert rx[rid]["attrs"] == rd[rid]["attrs"], rx[rid]["locator"]
    (m,) = [rx[rid] for rid in media if rx[rid]["raw"]["attrs"].get("path", "").endswith("PXL_SYNTH.png")]
    a = m["attrs"]
    assert a["x-ufed.meta.corefilesystemfilesystemnodefilepath"] == "/data/media/0/DCIM/Camera/PXL_SYNTH.png"
    assert a["x-ufed.meta.isresourcefile"] == "True" and a["x-ufed.meta.mediaorigin"] == "ThisDevice"
    assert a["x-ufed.meta.mediaoriginreasoning"] == ["Reason A", "Reason B"]
    assert a["x-ufed.meta.serviceidentifier"] == "com.example.camera"
    assert a["x-ufed.meta.is_resource_file"] == "True"              # database: JSON true
    assert a["x-ufed.meta.content_modified"] == ["Yes", "Cropped"]  # a name given twice keeps both values


# 4. report.xml: chat fields after the messages reach the messages; buffer next to the output ---------------------
def test_chat_type_and_account_after_messages(pkgs):
    (px, _), (pd, _) = pkgs["xml"], pkgs["db"]
    rx, rd = by_id(px), by_id(pd)
    in_chat = [rid for rid, r in rx.items() if r["type"] == "message" and r["attrs"].get("x-ufed.chat_model_id")
               and rd[rid]["attrs"].get("x-ufed.chat_model_id")]   # not the db-extras message without chat row
    assert len(in_chat) >= 5
    for rid in in_chat:
        assert rx[rid]["attrs"]["x-ufed.chat_type"] == rd[rid]["attrs"]["x-ufed.chat_type"]
        assert rx[rid]["raw"]["chat"]["fields"].get("ChatType")
    assert any(rx[rid]["raw"]["chat"]["fields"].get("Account") for rid in in_chat)


def test_chat_buffer_is_next_to_the_output_and_removed(arca_spec, tmp_path, monkeypatch):
    from arca_tools.importers.ufdr import mapping
    from arca_tools.importers.ufdr.reader import UfdrSource
    u = tmp_path / "in" / "b.ufdr"
    u.parent.mkdir()
    make_ufdr(u, "--chats", "2", "--messages-per-chat", "3", "--attachment-every", "0")
    with pytest.raises(ValueError):
        next(UfdrSource(u).events())
    work = tmp_path / "work"
    work.mkdir()
    ev = UfdrSource(u).events(work)
    seen = []
    for kind, item, ctx in ev:
        if kind == "message":
            seen = list(work.iterdir())
            break
    assert [p.name.startswith(".ufdr-chat-") for p in seen] == [True]
    ev.close()                                                       # closed early: buffer deleted
    assert list(work.iterdir()) == []

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    real = mapping.Mapper.message

    def fail(self, m, chat):
        if chat is not None:
            raise RuntimeError("synthetic failure")
        return real(self, m, chat)
    monkeypatch.setattr(mapping.Mapper, "message", fail)
    with pytest.raises(RuntimeError):
        imp(arca_spec, u, out_dir / "x.arca", "xml")
    assert not [p for p in out_dir.iterdir() if p.name.startswith(".ufdr-chat-")]   # deleted after an error too
    assert not [p for p in u.parent.iterdir() if p.name.startswith(".ufdr-chat-")]


# 5. embedded messages: own records on both routes, marked -----------------------------------------------------------
def test_embedded_messages(pkgs):
    (px, _), (pd, _) = pkgs["xml"], pkgs["db"]
    rx, rd = by_id(px), by_id(pd)
    ex = {rid: r for rid, r in rx.items() if r["attrs"].get("x-ufed.embedded_only")}
    ed = {rid: r for rid, r in rd.items() if r["attrs"].get("x-ufed.embedded_only")}
    assert len(ex) == 2 and ex.keys() == ed.keys()                   # same ids on both routes
    (parent,) = [r for r in rx.values() if r.get("text") == "parent with embedded"]
    ids = parent["raw"]["model"]["embedded_message_ids"]
    assert len(ids) == 2 and set(ids) == {r["attrs"]["x-ufed.model_id"] for r in ex.values()}
    assert "EmbeddedInstantMessage" not in parent["raw"]["model"].get("multi_models", {})
    for rid in ex:
        assert ex[rid]["attrs"]["x-ufed.embedded_in_model_id"] == parent["attrs"]["x-ufed.model_id"]   # nested in xml
        assert "x-ufed.embedded_in_model_id" not in ed[rid]["attrs"]   # database.db: no column names the parent
        assert ex[rid]["attrs"]["thread"] is None                    # report.xml does not name their chat
        assert ex[rid]["text"] == ed[rid]["text"]
    threads = {ed[rid]["text"]: ed[rid]["attrs"]["thread"] for rid in ed}
    assert threads["embedded, chat not named"] is None
    assert threads["embedded, chat named"]["id"] == "embedded@chat.example.invalid"   # database.db names the chat


# 5b. quoted message: reply_to from QuotedMessageData.OriginalMessageID on both routes --------------------------------
def test_reply_to_from_quoted_message(pkgs):
    (px, _), (pd, _) = pkgs["xml"], pkgs["db"]
    for pkg in (px, pd):
        (parent,) = [r for r in records(pkg) if r.get("text") == "parent with embedded"]
        assert parent["attrs"]["reply_to"] == "quoted-original-0001"
        assert {r["attrs"].get("reply_to") for r in records(pkg) if r["type"] == "message"} == {None, "quoted-original-0001"}


# 6. thread id with control characters ------------------------------------------------------------------------------
def test_thread_id_with_control_characters(pkgs):
    (px, _), (pd, _) = pkgs["xml"], pkgs["db"]
    rx, rd = by_id(px), by_id(pd)
    (rid,) = [rid for rid, r in rx.items() if r.get("text") == "control characters"]
    assert rd[rid]["attrs"]["thread"]["id"] == "\x01\x02ctl@chat.example.invalid"   # database value kept
    assert rx[rid]["attrs"]["thread"]["id"] == "__ctl@chat.example.invalid"          # report.xml writes "_"


def test_everything_else_equal(arca_spec, pkgs):
    """Apart from the documented differences, both routes give the same records, and both packages are valid."""
    from arca_validate import validate
    (px, _), (pd, _) = pkgs["xml"], pkgs["db"]
    for p in (px, pd):
        report = validate(p, full=True, schema_root=arca_spec / "schemas")
        assert report.valid, report.to_text()
    rx, rd = by_id(px), by_id(pd)
    only_db = set(rd) - set(rx)
    assert [rd[i]["type"] for i in only_db] == ["media"]             # --db-extras: same content under another path
    assert set(rx) - set(rd) == set()
    # --db-extras: one chat message whose chat row is missing in the database (no thread there)
    (no_row,) = [rid for rid in rx if rx[rid]["type"] == "message" and rx[rid]["attrs"]["thread"]
                 and rd[rid]["attrs"]["thread"] is None]
    differ = {rid for rid in rx if same_view(rx[rid]) != same_view(rd[rid])}
    # --db-extras on purpose, tested in test_ufdr_db: a call status code the reader does not know, an EXIF capture
    # time that report.xml gives in UTC and the database as local time
    known = {rid for rid in differ if rx[rid]["type"] == "call" and rd[rid]["attrs"]["status"] is None
             or rx[rid]["type"] == "media" and "IMG_LOCAL" in json.dumps(rx[rid]["raw"])}
    assert {rx[rid].get("text") for rid in differ - known - {no_row}} == {
        "control characters", "embedded, chat named", "embedded, chat not named"}


def _log(pkg):
    for seg in (pkg / "containers").glob("*.zip"):
        with zipfile.ZipFile(seg) as z:
            if "log.jsonl" in z.namelist():
                yield from z.read("log.jsonl").decode().splitlines()
