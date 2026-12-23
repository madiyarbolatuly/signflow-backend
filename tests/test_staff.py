"""Управление сотрудниками: сброс пароля, отключение и включение."""

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.security import hash_password
from app.db.enums import UserRole
from app.db.tables import ApprovalStep, AuditLog, User
from tests.test_api_end_to_end import PREFIX, _login, api  # noqa: F401 — фикстура

ADMIN = ("root@example.com", "adminsecret12")
SIGNER = ("boss@example.com", "signersecret1")
AUTHOR = ("author@example.com", "verysecret123")


@pytest_asyncio.fixture
async def staff(api):  # noqa: F811
    """Администратор и согласующий; возвращает клиента, базу и идентификаторы."""
    client, maker = api
    async with maker() as s:
        s.add(User(email=ADMIN[0], full_name="Админ", role=UserRole.admin,
                   password_hash=hash_password(ADMIN[1])))
        s.add(User(email=SIGNER[0], full_name="Начальник", role=UserRole.approver,
                   password_hash=hash_password(SIGNER[1])))
        await s.commit()
        ids = dict((await s.execute(select(User.email, User.id))).all())
    return client, maker, ids


async def _submit(client, headers, *signers):
    memo_id = (await client.post(
        f"{PREFIX}/memos", headers=headers, json={"title": "Об обучении"})).json()["id"]
    return memo_id, await client.post(
        f"{PREFIX}/memos/{memo_id}/submit", headers=headers,
        json={"route": [{"policy": "all", "signers": [s]} for s in signers]})


async def _act(client, headers, user_id, action):
    return await client.post(f"{PREFIX}/admin/users/{user_id}/{action}", headers=headers)


async def test_reset_password_replaces_the_forgotten_one(staff):
    client, maker, ids = staff
    admin = await _login(client, *ADMIN)

    resp = await _act(client, admin, ids[SIGNER[0]], "reset-password")
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    password = resp.json()["password"]

    old = await client.post(f"{PREFIX}/auth/login",
                            json={"email": SIGNER[0], "password": SIGNER[1]})
    assert old.status_code == 401
    me = await client.get(f"{PREFIX}/auth/me", headers=await _login(client, SIGNER[0], password))
    assert me.json()["must_change_password"] is True

    async with maker() as s:
        entry = (await s.execute(
            select(AuditLog).where(AuditLog.entity_type == "user"))).scalar_one()
    assert (entry.action, entry.entity_id, entry.actor) == (
        "password_reset", ids[SIGNER[0]], ids[ADMIN[0]])
    assert password not in str(entry.payload), "пароль в журнал не попадает"


async def test_disabled_employee_loses_access_at_once_and_can_return(staff):
    client, maker, ids = staff
    admin, signer = await _login(client, *ADMIN), await _login(client, *SIGNER)
    author = await _login(client, *AUTHOR)
    # Согласующий указан адресом с другим регистром, а не из справочника.
    memo_id, sent = await _submit(client, author, {"email": "Boss@example.com"})
    assert sent.status_code == 200, sent.text
    async with maker() as s:
        token = (await s.execute(select(ApprovalStep.action_token))).scalar_one()
    link = f"{PREFIX}/public/sign/{token}"
    assert (await client.get(link)).status_code == 200

    resp = await _act(client, admin, ids[SIGNER[0]], "disable")
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_active"] is False
    assert [m["id"] for m in resp.json()["waiting"]] == [memo_id]

    assert (await client.get(f"{PREFIX}/auth/me", headers=signer)).status_code == 403
    login = await client.post(f"{PREFIX}/auth/login",
                              json={"email": SIGNER[0], "password": SIGNER[1]})
    assert login.status_code == 401
    for refused in (await client.get(link), await client.get(f"{link}/pdf"),
                    await client.post(f"{link}/decide", json={"approve": True})):
        assert refused.status_code == 410 and "отключена" in refused.json()["detail"]
    assert (await _act(client, admin, ids[SIGNER[0]], "reset-password")).status_code == 409

    # В справочнике для маршрутов его нет, у администратора — есть, в конце.
    users = (await client.get(f"{PREFIX}/admin/users", headers=author)).json()
    assert SIGNER[0] not in [u["email"] for u in users]
    listed = (await client.get(f"{PREFIX}/admin/staff", headers=admin)).json()
    assert listed[-1]["email"] == SIGNER[0] and listed[-1]["is_active"] is False

    assert (await _act(client, admin, ids[SIGNER[0]], "enable")).json()["is_active"] is True
    assert (await client.get(link)).status_code == 200
    assert (await client.get(f"{PREFIX}/auth/me", headers=signer)).status_code == 200


@pytest.mark.parametrize("by", ["user_id", "email"])
async def test_disabled_employee_cannot_be_put_on_a_route(staff, by):
    client, _, ids = staff
    await _act(client, await _login(client, *ADMIN), ids[SIGNER[0]], "disable")
    signer = {"user_id": ids[SIGNER[0]]} if by == "user_id" else {"email": SIGNER[0]}
    _, resp = await _submit(client, await _login(client, *AUTHOR), signer)
    assert resp.status_code == 400 and "отключена" in resp.json()["detail"]


async def test_waiting_counts_later_levels_until_the_route_ends(staff):
    client, _, ids = staff
    admin, author = await _login(client, *ADMIN), await _login(client, *AUTHOR)
    memo_id, _ = await _submit(client, author, {"email": "x@other.kz"}, {"email": SIGNER[0]})

    async def waiting():
        rows = (await client.get(f"{PREFIX}/admin/staff", headers=admin)).json()
        return [m["id"] for r in rows if r["email"] == SIGNER[0] for m in r["waiting"]]

    assert await waiting() == [memo_id]
    await client.post(f"{PREFIX}/memos/{memo_id}/recall", headers=author)
    assert await waiting() == []


async def test_admin_cannot_disable_or_reset_himself(staff):
    client, _, ids = staff
    admin = await _login(client, *ADMIN)
    for action in ("disable", "reset-password"):
        assert (await _act(client, admin, ids[ADMIN[0]], action)).status_code == 409
    assert (await _act(client, admin, "нет-такого", "disable")).status_code == 404


async def test_staff_management_is_for_admins_only(staff):
    client, _, ids = staff
    author = await _login(client, *AUTHOR)
    assert (await client.get(f"{PREFIX}/admin/staff", headers=author)).status_code == 403
    for action in ("disable", "enable", "reset-password"):
        assert (await _act(client, author, ids[SIGNER[0]], action)).status_code == 403
