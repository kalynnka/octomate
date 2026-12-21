from arcanus import Relation
from pydantic import UUID7, SecretStr

from octomate.config import AuthConfig
from octomate.database import async_session
from octomate.managers.auth import AuthManager
from octomate.managers.user import UserManager
from octomate.schemas.auth import RuntimeApiKey, UserApiKey
from octomate.schemas.user import User, UserProfile
from octomate.types.auth import ApiKeyScope

GATEWAY_OWNER = User(username="gateway-owner")


def an_owned_profile(
    channel_tentacle_id: str = "im",
    channel_user_id: str = "alice",
    *,
    user: User | None = None,
) -> UserProfile:
    """An owned in-memory identity; pass a persisted user for database-backed tests."""
    owner = user if user is not None else GATEWAY_OWNER
    return UserProfile(
        channel_tentacle_id=channel_tentacle_id,
        channel_user_id=channel_user_id,
        user_id=owner.id,
        user=Relation(owner),
        name=owner.name,
    )


async def a_user(
    username: str = "lu",
    *,
    name: str | None = None,
    nickname: str | None = None,
    profiles: dict[str, str] | None = None,
) -> User:
    user = User(
        username=username,
        name=name or username,
        nickname=nickname,
    )
    async with async_session() as session:
        session.add(user)
        await session.flush()
        for channel, account in (profiles or {}).items():
            session.add(
                UserProfile(
                    channel_tentacle_id=channel,
                    channel_user_id=account,
                    user_id=user.id,
                )
            )
        await session.commit()
    return user


async def a_linked_profile(
    users: UserManager, channel: str, account: str, owner_id: UUID7
) -> UserProfile:
    """Link an existing test account through the registry's verified path."""
    owner = await users.get(owner_id)
    assert owner is not None
    return await users.link_verified_profile(channel, account, owner)


def auth_config() -> AuthConfig:
    return AuthConfig(
        access_token_salt=SecretStr("access-token-test-salt"),
        refresh_token_salt=SecretStr("refresh-token-test-salt"),
        api_key_salt=SecretStr("api-key-test-salt"),
        cookie_secure=False,
    )


async def a_api_key(
    user: User, token: str, *, scopes: list[ApiKeyScope] | None = None
) -> UserApiKey:
    key = UserApiKey(
        user_id=user.id,
        name="Test client",
        key_prefix=token[:12],
        key_hash=AuthManager.hash_token(SecretStr(token), auth_config().api_key_salt),
        scopes=scopes if scopes is not None else ["hooks", "mcp"],
    )
    async with async_session() as session:
        session.add(key)
        await session.commit()
    return key


async def runtime_api_keys(user_id: UUID7) -> list[RuntimeApiKey]:
    async with async_session() as session:
        return list(
            await session.list(
                RuntimeApiKey,
                expressions=[RuntimeApiKey["user_id"] == user_id],
                limit=None,
            )
        )
