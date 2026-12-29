"""CalDAV (Nextcloud calendar): list/resolve calendars, read events
(PROPFIND Depth 1 with <c:calendar-data/> — REPORT calendar-query is
broken on many Nextcloud versions), create/update events (ICS PUT).

All calls authenticate with the room's app password
((user, password) tuple from .room.json). The text escape helpers
(ics_escape/ics_unescape) are shared with the CardDAV module — the
escape set is the same (RFC 5545 3.3.11 / RFC 6350 3.2.10).
"""

import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote
from xml.sax.saxutils import unescape

from . import net

from .config import NEXTCLOUD_URL
from .dav import dbg


def ics_escape(text):
    """Escape a text property value (RFC 5545 3.3.11): backslash, semicolon,
    comma, line breaks."""
    text = (text or "").replace("\\", "\\\\")
    return text.replace(";", "\\;").replace(",", "\\,") \
        .replace("\r\n", "\\n").replace("\n", "\\n") \
        .replace("\r", "\\n")


def ics_unescape(value):
    """Reverse ics_escape on a parsed text property value."""
    return (value or "").replace("\\n", "\n").replace("\\,", ",") \
        .replace("\\;", ";").replace("\\\\", "\\")


def caldav_base(user):
    return (NEXTCLOUD_URL.rstrip("/") + "/remote.php/dav/calendars/"
            + str(user).split("@", 1)[0])


def _ics_dt(value):
    """DTSTART/DTEND (compact RFC5545, ISO, date, UTC, TZID=...) -> naive
    datetime (UTC for offset values), or None."""
    v = re.sub(r"^TZID=[^:]+:", "", (value or "").strip())
    if re.match(r"^\d{4}-\d{2}-\d{2}", v):
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt.astimezone(timezone.utc).replace(tzinfo=None) \
            if dt.tzinfo is not None else dt
    m = re.match(r"^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})"
                r"([+-]\d{4}|Z)?)?$", v)
    if not m:
        return None
    y, mo, d, h, mi, s, off = m.groups()
    try:
        dt = datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0),
                      int(s or 0))
    except ValueError:
        return None
    shift = 0
    if off and off != "Z":
        sign = -1 if off[0] == "-" else 1
        shift = sign * (int(off[1:3]) * 3600 + int(off[3:5]) * 60)
    return dt - timedelta(seconds=shift)


