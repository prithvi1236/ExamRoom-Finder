"""SQLite storage. Only KTU ID -> seat is kept; student names are never stored."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Iterable

from parser import Allocation

SCHEMA = """
CREATE TABLE IF NOT EXISTS registrations (
    chat_id    INTEGER NOT NULL,
    ktu_id     TEXT    NOT NULL,
    created_at TEXT    NOT NULL,
    PRIMARY KEY (chat_id, ktu_id)
);
CREATE INDEX IF NOT EXISTS idx_reg_ktu ON registrations(ktu_id);

CREATE TABLE IF NOT EXISTS allocations (
    ktu_id        TEXT NOT NULL,
    exam_date     TEXT NOT NULL,   -- ISO yyyy-mm-dd
    session       TEXT NOT NULL,   -- FN / AN
    course        TEXT NOT NULL,
    room          TEXT NOT NULL,
    seat          TEXT NOT NULL,
    exam_name     TEXT NOT NULL,
    pdf_hash      TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (ktu_id, exam_date, session)
);
CREATE INDEX IF NOT EXISTS idx_alloc_date ON allocations(exam_date, session);

CREATE TABLE IF NOT EXISTS pdfs (
    hash        TEXT PRIMARY KEY,
    uploaded_by INTEGER NOT NULL,
    uploaded_at TEXT NOT NULL,
    summary     TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Change:
    """An allocation that is new or differs from what we had before."""
    new: Allocation
    old_room: str | None = None
    old_seat: str | None = None

    @property
    def is_update(self) -> bool:
        return self.old_room is not None


def _row_to_alloc(r: sqlite3.Row) -> Allocation:
    return Allocation(
        ktu_id=r["ktu_id"],
        exam_date=date.fromisoformat(r["exam_date"]),
        session=r["session"],
        course=r["course"],
        room=r["room"],
        seat=r["seat"],
        exam_name=r["exam_name"],
    )


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # --- registrations -------------------------------------------------
    def register(self, chat_id: int, ktu_id: str) -> bool:
        """Return True if newly registered, False if it already was."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO registrations(chat_id, ktu_id, created_at) VALUES (?,?,?)",
            (chat_id, ktu_id, _now()),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def unregister(self, chat_id: int, ktu_id: str | None = None) -> int:
        if ktu_id:
            cur = self.conn.execute(
                "DELETE FROM registrations WHERE chat_id=? AND ktu_id=?", (chat_id, ktu_id)
            )
        else:
            cur = self.conn.execute("DELETE FROM registrations WHERE chat_id=?", (chat_id,))
        self.conn.commit()
        return cur.rowcount

    def ids_for_chat(self, chat_id: int) -> list[str]:
        rows = self.conn.execute(
            "SELECT ktu_id FROM registrations WHERE chat_id=? ORDER BY ktu_id", (chat_id,)
        )
        return [r["ktu_id"] for r in rows]

    def chats_for_id(self, ktu_id: str) -> list[int]:
        rows = self.conn.execute("SELECT chat_id FROM registrations WHERE ktu_id=?", (ktu_id,))
        return [r["chat_id"] for r in rows]

    def count_registrations(self) -> tuple[int, int]:
        r = self.conn.execute(
            "SELECT COUNT(DISTINCT chat_id) AS c, COUNT(DISTINCT ktu_id) AS k FROM registrations"
        ).fetchone()
        return r["c"], r["k"]

    # --- pdfs ----------------------------------------------------------
    def pdf_seen(self, pdf_hash: str) -> bool:
        return self.conn.execute("SELECT 1 FROM pdfs WHERE hash=?", (pdf_hash,)).fetchone() is not None

    def record_pdf(self, pdf_hash: str, uploaded_by: int, summary: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO pdfs(hash, uploaded_by, uploaded_at, summary) VALUES (?,?,?,?)",
            (pdf_hash, uploaded_by, _now(), summary),
        )
        self.conn.commit()

    # --- allocations ---------------------------------------------------
    def upsert_allocations(self, allocs: Iterable[Allocation], pdf_hash: str) -> list[Change]:
        """Store allocations; return only those that are new or changed room/seat/course."""
        changes: list[Change] = []
        now = _now()
        with self.conn:
            for a in allocs:
                old = self.conn.execute(
                    "SELECT room, seat, course FROM allocations "
                    "WHERE ktu_id=? AND exam_date=? AND session=?",
                    (a.ktu_id, a.exam_date.isoformat(), a.session),
                ).fetchone()
                if old and (old["room"], old["seat"], old["course"]) == (a.room, a.seat, a.course):
                    continue
                self.conn.execute(
                    "INSERT INTO allocations(ktu_id, exam_date, session, course, room, seat, "
                    "exam_name, pdf_hash, updated_at) VALUES (?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(ktu_id, exam_date, session) DO UPDATE SET "
                    "course=excluded.course, room=excluded.room, seat=excluded.seat, "
                    "exam_name=excluded.exam_name, pdf_hash=excluded.pdf_hash, "
                    "updated_at=excluded.updated_at",
                    (a.ktu_id, a.exam_date.isoformat(), a.session, a.course, a.room, a.seat,
                     a.exam_name, pdf_hash, now),
                )
                changes.append(Change(a, old["room"], old["seat"]) if old else Change(a))
        return changes

    def lookup(self, ktu_id: str, from_date: date | None = None) -> list[Allocation]:
        """Allocations for a KTU ID, upcoming first (or all if from_date is None)."""
        if from_date:
            rows = self.conn.execute(
                "SELECT * FROM allocations WHERE ktu_id=? AND exam_date>=? "
                "ORDER BY exam_date, session DESC",  # FN before AN
                (ktu_id, from_date.isoformat()),
            )
        else:
            rows = self.conn.execute(
                "SELECT * FROM allocations WHERE ktu_id=? ORDER BY exam_date DESC, session",
                (ktu_id,),
            )
        return [_row_to_alloc(r) for r in rows]

    def purge_before(self, before: date) -> int:
        """Delete allocations for exams that are over (keeps the DB small and private)."""
        cur = self.conn.execute("DELETE FROM allocations WHERE exam_date<?", (before.isoformat(),))
        self.conn.commit()
        return cur.rowcount
