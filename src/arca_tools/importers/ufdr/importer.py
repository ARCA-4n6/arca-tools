# SPDX-License-Identifier: Apache-2.0
"""Cellebrite UFDR -> ARCA v0.1 package.

Usage: arca-import-ufdr <in.ufdr> <out.arca> --schemas <arca-spec>/schemas/0.1
                               [--files all|referenced] [--validate] [--no-index] [--workers N]
                               [--title TEXT] [--operator NAME] [--device-id ID] [--device-label TEXT]
                               [--evidence-ref REF] [--source auto|db|xml] [--temp-dir DIR]
                               [--types TYPE,TYPE] [--app NAME] [--artifact NAME] [--app-aliases FILE]

Models and files are read from DbData/database.db (newer UFDRs, arca_tools.importers.ufdr.dbreader) or from
report.xml (older UFDRs, arca_tools.importers.ufdr.reader); both give the same Model dicts and go through the same
mapping. --source auto (default) takes the database if it is there and readable and falls back to report.xml with
the reason on the console and in the log; the two are never mixed. Locators are neutral (model=<id>, file=<id>), so a
record has the same record_id whichever source it was read from; the provenance field x-ufed.read_from names it.

One UFDR is one device (spec 3), even if it holds several extractions (e.g. logical, file system, SIM). Every
record keeps the extraction it came from as x-ufed.extraction_id. The evidence number of <caseInformation> becomes
the device's evidence_ref (--evidence-ref overrides it); all case fields are kept as x-ufed.case.*.

The UFDR file is only read. Tagged files with content (a 'Local Path' that exists in the ZIP) are stored
byte-identical under their SHA-256 with one files.jsonl line each (original path, file system times, deleted
flag, MD5 as reported). With --files referenced only files that a record refers to are stored; tagged images,
videos, audio files and documents always are, because each gets a media record.

Selection (arca_tools.selection, type AND (app OR artifact)): every record is decided once, after duplicates are
dropped and after importers.common.checked(). Then only the files that taken records refer to are stored, with their
files.jsonl lines; --files has no effect. Mapping a model would store its attachments, so with a selection the mapper
gets a resolver that only looks a file up and returns a placeholder; the files of a taken record are stored afterwards
and the placeholders replaced. The run entry gets the selection (spec 3), the report goes to the console and the log,
and a requested app or artifact that finds nothing gives exit code 1.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from arca_tools import selection
from arca_tools.writer import PackageWriter, sha256_file
from arca_tools.importers.common import checked
from arca_tools.importers.ufdr.dbreader import DbSource, DbUnreadable
from arca_tools.importers.ufdr.mapping import PLUGIN, Mapper, from_db, media_kind, one, tstamp
from arca_tools.importers.ufdr.reader import UfdrSource

HOST = {"name": "ufdr-importer (standalone host)", "version": "0.1.0"}
PENDING = "pending:"   # placeholder for a file that is stored only if the record that refers to it is taken
FILE_TIME_ROLES = {"CreationTime": "created", "ModifyTime": "modified", "AccessTime": "accessed"}
MD5_RE = re.compile(r"^[0-9a-f]{32}$")


class FileTable:
    """Tagged files of the UFDR, kept in a temporary SQLite table so that millions of files need no memory."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode = OFF")
        self.db.execute("PRAGMA synchronous = OFF")
        self.db.execute("CREATE TABLE f (file_id TEXT PRIMARY KEY, local_path TEXT, line TEXT, sha256 TEXT)")
        self.db.execute("CREATE INDEX f_local ON f(local_path)")
        self.pending: list[tuple] = []

    def add(self, file_id, local_path, line, sha256):
        self.pending.append((file_id, local_path, line, sha256))
        if len(self.pending) >= 10_000:
            self.flush()

    def flush(self):
        self.db.executemany("INSERT OR IGNORE INTO f VALUES (?,?,?,?)", self.pending)
        self.pending = []

    def get(self, file_id=None, local_path=None):
        self.flush()
        if file_id:
            row = self.db.execute("SELECT file_id, local_path, line, sha256 FROM f WHERE file_id=?", (file_id,)).fetchone()
            if row:
                return row
        if local_path:
            return self.db.execute("SELECT file_id, local_path, line, sha256 FROM f WHERE local_path=?",
                                   (local_path.replace("\\", "/"),)).fetchone()
        return None

    def set_sha(self, file_id, sha):
        self.db.execute("UPDATE f SET sha256=? WHERE file_id=?", (sha, file_id))


