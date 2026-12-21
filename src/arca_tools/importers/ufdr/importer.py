# SPDX-License-Identifier: Apache-2.0
"""Cellebrite UFDR -> ARCA v0.1 package.

Usage: arca-import-ufdr <in.ufdr> <out.arca> --schemas <arca-spec>/schemas/0.1
                               [--files all|referenced] [--validate] [--no-index] [--workers N]
                               [--title TEXT] [--operator NAME] [--device-id ID] [--device-label TEXT]

The UFDR file is only read. Tagged files with content (a 'Local Path' that exists in the ZIP) are stored
byte-identical under their SHA-256 with one files.jsonl line each (original path, file system times, deleted
flag, MD5 as reported). With --files referenced only files that a record refers to are stored.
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
from pathlib import Path

from arca_tools.writer import PackageWriter, sha256_file
from arca_tools.importers.ufdr.mapping import PLUGIN, Mapper, tstamp
from arca_tools.importers.ufdr.reader import UfdrSource

HOST = {"name": "ufdr-importer (standalone host)", "version": "0.1.0"}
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
    a, items = fd["attrs"], fd["items"]
    path = a.get("path")
    local = items.get("Local Path")
    times = []
    for name, value in fd["times"].items():
        if value:
            times.append(tstamp(FILE_TIME_ROLES.get(name, "x-ufed." + re.sub(r"[^a-z0-9_.-]", "_", name.lower())), value))
    md5 = (items.get("MD5") or "").lower()
    line = {"name": os.path.basename(path or (local or "").replace("\\", "/")) or a.get("id") or "unnamed",
            "original_path": path, "mime": None, "md5": md5 if MD5_RE.match(md5) else None, "times": times,
            "deleted": {"deleted": True, "intact": False}.get((a.get("deleted") or "").lower()),
            "locator": f"report.xml;file={a.get('id')}"}
    for k, v in (("x-ufed.fs", a.get("fs")), ("x-ufed.file_id", a.get("id")), ("x-ufed.local_path", local),
                 ("x-ufed.deleted", a.get("deleted")), ("x-ufed.embedded", a.get("embedded"))):
        if v is not None:
            line[k] = v
    return line


def import_ufdr(ufdr: Path, out: Path, schemas: Path, files: str = "all", validate: bool = False, index: bool = True,
                title: str | None = None, operator: str | None = None,
                device_id: str = "dev-01", device_label: str | None = None, workers: int = 0, progress=print) -> dict:
    t0 = time.time()
    src = UfdrSource(ufdr)
    size = ufdr.stat().st_size
    progress(f"hashing input ({size / 1e9:.2f} GB)")
    ufdr_sha = sha256_file(ufdr)
    t_hash = time.time() - t0
    entries, dev_source = src.device_info()
    dev_ids: dict[str, str] = {}
    for k, v in entries:   # names can repeat (e.g. ICCID); values are joined
        dev_ids[k] = f"{dev_ids[k]}, {v}" if k in dev_ids else v
    stats = {"hash_s": round(t_hash, 1), "files_tagged": 0, "files_without_content": 0, "deferred": 0}
    with tempfile.TemporaryDirectory(prefix="ufdr-") as tmp, PackageWriter(
            out, schemas, title=title or f"UFDR import {ufdr.name}", plugin=PLUGIN,
            tool={"name": "Cellebrite UFDR", "version": src.project.get("reportVersion")}, host=HOST,
            inputs=[{"name": ufdr.name, "size": size, "sha256": ufdr_sha, "md5": None, "sha1": None}],
            device=(device_id, device_label, dev_ids or None), operator=operator, validate=validate, index=index,
            workers=workers) as w:
        w.log("info", f"device info from {dev_source}: {len(entries)} entries")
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

        def resolve(file_id, local_path):
            row = table.get(file_id, local_path)
            if row:
                fid, lp, line_json, sha = row
                if sha:
                    return sha
                if lp and src.has_member(lp):
                    return store(fid, lp, line_json)
                return None
            if file_id and not src.tagged_files_done:
                raise LookupError(file_id)          # tagged file may still follow: defer the model
            if local_path and src.has_member(local_path):   # attachment content that is not a tagged file
                fid = "attachment:" + local_path
                line = {"name": os.path.basename(local_path.replace("\\", "/")), "original_path": None,
                        "locator": f"report.xml;local_path={local_path}", "x-ufed.local_path": local_path}
                table.add(fid, local_path.replace("\\", "/"), json.dumps(line), None)
                return store(fid, local_path, json.dumps(line))
            return None

        mapper = Mapper(resolve)
        counts = {}
        last = time.time()
        for kind, item, ctx in src.events():
            if kind == "file":
                stats["files_tagged"] += 1
                local = item["items"].get("Local Path")
                fid = item["attrs"].get("id")
                line_json = json.dumps(file_line(item))
                if local and src.has_member(local):
                    table.add(fid, local.replace("\\", "/"), line_json, None)
                    if files == "all":
                        table.flush()
                        store(fid, local, line_json)
                else:
                    stats["files_without_content"] += 1
                continue
            try:
                recs = list(mapper.records(kind, item, ctx))
            except LookupError:
                stats["deferred"] += 1
                deferred.write(json.dumps([kind, item, ctx and {"attrs": ctx["attrs"], "fields": ctx["fields"]}]) + "\n")
                continue
            for rec in recs:
                w.add_record(rec)
                counts[rec["type"]] = counts.get(rec["type"], 0) + 1
            if time.time() - last > 10:
                last = time.time()
                progress(f"{w.n_records} records, {w.n_files} files, {w.n_rejected} rejected")
        deferred.close()
        with open(deferred_path, encoding="utf-8") as fh:   # models that referred to files listed after them
            for line in fh:
                kind, item, ctx = json.loads(line)
                for rec in mapper.records(kind, item, ctx):
                    w.add_record(rec)
                    counts[rec["type"]] = counts.get(rec["type"], 0) + 1
        for msg in mapper.warnings[:1000]:
            w.log("warning", msg)
        if len(mapper.warnings) > 1000:
            w.log("warning", f"{len(mapper.warnings) - 1000} more attachment warnings not logged")
        if stats["files_without_content"]:
            w.log("info", f"{stats['files_without_content']} tagged files have no content in the UFDR")
        t_commit = time.time()
    stats.update(records=w.n_records, rejected=w.n_rejected, files_stored=w.n_files, mapped_by_type=counts,
                 report_version=src.project.get("reportVersion"))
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
    a = ap.parse_args(argv)
    stats = import_ufdr(a.ufdr, a.out, a.schemas, a.files, a.validate, not a.no_index, a.title,
                        a.operator, a.device_id, a.device_label,
                        a.workers if a.workers is not None else (max(0, (os.cpu_count() or 1) - 1) if a.validate else 0))
    print(json.dumps(stats, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
