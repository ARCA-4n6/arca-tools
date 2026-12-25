# SPDX-License-Identifier: Apache-2.0
"""UFED models (generic Model dicts from arca_tools.importers.ufdr.reader) -> ARCA v0.1 records (spec section 5).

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
- thread: id = Chat field Id, else (no Id field; database.db: Chats.ChatId NULL) the Chat model id; label = Chat
  Name; is_group stays null (ChatType kept as x-ufed.chat_type). The Id is kept as stored: database.db keeps
  control characters that report.xml writes as "_", so such a thread id differs between the two sources.
- embedded messages (report.xml: EmbeddedInstantMessage inside a message; database.db: IsEmbeddedOnly) are records
  of their own with x-ufed.embedded_only = true; they are copies shown inside another message, not messages sent on
  their own. x-ufed.embedded_in_model_id = the parent message only where report.xml nests it (database.db has no
  link column). report.xml does not give them a chat, so no thread there.
- service = Source in lowercase; status from Status (Read, Sent, Delivered, Failed, Pending, Draft; else
  unknown); deleted from the model attribute deleted_state (Deleted -> true, Intact -> false, else null);
  source_message_id = Identifier; reply_to = OriginalMessageID of a QuotedMessageData in MessageExtraData (report.xml
  InstantMessage.MessageExtraData; database.db InstantMessageExtraDatas), the id of the quoted message as stored.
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

Model types with a core type since plugin 0.3.0 (field names checked on a real report.xml and database.db 8.5 and
against UFEDLib, github.com/SEilers/UFEDLib commit df2b125, MIT; the database codes are in dbreader.CODES). Values
without a clear counterpart give null or `other`; the word as stored stays in the `..._as_stored` field of the type or
in x-ufed.*. A time the source does not explain keeps the role x-ufed.<field name in lowercase>, as on `other`.
email (Email) -> message
- service = email (Source as stored in x-ufed.source). text = Body (an empty Body stays null, also if Snippet has
  text), subject = Subject. Parties From -> from, To -> to, Cc -> cc, Bcc -> bcc, as for messages. TimeStamp -> role
  message. Attachments, status, deleted and direction by the rules of messages (From IsPhoneOwner, else unknown).
- Folder, Labels, Priority, Snippet, EmailHeader, Account, Status as stored -> x-ufed.*. thread stays null.
VisitedPage -> web_visit
- scope = url (one entry per URL with its last visit; the real UFDR has VisitCount and few URLs listed twice per
  Source), url = Url, title = Title, browser = Source, visit_count = VisitCount as stored (also 0),
  LastVisited -> role last_visited. UrlCacheFile, UsagePattern -> x-ufed.*.
AppsUsageLog -> app_usage
- app = Identifier, StartTime -> start, EndTime -> end, activity_as_stored = Action, activity by APP_ACTIVITY (Launch
  -> launch, BringToFocus -> foreground, SendToBackground -> background, Close -> stop; every other word -> other).
  None of these is in_focus: the model has one time per state change, not an interval. Source -> x-ufed.source.
ApplicationUsage -> app_usage
- app = Identifier, app_name = Name, launch_count = LaunchCount, duration_s = ActiveTime, LastLaunch -> last_used.
  activity = summary if ActiveTime or LaunchCount is there, else other. period stays null: StartTime and EndTime
  (roles x-ufed.starttime, x-ufed.endtime) span the aggregated time, but the model does not name the period.
- BackgroundTime, ActivationCount, LastUsageDuration, ActiveTime as stored, LastScreenshot, OSUserId, Source ->
  x-ufed.*.
Notification -> event
- category = notification, title = Subject, text = Body, state_as_stored = Status, subject = Source (a name, not a
  package id, so not app), TimeStamp -> role x-ufed.timestamp. Attachments -> files / missing_files (role
  attachment). Parties To -> x-ufed.to, Participants -> x-ufed.participants. Type -> x-ufed.notification_type.
DeviceConnectivity -> event
- category = connectivity, subject = ConnectivityMethod, state_as_stored = ConnectivityNature, value = DeviceName,
  StartTime -> start. DeviceType, Source -> x-ufed.*.
SearchedItem -> event
- category = search, value = Value, TimeStamp -> role x-ufed.timestamp. Origin, Account, SearchResults, Source ->
  x-ufed.* (Position stays in raw).
DeviceEvent -> event
- subject = EventType, state_as_stored = Value, StartTime -> start, EndTime -> end, category by DEVICE_EVENT_CATEGORY
  (DeviceLockStatus -> device_state, PowerEvent -> power; every other word -> other). Source -> x-ufed.source.
FileDownload -> event
- category = download, url = Url, outcome = DownloadState, StartTime -> start, EndTime -> end. TargetPath, FileSize,
  BytesReceived, DownloadURLChains, Source -> x-ufed.*.
web_visit, app_usage and event need a time, web_visit a URL and app_usage an app (schema). A model without one of them
is kept as other with x-arca-tools.intended_type (importers.common); a model from RelatedModels never takes the time of
its parent.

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

App of a record (spec 5.2, attrs.app and attrs.app_name, since plugin 0.5.0)
- app_name = Source as stored, only for the model types in APP_SOURCE_MODELS, whose Source names an app. For the other
  model types Source names a log or database (e.g. a usage or location history), or for some records an app and for
  others a log; there app_name stays null and Source stays in x-ufed.source. ApplicationUsage: app_name = Name.
- app (package id) only from a field that states one: Identifier of AppsUsageLog and ApplicationUsage. The model field
  ServiceIdentifier was empty for every model of the real UFDR checked, so it is not read. No id is derived from a
  name or a path.
- media: app_name = the file attribute decodedApplication (report.xml) / Nodes.SourceApplicationName (database.db).
  It names the app whose data folder holds the file (checked on the real UFDR: every value matches the package folder
  of the path). The file item ServiceIdentifier (a package id) names the app the media came from, not the app the file
  belongs to; it stays x-ufed.meta.serviceidentifier.
- source_artifact = the plain UFED model type (Call, Chat, InstantMessage, ...), or `tagged file` for media; the tool is
  in the provenance.

sources (spec 6.5, since plugin 0.6.0): from "source_info" of the model, which only the database.db reader gives; one
entry per file: path = FilePath, else FileName, else the path of the node; tables = TableNames; offset = Offset (-1 = not
stated, left out). media: the path of the tagged file. Records read from report.xml have no sources except media: there
they are in <extraInfos>, after all models, and are not read.

Timestamps: encoding iso8601, raw = the text as stored, utc computed here from the offset in the text
(spec 6.3 says the host computes it; this importer plays both roles).
"""
from __future__ import annotations

