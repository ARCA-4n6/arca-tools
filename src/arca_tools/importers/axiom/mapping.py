# SPDX-License-Identifier: Apache-2.0
"""AXIOM hits -> ARCA v0.1 records (spec section 5).

Every hit is one record, kept complete in `raw` (artifact, every fragment with its field name, data type, content types
and value, every location with its source path, media category and hit hash). Hits are never merged: AXIOM shows some
messages twice (Android Messages and Android SMS/MMS); both stay records of their own (spec 6.4).

Fields are mapped by their language-free content type (fragment_content_type); the field name, which is in the
language of the AXIOM user interface (English here), is only used where the content type does not tell fields apart
(e.g. Sender and Sender Name are both PersonSenderIdentifier) or a field has none. Names used that way are listed in
this module. Values the source does not state stay null; direction, status and deleted are only set from a field that
states them.

Common to all records
- locator Case.mfdb;hit=<hit_id>; attrs.source_artifact = artifact name; device_id from the hit's locations
  (importer). App: attrs.app_name only where the artifact name starts with an app name (APP_PREFIXES) or a field
  of content type ApplicationName/ProgramName names it; such a value that has the form of a package id goes to
  attrs.app instead. A package id is never derived from a name.
- Times: hit_fragment_date.unix_timestamp_ms, encoding unix_milliseconds, utc computed; the field names state UTC.
  0 (1970-01-01) is AXIOM's empty time and gives no timestamp (the fragment stays in raw). Fields whose name says
  "Local Time" are local times without zone: raw = formatted_value, encoding text, tz_assumed unknown, no utc. A time
  without a common role below keeps the role x-axiom.<field name in lowercase, non-alphanumerics as _>.
- sources (spec 6.5): one entry per hit_location, path = source_path. location_value "Table: t(k: N)", with or without
  "File Offset: N" -> tables, row "k: N", offset; "File Offset N" -> offset; "n/a" -> path only; every other form
  (column and JSON path, XPath, Picture Offset, ...) -> position, as stored.
  A whole file tied to an Attachment field is the place of that file, not a source of the record; it is left out
  here (unless the hit has no other location) and becomes original_path of the file (own_path).
- Files: an Attachment field holds the MIME type; its content comes from the .attachments file. Content -> files[]
  (stored byte-identical); a field without content, with incomplete segments, or with AXIOM's placeholder EXTERNAL
  (content not copied into a full case) -> missing_files[] with reason not_in_source (unreadable for incomplete
  segments) and the MIME type. Field _thumbnail -> role thumbnail; for messages fields of content type RawData,
  DecryptedDatabase or without content type are not message files and are not stored (raw names them).
- Derived hits: artifact group "Refined Results" (AXIOM's refined results, built from other hits) -> other with
  x-axiom.derived = true, the fields Artifact and Artifact ID as x-axiom.derived_from_artifact /
  x-axiom.derived_from_hit. Privacy Dashboard -> other. hit_type stays in raw (meaning not documented).

message: artifacts with a sender or recipient field (PersonSenderIdentifier, PersonRecipientIdentifier[List]) and a
field of content type Content, minus NOT_MESSAGES; and e-mail artifacts (EMAIL_ARTIFACTS, service email).
- text: a Content field named as in TEXT_NAMES, else the first HtmlContent field. subject: content type Subject, else
  the field named Subject.
- parties: sender fields -> from, recipient fields -> to (List fields element by element). Of the fields of one role,
  one named with "Name"/"Nickname" gives display_name, one with "ID" gives a user_id, a plain one (Sender, From
  Address, ...) holds what AXIOM shows; value = ID, else plain, else name; display_name = the name field, else the
  plain one if the ID is the value. CC/BCC fields by name -> cc/bcc. kind: phone, email,
  user_id (ID field, or a WhatsApp id such as ...@s.whatsapp.net), name (name field only), else other. is_self null.
- times: first SentDateTime -> sent, first ReceivedDateTime -> received, unless the field is named "Created ..." (AXIOM
  types Telegram's creation time as ReceivedDateTime, also for outgoing messages); without either the first DateTime,
  CreationDateTime or such a "Created" field -> message (the time AXIOM shows without saying which moment); DeletedDateTime -> deleted.
- direction from a field named Direction, Message Direction or _direction: Incoming, Received, Received From ->
  incoming; Outgoing, Sent, Sent By -> outgoing; _FromMe 1 -> outgoing, 0 -> incoming (not for system messages);
  else unknown. As stored: x-axiom.direction. kind system where the MessageType field says "system message".
- status from Message Status / Status / Send State (MSG_STATUS), else unknown when stored; Read, Unread and Not Read
  are AXIOM's read flag, not a delivery state, and give no status. As stored x-axiom.status.
- thread.id: first ThreadIdentifier field. service: SMS/MMS/RCS from Protocol (Android SMS/MMS) or Message Type
  (Android Messages) in lowercase; email for e-mail artifacts. source_message_id / reply_to: fields Message ID / In
  Reply To. deleted: field Deleted Yes/No.
call: artifacts named "... Call Logs" or "... Calls" (not "IP Addresses - Audio/Video Calls").
- Android Call Logs: Partner -> party (Partner Name display_name), role from by direction (incoming from, outgoing to,
  else participant); Call Date/Time -> start, Call End Date/Time -> end. Other call artifacts: sender/recipient as for
  messages, times x-axiom roles. direction from Direction; status: Missed Call -> missed, Answered/Call answered ->
  answered, every other value (Voicemail, Unanswered, ...) -> unknown, as stored x-axiom.call_status. duration_s from
  a Duration field (seconds, or hh:mm:ss).
contact: artifact names with "Contacts", and Telegram Users - Android, Signal Users. name from Display Name, Full
Name, Name, WhatsApp Name; given_name First/Given Name, family_name Last/Family Name; fields with Phone in the name ->
parties kind phone, Email -> email, ID/UUID -> user_id, User Name/Skype Name -> handle (role contact). notes: Notes.
Last Time Contacted -> last_contacted. deleted: Deleted Yes/No. account: Source Account Name(s) if it names one.
media: MEDIA_ARTIFACTS. The self file is the first stored attachment of content type Video, Audio, then Image,
Attachment, Document (not _thumbnail); other attachments keep x-axiom roles. media_kind from its content type, mime =
its MIME type, width/height from Original Width/Height, camera_make/model from CameraMake/CameraModel, latitude/
longitude (content types Latitude/Longitude) when in range, duration_s from Duration. Date/Time Original - UTC ->
captured. Without content for the main file (it is then a missing file with role self) the hit becomes other with
x-arca-tools.intended_type media: the media schema requires a stored file with role self.
location: LOCATION_ARTIFACTS with Latitude/Longitude in range; Accuracy (meters) -> accuracy_m; times x-axiom roles.
web_visit: Chrome/Opera/Brave/Edge/Firefox ... Web Visits (scope visit, DateTime -> visited), Web History and Tab
History (scope url, LastAccessDateTime -> last_visited). url = first Url field, title = Title, visit_count/typed_count
by name, transition = Transition Type, from_url = Referrer URL, browser = name prefix.
app_usage: Digital Wellbeing Events, Android Usage History (Event Name event), Device Health Services Application
Usage. app = Package Name; activity from Event Type / Type (ACTIVITY_RESUMED, Activity Resumed -> foreground,
..._PAUSED -> background, ..._STOPPED -> stop, else other), activity_as_stored; event time -> occurred, Recorded ->
recorded. Android Usage History rows with Event Name package: activity summary with duration_s = Total Time (Seconds),
Last Active -> last_used; without a duration other.
event: Google Play Searches -> category search, value = Search Query, time -> occurred, app_name Google Play.
Everything else -> other.
"""
from __future__ import annotations

