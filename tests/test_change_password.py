"""Смена пароля: предлагается после входа с выданным, доступна в любой момент."""

from sqlalchemy import select

from app.core.security import verify_password
from app.db.tables import User
from app.scripts.issue_passwords import issue_for_company
from tests.test_api_end_to_end import PREFIX, api  # noqa: F401 — фикстура

OLD = "verysecret123"
NEW = "мой-новый-пароль"


async def _login(client, password: str = OLD) -> dict:
    resp = await client.post(
        f"{PREFIX}/auth/login", json={"email": "author@example.com", "password": password}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _issued_password(maker) -> None:
    """Пароль автора — выданный администратором."""
    async with maker() as s:
        user = (await s.execute(select(User))).scalar_one()
        user.must_change_password = True
        await s.commit()


async def _change(client, headers, current: str, new: str):
    return await client.post(
        f"{PREFIX}/auth/change-password",
        headers=headers,
        json={"current_password": current, "new_password": new},
    )


async def test_issued_password_is_flagged_but_does_not_block_work(api):
    """После входа с выданным паролем смену предлагают, но не требуют."""
    client, maker = api
    await _issued_password(maker)
    headers = await _login(client)

    me = await client.get(f"{PREFIX}/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["must_change_password"] is True

    resp = await client.get(f"{PREFIX}/memos/outgoing", headers=headers)
    assert resp.status_code == 200, "работать можно и с выданным паролем"

    resp = await _change(client, headers, OLD, NEW)
    assert resp.status_code == 204, resp.text

    assert (await client.get(f"{PREFIX}/auth/me", headers=headers)).json()[
        "must_change_password"
    ] is False
    assert (await client.get(f"{PREFIX}/memos/outgoing", headers=headers)).status_code == 200

    # Старый пароль больше не подходит, новый — подходит.
    resp = await client.post(
        f"{PREFIX}/auth/login", json={"email": "author@example.com", "password": OLD}
    )
    assert resp.status_code == 401
    await _login(client, NEW)


async def test_wrong_current_password_is_400_not_401(api):
    """На 401 клиент выходит из системы — за опечатку в старом пароле это лишнее."""
    client, _ = api
    headers = await _login(client)
    resp = await _change(client, headers, "не-тот-пароль", NEW)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Текущий пароль указан неверно"


async def test_new_password_rules(api):
    client, _ = api
    headers = await _login(client)

    assert (await _change(client, headers, OLD, "short")).status_code == 422
    resp = await _change(client, headers, OLD, OLD)
    assert resp.status_code == 400 and "отличаться" in resp.json()["detail"]
    # 40 кириллических букв — 80 байт: bcrypt отбросил бы хвост.
    resp = await _change(client, headers, OLD, "ж" * 40)
    assert resp.status_code == 400 and "72" in resp.json()["detail"]


async def test_password_can_be_changed_any_time(api):
    client, maker = api
    headers = await _login(client)
    assert (await _change(client, headers, OLD, NEW)).status_code == 204
    async with maker() as s:
        user = (await s.execute(select(User))).scalar_one()
        assert verify_password(NEW, user.password_hash)
        assert user.must_change_password is False


async def test_users_list_does_not_expose_the_flag(api):
    client, _ = api
    headers = await _login(client)
    users = (await client.get(f"{PREFIX}/admin/users", headers=headers)).json()
    assert users and "must_change_password" not in users[0]


async def test_admin_created_password_must_be_changed(api):
    client, maker = api
    async with maker() as s:
        user = (await s.execute(select(User))).scalar_one()
        user.role = "admin"
        await s.commit()
    headers = await _login(client)

    resp = await client.post(
        f"{PREFIX}/admin/users",
        headers=headers,
        json={"email": "new@example.com", "full_name": "Новый Сотрудник",
              "password": "temporary123"},
    )
    assert resp.status_code == 201, resp.text
    resp = await client.post(
        f"{PREFIX}/auth/login", json={"email": "new@example.com", "password": "temporary123"}
    )
    new_headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    assert (await client.get(f"{PREFIX}/auth/me", headers=new_headers)).json()[
        "must_change_password"
    ] is True


async def test_issued_passwords_must_be_changed(session):
    from tests.test_issue_passwords import _staff

    users = await _staff(session)
    await issue_for_company(session, "AI System Group")
    assert users["a"].must_change_password is True
    assert users["b"].must_change_password is False, "свой пароль не трогаем"