def _rfc3339(value):
    """RFC3339 (or date) -> naive UTC datetime, or None."""
    v = (value or "").strip()
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def _vevents(ics):
    """All VEVENTs of an ICS text as dicts — everything readable: the
    basic properties, recurrence, organizer/attendees and the VALARMs
    (alerts/notifications). The start/end keys hold the raw ICS values
    (what the client should show); _start/_end are the parsed naive
    datetimes used for the range filter."""
    text = re.sub(r"\r?\n[ \t]", "", ics)  # unfold ICS continuation

    def _alarm(blk):
        """VALARM block -> {action, minutes? or trigger?, description?}."""
        def g(tag):
            mm = re.search(r"^" + tag + r"(?::|;[^:]*)?(.*)$", blk,
                           re.M | re.I)
            return ics_unescape(mm.group(1).strip()) if mm else ""

        m = re.search(r"^TRIGGER(;[^:]*)?:(.*)$", blk, re.M | re.I)
        val = m.group(2).strip() if m else ""
        out = {"action": (g("ACTION") or "DISPLAY").upper()}
        if re.match(r"^\d{4}-\d{2}-\d{2}", val):  # absolute trigger
            dt = _ics_dt(val)
            if dt:
                out["trigger"] = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        elif val and val[0] in "+-":  # relative (PT.. duration)
            m2 = re.fullmatch(r"([+-])P(?:(\d+)D)?"
                              r"(?:T(?:(\d+)H)?(?:(\d+)M)?"
                              r"(?:(\d+)S)?)?", val)
            if m2:
                hours = int(m2.group(3) or 0)
                minutes = int(m2.group(4) or 0)
                out["minutes"] = (-hours * 60 - minutes
                                  if m2.group(1) == "-"
                                  else hours * 60 + minutes)
        desc = g("DESCRIPTION")
        if desc:
            out["description"] = desc
        return out

    def _attendee(val):
        """ATTENDEE value -> {email, cn?}; ignores non-mailto values."""
        email = val.split(":", 1)[-1].strip()
        if not email.startswith("mailto:"):
            return None
        email = email[len("mailto:"):].strip()
        out = {"email": email}
        cn = re.search(r"CN=([^;:]*)", val)
        if cn:
            out["cn"] = cn.group(1).strip()
        return out

    out = []
    for m in re.finditer(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        blk = m.group(1)

        def g(tag, _blk=blk):
            mm = re.search(r"^" + tag + r"[;:](.*)$", _blk, re.M | re.I)
            return ics_unescape(mm.group(1).strip()) if mm else ""

        start = _ics_dt(g("DTSTART"))
        if start is None:
            continue
        end = _ics_dt(g("DTEND"))
        dur_all_day = False
        if end is None or end <= start:  # no/one-point DTEND
            if re.fullmatch(r"\d{8}", g("DTSTART")) is not None:  # all-day
                end = start + timedelta(days=1)
                dur_all_day = True
            else:
                end = start + timedelta(hours=1)
        ev = {"uid": g("UID"), "summary": g("SUMMARY"),
              "location": g("LOCATION"), "description": g("DESCRIPTION"),
              "start": g("DTSTART"), "end": g("DTEND"),
              "all_day": re.fullmatch(r"\d{8}", g("DTSTART")) is not None,
              "rrule": g("RRULE"), "status": g("STATUS"),
              "organizer": "",
              "attendees": [a for a in
                            (_attendee(mm.group(1))
                             for mm in re.finditer(
                                 r"^ATTENDEE[;:](.*)$", blk, re.M | re.I))
                            if a],
              "alarms": [_alarm(a) for a in re.findall(
                  r"BEGIN:VALARM(.*?)END:VALARM", blk, re.S)],
              "_start": start, "_end": end, "_durday": dur_all_day}
        om = re.search(r"^ORGANIZER[;:](.*)$", blk, re.M | re.I)
        if om:
            ev["organizer"] = ics_unescape(
                om.group(1).split(":", 1)[-1].strip())
        seq = g("SEQUENCE")
        if seq.isdigit():
            ev["sequence"] = int(seq)
        out.append(ev)
    return out


def caldav_calendars(creds):
    """[{name, id}] of the real calendars via PROPFIND with Depth 1.
    Only entries whose resourcetype is a CalDAV calendar count — the
    calendar-home collection itself (and any other collections) are
    listed too, but they are not calendars and 404 on access. The
    namespace prefix in the answer is server-defined, so match
    <anything:calendar> prefix-independently."""
    base = caldav_base(creds[0])
    prop = ("<prop xmlns:d='DAV:' xmlns:c='urn:ietf:params:xml:ns:caldav'>"
            "<d:displayname/><d:resourcetype/><c:calendar-color/></prop>")
    body = ("<?xml version='1.0'?>"
            "<d:propfind xmlns:d='DAV:'>" + prop + "</d:propfind>")
    r = net.request("PROPFIND", base, auth=creds, data=body.encode(),
                         headers={"Depth": "1", "Content-Type": "text/xml"},
                         timeout=30)
    dbg(r, f"PROPFIND {base}")
    if r.status_code not in (200, 207):
        raise RuntimeError(f"calendars: HTTP {r.status_code}")
    out = []
    for m in re.finditer(
            r"<d:response>\s*<d:href>([^<]+)</d:href>(.*?)</d:response>",
            r.text, re.S):
        url, blk = m.group(1), m.group(2)
        if not re.search(r"<\w+:calendar[\s/>]", blk):
            continue  # the calendar-home set itself, not a calendar
        dm = re.search(r"<d:displayname>([^<]*)</d:displayname>", blk)
        out.append({"name": dm.group(1).strip() if dm else "",
                    "id": unquote(url.rstrip("/").rsplit("/", 1)[-1])
                    if "/" in url else ""})
    return out


def caldav_resolve(creds, calid):
    """calid (id or name, case-insensitive) -> the real calendar id.
    Nextcloud ids are not guessable and users think in names, so accept
    both. Raises UnknownCalendar (with the full list) on no match."""
    cals = caldav_calendars(creds)
    low = calid.lower()
    for c in cals:
        if low in (c["id"].lower(), c["name"].lower()):
            return c["id"]
    raise UnknownCalendar(calid, cals)


class UnknownCalendar(RuntimeError):
    """calid matches no calendar; .calendars is the full [{name, id}]."""

    def __init__(self, calid, calendars):
        self.calid = calid
        self.calendars = calendars
        names = ", ".join(f"{c['name']} ({c['id']})" for c in calendars)
        super().__init__(f"unknown calendar {calid!r}; available: {names}")


class EventNotFound(RuntimeError):
    """The calendar has no event with the given UID."""


def caldav_events(creds, calid, t_from, t_to):
    """Events of a calendar overlapping [t_from, t_to) as plain dicts.
    One PROPFIND (Depth 1) asks for c:calendar-data of every event —
    universally supported. It works where the alternatives do not:
    calendar-query REPORT is broken on many Nextcloud versions
    (HTTP 500/400) and a plain GET on the calendar path answers a
    placeholder HTML page instead of ICS."""
    calid = caldav_resolve(creds, calid)
    t_from, t_to = _rfc3339(t_from), _rfc3339(t_to)
    if t_from is None or t_to is None:
        raise RuntimeError(f"bad time range: {(t_from, t_to)}")
    body = ("<?xml version='1.0'?>"
            "<d:propfind xmlns:d='DAV:' "
            "xmlns:c='urn:ietf:params:xml:ns:caldav'>"
            "<d:prop><c:calendar-data/></d:prop></d:propfind>")
    r = net.request("PROPFIND", f"{caldav_base(creds[0])}/{calid}/",
                         auth=creds, data=body.encode(),
                         headers={"Depth": "1", "Content-Type": "text/xml"},
                         timeout=120)
    dbg(r, f"PROPFIND events of {calid}")
    if r.status_code not in (200, 207):
        raise RuntimeError(f"events: HTTP {r.status_code}")
    evs = []
    for blk in re.findall(r"<d:response>(.*?)</d:response>", r.text, re.S):
        dm = re.search(r"<\w+:calendar-data>(.*?)</\w+:calendar-data>",
                       blk, re.S)
        if not dm:
            continue
        for e in _vevents(unescape(dm.group(1))):
            if e["_start"] < t_to and e["_end"] >= t_from:
                evs.append({k: v for k, v in e.items()
                            if not k.startswith("_")})
    return evs


def _alarm_lines(al):
    """One alarm dict ({action, minutes? or trigger?, description?})
    -> its ICS VALARM lines (BEGIN..END included)."""
    out = ["BEGIN:VALARM"]
    if al.get("minutes") is not None:
        out.append("TRIGGER:" + ("-" if al["minutes"] < 0 else "+")
                   + "PT%dM" % abs(al["minutes"]))
    elif al.get("trigger"):
        out.append("TRIGGER:"
                   + _ics_dt(al["trigger"]).strftime("%Y%m%dT%H%M%SZ"))
    out.append("ACTION:" + (al.get("action") or "DISPLAY").upper())
    if al.get("description"):
        out.append("DESCRIPTION:" + ics_escape(al["description"]))
    out.append("END:VALARM")
    return out


def caldav_create(creds, calid, spec):
    """spec (JSON: title/start/end/location/description/attendees/alarms)
    -> ICS PUT. Returns the event UID."""
    calid = caldav_resolve(creds, calid)
    uid = uuid.uuid4().hex

    def dt(s):
        """datetime -> compact RFC5545 (UTC); a bare date stays a date
        (all-day). RFC 5545 forbids ISO-style values in ICS bodies."""
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return s.replace("-", "")
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is None:
            return d.strftime("%Y%m%dT%H%M%S")
        return d.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    st = spec["start"]
    ics = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//pigeon//EN",
           "BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{dt(st)}",
           "DTSTART:" + dt(st)]
    if spec.get("end"):
        ics.append("DTEND:" + dt(spec["end"]))
    ics.append("SUMMARY:" + ics_escape(spec["title"]))
    if spec.get("location"):
        ics.append("LOCATION:" + ics_escape(spec["location"]))
    if spec.get("description"):
        ics.append("DESCRIPTION:" + ics_escape(spec["description"]))
    for a in (spec.get("attendees") or []):
        # CN is a parameter value: escape it like a text value (commas and
        # semicolons in it would otherwise split the ICS line)
        ics.append(f"ATTENDEE;CN={ics_escape(a)}:mailto:{a}")
    for al in (spec.get("alarms") or []):
        ics += _alarm_lines(al)
    ics += ["END:VEVENT", "END:VCALENDAR"]
    r = net.request("PUT", f"{caldav_base(creds[0])}/{calid}/{uid}.ics",
                     auth=creds, data=("\r\n".join(ics)).encode(),
                     headers={"Content-Type": "text/calendar"}, timeout=30)
    if r.status_code not in (201, 204):
        raise RuntimeError(f"appointment: HTTP {r.status_code}")
    return uid