import datetime
import re

from arca_tools.importers.axiom.reader import Fragment, Hit, list_value
from arca_tools.importers.common import as_other, evidence_source, file_ref, missing_file, with_sources

PLUGIN = {"name": "axiom-importer", "version": "0.2.2"}   # 0.2.0: sources[]
# location_value forms seen in a real case; the closing parenthesis can be missing
TABLE_ROW_RE = re.compile(r"Table:\s*([^()]+?)\s*\(\s*([^():\s]+)\s*:\s*(-?\d+)\s*\)?\s*(?:File Offset:?\s*(\d+))?")
FILE_OFFSET_RE = re.compile(r"File Offset:?\s*(\d+)")
PHONE_RE = re.compile(r"^\+?[\d\s()./-]{5,}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)
JID_RE = re.compile(r"@(s\.whatsapp\.net|g\.us|lid|broadcast)$", re.I)   # WhatsApp ids, not e-mail addresses
PACKAGE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+){2,}$", re.I)
DUR_RE = re.compile(r"^(?:(\d+)[.:])?(\d{1,2}):(\d{2}):(\d{2})(?:\.(\d+))?$")

# App names as AXIOM writes them at the start of its artifact names (artifact list of AXIOM 10.6, 2026-12-25).
APP_PREFIXES = ("Facebook Messenger", "WhatsApp", "Telegram", "Signal", "LINE", "Snapchat", "Discord", "Skype",
                "Viber", "Threema", "Wickr Me", "TeleGuard", "imo", "Microsoft Teams", "Slack", "TikTok", "Instagram",
                "Twitter", "Life360", "MEGA", "Gmail", "ProtonMail", "Google Maps", "Waze", "Google Play", "Chrome",
                "Firefox", "Opera", "Brave", "Edge", "DuckDuckGo", "GroupMe", "Google Photos", "Google Keep", "Reddit",
                "Fitbit", "Google Hangouts", "Private Photo Vault", "Google Home", "Amazon Alexa")
