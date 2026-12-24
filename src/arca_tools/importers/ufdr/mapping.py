# SPDX-License-Identifier: Apache-2.0
"""UFED models (generic Model dicts from arca_tools.importers.ufdr.reader) -> ARCA v0.1 records (spec 8.4 importer output).

The mapping only reads Model dicts, so it does not care whether they came from report.xml or from the
PostgreSQL database of a newer UFDR. Every model is kept complete in `raw`.

Mapping rules (documented per spec 5.2; "as stored" values are kept under x-ufed.*):

message (InstantMessage, standalone or inside a Chat)
- text = Body. Times: TimeStamp -> role `message` (the model does not say whether it is the sent or received
  time; no guessing, spec 5.4), DateRead -> read, DateDelivered -> delivered, DateDeleted -> deleted.
- direction: From party IsPhoneOwner True -> outgoing, False -> incoming; else the field FromIsOwner the
  same way; else unknown. Both are statements of the tool, not inferences of the importer.
- parties: From -> from, To -> to; kind from the value (phone, email, else handle); display_name = Name;
  is_self = IsPhoneOwner (True/False, else null).
- thread: id = Chat field Id if read before the messages, else the Chat model id; label = Chat Name;
  is_group stays null (ChatType kept as x-ufed.chat_type).
- service = Source in lowercase; status from Status (Read, Sent, Delivered, Failed, Pending, Draft; else
  unknown); deleted from the model attribute deleted_state (Deleted -> true, Intact -> false, else null);
  source_message_id = Identifier.
- files: every Attachment with file_id (tagged file) or attachment_extracted_path -> role attachment.
call
- times: TimeStamp -> role x-ufed.timestamp. Whether UFED's TimeStamp of a call is its start is not
  documented in the sources checked, so it is not mapped to `start`.
- direction: Direction Incoming/Outgoing, else unknown. duration_s from Duration ([d.]hh:mm:ss[.f]).
- parties: Parties by Role (From -> from, To -> to, else participant), is_self = IsPhoneOwner.
- media: VideoCall True -> video, False -> audio, else null. status from the field Status (real report.xml 8.5;
  older files: Type): Missed/Rejected/Blocked -> same, Established -> answered, every other word (Voicemail,
  Unknown, NotEstablishedUnknownReason, ...) -> unknown, no field -> null (kept as x-ufed.call_status and
  x-ufed.call_type).

deleted (all types) from the model attribute deleted_state: Deleted -> true, Intact -> false; Unknown, Trash
and every other value -> null. Trash (an item in the app's trash) is not counted as deleted; the value stays in
x-ufed.deleted_state.
contact
- name = Name; Entries (PhoneNumber, EMailAddress, UserID, WebAddress) -> parties with role contact;
  times TimeCreated -> created, TimeModified -> modified, TimeContacted -> last_contacted.
location
- latitude/longitude from Position (Coordinate). TimeStamp -> role x-ufed.timestamp (same reason as
  call), EndTime -> end. label = Name, else PositionAddress. GpsHorizontalAccuracy kept as
  x-ufed.gps_horizontal_accuracy (unit not documented).
Chat -> one `other` record for the chat itself (participants, times), its messages as above.
everything else -> other, with every TimeStamp field as a time with role x-ufed.<field name in lowercase>.

message kind: text if Body, else media if an attachment is stored, else location if the model has a Position
(shared location), else media if an attachment is missing, else contact if it has SharedContacts. Incomplete items keep their type (spec 5.2):
a message without text, a call without TimeStamp or party, a contact without name, a location without time.
Attachments whose content is not in the UFDR go into missing_files (see Mapper.attachments).

media (tagged files)
- One record per tagged file with content whose UFED class (metadata item Tags) is Image, Video, Audio or
  Document, also if the file is an attachment as well. media_kind from the class; files = the file, role self.
- times: EXIFCaptureTime -> captured, Capture Timestamp -> x-ufed.capture_timestamp. Only ISO 8601 with an offset
  gets a utc value. A time without zone (database.db keeps the EXIF local time; report.xml sometimes gives the
  same moment in UTC) is a local time of unknown zone: raw kept, utc empty, tz_assumed unknown. File system times
  stay in files.jsonl.
- width/height = Width/Height, else EXIF pixel dimensions; camera_make/model = EXIFCameraMaker/Model, else Camera
  Vendor/Model; latitude/longitude = Associated Location Latitude/Longitude; deleted from the deleted attribute.
- Every other metadata item of the file entry as x-ufed.meta.<name in lowercase>.
Files of other classes (databases, applications, text, ...) and tagged files without content get no record.

Timestamps: encoding iso8601, raw = the text as stored, utc computed here from the offset in the text
(spec 6.3 says the host computes it; this importer plays both roles).
"""
from __future__ import annotations

