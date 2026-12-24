# SPDX-License-Identifier: Apache-2.0
"""Write a synthetic Cellebrite UFDR file for tests and load measurements. All content is invented.

Usage: python make_synthetic_ufdr.py <out.ufdr> [--chats N] [--messages-per-chat N] [--attachment-every N] [--incomplete]
                                     [--calls N] [--contacts N] [--locations N] [--filler-files N]
                                     [--filler-size BYTES] [--device-db] [--seed N]

Only structure that is documented in public parsers is used (checked 2026-12-21):
- UFEDLib (github.com/SEilers/UFEDLib, commit df2b125): report.xml at the ZIP root, namespace
  http://pa.cellebrite.com/report/2.0, <project reportVersion=...>, models at depth 3
  (project/decodedData/modelType/model), <field>/<modelField>/<multiModelField>, field names of Chat,
  InstantMessage, Party, Attachment, Call, Contact, ContactEntry (types UserID, PhoneNumber, EMailAddress,
  WebAddress), Location, Coordinate. From reportVersion 8.5 the device info is in DbData/database.db, a
  pg_dump custom-format archive, schema "device_<DeviceId>" (DeviceId from DbData/database.json),
  table "DeviceInfoEntries" with columns EntryName and EntryValue.
- IPED (github.com/sepinf-inc/IPED, UfedXmlReader.java and the test file ufed-model-chat.xml):
  <taggedFiles><file fs= path= size= id= deleted=...>, <timestamp name="CreationTime|ModifyTime|AccessTime">,
  <item name="Local Path">files\\<Category>\\<name></item>, <item name="MD5">, attachment models carrying
  file_id= and the field attachment_extracted_path, model attributes deleted_state, decoding_confidence,
  source_index, extractionId; <value type="TimeStamp" format="TimeStampKnown" formattedTimestamp=...>.

Assumptions (not documented in those sources, kept small on purpose):
- Element names wrapping file metadata (<accessInfo>, <metadata section="File">) and <sourceExtractions>.
- Content values (enumerations such as Direction "Incoming"/"Outgoing", ChatType) are plausible examples.
- File entries in the ZIP are stored (method 0), report.xml is deflated.
- The real DbData database has many more tables; only DeviceInfoEntries is written here.

Phone numbers use the unassigned +999 prefix.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import random
import shutil
import struct
import subprocess
import tempfile
import uuid
import zipfile
import zlib
from pathlib import Path
from xml.sax.saxutils import quoteattr

NS = "http://pa.cellebrite.com/report/2.0"
REPORT_VERSION = "8.5.0.0"
BASE_TIME = datetime.datetime(2026, 3, 1, 8, 0, 0, tzinfo=datetime.timezone.utc)
APPS = ["WhatsApp", "Signal", "Telegram"]
WORDS = ("synthetic test message lorem ipsum meeting tomorrow station coffee train ticket photo call later "
         "address parcel weekend dinner").split()


def ts(dt: datetime.datetime) -> str:
    ms = dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}+00:00"
    return (f'<value type="TimeStamp" format="TimeStampKnown" formattedTimestamp="{dt.strftime("%Y-%m-%dT%H:%M:%S")}'
            f'+00:00">{ms}</value>')


def field(name: str, ftype: str, value) -> str:
    if value is None or value == "":
        return f'<field name="{name}" type="{ftype}"><empty /></field>'
    if ftype == "TimeStamp":
        return f'<field name="{name}" type="TimeStamp">{ts(value)}</field>'
    return f'<field name="{name}" type="{ftype}"><value type="{ftype}"><![CDATA[{value}]]></value></field>'


class Ids:
    def __init__(self, rnd: random.Random):
        self.rnd = rnd
        self.source_index = 1000
        self.extraction: str | None = "0"   # extractionId written on models; None leaves it out

    def uuid(self) -> str:
        return str(uuid.UUID(int=self.rnd.getrandbits(128), version=4))

    def attrs(self, mtype: str, deleted: str = "Intact", extra: str = "") -> str:
        self.source_index += 1
        return (f'type="{mtype}" id="{self.uuid()}" deleted_state="{deleted}" decoding_confidence="High" '
                f'isrelated="False" source_index="{self.source_index}"'
                + (f' extractionId="{self.extraction}"' if self.extraction is not None else "") + extra)


def png(payload: bytes) -> bytes:
    """A valid 1x1 PNG with a tEXt chunk, so every synthetic image has its own content."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"\x00\x00\x00\x00"
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"tEXt", b"Comment\x00" + payload) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def party(ids: Ids, identifier: str, name: str | None, role: str | None, owner: bool) -> str:
    return (f'<model {ids.attrs("Party", "Unknown")}>' + field("Identifier", "String", identifier)
            + (field("Role", "PartyRole", role) if role else "") + field("Name", "String", name)
            + field("IsPhoneOwner", "Boolean", "True" if owner else "False") + "</model>")


