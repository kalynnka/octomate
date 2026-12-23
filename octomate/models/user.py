"""The users and channel profiles tables."""

from __future__ import annotations

from arcanus.base import TransmuterProxiedMixin
from pydantic import UUID7, SecretStr
from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from uuid_utils.compat import uuid7

from octomate.models.base import Base, SecretString
from octomate.types.json import JsonObject


class User(Base, TransmuterProxiedMixin):
    """A registered human; one row per account."""

    __tablename__ = "users"
    id: Mapped[UUID7] = mapped_column(Uuid, primary_key=True, default=uuid7)
    username: Mapped[str] = mapped_column(
        String,
        nullable=False,
        unique=True,
        comment="Stable username naming this human.",
    )
    name: Mapped[str] = mapped_column(
        String,
        nullable=False,
        default="",
        comment="Canonical display name the agent uses for this human.",
    )
    nickname: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        comment="A shorter, casual name for this human.",
    )
    preferences: Mapped[JsonObject] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
        server_default="{}",
        deferred=True,
        comment="Private backup of the account's client preferences.",
    )
    password_hash: Mapped[SecretStr | None] = mapped_column(
        SecretString,
        nullable=True,
        comment="Argon2id password hash; NULL until local sign-in is enrolled.",
    )
    profiles: Mapped[list[UserProfile]] = relationship(
        "UserProfile",
        back_populates="user",
        lazy="selectin",
    )


class LocalOwner(Base, TransmuterProxiedMixin):
    """The single account bound to this installation for local authentication."""

    __tablename__ = "local_owner"
    __table_args__ = (CheckConstraint("id = 1", name="ck_local_owner_singleton"),)

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False, comment="The only owner slot."
    )
    user_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        comment="Account provisioned by local setup.",
    )


class UserProfile(Base, TransmuterProxiedMixin):
    """One platform identity on a channel, owned by a user or left a visitor."""

    __tablename__ = "user_profiles"
    __table_args__ = (
        UniqueConstraint(
            "channel_tentacle_id",
            "channel_user_id",
            name="uq_user_profiles_channel_identity",
        ),
    )

    id: Mapped[UUID7] = mapped_column(Uuid, primary_key=True, default=uuid7)
    channel_tentacle_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        comment=(
            "The channel this identity lives on; with channel_user_id it is the "
            "profile's identity — one row per (channel, platform user) ever seen."
        ),
    )
    user_id: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="The owning User; NULL for a visitor profile.",
    )
    channel_user_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        comment="Platform user id (Slack Uxxx, Lark open_id, QQ number).",
    )

    name: Mapped[str] = mapped_column(String, nullable=False, default="")
    nickname: Mapped[str | None] = mapped_column(String, nullable=True)
    gender: Mapped[str | None] = mapped_column(String, nullable=True)
    age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)

    user: Mapped[User | None] = relationship(
        "User",
        back_populates="profiles",
        lazy="selectin",
    )