def _build_event_lines(e):
    """One event dict (from _vevents) -> the ICS lines of its VEVENT
    (without BEGIN/END:VEVENT). All datetimes are written as UTC (Z);
    an all-day event stays a bare date."""
    dt = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = [f"UID:{e.get('uid', '')}", f"DTSTAMP:{dt}"]

    def d(v, date_only):
        d2 = _ics_dt(v)
        if d2 is None:
            return v
        if date_only:
            return d2.strftime("%Y%m%d")
        if d2.tzinfo is None:
            return d2.strftime("%Y%m%dT%H%M%SZ")
        return d2.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    all_day = bool(e.get("all_day"))
    out.append("DTSTART:" + d(e.get("start", ""), all_day))
    end = e.get("end", "")
    if end or e.get("_durday"):
        out.append("DTEND:" + d(end, all_day)
                   if end else (e["_start"] + timedelta(days=1))
                   .strftime("%Y%m%d"))
    out.append("SUMMARY:" + ics_escape(e.get("summary", "")))
    for key, tag in (("description", "DESCRIPTION"), ("location", "LOCATION")):
        if e.get(key):
            out.append(f"{tag}:{ics_escape(e[key])}")
    for key, tag in (("rrule", "RRULE"), ("status", "STATUS")):
        if e.get(key):
            out.append(f"{tag}:{e[key]}")
    if e.get("sequence") is not None:
        out.append(f"SEQUENCE:{e['sequence']}")
    if e.get("organizer"):
        out.append("ORGANIZER:mailto:" + e["organizer"])
    for a in e.get("attendees") or []:
        out.append(("ATTENDEE;CN=%s:mailto:%s" % (ics_escape(a.get("cn", "")),
                                                  a["email"]))
                   if a.get("cn")
                   else "ATTENDEE:mailto:" + a["email"])
    for al in e.get("alarms") or []:
        out += _alarm_lines(al)
    return out


