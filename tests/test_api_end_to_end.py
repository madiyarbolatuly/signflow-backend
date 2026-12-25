"""
Сквозная проверка через HTTP.

Повторяет приёмочные испытания № 2 и № 6 из раздела 7 ТЗ целиком по API:
автор входит, создаёт записку, запускает маршрут, согласующий открывает
ссылку без авторизации, принимает решение, повторное открытие ссылки
отклоняется.
"""

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import client_info
from app.core.security import hash_password
from app.db.base import Base
from app.db.enums import UserRole
from app.db.session import get_async_session
from app.db.tables import ApprovalStep, User
from app.main import app

PREFIX = "/v1"


@pytest_asyncio.fixture
async def api():
    """
    Приложение поверх SQLite в памяти.

    StaticPool здесь обязателен: без него каждое соединение к
    `sqlite:///:memory:` получает собственную пустую базу, и созданные в
    одном запросе строки не видны следующему.
    """
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def override_session():
        async with maker() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    app.dependency_overrides[get_async_session] = override_session
    # TestClient не передаёт адрес клиента, а журнал аудита его записывает.
    app.dependency_overrides[client_info] = lambda: {
        "ip": "10.0.0.7",
        "user_agent": "pytest",
    }

    async with maker() as setup:
        setup.add(
            User(
                email="author@example.com",
                full_name="Автор Служебки",
                position="Инженер",
                role=UserRole.author,
                password_hash=hash_password("verysecret123"),
            )
        )
        await setup.commit()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, maker

    app.dependency_overrides.clear()
    await engine.dispose()


