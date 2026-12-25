"""
Служебные записки: черновики, запуск маршрута, перечни заданий, решения
изнутри системы.
"""

from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, File, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from app.api.deps import AdminUser, ClientInfo, CurrentUser, SessionDep
from app.core.exceptions import http_400, http_403, http_404, http_409
from app.core.security import file_digest
from app.db.enums import MemoStatus, SignMethod, StepStatus
from app.db.tables import (
    ApprovalGroup,
    ApprovalRoute,
    ApprovalStep,
    Attachment,
    Company,
    Department,
    Memo,
    MemoExecutor,
    MemoTemplate,
    User,
)
from app.schemas import (
    AssignedMemoOut,
    AttachmentOut,
    DecidedMemoOut,
    DecisionRequest,
    MemoCreate,
    MemoDetailOut,
    MemoOut,
    MemoRegistryOut,
    MemoUpdate,
    RenderOut,
    RenderRequest,
    SubmitRequest,
)
from app.services import approval, checklist, companies, documents, executors, storage
from app.services.formatting import body_errors, compose_document, preview_fields
from app.services.mail import send_outbox

#: Предел размера вложения. Без него один запрос способен занять диск.
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024

router = APIRouter(tags=["Служебные записки"])


async def _get_own_memo(session, memo_id: int, user: User) -> Memo:
    memo = (
        await session.execute(
            select(Memo).where(Memo.id == memo_id).where(Memo.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if memo is None:
        raise http_404("Служебная записка не найдена")
    if memo.author_id != user.id:
        raise http_403("Доступ только к собственным служебным запискам")
    return memo


async def _load_template(session, template_id: int | None) -> MemoTemplate | None:
    if template_id is None:
        return None
    template = (
        await session.execute(select(MemoTemplate).where(MemoTemplate.id == template_id))
    ).scalar_one_or_none()
    if template is None:
        raise http_404("Шаблон не найден")
    return template


async def _pick_company(session, company_id: int | None, user: User) -> Company | None:
    """
    Компания документа: выбранная автором, иначе компания из его отдела.
    Пустой справочник — документ без фирменной шапки.
    """
    if company_id is not None:
        company = await companies.get(session, company_id)
        if company is None or not company.is_active:
            raise http_404("Компания не найдена")
        return company
    return await companies.default_for(session, user, await companies.active(session))


def _check_body(body: dict | None, template: MemoTemplate | None) -> None:
    """Формат полей (IBAN, сумма) проверяется и на сервере, не только в форме."""
    errors = body_errors(body, template.body_schema if template else None)
    if errors:
        raise http_400("; ".join(errors))


@router.post("", response_model=MemoOut, status_code=status.HTTP_201_CREATED)
async def create_memo(data: MemoCreate, session: SessionDep, user: CurrentUser) -> Memo:
    template = await _load_template(session, data.template_id)
    _check_body(data.body, template)
    company = await _pick_company(session, data.company_id, user)
    memo = Memo(
        author_id=user.id,
        template_id=data.template_id,
        title=data.title,
        body=data.body,
        addressee=(data.addressee or "").strip() or None,
        company_id=company.id if company else None,
        status=MemoStatus.draft,
    )
    session.add(memo)
    await session.flush()
    return memo


@router.put("/{memo_id}", response_model=MemoOut)
async def update_memo(
    memo_id: int, data: MemoUpdate, session: SessionDep, user: CurrentUser
) -> Memo:
    memo = await _get_own_memo(session, memo_id, user)
    if memo.status != MemoStatus.draft:
        raise http_409("Редактировать можно только черновик")

    if data.title is not None:
        memo.title = data.title
    if data.body is not None:
        _check_body(data.body, await _load_template(session, memo.template_id))
        memo.body = data.body
    if data.addressee is not None:
        memo.addressee = data.addressee.strip() or None
    if data.company_id is not None:
        memo.company_id = (await _pick_company(session, data.company_id, user)).id
    await session.flush()
    return memo


@router.post("/render", response_model=RenderOut)
async def render_preview(
    data: RenderRequest, session: SessionDep, user: CurrentUser
) -> dict:
    """
    Предпросмотр ещё не сохранённой записки.

    Лист в редакторе строится тем же кодом, что PDF, а не копией правил
    форматирования на клиенте: копия рано или поздно разошлась бы с
    документом.
    """
    template = await _load_template(session, data.template_id)
    company = await _pick_company(session, data.company_id, user)

    schema = template.body_schema if template else None
    body = await checklist.with_names(session, data.body, schema)
    return {
        "fields": preview_fields(body, schema),
        "document": compose_document(
            schema=schema,
            text_template=template.text_template if template else None,
            body=body,
            addressee=data.addressee,
            author_name=user.full_name,
            author_position=user.position,
            dated=datetime.now(timezone.utc),
            company=companies.as_dict(company),
        ),
    }


@router.get("/suggested-signers", response_model=dict[str, str])
async def suggested_signers(
    template_id: int, session: SessionDep, user: CurrentUser, company_id: int | None = None
) -> dict[str, str]:
    """Ответственные из прошлого обходного листа: имя поля → сотрудник."""
    template = await _load_template(session, template_id)
    return await checklist.suggest(
        session, template_id=template.id, schema=template.body_schema, company_id=company_id
    )


@router.post("/{memo_id}/submit", response_model=MemoDetailOut)
async def submit_memo(
    memo_id: int,
    data: SubmitRequest,
    session: SessionDep,
    user: CurrentUser,
    background: BackgroundTasks,
) -> dict:
    """Запускает маршрут согласования и рассылает задания первого уровня."""
    memo = await _get_own_memo(session, memo_id, user)

    template = await _load_template(session, memo.template_id)
    _check_body(memo.body, template)
    # Бланк требует приложить документ — «Копию свидетельства о рождении
    # прилагаю». Без вложения такое заявление кадры вернут.
    required = (template.body_schema or {}).get("required_attachment") if template else None
    if required:
        has_files = (
            await session.execute(
                select(Attachment.id).where(Attachment.memo_id == memo.id).limit(1)
            )
        ).scalar_one_or_none()
        if has_files is None:
            raise http_400(f"Приложите файл: {required}")

    spec = [
        {
            "policy": level.policy,
            "signers": [s.model_dump(exclude_none=True) for s in level.signers],
        }
        for level in data.route
    ]
    checklist.check_route(memo.body, template.body_schema if template else None, spec)
    route = await approval.build_route(session, memo=memo, spec=spec)
    outbox = approval.collect_outbox(route)
    await executors.assign(
        session,
        memo=memo,
        people=[p.model_dump(exclude_none=True) for p in data.executors],
    )

    # Файл и его хеш нужны до первой подписи: подпись сохраняет хеш того,
    # что подписывали.
    await documents.build_memo_pdf(session, memo)

    # Отправка после ответа и, что важнее, после фиксации транзакции: письмо о
    # событии, которое затем откатилось, хуже отсутствия письма.
    background.add_task(send_outbox, outbox, author_email=user.email)

    return await _detail_payload(session, await _memo_detail(session, memo.id))


@router.post("/{memo_id}/recall", response_model=MemoOut)
async def recall_memo(memo_id: int, session: SessionDep, user: CurrentUser) -> Memo:
    memo = await _get_own_memo(session, memo_id, user)
    await approval.recall(session, memo=memo, actor=user.id)
    return memo


@router.delete("/{memo_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_memo(memo_id: int, session: SessionDep, admin: AdminUser) -> None:
    """
    Удалить записку — только администратор.

    Записка исчезает у всех: из перечней, реестра и по прямому адресу;
    ссылки на подпись перестают работать. Строка, журнал и PDF остаются на
    сервере — удаление можно отменить.
    """
    memo = (
        await session.execute(select(Memo).where(Memo.id == memo_id))
    ).scalar_one_or_none()
    if memo is None:
        raise http_404("Служебная записка не найдена")
    await approval.delete_memo(session, memo=memo, actor=admin.id)


@router.get("/outgoing", response_model=list[MemoOut])
async def outgoing(session: SessionDep, user: CurrentUser) -> list[Memo]:
    """«Мои служебные записки»."""
    rows = await session.execute(
        select(Memo)
        .where(Memo.author_id == user.id)
        .where(Memo.deleted_at.is_(None))
        .order_by(Memo.created_at.desc())
    )
    return list(rows.scalars().all())


@router.get("/all", response_model=list[MemoRegistryOut])
async def registry(session: SessionDep, admin: AdminUser) -> list[dict]:
    """
    Реестр всех записок всех компаний — для администратора.

    Черновиков в нём нет: пока записку не отправили, это рабочий набросок
    автора, а не документ, и показывать его другим незачем. Новые — сверху,
    по дате отправки.
    """
    rows = await session.execute(
        select(Memo, User, Department.name, Company.short_name, MemoTemplate.title)
        .join(User, User.id == Memo.author_id)
        .outerjoin(Department, Department.id == User.department_id)
        .outerjoin(Company, Company.id == Memo.company_id)
        .outerjoin(MemoTemplate, MemoTemplate.id == Memo.template_id)
        .where(Memo.status != MemoStatus.draft)
        .where(Memo.deleted_at.is_(None))
        .order_by(Memo.submitted_at.desc(), Memo.id.desc())
    )
    return [
        {
            **MemoOut.model_validate(memo).model_dump(),
            "author_name": author.full_name,
            "author_department": department,
            "company": company,
            "template_title": template_title,
        }
        for memo, author, department, company, template_title in rows.all()
    ]


@router.get("/incoming", response_model=list[MemoOut])
async def incoming(session: SessionDep, user: CurrentUser) -> list[Memo]:
    """
    «Мне на подпись».

    Задание ищется и по идентификатору сотрудника, и по адресу почты: автор
    мог указать согласующего адресом, не выбрав его из справочника, и такое
    задание всё равно должно появиться в перечне, если человек заходит в
    систему под своей учётной записью.
    """
    rows = await session.execute(
        select(Memo)
        .join(ApprovalRoute, ApprovalRoute.memo_id == Memo.id)
        .join(ApprovalGroup, ApprovalGroup.route_id == ApprovalRoute.id)
        .join(ApprovalStep, ApprovalStep.group_id == ApprovalGroup.id)
        .where(ApprovalStep.status == StepStatus.active)
        .where(
            or_(
                ApprovalStep.signer_user_id == user.id,
                ApprovalStep.signer_email == user.email,
            )
        )
        .where(Memo.deleted_at.is_(None))
        .order_by(Memo.submitted_at.desc())
    )
    return list(rows.scalars().unique().all())


@router.get("/decided", response_model=list[DecidedMemoOut])
async def decided(session: SessionDep, user: CurrentUser) -> list[dict]:
    """
    «Рассмотренные мной» — записки, которые сотрудник согласовал или отклонил.

    Без этого перечня записка пропадала у подписанта сразу после решения:
    из «Мне на подпись» она уходит, а ссылка из письма гаснет. Решения,
    принятые по ссылке, тоже здесь — задание ищется и по адресу почты, как
    в `incoming`. Свежие решения — сверху; подписавший на двух уровнях видит
    записку один раз, с последним своим решением.
    """
    rows = await session.execute(
        select(Memo, User.full_name, ApprovalStep.status, ApprovalStep.decided_at)
        .join(User, User.id == Memo.author_id)
        .join(ApprovalRoute, ApprovalRoute.memo_id == Memo.id)
        .join(ApprovalGroup, ApprovalGroup.route_id == ApprovalRoute.id)
        .join(ApprovalStep, ApprovalStep.group_id == ApprovalGroup.id)
        .where(ApprovalStep.status.in_((StepStatus.approved, StepStatus.rejected)))
        .where(
            or_(
                ApprovalStep.signer_user_id == user.id,
                ApprovalStep.signer_email == user.email,
            )
        )
        .where(Memo.deleted_at.is_(None))
        .order_by(ApprovalStep.decided_at.desc(), ApprovalStep.id.desc())
    )
    latest: dict[int, dict] = {}
    for memo, author_name, decision, decided_at in rows.all():
        latest.setdefault(
            memo.id,
            {
                **MemoOut.model_validate(memo).model_dump(),
                "author_name": author_name,
                "decision": decision,
                "decided_at": decided_at,
            },
        )
    return list(latest.values())


@router.get("/assigned", response_model=list[AssignedMemoOut])
async def assigned(session: SessionDep, user: CurrentUser) -> list[dict]:
    """«На исполнение» — согласованные записки, где сотрудник исполнитель."""
    rows = await session.execute(
        select(Memo, User.full_name)
        .join(User, User.id == Memo.author_id)
        .join(MemoExecutor, MemoExecutor.memo_id == Memo.id)
        .where(executors.addressed_to(user))
        .where(Memo.status == MemoStatus.approved)
        .where(Memo.deleted_at.is_(None))
        .order_by(Memo.completed_at.desc(), Memo.id.desc())
    )
    return [
        {**MemoOut.model_validate(memo).model_dump(), "author_name": author_name}
        for memo, author_name in rows.unique().all()
    ]


async def _memo_detail(session, memo_id: int) -> Memo:
    memo = (
        await session.execute(
            select(Memo)
            .where(Memo.id == memo_id)
            .where(Memo.deleted_at.is_(None))
            .options(
                selectinload(Memo.route)
                .selectinload(ApprovalRoute.groups)
                .selectinload(ApprovalGroup.steps)
            )
        )
    ).scalar_one_or_none()
    if memo is None:
        raise http_404("Служебная записка не найдена")
    return memo


async def _authorized_memo(session, memo_id: int, user: User) -> Memo:
    """Карточка записки с проверкой права её видеть."""
    memo = await _memo_detail(session, memo_id)

    # Видеть карточку вправе автор, администратор и любой участник маршрута.
    if memo.author_id != user.id and user.role != "admin":
        participates = (
            await session.execute(
                select(ApprovalStep.id)
                .join(ApprovalGroup, ApprovalStep.group_id == ApprovalGroup.id)
                .join(ApprovalRoute, ApprovalGroup.route_id == ApprovalRoute.id)
                .where(ApprovalRoute.memo_id == memo_id)
                .where(
                    or_(
                        ApprovalStep.signer_user_id == user.id,
                        ApprovalStep.signer_email == user.email,
                    )
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        # Исполнитель видит записку, только когда она согласована.
        if participates is None and memo.status == MemoStatus.approved:
            participates = (
                await session.execute(
                    select(MemoExecutor.id)
                    .where(MemoExecutor.memo_id == memo_id)
                    .where(executors.addressed_to(user))
                    .limit(1)
                )
            ).scalar_one_or_none()
        if participates is None:
            raise http_403("Нет доступа к этой служебной записке")

    return memo


async def _detail_payload(session, memo: Memo) -> dict:
    """Ответ карточки: поля записки отдаются с подписями из шаблона."""
    author = (
        await session.execute(select(User).where(User.id == memo.author_id))
    ).scalar_one_or_none()
    return {
        **{c.name: getattr(memo, c.name) for c in Memo.__table__.columns},
        "route": memo.route,
        "executors": await executors.of(session, memo.id),
        "fields": await documents.labeled_body(session, memo),
        "author_name": author.full_name if author else None,
        "author_position": author.position if author else None,
        "document": await documents.memo_document(session, memo),
    }


@router.get("/{memo_id}", response_model=MemoDetailOut)
async def memo_detail(memo_id: int, session: SessionDep, user: CurrentUser) -> dict:
    memo = await _authorized_memo(session, memo_id, user)
    return await _detail_payload(session, memo)


@router.post("/steps/{step_id}/decide", response_model=MemoDetailOut)
async def decide_step(
    step_id: int,
    data: DecisionRequest,
    session: SessionDep,
    user: CurrentUser,
    client: ClientInfo,
    background: BackgroundTasks,
) -> dict:
    """Решение изнутри системы, под своей учётной записью."""
    step = (
        await session.execute(select(ApprovalStep).where(ApprovalStep.id == step_id))
    ).scalar_one_or_none()
    if step is None:
        raise http_404("Задание не найдено")

    if step.signer_user_id != user.id and step.signer_email != user.email:
        raise http_403("Это задание адресовано другому сотруднику")

    result = await approval.decide(
        session,
        step=step,
        approve=data.approve,
        comment=data.comment,
        actor=user.id,
        method=SignMethod.internal,
        ip=client["ip"],
        user_agent=client["user_agent"],
    )

    author_email = (
        await session.execute(
            select(User.email)
            .join(Memo, Memo.author_id == User.id)
            .join(ApprovalRoute, ApprovalRoute.memo_id == Memo.id)
            .join(ApprovalGroup, ApprovalGroup.route_id == ApprovalRoute.id)
            .where(ApprovalGroup.id == step.group_id)
        )
    ).scalar_one_or_none()

    if result.memo_status in (MemoStatus.approved, MemoStatus.rejected):
        await documents.finalize_memo_pdf(session, result.memo_id)
        result.outbox += await executors.letters(session, result.memo_id)

    background.add_task(send_outbox, result.outbox, author_email=author_email)

    group = (
        await session.execute(
            select(ApprovalGroup).where(ApprovalGroup.id == step.group_id)
        )
    ).scalar_one()
    route = (
        await session.execute(
            select(ApprovalRoute).where(ApprovalRoute.id == group.route_id)
        )
    ).scalar_one()
    return await _detail_payload(session, await _memo_detail(session, route.memo_id))


@router.get("/{memo_id}/pdf")
async def memo_pdf(memo_id: int, session: SessionDep, user: CurrentUser) -> FileResponse:
    """Файл служебной записки. После завершения маршрута — с листом согласования."""
    memo = await _authorized_memo(session, memo_id, user)
    if not memo.pdf_path:
        raise http_404("Файл ещё не сформирован: маршрут не запускался")

    path = storage.resolve_within_storage(memo.pdf_path)
    if not path.is_file():
        raise http_404("Файл отсутствует в хранилище")

    return FileResponse(
        path,
        media_type="application/pdf",
        filename=f"sluzhebnaya-zapiska-{memo.number or memo.id}.pdf",
    )


@router.post(
    "/{memo_id}/attachments",
    response_model=AttachmentOut,
    status_code=status.HTTP_201_CREATED,
)
async def add_attachment(
    memo_id: int,
    session: SessionDep,
    user: CurrentUser,
    file: UploadFile = File(...),
) -> Attachment:
    memo = await _get_own_memo(session, memo_id, user)
    if memo.status != MemoStatus.draft:
        # После запуска маршрута состав вложений меняться не должен: иначе
        # подписант согласует один комплект, а в деле окажется другой.
        raise http_409("Прикреплять файлы можно только к черновику")

    data = await file.read()
    if not data:
        raise http_409("Файл пуст")
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise http_409(
            f"Файл больше допустимых {MAX_ATTACHMENT_BYTES // (1024 * 1024)} МБ"
        )

    name = storage.safe_file_name(file.filename or "file")
    digest = file_digest(data)
    attachment = Attachment(
        memo_id=memo.id,
        file_name=name,
        # Каталог по содержимому: два разных «scan.pdf» в одной записке
        # раньше ложились в один файл, и второй затирал первый.
        file_path=f"memos/{memo.id}/attachments/{digest[:16]}/{name}",
        size=len(data),
        file_hash=digest,
    )
    storage.save_bytes(attachment.file_path, data)
    session.add(attachment)
    await session.flush()
    return attachment


@router.get("/{memo_id}/attachments", response_model=list[AttachmentOut])
async def list_attachments(
    memo_id: int, session: SessionDep, user: CurrentUser
) -> list[Attachment]:
    await _authorized_memo(session, memo_id, user)
    rows = await session.execute(
        select(Attachment).where(Attachment.memo_id == memo_id).order_by(Attachment.id)
    )
    return list(rows.scalars().all())


@router.get("/{memo_id}/attachments/{attachment_id}")
async def download_attachment(
    memo_id: int, attachment_id: int, session: SessionDep, user: CurrentUser
) -> FileResponse:
    await _authorized_memo(session, memo_id, user)
    attachment = (
        await session.execute(
            select(Attachment)
            .where(Attachment.id == attachment_id)
            .where(Attachment.memo_id == memo_id)
        )
    ).scalar_one_or_none()
    if attachment is None:
        raise http_404("Вложение не найдено")

    path = storage.resolve_within_storage(attachment.file_path)
    if not path.is_file():
        raise http_404("Файл отсутствует в хранилище")

    return FileResponse(path, filename=attachment.file_name)
