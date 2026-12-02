import asyncio
import dataclasses
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bot  # noqa: E402
from db import DB  # noqa: E402
from parser import ParseError, normalize_ktu_id, parse_pdf  # noqa: E402

SAMPLE = ROOT / "samples" / "FN 02-12-2026 ktu.pdf"
EXAM_DAY = date(2026, 12, 2)


@pytest.fixture(scope="module")
def parsed():
    return parse_pdf(str(SAMPLE))


# --- parser --------------------------------------------------------------
def test_parses_all_rooms_and_students(parsed):
    assert parsed.exam_dates == {(EXAM_DAY, "FN")}
    assert len(parsed.rooms) == 21
    assert len(parsed.allocations) == 742
    assert parsed.pages_skipped == 1  # the summary page


def test_room_counts_match_pdf_summary_page(parsed):
    import pdfplumber
    from collections import Counter

    counts = Counter(a.room for a in parsed.allocations)
    with pdfplumber.open(str(SAMPLE)) as pdf:
        summary = pdf.pages[-1].extract_tables()[0]
    expected = {r[1]: int(r[2]) for r in summary if r[0] and r[0].isdigit()}
    assert counts == expected


@pytest.mark.parametrize(
    "ktu_id, room, seat",
    [
        ("MDL23ME048", "201", "A01"),
        ("MDL23ME065", "201", "A18"),
        ("LMDL23ME066", "211", "A01"),    # page with the split "COURSE CODE" header
        ("CEC23CS066", "211", "B01"),     # another college's ID
        ("MDL23EVLSI049", "301", "A04"),  # long branch code
    ],
)
def test_specific_students(parsed, ktu_id, room, seat):
    a = next(a for a in parsed.allocations if a.ktu_id == ktu_id)
    assert (a.room, a.seat, a.course, a.session, a.exam_date) == (room, seat, "MCN401", "FN", EXAM_DAY)


def test_names_not_exposed(parsed):
    fields = {f.name for f in dataclasses.fields(parsed.allocations[0])}
    assert "name" not in fields


def test_rejects_non_pdf():
    with pytest.raises(ParseError):
        parse_pdf(b"not a pdf at all")


@pytest.mark.parametrize(
    "raw, expected",
    [("mdl23me048", "MDL23ME048"), (" MDL 23ME048 ", "MDL23ME048"),
     ("LMDL23EVLSI064", "LMDL23EVLSI064"), ("hello", None), ("123", None)],
)
def test_normalize_ktu_id(raw, expected):
    assert normalize_ktu_id(raw) == expected


# --- db ------------------------------------------------------------------
def test_upsert_reports_only_new_or_changed(parsed, tmp_path):
    d = DB(str(tmp_path / "t.db"))
    first = d.upsert_allocations(parsed.allocations, "h1")
    assert len(first) == 742 and not any(c.is_update for c in first)
    assert d.upsert_allocations(parsed.allocations, "h1") == []  # same PDF again

    a = next(a for a in parsed.allocations if a.ktu_id == "MDL23ME048")
    moved = dataclasses.replace(a, room="999", seat="Z01")
    changes = d.upsert_allocations([moved], "h2")
    assert len(changes) == 1 and changes[0].is_update
    assert (changes[0].old_room, changes[0].old_seat) == ("201", "A01")
    assert d.lookup("MDL23ME048")[0].room == "999"


def test_registration(parsed, tmp_path):
    d = DB(str(tmp_path / "t.db"))
    assert d.register(1, "MDL23ME048") is True
    assert d.register(1, "MDL23ME048") is False
    d.register(2, "MDL23ME048")
    assert sorted(d.chats_for_id("MDL23ME048")) == [1, 2]
    assert d.unregister(1) == 1 and d.ids_for_chat(1) == []