import datetime
import re

from arca_tools.importers.common import missing_file

# 0.2.0: neutral locators model=<id> / file=<id> for both sources (record ids changed, spec 6.2)
PLUGIN = {"name": "ufdr-importer", "version": "0.2.0"}
TZ_RE = re.compile(r"(Z|[+-]\d{2}:\d{2})$")
DUR_RE = re.compile(r"^(?:(\d+)\.)?(\d{1,2}):(\d{2}):(\d{2})(?:\.(\d+))?$")
PHONE_RE = re.compile(r"^\+?[\d\s()./-]{5,}$")
MSG_STATUS = {"read": "read", "sent": "sent", "delivered": "delivered", "failed": "failed", "pending": "pending",
              "draft": "draft"}
# UFED call Status (real report.xml 8.5: Voicemail, Missed, Established, Rejected, Unknown,
# NotEstablishedUnknownReason). Established = the connection was set up -> answered. Every other word
# (Voicemail, NotEstablishedUnknownReason, ...) -> unknown, never missed; no field -> null. The word stays in
# x-ufed.call_status.
CALL_STATUS = {"missed": "missed", "rejected": "rejected", "blocked": "blocked", "established": "answered"}
# Contact entry model types (real report.xml 8.5: EmailAddress; EMailAddress as in UFEDLib is accepted too)
ENTRY_TYPES = {"PhoneNumber", "EmailAddress", "EMailAddress", "UserID", "WebAddress"}
ENTRY_KINDS = {"PhoneNumber": "phone", "EmailAddress": "email", "EMailAddress": "email", "UserID": "user_id"}


