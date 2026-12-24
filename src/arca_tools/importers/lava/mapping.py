# SPDX-License-Identifier: Apache-2.0
"""LAVA rows -> ARCA v0.1 records (spec 8.4 importer output).

The mapping only reads one artifact description from _lava_data.lava and its rows as dicts, so it is independent of
how the rows are read. Every row is kept complete in `raw` (blobs as base64).

LAVA facts used (ALEAPP scripts/lavafuncs.py, commit e3943c8, 2026-12-24, and checked on ALEAPP 2026.5.2-dev output):
- object_columns name a type per column: datetime, date, media, number, phonenumber, latitude, longitude, hash.
- datetime: Unix seconds in UTC, possibly with a fraction. If the LEAPP could not parse a value it stores the text
  unchanged; that text is kept as raw with encoding x-lava.text and no utc.
- date: text YYYY-MM-DD without time or zone; encoding iso8601, precision day, no utc (not turned into midnight UTC).
- media: one media reference id, or a JSON list of ids, resolved through the view _lava_media_info.
- data_views.conversation names the columns of a message view (text, time, sender, direction, thread, media).

Generic rules (all artifacts):
- times: every datetime and date column, role x-lava.<column>, except where a table below names a role.
- parties: every phonenumber column, role x-lava.<column>, kind phone.
- files: every media column; role attachment for messages, x-lava.<column> otherwise.

Messages (artifacts with a conversation view):
- text = textColumn; timeColumn -> role `message` (the view does not say whether it is the sent or received time).
- direction: the view's directionSentValue -> outgoing; Incoming or Received -> incoming; an empty cell and every
  other value (seen: '0', '3') -> unknown. The value as stored is kept as x-lava.direction. LAVA itself shows every
  value that is not the sent value as received; that is a display rule, not a statement of the LEAPP.
- from party = senderColumn, except for outgoing rows of a view with sentMessageStaticLabel: LAVA replaces the
  sender of those rows with the label, and in such views the sender column of an outgoing row can hold the partner.
  is_self stays null. kind: phone if the column is a phonenumber column or the value looks like a number, email if
  it has an @, else other (the view does not say whether it is a name or a handle).
- thread: id = conversationDiscriminatorColumn, label = conversationLabelColumn; is_group null.
- service null; source_artifact = artifact name.
- Rows of one message: MERGE_ATTACHMENT_ROWS lists artifacts that write one row per attachment (rows identical in
  every column except the listed attachment columns). Such rows become one message with all files; raw keeps every
  row. Other repeated rows are separate records.
- kind: text if there is text, media if a file is stored, else from MESSAGE_KIND_COLUMNS where the LEAPP states the
  kind in a column (e.g. WhatsApp 'System Message' -> system). A message that has none of these is kept as `other`
  by the importer (arca_tools.importers.common).

Artifacts with their own table (TABLES): calls, contacts, web history, app usage, locations. See the functions.
Everything else -> other.
"""
from __future__ import annotations

import base64
import datetime
import json
import re

PLUGIN = {"name": "lava-importer", "version": "0.1.0"}
PHONE_RE = re.compile(r"^\+?[\d\s()./-]{5,}$")
HTML_TAG_RE = re.compile(r"<[^>]*>")
DUR_RE = re.compile(r"^(?:(\d+)\.)?(\d{1,2}):(\d{2}):(\d{2})(?:\.(\d+))?$")
INCOMING_VALUES = {"incoming", "received"}

# Seen on ALEAPP 2026.5.2-dev output: rows of one message that differ only in these columns (one row per attachment).
# The ALEAPP source of these artifacts was not checked.
MERGE_ATTACHMENT_ROWS = {
    "get_sms_mms_mms": {"media"},
    "get_sms_mms_combined": {"media"},
    "get_googlemessages": {"attachment_byte_size", "attachment_location"},
}
# Message kind from a column in which the LEAPP states the kind of message, for messages without text and file.
# Values as written by ALEAPP 2026.5.2-dev (WhatsApp column Message Type); other values give no kind.
_WHATSAPP_KINDS = ("message_type", {"System Message": "system", "Live Location": "location",
                                    "Static Location": "location", "Call": "call_event"})
