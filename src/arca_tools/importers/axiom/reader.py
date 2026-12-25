# SPDX-License-Identifier: Apache-2.0
"""Read access to one AXIOM case: Case.mfdb and its <case id>.attachments files.

Structure (AXIOM 10.6.0.51501, case schema 5.22, checked on a real case and its portable case, 2026-12-25; table and
column names also in github.com/oneezeeroo/AXIOM-Headless-Forensics-Scripts, README, MIT):
- A hit is a row of scan_artifact_hit (hit_id, scan_id, artifact_version_id, artifact_version_record_id). Its
  artifact: artifact_version (artifact_name) -> artifact_version_group -> artifact_group (group_name).
- Fields: fragment_definition (name in the language of the user interface, data_type String, Integer, Float, DateTime,
  List, Attachment) with a language-free key fragment_categorization -> fragment_content_type (e.g.
  PersonSenderIdentifier, SentDateTime, Url). The same content type name can appear under several ids.
- Values: hit_fragment_string / _int / _float / _date (unix_timestamp_ms, formatted_value), per hit and field. A List is
  a JSON array in hit_fragment_string. An Attachment field has a string row whose value is the MIME type; its content
  is in <case id>.attachments: segment_map (hit_fragment_id, segment_id, sequence, size) and segment (content), the
  parts joined in the order of sequence.
- Where a hit was found: hit_location (location_value such as "Table: calls(_id: 7)", "File Offset N", "n/a"; hit_type;
  deleted_source_file) -> source (root_source_id) -> source_path. The device: a root source is listed in
  source_evidence (one row per evidence item).
- hit_fragment_location (hit_fragment_id, hit_location_id) ties single fields of some artifacts to one of the hit's
  locations: for a WhatsApp message the Attachment field to the picture's own file ("n/a"); _thumbnail has none.
- A full case and its portable case have the same tables and the same hit ids; the portable case keeps its files in a
  subfolder "Case Files". Both can be given as the folder or as the path of Case.mfdb.

The case is only read. Case.mfdb and the .attachments files are opened with mode=ro, so that SQLite applies their
-wal files (AXIOM leaves non-empty -wal files after a clean close); for this, SQLite writes to the -shm files next to
them. With temp_dir the files and their -wal files are copied there first and read from the copy; the copy is deleted
when the case is closed, also after an error.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field as dc_field
from pathlib import Path

DB_NAME = "Case.mfdb"
KNOWN_SCHEMAS = {(5, 22)}            # case_schema_version, case_schema_minor_version checked on real cases
EXTERNAL = b"EXTERNAL"               # full case: content not copied into the case (seen 2026-12-25)


@dataclass(frozen=True)
class FieldDef:
    id: str
    name: str
    data_type: str
    content_types: frozenset
    sort: int


@dataclass(frozen=True)
class ArtifactVersion:
    id: str
    name: str
    group: str | None
    record_id: int | None


@dataclass
class Fragment:
    id: int
    field: FieldDef
    value: object                    # str / int / float; for DateTime the unix_timestamp_ms
    formatted: str | None = None     # DateTime: formatted_value as stored
    location_ids: list = dc_field(default_factory=list)   # hit_location_id of the locations tied to this field


@dataclass
class Hit:
    id: int
    scan_id: int
    artifact: ArtifactVersion
    fragments: list
    locations: list
    media_category: dict | None
    hit_hash: str | None

    def by_type(self, *content_types) -> list[Fragment]:
        return [f for f in self.fragments if f.field.content_types & set(content_types)]

    def by_name(self, *names) -> list[Fragment]:
        return [f for f in self.fragments if f.field.name in names]

    def own_file(self, fr: Fragment) -> str | None:
        """Path of the file an Attachment field came from: the one whole file ("n/a") AXIOM ties to this field, else
        None. A location inside a file (a table row) is no path of the attachment itself."""
        paths = {loc["source_path"] for loc in self.locations if loc["hit_location_id"] in fr.location_ids
                 and loc["location_value"] == "n/a" and loc["source_path"]}
        return paths.pop() if len(paths) == 1 else None


def list_value(value) -> list:
    """Elements of a List field (JSON array text); a value that is no JSON array is one element."""
    if value is None:
        return []
    if isinstance(value, str) and value.startswith("["):
        try:
            items = json.loads(value)
            if isinstance(items, list):
                return [str(v) for v in items if v not in (None, "")]
        except ValueError:
            pass
    return [str(value)] if str(value).strip() else []


class AxiomCase:
    def __init__(self, path: Path, temp_dir: Path | None = None, allow_unknown_schema: bool = False):
        path = Path(path)
        folder = path.parent if path.is_file() else path
        if not (folder / DB_NAME).is_file() and (folder / "Case Files" / DB_NAME).is_file():
            folder = folder / "Case Files"
        self.folder = folder
        self.db_path = folder / DB_NAME
        if not self.db_path.is_file():
            raise FileNotFoundError(f"{DB_NAME} not found in {path}")
        self.att_paths = sorted(folder.glob("*.attachments"))
        self.tmp = None
        try:
            read_db, read_att = self.db_path, self.att_paths
            if temp_dir is not None:
                self.tmp = Path(tempfile.mkdtemp(prefix="arca-axiom-", dir=temp_dir))
                read_db = self._copy(self.db_path)
                read_att = [self._copy(p) for p in self.att_paths]
            self.db = self._open(read_db)
            self.att = [self._open(p) for p in read_att]
            self._load()
            if self.schema not in KNOWN_SCHEMAS and not allow_unknown_schema:
                raise RuntimeError(f"case schema {self.schema[0]}.{self.schema[1]} was not checked (known: "
                                   + ", ".join(f"{a}.{b}" for a, b in sorted(KNOWN_SCHEMAS))
                                   + "); use --allow-unknown-schema to read it anyway")
        except BaseException:
            self.close()
            raise

    def _copy(self, p: Path) -> Path:
        for suffix in ("", "-wal"):
            src = p.with_name(p.name + suffix)
            if src.is_file():
                shutil.copyfile(src, self.tmp / src.name)
        return self.tmp / p.name

    @staticmethod
    def _open(p: Path) -> sqlite3.Connection:
        db = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)
        db.text_factory = lambda b: b.decode("utf-8", "replace")
        return db

    def close(self) -> None:
        for db in [getattr(self, "db", None), *getattr(self, "att", [])]:
            if db is not None:
                db.close()
        self.db, self.att = None, []
        if self.tmp is not None:
            shutil.rmtree(self.tmp, ignore_errors=True)
            self.tmp = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    # ------------------------------------------------------------------ metadata
    def _load(self) -> None:
        db = self.db
        settings = dict(db.execute("SELECT setting_name, setting_value FROM db_setting"))
        try:
            self.schema = (int(settings.get("case_schema_version")), int(settings.get("case_schema_minor_version")))
        except (TypeError, ValueError):
            self.schema = (None, None)
        self.settings = settings
        product = db.execute("SELECT * FROM product_config").fetchone() if self._has("product_config") else None
        self.tool = {"name": product[1] if product else "AXIOM", "version": product[2] if product else None}
        case = db.execute("SELECT case_info_id, case_number, case_name FROM case_info").fetchone()
        self.case = {"id": case[0], "number": case[1], "name": case[2]} if case else {}
        groups = dict(db.execute("SELECT vg.artifact_version_id, g.group_name FROM artifact_version_group vg "
                                 "JOIN artifact_group g ON g.artifact_group_id = vg.artifact_group_id"))
        self.artifacts = {r[0]: ArtifactVersion(r[0], r[1], groups.get(r[0]), r[2]) for r in db.execute(
            "SELECT artifact_version_id, artifact_name, artifact_version_record_id FROM artifact_version")}
        ctypes: dict[str, set] = {}
        for fid, ct in db.execute("SELECT fc.fragment_definition_id, t.fragment_content_type FROM "
                                  "fragment_categorization fc JOIN fragment_content_type t "
                                  "ON t.fragment_content_type_id = fc.fragment_content_type_id"):
            ctypes.setdefault(fid, set()).add(ct)
        self.fields = {r[0]: FieldDef(r[0], r[1], r[2], frozenset(ctypes.get(r[0], ())), r[3]) for r in db.execute(
            "SELECT fragment_definition_id, name, data_type, sort_order FROM fragment_definition")}
        self.fields_of: dict[str, list[FieldDef]] = {}
        for fid, av in db.execute("SELECT fragment_definition_id, artifact_version_id FROM fragment_definition"):
            self.fields_of.setdefault(av, []).append(self.fields[fid])
        for fl in self.fields_of.values():
            fl.sort(key=lambda d: d.sort)
        self.evidence = [{"source_evidence_id": r[0], "source_id": r[1], "number": r[2], "location": r[3]}
                         for r in db.execute("SELECT source_evidence_id, source_id, source_evidence_number, "
                                             "evidence_location FROM source_evidence ORDER BY rowid")]

    def _has(self, table: str) -> bool:
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() \
            is not None

    def count_hits(self) -> int:
        return self.db.execute("SELECT count(*) FROM scan_artifact_hit").fetchone()[0]

    # ------------------------------------------------------------------ hits
    def hits(self, artifact_versions: set | None = None):
        """Every hit in hit_id order with its fragments, locations, media category and hash. Values are read with one
        cursor per table in hit_id order and merged, so memory stays flat."""
        db = self.db
        q = {
            "s": "SELECT hit_id, hit_fragment_id, fragment_definition_id, value, NULL FROM hit_fragment_string",
            "i": "SELECT hit_id, hit_fragment_id, fragment_definition_id, value, NULL FROM hit_fragment_int",
            "f": "SELECT hit_id, hit_fragment_id, fragment_definition_id, value, NULL FROM hit_fragment_float",
            "d": "SELECT hit_id, hit_fragment_id, fragment_definition_id, unix_timestamp_ms, formatted_value "
                 "FROM hit_fragment_date",
            "l": "SELECT hl.hit_id, hl.hit_location_id, hl.source_id, hl.location_value, hl.sort_order, hl.hit_type, "
                 "hl.deleted_source_file, s.root_source_id, sp.source_path FROM hit_location hl "
                 "LEFT JOIN source s ON s.source_id = hl.source_id "
                 "LEFT JOIN source_path sp ON sp.source_id = hl.source_id",
            "m": "SELECT hit_id, md5, sha1, media_category_id, project_vic_hash_metadata_id FROM hit_media_category",
            "h": "SELECT hit_id, hash FROM hit_hash",
        }
        if self._has("hit_fragment_location"):
            q["fl"] = ("SELECT hl.hit_id, fl.hit_fragment_id, fl.hit_location_id FROM hit_fragment_location fl "
                       "JOIN hit_location hl ON hl.hit_location_id = fl.hit_location_id")
        cursors = {k: _Peek(db.execute(sql + " ORDER BY hit_id")) for k, sql in q.items()}
        for hit_id, scan_id, av_id, _ in db.execute("SELECT hit_id, scan_id, artifact_version_id, "
                                                    "artifact_version_record_id FROM scan_artifact_hit "
                                                    "ORDER BY hit_id"):
            rows = {k: c.take(hit_id) for k, c in cursors.items()}
            if artifact_versions is not None and av_id not in artifact_versions:
                yield None, self.artifacts.get(av_id)
                continue
            frags, tied = [], {}
            for _, frag_id, loc_id in rows.get("fl", ()):
                tied.setdefault(frag_id, []).append(loc_id)
            for k in "sifd":
                for _, frag_id, fdef, value, formatted in rows[k]:
                    field = self.fields.get(fdef) or FieldDef(fdef, fdef, "unknown", frozenset(), 1 << 30)
                    frags.append(Fragment(frag_id, field, value, formatted, sorted(tied.get(frag_id, ()))))
            frags.sort(key=lambda fr: (fr.field.sort, fr.id))
            locs = [{"hit_location_id": r[1], "source_id": r[2], "location_value": r[3], "sort_order": r[4],
                     "hit_type": r[5], "deleted_source_file": r[6], "root_source_id": r[7], "source_path": r[8]}
                    for r in sorted(rows["l"], key=lambda r: (r[4], r[1]))]
            mc = rows["m"][0] if rows["m"] else None
            media = {"md5": mc[1], "sha1": mc[2], "media_category_id": mc[3],
                     "project_vic_hash_metadata_id": mc[4]} if mc else None
            art = self.artifacts.get(av_id) or ArtifactVersion(av_id, av_id, None, None)
            yield Hit(hit_id, scan_id, art, frags, locs, media, rows["h"][0][1] if rows["h"] else None), art

    # ------------------------------------------------------------------ attachments
    def segments(self, fragment_id: int):
        """(connection, [(segment_id, size)]) of an attachment, or (None, None) if no .attachments file maps it, or
        (connection, None) if its segments are incomplete (a gap in sequence or a segment row missing)."""
        for db in self.att:
            rows = db.execute("SELECT m.segment_id, m.sequence, m.size, s.segment_id IS NOT NULL FROM segment_map m "
                              "LEFT JOIN segment s ON s.segment_id = m.segment_id WHERE m.hit_fragment_id = ? "
                              "ORDER BY m.sequence", (fragment_id,)).fetchall()
            if not rows:
                continue
            if [r[1] for r in rows] != list(range(rows[0][1], rows[0][1] + len(rows))) or not all(r[3] for r in rows):
                return db, None
            return db, [(r[0], r[2]) for r in rows]
        return None, None

    def attachment(self, fragment_id: int) -> tuple[str, object]:
        """('ok', (connection, segments, size)), ('external', None), ('incomplete', None) or ('absent', None)."""
        db, segs = self.segments(fragment_id)
        if db is None:
            return "absent", None
        if segs is None:
            return "incomplete", None
        size = sum(s for _, s in segs)
        if size == len(EXTERNAL) and len(segs) == 1:
            content = db.execute("SELECT content FROM segment WHERE segment_id = ?", (segs[0][0],)).fetchone()[0]
            if bytes(content) == EXTERNAL:
                return "external", None
        return "ok", (db, segs, size)


class SegmentStream:
    """File-like reader over the segments of one attachment, one segment in memory at a time."""

    def __init__(self, db: sqlite3.Connection, segments: list):
        self.db, self.ids, self.buf, self.pos = db, [s for s, _ in segments], b"", 0

    def read(self, n: int = -1) -> bytes:
        out = bytearray()
        while n < 0 or len(out) < n:
            if self.pos >= len(self.buf):
                if not self.ids:
                    break
                self.buf = bytes(self.db.execute("SELECT content FROM segment WHERE segment_id = ?",
                                                 (self.ids.pop(0),)).fetchone()[0])
                self.pos = 0
                continue
            take = len(self.buf) - self.pos if n < 0 else min(n - len(out), len(self.buf) - self.pos)
            out += self.buf[self.pos:self.pos + take]
            self.pos += take
        return bytes(out)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Peek:
    """Rows of a cursor ordered by hit_id, taken hit by hit."""

    def __init__(self, cursor):
        self.cur, self.row = cursor, next(cursor, None)

    def take(self, hit_id: int) -> list:
        out = []
        while self.row is not None and self.row[0] < hit_id:   # rows of a hit id that is not in scan_artifact_hit
            self.row = next(self.cur, None)
        while self.row is not None and self.row[0] == hit_id:
            out.append(self.row)
            self.row = next(self.cur, None)
        return out
