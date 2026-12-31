from typing import Optional

from fastapi_users.db import SQLAlchemyBaseUserTableUUID
from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class User(SQLAlchemyBaseUserTableUUID, Base):
    __tablename__ = "users"

    first_name: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    last_name: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    phone: Mapped[Optional[str]] = mapped_column(String(20), unique=True, nullable=True)
    employee_number: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    github_access_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    shortcut_api_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    @property
    def github_connected(self) -> bool:
        return self.github_access_token is not None

    @property
    def shortcut_connected(self) -> bool:
        return self.shortcut_api_token is not None