def device_db(device_id: str, entries: list[tuple[str, str]], work: Path) -> bytes:
    """pg_dump custom-format archive of schema device_<id> with table DeviceInfoEntries (needs initdb, pg_ctl)."""
    pgbin = next((p for p in sorted(Path("/usr/lib/postgresql").glob("*/bin"), reverse=True)), None)
    initdb = shutil.which("initdb") or (str(pgbin / "initdb") if pgbin else None)
    pg_ctl = shutil.which("pg_ctl") or (str(pgbin / "pg_ctl") if pgbin else None)
    if not initdb or not pg_ctl:
        raise SystemExit("--device-db needs PostgreSQL server binaries (initdb, pg_ctl)")
    data, sock = work / "pgdata", work / "sock"
    sock.mkdir()
    run_as = [] if os.geteuid() != 0 else ["runuser", "-u", "postgres", "--"]
    if run_as:
        shutil.chown(work, "postgres")
        shutil.chown(sock, "postgres")
    subprocess.run(run_as + [initdb, "-D", str(data), "-A", "trust", "-U", "postgres"], check=True, capture_output=True)
    # The server inherits stdout/stderr of pg_ctl, so they go to a log file and not to a pipe we would wait on.
    subprocess.run(run_as + [pg_ctl, "-D", str(data), "-l", str(work / "pg.log"), "-o",
                             f"-k {sock} -c listen_addresses=''", "-w", "start"],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        schema = f"device_{device_id}"
        rows = "".join(f"{i}\t{n}\t{v}\n" for i, (n, v) in enumerate(entries, 1))
        sql = (f'CREATE SCHEMA "{schema}";\nCREATE TABLE "{schema}"."DeviceInfoEntries" '
               f'("Id" integer PRIMARY KEY, "EntryName" text, "EntryValue" text);\n'
               f'COPY "{schema}"."DeviceInfoEntries" ("Id", "EntryName", "EntryValue") FROM stdin;\n{rows}\\.\n')
        subprocess.run(run_as + ["psql", "-h", str(sock), "-U", "postgres", "-q", "-v", "ON_ERROR_STOP=1"],
                       input=sql.encode(), check=True, capture_output=True)
        # Written to a file (not a pipe), so the archive's table of contents carries the data offsets.
        subprocess.run(run_as + ["pg_dump", "-h", str(sock), "-U", "postgres", "-Fc", "-f", str(work / "db.dump"),
                                 "postgres"], check=True, capture_output=True)
        dump = (work / "db.dump").read_bytes()
    finally:
        subprocess.run(run_as + [pg_ctl, "-D", str(data), "-m", "fast", "-w", "stop"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return dump


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out", type=Path)
    ap.add_argument("--chats", type=int, default=3)
    ap.add_argument("--messages-per-chat", type=int, default=4)
    ap.add_argument("--attachment-every", type=int, default=3, help="every n-th message has an image (0 = none)")
    ap.add_argument("--calls", type=int, default=3)
    ap.add_argument("--contacts", type=int, default=3)
    ap.add_argument("--locations", type=int, default=3)
    ap.add_argument("--filler-files", type=int, default=2, help="tagged files that no model references")
    ap.add_argument("--filler-size", type=int, default=2048)
    ap.add_argument("--device-db", action="store_true", help="write DbData/database.db with pg_dump (test machines only)")
    ap.add_argument("--sim", action="store_true",
                    help="add a second extraction (SIM card, extractionId 1) that holds the contacts")
    ap.add_argument("--sd", action="store_true",
                    help="add a third extraction (memory card, extractionId 2, no Device Info) holding the filler files")
    ap.add_argument("--case", action="store_true", help="write <caseInformation> with case and evidence number")
    ap.add_argument("--no-device-info", action="store_true", help="write no Device Info section (e.g. a memory card)")
    ap.add_argument("--unassigned", action="store_true", help="write the last contact without extractionId")
    ap.add_argument("--incomplete", action="store_true",
                    help="also write incomplete items as seen in real UFDRs: messages without body whose attachment "
                         "is a tagged file without content, has only a URL, or is absent; a call without TimeStamp "
                         "and parties; a contact without name and entries; a location without TimeStamp")
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args(argv)
    if a.out.exists():
        raise SystemExit(f"{a.out} exists")
    rnd = random.Random(a.seed)
    ids = Ids(rnd)
    project_id, device_id = ids.uuid(), ids.uuid()
    owner = "+999 0000000"
    files_xml: list[str] = []
    payloads: list[tuple[str, bytes]] = []   # (local path in the ZIP, content)
    file_extraction = ["0"]                  # extractionId written on tagged files

    def tagged(category: str, name: str, device_path: str, data: bytes, when: datetime.datetime,
               extra: dict | None = None) -> tuple[str, str]:
        """A tagged file; its UFED class goes into the metadata item Tags, as in real report.xml files."""
        fid = ids.uuid()
        local = f"files\\{category}\\{name}"
        payloads.append((local.replace("\\", "/"), data))
        items = {"Local Path": local, "MD5": hashlib.md5(data).hexdigest(), "SHA256": hashlib.sha256(data).hexdigest(),
                 "Tags": category, **(extra or {})}
        files_xml.append(
            f'<file fs="Data" fsid="{ids.uuid()}" path={quoteattr(device_path)} size="{len(data)}" id="{fid}" '
            f'extractionId="{file_extraction[0]}" deleted="Intact" embedded="false" isrelated="False">'
            f'<accessInfo><timestamp name="CreationTime">{when.isoformat(timespec="milliseconds")}</timestamp>'
            f'<timestamp name="ModifyTime">{when.isoformat(timespec="milliseconds")}</timestamp></accessInfo>'
            '<metadata section="File">'
            + "".join(f'<item name={quoteattr(k)}><![CDATA[{v}]]></item>' for k, v in items.items())
            + "</metadata></file>")
        return fid, local

    with zipfile.ZipFile(a.out, "w", allowZip64=True) as z, tempfile.TemporaryDirectory() as tmp:
        # Models go to a temporary file first: taggedFiles precede decodedData, and attachments are created
        # while the messages are generated.
        models_path = Path(tmp) / "models.xml"
        with open(models_path, "w", encoding="utf-8") as mf:
            class _Type:
                current = None
            def add(mtype: str, xml: str) -> None:
                if _Type.current != mtype:
                    if _Type.current:
                        mf.write("</modelType>\n")
                    mf.write(f'<modelType type="{mtype}">\n')
                    _Type.current = mtype
                mf.write(xml + "\n")
            n_msg = 0
            for c in range(a.chats):
                app = APPS[c % len(APPS)]
                peer = f"+999 {1000000 + c:07d}"
                start = BASE_TIME + datetime.timedelta(days=c)
                msgs = []
                for m in range(a.messages_per_chat):
                    n_msg += 1
                    when = start + datetime.timedelta(minutes=7 * m)
                    out = m % 2 == 1
                    body = " ".join(rnd.choice(WORDS) for _ in range(rnd.randint(3, 12)))
                    att = ""
                    if a.attachment_every and n_msg % a.attachment_every == 0:
                        name = f"IMG-{when:%Y%m%d}-WA{n_msg:06d}.png"
                        fid, local = tagged("Image", name, f"/data/media/0/{app}/Media/{name}",
                                            png(f"synthetic image {n_msg}".encode()), when)
                        att = (f'<model {ids.attrs("Attachment", extra=f" file_id={quoteattr(fid)}")}>'
                               + field("Filename", "String", name) + field("ContentType", "String", "image/png")
                               + field("attachment_extracted_path", "String", local) + "</model>")
                    msgs.append(
                        f'<model {ids.attrs("InstantMessage", "Deleted" if m == 5 else "Intact")}>'
                        + field("Source", "String", app)
                        + '<modelField name="From" type="Party">'
                        + party(ids, owner if out else peer, None if out else f"Synthetic Peer {c}", "From", out)
                        + "</modelField>"
                        + '<multiModelField name="To" type="Party">'
                        + party(ids, peer if out else owner, f"Synthetic Peer {c}" if out else None, "To", not out)
                        + "</multiModelField>"
                        + field("Body", "String", body) + field("Identifier", "String", ids.uuid().replace("-", "").upper())
                        + field("TimeStamp", "TimeStamp", when)
                        + field("DateRead", "TimeStamp", when + datetime.timedelta(minutes=1) if not out else None)
                        + f'<multiModelField name="Attachments" type="Attachment">{att}</multiModelField>'
                        + field("Status", "MessageStatus", "Sent" if out else "Read")
                        + field("Type", "InstantMessageType", "AppMessage")
                        + field("SourceApplication", "String", app) + "</model>")
                add("Chat",
                    f'<model {ids.attrs("Chat")}>' + field("Source", "String", app)
                    + field("Id", "String", f"{peer.replace(' ', '')}@synthetic.chat") + field("Name", "String", f"Synthetic Peer {c}")
                    + field("ChatType", "ChatType", "OneOnOne") + field("StartTime", "TimeStamp", start)
                    + '<multiModelField name="Participants" type="Party">'
                    + party(ids, peer, f"Synthetic Peer {c}", None, False) + party(ids, owner, None, None, True)
                    + "</multiModelField>"
                    + '<multiModelField name="Messages" type="InstantMessage">' + "".join(msgs) + "</multiModelField></model>")
            for i in range(a.calls):
                when = BASE_TIME + datetime.timedelta(hours=3 * i)
                out = i % 2 == 0
                peer = f"+999 {2000000 + i:07d}"
                add("Call",
                    f'<model {ids.attrs("Call")}>' + field("Source", "String", "Phone")
                    + field("Direction", "CallDirection", "Outgoing" if out else "Incoming")
                    + field("Status", "CallStatus", "Missed" if not out else "Established")
                    + field("TimeStamp", "TimeStamp", when) + field("Duration", "TimeSpan", f"00:{i % 60:02d}:{(7 * i) % 60:02d}")
                    + field("VideoCall", "Boolean", "False")
                    + '<multiModelField name="Parties" type="Party">'
                    + party(ids, owner, None, "From" if out else "To", True)
                    + party(ids, peer, f"Synthetic Caller {i}", "To" if out else "From", False)
                    + "</multiModelField></model>")
            for i in range(a.contacts):
                ids.extraction = "1" if a.sim else "0"
                if a.unassigned and i == a.contacts - 1:
                    ids.extraction = None
                add("Contact",
                    f'<model {ids.attrs("Contact")}>' + field("Source", "String", "Phone")
                    + field("Name", "String", f"Synthetic Contact {i}") + field("Account", "String", None)
                    + field("TimeCreated", "TimeStamp", BASE_TIME - datetime.timedelta(days=i))
                    + '<multiModelField name="Entries" type="ContactEntry">'
                    + f'<model {ids.attrs("PhoneNumber")}>' + field("Category", "String", "Mobile")
                    + field("Value", "String", f"+999 {3000000 + i:07d}") + "</model>"
                    + f'<model {ids.attrs("EMailAddress")}>' + field("Category", "String", "Home")
                    + field("Value", "String", f"contact{i}@example.invalid") + "</model>"
                    + "</multiModelField></model>")
            ids.extraction = "0"
            for i in range(a.locations):
                add("Location",
                    f'<model {ids.attrs("Location")}>' + field("Source", "String", "Google Maps")
                    + field("TimeStamp", "TimeStamp", BASE_TIME + datetime.timedelta(minutes=13 * i))
                    + field("Name", "String", f"Synthetic place {i}")
                    + '<modelField name="Position" type="Coordinate">'
                    + f'<model {ids.attrs("Coordinate")}>' + field("Latitude", "Double", f"{50 + (i % 1000) / 1000:.6f}")
                    + field("Longitude", "Double", f"{8 + (i % 997) / 1000:.6f}") + "</model></modelField>"
                    + field("GpsHorizontalAccuracy", "Double", "12.5") + "</model>")
            if a.incomplete:
                when = BASE_TIME + datetime.timedelta(days=30)
                fid, local = tagged("Image", "missing.jpg", "/data/media/0/DCIM/missing.jpg", b"\xff\xd8\xff", when)
                payloads.pop()   # listed in taggedFiles, content not in the ZIP
                tagged("Video", "VID_0001.mp4", "/data/media/0/DCIM/Camera/VID_0001.mp4", b"\x00\x00\x00\x18ftypmp42",
                       when, {"EXIFCaptureTime": "2026-02-01T10:00:00.000+01:00", "Width": "1920", "Height": "1080",
                              "EXIFCameraMaker": "Synthetic", "EXIFCameraModel": "Cam 1",
                              "Associated Location Latitude": "50.1", "Associated Location Longitude": "8.6",
                              "ExifEnumOrientation": "1"})
                tagged("Document", "report.pdf", "/data/media/0/Download/report.pdf", b"%PDF-1.4 synthetic", when,
                       {"Capture Timestamp": "01/02/2026 10:00:00"})
                tagged("Database", "app.db", "/data/data/com.example/databases/app.db", b"SQLite format 3\x00", when)
                no_content = (f'<model {ids.attrs("Attachment", extra=f" file_id={quoteattr(fid)}")}>'
                              + field("Filename", "String", "missing.jpg")
                              + field("ContentType", "String", "image/jpeg") + "</model>")
                url_only = (f'<model {ids.attrs("Attachment")}>'
                            + field("URL", "String", "https://example.invalid/shared/item") + "</model>")
                for i, (att, state) in enumerate(((no_content, "Intact"), (url_only, "Intact"), ("", "Deleted"))):
                    add("InstantMessage",
                        f'<model {ids.attrs("InstantMessage", state)}>' + field("Source", "String", "WhatsApp")
                        + '<modelField name="From" type="Party">' + party(ids, "+999 4000000", None, "From", False)
                        + "</modelField>"
                        + field("TimeStamp", "TimeStamp", when + datetime.timedelta(minutes=i))
                        + f'<multiModelField name="Attachments" type="Attachment">{att}</multiModelField>'
                        + field("Type", "InstantMessageType", "AppMessage") + "</model>")
                add("Call", f'<model {ids.attrs("Call")}>' + field("Source", "String", "Synthetic VoIP")
                    + field("Direction", "CallDirection", "Incoming") + "</model>")
                add("Contact", f'<model {ids.attrs("Contact")}>' + field("Source", "String", "Phone") + "</model>")
                add("Location",
                    f'<model {ids.attrs("Location")}>' + field("Source", "String", "Google Maps")
                    + '<modelField name="Position" type="Coordinate">'
                    + f'<model {ids.attrs("Coordinate")}>' + field("Latitude", "Double", "50.5")
                    + field("Longitude", "Double", "8.5") + "</model></modelField></model>")
            if _Type.current:
                mf.write("</modelType>\n")
        n_attach = len(payloads)
        fillers = []
        file_extraction[0] = "2" if a.sd else "0"
        for i in range(a.filler_files):
            when = BASE_TIME - datetime.timedelta(hours=i)
            name = f"file{i:07d}.bin"
            data = rnd.randbytes(a.filler_size)
            tagged("Uncategorized", name, f"/data/data/com.example.synthetic/files/{name}", data, when)
            fillers.append(payloads.pop())
        info = zipfile.ZipInfo("report.xml", date_time=(2026, 3, 1, 8, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        with z.open(info, "w", force_zip64=True) as zi:
            w = lambda s: zi.write(s.encode("utf-8"))
            w('<?xml version="1.0" encoding="utf-8"?>\n')
            w(f'<project id="{project_id}" name="Synthetic UFDR" reportVersion="{REPORT_VERSION}" licenseID="" '
              f'containsGarbage="False" extractionType="FileSystem" xmlns="{NS}">\n')
            w('<sourceExtractions><extractionInfo id="0" name="Synthetic extraction" isCustomName="False" '
              'type="FileSystem" deviceName="Synthetic phone" fullName="Synthetic phone" index="0" IsPartialData="False" />'
              + ('<extractionInfo id="1" name="SIM" isCustomName="False" type="SIM" deviceName="SIM" '
                 'fullName="Synthetic SIM card" index="1" IsPartialData="False" />' if a.sim else "")
              + ('<extractionInfo id="2" name="SD Card" isCustomName="False" type="FileSystem" deviceName="SD Card" '
                 'fullName="Synthetic memory card" index="2" IsPartialData="False" />' if a.sd else "")
              + '</sourceExtractions>\n')
            info_items = [("0", "DeviceInfoSelectedManufacturer", "Synthetic"), ("0", "IMEI", "000000000000000")]
            if a.sim:
                info_items.append(("1", "ICCID", "89000000000000000000"))
            if a.case:   # structure as UFEDLib CaseInformation.cs reads it; labels as in Cellebrite reports
                w('<caseInformation>' + "".join(
                    f'<field name="{n}" isSystem="False"><![CDATA[{v}]]></field>'
                    for n, v in (("Case number", "SYNTH-CASE-0001"), ("Evidence number", "SYNTH-EX-0001"),
                                 ("Examiner name", "Synthetic Examiner"))) + '</caseInformation>\n')
            if a.no_device_info:
                info_items = []
            w('<metadata section="Device Info">' + "".join(
                f'<item id="{ids.uuid()}" name="{n}" sourceExtraction="{e}"><![CDATA[{v}]]></item>'
                for e, n, v in info_items) + "</metadata>\n")
            w("<taggedFiles>\n")
            for x in files_xml:
                w(x + "\n")
            w("</taggedFiles>\n<decodedData>\n")
            with open(models_path, encoding="utf-8") as mf:
                for block in iter(lambda: mf.read(1 << 20), ""):
                    w(block)
            w("</decodedData>\n</project>\n")
        for local, data in payloads + fillers:
            z.writestr(zipfile.ZipInfo(local, date_time=(2026, 3, 1, 8, 0, 0)), data, zipfile.ZIP_STORED)
        entries = [("Manufacturer", "Synthetic"), ("Model", "Synthetic phone"), ("IMEI", "000000000000000"),
                   ("OS Version", "15")]
        z.writestr("DbData/database.json", json.dumps({"DeviceId": device_id}), zipfile.ZIP_DEFLATED)
        if a.device_db:
            z.writestr("DbData/database.db", device_db(device_id, entries, Path(tmp)), zipfile.ZIP_STORED)
    print(f"{a.out}: {n_msg} messages in {a.chats} chats, {a.calls} calls, {a.contacts} contacts, "
          f"{a.locations} locations, {n_attach} attachments, {len(fillers)} other files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
