"""Обходной лист: ответственные, отметки из решений, подстановка прошлых."""

import pytest_asyncio
from sqlalchemy import select

from app.core.security import hash_password
from app.db.tables import ApprovalStep, Company, MemoTemplate, User
from app.scripts.seed import apply_companies, apply_templates
from app.services import checklist
from tests.test_api_end_to_end import PREFIX, _login, api  # noqa: F401 — фикстура

FIELDS = ("resp_manager", "resp_it", "resp_legal", "resp_accounting", "resp_security", "resp_hr")
PASSWORD = "personsecret1"


@pytest_asyncio.fixture
async def office(api):  # noqa: F811
    """Шаблоны, компания и по ответственному на каждый отдел."""
    client, maker = api
    async with maker() as s:
        await apply_companies(s)
        await apply_templates(s)
        for i, name in enumerate(FIELDS):
            s.add(User(email=f"{name}@x.kz", full_name=f"Фамилия{i} Имя Отчество",
                       password_hash=hash_password(PASSWORD)))
        await s.commit()
        template = (await s.execute(
            select(MemoTemplate.id).where(MemoTemplate.code == "clearance"))).scalar_one()
        company = (await s.execute(select(Company.id).order_by(Company.id))).scalars().first()
        ids = dict((await s.execute(select(User.email, User.id))).all())
    people = {name: ids[f"{name}@x.kz"] for name in FIELDS}
    headers = await _login(client, "author@example.com", "verysecret123")
    return client, maker, headers, template, company, people


async def _create(office, people=None, **body):
    client, _, headers, template, company, default = office
    resp = await client.post(f"{PREFIX}/memos", headers=headers, json={
        "title": "Обходной лист", "template_id": template, "company_id": company,
        "body": {"dismissal_date": "2026-12-30", **(people or default), **body}})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _submit(office, memo_id, people=None, **level):
    client, _, headers, *_, default = office
    signers = [{"user_id": i} for i in dict.fromkeys((people or default).values())]
    return await client.post(f"{PREFIX}/memos/{memo_id}/submit", headers=headers,
                             json={"route": [{"policy": "all", "signers": signers, **level}]})


async def _decide(office, name, approve=True, comment=None):
    client, maker, *_ = office
    async with maker() as s:
        step = (await s.execute(select(ApprovalStep.id).where(
            ApprovalStep.signer_email == f"{name}@x.kz", ApprovalStep.status == "active"
        ))).scalar_one()
    resp = await client.post(f"{PREFIX}/memos/steps/{step}/decide",
                             headers=await _login(client, f"{name}@x.kz", PASSWORD),
                             json={"approve": approve, "comment": comment})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_marks_appear_in_the_row_of_the_one_who_signed(office):
    client, maker, *_ = office
    memo_id = await _create(office, laptop_sn="NB-7")
    sent = await _submit(office, memo_id)
    assert sent.status_code == 200, sent.text
    doc = sent.json()["document"]
    assert doc["kind"] == "checklist" and not doc["addressee"] and not doc["sender"]
    assert [f["label"] for f in doc["header_fields"]] == [
        "ФИО работника", "Должность", "Дата увольнения"]
    assert [r["person"] for r in doc["checklist"]] == [f"Фамилия{i} И.\u00a0О." for i in range(6)]
    assert doc["checklist"][1]["items"][:2] == ["Ноутбук с/н NB-7", "Монитор с/н ________"]
    assert all(r["mark"] == "" and r["signed_at"] == "" for r in doc["checklist"])

    rows = (await _decide(office, "resp_it", comment="ноутбук принят"))["document"]["checklist"]
    assert rows[1]["mark"] == "Сдано: ноутбук принят" and rows[1]["signed_at"]
    assert [i for i, r in enumerate(rows) if r["mark"]] == [1], "чужие строки пустые"

    # По ссылке видны ФИО, а не внутренние идентификаторы.
    async with maker() as s:
        token = (await s.execute(select(ApprovalStep.action_token).where(
            ApprovalStep.signer_email == "resp_legal@x.kz"))).scalar_one()
    public = (await client.get(f"{PREFIX}/public/sign/{token}")).json()
    assert public["body"]["resp_it"] == "Фамилия1 Имя Отчество"
    assert not any(i in str(public) for i in office[-1].values())

    rows = (await _decide(office, "resp_hr", False, "нет пропуска"))["document"]["checklist"]
    assert rows[5]["mark"] == "Не сдано: нет пропуска" and rows[5]["status"] == "rejected"


