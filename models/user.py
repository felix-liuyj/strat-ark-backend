"""User ORM model."""

import bcrypt
from sqlalchemy import Boolean, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from libs.ctrl.db.sqlalchemy import Base, TimestampMixin
from models.account import PlanEnum, UserTypeEnum

__all__ = ("User",)


class User(Base, TimestampMixin):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    user_type: Mapped[UserTypeEnum] = mapped_column(String(20), nullable=False, default=UserTypeEnum.CLIENT)
    plan: Mapped[PlanEnum] = mapped_column(String(20), nullable=False, default=PlanEnum.FREE)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    avatar_url: Mapped[str | None] = mapped_column(String(1024), nullable=True, default=None)
    # Stripe 客户 ID（首次发起订阅时创建并回填；未接 Stripe 时为空）。
    stripe_customer_id: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None, index=True)

    def set_password(self, password: str) -> None:
        if len(password.encode("utf-8")) > 72:
            from libs.handler.exceptions import AppServiceException

            raise AppServiceException("密码过长，请将密码控制在 72 字节以内")
        self.hashed_password = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")

    def verify_password(self, password: str) -> bool:
        if len(password.encode("utf-8")) > 72:
            return False
        return bcrypt.checkpw(
            password.encode("utf-8"),
            self.hashed_password.encode("utf-8"),
        )