import datetime
import re

from arca_tools.importers.common import evidence_source, file_ref, missing_file, with_sources

# 0.2.0: neutral locators model=<id> / file=<id> for both sources (record ids changed, spec 6.2)
# 0.3.0: Email, VisitedPage, AppsUsageLog, ApplicationUsage, Notification, DeviceConnectivity, SearchedItem,
#        DeviceEvent and FileDownload get their core type; the record id contains the type, so these records get new
#        ids once (spec 6.2). Locators and all other record ids stay.
# 0.4.0: report.xml: file items of <RelatedNodes> no longer go into the file's own metadata, chat fields after the
#        messages (ChatType, Account) reach the messages, embedded messages become records of their own
#        (x-ufed.embedded_only). database.db: messages linked to a chat by its PaId, file path and media attributes
#        as in report.xml. Locators and record ids stay; the output for the same input changes.
# 0.5.0: attrs.app_name from Source (APP_SOURCE_MODELS), from Name of ApplicationUsage and from decodedApplication of
#        tagged files; source_artifact without the prefix "UFED". Locators and record ids stay.
# 0.6.0: sources[]. Locators and record ids stay.
PLUGIN = {"name": "ufdr-importer", "version": "0.7.0"}   # 0.7.0: original_path in files[]
# UFED model types whose field Source names the app the data belongs to: checked per model type on a real UFDR
# (reportVersion 8.5, database.db and report.xml), every value an app name. Not listed, because Source names a log or a
# database for all or some of their models: AppsUsageLog, ApplicationUsage, DeviceConnectivity, DeviceEvent,
# DeviceInfoEntry, InstalledApplication, Journey, Location, Notification, Password, RecognizedDevice, UserAccount,
# WirelessNetwork. Model types not seen there are not listed either: no app is guessed.
APP_SOURCE_MODELS = {"InstantMessage", "Chat", "Email", "Call", "Contact", "SearchedItem", "FileDownload",
                     "VisitedPage", "ActivitySensorData", "Autofill", "Cookie", "CreditCard", "FileUpload", "Note",
                     "SocialMediaActivity"}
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
# AppsUsageLog Action (real report.xml 8.5: Launch, Close, BringToFocus, SendToBackground) -> app_usage activity.
# Only words whose meaning is plain; every other word -> other (the word stays in activity_as_stored).
APP_ACTIVITY = {"launch": "launch", "bringtofocus": "foreground", "sendtobackground": "background", "close": "stop"}
# DeviceEvent EventType (real report.xml 8.5: DeviceLockStatus, PowerEvent) -> event category; else other.
DEVICE_EVENT_CATEGORY = {"devicelockstatus": "device_state", "powerevent": "power"}
# UFED model type -> Mapper method (see the module docstring)
CORE_MODELS = {"Email": "email", "VisitedPage": "web_visit", "AppsUsageLog": "apps_usage_log",
               "ApplicationUsage": "application_usage", "Notification": "notification",
               "DeviceConnectivity": "device_connectivity", "SearchedItem": "searched_item",
               "DeviceEvent": "device_event", "FileDownload": "file_download"}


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


