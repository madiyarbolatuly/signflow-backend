"""Вход сотрудника, сведения о текущем пользователе и смена пароля."""

from fastapi import APIRouter, status
from sqlalchemy import select

from app.api.deps import CurrentUser, SessionDep
from app.core.exceptions import http_400, http_401
from app.core.security import create_access_token, hash_password, verify_password
from app.db.tables import User
from app.schemas import ChangePasswordRequest, LoginRequest, MeOut, TokenResponse

router = APIRouter(tags=["Авторизация"])


@router.post("/login", response_model=TokenResponse)
async def login(data: LoginRequest, session: SessionDep) -> TokenResponse:
    user = (
        await session.execute(
            select(User).where(User.email == data.email.lower())
        )
    ).scalar_one_or_none()

    # Одно и то же сообщение для неизвестной почты и неверного пароля: иначе
    # форма входа превращается в средство проверки, кто работает в компании.
    if user is None or not user.password_hash:
        raise http_401("Неверный адрес почты или пароль")
    if not verify_password(data.password, user.password_hash):
        raise http_401("Неверный адрес почты или пароль")
    if not user.is_active:
        raise http_401("Учётная запись отключена")

    return TokenResponse(
        access_token=create_access_token(
            user_id=user.id, email=user.email, role=user.role
        )
    )


@router.get("/me", response_model=MeOut)
async def me(user: CurrentUser) -> User:
    return user


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(data: ChangePasswordRequest, user: CurrentUser) -> None:
    """
    Смена пароля самим сотрудником — в любой момент. После входа с паролем,
    выданным администратором, интерфейс предлагает её окном, но не требует.
    """
    # 400, а не 401: на 401 клиент выходит из системы, а человек всего лишь
    # ошибся в старом пароле.
    if not user.password_hash or not verify_password(data.current_password, user.password_hash):
        raise http_400("Текущий пароль указан неверно")
    if len(data.new_password.encode("utf-8")) > 72:
        raise http_400("Пароль слишком длинный: не больше 72 байт")
    if data.new_password == data.current_password:
        raise http_400("Новый пароль должен отличаться от текущего")

    user.password_hash = hash_password(data.new_password)
    user.must_change_password = False
