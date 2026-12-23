"""
Рассылка уже выданных паролей из CSV — каждому сотруднику его собственный.

    python -m app.scripts.send_passwords data/passwords-all.csv               # только показать
    … data/passwords-all.csv --contact https://wa.me/7… --sample-to you@…
    … data/passwords-all.csv --contact https://wa.me/7… --only a@… --send
    … data/passwords-all.csv --contact https://wa.me/7… --send

`--contact` — куда писать, если войти не получается; без него отправки нет,
иначе люди отвечали бы на адрес, который никто не читает.

Без `--send` сотрудникам ничего не уходит: рассылку настоящим людям не
отзовёшь. Пароли скрипт не меняет и на экран не выводит.

Письмо получает только тот, у кого пароль из файла до сих пор действует, —
он сверяется с хешем в базе. Кто успел задать свой, тому неверный пароль
прислал бы путаницу. Отправка отмечается в журнале аудита, поэтому повторный
запуск дошлёт только тем, кому не ушло.
"""

import argparse
import asyncio
import csv
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import verify_password
from app.db.enums import UserRole
from app.db.tables import AuditLog, User
from app.services import mail

SUBJECT = "УчетЭДО: ваш логин и пароль"
ACTION = "password_mailed"

READY = "отправить"
#: Пауза между письмами и предел отказов подряд: почтовый сервер блокирует
#: отправителя за поток писем, а при неверном пароле SMTP не уйдёт ни одно.
_PAUSE = 2.0
_MAX_FAILURES = 3


@dataclass
class Entry:
    email: str
    password: str
    status: str = READY
    user: User | None = None


def read_csv(path: Path) -> list[Entry]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, delimiter=";")
        missing = {"Логин (почта)", "Пароль"} - set(reader.fieldnames or [])
        if missing:
            raise SystemExit(f"В файле нет столбцов: {', '.join(sorted(missing))}")
        return [
            Entry(row["Логин (почта)"].strip().lower(), row["Пароль"].strip())
            for row in reader
        ]


async def check(session: AsyncSession, entries: list[Entry]) -> None:
    """Проставляет каждому, отправлять ли письмо, и если нет — почему."""
    users = {u.email.lower(): u for u in (await session.execute(select(User))).scalars()}
    mailed = set(
        (
            await session.execute(
                select(AuditLog.entity_id)
                .where(AuditLog.entity_type == "user")
                .where(AuditLog.action == ACTION)
            )
        ).scalars()
    )
    for entry in entries:
        user = entry.user = users.get(entry.email)
        if user is None:
            entry.status = "нет в базе"
        elif not user.is_active:
            entry.status = "отключён"
        elif not user.password_hash or not verify_password(entry.password, user.password_hash):
            entry.status = "пароль уже другой"
        elif user.id in mailed:
            entry.status = "уже отправлено"
        else:
            entry.status = READY


def letter(full_name: str, email: str, password: str, contact: str) -> str:
    return (
        f"Здравствуйте, {full_name}!\n\n"
        f"Вам открыт доступ в УчетЭДО — систему согласования служебных записок.\n\n"
        f"Сайт: {settings.frontend_url.rstrip('/')}/login\n"
        f"Логин: {email}\n"
        f"Пароль: {password}\n\n"
        f"После входа задайте свой пароль: кнопка с ключом вверху страницы. "
        f"Затем удалите это письмо и никому его не пересылайте.\n\n"
        f"Если войти не получается, напишите в WhatsApp: {contact}"
    )


async def send(
    session: AsyncSession, entries: list[Entry], *, contact: str, pause: float = _PAUSE
) -> list[str]:
    """Отправляет письма готовым к отправке; возвращает адреса, куда не ушло."""
    ready = [e for e in entries if e.status == READY]
    failed: list[str] = []
    in_a_row = 0
    for i, entry in enumerate(ready):
        if in_a_row >= _MAX_FAILURES:
            failed += [e.email for e in ready[i:]]
            break
        if i:
            await asyncio.sleep(pause)
        if not await mail.send_one(
            entry.email,
            SUBJECT,
            letter(entry.user.full_name, entry.email, entry.password, contact),
        ):
            failed.append(entry.email)
            in_a_row += 1
            continue
        in_a_row = 0
        entry.status = "отправлено"
        session.add(
            AuditLog(entity_type="user", entity_id=entry.user.id, action=ACTION, actor="system")
        )
        # После каждого письма, а не в конце: оборванная рассылка не должна
        # при повторе прислать людям второе письмо.
        await session.commit()
    return failed


def require_mail() -> None:
    """В тестовом режиме `send_one` отвечает успехом — отметка была бы ложной."""
    if settings.mail_dry_run or not settings.smtp_server:
        raise SystemExit(f"{mail.describe_mode()}\nПисьма не уйдут — проверьте .env")
    if any(host in settings.frontend_url for host in ("localhost", "127.0.0.1")):
        raise SystemExit(f"FRONTEND_URL={settings.frontend_url} — сотрудники сайт не откроют")


async def main(args: argparse.Namespace) -> None:
    from app.db.session import async_session

    entries = read_csv(args.csv)
    print(mail.describe_mode())
    print(f"Адрес сайта в письме: {settings.frontend_url.rstrip('/')}/login\n")

    if args.sample_to:
        require_mail()
        body = letter("Иван Иванов (образец)", "ivanov@example.com", "ПРИМЕР", args.contact)
        if not await mail.send_one(args.sample_to, SUBJECT, body):
            raise SystemExit("Образец не отправлен — причина выше")
        print(f"Образец без настоящего пароля отправлен на {args.sample_to}")
        return

    if args.only:
        only = {address.strip().lower() for address in args.only}
        unknown = only - {e.email for e in entries}
        if unknown:
            raise SystemExit(f"Нет в файле: {', '.join(sorted(unknown))}")
        entries = [e for e in entries if e.email in only]

    async with async_session() as session:
        await check(session, entries)
        for entry in sorted(entries, key=lambda e: (e.status, e.email)):
            admin = entry.user is not None and entry.user.role == UserRole.admin
            print(f"  {entry.status:<18} {entry.email}{'  (администратор)' if admin else ''}")
        ready = sum(e.status == READY for e in entries)
        print(f"\nК отправке: {ready} из {len(entries)}")

        if not args.send:
            print("Письма не отправлены: это только список. Отправить — добавьте --send")
            return
        require_mail()
        failed = await send(session, entries, contact=args.contact)
        print(f"Отправлено: {ready - len(failed)}")
        if failed:
            print("Не отправлено (повторный запуск дошлёт только им):")
            print("\n".join(f"  {address}" for address in failed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Рассылка выданных паролей")
    parser.add_argument("csv", type=Path, help="файл со столбцами «Логин (почта)» и «Пароль»")
    parser.add_argument("--only", action="append", metavar="ПОЧТА", help="только этому сотруднику; можно повторять")
    parser.add_argument("--contact", metavar="ССЫЛКА", help="WhatsApp для тех, кто не смог войти")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sample-to", metavar="ПОЧТА", help="образец письма без настоящего пароля")
    mode.add_argument("--send", action="store_true", help="действительно отправить")
    options = parser.parse_args()
    if (options.send or options.sample_to) and not options.contact:
        parser.error("укажите --contact: куда писать, если войти не получается")
    asyncio.run(main(options))
