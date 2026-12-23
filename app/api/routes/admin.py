"""Администрирование: сотрудники, подразделения, шаблоны служебных записок."""

from fastapi import APIRouter, Response, status
from sqlalchemy import func, or_, select

from app.api.deps import AdminUser, ClientInfo, CurrentUser, SessionDep
from app.core.exceptions import http_404, http_409
from app.core.security import hash_password
from app.db.enums import RouteStatus, StepStatus, UserRole
from app.db.tables import (
    ApprovalGroup,
    ApprovalRoute,
    ApprovalStep,
    AuditLog,
    Department,
    Memo,
    MemoTemplate,
    User,
)
from app.schemas import (
    DepartmentIn,
    DepartmentOut,
    IssuedPassword,
    StaffOut,
    TemplateIn,
    TemplateOut,
    UserIn,
    UserOut,
)
from app.scripts.issue_passwords import new_password
from app.scripts.seed import TEMPLATE_POPULARITY

router = APIRouter(tags=["Администрирование"])


# ─── шаблоны ─────────────────────────────────────────────────────────────────
@router.get("/templates", response_model=list[TemplateOut])
async def list_templates(session: SessionDep, user: CurrentUser) -> list[MemoTemplate]:
    """
    Доступно всем: автор выбирает шаблон при создании записки.

    Сначала самые востребованные — по числу записок, созданных по шаблону
    (черновики тоже считаются: человек этот шаблон искал). При равенстве, в
    том числе пока записок нет, — по ожидаемой частоте (`TEMPLATE_POPULARITY`),
    затем заведённые администратором — в порядке заведения.
    """
    usage = (
        select(Memo.template_id, func.count(Memo.id).label("uses"))
        .where(Memo.template_id.is_not(None))
        .where(Memo.deleted_at.is_(None))
        .group_by(Memo.template_id)
        .subquery()
    )
    rows = await session.execute(
        select(MemoTemplate, func.coalesce(usage.c.uses, 0))
        .outerjoin(usage, usage.c.template_id == MemoTemplate.id)
        .where(MemoTemplate.is_active.is_(True))
    )
    rank = {code: i for i, code in enumerate(TEMPLATE_POPULARITY)}
    ordered = sorted(
        rows.all(),
        key=lambda row: (-row[1], rank.get(row[0].code, len(rank)), row[0].id),
    )
    return [template for template, _ in ordered]


@router.post("/templates", response_model=TemplateOut, status_code=status.HTTP_201_CREATED)
async def create_template(
    data: TemplateIn, session: SessionDep, admin: AdminUser
) -> MemoTemplate:
    exists = (
        await session.execute(select(MemoTemplate).where(MemoTemplate.code == data.code))
    ).scalar_one_or_none()
    if exists is not None:
        raise http_409(f"Шаблон с кодом «{data.code}» уже существует")

    template = MemoTemplate(**data.model_dump())
    session.add(template)
    await session.flush()
    return template


# ─── подразделения ───────────────────────────────────────────────────────────
@router.get("/departments", response_model=list[DepartmentOut])
async def list_departments(session: SessionDep, user: CurrentUser) -> list[Department]:
    rows = await session.execute(select(Department).order_by(Department.name))
    return list(rows.scalars().all())


@router.post("/departments", response_model=DepartmentOut, status_code=status.HTTP_201_CREATED)
async def create_department(
    data: DepartmentIn, session: SessionDep, admin: AdminUser
) -> Department:
    exists = (
        await session.execute(select(Department).where(Department.name == data.name))
    ).scalar_one_or_none()
    if exists is not None:
        raise http_409(f"Подразделение «{data.name}» уже существует")

    department = Department(**data.model_dump())
    session.add(department)
    await session.flush()
    return department


