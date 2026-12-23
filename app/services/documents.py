"""
Сборка файла служебной записки: когда формировать PDF и что в него попадает.

Вынесено из обработчиков, потому что вызывается из трёх мест: при запуске
маршрута и при завершении решения — изнутри системы и по ссылке.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import file_digest
from app.db.enums import MemoStatus
from app.db.tables import ApprovalGroup, ApprovalRoute, ApprovalStep, Memo, MemoTemplate, User
from app.services import checklist, companies, pdf, storage
from app.services.formatting import compose_document, label_fields


async def _template(session: AsyncSession, memo: Memo) -> MemoTemplate | None:
    if memo.template_id is None:
        return None
    return (
        await session.execute(
            select(MemoTemplate).where(MemoTemplate.id == memo.template_id)
        )
    ).scalar_one_or_none()


async def _template_schema(session: AsyncSession, memo: Memo) -> dict | None:
    template = await _template(session, memo)
    return template.body_schema if template else None


async def _author(session: AsyncSession, memo: Memo) -> User | None:
    return (
        await session.execute(select(User).where(User.id == memo.author_id))
    ).scalar_one_or_none()


async def _sheet_rows(session: AsyncSession, memo: Memo) -> list[dict]:
    rows = await session.execute(
        select(ApprovalGroup.order_no, ApprovalStep)
        .join(ApprovalStep, ApprovalStep.group_id == ApprovalGroup.id)
        .join(ApprovalRoute, ApprovalGroup.route_id == ApprovalRoute.id)
        .where(ApprovalRoute.memo_id == memo.id)
        .order_by(ApprovalGroup.order_no, ApprovalStep.id)
    )
    return [
        {
            "order_no": order_no,
            "signer_name": step.signer_name,
            "signer_email": step.signer_email,
            "signer_position": step.signer_position,
            "status": step.status,
            "decided_at": step.decided_at,
            "comment": step.comment,
        }
        for order_no, step in rows.all()
    ]


async def labeled_body(session: AsyncSession, memo: Memo) -> list[dict]:
    """
    Поля записки с подписями из схемы шаблона и готовым к показу значением.

    Сама подстановка живёт в `formatting.label_fields` — ту же функцию
    вызывает генератор PDF, поэтому документ и экран не расходятся.
    """
    schema = await _template_schema(session, memo)
    return label_fields(await checklist.with_names(session, memo.body, schema), schema)


async def public_body(session: AsyncSession, memo: Memo) -> dict:
    """Тело записки для страницы подписания: ФИО вместо идентификаторов."""
    return await checklist.with_names(
        session, memo.body, await _template_schema(session, memo)
    )


async def memo_document(session: AsyncSession, memo: Memo) -> dict | None:
    """
    Документ записки в виде бумажного бланка: кому, от кого, текст, дата.

    None — у шаблона нет связного текста, документ печатается таблицей.
    Датой документа считается день отправки; у черновика — день создания.
    """
    template = await _template(session, memo)
    if template is None or not template.text_template:
        return None
    author = await _author(session, memo)
    return compose_document(
        schema=template.body_schema,
        text_template=template.text_template,
        body=await checklist.with_names(session, memo.body, template.body_schema),
        addressee=memo.addressee,
        author_name=author.full_name if author else None,
        author_position=author.position if author else None,
        dated=memo.submitted_at or memo.created_at,
        submitted_at=memo.submitted_at,
        company=companies.as_dict(await companies.get(session, memo.company_id)),
        marks=await checklist.marks(session, memo, template.body_schema),
    )


async def build_memo_pdf(session: AsyncSession, memo: Memo) -> str:
    """
    Формирует PDF служебной записки и запоминает его хеш.

    Хеш фиксируется здесь, при запуске маршрута, и именно его сохраняет
    каждая подпись: так расхождение с текущим файлом доказуемо (ТЗ, п. 5.1.6).
    Лист согласования при этом не добавляется — подписей ещё нет.
    """
    data = pdf.render(
        memo=memo,
        author=await _author(session, memo),
        template_schema=await _template_schema(session, memo),
        document=await memo_document(session, memo),
    )

    relative = f"memos/{memo.id}/memo.pdf"
    storage.save_bytes(relative, data)
    memo.pdf_path = relative
    memo.file_hash = file_digest(data)
    await session.flush()
    return relative


async def finalize_memo_pdf(session: AsyncSession, memo_id: int) -> str | None:
    """
    Дописывает к документу лист согласования после завершения маршрута.

    Вызывается при любом исходе, кроме отзыва: отклонённая записка тоже
    получает лист — на нём видно, кто и почему остановил согласование.

    `file_hash` здесь сознательно **не** пересчитывается: он относится к
    подписанному содержимому, а лист согласования добавляется уже после
    подписания. Перезапись хеша сделала бы все сохранённые подписи
    «несовпадающими».
    """
    memo = (
        await session.execute(select(Memo).where(Memo.id == memo_id))
    ).scalar_one_or_none()
    if memo is None or memo.status not in (MemoStatus.approved, MemoStatus.rejected):
        return None

    data = pdf.render(
        memo=memo,
        author=await _author(session, memo),
        template_schema=await _template_schema(session, memo),
        sheet_rows=await _sheet_rows(session, memo),
        document=await memo_document(session, memo),
    )

    relative = f"memos/{memo.id}/memo_signed.pdf"
    storage.save_bytes(relative, data)
    memo.pdf_path = relative
    await session.flush()
    return relative