def one(v) -> str | None:
    """A file metadata item where one value is expected: the first value if the name was given more than once."""
    return v[0] if isinstance(v, list) else v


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


def model_sources(m: dict) -> list:
    """sources[] entries of a model (see module docstring)."""
    out = []
    for s in m.get("source_info") or ():
        offset = s.get("Offset")
        out.append(evidence_source(s.get("FilePath") or s.get("FileName") or s.get("NodePath"),
                                   [t.strip() for t in (s.get("TableNames") or "").strip("{}").split(",")],
                                   offset=int(offset) if re.fullmatch(r"\d+", offset or "") else None))
    return out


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
    for tag in (one(fd["items"].get("Tags")) or "").split(","):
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


def duration_s(text: str | None) -> float | int | None:
    """Seconds of a UFED TimeSpan '[d.]hh:mm:ss[.f]' (database.db intervals are given in the same form)."""
    d = DUR_RE.match(text or "")
    if not d:
        return None
    s = int(d[1] or 0) * 86400 + int(d[2]) * 3600 + int(d[3]) * 60 + int(d[4])
    return s + float("0." + d[5]) if d[5] else s


def multi(m: dict, name: str) -> list | None:
    """Values of a multiField; a single field of that name (database.db keeps some as text) as a list of one."""
    values = (m.get("multi_fields") or {}).get(name)
    if values is None and f(m, name):
        values = [f(m, name)]
    values = [v for v in values or () if v]
    return values or None


def put(attrs: dict, pairs) -> dict:
    """Add (key, value) pairs whose value is not empty."""
    for k, v in pairs:
        if v not in (None, "", []):
            attrs[k] = v
    return attrs


def owner_direction(frm: dict | None, m: dict) -> str:
    """Message direction from the From party's IsPhoneOwner, else the field FromIsOwner (statements of the tool)."""
    owner = boolean(f(frm, "IsPhoneOwner"))
    if owner is None:
        owner = boolean(f(m, "FromIsOwner"))
    return {True: "outgoing", False: "incoming"}.get(owner, "unknown")


def message_kind(m: dict, body, files, missing) -> str | None:
    kind = "text" if body else ("media" if files else None)
    if kind is None and m.get("models", {}).get("Position"):
        kind = "location"   # a shared location: the model carries a Position and nothing else to show
    elif kind is None and missing:
        kind = "media"
    elif kind is None and m.get("multi_models", {}).get("SharedContacts"):
        kind = "contact"
    return kind


def lookup(table: dict, word: str | None, default: str) -> str:
    return table.get((word or "").strip().lower(), default)


