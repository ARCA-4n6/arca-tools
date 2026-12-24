# SPDX-License-Identifier: Apache-2.0
"""Read a Cellebrite UFDR file: tagged files, decoded models and device info. Read-only, streaming.

Structure used (verified 2026-12-21 against UFEDLib github.com/SEilers/UFEDLib commit df2b125 and IPED
github.com/sepinf-inc/IPED UfedXmlReader.java):
- report.xml at the ZIP root, namespace http://pa.cellebrite.com/report/2.0, root <project> with
  reportVersion and id.
- <taggedFiles><file fs path size id deleted ...>: <timestamp name=...> children, <item name="Local Path">
  (path of the content inside the ZIP, backslashes), <item name="MD5">. <RelatedNodes> inside a <file> holds other
  files with their own items and timestamps (real report.xml 8.5); they are kept apart (to_file, "related_files").
- Decoded models at project/decodedData/modelType/model; children <field>, <multiField>, <modelField>,
  <multiModelField>, <jumptargets>; attachments refer to tagged files by the attribute file_id and carry
  the field attachment_extracted_path.
- From reportVersion 8.5, DbData/database.db is a pg_dump custom-format archive and DbData/database.json
  names the DeviceId; the device info is in "device_<DeviceId>"."DeviceInfoEntries" (EntryName, EntryValue).
  It is read with the built-in pg_dump reader (pgdump.py), no PostgreSQL tools needed.
  The decoded models are in report.xml and in the database (examiner information, 2026-12-21); this reader
  uses report.xml. A database reader can replace it without touching the mapping,
  as long as it yields the same Model dicts.

The Model dict is a lossless, generic view of one <model> element:
    {"type", "attrs": {...xml attributes...}, "fields": {name: text|None}, "field_types": {name: type},
     "value_attrs": {name: {...}}, "multi_fields": {name: [text]}, "models": {name: Model|None},
     "multi_models": {name: [Model]}, "jump_targets": [{"id", "ismodel"}], "other": [{"tag", ...}],
     "related_models": [Model]}
Models in <RelatedModels> (seen in a real report.xml 8.5 below Contact, Location, UserAccount, DeviceConnectivity,
Cookie, InstalledApplication and others) are complete models of their own; the importer turns each into its own
record, as the database has them as rows of their own.
"""
from __future__ import annotations

import json
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Iterator
from xml.etree.ElementTree import iterparse

from arca_tools.importers.ufdr.pgdump import PgDump

NS = "{http://pa.cellebrite.com/report/2.0}"


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(el) -> str | None:
    """Text of an element as stored; None if empty or only whitespace. Not stripped: leading and trailing
    whitespace of a message body is content (database.db keeps it; compared on a real UFDR)."""
    t = el.text or ""
    return t if t.strip() else None


def to_model(el) -> dict:
    m = {"type": el.get("type"), "attrs": dict(el.attrib), "fields": {}, "field_types": {}, "value_attrs": {},
         "multi_fields": {}, "models": {}, "multi_models": {}, "jump_targets": [], "other": []}
    for child in el:
        tag, name = local(child.tag), child.get("name")
        if tag == "field":
            m["field_types"][name] = child.get("type")
            value = next((v for v in child if local(v.tag) == "value"), None)
            m["fields"][name] = _text(value) if value is not None else None
            if value is not None:
                extra = {k: v for k, v in value.attrib.items() if k != "type"}
                if extra:
                    m["value_attrs"][name] = extra
        elif tag == "multiField":
            m["field_types"][name] = child.get("type")
            m["multi_fields"][name] = [_text(v) for v in child if local(v.tag) == "value"]
        elif tag == "modelField":
            inner = next((x for x in child if local(x.tag) == "model"), None)
            m["models"][name] = to_model(inner) if inner is not None else None
        elif tag == "multiModelField":
            m["multi_models"].setdefault(name, []).extend(to_model(x) for x in child if local(x.tag) == "model")
        elif tag == "jumptargets":
            m["jump_targets"].extend({"id": _text(t), "ismodel": t.get("ismodel")} for t in child)
        elif tag == "RelatedModels":   # complete models related to this one (e.g. an app's system account)
            m.setdefault("related_models", []).extend(to_model(x) for x in child if local(x.tag) == "model")
        else:
            m["other"].append({"tag": tag, "attrs": dict(child.attrib), "text": _text(child),
                               "children": [{"tag": local(x.tag), "attrs": dict(x.attrib), "text": _text(x)}
                                            for x in child]})
    for k in ("value_attrs", "multi_fields", "models", "multi_models", "jump_targets", "other"):
        if not m[k]:
            del m[k]
    return m


