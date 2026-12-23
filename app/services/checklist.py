"""
Обходной лист: таблица отделов, где каждый ответственный ставит отметку.

Строки таблицы описаны в схеме шаблона (`checklist`), ответственный — поле
типа `employee`, в теле записки хранится идентификатор сотрудника. Отметка и
подпись в строке — это решение того же сотрудника в маршруте: отдельно их
никто не вписывает, поэтому «сдано» без подписи в листе появиться не может.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import http_400
from app.db.enums import GroupPolicy, MemoStatus
from app.db.tables import ApprovalGroup, ApprovalRoute, ApprovalStep, Memo, User


def employee_fields(schema: dict | None) -> list[dict]:
    return [f for f in (schema or {}).get("fields", []) if f.get("type") == "employee"]


async def with_names(session: AsyncSession, body: dict | None, schema: dict | None) -> dict:
    """Тело записки, где вместо идентификаторов сотрудников — их ФИО."""
    body = dict(body or {})
    names = [f["name"] for f in employee_fields(schema)]
    ids = {str(body[n]) for n in names if body.get(n)}
    if ids:
        found = dict(
            (await session.execute(select(User.id, User.full_name).where(User.id.in_(ids)))).all()
        )
        for name in names:
            body[name] = found.get(str(body.get(name)), "")
    return body


async def marks(session: AsyncSession, memo: Memo, schema: dict | None) -> dict[str, dict]:
    """
    Решения ответственных: имя поля → {status, decided_at, comment}.

    Сопоставление по учётной записи, а не по ФИО: имя в шаге автор может
    прислать любое, и отметку за другого поставил бы кто угодно.
    """
    fields = employee_fields(schema)
    if not fields or memo.id is None:
        return {}
    steps = (
        await session.execute(
            select(ApprovalStep)
            .join(ApprovalGroup, ApprovalGroup.id == ApprovalStep.group_id)
            .join(ApprovalRoute, ApprovalRoute.id == ApprovalGroup.route_id)
            .where(ApprovalRoute.memo_id == memo.id)
            .where(ApprovalStep.signer_user_id.is_not(None))
            .where(ApprovalStep.decided_at.is_not(None))
            .order_by(ApprovalStep.decided_at)
        )
    ).scalars()
    decided = {
        s.signer_user_id: {
            "status": s.status, "decided_at": s.decided_at, "comment": s.comment
        }
        for s in steps
    }
    body = memo.body or {}
    return {
        f["name"]: decided[body[f["name"]]]
        for f in fields
        if body.get(f["name"]) in decided
    }


def check_route(body: dict | None, schema: dict | None, route: list[dict]) -> None:
    """
    Каждый ответственный из таблицы обязан быть в маршруте.

    Иначе лист согласовался бы целиком, а строка отдела осталась пустой. По
    той же причине на его уровне не годится «достаточно одного».
    """
    body = body or {}
    for field in employee_fields(schema):
        label, user_id = field.get("label") or field["name"], body.get(field["name"])
        if not user_id:
            if field.get("required"):
                raise http_400(f"Выберите ответственного: «{label}»")
            continue
        levels = [
            level for level in route
            if any(s.get("user_id") == user_id for s in level["signers"])
        ]
        if not levels:
            raise http_400(f"Добавьте в маршрут ответственного: «{label}»")
        if all(
            level.get("policy") == GroupPolicy.any_of and len(level["signers"]) > 1
            for level in levels
        ):
            raise http_400(
                f"«{label}»: на этом уровне выберите условие «Подписывают все»"
            )


async def suggest(
    session: AsyncSession, *, template_id: int, schema: dict | None, company_id: int | None
) -> dict[str, str]:
    """
    Кто отвечал в прошлый раз: из последнего согласованного листа компании.

    Список ответственных не хранится в шаблоне: люди меняются, а код
    шаблонов лежит в репозитории. Берётся только завершённый лист — в нём
    каждый подтвердил, что это его участок. Непосредственный руководитель у
    каждого свой, поэтому поля с `suggest: false` пропускаются.
    """
    fields = [f["name"] for f in employee_fields(schema) if f.get("suggest", True)]
    if not fields:
        return {}
    last = (
        await session.execute(
            select(Memo.body)
            .where(Memo.template_id == template_id)
            .where(Memo.company_id == company_id)
            .where(Memo.status == MemoStatus.approved)
            .where(Memo.deleted_at.is_(None))
            .order_by(Memo.completed_at.desc(), Memo.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none() or {}
    picked = {name: last[name] for name in fields if last.get(name)}
    active = set(
        (
            await session.execute(
                select(User.id)
                .where(User.id.in_(set(picked.values())))
                .where(User.is_active.is_(True))
            )
        ).scalars()
    )
    return {name: user_id for name, user_id in picked.items() if user_id in active}