BROWSERS = ("Chrome", "Firefox", "Opera", "Brave", "Edge", "DuckDuckGo")
EMAIL_ARTIFACTS = {"Gmail Emails", "ProtonMail Emails"}
NOT_MESSAGES = {"Email Image Attachments", "WhatsApp Chats - Android", "Signal Conversations - Android",
                "Snapchat Media Packages - Android"}
MEDIA_ARTIFACTS = {"Pictures", "Videos", "Audio", "Carved Audio", "Motion Photos", "Photoshop Files", "LINE Pictures",
                   "TikTok Media", "Instagram Media", "WhatsApp Profile Pictures - Android",
                   "Private Photo Vault Media", "Google Hangouts Cached Images", "Google Home Cached Media"}
LOCATION_ARTIFACTS = {"Google Timeline Events", "Google Maps", "Waze Places"}
CONTACT_ARTIFACTS = {"Telegram Users - Android", "Signal Users"}
APP_USAGE_ARTIFACTS = {"Digital Wellbeing Events", "Android Usage History", "Device Health Services Application Usage"}
SEARCH_ARTIFACTS = {"Google Play Searches"}
OTHER_ARTIFACTS = {"Privacy Dashboard", "IP Addresses - Audio/Video Calls"}
DERIVED_GROUP = "Refined Results"

TEXT_NAMES = ("Message", "Message Body", "Text", "Content", "Body", "Tweet", "Email Body")
DIRECTION_NAMES = ("Direction", "Message Direction", "_direction")
STATUS_NAMES = ("Message Status", "Status", "Send State")
INCOMING = {"incoming", "received", "received from"}
OUTGOING = {"outgoing", "sent", "sent by"}
READ_FLAGS = {"read", "unread", "not read"}   # the read flag of a message, not its delivery state
MSG_STATUS = {"sent": "sent", "sent successful": "sent", "delivered": "delivered", "failed": "failed",
              "draft": "draft", "pending": "pending", "queued": "pending"}
CALL_STATUS = {"missed call": "missed", "missed": "missed", "answered": "answered", "call answered": "answered",
               "rejected": "rejected", "blocked": "blocked"}
ACTIVITY = {"activity_resumed": "foreground", "activity resumed": "foreground", "move_to_foreground": "foreground",
            "activity_paused": "background", "activity paused": "background", "move_to_background": "background",
            "activity_stopped": "stop", "activity stopped": "stop"}
SELF_KINDS = (("Video", "video"), ("Audio", "audio"), ("Image", "image"), ("Attachment", None), ("Document",
                                                                                                  "document"))
MESSAGE_FILE_TYPES = {"Attachment", "Image", "Video", "Audio", "Document", "Picture"}


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "field"


def x_role(name: str) -> str:
    return "x-axiom." + slug(name)


def text(v) -> str | None:
    if v is None:
        return None
    s = v if isinstance(v, str) else str(v)
    return s if s.strip() else None