async def test_full_cycle_from_login_to_signature(api):
    client, maker = api

    # ─── вход ────────────────────────────────────────────────────────────────
    resp = await client.post(
        f"{PREFIX}/auth/login",
        json={"email": "author@example.com", "password": "verysecret123"},
    )
    assert resp.status_code == 200, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}

    resp = await client.get(f"{PREFIX}/auth/me", headers=headers)
    assert resp.json()["full_name"] == "Автор Служебки"

    # ─── создание черновика ──────────────────────────────────────────────────
    resp = await client.post(
        f"{PREFIX}/memos",
        headers=headers,
        json={"title": "О направлении на обучение", "body": {"days": 5}},
    )
    assert resp.status_code == 201, resp.text
    memo_id = resp.json()["id"]
    assert resp.json()["status"] == "draft"
    assert resp.json()["number"] is None, "у черновика номера нет"

    # ─── запуск маршрута ─────────────────────────────────────────────────────
    resp = await client.post(
        f"{PREFIX}/memos/{memo_id}/submit",
        headers=headers,
        json={"route": [{"policy": "all", "signers": [{"email": "boss@example.com"}]}]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "in_review"
    assert body["number"], "при запуске маршрута присваивается номер"
    assert body["route"]["groups"][0]["steps"][0]["status"] == "active"

    async with maker() as s:
        token = (await s.execute(__import__("sqlalchemy").select(ApprovalStep.action_token))).scalar_one()

    # ─── подписант открывает ссылку без авторизации ──────────────────────────
    resp = await client.get(f"{PREFIX}/public/sign/{token}")
    assert resp.status_code == 200, resp.text
    public = resp.json()
    assert public["title"] == "О направлении на обучение"
    assert public["author_name"] == "Автор Служебки"
    assert "id" not in public, "держателю ссылки внутренние идентификаторы не нужны"

    # Поля приходят уже с подписью и в читаемом виде.
    assert public["fields"] == [
        {"name": "days", "label": "days", "type": None, "value": 5, "display": "5"}
    ]

    # ─── подписант видит сам документ, а не пересказ полей ───────────────────
    resp = await client.get(f"{PREFIX}/public/sign/{token}/pdf")
    assert resp.status_code == 200, resp.text
    assert resp.content.startswith(b"%PDF-")
    assert resp.headers["content-disposition"].startswith("inline"), (
        "документ должен открываться в браузере, а не уходить в загрузки"
    )

    # ─── решение ─────────────────────────────────────────────────────────────
    resp = await client.post(
        f"{PREFIX}/public/sign/{token}/decide",
        json={"approve": True, "signer_name": "Иван Петров"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["memo_status"] == "approved"

    # ─── повторное открытие ссылки ───────────────────────────────────────────
    resp = await client.get(f"{PREFIX}/public/sign/{token}")
    assert resp.status_code == 410
    assert "уже использована" in resp.json()["detail"]

    resp = await client.post(
        f"{PREFIX}/public/sign/{token}/decide", json={"approve": True}
    )
    assert resp.status_code == 410, "повторно подписать по той же ссылке нельзя"

    resp = await client.get(f"{PREFIX}/public/sign/{token}/pdf")
    assert resp.status_code == 410, "документ по погашенной ссылке больше не отдаётся"

    # Автору тот же документ доступен под его учётной записью.
    resp = await client.get(f"{PREFIX}/memos/{memo_id}/pdf", headers=headers)
    assert resp.status_code == 200
    assert resp.content.startswith(b"%PDF-")

    resp = await client.get(f"{PREFIX}/memos/{memo_id}/pdf")
    assert resp.status_code == 401, "без токена документ не отдаётся"

    # ─── итоговое состояние ──────────────────────────────────────────────────
    resp = await client.get(f"{PREFIX}/memos/{memo_id}", headers=headers)
    assert resp.json()["status"] == "approved"
    step = resp.json()["route"]["groups"][0]["steps"][0]
    assert step["status"] == "approved"
    assert step["signer_name"] == "Иван Петров"


async def test_draft_is_private_to_its_author(api):
    client, maker = api

    async with maker() as s:
        s.add(
            User(
                email="other@example.com",
                full_name="Другой Сотрудник",
                role=UserRole.author,
                password_hash=hash_password("anothersecret1"),
            )
        )
        await s.commit()

    author = await client.post(
        f"{PREFIX}/auth/login",
        json={"email": "author@example.com", "password": "verysecret123"},
    )
    author_headers = {"Authorization": f"Bearer {author.json()['access_token']}"}

    created = await client.post(
        f"{PREFIX}/memos", headers=author_headers, json={"title": "Личный черновик"}
    )
    memo_id = created.json()["id"]

    other = await client.post(
        f"{PREFIX}/auth/login",
        json={"email": "other@example.com", "password": "anothersecret1"},
    )
    other_headers = {"Authorization": f"Bearer {other.json()['access_token']}"}

    resp = await client.get(f"{PREFIX}/memos/{memo_id}", headers=other_headers)
    assert resp.status_code == 403


async def test_wrong_password_is_indistinguishable_from_unknown_user(api):
    client, _ = api

    unknown = await client.post(
        f"{PREFIX}/auth/login",
        json={"email": "nobody@example.com", "password": "whatever123"},
    )
    wrong = await client.post(
        f"{PREFIX}/auth/login",
        json={"email": "author@example.com", "password": "wrongpassword"},
    )

    assert unknown.status_code == wrong.status_code == 401
    # Разные сообщения превратили бы форму входа в справочник сотрудников.
    assert unknown.json()["detail"] == wrong.json()["detail"]


async def test_health_is_open(api):
    client, _ = api
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


# ─── уведомления ─────────────────────────────────────────────────────────────
async def _login(client, email: str, password: str) -> dict:
    resp = await client.post(
        f"{PREFIX}/auth/login", json={"email": email, "password": password}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def test_author_sees_the_outcome_in_notifications(api):
    from sqlalchemy import select

    client, maker = api
    headers = await _login(client, "author@example.com", "verysecret123")

    empty = await client.get(f"{PREFIX}/notifications", headers=headers)
    assert empty.json() == {"unread": 0, "items": []}

    created = await client.post(
        f"{PREFIX}/memos", headers=headers, json={"title": "Отпуск", "body": {}}
    )
    memo_id = created.json()["id"]
    await client.post(
        f"{PREFIX}/memos/{memo_id}/submit",
        headers=headers,
        json={"route": [{"policy": "all", "signers": [{"email": "boss@example.com"}]}]},
    )

    async with maker() as s:
        token = (await s.execute(select(ApprovalStep.action_token))).scalar_one()
    await client.post(f"{PREFIX}/public/sign/{token}/decide", json={"approve": True})

    listing = (await client.get(f"{PREFIX}/notifications", headers=headers)).json()
    assert listing["unread"] == 1
    item = listing["items"][0]
    assert "согласован" in item["message"]
    assert item["link"] == f"/memos/{memo_id}"
    assert item["status"] == "unread"

    # Чужое уведомление неотличимо от несуществующего.
    async with maker() as s:
        s.add(
            User(
                email="other@example.com",
                full_name="Другой Сотрудник",
                role=UserRole.author,
                password_hash=hash_password("anothersecret1"),
            )
        )
        await s.commit()
    other = await _login(client, "other@example.com", "anothersecret1")
    resp = await client.post(f"{PREFIX}/notifications/{item['id']}/read", headers=other)
    assert resp.status_code == 404
    still = (await client.get(f"{PREFIX}/notifications", headers=headers)).json()
    assert still["unread"] == 1, "чужой запрос не должен отметить уведомление"

    resp = await client.post(f"{PREFIX}/notifications/{item['id']}/read", headers=headers)
    assert resp.status_code == 200
    after = (await client.get(f"{PREFIX}/notifications", headers=headers)).json()
    assert after["unread"] == 0
    assert after["items"][0]["status"] == "read"

    assert (await client.get(f"{PREFIX}/notifications")).status_code == 401


# ─── заявления по бланкам ────────────────────────────────────────────────────
async def test_dismissal_statement_from_preview_to_signed_pdf(api):
    """
    Заявление на увольнение: предпросмотр до сохранения, карточка, страница
    подписания и PDF показывают один и тот же документ по образцу бланка.
    """
    from sqlalchemy import select

    from app.db.tables import MemoTemplate
    from app.scripts.seed import apply_templates

    client, maker = api
    async with maker() as s:
        await apply_templates(s)
        await s.commit()
        template_id = (
            await s.execute(select(MemoTemplate.id).where(MemoTemplate.code == "dismissal"))
        ).scalar_one()

    headers = await _login(client, "author@example.com", "verysecret123")

    templates = (await client.get(f"{PREFIX}/admin/templates", headers=headers)).json()
    # Записок ещё нет — порядок по ожидаемой частоте.
    assert [t["code"] for t in templates][:3] == ["memo_free", "annual_leave", "unpaid_leave"]

    # ─── предпросмотр до сохранения: пустое поле видно как пропуск ──────────
    resp = await client.post(
        f"{PREFIX}/memos/render", headers=headers,
        json={"template_id": template_id, "body": {}},
    )
    assert resp.status_code == 200, resp.text
    preview = resp.json()
    assert preview["fields"][0]["missing"] is True
    assert "________" in preview["document"]["paragraphs"][0]
    assert preview["document"]["sender"][-1]["value"] == "Автор Служебки"

    resp = await client.post(
        f"{PREFIX}/memos/render", headers=headers,
        json={"template_id": template_id, "body": {"dismissal_date": "2026-12-15"}},
    )
    assert resp.json()["document"]["paragraphs"] == [
        "Прошу Вас расторгнуть со мной трудовой договор по собственному желанию "
        "«15» декабря 2026 года."
    ]

    # ─── отправка ────────────────────────────────────────────────────────────
    created = await client.post(
        f"{PREFIX}/memos", headers=headers,
        json={
            "title": "Заявление на увольнение",
            "template_id": template_id,
            "body": {"dismissal_date": "2026-12-15"},
            "addressee": "Директору\nТОО «GQ-Group Invest»",
        },
    )
    memo_id = created.json()["id"]
    submitted = await client.post(
        f"{PREFIX}/memos/{memo_id}/submit", headers=headers,
        json={"route": [{"policy": "all", "signers": [{"email": "boss@example.com"}]}]},
    )
    assert submitted.status_code == 200, submitted.text
    document = submitted.json()["document"]
    assert document["addressee"] == ["Директору", "ТОО «GQ-Group Invest»"], (
        "адресат, заданный в записке, важнее адресата шаблона"
    )
    assert "«15» декабря 2026 года" in document["paragraphs"][0]

    # ─── подписант видит тот же документ ─────────────────────────────────────
    async with maker() as s:
        token = (await s.execute(select(ApprovalStep.action_token))).scalar_one()
    public = (await client.get(f"{PREFIX}/public/sign/{token}")).json()
    assert public["document"] == document

    pdf = await client.get(f"{PREFIX}/public/sign/{token}/pdf")
    assert pdf.status_code == 200
    assert pdf.content.startswith(b"%PDF-")



# ─── фирменный бланк компании ────────────────────────────────────────────────
ROUTE = {"route": [{"policy": "all", "signers": [{"email": "boss@example.com"}]}]}


async def _seed_company_and_templates(maker, *, department: str | None = None) -> dict:
    from sqlalchemy import select

    from app.db.tables import Department, MemoTemplate
    from app.scripts.seed import apply_companies, apply_templates

    async with maker() as s:
        await apply_companies(s)
        await apply_templates(s)
        if department:
            dep = Department(name=department)
            s.add(dep)
            await s.flush()
            author = (
                await s.execute(select(User).where(User.email == "author@example.com"))
            ).scalar_one()
            author.department_id = dep.id
        await s.commit()
        rows = (await s.execute(select(MemoTemplate.code, MemoTemplate.id))).all()
    return dict(rows)


async def test_company_letterhead_from_editor_to_signer(api):
    """
    Компания из отдела сотрудника выбирается по умолчанию; её шапка и
    адресат видны в предпросмотре, в карточке, у подписанта и в PDF.
    """
    from sqlalchemy import select

    client, maker = api
    ids = await _seed_company_and_templates(maker, department="IT развитие (AI System Group)")
    headers = await _login(client, "author@example.com", "verysecret123")

    companies = (await client.get(f"{PREFIX}/companies", headers=headers)).json()
    assert [(c["short_name"], c["is_default"], c["has_logo"]) for c in companies] == [
        ("AI System Group", True, True),
        ("Industrial SmartTech", False, True),
        ("GQ-System", False, True),
    ]
    company_id = companies[0]["id"]

    logo = await client.get(f"{PREFIX}/companies/{company_id}/logo")
    assert logo.status_code == 200 and logo.content[:4] == b"\x89PNG", "PNG без авторизации"
    assert (await client.get(f"{PREFIX}/companies/999/logo")).status_code == 404

    # Выбор другой компании меняет шапку, её шрифт и адресата.
    ist = (
        await client.post(
            f"{PREFIX}/memos/render", headers=headers,
            json={"template_id": ids["dismissal"], "company_id": companies[1]["id"],
                  "body": {"dismissal_date": "2026-12-15"}},
        )
    ).json()["document"]
    assert ist["letterhead"]["ru"][0] == "ТОО «Industrial SmartTech»"
    assert ist["letterhead"]["font"] == "narrow"
    assert ist["addressee"] == ["Генеральному директору", "ТОО «Industrial SmartTech»", "М. Усенову"]
    assert (await client.get(f"{PREFIX}/companies")).status_code == 401

    preview = (
        await client.post(
            f"{PREFIX}/memos/render", headers=headers,
            json={"template_id": ids["tax_deduction"], "body": {"date_from": "2027-01-01"}},
        )
    ).json()["document"]
    assert preview["letterhead"]["ru"][0] == "ТОО «AI System Group»"
    assert preview["letterhead"]["company_id"] == company_id
    assert "logo" not in preview["letterhead"], "имя файла наружу не отдаётся"
    assert preview["addressee"] == [
        "Генеральному директору", "ТОО «AI System Group»", "А. Кашабаевой",
    ]
    # Наименование не рвётся между строк: пробелы в нём неразрывные.
    assert "применяется только в ТОО «AI System Group»." in preview["paragraphs"][1]

    memo = (
        await client.post(
            f"{PREFIX}/memos", headers=headers,
            json={"title": "Аванс", "template_id": ids["advance"],
                  "body": {"amount": "150000", "month": "2026-11"}},
        )
    ).json()
    submitted = await client.post(f"{PREFIX}/memos/{memo['id']}/submit", headers=headers,
                                  json=ROUTE)
    assert submitted.status_code == 200, submitted.text
    detail = submitted.json()
    assert detail["company_id"] == company_id, "компания взята из отдела автора"
    assert detail["document"]["paragraphs"] == [
        "Прошу Вас выдать аванс в размере 150\u00a0000 (сто пятьдесят тысяч) тенге "
        "в счет заработной платы за ноябрь 2026 года."
    ]

    async with maker() as s:
        token = (await s.execute(select(ApprovalStep.action_token))).scalar_one()
    public = (await client.get(f"{PREFIX}/public/sign/{token}")).json()
    assert public["document"]["letterhead"] == detail["document"]["letterhead"]
    pdf = await client.get(f"{PREFIX}/public/sign/{token}/pdf")
    assert pdf.content.startswith(b"%PDF-")
    assert b"/Subtype /Image" in pdf.content, "логотип встроен в PDF"


async def test_unknown_company_is_rejected(api):
    client, maker = api
    ids = await _seed_company_and_templates(maker)
    headers = await _login(client, "author@example.com", "verysecret123")
    resp = await client.post(
        f"{PREFIX}/memos", headers=headers,
        json={"title": "x", "template_id": ids["dismissal"], "company_id": 999,
              "body": {"dismissal_date": "2026-12-15"}},
    )
    assert resp.status_code == 404


async def test_iban_format_is_checked_on_the_server(api):
    client, maker = api
    ids = await _seed_company_and_templates(maker)
    headers = await _login(client, "author@example.com", "verysecret123")
    body = {"account_holder": "Иванова И. И.", "iban": "KZ12", "until": "2027-01-01",
            "reason": "сменой банка"}

    preview = (
        await client.post(f"{PREFIX}/memos/render", headers=headers,
                          json={"template_id": ids["salary_account"], "body": body})
    ).json()
    iban = next(f for f in preview["fields"] if f["name"] == "iban")
    assert iban["error"] and "KZ и 18 знаков" in iban["error"]

    resp = await client.post(
        f"{PREFIX}/memos", headers=headers,
        json={"title": "Счёт", "template_id": ids["salary_account"], "body": body},
    )
    assert resp.status_code == 400 and "IBAN" in resp.text

    # Пробелы для удобства чтения — не ошибка.
    body["iban"] = "kz44 9650 3F00 0901 8647"
    resp = await client.post(
        f"{PREFIX}/memos", headers=headers,
        json={"title": "Счёт", "template_id": ids["salary_account"], "body": body},
    )
    assert resp.status_code == 201, resp.text


async def test_childcare_leave_needs_the_birth_certificate(api):
    client, maker = api
    ids = await _seed_company_and_templates(maker)
    headers = await _login(client, "author@example.com", "verysecret123")
    memo = (
        await client.post(
            f"{PREFIX}/memos", headers=headers,
            json={"title": "Отпуск по уходу", "template_id": ids["childcare_leave"],
                  "body": {"child_name": "Иванова А. И.", "date_from": "2027-01-10"}},
        )
    ).json()

    resp = await client.post(f"{PREFIX}/memos/{memo['id']}/submit", headers=headers, json=ROUTE)
    assert resp.status_code == 400
    assert "свидетельства о рождении" in resp.text

    up = await client.post(
        f"{PREFIX}/memos/{memo['id']}/attachments", headers=headers,
        files={"file": ("svidetelstvo.pdf", b"%PDF-1.4 copy", "application/pdf")},
    )
    assert up.status_code == 201
    resp = await client.post(f"{PREFIX}/memos/{memo['id']}/submit", headers=headers, json=ROUTE)
    assert resp.status_code == 200, resp.text


async def test_many_attachments_with_the_same_name_do_not_overwrite(api):
    """Сканы часто называются одинаково: каждый должен скачиваться своим —
    и автору, и подписанту по ссылке."""
    from sqlalchemy import select

    from app.db.tables import ApprovalStep

    client, maker = api
    headers = await _login(client, "author@example.com", "verysecret123")
    memo = (await client.post(f"{PREFIX}/memos", headers=headers, json={"title": "Сканы"})).json()
    url = f"{PREFIX}/memos/{memo['id']}/attachments"
    sent = [("scan.pdf", b"first"), ("scan.pdf", b"second"), ("договор.pdf", b"third")]
    for name, data in sent:
        up = await client.post(url, headers=headers, files={"file": (name, data)})
        assert up.status_code == 201, up.text

    listed = (await client.get(url, headers=headers)).json()
    assert [f["file_name"] for f in listed] == [name for name, _ in sent]
    got = [(await client.get(f"{url}/{f['id']}", headers=headers)).content for f in listed]
    assert got == [data for _, data in sent]

    resp = await client.post(f"{PREFIX}/memos/{memo['id']}/submit", headers=headers, json=ROUTE)
    assert resp.status_code == 200, resp.text
    async with maker() as s:
        token = (await s.execute(select(ApprovalStep.action_token).where(
            ApprovalStep.status == "active"))).scalars().first()
    public = f"{PREFIX}/public/sign/{token}"
    files = (await client.get(public)).json()["attachments"]
    got = [(await client.get(f"{public}/attachments/{f['id']}")).content for f in files]
    assert got == [data for _, data in sent]


async def test_templates_are_listed_most_used_first(api):
    """В списке при создании записки сначала востребованные шаблоны; при
    равном числе записок — ожидаемая частота из seed."""
    from sqlalchemy import select

    from app.db.tables import Memo, MemoTemplate
    from app.scripts.seed import apply_templates

    client, maker = api
    async with maker() as s:
        await apply_templates(s)
        author = (await s.execute(select(User))).scalar_one()
        ids = {t.code: t.id for t in (await s.execute(select(MemoTemplate))).scalars()}
        for code, n in (("advance", 3), ("dismissal", 1)):
            for i in range(n):
                s.add(Memo(author_id=author.id, template_id=ids[code], title=f"{code} {i}"))
        s.add(Memo(author_id=author.id, template_id=None, title="без шаблона"))
        await s.commit()

    headers = await _login(client, "author@example.com", "verysecret123")
    codes = [t["code"] for t in
             (await client.get(f"{PREFIX}/admin/templates", headers=headers)).json()]
    assert codes[:4] == ["advance", "dismissal", "memo_free", "annual_leave"]


# ─── реестр всех записок ─────────────────────────────────────────────────────
async def test_admin_registry_lists_every_sent_memo(api):
    """Администратор видит отправленные записки всех сотрудников с автором,
    отделом, компанией и шаблоном; черновиков в реестре нет; новые сверху."""
    from datetime import datetime, timezone

    from sqlalchemy import select

    from app.db.enums import MemoStatus
    from app.db.tables import Company, Department, Memo, MemoTemplate

    client, maker = api
    templates = await _seed_company_and_templates(maker, department="Бухгалтерия (AISG)")
    async with maker() as s:
        s.add(User(email="boss@example.com", full_name="Админ Реестра",
                   role=UserRole.admin, password_hash=hash_password("adminsecret12")))
        author = (await s.execute(
            select(User).where(User.email == "author@example.com"))).scalar_one()
        company = (await s.execute(select(Company).limit(1))).scalar_one()
        jan, feb = (datetime(2026, m, 1, tzinfo=timezone.utc) for m in (1, 2))
        s.add_all([
            Memo(author_id=author.id, title="Старая", status=MemoStatus.approved,
                 number="1", submitted_at=jan, template_id=templates["advance"],
                 company_id=company.id),
            Memo(author_id=author.id, title="Новая", status=MemoStatus.in_review,
                 number="2", submitted_at=feb),
            Memo(author_id=author.id, title="Черновик", status=MemoStatus.draft),
        ])
        await s.commit()
        advance_title = (await s.execute(
            select(MemoTemplate.title).where(MemoTemplate.code == "advance"))).scalar_one()
        department = (await s.execute(select(Department.name))).scalar_one()

    admin = await _login(client, "boss@example.com", "adminsecret12")
    resp = await client.get(f"{PREFIX}/memos/all", headers=admin)
    assert resp.status_code == 200, resp.text
    rows = resp.json()

    assert [r["title"] for r in rows] == ["Новая", "Старая"]
    old = rows[1]
    assert old["author_name"] == "Автор Служебки"
    assert old["author_department"] == department
    assert old["company"] == company.short_name
    assert old["template_title"] == advance_title
    assert rows[0]["company"] is None and rows[0]["template_title"] is None


async def test_registry_is_for_admins_only(api):
    client, _ = api
    headers = await _login(client, "author@example.com", "verysecret123")
    resp = await client.get(f"{PREFIX}/memos/all", headers=headers)
    assert resp.status_code == 403


# ─── удаление записки ────────────────────────────────────────────────────────
async def test_only_admin_deletes_and_memo_disappears_everywhere(api):
    from sqlalchemy import select

    from app.db.tables import Memo

    client, maker = api
    async with maker() as s:
        s.add(User(email="boss@example.com", full_name="Админ Удаления",
                   role=UserRole.admin, password_hash=hash_password("adminsecret12")))
        await s.commit()

    author = await _login(client, "author@example.com", "verysecret123")
    admin = await _login(client, "boss@example.com", "adminsecret12")
    memo_id = (await client.post(
        f"{PREFIX}/memos", headers=author, json={"title": "Лишнее заявление"})).json()["id"]

    # Автор удалить не может — даже свой черновик.
    resp = await client.delete(f"{PREFIX}/memos/{memo_id}", headers=author)
    assert resp.status_code == 403

    resp = await client.delete(f"{PREFIX}/memos/{memo_id}", headers=admin)
    assert resp.status_code == 204, resp.text

    outgoing = (await client.get(f"{PREFIX}/memos/outgoing", headers=author)).json()
    assert memo_id not in [m["id"] for m in outgoing]
    for headers in (author, admin):
        resp = await client.get(f"{PREFIX}/memos/{memo_id}", headers=headers)
        assert resp.status_code == 404
    resp = await client.delete(f"{PREFIX}/memos/{memo_id}", headers=admin)
    assert resp.status_code == 404

    # Строка осталась: удаление можно отменить.
    async with maker() as s:
        row = (await s.execute(select(Memo).where(Memo.id == memo_id))).scalar_one()
        assert row.deleted_at is not None


# ─── рассмотренные мной ──────────────────────────────────────────────────────
async def test_signer_keeps_the_memo_after_deciding_by_link(api):
    """Решив по ссылке, подписант находит записку у себя в системе: сначала
    ещё на согласовании у других, потом завершённую, с итоговым PDF. Тот, кто
    решения не принимал, и сам автор её в этом перечне не видят."""
    from sqlalchemy import select

    client, maker = api
    async with maker() as s:
        for email in ("boss@example.com", "chief@example.com"):
            s.add(User(email=email, full_name=email, role=UserRole.approver,
                       password_hash=hash_password("signersecret1")))
        await s.commit()

    author = await _login(client, "author@example.com", "verysecret123")
    boss = await _login(client, "boss@example.com", "signersecret1")
    chief = await _login(client, "chief@example.com", "signersecret1")

    async def decided(headers):
        resp = await client.get(f"{PREFIX}/memos/decided", headers=headers)
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def sign(email, approve=True, comment=None):
        async with maker() as s:
            token = (await s.execute(
                select(ApprovalStep.action_token).where(ApprovalStep.signer_email == email)
            )).scalar_one()
        resp = await client.post(f"{PREFIX}/public/sign/{token}/decide",
                                 json={"approve": approve, "comment": comment})
        assert resp.status_code == 200, resp.text

    memo_id = (await client.post(
        f"{PREFIX}/memos", headers=author, json={"title": "Об обучении"})).json()["id"]
    resp = await client.post(
        f"{PREFIX}/memos/{memo_id}/submit",
        headers=author,
        json={"route": [
            {"policy": "all", "signers": [{"email": "boss@example.com"}]},
            {"policy": "all", "signers": [{"email": "chief@example.com"}]},
        ]},
    )
    assert resp.status_code == 200, resp.text
    assert await decided(boss) == [], "решения ещё нет"

    await sign("boss@example.com")
    [row] = await decided(boss)
    assert (row["id"], row["decision"], row["status"]) == (memo_id, "approved", "in_review")
    assert row["author_name"] == "Автор Служебки" and row["decided_at"]
    assert await decided(chief) == [], "его очередь только наступила"

    await sign("chief@example.com", approve=False, comment="Нет бюджета")
    assert (await decided(boss))[0]["status"] == "rejected"
    assert (await decided(boss))[0]["decision"] == "approved", "своё решение, а не итог"
    assert (await decided(chief))[0]["decision"] == "rejected"
    assert await decided(author) == []

    pdf = await client.get(f"{PREFIX}/memos/{memo_id}/pdf", headers=boss)
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-")


async def test_decided_lists_a_memo_once_when_signed_on_two_levels(api):
    client, maker = api
    async with maker() as s:
        s.add(User(email="boss@example.com", full_name="Начальник",
                   role=UserRole.approver, password_hash=hash_password("signersecret1")))
        await s.commit()
    author = await _login(client, "author@example.com", "verysecret123")
    boss = await _login(client, "boss@example.com", "signersecret1")

    memo_id = (await client.post(
        f"{PREFIX}/memos", headers=author, json={"title": "Дважды"})).json()["id"]
    level = {"policy": "all", "signers": [{"email": "boss@example.com"}]}
    submitted = await client.post(f"{PREFIX}/memos/{memo_id}/submit", headers=author,
                                  json={"route": [level, level]})
    assert submitted.status_code == 200, submitted.text
    for group in submitted.json()["route"]["groups"]:
        resp = await client.post(f"{PREFIX}/memos/steps/{group['steps'][0]['id']}/decide",
                                 headers=boss, json={"approve": True})
        assert resp.status_code == 200, resp.text

    rows = (await client.get(f"{PREFIX}/memos/decided", headers=boss)).json()
    assert [r["id"] for r in rows] == [memo_id]