def file_line(fd: dict) -> dict:
    a, items = fd["attrs"], {k: one(v) for k, v in fd["items"].items()}
    path = a.get("path")
    local = items.get("Local Path")
    times = []
    for name, value in fd["times"].items():
        if value:
            times.append(tstamp(FILE_TIME_ROLES.get(name, "x-ufed." + re.sub(r"[^a-z0-9_.-]", "_", name.lower())),
                                value, from_db(fd)))
    md5 = (items.get("MD5") or "").lower()
    line = {"name": os.path.basename(path or (local or "").replace("\\", "/")) or a.get("id") or "unnamed",
            "original_path": path, "mime": None, "md5": md5 if MD5_RE.match(md5) else None, "times": times,
            "deleted": {"deleted": True, "intact": False}.get((a.get("deleted") or "").lower()),
            "locator": f"file={a.get('id')}"}   # neutral: <file id> of report.xml = Nodes.Id of database.db
    for k, v in (("x-ufed.fs", a.get("fs")), ("x-ufed.file_id", a.get("id")), ("x-ufed.local_path", local),
                 ("x-ufed.deleted", a.get("deleted")), ("x-ufed.embedded", a.get("embedded")),
                 ("x-ufed.related_file_ids", [r["attrs"].get("id") for r in fd.get("related_files", ())] or None)):
        if v is not None:
            line[k] = v
    return line


# <caseInformation> field names that hold the exhibit number, compared in lowercase. "Evidence number" is the
# label in Cellebrite reports (seen in published UFED reports); other names are not guessed.
EVIDENCE_FIELDS = {"evidence number"}


def describe_extraction(ex: dict) -> str:
    """Label of an extraction, e.g. 'SIM [SIM] - Synthetic SIM'."""
    parts = [ex.get("name") or ex.get("type") or f"extraction {ex.get('id')}"]
    if ex.get("type") and ex.get("type") != parts[0]:
        parts.append(f"[{ex['type']}]")
    device = ex.get("fullName") or ex.get("deviceName")
    if device and device != parts[0]:
        parts.append(f"- {device}")
    return " ".join(parts)


def plan_device(extractions: dict, entries: list, device_id: str, label: str | None) -> dict:
    """The one ARCA device of a UFDR (Kalinko 2026-12-21: one UFDR = one device). Identifiers: every Device Info
    entry of every extraction, as stored; names that repeat (e.g. ICCID) get their values joined."""
    ids: dict[str, str] = {}
    for name, value, _src in entries:
        if name:
            ids[name] = f"{ids[name]}, {value}" if name in ids and value not in ids[name].split(", ") else value
    labels = [describe_extraction(ex) for ex in extractions.values()]
    return {"device_id": device_id, "label": label or (" + ".join(labels) if labels else None),
            "identifiers": ids or None}


class SourceError(Exception):
    """Neither report.xml nor database.db can be read."""


def open_source(ufdr: Path, source: str = "auto", temp_dir=None, progress=print):
    """(source object, 'database.db' or 'report.xml', notes). auto: the database if it is there and readable,
    otherwise report.xml, with the reason shown and logged. The two are never mixed for the models."""
    notes: list[tuple[str, str]] = []
    if source in ("auto", "db"):
        try:
            return DbSource(ufdr, temp_dir, header_from_xml=True), "database.db", notes
        except (DbUnreadable, OSError, KeyError, ValueError) as e:
            if source == "db":
                raise SourceError(f"database.db cannot be read: {e}") from e
            msg = f"database.db not used ({e}); reading report.xml instead"
            progress(msg)
            notes.append(("warning", msg))
    try:
        return UfdrSource(ufdr), "report.xml", notes
    except (ValueError, KeyError, OSError) as e:
        raise SourceError(f"neither database.db nor report.xml can be read: {e}") from e


def import_ufdr(ufdr: Path, out: Path, schemas: Path, files: str = "all", validate: bool = False, index: bool = True,
                title: str | None = None, operator: str | None = None,
                device_id: str = "dev-01", device_label: str | None = None, workers: int = 0, progress=print,
                evidence_ref: str | None = None, source: str = "auto", temp_dir=None,
                sel: selection.Selection | None = None) -> dict:
    t0 = time.time()
    sel = sel or selection.Selection()
    src, read_from, source_notes = open_source(ufdr, source, temp_dir, progress)
    try:
        return _import(src, read_from, source_notes, t0, ufdr, out, schemas, files, validate, index, title, operator,
                       device_id, device_label, workers, progress, evidence_ref, temp_dir, sel)
    finally:
        if isinstance(src, DbSource):
            src.close()


