"""Рассылка выданных паролей: кому уходит, кому нет и что при сбое."""

import pytest
from sqlalchemy import select

from app.core.security import hash_password
from app.db.tables import AuditLog, User
from app.scripts import send_passwords as sp


@pytest.fixture
def box(monkeypatch):
    """Вместо почты — перечень писем; адреса из `broken` не доставляются."""
    letters: dict[str, str] = {}
    broken: set[str] = set()

    async def send_one(to, subject, body):
        if to in broken:
            return False
        assert to not in letters, "второе письмо тому же человеку"
        letters[to] = body
        return True

    monkeypatch.setattr(sp.mail, "send_one", send_one)
    return letters, broken


async def _people(session, tmp_path, count=2):
    people = [(f"u{i}@x.kz", f"Password{i}") for i in range(count)]
    for email, password in people:
        session.add(User(email=email, full_name=f"Имя {email}", password_hash=hash_password(password)))
    await session.commit()
    path = tmp_path / "p.csv"
    path.write_text(
        "ФИО;Логин (почта);Пароль\n"
        + "".join(f"Имя;{e.upper()};{p}\n" for e, p in people),
        encoding="utf-8-sig",
    )
    return path


async def _run(session, path):
    entries = sp.read_csv(path)
    await sp.check(session, entries)
    return entries, await sp.send(session, entries, contact="https://wa.me/70000000000", pause=0)


async def test_everyone_gets_only_his_own_password_and_only_once(session, tmp_path, box):
    letters, _ = box
    path = await _people(session, tmp_path)
    _, failed = await _run(session, path)
    assert failed == []
    assert "Password0" in letters["u0@x.kz"] and "Password1" not in letters["u0@x.kz"]
    assert letters["u0@x.kz"].endswith("https://wa.me/70000000000")
    assert "/login" in letters["u0@x.kz"] and "u0@x.kz" in letters["u0@x.kz"]

    entries, _ = await _run(session, path)
    assert {e.status for e in entries} == {"уже отправлено"}
    logs = (await session.execute(select(AuditLog))).scalars().all()
    assert len(logs) == 2 and "Password" not in str([(x.payload, x.actor) for x in logs])


async def test_changed_disabled_and_unknown_are_skipped(session, tmp_path, box):
    letters, _ = box
    path = await _people(session, tmp_path, 3)
    users = {u.email: u for u in (await session.execute(select(User))).scalars()}
    users["u0@x.kz"].password_hash = hash_password("own-password")
    users["u1@x.kz"].is_active = False
    await session.delete(users["u2@x.kz"])
    await session.commit()

    entries, _ = await _run(session, path)
    assert [e.status for e in entries] == ["пароль уже другой", "отключён", "нет в базе"]
    assert letters == {}


async def test_failed_letter_is_retried_next_time(session, tmp_path, box):
    letters, broken = box
    path = await _people(session, tmp_path)
    broken.add("u0@x.kz")
    assert (await _run(session, path))[1] == ["u0@x.kz"]

    broken.clear()
    assert (await _run(session, path))[1] == []
    assert set(letters) == {"u0@x.kz", "u1@x.kz"}


async def test_stops_when_mail_server_keeps_refusing(session, tmp_path, box):
    letters, broken = box
    path = await _people(session, tmp_path, 5)
    broken.update({"u0@x.kz", "u1@x.kz", "u2@x.kz"})
    _, failed = await _run(session, path)
    assert len(failed) == 5 and letters == {}, "после трёх отказов подряд не продолжаем"


def test_refuses_in_dry_run_and_with_local_address(monkeypatch):
    with pytest.raises(SystemExit):
        sp.require_mail()
    monkeypatch.setattr(sp.settings, "mail_dry_run", False)
    monkeypatch.setattr(sp.settings, "smtp_server", "smtp.example.com")
    monkeypatch.setattr(sp.settings, "frontend_url", "http://localhost:8088")
    with pytest.raises(SystemExit):
        sp.require_mail()
    monkeypatch.setattr(sp.settings, "frontend_url", "https://edo.example.com")
    sp.require_mail()
