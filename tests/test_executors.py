"""Исполнители: не подписывают, но получают согласованный документ."""

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.security import hash_password
from app.db.tables import ApprovalStep, User
from app.services import mail
from tests.test_api_end_to_end import PREFIX, _login, api  # noqa: F401 — фикстура

AUTHOR = ("author@example.com", "verysecret123")
WORKER = ("worker@example.com", "workersecret1")
OUTSIDE = "store@other.kz"


@pytest.fixture
def box(monkeypatch):
    """Настоящий путь отправки до самого SMTP: письма складываются сюда."""
    sent: list[tuple] = []
    monkeypatch.setattr(
        mail,
        "_send_sync",
        lambda to, subject, body, files=(): sent.append((to, subject, body, files)),
    )
    monkeypatch.setattr(mail.settings, "smtp_server", "smtp.example.com")
    monkeypatch.setattr(mail.settings, "mail_dry_run", False)
    monkeypatch.setattr(mail.settings, "mail_allowed_recipients", "")
    return sent


@pytest_asyncio.fixture
async def world(api, box):  # noqa: F811
    client, maker = api
    async with maker() as s:
        s.add(User(email=WORKER[0], full_name="Исполнителев И.", position="Кладовщик",
                   password_hash=hash_password(WORKER[1])))
        await s.commit()
    return client, maker, box, await _login(client, *AUTHOR), await _login(client, *WORKER)


async def _submit(client, headers, executors, files=()):
    memo_id = (await client.post(
        f"{PREFIX}/memos", headers=headers, json={"title": "О закупке"})).json()["id"]
    for name in files:
        await client.post(f"{PREFIX}/memos/{memo_id}/attachments", headers=headers,
                          files={"file": (name, b"data")})
    levels = [{"policy": "all", "signers": [{"email": e}]} for e in ("a@x.kz", "b@x.kz")]
    return memo_id, await client.post(
        f"{PREFIX}/memos/{memo_id}/submit", headers=headers,
        json={"route": levels, "executors": executors})


async def _decide(client, maker, approve=True):
    async with maker() as s:
        token = (await s.execute(
            select(ApprovalStep.action_token).where(ApprovalStep.status == "active")
        )).scalar_one()
    resp = await client.post(f"{PREFIX}/public/sign/{token}/decide",
                             json={"approve": approve, "comment": "ок"})
    assert resp.status_code == 200, resp.text


def _to(box, email):
    return [m for m in box if m[0] == email]


async def test_signed_pdf_goes_to_executors_only_after_the_last_signature(world):
    client, maker, box, author, worker = world
    memo_id, resp = await _submit(
        client, author, [{"email": "Worker@Example.com"}, {"email": OUTSIDE}],
        files=["смета.xlsx"])
    assert resp.status_code == 200, resp.text
    assert [e["name"] for e in resp.json()["executors"]] == ["Исполнителев И.", None]

    await _decide(client, maker)
    assert not _to(box, WORKER[0]) and not _to(box, OUTSIDE), "подписали не все"
    assert (await client.get(f"{PREFIX}/memos/{memo_id}", headers=worker)).status_code == 403
    assert (await client.get(f"{PREFIX}/memos/assigned", headers=worker)).json() == []

    await _decide(client, maker)
    (inside,), (outside,) = _to(box, WORKER[0]), _to(box, OUTSIDE)
    signed = await client.get(f"{PREFIX}/memos/{memo_id}/pdf", headers=worker)
    assert signed.status_code == 200
    for letter in (inside, outside):
        ((name, data),) = letter[3]
        assert name.endswith(".pdf") and data == signed.content, "PDF с листом согласования"
        assert "смета.xlsx" in letter[2] and "/sign/" not in letter[2]
    assert f"/memos/{memo_id}" in inside[2]
    assert "/memos/" not in outside[2] and AUTHOR[0] in outside[2]

    listed = (await client.get(f"{PREFIX}/memos/assigned", headers=worker)).json()
    assert [m["id"] for m in listed] == [memo_id]
    assert (await client.get(f"{PREFIX}/memos/incoming", headers=worker)).json() == []


async def test_rejected_memo_is_not_sent(world):
    client, maker, box, author, worker = world
    memo_id, _ = await _submit(client, author, [{"email": WORKER[0]}])
    await _decide(client, maker, approve=False)
    assert not _to(box, WORKER[0])
    assert (await client.get(f"{PREFIX}/memos/{memo_id}", headers=worker)).status_code == 403


async def test_fired_executor_gets_nothing_and_author_is_told(world):
    client, maker, box, author, _ = world
    await _submit(client, author, [{"email": WORKER[0]}])
    async with maker() as s:
        fired = (await s.execute(select(User).where(User.email == WORKER[0]))).scalar_one()
        fired.is_active = False
        await s.commit()
    await _decide(client, maker)
    await _decide(client, maker)
    assert not _to(box, WORKER[0])
    notes = (await client.get(f"{PREFIX}/notifications", headers=author)).json()["items"]
    assert any("не отправлен исполнителю" in n["message"] for n in notes)

    _, resp = await _submit(client, author, [{"email": WORKER[0]}])
    assert resp.status_code == 400 and "отключена" in resp.json()["detail"]


async def test_same_executor_twice_is_refused_and_none_is_fine(world):
    client, maker, _, author, _ = world
    async with maker() as s:
        worker_id = (await s.execute(
            select(User.id).where(User.email == WORKER[0]))).scalar_one()
    _, resp = await _submit(client, author, [{"user_id": worker_id}, {"email": WORKER[0]}])
    assert resp.status_code == 400 and "дважды" in resp.json()["detail"]
    _, resp = await _submit(client, author, [])
    assert resp.status_code == 200 and resp.json()["executors"] == []


def test_pdf_is_really_attached_to_the_message(monkeypatch):
    """Сборка самого письма: в остальных тестах она подменена."""
    messages = []

    class Smtp:
        def __init__(self, *args, **kwargs): ...
        def __enter__(self): return self
        def __exit__(self, *args): ...
        def ehlo(self): ...
        def starttls(self, **kwargs): ...
        def login(self, *args): ...
        def send_message(self, message): messages.append(message)

    monkeypatch.setattr(mail.smtplib, "SMTP", Smtp)
    monkeypatch.setattr(mail.settings, "smtp_port", 587)
    mail._send_sync("a@x.kz", "Тема", "Текст", (("записка-СЗ-1.pdf", b"%PDF-1"),))

    (part,) = list(messages[0].iter_attachments())
    assert part.get_filename() == "записка-СЗ-1.pdf"
    assert part.get_content_type() == "application/pdf" and part.get_content() == b"%PDF-1"
    assert "Текст" in messages[0].get_body().get_content()