def utc(text: str | None, assume_utc: bool = False) -> str | None:
    """UTC of an ISO 8601 text; a text without offset only with assume_utc (database values are UTC)."""
    if not text or not (TZ_RE.search(text) or assume_utc):
        return None
    try:
        dt = datetime.datetime.fromisoformat(text.strip().replace(" ", "T", 1).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    dt = dt.astimezone(datetime.timezone.utc)
    frac = f".{dt.microsecond // 1000:03d}" if dt.microsecond else ""
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + frac + "Z"


def tstamp(role: str, text: str, assume_utc: bool = False) -> dict:
    """Timestamp object. report.xml: ISO 8601 with offset. database.db (assume_utc): 'YYYY-MM-DD HH:MM:SS[.f]',
    timestamp without time zone in UTC (sauce.py, crush ufdr.py; same moments as report.xml, checked by id);
    PostgreSQL drops trailing zeros of the fraction, so the precision is not stated."""
    if assume_utc and not TZ_RE.search(text):
        return {"role": role, "raw": text, "encoding": "iso8601", "utc": utc(text, True), "tz_assumed": "UTC",
                "precision": None, "source_note": "database.db timestamp without time zone, UTC"}
    frac = re.search(r"\.(\d+)", text.split("T")[-1]) if "T" in text else None
    precision = "s" if not frac else ("ms" if len(frac[1]) <= 3 else "us")
    return {"role": role, "raw": text, "encoding": "iso8601", "utc": utc(text),
            "tz_assumed": None if TZ_RE.search(text) else "unknown", "precision": precision, "source_note": None}


def f(m: dict | None, name: str) -> str | None:
    return (m or {}).get("fields", {}).get(name)


def boolean(v: str | None) -> bool | None:
    return {"true": True, "false": False}.get((v or "").lower())


def deleted(m: dict) -> bool | None:
    return {"deleted": True, "intact": False}.get((m["attrs"].get("deleted_state") or "").lower())


def kind_of(value: str) -> str:
    if "@" in value and not value.endswith(("@s.whatsapp.net", "@g.us")):
        return "email"
    if PHONE_RE.match(value):
        return "phone"
    return "handle"


def norm(kind: str, value: str) -> str:
    return re.sub(r"[^\d+]", "", value) if kind == "phone" else value.lower()


def party(role: str, p: dict) -> dict | None:
    value = f(p, "Identifier") or f(p, "Name")
    if not value:
        return None
    kind = kind_of(value) if f(p, "Identifier") else "name"
    return {"role": role, "kind": kind, "value": value, "value_norm": norm(kind, value),
            "display_name": f(p, "Name"), "is_self": boolean(f(p, "IsPhoneOwner"))}


def ufed_common(m: dict) -> dict:
    a = m["attrs"]
    out = {"x-ufed.model_type": m["type"], "x-ufed.model_id": a.get("id"),
           "x-ufed.deleted_state": a.get("deleted_state"), "x-ufed.decoding_confidence": a.get("decoding_confidence"),
           "x-ufed.source_index": a.get("source_index"), "x-ufed.extraction_id": a.get("extractionId")}
    return {k: v for k, v in out.items() if v is not None}


def locator(m: dict) -> str:
    """Neutral locator, the same whether the model was read from report.xml or database.db (same ids, checked on a
    real UFDR), so that a record has the same record_id either way."""
    a = m["attrs"]
    if a.get("id"):
        return f"model={a['id']}"
    return f"model_type={m['type']};source_index={a.get('source_index')}"


def from_db(m: dict | None) -> bool:
    """The model (or file entry) was read from database.db: its times are UTC without offset."""
    return bool(m) and "db" in m


def timed_fields(m: dict, roles: dict[str, str]) -> list[dict]:
    return [tstamp(role, f(m, name), from_db(m)) for name, role in roles.items() if f(m, name)]


# Media records (tagged files). The UFED class of a file is the metadata item 'Tags' of its <file> entry (checked on
# a real report.xml, reportVersion 8.5: values Image, Video, Audio, Document, Text, Database, Application,
# Configuration, Archives, Exchange, Uncategorized). Only the four media classes give a record.
MEDIA_TAGS = {"image": "image", "video": "video", "audio": "audio", "document": "document"}
# Times stated by the media's metadata (EXIF as read by UFED); file system times stay in files.jsonl.
MEDIA_TIMES = {"EXIFCaptureTime": "captured", "Capture Timestamp": "x-ufed.capture_timestamp"}
# Items already in files.jsonl or file system details; not repeated in the media record's attrs.
MEDIA_SKIP_ITEMS = {"Local Path", "MD5", "SHA256", "Tags", "Width", "Height", "EXIFCameraMaker", "EXIFCameraModel",
                    "Camera Vendor", "Camera Model", "Associated Location Latitude", "Associated Location Longitude"}


def media_kind(fd: dict) -> str | None:
    """ARCA media_kind from the UFED class in 'Tags' (several classes may be listed, comma-separated)."""
    for tag in (fd["items"].get("Tags") or "").split(","):
        kind = MEDIA_TAGS.get(tag.strip().lower())
        if kind:
            return kind
    return None


def tstamp_text(role: str, text: str) -> dict:
    """Time from media metadata. ISO 8601 with offset -> as tstamp (utc computed). Without a zone (database.db
    NodesMetaData holds the EXIF local time, e.g. 'DD.MM.YYYY hh:mm:ss'; report.xml has such texts too) the value is
    a local time of unknown zone: raw kept, utc left empty, tz_assumed 'unknown'. Never assumed to be UTC."""
    if TZ_RE.search(text) and utc(text):
        return tstamp(role, text)
    iso = re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?", text.strip())
    return {"role": role, "raw": text, "encoding": "iso8601" if iso else "x-ufed.text", "utc": None,
            "tz_assumed": "unknown", "precision": None,
            "source_note": "local time without zone; not converted to UTC"}


def as_int(v) -> int | None:
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def as_float(v) -> float | None:
    try:
        return float(str(v).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None


class Mapper:
    """Turns models into records. `resolve_file(file_id, local_path)` returns a stored sha256 or None;
    `describe_file(file_id)` returns what the tagged file says about a file without content (name, original_path)
    or None."""

    def __init__(self, resolve_file, describe_file=None):
        self.resolve_file = resolve_file
        self.describe_file = describe_file or (lambda file_id: None)
        self.warnings: list[str] = []
        self.missing: dict[str, int] = {}   # reason -> count of missing_files entries

    def attachments(self, m: dict, role: str = "attachment") -> tuple[list[dict], list[dict]]:
        """(files, missing_files). An attachment whose content is not in the UFDR is a missing file: reason
        not_in_source if it names a file (file_id, extracted path or file name), remote_only if it has only a URL,
        else unknown. Name, MIME type and URL as stated by the attachment model; path from the tagged file."""
        files, missing, seen = [], [], set()
        atts = list(m.get("multi_models", {}).get("Attachments", []))
        if m.get("models", {}).get("Attachment"):
            atts.append(m["models"]["Attachment"])
        for att in atts:
            file_id, extracted = att["attrs"].get("file_id"), f(att, "attachment_extracted_path")
            sha = self.resolve_file(file_id, extracted)
            if sha is not None:
                if sha not in seen:
                    seen.add(sha)
                    files.append({"sha256": sha, "role": role})
                continue
            self.warnings.append(f"attachment {att['attrs'].get('id')} of {m['attrs'].get('id')}: file not in the UFDR")
            tagged = (self.describe_file(file_id) if file_id else None) or {}
            if file_id or extracted or f(att, "Filename"):
                reason = "not_in_source"
            elif f(att, "URL"):
                reason = "remote_only"
            else:
                reason = "unknown"
            self.missing[reason] = self.missing.get(reason, 0) + 1
            missing.append(missing_file(role, reason, name=f(att, "Filename") or tagged.get("name"),
                                        original_path=tagged.get("original_path"), url=f(att, "URL"),
                                        mime=f(att, "ContentType")))
        return files, missing

    def message(self, m: dict, chat: dict | None) -> dict:
        frm = m.get("models", {}).get("From")
        owner = boolean(f(frm, "IsPhoneOwner"))
        if owner is None:
            owner = boolean(f(m, "FromIsOwner"))
        direction = {True: "outgoing", False: "incoming"}.get(owner, "unknown")
        parties = [p for p in [party("from", frm)] if frm] + [party("to", t) for t in m.get("multi_models", {}).get("To", [])]
        parties = [p for p in parties if p]
        files, missing = self.attachments(m)
        body = f(m, "Body")
        thread = None
        if chat is not None:
            thread = {"id": chat["fields"].get("Id") or chat["attrs"].get("id"),
                      "label": chat["fields"].get("Name"), "is_group": None}
        elif f(m, "ChatId"):
            thread = {"id": f(m, "ChatId"), "label": None, "is_group": None}
        source = f(m, "Source") or (chat or {}).get("fields", {}).get("Source")
        status = f(m, "Status")
        kind = "text" if body else ("media" if files else None)
        if kind is None and m.get("models", {}).get("Position"):
            kind = "location"   # a shared location: the model carries a Position and nothing else to show
        elif kind is None and missing:
            kind = "media"
        elif kind is None and m.get("multi_models", {}).get("SharedContacts"):
            kind = "contact"
        attrs = {"direction": direction, "service": source.lower() if source else None,
                 "kind": kind, "thread": thread,
                 "source_message_id": f(m, "Identifier"),
                 "status": MSG_STATUS.get((status or "").lower(), "unknown" if status else None),
                 "deleted": deleted(m), "subject": f(m, "Subject"),
                 "source_artifact": f"UFED {chat['attrs'].get('type') if chat else m['type']}",
                 **ufed_common(m)}
        for k, v in (("x-ufed.status", status), ("x-ufed.message_type", f(m, "Type")),
                     ("x-ufed.source", source), ("x-ufed.source_application", f(m, "SourceApplication")),
                     ("x-ufed.folder", f(m, "Folder"))):
            if v is not None:
                attrs[k] = v
        if chat is not None:
            attrs["x-ufed.chat_model_id"] = chat["attrs"].get("id")
            if chat["fields"].get("ChatType"):
                attrs["x-ufed.chat_type"] = chat["fields"]["ChatType"]
        raw = m if chat is None else {"model": m, "chat": {"attrs": chat["attrs"], "fields": dict(chat["fields"])}}
        rec = {"type": "message", "locator": locator(m),
               "times": timed_fields(m, {"TimeStamp": "message", "DateRead": "read", "DateDelivered": "delivered",
                                         "DateDeleted": "deleted"}),
               "parties": parties, "text": body, "files": files, "attrs": attrs, "raw": raw}
        if missing:
            rec["missing_files"] = missing
        return rec

    def call(self, m: dict) -> dict:
        d = (f(m, "Direction") or "").lower()
        direction = d if d in ("incoming", "outgoing") else "unknown"
        parties = []
        for p in m.get("multi_models", {}).get("Parties", []):
            role = {"from": "from", "to": "to"}.get((f(p, "Role") or "").lower(), "participant")
            x = party(role, p)
            if x:
                parties.append(x)
        dur = DUR_RE.match(f(m, "Duration") or "")
        duration = None
        if dur:
            duration = int(dur[1] or 0) * 86400 + int(dur[2]) * 3600 + int(dur[3]) * 60 + int(dur[4])
            if dur[5]:
                duration += float("0." + dur[5])
        video = boolean(f(m, "VideoCall"))
        call_status = f(m, "Status") or f(m, "Type")
        attrs = {"direction": direction, "duration_s": duration,
                 "service": f(m, "Source").lower() if f(m, "Source") else None,
                 "status": CALL_STATUS.get(call_status.lower(), "unknown") if call_status else None,
                 "media": {True: "video", False: "audio"}.get(video), "deleted": deleted(m),
                 "source_artifact": "UFED Call", **ufed_common(m)}
        for k, v in (("x-ufed.call_type", f(m, "Type")), ("x-ufed.call_status", f(m, "Status")),
                     ("x-ufed.direction", f(m, "Direction")),
                     ("x-ufed.duration", f(m, "Duration")), ("x-ufed.source", f(m, "Source"))):
            if v is not None:
                attrs[k] = v
        return {"type": "call", "locator": locator(m), "times": timed_fields(m, {"TimeStamp": "x-ufed.timestamp"}),
                "parties": parties, "text": None, "files": [], "attrs": attrs, "raw": m}

    def contact(self, m: dict) -> dict:
        parties = []
        for e in m.get("multi_models", {}).get("Entries", []):
            v = f(e, "Value")
            if not v or e["type"] not in ENTRY_TYPES:
                continue
            kind = ENTRY_KINDS.get(e["type"], "other")
            parties.append({"role": "contact", "kind": kind, "value": v, "value_norm": norm(kind, v),
                            "display_name": f(m, "Name"), "is_self": None})
        attrs = {"name": f(m, "Name"), "account": f(m, "Account"), "deleted": deleted(m),
                 "source_artifact": "UFED Contact", **ufed_common(m)}
        if f(m, "Source"):
            attrs["x-ufed.source"] = f(m, "Source")
        return {"type": "contact", "locator": locator(m),
                "times": timed_fields(m, {"TimeCreated": "created", "TimeModified": "modified",
                                          "TimeContacted": "last_contacted"}),
                "parties": parties, "text": None, "files": [], "attrs": attrs, "raw": m}

    def location(self, m: dict) -> dict | None:
        pos = m.get("models", {}).get("Position")
        try:
            lat, lon = float(f(pos, "Latitude")), float(f(pos, "Longitude"))
        except (TypeError, ValueError):
            return None
        attrs = {"latitude": lat, "longitude": lon, "label": f(m, "Name") or f(m, "PositionAddress"),
                 "deleted": deleted(m), "source_artifact": "UFED Location", **ufed_common(m)}
        for k, v in (("x-ufed.gps_horizontal_accuracy", f(m, "GpsHorizontalAccuracy")), ("x-ufed.source", f(m, "Source")),
                     ("x-ufed.category", f(m, "Category")), ("x-ufed.origin", f(m, "Origin"))):
            if v is not None:
                attrs[k] = v
        return {"type": "location", "locator": locator(m),
                "times": timed_fields(m, {"TimeStamp": "x-ufed.timestamp", "EndTime": "end"}),
                "parties": [], "text": None, "files": [], "attrs": attrs, "raw": m}

    def other(self, m: dict) -> dict:
        roles = {n: "x-ufed." + re.sub(r"[^a-z0-9_.-]", "_", n.lower())
                 for n, t in m.get("field_types", {}).items() if t == "TimeStamp"}
        files, missing = self.attachments(m)
        rec = {"type": "other", "locator": locator(m), "times": timed_fields(m, roles), "parties": [], "text": None,
               "files": files, "attrs": {"source_artifact": f"UFED {m['type']}", **ufed_common(m)}, "raw": m}
        if missing:
            rec["missing_files"] = missing
        return rec

    def media(self, fd: dict, sha: str) -> dict | None:
        """media record for a tagged file with content whose UFED class (see MEDIA_TAGS) is a media class, else
        None. fd is the reader's file dict (attrs, times, items)."""
        kind = media_kind(fd)
        if kind is None:
            return None
        a, items = fd["attrs"], fd["items"]
        times = [tstamp_text(role, items[name]) for name, role in MEDIA_TIMES.items() if items.get(name)]
        attrs = {"media_kind": kind, "mime": None,
                 "width": as_int(items.get("Width") or items.get("ExifEnumPixelXDimension")),
                 "height": as_int(items.get("Height") or items.get("ExifEnumPixelYDimension")),
                 "camera_make": items.get("EXIFCameraMaker") or items.get("Camera Vendor"),
                 "camera_model": items.get("EXIFCameraModel") or items.get("Camera Model"),
                 "deleted": {"deleted": True, "intact": False}.get((a.get("deleted") or "").lower()),
                 "source_artifact": "UFED tagged file"}
        lat, lon = as_float(items.get("Associated Location Latitude")), as_float(items.get("Associated Location Longitude"))
        if lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180:
            attrs.update(latitude=lat, longitude=lon)
        for k, v in (("x-ufed.file_id", a.get("id")), ("x-ufed.extraction_id", a.get("extractionId")),
                     ("x-ufed.tags", items.get("Tags")), ("x-ufed.image_format", a.get("imageFormat")),
                     ("x-ufed.embedded", a.get("embedded")), ("x-ufed.deleted", a.get("deleted")),
                     ("x-ufed.decoded_application", a.get("decodedApplication"))):
            if v is not None:
                attrs[k] = v
        for name, value in items.items():   # the rest of the file entry's metadata, as stored
            if value is None or name in MEDIA_SKIP_ITEMS or name in MEDIA_TIMES:
                continue
            attrs.setdefault("x-ufed.meta." + re.sub(r"[^a-z0-9_.-]", "_", name.lower()), value)
        return {"type": "media", "locator": f"file={a.get('id')}", "times": times, "parties": [],
                "text": None, "files": [{"sha256": sha, "role": "self"}],
                "attrs": {k: v for k, v in attrs.items() if v is not None or k in ("media_kind", "mime")}, "raw": fd}

    def records(self, kind: str, m: dict, ctx: dict | None):
        """Yield records for one reader event. Models in related_models (report.xml <RelatedModels>) become
        records of their own; the parent keeps only their ids (related_model_ids), because database.db has them
        as rows of their own without a link to the parent."""
        related = m.get("related_models") or []
        if related:   # m itself stays unchanged: a deferred model is mapped again later
            m = {**{k: v for k, v in m.items() if k != "related_models"},
                 "related_model_ids": [r["attrs"].get("id") for r in related]}
        yield from self._records(kind, m, ctx)
        for r in related:
            yield from self.records("model", r, None)

    def _records(self, kind: str, m: dict, ctx: dict | None):
        if kind == "message":
            yield self.message(m, ctx)
        elif m["type"] == "InstantMessage":
            yield self.message(m, None)
        elif m["type"] == "Chat":
            msgs = m.get("multi_models", {}).pop("Messages", [])   # messages the reader did not stream
            ctx = {"attrs": m["attrs"], "fields": m["fields"]}
            for msg in msgs:
                yield self.message(msg, ctx)
            yield self.other(m)   # the chat itself (participants, start time), without its messages
        elif m["type"] == "Call":
            yield self.call(m)
        elif m["type"] == "Contact":
            yield self.contact(m)
        elif m["type"] == "Location":
            rec = self.location(m)
            yield rec if rec else self.other(m)
        else:
            yield self.other(m)
