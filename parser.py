"""Parse KTU exam seating-arrangement PDFs into per-student allocations.

Each room page looks like:

    B.Tech S7 (R,S) Exam Nov 2026 (2019 Scheme)
    02-12-2026 Wednesday FN
    ROOM 201
    SL NO | SEAT | KTU ID | NAME | COURSE CODE
    1     | A01  | MDL23ME048 | ... | MCN401

Pages without a ROOM (e.g. the summary page at the end) are skipped.
Names are read but never returned, so they are never stored.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from datetime import date

import pdfplumber

KTU_ID_RE = re.compile(r"^[A-Z]{2,5}\d{2}[A-Z]{1,6}\d{2,4}$")
SEAT_RE = re.compile(r"^[A-Z]{1,2}\d{1,3}$")
COURSE_RE = re.compile(r"\b([A-Z]{2,4}\d{3}[A-Z]?)\b")
DATE_RE = re.compile(r"\b(\d{2})[-./](\d{2})[-./](\d{4})\b")
SESSION_RE = re.compile(r"\b(FN|AN)\b")
ROOM_RE = re.compile(r"\bROOM\s*(?:NO\.?)?\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-/ ]{0,15}?)\s*$", re.M)
WEEKDAY_RE = re.compile(r"\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b", re.I)


class ParseError(Exception):
    """The PDF does not look like a seating arrangement."""


@dataclass(frozen=True)
class Allocation:
    ktu_id: str
    exam_date: date
    session: str  # "FN" or "AN"
    course: str
    room: str
    seat: str
    exam_name: str


@dataclass
class ParseResult:
    allocations: list[Allocation]
    exam_dates: set[tuple[date, str]]  # (date, session) pairs found
    rooms: set[str]
    pages_skipped: int


def _clean(cell: str | None) -> str:
    return re.sub(r"\s+", " ", cell or "").strip()


def _page_header(text: str) -> tuple[date | None, str | None, str | None, str]:
    """Return (date, session, room, exam_name) from a page's text."""
    exam_date = session = room = None
    m = DATE_RE.search(text)
    if m:
        d, mo, y = (int(x) for x in m.groups())
        try:
            exam_date = date(y, mo, d)
        except ValueError:
            exam_date = None
    m = SESSION_RE.search(text)
    if m:
        session = m.group(1)
    m = ROOM_RE.search(text)
    if m:
        room = m.group(1).strip()
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    exam_name = first_line if not DATE_RE.search(first_line) else ""
    return exam_date, session, room, exam_name


def _row_allocation(row: list[str]) -> tuple[str, str, str] | None:
    """Pick (ktu_id, seat, course) out of a table row by pattern, not position."""
    cells = [_clean(c) for c in row]
    ktu_idx = next((i for i, c in enumerate(cells) if KTU_ID_RE.match(c)), None)
    if ktu_idx is None:
        return None
    seat = next((c for c in cells[:ktu_idx] if SEAT_RE.match(c)), None)
    course = None
    for c in reversed(cells[ktu_idx + 1:]):
        found = COURSE_RE.findall(c)
        if found:
            course = found[-1]
            break
    if not seat or not course:
        return None
    return cells[ktu_idx], seat, course


def parse_pdf(data: bytes | str) -> ParseResult:
    """Parse a seating PDF given as bytes or a file path."""
    src = io.BytesIO(data) if isinstance(data, (bytes, bytearray)) else data
    allocations: dict[tuple[str, date, str], Allocation] = {}
    dates: set[tuple[date, str]] = set()
    rooms: set[str] = set()
    skipped = 0

    try:
        pdf = pdfplumber.open(src)
    except Exception as exc:  # pdfminer raises a variety of errors
        raise ParseError(f"Could not open PDF: {exc}") from exc

    with pdf:
        for page in pdf.pages:
            text = page.extract_text() or ""
            exam_date, session, room, exam_name = _page_header(text)
            if not (exam_date and session and room):
                skipped += 1
                continue
            found_any = False
            for table in page.extract_tables():
                for row in table:
                    picked = _row_allocation(row)
                    if not picked:
                        continue
                    ktu_id, seat, course = picked
                    allocations[(ktu_id, exam_date, session)] = Allocation(
                        ktu_id=ktu_id,
                        exam_date=exam_date,
                        session=session,
                        course=course,
                        room=room,
                        seat=seat,
                        exam_name=exam_name,
                    )
                    found_any = True
            if found_any:
                dates.add((exam_date, session))
                rooms.add(room)
            else:
                skipped += 1

    if not allocations:
        raise ParseError("No seating rows found. Is this a KTU seating arrangement PDF?")
    return ParseResult(list(allocations.values()), dates, rooms, skipped)


def weekday(d: date) -> str:
    return d.strftime("%A")


def normalize_ktu_id(raw: str) -> str | None:
    """Uppercase and strip spaces; return None if it doesn't look like a KTU ID."""
    s = re.sub(r"\s+", "", raw or "").upper()
    return s if KTU_ID_RE.match(s) else None