def caldav_get_event(creds, calid, uid):
    """One event of a calendar (plain GET, ETag) -> its full dict
    (all fields _vevents parses). Raises RuntimeError when missing."""
    calid = caldav_resolve(creds, calid)
    r = net.request("GET", f"{caldav_base(creds[0])}/{calid}/{uid}.ics",
                     auth=creds, timeout=30)
    dbg(r, f"GET event {calid}/{uid}")
    if r.status_code == 404:
        raise EventNotFound(
            f"event {uid!r} not found in calendar {calid!r}")
    if r.status_code >= 400:
        raise RuntimeError(f"event: HTTP {r.status_code}")
    m = re.search(r"BEGIN:VEVENT(.*?)END:VEVENT", r.text, re.S)
    if not m:
        raise RuntimeError("event has no VEVENT")
    ev = _vevents("BEGIN:VEVENT" + m.group(1) + "END:VEVENT")
    if not ev:
        raise RuntimeError("event could not be parsed")
    out = {k: v for k, v in ev[0].items() if not k.startswith("_")}
    out["etag"] = r.headers.get("ETag", "")
    return out


def caldav_update(creds, calid, uid, spec):
    """Change an event in place. spec: {title?, start?, end?, location?,
    description?, all_day?, rrule?, status?, sequence?, organizer?,
    attendees?, alarms?, calendar?} — every given field replaces the
    current value, every omitted one keeps it (a field set to null is
    cleared). calendar=<name or id> moves the event to another
    calendar (PUT to the new one, DELETE from the old). Bumps SEQUENCE
    when not given. Returns (updated_event, calendar_id)."""
    calid = caldav_resolve(creds, calid)
    ev = dict(caldav_get_event(creds, calid, uid))
    ev.pop("etag", None)
    if "title" in spec:
        ev["summary"] = spec["title"]
    for k in ("start", "end", "location", "description", "rrule",
              "status", "organizer", "attendees", "alarms"):
        if k in spec:
            ev[k] = spec[k]
    if "all_day" in spec:
        ev["all_day"] = bool(spec["all_day"])
    if "sequence" not in spec:
        ev["sequence"] = (ev.get("sequence") or 0) + 1
    else:
        ev["sequence"] = int(spec["sequence"]) if spec["sequence"] is not None \
            else 0
    body = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "PRODID:-//pigeon//EN\r\nBEGIN:VEVENT\r\n"
            + "\r\n".join(_build_event_lines(ev))
            + "\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
    target = caldav_resolve(creds, spec["calendar"]) \
        if spec.get("calendar") else calid
    if target != calid:
        r = net.request("PUT", f"{caldav_base(creds[0])}/{target}/{uid}.ics",
                         auth=creds, data=body.encode(),
                         headers={"Content-Type": "text/calendar"},
                         timeout=30)
        dbg(r, f"MOVE event {uid} -> {target}")
        if r.status_code not in (200, 201, 204):
            raise RuntimeError(f"move: HTTP {r.status_code}")
        r = net.request("DELETE", f"{caldav_base(creds[0])}/{calid}/{uid}.ics",
                            auth=creds, timeout=30)
        dbg(r, f"DELETE old event {calid}/{uid}")
        if r.status_code not in (200, 204):
            raise RuntimeError(f"delete old copy: HTTP {r.status_code}")
    else:
        r = net.request("PUT", f"{caldav_base(creds[0])}/{calid}/{uid}.ics",
                         auth=creds, data=body.encode(),
                         headers={"Content-Type": "text/calendar"},
                         timeout=30)
        dbg(r, f"PUT event {calid}/{uid}")
        if r.status_code not in (200, 201, 204):
            raise RuntimeError(f"update: HTTP {r.status_code}")
    return {k: v for k, v in ev.items() if not k.startswith("_")}, target