def test_purge_old_exams(parsed, tmp_path):
    d = DB(str(tmp_path / "t.db"))
    d.upsert_allocations(parsed.allocations, "h1")
    assert d.purge_before(EXAM_DAY) == 0
    assert d.purge_before(date(2026, 12, 3)) == 742
    assert d.lookup("MDL23ME048") == []


# --- bot flow with a fake Telegram ---------------------------------------
class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))


class FakeMessage:
    def __init__(self, document=None, text=None):
        self.document = document
        self.text = text
        self.replies = []

    async def reply_text(self, text, **kw):
        self.replies.append(text)


def make_update(chat_id, message, chat_type="private"):
    return SimpleNamespace(
        effective_message=message,
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        effective_user=SimpleNamespace(id=chat_id),
    )


def make_doc(data: bytes):
    async def download():
        return bytearray(data)

    async def get_file():
        return SimpleNamespace(download_as_bytearray=download)

    return SimpleNamespace(file_size=len(data), get_file=get_file)


def test_pdf_upload_notifies_registered_and_dedupes(tmp_path, monkeypatch):
    bot.db = DB(str(tmp_path / "b.db"))
    monkeypatch.setattr(bot, "SEND_DELAY", 0)
    monkeypatch.setattr(bot, "TRUSTED_UPLOADERS", set())
    monkeypatch.setattr(bot, "today", lambda: EXAM_DAY)  # exam is today: still accepted
    bot.db.register(111, "MDL23ME048")
    bot.db.register(111, "LMDL23ME066")
    bot.db.register(222, "NOTINPDF23X001")

    fake = FakeBot()
    tasks = []
    ctx = SimpleNamespace(
        bot=fake, args=[], application=SimpleNamespace(create_task=lambda c: tasks.append(c))
    )
    data = SAMPLE.read_bytes()

    async def run():
        msg = FakeMessage(document=make_doc(data))
        await bot.on_pdf(make_update(999, msg), ctx)
        for t in tasks:
            await t
        return msg

    msg = asyncio.run(run())
    assert "742 students in 21 rooms" in msg.replies[0]
    assert "Notifying 1 registered chat" in msg.replies[0]
    assert len(fake.sent) == 1  # both IDs of chat 111 in one message
    chat_id, text = fake.sent[0]
    assert chat_id == 111
    for needle in ("MDL23ME048", "LMDL23ME066", "MCN401", "02-12-2026", "FN",
                   "Room: <b>201</b>", "Seat: <b>A01</b>", "Room: <b>211</b>"):
        assert needle in text

    # Same PDF forwarded again: no new notifications.
    tasks.clear()
    msg2 = asyncio.run(run())
    assert "Already have this one" in msg2.replies[0]
    assert len(fake.sent) == 1


def _upload(monkeypatch, tmp_path, today_is, parse_result=None):
    bot.db = DB(str(tmp_path / "p.db"))
    monkeypatch.setattr(bot, "SEND_DELAY", 0)
    monkeypatch.setattr(bot, "TRUSTED_UPLOADERS", set())
    monkeypatch.setattr(bot, "today", lambda: today_is)
    if parse_result is not None:
        monkeypatch.setattr(bot, "parse_pdf", lambda data: parse_result)
    bot.db.register(111, "MDL23ME048")
    fake, tasks = FakeBot(), []
    ctx = SimpleNamespace(bot=fake, args=[], application=SimpleNamespace(create_task=tasks.append))

    async def run():
        msg = FakeMessage(document=make_doc(SAMPLE.read_bytes()))
        await bot.on_pdf(make_update(999, msg), ctx)
        for t in tasks:
            await t
        return msg

    return run, fake


def test_past_exam_pdf_is_ignored(tmp_path, monkeypatch):
    run, fake = _upload(monkeypatch, tmp_path, today_is=date(2026, 12, 3))
    msg = asyncio.run(run())
    assert "past exam (02-12-2026 FN)" in msg.replies[0]
    assert fake.sent == []
    assert bot.db.lookup("MDL23ME048") == []
    # Not remembered as "seen", so forwarding it again gives the same clear answer.
    assert "past exam" in asyncio.run(run()).replies[0]