def app_name(m: dict, source: str | None = None) -> str | None:
    """Display name of the app as stored: Source (or the given source) where the model type names apps in Source."""
    if m["type"] not in APP_SOURCE_MODELS:
        return None
    value = source if source is not None else f(m, "Source")
    return value if value and value.strip() else None


def reply_to(m: dict) -> str | None:
    """OriginalMessageID of the first QuotedMessageData of a message (the message it quotes), else None."""
    extra = m.get("multi_models", {}).get("MessageExtraData", [])
    one = m.get("models", {}).get("MessageExtraData")
    for x in [*extra, *([one] if one else [])]:
        if x.get("type") == "QuotedMessageData" and f(x, "OriginalMessageID"):
            return f(x, "OriginalMessageID")
    return None


class Mapper:
    """Turns models into records. `resolve_file(file_id, local_path)` returns a stored sha256 or None;
    `describe_file(file_id, local_path)` returns what the tagged file says about a file (name, original_path)
    or None."""

    def __init__(self, resolve_file, describe_file=None):
        self.resolve_file = resolve_file
        self.describe_file = describe_file or (lambda file_id, local_path=None: None)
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
                path = (self.describe_file(file_id, extracted) or {}).get("original_path")
                if (sha, path) not in seen:
                    seen.add((sha, path))
                    files.append(file_ref(sha, role, path))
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
        direction = owner_direction(frm, m)
        parties =[p for p in [party("from", frm)] if frm] + [party("to", t) for t in m.get("multi_models", {}).get("To", [])]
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
        kind = message_kind(m, body, files, missing)
        attrs = {"direction": direction, "service": source.lower() if source else None,
                 "app_name": app_name(m, source),
                 "kind": kind, "thread": thread,
                 "source_message_id": f(m, "Identifier"), "reply_to": reply_to(m),
                 "status": MSG_STATUS.get((status or "").lower(), "unknown" if status else None),
                 "deleted": deleted(m), "subject": f(m, "Subject"),
                 "source_artifact": chat["attrs"].get("type") if chat else m["type"],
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
        # A copy of a message shown inside another one (report.xml: EmbeddedInstantMessage of the parent; database.db:
        # IsEmbeddedOnly). Not a message sent on its own; the parent only where the source nests it.
        if m.get("embedded_in") or boolean(f(m, "IsEmbeddedOnly")):
            attrs["x-ufed.embedded_only"] = True
        if m.get("embedded_in"):
            attrs["x-ufed.embedded_in_model_id"] = m["embedded_in"]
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
        duration = duration_s(f(m, "Duration"))
        video = boolean(f(m, "VideoCall"))
        call_status = f(m, "Status") or f(m, "Type")
        attrs = {"direction": direction, "duration_s": duration,
                 "service": f(m, "Source").lower() if f(m, "Source") else None,
                 "status": CALL_STATUS.get(call_status.lower(), "unknown") if call_status else None,
                 "app_name": app_name(m),
                 "media": {True: "video", False: "audio"}.get(video), "deleted": deleted(m),
                 "source_artifact": m["type"], **ufed_common(m)}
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
        attrs = {"name": f(m, "Name"), "account": f(m, "Account"), "app_name": app_name(m), "deleted": deleted(m),
                 "source_artifact": m["type"], **ufed_common(m)}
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
                 "app_name": app_name(m), "deleted": deleted(m), "source_artifact": m["type"], **ufed_common(m)}
        for k, v in (("x-ufed.gps_horizontal_accuracy", f(m, "GpsHorizontalAccuracy")), ("x-ufed.source", f(m, "Source")),
                     ("x-ufed.category", f(m, "Category")), ("x-ufed.origin", f(m, "Origin"))):
            if v is not None:
                attrs[k] = v
        return {"type": "location", "locator": locator(m),
                "times": timed_fields(m, {"TimeStamp": "x-ufed.timestamp", "EndTime": "end"}),
                "parties": [], "text": None, "files": [], "attrs": attrs, "raw": m}

    # ------------------------------------------------------------ model types with a core type since 0.3.0
    def _base(self, m: dict, rtype: str, times: dict[str, str], attrs: dict, extra=(), parties=(), text=None,
              files=None, missing=None) -> dict:
        """Record of rtype: attrs plus deleted, source_artifact, the common x-ufed fields and `extra` (x-ufed fields
        as stored, empty ones left out)."""
        if rtype != "web_visit":   # web_visit names the app in browser and has no app_name
            attrs.setdefault("app_name", app_name(m))
        attrs = dict(attrs, deleted=deleted(m), source_artifact=m["type"], **ufed_common(m))
        rec = {"type": rtype, "locator": locator(m), "times": timed_fields(m, times),
               "parties": [p for p in parties if p], "text": text, "files": files or [],
               "attrs": put(attrs, extra), "raw": m}
        if missing:
            rec["missing_files"] = missing
        return rec

    def email(self, m: dict) -> dict:
        frm = m.get("models", {}).get("From")
        mm = m.get("multi_models", {})
        parties = [party("from", frm)] if frm else []
        for field, role in (("To", "to"), ("Cc", "cc"), ("Bcc", "bcc")):
            parties += [party(role, p) for p in mm.get(field, [])]
        files, missing = self.attachments(m)
        body, status = f(m, "Body"), f(m, "Status")
        attrs = {"direction": owner_direction(frm, m), "service": "email",
                 "kind": message_kind(m, body, files, missing), "thread": None,
                 "source_message_id": f(m, "Identifier"),
                 "status": MSG_STATUS.get((status or "").lower(), "unknown" if status else None),
                 "subject": f(m, "Subject")}
        return self._base(m, "message", {"TimeStamp": "message"}, attrs,
                          [("x-ufed.status", status), ("x-ufed.source", f(m, "Source")),
                           ("x-ufed.folder", f(m, "Folder")), ("x-ufed.labels", multi(m, "Labels")),
                           ("x-ufed.priority", f(m, "Priority")), ("x-ufed.snippet", f(m, "Snippet")),
                           ("x-ufed.email_header", f(m, "EmailHeader")), ("x-ufed.account", f(m, "Account"))],
                          parties, body, files, missing)

    def web_visit(self, m: dict) -> dict:
        count = as_int(f(m, "VisitCount"))
        attrs = {"url": f(m, "Url"), "scope": "url", "title": f(m, "Title"), "browser": f(m, "Source"),
                 "visit_count": count}
        return self._base(m, "web_visit", {"LastVisited": "last_visited"}, attrs,
                          [("x-ufed.visit_count", f(m, "VisitCount") if count is None else None),
                           ("x-ufed.url_cache_file", f(m, "UrlCacheFile")),
                           ("x-ufed.usage_pattern", multi(m, "UsagePattern"))])

    def apps_usage_log(self, m: dict) -> dict:
        action = f(m, "Action")
        attrs = {"app": f(m, "Identifier"), "activity": lookup(APP_ACTIVITY, action, "other"),
                 "activity_as_stored": action}
        return self._base(m, "app_usage", {"StartTime": "start", "EndTime": "end"}, attrs,
                          [("x-ufed.source", f(m, "Source"))])

    def application_usage(self, m: dict) -> dict:
        active, launches = duration_s(f(m, "ActiveTime")), as_int(f(m, "LaunchCount"))
        attrs = {"app": f(m, "Identifier"), "app_name": f(m, "Name"), "duration_s": active, "launch_count": launches,
                 "activity": "summary" if active is not None or launches is not None else "other"}
        return self._base(m, "app_usage", {"LastLaunch": "last_used", "StartTime": "x-ufed.starttime",
                                           "EndTime": "x-ufed.endtime"}, attrs,
                          [("x-ufed.active_time", f(m, "ActiveTime")),
                           ("x-ufed.launch_count", f(m, "LaunchCount") if launches is None else None),
                           ("x-ufed.background_time", f(m, "BackgroundTime")),
                           ("x-ufed.activation_count", f(m, "ActivationCount")),
                           ("x-ufed.last_usage_duration", f(m, "LastUsageDuration")),
                           ("x-ufed.last_screenshot", f(m, "LastScreenshot")),
                           ("x-ufed.os_user_id", f(m, "OSUserId")), ("x-ufed.source", f(m, "Source"))])

    def notification(self, m: dict) -> dict:
        mm = m.get("multi_models", {})
        parties = [party("x-ufed.to", p) for p in mm.get("To", [])] + \
                  [party("x-ufed.participants", p) for p in mm.get("Participants", [])]
        files, missing = self.attachments(m)
        attrs = {"category": "notification", "subject": f(m, "Source"), "title": f(m, "Subject"),
                 "state_as_stored": f(m, "Status")}
        return self._base(m, "event", {"TimeStamp": "x-ufed.timestamp"}, attrs,
                          [("x-ufed.notification_type", f(m, "Type"))], parties, f(m, "Body"), files, missing)

    def device_connectivity(self, m: dict) -> dict:
        attrs = {"category": "connectivity", "subject": f(m, "ConnectivityMethod"),
                 "state_as_stored": f(m, "ConnectivityNature"), "value": f(m, "DeviceName")}
        return self._base(m, "event", {"StartTime": "start"}, attrs,
                          [("x-ufed.device_type", f(m, "DeviceType")), ("x-ufed.source", f(m, "Source"))])

    def searched_item(self, m: dict) -> dict:
        attrs = {"category": "search", "value": f(m, "Value")}
        return self._base(m, "event", {"TimeStamp": "x-ufed.timestamp"}, attrs,
                          [("x-ufed.origin", f(m, "Origin")), ("x-ufed.account", f(m, "Account")),
                           ("x-ufed.search_results", multi(m, "SearchResults")), ("x-ufed.source", f(m, "Source"))])

    def device_event(self, m: dict) -> dict:
        event_type = f(m, "EventType")
        attrs = {"category": lookup(DEVICE_EVENT_CATEGORY, event_type, "other"), "subject": event_type,
                 "state_as_stored": f(m, "Value")}
        return self._base(m, "event", {"StartTime": "start", "EndTime": "end"}, attrs,
                          [("x-ufed.source", f(m, "Source"))])

    def file_download(self, m: dict) -> dict:
        attrs = {"category": "download", "url": f(m, "Url"), "outcome": f(m, "DownloadState")}
        return self._base(m, "event", {"StartTime": "start", "EndTime": "end"}, attrs,
                          [("x-ufed.target_path", f(m, "TargetPath")), ("x-ufed.file_size", f(m, "FileSize")),
                           ("x-ufed.bytes_received", f(m, "BytesReceived")),
                           ("x-ufed.download_url_chains", multi(m, "DownloadURLChains")),
                           ("x-ufed.source", f(m, "Source"))])

    def other(self, m: dict) -> dict:
        roles = {n: "x-ufed." + re.sub(r"[^a-z0-9_.-]", "_", n.lower())
                 for n, t in m.get("field_types", {}).items() if t == "TimeStamp"}
        files, missing = self.attachments(m)
        rec = {"type": "other", "locator": locator(m), "times": timed_fields(m, roles), "parties": [], "text": None,
               "files": files, "attrs": put({"source_artifact": m["type"]}, [("app_name", app_name(m))]) | ufed_common(m),
               "raw": m}
        if missing:
            rec["missing_files"] = missing
        return rec

    def media(self, fd: dict, sha: str) -> dict | None:
        """media record for a tagged file with content whose UFED class (see MEDIA_TAGS) is a media class, else
        None. fd is the reader's file dict (attrs, times, items)."""
        kind = media_kind(fd)
        if kind is None:
            return None
        a = fd["attrs"]
        all_items = fd["items"]
        items = {k: one(v) for k, v in all_items.items()}   # single-valued use; x-ufed.meta.* keeps every value
        times = [tstamp_text(role, items[name]) for name, role in MEDIA_TIMES.items() if items.get(name)]
        attrs = {"media_kind": kind, "mime": None,
                 "width": as_int(items.get("Width") or items.get("ExifEnumPixelXDimension")),
                 "height": as_int(items.get("Height") or items.get("ExifEnumPixelYDimension")),
                 "camera_make": items.get("EXIFCameraMaker") or items.get("Camera Vendor"),
                 "camera_model": items.get("EXIFCameraModel") or items.get("Camera Model"),
                 "deleted": {"deleted": True, "intact": False}.get((a.get("deleted") or "").lower()),
                 "app_name": a.get("decodedApplication") or None, "source_artifact": "tagged file"}
        lat, lon = as_float(items.get("Associated Location Latitude")), as_float(items.get("Associated Location Longitude"))
        if lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180:
            attrs.update(latitude=lat, longitude=lon)
        for k, v in (("x-ufed.file_id", a.get("id")), ("x-ufed.extraction_id", a.get("extractionId")),
                     ("x-ufed.tags", items.get("Tags")), ("x-ufed.image_format", a.get("imageFormat")),
                     ("x-ufed.embedded", a.get("embedded")), ("x-ufed.deleted", a.get("deleted")),
                     ("x-ufed.decoded_application", a.get("decodedApplication"))):
            if v is not None:
                attrs[k] = v
        for name, value in all_items.items():   # the rest of the file entry's metadata, as stored
            if value is None or name in MEDIA_SKIP_ITEMS or name in MEDIA_TIMES:
                continue
            attrs.setdefault("x-ufed.meta." + re.sub(r"[^a-z0-9_.-]", "_", name.lower()), value)
        rec = {"type": "media", "locator": f"file={a.get('id')}", "times": times, "parties": [],
               "text": None, "files": [file_ref(sha, "self", a.get("path"))],
               "attrs": {k: v for k, v in attrs.items() if v is not None or k in ("media_kind", "mime")}, "raw": fd}
        return with_sources(rec, [evidence_source(a.get("path"))])

    def records(self, kind: str, m: dict, ctx: dict | None):
        """Yield records for one reader event. Models in related_models (report.xml <RelatedModels>) become
        records of their own; the parent keeps only their ids (related_model_ids), because database.db has them
        as rows of their own without a link to the parent."""
        related = m.get("related_models") or []
        if related:   # m itself stays unchanged: a deferred model is mapped again later
            m = {**{k: v for k, v in m.items() if k != "related_models"},
                 "related_model_ids": [r["attrs"].get("id") for r in related]}
        for rec in self._records(kind, m, ctx):   # raw: the model, for messages in a chat {"model", "chat"}
            yield with_sources(rec, model_sources(rec["raw"].get("model") or rec["raw"]))
        for r in related:
            yield from self.records("model", r, None)

    def messages(self, m: dict, chat: dict | None):
        """The message record of m, then one record per embedded message (EmbeddedInstantMessage, report.xml). The
        parent keeps only their ids (embedded_message_ids), as database.db has them as rows of their own. An embedded
        message gets no thread: report.xml does not say which chat it belongs to."""
        embedded = (m.get("multi_models") or {}).get("EmbeddedInstantMessage") or []
        if embedded:
            mm = {k: v for k, v in m["multi_models"].items() if k != "EmbeddedInstantMessage"}
            m = {**m, "multi_models": mm, "embedded_message_ids": [e["attrs"].get("id") for e in embedded]}
            if not mm:
                del m["multi_models"]
        yield self.message(m, chat)
        for e in embedded:
            yield from self.messages({**e, "embedded_in": m["attrs"].get("id")}, None)

    def _records(self, kind: str, m: dict, ctx: dict | None):
        if kind == "message":
            yield from self.messages(m, ctx)
        elif m["type"] == "InstantMessage":
            yield from self.messages(m, None)
        elif m["type"] == "Chat":
            msgs = m.get("multi_models", {}).pop("Messages", [])   # messages the reader did not stream
            ctx = {"attrs": m["attrs"], "fields": m["fields"]}
            for msg in msgs:
                yield from self.messages(msg, ctx)
            yield self.other(m)   # the chat itself (participants, start time), without its messages
        elif m["type"] == "Call":
            yield self.call(m)
        elif m["type"] == "Contact":
            yield self.contact(m)
        elif m["type"] == "Location":
            rec = self.location(m)
            yield rec if rec else self.other(m)
        elif m["type"] in CORE_MODELS:
            yield getattr(self, CORE_MODELS[m["type"]])(m)
        else:
            yield self.other(m)
