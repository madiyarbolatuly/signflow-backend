"""Схемы запросов и ответов."""

from datetime import datetime, timezone
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field

from app.db.enums import GroupPolicy


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


#: Момент времени в ответе API — всегда с поясом. SQLite при чтении пояс
#: теряет, и значение уходило клиенту «голым»; браузер принимал его за
#: местное время и сдвигал дату. PostgreSQL пояс хранит, там это не
#: проявлялось — то есть разработка и эксплуатация показывали разное.
Moment = Annotated[datetime, AfterValidator(_as_utc)]


# ─── авторизация ─────────────────────────────────────────────────────────────
class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    email: EmailStr
    full_name: str
    position: str | None = None
    department_id: int | None = None
    role: str


class WaitingMemo(BaseModel):
    """Записка на согласовании, в маршруте которой ждут решения сотрудника."""

    id: int
    number: str | None = None
    title: str


class StaffOut(UserOut):
    """Сотрудник глазами администратора. В общий справочник (`UserOut`) эти
    признаки не входят: авторам маршрутов они ни к чему."""

    is_active: bool
    #: Есть ли пароль: без него человек только подписывает по ссылке.
    has_password: bool
    waiting: list[WaitingMemo]


class IssuedPassword(BaseModel):
    """Новый пароль — показывается администратору один раз: в базе остаётся
    только хеш."""

    password: str


class MeOut(UserOut):
    """`/auth/me`: в справочнике сотрудников признака смены пароля нет — он
    касается только самого человека."""

    must_change_password: bool


class ChangePasswordRequest(BaseModel):
    current_password: str
    #: Не длиннее 72 байт: bcrypt остальное отбрасывает, и длинный пароль
    #: совпадал бы с любым, у которого то же начало.
    new_password: str = Field(min_length=8, max_length=72)


# ─── служебные записки ───────────────────────────────────────────────────────
class MemoCreate(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    template_id: int | None = None
    body: dict = Field(default_factory=dict)
    #: «Кому» построчно. Пусто — берётся адресат компании или шаблона.
    addressee: str | None = Field(default=None, max_length=500)
    #: Компания, на чьём бланке документ.
    company_id: int | None = None


class MemoUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=500)
    body: dict | None = None
    addressee: str | None = Field(default=None, max_length=500)
    company_id: int | None = None


class RenderRequest(BaseModel):
    """Записка, которую ещё не сохранили, — для предпросмотра."""

    template_id: int | None = None
    body: dict = Field(default_factory=dict)
    addressee: str | None = Field(default=None, max_length=500)
    company_id: int | None = None


# ─── компании ────────────────────────────────────────────────────────────────
class CompanyOut(BaseModel):
    id: int
    code: str
    name: str
    short_name: str
    bin: str | None = None
    director_position: str | None = None
    director_name: str | None = None
    addressee: list[str] = Field(default_factory=list)
    #: Компания из отдела сотрудника — выбрана в редакторе по умолчанию.
    is_default: bool = False
    has_logo: bool = False


class SignerSpec(BaseModel):
    #: Для сотрудника достаточно `user_id` — почта и должность берутся из
    #: справочника. Для внешнего согласующего обязателен `email`.
    user_id: str | None = None
    email: EmailStr | None = None
    name: str | None = None
    position: str | None = None


class LevelSpec(BaseModel):
    policy: str = GroupPolicy.all_of
    signers: list[SignerSpec] = Field(min_length=1)


class SubmitRequest(BaseModel):
    route: list[LevelSpec] = Field(min_length=1)
    #: Кому отправить документ после согласования: не подписывают.
    executors: list[SignerSpec] = Field(default_factory=list, max_length=20)


class DecisionRequest(BaseModel):
    approve: bool
    #: Обязателен при отклонении — проверяется в машине состояний, где
    #: доступен контекст шага.
    comment: str | None = None


class PublicDecisionRequest(DecisionRequest):
    #: Подписант по ссылке может не быть в справочнике, тогда ФИО вводится
    #: на странице подписания и попадает в лист согласования.
    signer_name: str | None = None


class StepOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    signer_email: EmailStr
    signer_name: str | None = None
    signer_position: str | None = None
    status: str
    comment: str | None = None
    decided_at: Moment | None = None


class GroupOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    order_no: int
    policy: str
    status: str
    steps: list[StepOut]


class RouteOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    status: str
    current_group_no: int | None = None
    groups: list[GroupOut]


class MemoOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    number: str | None = None
    title: str
    status: str
    author_id: str
    body: dict
    created_at: Moment
    submitted_at: Moment | None = None
    completed_at: Moment | None = None



class MemoRegistryOut(MemoOut):
    """Строка общего реестра записок для администратора: к записке — кто её
    автор, на чьём бланке и по какому шаблону, чтобы реестр можно было
    искать и фильтровать без запроса на каждую строку."""

    author_name: str
    author_department: str | None = None
    company: str | None = None
    template_title: str | None = None