def _import(src, read_from, source_notes, t0, ufdr, out, schemas, files, validate, index, title, operator,
            device_id, device_label, workers, progress, evidence_ref, temp_dir, sel) -> dict:
    size = ufdr.stat().st_size
    progress(f"hashing input ({size / 1e9:.2f} GB)")
    ufdr_sha = sha256_file(ufdr)
    t_hash = time.time() - t0
    entries, dev_source = src.device_info()
    device = plan_device(src.extractions, entries, device_id, device_label)
    case = {}
    for name, value in src.case_info:   # names can repeat; values joined
        if name and value:
            case[name] = f"{case[name]}, {value}" if name in case else value
    # the operator's value wins; otherwise the evidence number the UFDR carries
    ref = evidence_ref or next((case[k] for k in case if k.strip().lower() in EVIDENCE_FIELDS), None)
    if ref:
        device["evidence_ref"] = ref
    for name, value in case.items():   # kept as stored, e.g. x-ufed.case.case_number
        key = re.sub(r"[^a-z0-9_]+", "_", name.strip().lower()).strip("_")
        if key:
            device["x-ufed.case." + key] = value
    stats = {"read_from": read_from, "hash_s": round(t_hash, 1), "files_tagged": 0, "files_without_content": 0,
             "deferred": 0, "duplicates_skipped": 0}
    # report.xml: the messages of one chat are buffered in a file next to the output (evidence), not in the system
    # temp folder; closing the generator deletes it, also after an error.
    events = src.events(Path(out).resolve().parent) if isinstance(src, UfdrSource) else src.events()
    with closing(events), tempfile.TemporaryDirectory(prefix="ufdr-", dir=temp_dir) as tmp, PackageWriter(
            out, schemas, title=title or f"UFDR import {ufdr.name}", plugin=PLUGIN,
            tool={"name": "Cellebrite UFDR", "version": src.project.get("reportVersion")}, host=HOST,
            inputs=[{"name": ufdr.name, "size": size, "sha256": ufdr_sha, "md5": None, "sha1": None}],
            devices=[device], operator=operator, validate=validate, index=index,
            workers=workers, selection=sel) as w:
        w.log("info", f"models and files read from {read_from}")
        lazy = sel.active   # decide first, store afterwards
        if lazy:
            msg = "selection: only files of the records taken are stored; --files has no effect"
            progress(msg)
            w.log("info", msg)
        for level, msg in source_notes:
            w.log(level, msg)
        w.log("info", f"device info from {dev_source}: {len(entries)} entries")
        w.log("info", f"{len(src.extractions)} extraction(s), one device {device_id}; extraction ids stay in "
                      "x-ufed.extraction_id")
        table = FileTable(Path(tmp) / "files.sqlite")
        deferred_path = Path(tmp) / "deferred.jsonl"
        deferred = open(deferred_path, "w", encoding="utf-8")

        def store(file_id, local_path, line_json):
            line = json.loads(line_json)
            mime = None
            sha = w.add_file(lambda: src.open_member(local_path), src.member_size(local_path), mime)
            line.update(sha256=sha, size=src.member_size(local_path))
            w.add_file_name(line)
            table.set_sha(file_id, sha)
            return sha

        pending: dict[str, tuple[str, str, str]] = {}   # placeholder -> (file id, path in the UFDR, files.jsonl line)

        def later(fid, local_path, line_json):
            """Placeholder for a file that is stored only when a record that refers to it is taken."""
            token = PENDING + fid
            pending.setdefault(token, (fid, local_path, line_json))
            return token

        def materialize(token):
            fid, local_path, line_json = pending[token]
            row = table.get(fid)
            if row and row[3]:
                return row[3]
            if not row:
                table.add(fid, local_path.replace("\\", "/"), line_json, None)
            return store(fid, local_path, line_json)

        def resolve(file_id, local_path):
            row = table.get(file_id, local_path)
            if row:
                fid, lp, line_json, sha = row
                if sha:
                    return sha
                if lp and src.has_member(lp):
                    return later(fid, lp, line_json) if lazy else store(fid, lp, line_json)
                return None
            if file_id and not src.tagged_files_done:
                raise LookupError(file_id)          # tagged file may still follow: defer the model
            if local_path and src.has_member(local_path):   # attachment content that is not a tagged file
                fid = "attachment:" + local_path
                line = {"name": os.path.basename(local_path.replace("\\", "/")), "original_path": None,
                        "locator": f"local_path={local_path}", "x-ufed.local_path": local_path}
                if lazy:
                    return later(fid, local_path, json.dumps(line))
                table.add(fid, local_path.replace("\\", "/"), json.dumps(line), None)
                return store(fid, local_path, json.dumps(line))
            return None

        def take_files(rec):
            """Store the files of a taken record and put their sha256 in place of the placeholders."""
            out, seen = [], set()
            for f in rec.get("files") or ():
                sha = f["sha256"]
                if sha.startswith(PENDING):
                    sha = materialize(sha)
                if (sha, f["role"]) not in seen:   # two placeholders can be the same content
                    seen.add((sha, f["role"]))
                    out.append(dict(f, sha256=sha))
            rec["files"] = out

        def describe(file_id):
            """Name and device path of a tagged file without content, for missing_files."""
            row = table.get(file_id)
            if not row or row[3]:
                return None
            line = json.loads(row[2])
            return {"name": line.get("name"), "original_path": line.get("original_path")}

        mapper = Mapper(resolve, describe)
        counts = {}
        demoted: dict[str, int] = {}
        demoted_models: dict[str, int] = {}   # "<UFED model type>: <reason>" -> count
        table.db.execute("CREATE TABLE seen (locator TEXT PRIMARY KEY)")
        prov = {"x-ufed.read_from": read_from}

        def emit(rec):
            """Write one record; a model listed twice (report.xml lists chat messages in the chat and at top level,
            sauce.py) gives one record, because both have the same locator and so the same record id."""
            if table.db.execute("INSERT OR IGNORE INTO seen VALUES (?)", (rec["locator"],)).rowcount == 0:
                stats["duplicates_skipped"] += 1
                return
            intended = rec["type"]
            rec = checked(rec, demoted)
            if rec["type"] != intended:   # counted per UFED model type and reason for the log
                key = f"{rec['attrs'].get('x-ufed.model_type')}: {rec['attrs']['x-arca-tools.not_mapped_because']}"
                demoted_models[key] = demoted_models.get(key, 0) + 1
            if not sel.matches(rec):
                return
            if lazy:
                take_files(rec)
            w.add_record(rec, prov)
            counts[rec["type"]] = counts.get(rec["type"], 0) + 1
        media_stats: dict[str, int] = {}        # media records per media_kind
        media_no_content: dict[str, int] = {}   # tagged media files without content (no record possible)
        last = time.time()
        for kind, item, ctx in events:
            if kind == "file":
                stats["files_tagged"] += 1
                local = item["items"].get("Local Path")
                fid = item["attrs"].get("id")
                line_json = json.dumps(file_line(item))
                mkind = media_kind(item)
                if local and src.has_member(local):
                    table.add(fid, local.replace("\\", "/"), line_json, None)
                    sha = None
                    if lazy:   # stored only if its media record is taken (or a taken record refers to it)
                        if mkind:
                            emit(mapper.media(item, later(fid, local, line_json)))
                            media_stats[mkind] = media_stats.get(mkind, 0) + 1
                        continue
                    if files == "all" or mkind:   # a media record refers to its file, so it is always stored
                        table.flush()
                        sha = store(fid, local, line_json)
                    if mkind:
                        emit(mapper.media(item, sha))
                        media_stats[mkind] = media_stats.get(mkind, 0) + 1
                else:   # kept so that an attachment pointing to it can name it in missing_files
                    stats["files_without_content"] += 1
                    table.add(fid, None, line_json, None)
                    if mkind:
                        media_no_content[mkind] = media_no_content.get(mkind, 0) + 1
                continue
            try:
                recs = list(mapper.records(kind, item, ctx))
            except LookupError:
                stats["deferred"] += 1
                deferred.write(json.dumps([kind, item, ctx and {"attrs": ctx["attrs"], "fields": ctx["fields"]}]) + "\n")
                continue
            for rec in recs:
                emit(rec)
            if time.time() - last > 10:
                last = time.time()
                progress(f"{w.n_records} records, {w.n_files} files, {w.n_rejected} rejected")
        deferred.close()
        with open(deferred_path, encoding="utf-8") as fh:   # models that referred to files listed after them
            for line in fh:
                kind, item, ctx = json.loads(line)
                for rec in mapper.records(kind, item, ctx):
                    emit(rec)
        if stats["duplicates_skipped"]:
            w.log("info", f"{stats['duplicates_skipped']} model(s) listed more than once: one record each")
        if isinstance(src, DbSource):
            for level, msg in src.summary_notes():
                w.log(level, msg)
            stats["db"] = {"unknown_codes": len(src.unknown_codes), "db_only_values": dict(src.db_only),
                           "tables_not_read": dict(src.not_read),
                           "messages_without_chat_row": src.counts.get("messages without chat row", 0)}
        for key, n in sorted(demoted_models.items()):
            model_type, reason = key.split(": ", 1)
            w.log("warning", f"{n} {model_type} record(s) kept as other: {reason}")
        for reason, n in sorted(mapper.missing.items()):
            w.log("info", f"{n} missing file(s) listed, reason {reason}")
        for kind_, n in sorted(media_no_content.items()):
            w.log("info", f"{n} tagged {kind_} file(s) without content: no media record")
        stats.update(media_records=media_stats, media_without_content=media_no_content)
        for msg in mapper.warnings[:1000]:
            w.log("warning", msg)
        if len(mapper.warnings) > 1000:
            w.log("warning", f"{len(mapper.warnings) - 1000} more attachment warnings not logged")
        if stats["files_without_content"]:
            w.log("info", f"{stats['files_without_content']} tagged files have no content in the UFDR")
        t_commit = time.time()
    stats.update(device=device_id, extractions=len(src.extractions))
    stats["selection"] = sel.report()
    stats.update(records=w.n_records, rejected=w.n_rejected, files_stored=w.n_files, mapped_by_type=counts,
                 kept_as_other=demoted_models, missing_files=mapper.missing, report_version=src.project.get("reportVersion"))
    stats["commit_s"] = round(time.time() - t_commit, 1)
    stats["total_s"] = round(time.time() - t0, 1)
    return stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Cellebrite UFDR -> ARCA v0.1 package")
    ap.add_argument("ufdr", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--schemas", type=Path, required=True, help="<arca-spec>/schemas/0.1")
    ap.add_argument("--files", choices=["all", "referenced"], default="all")
    ap.add_argument("--validate", action="store_true",
                    help="validate every record against the JSON Schemas at commit (optional, spec 8.5; "
                         "otherwise check the package afterwards with arca-validate)")
    ap.add_argument("--no-index", action="store_true", help="do not write the optional position index index.sqlite (spec 5.1)")
    ap.add_argument("--workers", type=int, default=None,
                    help="worker processes for host fields and validation; default: CPUs minus one with --validate, "
                         "else 0 (without validation the transfer to workers costs more than it saves)")
    ap.add_argument("--title")
    ap.add_argument("--operator")
    ap.add_argument("--device-id", default="dev-01")
    ap.add_argument("--device-label")
    ap.add_argument("--evidence-ref", help="exhibit number of the device; default: 'Evidence number' of the UFDR")
    ap.add_argument("--source", choices=["auto", "db", "xml"], default="auto",
                    help="where models and files are read from: DbData/database.db (db), report.xml (xml), or the "
                         "database if it is there and readable, else report.xml (auto, default)")
    ap.add_argument("--temp-dir", type=Path,
                    help="folder for temporary files (the database copy holds evidence; it is deleted afterwards)")
    selection.add_arguments(ap)
    a = ap.parse_args(argv)
    try:
        sel = selection.Selection.from_args(a)
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    try:
        stats = import_ufdr(a.ufdr, a.out, a.schemas, a.files, a.validate, not a.no_index, a.title,
                            a.operator, a.device_id, a.device_label,
                            a.workers if a.workers is not None else (max(0, (os.cpu_count() or 1) - 1) if a.validate else 0),
                            evidence_ref=a.evidence_ref, source=a.source, temp_dir=a.temp_dir, sel=sel)
    except SourceError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(stats, indent=2))
    for line in sel.report():
        print(line, file=sys.stderr)
    return 1 if sel.not_found() else 0


if __name__ == "__main__":
    sys.exit(main())