def test_mixed_pdf_keeps_only_upcoming(tmp_path, monkeypatch):
    parsed = parse_pdf(str(SAMPLE))
    tomorrow = date(2026, 12, 3)
    future = [dataclasses.replace(a, exam_date=tomorrow) for a in parsed.allocations]
    mixed = dataclasses.replace(
        parsed,
        allocations=parsed.allocations + future,
        exam_dates={(EXAM_DAY, "FN"), (tomorrow, "FN")},
    )
    run, fake = _upload(monkeypatch, tmp_path, today_is=tomorrow, parse_result=mixed)
    msg = asyncio.run(run())
    assert "03-12-2026 FN" in msg.replies[0]
    assert "Skipped past exam: 02-12-2026 FN" in msg.replies[0]
    assert [a.exam_date for a in bot.db.lookup("MDL23ME048")] == [tomorrow]
    assert len(fake.sent) == 1 and "03-12-2026" in fake.sent[0][1]
    assert "02-12-2026" not in fake.sent[0][1]


@pytest.mark.parametrize(
    "admins, trusted, expected",
    [
        ("", "", set()),             # open to anyone
        ("42", "", set()),           # an admin alone must NOT restrict uploads
        ("42", "7,8", {7, 8, 42}),   # restricted: trusted list plus admins
        ("", "7", {7}),
    ],
)
def test_upload_restriction_config(monkeypatch, admins, trusted, expected):
    import importlib

    monkeypatch.setenv("ADMIN_IDS", admins)
    monkeypatch.setenv("TRUSTED_UPLOADERS", trusted)
    try:
        assert importlib.reload(bot).TRUSTED_UPLOADERS == expected
    finally:
        monkeypatch.undo()
        importlib.reload(bot)


def test_trusted_uploaders_enforced(tmp_path, monkeypatch):
    bot.db = DB(str(tmp_path / "b.db"))
    monkeypatch.setattr(bot, "TRUSTED_UPLOADERS", {42})
    msg = FakeMessage(document=make_doc(SAMPLE.read_bytes()))
    ctx = SimpleNamespace(bot=FakeBot(), args=[], application=None)
    asyncio.run(bot.on_pdf(make_update(7, msg), ctx))
    assert "approved uploaders" in msg.replies[0]


def test_register_command_shows_existing_seat(tmp_path, monkeypatch):
    bot.db = DB(str(tmp_path / "b.db"))
    monkeypatch.setattr(bot, "today", lambda: EXAM_DAY)
    bot.db.upsert_allocations(parse_pdf(str(SAMPLE)).allocations, "h")

    msg = FakeMessage()
    ctx = SimpleNamespace(bot=FakeBot(), args=["mdl23me048"])
    asyncio.run(bot.cmd_register(make_update(5, msg), ctx))
    assert "Registered <code>MDL23ME048</code>" in msg.replies[0]
    assert "Already allotted" in msg.replies[0]  # shows the seat immediately
    assert "Seat: <b>A01</b>" in msg.replies[0]


def test_bare_id_lookup_offers_register_button(tmp_path, monkeypatch):
    bot.db = DB(str(tmp_path / "b.db"))
    monkeypatch.setattr(bot, "today", lambda: EXAM_DAY)
    bot.db.upsert_allocations(parse_pdf(str(SAMPLE)).allocations, "h")
    captured = {}

    class Msg(FakeMessage):
        async def reply_text(self, text, **kw):
            captured.update(text=text, markup=kw.get("reply_markup"))

    asyncio.run(bot.on_text(make_update(5, Msg(text="mdl23me048")), SimpleNamespace()))
    assert "Seat: <b>A01</b>" in captured["text"]
    assert captured["markup"].inline_keyboard[0][0].callback_data == "reg:MDL23ME048"