# ─── сотрудники ──────────────────────────────────────────────────────────────
@router.get("/users", response_model=list[UserOut])
async def list_users(session: SessionDep, user: CurrentUser) -> list[User]:
    """
    Доступно всем: справочник нужен автору, чтобы выбрать согласующих при
    построении маршрута. Пароли и признак активности в схему ответа не входят.
    """
    rows = await session.execute(
        select(User).where(User.is_active.is_(True)).order_by(User.full_name)
    )
    return list(rows.scalars().all())


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def create_user(data: UserIn, session: SessionDep, admin: AdminUser) -> User:
    if data.role not in UserRole.ALL:
        raise http_409(f"Неизвестная роль: {data.role}")

    email = data.email.lower()
    exists = (
        await session.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()
    if exists is not None:
        raise http_409(f"Сотрудник с адресом {email} уже заведён")

    user = User(
        email=email,
        full_name=data.full_name,
        position=data.position,
        department_id=data.department_id,
        role=data.role,
        # Пароль необязателен: сотруднику, который только подписывает по
        # ссылке, учётная запись для входа не нужна.
        password_hash=hash_password(data.password) if data.password else None,
        # Пароль придумал администратор — при входе сотруднику предложат сменить.
        must_change_password=bool(data.password),
    )
    session.add(user)
    await session.flush()
    return user


async def _staff_row(session, user: User) -> dict:
    """Сотрудник вместе с записками, которые ждут его решения.

    Считаются и задания следующих уровней: очередь до них ещё не дошла, но,
    если человека отключить, маршрут остановится и на них. Задание ищется и
    по почте — автор мог указать согласующего адресом.
    """
    waiting = await session.execute(
        select(Memo.id, Memo.number, Memo.title)
        .join(ApprovalRoute, ApprovalRoute.memo_id == Memo.id)
        .join(ApprovalGroup, ApprovalGroup.route_id == ApprovalRoute.id)
        .join(ApprovalStep, ApprovalStep.group_id == ApprovalGroup.id)
        .where(ApprovalRoute.status == RouteStatus.active)
        .where(ApprovalStep.status.in_((StepStatus.active, StepStatus.pending)))
        .where(
            or_(
                ApprovalStep.signer_user_id == user.id,
                ApprovalStep.signer_email == user.email,
            )
        )
        .where(Memo.deleted_at.is_(None))
        .distinct()
        .order_by(Memo.id)
    )
    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name,
        "position": user.position,
        "department_id": user.department_id,
        "role": user.role,
        "is_active": user.is_active,
        "has_password": bool(user.password_hash),
        "waiting": [
            {"id": id_, "number": number, "title": title}
            for id_, number, title in waiting.all()
        ],
    }


async def _staff_member(session, user_id: str) -> User:
    user = (
        await session.execute(select(User).where(User.id == user_id))
    ).scalar_one_or_none()
    if user is None:
        raise http_404("Сотрудник не найден")
    return user


def _audit(session, user: User, action: str, admin: User, client: dict) -> None:
    session.add(
        AuditLog(
            entity_type="user",
            entity_id=user.id,
            action=action,
            actor=admin.id,
            ip=client["ip"],
            user_agent=client["user_agent"],
        )
    )


@router.get("/staff", response_model=list[StaffOut])
async def list_staff(session: SessionDep, admin: AdminUser) -> list[dict]:
    """Все сотрудники, включая отключённых (они в конце), — только
    администратору. Для выбора согласующих служит `/users`."""
    rows = await session.execute(
        select(User).order_by(User.is_active.desc(), User.full_name)
    )
    return [await _staff_row(session, user) for user in rows.scalars().all()]


@router.post("/users/{user_id}/reset-password", response_model=IssuedPassword)
async def reset_password(
    user_id: str,
    session: SessionDep,
    admin: AdminUser,
    client: ClientInfo,
    response: Response,
) -> dict:
    """
    Новый пароль вместо забытого. Прежний узнать нельзя — хранится хеш.

    Пароль возвращается единственный раз и в журнал не попадает; при входе
    сотруднику предложат задать свой.
    """
    user = await _staff_member(session, user_id)
    if user.id == admin.id:
        raise http_409("Свой пароль меняйте кнопкой с ключом вверху страницы")
    if not user.is_active:
        raise http_409("Сотрудник отключён — сначала включите учётную запись")

    password = new_password()
    user.password_hash = hash_password(password)
    user.must_change_password = True
    _audit(session, user, "password_reset", admin, client)
    await session.flush()

    response.headers["Cache-Control"] = "no-store"
    return {"password": password}


@router.post("/users/{user_id}/disable", response_model=StaffOut)
async def disable_user(
    user_id: str, session: SessionDep, admin: AdminUser, client: ClientInfo
) -> dict:
    """
    Отключить уволенного: вход, уже открытая сессия и ссылки подписания
    перестают работать сразу, в новый маршрут его не поставить.

    Записки, где ждут его решения, не меняются: кого поставить вместо него,
    решает автор. Их перечень возвращается, чтобы администратор это видел.
    """
    user = await _staff_member(session, user_id)
    # Заодно это гарантирует, что хотя бы один администратор останется.
    if user.id == admin.id:
        raise http_409("Нельзя отключить собственную учётную запись")
    if user.is_active:
        user.is_active = False
        _audit(session, user, "disabled", admin, client)
        await session.flush()
    return await _staff_row(session, user)


@router.post("/users/{user_id}/enable", response_model=StaffOut)
async def enable_user(
    user_id: str, session: SessionDep, admin: AdminUser, client: ClientInfo
) -> dict:
    """Вернуть отключённого: прежний пароль и неистёкшие ссылки снова работают."""
    user = await _staff_member(session, user_id)
    if not user.is_active:
        user.is_active = True
        _audit(session, user, "enabled", admin, client)
        await session.flush()
    return await _staff_row(session, user)