def to_file(el) -> dict:
    """One <file> of taggedFiles: attributes, timestamps and metadata items of this file only, as found.

    A <file> can hold <RelatedNodes> with complete <file> entries of other files (real report.xml 8.5: 4322 of 42721
    files, e.g. the original of a thumbnail), whose items and timestamps carry the same names. They are never read
    into this file's items or times: each becomes a file dict of its own under "related_files" (raw only; they are
    not tagged files of the report and get no files.jsonl line). An item name given more than once in the file's own
    metadata (real: MediaOriginReasoning) keeps every value, in document order, as a list."""
    f = {"attrs": dict(el.attrib), "times": {}, "items": {}}
    related: list[dict] = []

    def walk(node):
        for x in node:
            tag = local(x.tag)
            if tag == "RelatedNodes":
                related.extend(to_file(r) for r in x if local(r.tag) == "file")
                continue
            if tag == "timestamp" and x.get("name"):
                f["times"][x.get("name")] = _text(x)
            elif tag == "item" and x.get("name"):
                name, value = x.get("name"), _text(x)
                if name not in f["items"]:
                    f["items"][name] = value
                elif value is not None:   # repeated name: all values kept
                    old = f["items"][name]
                    f["items"][name] = (old if isinstance(old, list) else ([] if old is None else [old])) + [value]
            walk(x)

    walk(el)
    if related:
        f["related_files"] = related
    return f