def number(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return v
    try:
        f = float(str(v).strip())
    except ValueError:
        return None
    return int(f) if f.is_integer() and re.fullmatch(r"-?\d+", str(v).strip()) else f


def boolean(v) -> bool | None:
    return {"yes": True, "true": True, "no": False, "false": False}.get(str(v).strip().lower()) if v is not None \
        else None


def duration(v) -> float | None:
    n = number(v)
    if isinstance(n, (int, float)):
        return n if n >= 0 else None
    m = DUR_RE.match(str(v or "").strip())
    if not m:
        return None
    s = int(m[1] or 0) * 86400 + int(m[2]) * 3600 + int(m[3]) * 60 + int(m[4])
    return s + float("0." + m[5]) if m[5] else s


def utc_from_ms(ms: int) -> str | None:
    try:
        dt = datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    frac = f".{dt.microsecond // 1000:03d}".rstrip("0") if dt.microsecond else ""
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + (frac if frac != "." else "") + "Z"


def tstamp(role: str, fr: Fragment) -> dict | None:
    """Timestamp of one DateTime fragment, or None for AXIOM's empty time (0)."""
    if fr.field.data_type != "DateTime" or not isinstance(fr.value, int) or fr.value == 0:
        return None
    if "local time" in fr.field.name.lower():
        return {"role": role, "raw": fr.formatted or str(fr.value), "encoding": "text", "utc": None,
                "tz_assumed": "unknown", "precision": "ms",
                "source_note": "AXIOM field in local time without zone; formatted_value as stored"}
    return {"role": role, "raw": fr.value, "encoding": "unix_milliseconds", "utc": utc_from_ms(fr.value),
            "tz_assumed": None, "precision": "ms",
            "source_note": "AXIOM hit_fragment_date.unix_timestamp_ms; the field name states UTC"}


def first(frs: list[Fragment]):
    for fr in frs:
        if text(fr.value) is not None:
            return fr
    return None


def value_of(frs: list[Fragment]) -> str | None:
    fr = first(frs)
    return text(fr.value) if fr else None


def party_kind(value: str, from_field: str) -> str:
    if JID_RE.search(value) or from_field == "id":
        return "user_id"
    if PHONE_RE.match(value):
        return "phone"
    if EMAIL_RE.match(value):
        return "email"
    return {"id": "user_id", "name": "name"}.get(from_field, "other")


def party(role: str, value: str, display_name=None, from_field: str = "plain") -> dict:
    kind = party_kind(value, from_field)
    return {"role": role, "kind": kind, "value": value,
            "value_norm": re.sub(r"[^\d+]", "", value) if kind == "phone" else value.lower(),
            "display_name": display_name, "is_self": None}


def field_kind(name: str) -> str:
    """plain, id or name: how a sender or recipient field names the party (by its name, see module docstring)."""
    n = name.lower()
    if re.search(r"\bnames?\b|nickname|\bname\(s\)", n):
        return "name"
    if re.search(r"\bids?\b|\bid\(s\)|uuid", n):
        return "id"
    return "plain"


def parties_of(frs: list[Fragment], role: str) -> list[dict]:
    """Parties of one role from the fields of that role (see module docstring)."""
    cols: dict[str, list[str]] = {}
    for fr in frs:
        if fr.field.name.startswith("_"):
            continue
        cols.setdefault(field_kind(fr.field.name), [])
        if not cols[field_kind(fr.field.name)]:
            cols[field_kind(fr.field.name)] = list_value(fr.value)
    source = next((k for k in ("id", "plain", "name") if cols.get(k)), None)
    if source is None:
        return []
    names = cols.get("name") if source != "name" else None
    if not names and source == "id":
        names = cols.get("plain")
    out = []
    for i, v in enumerate(cols[source]):
        dn = names[i] if names and i < len(names) and names[i] != v else None
        out.append(party(role, v, dn, source))
    return out


def source_of(loc: dict) -> dict | None:
    """sources[] entry of one hit_location (see module docstring)."""
    path, value = loc["source_path"], (loc["location_value"] or "").strip()
    if value in ("", "n/a"):
        return evidence_source(path)
    if m := TABLE_ROW_RE.fullmatch(value):
        table, key, row, offset = m.groups()
        return evidence_source(path, [table], f"{key}: {row}", int(offset) if offset else None)
    if m := FILE_OFFSET_RE.fullmatch(value):
        return evidence_source(path, offset=int(m[1]))
    return evidence_source(path, position=value)


def own_path(hit: Hit, fr: Fragment, role: str) -> str | None:
    """original_path of an attachment: its own place in the evidence, never a source of the record it hangs on. It is the
    whole file AXIOM ties to this field; else, only for the main file of a media hit (role self), which is the file
    itself, the hit's location if it has exactly one place and that is a whole file ("n/a"), else its FilePath field;
    else None. A thumbnail does not get the path of the full picture."""
    path = hit.own_file(fr)
    if path is None and role == "self":
        places = {(loc["source_path"], loc["location_value"]) for loc in hit.locations}
        if len(places) == 1 and next(iter(places))[1] == "n/a":
            path = next(iter(places))[0]
        path = path or next(iter(list_value(value_of(hit.by_type("FilePath")))), None)
    return path


class Mapper:
    """Turns hits into records. probe(fragment_id) -> 'ok', 'external', 'incomplete' or 'absent' (content of an
    attachment, without reading it). Stored files are referenced as 'pending:<fragment id>' until the importer has
    stored them."""

    def __init__(self, probe, fields_of: dict | None = None):
        self.probe = probe
        self.fields_of = fields_of or {}   # artifact_version_id -> field definitions (reader.AxiomCase.fields_of)
        self.missing: dict[str, int] = {}

    # ------------------------------------------------------------------ files
    def files(self, hit: Hit, role_of) -> tuple[list[dict], list[dict], list[tuple]]:
        """(files, missing_files, attachments) of the Attachment fields; role_of(fragment) -> role or None (not a
        file of this record type). attachments: (fragment, role) of the stored ones, for the importer."""
        files, missing, atts = [], [], []
        for fr in hit.fragments:
            if fr.field.data_type != "Attachment":
                continue
            role = role_of(fr)
            if role is None:
                continue
            state = self.probe(fr.id)
            if state == "ok":
                files.append(file_ref(f"pending:{fr.id}", role, own_path(hit, fr, role)))
                atts.append((fr, role))
                continue
            reason = "unreadable" if state == "incomplete" else "not_in_source"
            self.missing[reason] = self.missing.get(reason, 0) + 1
            missing.append(missing_file(role, reason, original_path=own_path(hit, fr, role), mime=text(fr.value)))
        return files, missing, atts

    @staticmethod
    def file_role(fr: Fragment, default: str) -> str:
        return "thumbnail" if fr.field.name == "_thumbnail" else default

    # ------------------------------------------------------------------ records
    def record(self, hit: Hit) -> tuple[dict, list]:
        a = hit.artifact
        if a.group == DERIVED_GROUP:
            return self.other(hit, derived=True)
        if a.name in OTHER_ARTIFACTS:
            return self.other(hit)
        if a.name in MEDIA_ARTIFACTS:
            return self.media(hit)
        if a.name in APP_USAGE_ARTIFACTS:
            return self.app_usage(hit)
        if a.name in LOCATION_ARTIFACTS:
            return self.location(hit)
        if a.name in SEARCH_ARTIFACTS:
            return self.search(hit)
        if a.name.endswith("Call Logs") or a.name.endswith(" Calls"):
            return self.call(hit)
        if "Contacts" in a.name or a.name in CONTACT_ARTIFACTS:
            return self.contact(hit)
        if a.name.startswith(BROWSERS) and re.search(r"Web Visits|Web History|Tab History", a.name):
            return self.web(hit)
        if a.name in EMAIL_ARTIFACTS or (a.name not in NOT_MESSAGES and is_message(self.fields_of.get(a.id) or self.fields(hit))):
            return self.message(hit)
        return self.other(hit)

    @staticmethod
    def fields(hit: Hit) -> list:
        return [fr.field for fr in hit.fragments]

    def app(self, hit: Hit) -> dict:
        out = {}
        named = value_of(hit.by_type("ApplicationName", "ProgramName")) if hit.artifact.name not in APP_USAGE_ARTIFACTS \
            else None
        if named and PACKAGE_RE.match(named):
            out["app"] = named
        elif named and hit.artifact.group in ("Communication", "Email & Calendar"):
            out["app_name"] = named
        prefix = next((p for p in APP_PREFIXES if hit.artifact.name == p or hit.artifact.name.startswith(p + " ")),
                      None)
        if prefix and "app_name" not in out:
            out["app_name"] = prefix
        return out

    def times(self, hit: Hit, roles: dict | None = None) -> list[dict]:
        """Every DateTime fragment; roles maps fragment id -> common role, the rest keep x-axiom roles."""
        roles = roles or {}
        out = []
        for fr in hit.fragments:
            t = tstamp(roles.get(fr.id) or x_role(fr.field.name), fr)
            if t:
                out.append(t)
        return out

    def base(self, rtype: str, hit: Hit, attrs: dict, times=None, parties=None, body=None, files=None,
             missing=None) -> dict:
        attrs = {**attrs, "source_artifact": hit.artifact.name}
        rec = {"type": rtype, "locator": f"Case.mfdb;hit={hit.id}",
               "times": self.times(hit) if times is None else times, "parties": parties or [], "text": body,
               "files": files or [], "attrs": attrs, "raw": raw(hit)}
        if missing:
            rec["missing_files"] = missing
        locations = hit.locations
        if rtype != "media":   # a media hit is the file itself
            own = {i for fr in hit.fragments if fr.field.data_type == "Attachment" and hit.own_file(fr)
                   for i in fr.location_ids}
            own -= {i for fr in hit.fragments if fr.field.data_type != "Attachment" for i in fr.location_ids}
            locations = [loc for loc in locations if loc["hit_location_id"] not in own
                         or loc["location_value"] != "n/a"] or locations
        return with_sources(rec, (source_of(loc) for loc in locations))

    def other(self, hit: Hit, derived: bool = False) -> tuple[dict, list]:
        files, missing, atts = self.files(hit, lambda fr: self.file_role(fr, x_role(fr.field.name)))
        attrs = {"x-axiom.artifact_group": hit.artifact.group}
        if derived:
            attrs["x-axiom.derived"] = True
            attrs["x-axiom.derived_from_artifact"] = value_of(hit.by_name("Artifact"))
            attrs["x-axiom.derived_from_hit"] = value_of(hit.by_name("Artifact ID"))
        return self.base("other", hit, attrs, files=files, missing=missing), atts

    def message(self, hit: Hit) -> tuple[dict, list]:
        a = hit.artifact
        senders = [fr for fr in hit.by_type("PersonSenderIdentifier")]
        recips = [fr for fr in hit.by_type("PersonRecipientIdentifier", "PersonRecipientIdentifierList")]
        cc = [fr for fr in recips if fr.field.name.upper().startswith("CC")]
        bcc = [fr for fr in recips if fr.field.name.upper().startswith("BCC")]
        to = [fr for fr in recips if fr not in cc and fr not in bcc]
        parties = parties_of(senders, "from") + parties_of(to, "to") + parties_of(cc, "cc") + parties_of(bcc, "bcc")
        body_fr = next((fr for fr in hit.by_type("Content") if fr.field.name in TEXT_NAMES and text(fr.value)), None) \
            or first(hit.by_type("HtmlContent"))
        roles = {}
        sent, recv = first(hit.by_type("SentDateTime")), first(hit.by_type("ReceivedDateTime"))
        for fr, role in ((sent, "sent"), (recv, "received")):
            if fr is not None and tstamp(role, fr) and not re.match(r"(message )?created", fr.field.name, re.I):
                roles[fr.id] = role
        if not roles:
            fr = next((f for f in hit.fragments if f.field.content_types & {"DateTime", "CreationDateTime",
                                                                          "SentDateTime", "ReceivedDateTime"}
                       and tstamp("message", f)), None)
            if fr is not None:
                roles[fr.id] = "message"
        for fr in hit.by_type("DeletedDateTime"):
            roles.setdefault(fr.id, "deleted")
        stored_dir = value_of(hit.by_name(*DIRECTION_NAMES))
        from_me = first(hit.by_name("_FromMe"))
        direction = "unknown"
        mtype = value_of(hit.by_type("MessageType"))
        system = (mtype or "").strip().lower() == "system message"
        if stored_dir is not None:
            d = stored_dir.strip().lower()
            direction = "incoming" if d in INCOMING else "outgoing" if d in OUTGOING else "unknown"
        elif from_me is not None and str(from_me.value) in ("0", "1") and not system:
            direction = "outgoing" if str(from_me.value) == "1" else "incoming"
            stored_dir = f"_FromMe={from_me.value}"
        stored_status = value_of(hit.by_name(*STATUS_NAMES))
        files, missing, atts = self.files(hit, lambda fr: self.file_role(fr, "attachment")
                                          if fr.field.content_types & MESSAGE_FILE_TYPES else None)
        body = text(body_fr.value) if body_fr else None
        service = None
        if a.name in EMAIL_ARTIFACTS:
            service = "email"
        else:
            proto = value_of(hit.by_name("Protocol")) if a.name == "Android SMS/MMS" else \
                value_of(hit.by_name("Message Type")) if a.name == "Android Messages" else None
            if proto and proto.lower() in ("sms", "mms", "rcs"):
                service = proto.lower()
        thread_id = value_of(hit.by_type("ThreadIdentifier"))
        attrs = {"direction": direction, "service": service, **self.app(hit),
                 "kind": "system" if system else "text" if body else ("media" if files or missing else None),
                 "thread": {"id": thread_id, "label": None, "is_group": None} if thread_id else None,
                 "subject": value_of(hit.by_type("Subject")) or value_of(hit.by_name("Subject")),
                 "source_message_id": value_of(hit.by_name("Message ID")),
                 "reply_to": value_of(hit.by_name("In Reply To")),
                 "status": None if not stored_status or stored_status.strip().lower() in READ_FLAGS else
                 MSG_STATUS.get(stored_status.strip().lower(), "unknown"),
                 "deleted": boolean(value_of(hit.by_name("Deleted")))}
        if stored_dir is not None:
            attrs["x-axiom.direction"] = stored_dir
        if stored_status is not None:
            attrs["x-axiom.status"] = stored_status
        if mtype is not None:
            attrs["x-axiom.message_type"] = mtype
        return self.base("message", hit, attrs, self.times(hit, roles), parties, body, files, missing), atts

    def call(self, hit: Hit) -> tuple[dict, list]:
        stored_dir = value_of(hit.by_name("Direction"))
        d = (stored_dir or "").strip().lower()
        direction = "incoming" if d in INCOMING else "outgoing" if d in OUTGOING else "unknown"
        stored_status = value_of(hit.by_name("Call Status"))
        roles = {}
        if hit.artifact.name == "Android Call Logs":
            partner = value_of(hit.by_name("Partner"))
            role = {"incoming": "from", "outgoing": "to"}.get(direction, "participant")
            parties = [party(role, partner, value_of(hit.by_name("Partner Name")))] if partner else []
            for fr in hit.by_name("Call Date/Time - UTC (yyyy-mm-dd)"):
                roles[fr.id] = "start"
            for fr in hit.by_name("Call End Date/Time - UTC (yyyy-mm-dd)"):
                roles[fr.id] = "end"
        else:
            parties = parties_of(hit.by_type("PersonSenderIdentifier"), "from") + \
                parties_of(hit.by_type("PersonRecipientIdentifier", "PersonRecipientIdentifierList"), "to")
        dur = next((duration(fr.value) for fr in hit.by_type("Duration") if duration(fr.value) is not None), None)
        files, missing, atts = self.files(hit, lambda fr: x_role(fr.field.name))
        attrs = {"direction": direction, "duration_s": dur, **self.app(hit),
                 "status": CALL_STATUS.get(d2, "unknown") if (d2 := (stored_status or "").strip().lower()) else None}
        if stored_dir is not None:
            attrs["x-axiom.direction"] = stored_dir
        if stored_status is not None:
            attrs["x-axiom.call_status"] = stored_status
        return self.base("call", hit, attrs, self.times(hit, roles), parties, value_of(hit.by_name("Message")),
                         files, missing), atts

    def contact(self, hit: Hit) -> tuple[dict, list]:
        name = value_of(hit.by_name("Display Name", "Full Name", "Name", "WhatsApp Name"))
        parties = []
        for fr in hit.fragments:
            n = fr.field.name
            if fr.field.data_type == "Attachment" or n.startswith("_") or "Account" in n:
                continue
            kind = "phone" if "Phone" in n or n == "PSTN Number" else "email" if "Email" in n and "@" in str(
                fr.value) else \
                "user_id" if re.search(r"\bID\b|UUID", n) else "handle" if n in ("User Name", "Skype Name",
                                                                                 "Legacy User Name") else None
            if kind is None:
                continue
            for v in list_value(fr.value):
                parties.append({"role": "contact", "kind": kind, "value": v,
                                "value_norm": re.sub(r"[^\d+]", "", v) if kind == "phone" else v.lower(),
                                "display_name": name, "is_self": None})
        roles = {fr.id: "last_contacted" for fr in hit.by_name("Last Time Contacted Date/Time - UTC (yyyy-mm-dd)")}
        files, missing, atts = self.files(hit, lambda fr: x_role(fr.field.name) if fr.field.name == "_thumbnail"
                                          else "avatar")
        attrs = {"name": name, "given_name": value_of(hit.by_name("First Name", "Given Name")),
                 "family_name": value_of(hit.by_name("Last Name", "Family Name")),
                 "notes": value_of(hit.by_name("Notes")), **self.app(hit),
                 "account": accounts[0] if len(accounts := list_value(value_of(hit.by_name(
                     "Source Account Name(s)")))) == 1 else None,
                 "deleted": boolean(value_of(hit.by_name("Deleted")))}
        return self.base("contact", hit, attrs, self.times(hit, roles), parties, files=files, missing=missing), atts

    def media(self, hit: Hit) -> tuple[dict, list]:
        self_fr, kind = None, None
        for ok_only in (True, False):   # the main file with content, else the main file that is missing
            for ct, k in SELF_KINDS:
                self_fr = next((fr for fr in hit.fragments if fr.field.data_type == "Attachment" and ct in
                                fr.field.content_types and fr.field.name != "_thumbnail"
                                and (not ok_only or self.probe(fr.id) == "ok")), None)
                if self_fr is not None:
                    kind = k
                    break
            if self_fr is not None:
                break
        files, missing, atts = self.files(hit, lambda fr: "self" if fr is self_fr else self.file_role(
            fr, x_role(fr.field.name)))
        lat, lon = number(value_of(hit.by_type("Latitude"))), number(value_of(hit.by_type("Longitude")))
        ok = isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and -90 <= lat <= 90 and \
            -180 <= lon <= 180 and (lat, lon) != (0, 0)
        dur = next((duration(fr.value) for fr in hit.by_type("Duration") if duration(fr.value) is not None), None)
        attrs = {"media_kind": kind if self_fr is not None and kind else ("other" if self_fr is not None else None),
                 "mime": text(self_fr.value) if self_fr is not None else None,
                 "width": number(value_of(hit.by_name("Original Width"))),
                 "height": number(value_of(hit.by_name("Original Height"))),
                 "duration_s": dur, "camera_make": value_of(hit.by_type("CameraMake")),
                 "camera_model": value_of(hit.by_type("CameraModel")),
                 "latitude": lat if ok else None, "longitude": lon if ok else None, **self.app(hit),
                 "deleted": boolean(value_of(hit.by_name("Deleted")))}
        attrs = {k: v for k, v in attrs.items() if v is not None or k in ("media_kind", "mime")}
        roles = {fr.id: "captured" for fr in hit.by_name("Date/Time Original - UTC (yyyy-mm-dd)")}
        rec = self.base("media", hit, attrs, self.times(hit, roles), files=files, missing=missing)
        if not any(f["role"] == "self" for f in files):   # the media schema requires a file with role self
            return as_other(rec, "media without file"), atts
        return rec, atts

    def location(self, hit: Hit) -> tuple[dict, list]:
        lat, lon = number(value_of(hit.by_type("Latitude"))), number(value_of(hit.by_type("Longitude")))
        if not (isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and -90 <= lat <= 90
                and -180 <= lon <= 180):
            return self.other(hit)
        attrs = {"latitude": lat, "longitude": lon, **self.app(hit)}
        acc = number(value_of(hit.by_name("Accuracy (meters)")))
        if isinstance(acc, (int, float)) and acc >= 0:
            attrs["accuracy_m"] = acc
        files, missing, atts = self.files(hit, lambda fr: self.file_role(fr, x_role(fr.field.name)))
        return self.base("location", hit, attrs, files=files, missing=missing), atts

    def web(self, hit: Hit) -> tuple[dict, list]:
        visits = "Web Visits" in hit.artifact.name
        roles = {}
        tfr = first([f for f in hit.by_type("DateTime" if visits else "LastAccessDateTime") if tstamp("x", f)])
        if tfr is not None:
            roles[tfr.id] = "visited" if visits else "last_visited"
        attrs = {"url": value_of(hit.by_name("URL")) or value_of(hit.by_type("Url")),
                 "scope": "visit" if visits else "url", "title": value_of(hit.by_type("Title")),
                 "browser": next(b for b in BROWSERS if hit.artifact.name.startswith(b)),
                 "visit_count": number(value_of(hit.by_name("Visit Count"))),
                 "typed_count": number(value_of(hit.by_name("Typed Count"))),
                 "transition": value_of(hit.by_name("Transition Type")),
                 "from_url": value_of(hit.by_name("Referrer URL"))}
        attrs = {k: v for k, v in attrs.items() if v is not None or k in ("url", "scope")}
        files, missing, atts = self.files(hit, lambda fr: self.file_role(fr, x_role(fr.field.name)))
        return self.base("web_visit", hit, attrs, self.times(hit, roles), files=files, missing=missing), atts

    def app_usage(self, hit: Hit) -> tuple[dict, list]:
        name = hit.artifact.name
        package = value_of(hit.by_name("Package Name"))
        roles, attrs = {}, {"app": package}
        if name == "Android Usage History" and value_of(hit.by_name("Event Name")) == "package":
            dur = duration(value_of(hit.by_name("Total Time (Seconds)")))
            attrs.update(activity="summary" if dur is not None else "other", duration_s=dur)
            for fr in hit.by_name("Last Active Date/Time - UTC (yyyy-mm-dd)"):
                roles[fr.id] = "last_used"
        else:
            stored = value_of(hit.by_name("Event Type", "Type"))
            attrs.update(activity=ACTIVITY.get((stored or "").strip().lower(), "other"), activity_as_stored=stored)
            for fr in hit.by_name("Event Date/Time - UTC (yyyy-mm-dd)"):
                roles[fr.id] = "occurred"
            for fr in hit.by_name("Recorded Date/Time - UTC (yyyy-mm-dd)"):
                roles[fr.id] = "recorded"
        src = value_of(hit.by_name("Source Package Name"))
        if src is not None:
            attrs["x-axiom.source_package_name"] = src
        files, missing, atts = self.files(hit, lambda fr: x_role(fr.field.name))
        return self.base("app_usage", hit, attrs, self.times(hit, roles), files=files, missing=missing), atts

    def search(self, hit: Hit) -> tuple[dict, list]:
        roles = {}
        tfr = first([f for f in hit.by_type("DateTime") if tstamp("x", f)])
        if tfr is not None:
            roles[tfr.id] = "occurred"
        attrs = {"category": "search", "value": value_of(hit.by_type("SearchTerm")), **self.app(hit)}
        files, missing, atts = self.files(hit, lambda fr: self.file_role(fr, x_role(fr.field.name)))
        return self.base("event", hit, attrs, self.times(hit, roles), files=files, missing=missing), atts


def is_message(fields) -> bool:
    cts = set().union(*(f.content_types for f in fields)) if fields else set()
    has_party = bool(cts & {"PersonSenderIdentifier", "PersonRecipientIdentifier", "PersonRecipientIdentifierList"})
    has_text = any("Content" in f.content_types and not f.name.startswith("_") for f in fields)
    return has_party and has_text


def raw(hit: Hit) -> dict:
    frags = []
    for fr in hit.fragments:
        item = {"hit_fragment_id": fr.id, "field": fr.field.name, "data_type": fr.field.data_type,
                "content_types": sorted(fr.field.content_types), "fragment_definition_id": fr.field.id}
        if fr.field.data_type == "DateTime":
            item.update(unix_timestamp_ms=fr.value, formatted_value=fr.formatted)
        else:
            item["value"] = fr.value
        if fr.location_ids:
            item["hit_location_ids"] = fr.location_ids
        frags.append(item)
    return {"hit_id": hit.id, "scan_id": hit.scan_id, "artifact": hit.artifact.name,
            "artifact_group": hit.artifact.group, "artifact_version_id": hit.artifact.id,
            "artifact_version_record_id": hit.artifact.record_id, "fragments": frags, "locations": hit.locations,
            "media_category": hit.media_category, "hit_hash": hit.hit_hash}
