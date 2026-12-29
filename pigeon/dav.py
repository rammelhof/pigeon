"""WebDAV (Nextcloud files): response debug logging, path helpers,
file rich-object download (SEARCH by file id + GET) and the file
attachment pipeline.

File attachments: Talk sends files as a {file} rich-object placeholder.
The "link" in the parameter is a Talk virtual link (not downloadable), but
the file id is a real file id: pigeon resolves it to a WebDAV path via
SEARCH (basicsearch on oc:fileid) and downloads it with plain GET + Basic
auth (the room's app password) into the room's workspace/chat/files/
folder — no direct API, no temp share, no folder iteration.

All WebDAV calls authenticate with the room's app password
((user, password) tuple from .room.json).
"""

import json
import os
import re
import time
from xml.sax.saxutils import escape as xml_escape

from . import net

from .config import MAX_FILE_SIZE_MB, NEXTCLOUD_URL, log
from .room import room_creds


def dbg(r, what):
    """Log a Nextcloud response: body for XML/JSON, size for the rest
    (file contents etc. stay out of the log). Shared by the WebDAV,
    CalDAV and CardDAV modules."""
    ct = r.headers.get("Content-Type", "")
    if "xml" in ct or "json" in ct:
        log.debug("nc %s: HTTP %s %s, body: %s",
                  what, r.status_code, ct, r.text[:4000])
    else:
        log.debug("nc %s: HTTP %s %s (%d bytes)",
                  what, r.status_code, ct, len(r.content))


def fmt_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def dav_path(rel):
    """rel (relative, no ..) -> /remote.php/webdav/<rel>; None = bad."""
    rel = (rel or "").strip("/")
    if rel and (".." in rel.split("/") or "\\" in rel or rel.startswith("~")):
        return None
    return f"/remote.php/webdav/{rel}"


def dav_prop(block, tag):
    """Value of <d:tag>...</d:tag> in a PROPFIND response block, or ''."""
    m = re.search(rf"<d:{tag}>([^<]*)</d:{tag}>", block)
    return m.group(1) if m else ""


def payload_file_param(payload):
    """The file rich-object parameter of a webhook payload, or None."""
    try:
        content = json.loads(
            (payload.get("object") or {}).get("content") or "{}")
        f = (content.get("parameters") or {}).get("file")
        return f if isinstance(f, dict) else None
    except Exception:
        return None


def dav_file_url(creds, file_id):
    """WebDAV SEARCH (basicsearch on oc:fileid) -> absolute download URL.
    Single request, no temp share, no folder iteration."""
    user, pw = creds
    # the !pw username comes from chat — escape it into the XML query
    # (TODO item 11: a crafted name must not alter the searchrequest)
    uid = xml_escape(str(user).split("@", 1)[0])
    file_id = int(file_id)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<d:searchrequest xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
        "<d:basicsearch><d:select><d:prop><d:displayname/><oc:fileid/>"
        "</d:prop></d:select><d:from><d:scope><d:href>/files/"
        + uid + "</d:href><d:depth>infinity</d:depth></d:scope></d:from>"
        "<d:where><d:eq><d:prop><oc:fileid/></d:prop>"
        f"<d:literal>{file_id}</d:literal></d:eq></d:where><d:orderby/>"
        "</d:basicsearch></d:searchrequest>")
    r = net.request("SEARCH", f"{NEXTCLOUD_URL}/remote.php/dav",
                         auth=creds, data=xml.encode(),
                         headers={"Content-Type": "application/xml",
                                  "Depth": "0"}, timeout=30)
    dbg(r, f"SEARCH fileid {file_id}")
    if r.status_code not in (200, 207):
        raise RuntimeError(f"dav search: HTTP {r.status_code}")
    m = re.search(r"<d:href>([^<]+)</d:href>", r.text)
    if not m:
        raise RuntimeError(f"file id {file_id} not found")
    href = m.group(1)
    if not href.startswith("/"):
        href = "/" + href
    return NEXTCLOUD_URL + href


def save_download(dl_url, name, dest_dir, auth=None):
    """Stream dl_url into dest_dir/<ts>-<name>. Returns (basename, bytes)."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "_",
                  os.path.basename(name or "file")).strip("._") or "file"
    name = name[:100]
    os.makedirs(dest_dir, exist_ok=True)
    stamp = int(time.time())
    dest = os.path.join(dest_dir, f"{stamp}-{name}")
    i, dot = 1, name.rfind(".")
    while os.path.exists(dest):
        base, ext = (name[:dot], name[dot:]) if dot > 0 else (name, "")
        dest = os.path.join(dest_dir, f"{stamp}-{base}_{i}{ext}")
        i += 1
    cap = int(MAX_FILE_SIZE_MB * 1024 * 1024)
    size, tmp = 0, dest + ".part"
    try:
        with net.request("GET", dl_url, auth=auth, stream=True,
                          timeout=(10, 600)) as r:
            if r.status_code >= 400:
                raise RuntimeError(f"download: HTTP {r.status_code}")
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    size += len(chunk)
                    if size > cap:
                        raise RuntimeError(
                            f"file exceeds {MAX_FILE_SIZE_MB:.0f} MB cap")
                    f.write(chunk)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    os.replace(tmp, dest)
    return os.path.basename(dest), size


def apply_file_param(message, f, cwd):
    """Download the file from the webhook's file parameter into the room's
    chat/files/ and put its path in front of the message
    ("chat/files/<name> <message>"). Without a room app password, pi is
    instructed to tell the user (in the user's language) that the password
    for file access is missing. Download failures yield a hint with the
    share link so the user can still open the file."""
    name = f.get("name") or "file"
    mime = f.get("mimetype") or "unknown type"
    link = f.get("link") or ""
    creds = room_creds(cwd)
    if creds is None:
        log.info("file %s: no app password configured for this room — "
                 "instructing pi", name)
        return ("The user just sent a file ("
                f"{name}, {mime}"
                + (f"; share: {link}" if link else "")
                + "), but this room has no app password configured, so the "
                "server could not download it. Reply to the user — in the "
                "same language they are using — that the app password for "
                "file access is missing, and tell them to enable it by "
                "sending: !pw <nextcloud-user> <app-password>")
    try:
        file_id = int(f.get("id"))
    except (TypeError, ValueError):
        file_id = None
    if file_id is None:
        return (f"[file: {name} ({mime})] — download failed (no file id)"
                + (f"; share link: {link}" if link else ""))
    try:
        dl = dav_file_url(creds, file_id)
        saved, size = save_download(dl, name,
                                    os.path.join(cwd, "workspace", "chat",
                                                 "files"),
                                    auth=creds)
        log.info("downloaded file %s -> chat/files/%s (%s)",
                 name, saved, fmt_size(size))
        hint = f"chat/files/{saved}"
        if "{file}" in message:
            rest = re.sub(r"\s+", " ",
                          message.replace("{file}", " ")).strip()
            return (f"{hint} {rest}" if rest else hint)
        return f"{hint} {message.strip()}".strip()
    except Exception as e:
        log.warning("file download failed: %s", e)
        return (f"[file: {name} ({mime})] — download failed ({e})"
                + (f"; share link: {link}" if link else ""))