class DecidedMemoOut(MemoOut):
    """Записка, по которой сотрудник уже принял решение: чья она и что он
    решил. Статус самой записки может быть другим — после его согласия её
    ещё рассматривают остальные."""

    author_name: str
    decision: str
    decided_at: Moment


class AssignedMemoOut(MemoOut):
    """Согласованная записка, которую передали сотруднику на исполнение."""

    author_name: str


class ExecutorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    email: EmailStr
    name: str | None = None
    position: str | None = None


class BodyField(BaseModel):
    """Поле записки вместе с подписью из схемы шаблона."""

    name: str
    label: str
    #: Тип из схемы шаблона; у записки без шаблона его нет.
    type: str | None = None
    value: object = None
    #: Значение в привычном человеку виде: дата `01.12.2026`, число с
    #: разрядами. Формируется на сервере, тем же кодом, что и PDF.
    display: str = ""


class DocumentSender(BaseModel):
    value: str
    caption: str


class DocumentHeaderField(BaseModel):
    label: str
    display: str


class DocumentStamp(BaseModel):
    """Штамп электронной подписи автора — есть у отправленного документа."""

    name: str
    at: str
    zone: str


class DocumentLetterhead(BaseModel):
    """Фирменная шапка компании: английский и русский столбцы, логотип."""

    company_id: int | None = None
    en: list[str] = Field(default_factory=list)
    ru: list[str] = Field(default_factory=list)
    has_logo: bool = False
    #: «serif» — Times New Roman, «narrow» — Arial Narrow, как в бланке.
    font: str = "serif"


class DocumentChecklistRow(BaseModel):
    """Строка обходного листа; отметка и подпись — из решения в маршруте."""

    department: str
    person: str
    items: list[str]
    status: str | None = None
    mark: str = ""
    signed_at: str = ""


class DocumentOut(BaseModel):
    """
    Документ в виде бумажного бланка — то же, что печатается в PDF.

    Собирается на сервере (`formatting.compose_document`), экран только
    раскладывает готовое: разойтись с PDF ему нечем.
    """

    kind: str
    letterhead: DocumentLetterhead | None = None
    addressee: list[str]
    sender: list[DocumentSender]
    header_fields: list[DocumentHeaderField]
    doc_title: str
    paragraphs: list[str]
    #: Только у обходного листа (`kind == "checklist"`).
    checklist: list[DocumentChecklistRow] = Field(default_factory=list)
    date: str
    signer: str
    stamp: DocumentStamp | None = None


class PreviewField(BodyField):
    #: Обязательное поле ещё не заполнено.
    missing: bool = False
    #: Значение не того формата (IBAN, сумма) — текст ошибки.
    error: str | None = None


class RenderOut(BaseModel):
    fields: list[PreviewField]
    #: None — у шаблона нет связного текста, документ печатается таблицей.
    document: DocumentOut | None = None


class MemoDetailOut(MemoOut):
    route: RouteOut | None = None
    executors: list[ExecutorOut] = Field(default_factory=list)
    #: Нужны листу предпросмотра: в документе стоит подпись автора, а не
    #: его идентификатор.
    author_name: str | None = None
    author_position: str | None = None
    addressee: str | None = None
    company_id: int | None = None
    fields: list[BodyField] = Field(default_factory=list)
    document: DocumentOut | None = None


class AttachmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    file_name: str
    size: int
    file_hash: str | None = None


class PublicAttachmentOut(BaseModel):
    """Вложение в том виде, в каком его видит подписант по ссылке."""

    id: int
    file_name: str
    size: int


class PublicMemoOut(BaseModel):
    """
    Что видит подписант по ссылке.

    Сознательно урезано: ни идентификаторов, ни маршрута целиком, ни других
    записок — держатель ссылки получает доступ к одному документу и только
    к тому, что нужно для решения.
    """

    number: str | None = None
    title: str
    body: dict
    author_name: str
    author_position: str | None = None
    created_at: Moment
    submitted_at: Moment | None = None
    signer_name: str | None = None
    signer_position: str | None = None
    expires_at: Moment | None = None
    attachments: list[PublicAttachmentOut] = Field(default_factory=list)
    fields: list[BodyField] = Field(default_factory=list)
    document: DocumentOut | None = None


# ─── уведомления ─────────────────────────────────────────────────────────────
class NotificationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    message: str
    link: str | None = None
    status: str
    created_at: Moment


class NotificationListOut(BaseModel):
    unread: int
    items: list[NotificationOut]


# ─── администрирование ───────────────────────────────────────────────────────
class DepartmentIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    head_user_id: str | None = None


class DepartmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    head_user_id: str | None = None


class UserIn(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=1, max_length=255)
    position: str | None = None
    department_id: int | None = None
    role: str = "author"
    password: str | None = Field(default=None, min_length=8)


class TemplateIn(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=255)
    body_schema: dict = Field(default_factory=dict)
    default_route: list | None = None
    text_template: str | None = None


class TemplateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    code: str
    title: str
    body_schema: dict
    default_route: list | None = None
    text_template: str | None = None
    is_active: bool