MESSAGE_KIND_COLUMNS = {"get_whatsapp_group_messages": _WHATSAPP_KINDS,
                        "get_whatsapp_one_to_one_messages": _WHATSAPP_KINDS}


def utc_from_unix(seconds: float) -> str | None:
    try:
        dt = datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    frac = f".{dt.microsecond:06d}".rstrip("0") if dt.microsecond else ""
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + frac + "Z"


def tstamp(role: str, value, ctype: str = "datetime") -> dict | None:
    """Timestamp object for one LAVA cell; None for an empty cell."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if ctype == "date":
        ok = isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)
        return {"role": role, "raw": value, "encoding": "iso8601" if ok else "x-lava.text", "utc": None,
                "tz_assumed": "unknown" if ok else None, "precision": "day" if ok else None,
                "source_note": "LAVA date column: date without time or zone"}
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return {"role": role, "raw": value if isinstance(value, (str, int, float)) else str(value),
                "encoding": "x-lava.text", "utc": None, "tz_assumed": None, "precision": None,
                "source_note": "LAVA datetime column holding text: the LEAPP could not parse the value"}
    return {"role": role, "raw": value, "encoding": "unix_seconds", "utc": utc_from_unix(value), "tz_assumed": None,
            "precision": "s" if isinstance(value, int) else None,
            "source_note": "Unix seconds UTC as written by the LEAPP; the value stored by the app is not in LAVA"}


def json_value(v):
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {"base64": base64.b64encode(bytes(v)).decode("ascii")}
    return v


def text(v) -> str | None:
    if v is None:
        return None
    s = v if isinstance(v, str) else str(json_value(v))
    return s if s.strip() else None


def kind_of(value: str, phone_column: bool = False) -> str:
    if phone_column or PHONE_RE.match(value):
        return "phone"
    if "@" in value:
        return "email"
    return "other"


def party(role: str, value, phone_column: bool = False, display_name=None) -> dict | None:
    value = text(value)
    if value is None:
        return None
    kind = kind_of(value, phone_column)
    return {"role": role, "kind": kind, "value": value,
            "value_norm": re.sub(r"[^\d+]", "", value) if kind == "phone" else value.lower(),
            "display_name": display_name, "is_self": None}


def boolean(v) -> bool | None:
    return {"yes": True, "true": True, "1": True, "no": False, "false": False, "0": False}.get(str(v).strip().lower()) \
        if v is not None else None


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


def duration(v) -> float | None:
    m = DUR_RE.match(str(v or "").strip())
    if not m:
        return None
    s = int(m[1] or 0) * 86400 + int(m[2]) * 3600 + int(m[3]) * 60 + int(m[4])
    return s + float("0." + m[5]) if m[5] else s


def x_role(column: str) -> str:
    return "x-lava." + re.sub(r"[^a-z0-9_.-]", "_", column.lower())


class Artifact:
    """One artifact of _lava_data.lava with its column types."""

    def __init__(self, category: str, art: dict):
        self.category, self.art = category, art
        self.name = art.get("name") or art["tablename"]
        self.table = art["tablename"]
        self.types = {c["name"]: c["type"] for c in art.get("object_columns") or ()}
        self.conv = (art.get("data_views") or {}).get("conversation")

    def columns_of(self, ctype: str) -> list[str]:
        return [c for c, t in self.types.items() if t == ctype]


class Mapper:
    """Turns LAVA rows into records. `resolve_media(ref)` returns the sha256 of a stored file or None."""

    def __init__(self, resolve_media):
        self.resolve_media = resolve_media
        self.warnings: list[str] = []

    # ------------------------------------------------------------------ generic parts
    def times(self, a: Artifact, row: dict, roles: dict[str, str] | None = None) -> list[dict]:
        roles = roles or {}
        out = []
        for c, t in a.types.items():
            if t in ("datetime", "date") and c in row:
                ts = tstamp(roles.get(c, x_role(c)), row[c], t)
                if ts:
                    out.append(ts)
        return out

    def phone_parties(self, a: Artifact, row: dict, skip=()) -> list[dict]:
        return [p for c in a.columns_of("phonenumber") if c in row and c not in skip
                for p in [party(x_role(c), row[c], True)] if p]

    def media_refs(self, value) -> list:
        if value is None or value == "":
            return []
        if isinstance(value, str) and value.startswith("["):
            try:
                return [v for v in json.loads(value) if v]
            except ValueError:
                return [value]
        return [value]

    def files(self, a: Artifact, rows: list[dict], role: str | None = None) -> list[dict]:
        out, seen = [], set()
        for row in rows:
            for c in a.columns_of("media"):
                for ref in self.media_refs(row.get(c)):
                    sha = self.resolve_media(str(ref))
                    if sha is None:
                        self.warnings.append(f"{a.table}: media reference not resolved")
                    elif sha not in seen:
                        seen.add(sha)
                        out.append({"sha256": sha, "role": role or x_role(c)})
        return out

    @staticmethod
    def raw(row: dict) -> dict:
        return {k: json_value(v) for k, v in row.items() if k != "_rowid"}

    @staticmethod
    def locator(a: Artifact, rows: list[dict]) -> str:
        ids = ",".join(str(r["_rowid"]) for r in rows)
        return f"_lava_artifacts.db;table={a.table};rowid{'s' if len(rows) > 1 else ''}={ids}"

    def base(self, rtype: str, a: Artifact, rows: list[dict], attrs: dict, times=None, parties=None, files=None,
             body=None) -> dict:
        row = rows[0]
        attrs = {**attrs, "source_artifact": a.name}
        return {"type": rtype, "locator": self.locator(a, rows),
                "times": self.times(a, row) if times is None else times,
                "parties": self.phone_parties(a, row) if parties is None else parties, "text": body,
                "files": self.files(a, rows) if files is None else files, "attrs": attrs,
                "raw": self.raw(row) if len(rows) == 1 else {"lava_rows": [dict(self.raw(r), _rowid=r["_rowid"])
                                                                           for r in rows]}}

    # ------------------------------------------------------------------ messages
    def message(self, a: Artifact, rows: list[dict]) -> dict:
        conv, row = a.conv, rows[0]
        col = lambda key: row.get(conv[key]) if conv.get(key) in row else None   # noqa: E731
        stored = col("directionColumn")
        if conv.get("directionColumn") in row and text(stored) is not None:
            if str(stored) == str(conv.get("directionSentValue")):
                direction = "outgoing"
            elif str(stored).strip().lower() in INCOMING_VALUES:
                direction = "incoming"
            else:
                direction = "unknown"
        else:
            direction = "unknown"
        sender_col = conv.get("senderColumn")
        parties = []
        if not (direction == "outgoing" and conv.get("sentMessageStaticLabel")):
            p = party("from", col("senderColumn"), a.types.get(sender_col) == "phonenumber")
            if p:
                parties.append(p)
        parties += self.phone_parties(a, row, skip={sender_col})
        tcol = conv.get("timeColumn")
        times = self.times(a, row, {tcol: "message"} if tcol else None)
        files = self.files(a, rows, "attachment")
        body = text(col("textColumn"))
        thread_id = text(col("conversationDiscriminatorColumn"))
        kind = "text" if body else ("media" if files else None)
        if kind is None and a.table in MESSAGE_KIND_COLUMNS:
            column, kinds = MESSAGE_KIND_COLUMNS[a.table]
            kind = kinds.get(row.get(column))
        attrs = {"direction": direction, "service": None, "kind": kind,
                 "thread": {"id": thread_id, "label": text(col("conversationLabelColumn")), "is_group": None}
                 if thread_id else None}
        if stored is not None:
            attrs["x-lava.direction"] = json_value(stored)
        return self.base("message", a, rows, attrs, times, parties, files, body)

    # ------------------------------------------------------------------ tables with their own mapping
    def calllog(self, a: Artifact, row: dict) -> dict:
        """ALEAPP get_calllog. Raw call type = Android CallLog.Calls.TYPE (Android SDK documentation): 1 incoming,
        2 outgoing, 3 missed (documented as missed incoming), 4 voicemail, 5 rejected, 6 blocked, 7 answered
        externally (documented as incoming, answered on another device). Type is shown with HTML icon markup,
        kept as x-lava.call_type without the markup. Call Date: role x-lava.call_date (start or end not stated)."""
        raw_type = str(row.get("raw_call_type_as_stored") or "").strip()
        direction = {"1": "incoming", "2": "outgoing", "3": "incoming", "7": "incoming"}.get(raw_type, "unknown")
        status = {"3": "missed", "5": "rejected", "6": "blocked"}.get(raw_type)
        role = {"incoming": "from", "outgoing": "to"}.get(direction, "participant")
        p = party(role, row.get("partner"), True)
        attrs = {"direction": direction, "duration_s": number(row.get("duration_in_secs")), "status": status,
                 "app": text(row.get("phone_account_package")), "deleted": boolean(row.get("deleted")),
                 "x-lava.call_type": text(HTML_TAG_RE.sub("", str(row.get("type") or "")).strip()),
                 "x-lava.call_features": text(row.get("call_features"))}
        return self.base("call", a, [row], attrs, parties=[p] if p else [], body=text(row.get("transcription")))

    def contacts(self, a: Artifact, row: dict) -> dict:
        """ALEAPP contacts: Contact Last Updated -> modified."""
        name = text(row.get("display_name"))
        parties = [p for p in (party("contact", row.get("phone_number"), True, name),
                               party("contact", row.get("email_address"), False, name)) if p]
        attrs = {"name": name, "account": text(row.get("account_name_as_stored")),
                 "x-lava.account_type": text(row.get("account_type_as_stored"))}
        return self.base("contact", a, [row], attrs, self.times(a, row, {"contact_last_updated": "modified"}),
                         parties)

    def web(self, a: Artifact, row: dict) -> dict:
        """Chromium and Firefox web history. Visits tables -> scope visit (role visited), history tables -> scope
        url (role last_visited)."""
        spec = WEB_TABLES[a.table]
        attrs = {"url": text(row.get("url")), "scope": spec["scope"], "title": text(row.get("title")),
                 "browser": text(row.get(spec.get("browser", "browser_name"))),
                 "visit_count": number(row.get("visit_count")), "typed_count": number(row.get("typed_count")),
                 "typed": boolean(row.get("typed")) if "typed" in row else None,
                 "hidden": True if str(row.get("hidden") or "").lower() == "yes" else None,
                 "transition": text(row.get(spec["transition"])) if spec.get("transition") else None,
                 "duration_s": duration(row.get("duration")),
                 "source_visit_id": text(row.get(spec["id"])) if spec.get("id") else None,
                 "from_url": text(row.get("from_visit_url"))}
        if a.table == "get_firefox_history":
            attrs["hidden"] = boolean(row.get("hidden"))
        if "transition_as_stored" in row:
            attrs["x-lava.transition_as_stored"] = text(row.get("transition_as_stored"))
        attrs = {k: v for k, v in attrs.items() if v is not None or k in ("url", "scope")}
        return self.base("web_visit", a, [row], attrs, self.times(a, row, {spec["time"]: spec["role"]}))

    def usagestats(self, a: Artifact, row: dict) -> dict:
        """ALEAPP get_usagestats. usage_type event-log: one usage event; event types per Android
        UsageEvents.Event (SDK documentation): ACTIVITY_RESUMED = MOVE_TO_FOREGROUND -> foreground,
        ACTIVITY_PAUSED = MOVE_TO_BACKGROUND -> background, ACTIVITY_STOPPED -> stop, others -> other; time ->
        occurred. usage_type packages: summary over the interval (daily, weekly, monthly, yearly) with
        Time Active and App Launch Count; time -> last_used. Other rows -> other."""
        utype, package = row.get("usage_type"), text(row.get("package"))
        if not package or utype not in ("event-log", "packages"):
            return self.other(a, [row])
        attrs = {"app": package, "component": text(row.get("class")), "user": text(row.get("user_uid")),
                 "activity_as_stored": text(row.get("event_type"))}
        if utype == "event-log":
            attrs["activity"] = {"ACTIVITY_RESUMED": "foreground", "ACTIVITY_PAUSED": "background",
                                 "ACTIVITY_STOPPED": "stop"}.get(row.get("event_type") or "", "other")
            role = "occurred"
        else:
            ms = number(row.get("time_active_ms"))
            attrs.update(activity="summary", duration_s=ms / 1000 if isinstance(ms, (int, float)) else None,
                         launch_count=number(row.get("app_launch_count")),
                         period={"daily": "day", "weekly": "week", "monthly": "month", "yearly": "year"}.get(
                             row.get("interval"), "other"))
            role = "last_used"
        attrs["x-lava.usage_type"] = utype
        return self.base("app_usage", a, [row], attrs, self.times(a, row, {"timestamp_last_time_active": role}))

    def location(self, a: Artifact, row: dict) -> dict:
        """Positions. Times keep x-lava roles (the artifacts do not say whether a time is the fix time).
        accuracy_m, altitude_m and speed_ms are only used where the LEAPP names the unit in the column."""
        lat, lon = number(row.get("latitude")), number(row.get("longitude"))
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)) or not -90 <= lat <= 90 \
                or not -180 <= lon <= 180:
            return self.other(a, [row])
        attrs = {"latitude": lat, "longitude": lon}
        for attr, column in (("accuracy_m", "accuracy_m"), ("altitude_m", "altitude_m"), ("speed_mps", "speed_ms")):
            v = number(row.get(column))
            if isinstance(v, (int, float)) and not (attr == "accuracy_m" and v < 0):
                attrs[attr] = v
        src = str(row.get("source") or "").upper() if a.table == "get_appsemloc" else ""
        if src:
            attrs["fix_source"] = {"GPS": "gps", "WIFI": "wifi", "CELL": "cell"}.get(src, "unknown")
            attrs["x-lava.source"] = row.get("source")
        return self.base("location", a, [row], attrs)

    def other(self, a: Artifact, rows: list[dict]) -> dict:
        return self.base("other", a, rows, {"x-lava.table": a.table})

    def records(self, a: Artifact, rows: list[dict]):
        """Records for the rows of one message, or for one row."""
        if a.conv:
            yield self.message(a, rows)
            return
        for row in rows:
            handler = TABLES.get(a.table)
            yield handler(self, a, row) if handler else self.other(a, [row])


WEB_TABLES = {
    "get_chromewebvisits": {"scope": "visit", "time": "visit_timestamp", "role": "visited",
                            "transition": "core_transition_interpretation"},
    "get_firefox_visits": {"scope": "visit", "time": "visit_date", "role": "visited", "transition": "visit_type",
                           "id": "visit_id", "browser": "browser"},
    "get_chrome": {"scope": "url", "time": "last_visit_time", "role": "last_visited", "id": "id"},
    "get_firefox_history": {"scope": "url", "time": "last_visit_date", "role": "last_visited", "browser": "browser"},
}
LOCATION_TABLES = ("get_appsemloc", "get_life360_locations", "gmsodlhpathpoints")
TABLES = {"get_calllog": Mapper.calllog, "contacts": Mapper.contacts, "get_usagestats": Mapper.usagestats,
          **{t: Mapper.web for t in WEB_TABLES}, **{t: Mapper.location for t in LOCATION_TABLES}}
