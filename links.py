"""Fetch seating PDFs shared as Google Drive links or QR codes.

Links come from strangers, so the bot never fetches an arbitrary URL: only
Google Drive and a short list of URL shorteners, with every redirect re-checked.
"""

from __future__ import annotations

import asyncio
import io
import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urljoin, urlsplit
from weakref import WeakValueDictionary

import httpx
import zxingcpp
from PIL import Image

DRIVE_HOSTS = {"drive.google.com", "docs.google.com", "drive.usercontent.google.com"}
SHORTENERS = {
    "bit.ly", "tinyurl.com", "t.ly", "rb.gy", "cutt.ly", "is.gd", "shorturl.at", "qrco.de",
}
MAX_REDIRECTS = 5
MAX_LINKS = 3  # per message
MAX_IMAGE_PIXELS = 40_000_000
FETCH_TIMEOUT = 60  # seconds, for the whole download
# Skip files downloaded this recently. Not forever: Drive lets the owner replace a
# PDF without changing its link, and revised seating must still get through.
RECHECK_AFTER = 30 * 60  # seconds

_downloaded_at: dict[str, float] = {}  # Drive file ID -> time.monotonic()
_file_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

_URL_RE = re.compile(r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}/[^\s<>\"']+", re.I)
_ID_RE = re.compile(r"[A-Za-z0-9_-]{10,}")


class LinkError(Exception):
    """The link can't be turned into a PDF. The message is shown to the user."""


class RecentlyDownloaded(LinkError):
    """This Drive file was already downloaded within RECHECK_AFTER."""


@dataclass(frozen=True)
class DriveFile:
    file_id: str
    resource_key: str | None = None  # needed by some links shared before late 2021


def _split(url: str):
    """Parse a URL, returning None for anything malformed or not plain http(s)."""
    try:
        parts = urlsplit(url if "://" in url else "https://" + url)
        if parts.scheme.lower() not in ("http", "https") or parts.port not in (None, 80, 443):
            return None
    except ValueError:
        return None
    return parts


def _host(parts) -> str:
    return (parts.hostname or "").removeprefix("www.")


def is_supported(url: str) -> bool:
    parts = _split(url)
    return parts is not None and _host(parts) in DRIVE_HOSTS | SHORTENERS


def supported_links(texts) -> list[str]:
    """Drive and short links found in the given strings, in order, without repeats."""
    found = (m.group().rstrip(".,;:!?)]}") for t in texts if t for m in _URL_RE.finditer(t))
    return list(dict.fromkeys(u for u in found if is_supported(u)))[:MAX_LINKS]


def message_links(msg) -> list[str]:
    """Supported links in a message's text or caption, including hyperlinked words."""
    entities = [
        *(getattr(msg, "entities", None) or ()),
        *(getattr(msg, "caption_entities", None) or ()),
    ]
    hidden = [e.url for e in entities if getattr(e, "url", None)]
    return supported_links([msg.text, getattr(msg, "caption", None), *hidden])


def parse_drive_url(url: str) -> DriveFile | None:
    """The Drive file a URL points at, or None if it isn't a Drive URL."""
    parts = _split(url)
    if parts is None or _host(parts) not in DRIVE_HOSTS:
        return None
    if "/folders/" in parts.path:
        raise LinkError("That link opens a Drive folder. Open the PDF inside it and send that link.")
    query = parse_qs(parts.query)
    match = re.search(r"/file/(?:u/\d+/)?d/([^/]+)", parts.path)
    file_id = match.group(1) if match else query.get("id", [""])[0]
    if not _ID_RE.fullmatch(file_id):
        raise LinkError("That Google link isn't a PDF file link. Send the PDF's own share link.")
    return DriveFile(file_id, query.get("resourcekey", [None])[0])


async def _resolve(client: httpx.AsyncClient, url: str) -> DriveFile:
    """Follow short links until they reach Drive, refusing any other site."""
    for _ in range(MAX_REDIRECTS):
        if drive := parse_drive_url(url):
            return drive
        if not is_supported(url):
            break
        async with client.stream("GET", url if "://" in url else "https://" + url) as resp:
            location = resp.headers.get("location")
            if not resp.is_redirect or not location:
                break
            url = urljoin(str(resp.url), location)
    raise LinkError("That link doesn't lead to a Google Drive file.")


async def _download(client: httpx.AsyncClient, drive: DriveFile, max_bytes: int) -> bytes:
    params = {"id": drive.file_id, "export": "download", "confirm": "t"}
    if drive.resource_key:
        params["resourcekey"] = drive.resource_key
    url = "https://drive.usercontent.google.com/download"
    async with client.stream("GET", url, params=params) as resp:
        # A file that isn't public redirects to Google's sign-in page or is refused.
        if resp.is_redirect or resp.status_code in (401, 403, 404):
            raise LinkError(
                "Google Drive wouldn't let me open that file. It may be private or deleted. "
                'Set sharing to "Anyone with the link", or send the PDF itself.'
            )
        resp.raise_for_status()
        if resp.headers.get("content-type", "").startswith("text/html"):
            raise LinkError(
                "Google Drive showed a web page instead of the file, possibly because it has "
                "been downloaded too often. Please send the PDF itself."
            )
        data = bytearray()
        async for chunk in resp.aiter_bytes():
            data += chunk
            if len(data) > max_bytes:
                raise LinkError(
                    f"That file is over {max_bytes / 1024 / 1024:g} MB, too big to be a seating list."
                )
    if b"%PDF-" not in data[:1024]:
        raise LinkError("That Drive file isn't a PDF.")
    return bytes(data)


async def _download_once(client: httpx.AsyncClient, drive: DriveFile, max_bytes: int) -> bytes:
    """Download unless done recently. Simultaneous requests for a file wait for the first."""
    lock = _file_locks.setdefault(drive.file_id, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        for file_id in [f for f, t in _downloaded_at.items() if now - t >= RECHECK_AFTER]:
            del _downloaded_at[file_id]
        if drive.file_id in _downloaded_at:
            raise RecentlyDownloaded(
                f"Already checked this file in the last {RECHECK_AFTER // 60} minutes. "
                "If it has just been updated, send the new PDF itself."
            )
        data = await _download(client, drive, max_bytes)
        _downloaded_at[drive.file_id] = time.monotonic()  # only on success, so failures can retry
        return data


async def fetch_pdf(url: str, max_bytes: int, transport: httpx.AsyncBaseTransport | None = None) -> bytes:
    """Download the PDF behind a Drive link or a short link to one."""
    async def fetch() -> bytes:
        async with httpx.AsyncClient(transport=transport, timeout=20, follow_redirects=False) as client:
            return await _download_once(client, await _resolve(client, url), max_bytes)

    try:
        return await asyncio.wait_for(fetch(), FETCH_TIMEOUT)
    except (httpx.HTTPError, httpx.InvalidURL, asyncio.TimeoutError) as exc:
        raise LinkError("Couldn't download that file. Try again, or send the PDF itself.") from exc


def read_qr(data: bytes) -> list[str]:
    """Text of every QR code in an image; empty if there are none."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.width * img.height > MAX_IMAGE_PIXELS:
                raise LinkError("That image is too large. Send a smaller photo of the QR code.")
            gray = img.convert("L")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise LinkError("Couldn't open that image.") from exc
    codes = zxingcpp.read_barcodes(gray, formats=zxingcpp.BarcodeFormat.QRCode)
    return [c.text for c in codes if c.text]
