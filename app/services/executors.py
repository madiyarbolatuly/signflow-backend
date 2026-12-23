"""
Исполнители: кому отправить документ, когда его согласуют.

Исполнитель ничего не подписывает и в маршруте не участвует — согласование
его не ждёт. После последней подписи он получает письмо с готовым PDF и, если
у него есть учётная запись, видит записку в «На исполнение». До этого момента
записка ему не видна: её ещё могут отклонить.
"""

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import http_400
from app.db.enums import MemoStatus
from app.db.tables import Attachment, AuditLog, Memo, MemoExecutor, Notification, User
from app.services import approval, storage
from app.services.approval import OutboxItem


def addressed_to(user: User):
    """Условие «исполнитель — этот сотрудник». И по почте: автор мог указать
    его адресом, а учётную запись завели позже."""
    return or_(MemoExecutor.user_id == user.id, MemoExecutor.email == user.email)


async def assign(session: AsyncSession, *, memo: Memo, people: list[dict]) -> None:
    """Запоминает исполнителей при отправке записки на согласование."""
    seen: set[str] = set()
    for person in people:
        user_id, email = person.get("user_id"), str(person.get("email") or "").strip().lower()
        if not user_id and not email:
            raise http_400("У исполнителя не указан ни сотрудник, ни адрес почты")
        user = (
            await session.execute(
                select(User).where(User.id == user_id if user_id else User.email == email)
            )
        ).scalar_one_or_none()
        if user is None and user_id:
            raise http_400(f"Сотрудник {user_id} не найден")
        if user is not None:
            email = user.email.lower()
            if not user.is_active:
                raise http_400(
                    f"Учётная запись {email} отключена — выберите другого исполнителя"
                )
        if email in seen:
            raise http_400(f"Исполнитель {email} указан дважды")
        seen.add(email)
        session.add(
            MemoExecutor(
                memo_id=memo.id,
                user_id=user.id if user else None,
                email=email,
                name=user.full_name if user else person.get("name"),
                position=user.position if user else person.get("position"),
            )
        )
    await session.flush()


async def of(session: AsyncSession, memo_id: int) -> list[MemoExecutor]:
    rows = await session.execute(
        select(MemoExecutor).where(MemoExecutor.memo_id == memo_id).order_by(MemoExecutor.id)
    )
    return list(rows.scalars().all())


def _letter(memo: Memo, author: User, files: list[str], *, has_account: bool) -> str:
    lines = [
        "Вам направлен согласованный документ на исполнение.",
        "",
        f"Документ: {memo.title} № {memo.number}",
        f"Автор: {author.full_name}" + (f", {author.position}" if author.position else ""),
        "",
        "Подписанный документ с листом согласования приложен к письму. "
        "Подписывать его не нужно.",
    ]
    if files:
        lines += ["", f"К записке приложены файлы: {', '.join(files)}."]
        if not has_account:
            lines.append(f"Их можно запросить у автора: {author.email}")
    if has_account:
        lines += ["", f"Открыть в системе: {settings.frontend_url.rstrip('/')}/memos/{memo.id}"]
    return "\n".join(lines)


async def letters(session: AsyncSession, memo_id: int) -> list[OutboxItem]:
    """
    Письма исполнителям о согласованном документе; для остальных исходов — ничего.

    Вызывать после `documents.finalize_memo_pdf`: в письмо идёт PDF с листом
    согласования, а не тот, что отправляли на подпись.
    """
    memo = (await session.execute(select(Memo).where(Memo.id == memo_id))).scalar_one()
    people = await of(session, memo_id)
    if memo.status != MemoStatus.approved or not people:
        return []

    author = (
        await session.execute(select(User).where(User.id == memo.author_id))
    ).scalar_one()
    files = list(
        (
            await session.execute(
                select(Attachment.file_name)
                .where(Attachment.memo_id == memo_id)
                .order_by(Attachment.id)
            )
        ).scalars()
    )
    pdf = (f"sluzhebnaya-zapiska-{memo.number}.pdf", storage.read_bytes(memo.pdf_path))

    outbox: list[OutboxItem] = []
    for person in people:
        # Пока записку согласовывали, исполнитель мог уволиться: документ
        # ему не уходит, а автор должен узнать, что передать его некому.
        if await approval.signer_disabled(session, person.user_id, person.email):
            session.add(
                Notification(
                    user_id=memo.author_id,
                    message=(
                        f"Документ «{memo.title}» не отправлен исполнителю "
                        f"{person.name or person.email}: учётная запись отключена"
                    ),
                    link=f"/memos/{memo.id}",
                )
            )
            continue
        user = (
            await session.execute(select(User).where(User.email == person.email))
        ).scalar_one_or_none()
        if user is not None:
            session.add(
                Notification(
                    user_id=user.id,
                    message=f"Документ «{memo.title}» согласован и передан вам на исполнение",
                    link=f"/memos/{memo.id}",
                )
            )
        has_account = user is not None and bool(user.password_hash)
        outbox.append(
            OutboxItem(
                to=person.email,
                subject=f"На исполнение: «{memo.title}» № {memo.number}",
                body=_letter(memo, author, files, has_account=has_account),
                files=(pdf,),
            )
        )

    if outbox:
        session.add(
            AuditLog(
                entity_type="memo",
                entity_id=str(memo.id),
                action="sent_to_executors",
                actor="system",
                payload={"emails": [item.to for item in outbox]},
            )
        )
    await session.flush()
    return outbox