class UfdrSource:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.zip = zipfile.ZipFile(self.path)
        self.names = set(self.zip.namelist())
        if "report.xml" not in self.names:
            raise ValueError("report.xml not found at the root of the UFDR file")
        self.project: dict = {}
        self.extractions: dict[str, dict] = {}
        self.xml_device_info: list[tuple[str, str, str | None]] = []   # (name, value, sourceExtraction)
        self.case_info: list[tuple[str, str]] = []                      # <caseInformation> fields (name, value)
        self.tagged_files_done = False
        self._read_header()

    def _read_header(self) -> None:
        """Root attributes (reportVersion, id), the extractions (<sourceExtractions>/<extractionInfo>), the
        'Device Info' metadata and <caseInformation>, all of which precede <taggedFiles> and <decodedData>; stops
        there (as sauce.py does; UFEDLib reads metadata until <decodedData>).

        <caseInformation>: every descendant with a name attribute is one field, its text the value (as UFEDLib
        CaseInformation.cs reads it). Field names are whatever the examiner's UFED/PA wrote, e.g. "Case number",
        "Evidence number" in Cellebrite reports; they are taken as they are.

        A UFDR can hold several extractions, e.g. a phone and its SIM card. Models and tagged files name theirs
        in the attribute extractionId, Device Info items in sourceExtraction (checked 2026-12-21 against IPED
        UfedXmlReader.java and sauce.py; extractionId on tagged files is read by IPED, not seen in a real sample)."""
        depth = 0
        with self.zip.open("report.xml") as raw:
            for event, el in iterparse(raw, events=("start", "end")):
                tag = local(el.tag)
                if event == "start":
                    depth += 1
                    if depth == 1:
                        self.project = dict(el.attrib)
                    elif depth == 2 and tag in ("taggedFiles", "decodedData"):
                        break
                    continue
                depth -= 1
                if tag == "extractionInfo":
                    self.extractions[el.get("id")] = dict(el.attrib)
                elif tag == "caseInformation" and depth == 1:
                    self.case_info = [(x.get("name"), "".join(x.itertext()).strip()) for x in el.iter()
                                      if x is not el and x.get("name")]
                    el.clear()
                elif tag == "metadata" and depth == 1 and el.get("section") == "Device Info":
                    self.xml_device_info = [(i.get("name"), _text(i) or "", i.get("sourceExtraction"))
                                            for i in el.iter() if local(i.tag) == "item"]
                    el.clear()

    def open_member(self, local_path: str):
        """Content of a file by its 'Local Path' (backslashes or slashes)."""
        name = local_path.replace("\\", "/")
        return self.zip.open(name)

    def has_member(self, local_path: str) -> bool:
        return local_path.replace("\\", "/") in self.names

    def member_size(self, local_path: str) -> int:
        return self.zip.getinfo(local_path.replace("\\", "/")).file_size

    def events(self, work_dir: Path | str | None = None) -> Iterator[tuple[str, dict, dict | None]]:
        """Yield (kind, item, context) in document order with flat memory.

        kind "file": a tagged file. kind "model": a top-level model. kind "message": an InstantMessage inside
        a Chat's Messages, yielded on its own so that chats with millions of messages need no memory; context
        is the complete chat (attrs, fields, participants). The Chat itself follows as a "model" without its
        messages.

        Fields of a chat can follow its Messages (real report.xml 8.5: Account and ChatType come after Messages in
        all 271 chats). So the messages of the chat being read are buffered, one JSON line each, in a temporary file
        in work_dir and yielded once the chat has ended. The buffer holds evidence: work_dir is required (the
        importer passes the folder of the output), and the file is deleted when the generator ends, also after an
        error or when it is closed early."""
        if work_dir is None:
            raise ValueError("work_dir is required: the chat message buffer holds evidence")
        buf = tempfile.NamedTemporaryFile("w+", encoding="utf-8", dir=work_dir, prefix=".ufdr-chat-",
                                          suffix=".jsonl", delete=False)
        try:
            yield from self._events(buf)
        finally:
            buf.close()
            Path(buf.name).unlink(missing_ok=True)

    def _events(self, buf) -> Iterator[tuple[str, dict, dict | None]]:
        elems: list = []
        in_chat, buffered = False, 0
        with self.zip.open("report.xml") as raw:
            for event, el in iterparse(raw, events=("start", "end")):
                tag = local(el.tag)
                if event == "start":
                    elems.append(el)
                    if len(elems) == 1 and tag == "project":
                        self.project = dict(el.attrib)
                    elif len(elems) == 4 and tag == "model" and el.get("type") == "Chat":
                        in_chat, buffered = True, 0
                        buf.seek(0)
                        buf.truncate()
                    continue
                elems.pop()
                depth = len(elems)
                parent = elems[-1] if elems else None
                ptag = local(parent.tag) if parent is not None else None
                if tag == "file" and ptag == "taggedFiles":
                    yield "file", to_file(el), None
                    parent.remove(el)
                elif tag == "taggedFiles":
                    self.tagged_files_done = True
                    el.clear()
                elif tag == "model" and depth == 3 and ptag == "modelType":
                    m = to_model(el)   # a chat's messages were removed while buffered
                    if in_chat and m["type"] == "Chat":
                        in_chat = False
                        ctx = {"attrs": m["attrs"], "fields": m["fields"],
                               "participants": m.get("multi_models", {}).get("Participants", [])}
                        buf.flush()
                        buf.seek(0)
                        for line in buf:
                            yield "message", json.loads(line), ctx
                        buf.seek(0)
                        buf.truncate()
                        m["streamed_messages"] = buffered   # yielded before as "message"
                    yield "model", m, None
                    parent.remove(el)
                elif (in_chat and depth == 5 and tag == "model" and ptag == "multiModelField"
                      and parent.get("name") == "Messages"):
                    buffered += 1
                    buf.write(json.dumps(to_model(el), ensure_ascii=False) + "\n")
                    parent.remove(el)
                elif tag in ("metadata", "caseInformation") and depth == 1:
                    el.clear()   # read by _read_header

    def device_info(self) -> tuple[list[tuple[str, str, str | None]], str]:
        """Device info entries (name, value, extraction id or None) and where they came from.

        With one extraction and reportVersion >= 8.5: DbData/database.db, read with the built-in pg_dump reader
        (no PostgreSQL tools needed). With several extractions: the report.xml Device Info items, because they
        name their extraction; if report.xml has none (a real UFDR 8.5 had no such section), all entries of the
        database, without extraction. It stays one device per UFDR."""
        xml = (self.xml_device_info, "report.xml metadata section 'Device Info'")
        if "DbData/database.db" not in self.names or (len(self.extractions) > 1 and self.xml_device_info):
            return xml
        device_id = json.loads(self.zip.read("DbData/database.json")).get("DeviceId")
        schema = f"device_{device_id}"
        with tempfile.TemporaryFile() as tmp:   # the dump reader seeks; ZIP members only stream
            with self.zip.open("DbData/database.db") as src:
                shutil.copyfileobj(src, tmp, 1 << 20)
            tmp.seek(0)
            try:
                dump = PgDump(tmp)
            except (ValueError, IndexError) as e:   # e.g. zstd/lz4 compressed: report.xml section, if any
                return self.xml_device_info, f"report.xml metadata section 'Device Info' (database.db: {e})"
            table = next((t for t in dump.tables(schema) if t["name"] == "DeviceInfoEntries"), None)
            if table is None:
                return self.xml_device_info, f'DbData/database.db has no "{schema}"."DeviceInfoEntries"'
            only = next(iter(self.extractions), None) if len(self.extractions) == 1 else None
            entries = [(r.get("EntryName") or "", r.get("EntryValue") or "", only) for r in dump.rows(table)]
        return entries, f'DbData/database.db "{schema}"."DeviceInfoEntries"'