async def test_one_person_may_answer_for_two_departments(office):
    people = {**office[-1], "resp_security": office[-1]["resp_it"]}
    memo_id = await _create(office, people)
    assert (await _submit(office, memo_id, people)).status_code == 200
    rows = (await _decide(office, "resp_it"))["document"]["checklist"]
    assert [i for i, r in enumerate(rows) if r["mark"] == "Сдано"] == [1, 4]


async def test_every_responsible_must_be_on_the_route(office):
    people = office[-1]
    memo_id = await _create(office)
    without_hr = {k: v for k, v in people.items() if k != "resp_hr"}
    resp = await _submit(office, memo_id, without_hr)
    assert resp.status_code == 400 and "кадрового" in resp.json()["detail"]
    # «Достаточно одного» оставило бы строки остальных пустыми.
    resp = await _submit(office, memo_id, policy="any")
    assert resp.status_code == 400 and "Подписывают все" in resp.json()["detail"]
    # Чужое имя при своём адресе отметку за ответственного не даёт.
    signers = [{"user_id": i} for i in without_hr.values()]
    signers.append({"email": "me@x.kz", "name": "Фамилия5 Имя Отчество"})
    resp = await _submit(office, memo_id, signers=signers)
    assert resp.status_code == 400

    memo_id = await _create(office, without_hr)
    resp = await _submit(office, memo_id, without_hr)
    assert resp.status_code == 400 and "Выберите ответственного" in resp.json()["detail"]


async def test_last_approved_sheet_suggests_the_responsible(office):
    client, maker, headers, template, company, people = office

    async def suggested(company_id=company):
        resp = await client.get(f"{PREFIX}/memos/suggested-signers", headers=headers,
                                params={"template_id": template, "company_id": company_id})
        assert resp.status_code == 200, resp.text
        return resp.json()

    await _submit(office, await _create(office))
    assert await suggested() == {}, "незавершённый лист ничего не подтверждает"
    for name in FIELDS:
        await _decide(office, name)

    # Руководитель у каждого свой — его не подставляем.
    assert await suggested() == {k: v for k, v in people.items() if k != "resp_manager"}
    assert await suggested(company + 1) == {}, "у другой компании свои ответственные"

    async with maker() as s:
        (await s.get(User, people["resp_it"])).is_active = False
        await s.commit()
    assert "resp_it" not in await suggested(), "уволенного не предлагаем"


async def test_preview_shows_names_and_unknown_id_is_a_gap(office):
    client, _, headers, template, company, people = office
    resp = await client.post(f"{PREFIX}/memos/render", headers=headers, json={
        "template_id": template, "company_id": company,
        "body": {"resp_it": people["resp_it"], "resp_hr": "нет-такого"}})
    rows = resp.json()["document"]["checklist"]
    assert rows[1]["person"] == "Фамилия1 И.\u00a0О." and rows[5]["person"] == "________"


def test_other_templates_are_not_affected():
    checklist.check_route({"days": 5}, {"fields": [{"name": "days", "type": "number"}]}, [])
    checklist.check_route(None, None, [])


def test_signed_sheet_fits_one_page():
    """Бумажный обходной лист — одна страница; подпись работника не должна
    уезжать на вторую, даже когда все отделы расписались с пояснениями."""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.scripts.seed import COMPANIES, TEMPLATES
    from app.services import pdf
    from app.services.formatting import compose_document

    now = datetime(2026, 12, 30, 9, 0, tzinfo=timezone.utc)
    template = next(t for t in TEMPLATES if t["code"] == "clearance")
    names = {name: "Константинопольский Александр Владимирович" for name in FIELDS}
    document = compose_document(
        schema=template["body_schema"], text_template=template["text_template"],
        body={"dismissal_date": "2026-12-30", "laptop_sn": "NB-1", **names},
        addressee=None, author_name="Иванов Иван Иванович", author_position="Инженер",
        dated=now, submitted_at=now, company={"id": 1, **COMPANIES[0]},
        marks={name: {"status": "approved", "decided_at": now, "comment": "задолженности нет"}
               for name in FIELDS},
    )
    memo = SimpleNamespace(number="СЗ-2026-0001", title="Обходной лист", body={},
                           created_at=now, submitted_at=now, file_hash=None)
    data = pdf.render(memo=memo, author=None, document=document)
    assert data.count(b"/Type /Page\n") + data.count(b"/Type /Page ") == 1
