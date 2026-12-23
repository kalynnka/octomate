from __future__ import annotations

import asyncio

import pytest
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.database import async_session
from octomate.managers.user import ProfileAlreadyLinked, UserManager
from octomate.schemas.user import HabitatPreferences, User, UserPreferences, UserProfile
from tests.support.users import a_user

preferences_adapter = TypeAdapter(UserPreferences)


@pytest.fixture(autouse=True)
async def _db(in_memory_engine: AsyncEngine) -> None:
    return


async def find_profile(channel: str, channel_user_id: str) -> UserProfile | None:
    async with async_session() as session:
        return await session.one_or_none(
            UserProfile,
            expressions=[
                UserProfile["channel_tentacle_id"] == channel,
                UserProfile["channel_user_id"] == channel_user_id,
            ],
        )


async def test_preference_merges_the_full_document_without_mutating_inputs() -> None:
    manager = UserManager()
    owner = await a_user()
    defaults = {
        "agents": {
            "codex": {
                "provider": "work",
                "habitat": {"name": "tools", "mode": "workspace", "extra": 1},
            },
            "claude": {"provider": "team"},
        },
        "display": {"theme": "dark", "size": 12},
    }
    saved = {"agents": {"codex": {"provider": "personal"}}, "display": {"size": 14}}
    overrides = {
        "agents": {"codex": {"habitat": {"name": "native", "mode": "native"}}},
        "display": {"theme": "light"},
    }
    manager.defaults = preferences_adapter.validate_python(defaults)
    await manager.update_preferences(
        owner.id, preferences_adapter.validate_python(saved)
    )
    stored = await manager.saved_preferences(owner.id)
    requested = preferences_adapter.validate_python(overrides)
    effective = manager.preference(stored, requested)
    assert effective == {
        "agents": {
            "codex": {
                "provider": "personal",
                "habitat": HabitatPreferences(name="native", mode="native"),
            },
            "claude": {"provider": "team"},
        },
        "display": {"theme": "light", "size": 14},
    }
    effective["agents"]["claude"]["provider"] = "edited"
    assert preferences_adapter.dump_python(manager.defaults) == defaults
    assert preferences_adapter.dump_python(stored) == saved
    assert preferences_adapter.dump_python(requested) == overrides
    assert await manager.saved_preferences(owner.id) == stored


async def test_first_sighting_creates_an_ownerless_visitor() -> None:
    manager = UserManager()

    profile = await manager.ensure_profile(
        "slack", UserProfile(channel_user_id="U1", name="Lu")
    )

    assert profile.channel_tentacle_id == "slack"
    assert profile.channel_user_id == "U1"
    assert profile.name == "Lu"
    assert profile.user_id is None
    assert profile.user.peek() is None
    assert await manager.owner(profile) is None
    async with async_session() as session:
        assert list(await session.list(User, limit=None)) == []


@pytest.mark.parametrize("linked", [False, True])
async def test_ensure_profile_ignores_claimed_ownership(linked: bool) -> None:
    owner = await a_user("alice", profiles={"slack": "U1"} if linked else {})
    other = await a_user("bob")
    manager = UserManager()
    claimed = UserProfile(
        channel_tentacle_id="slack",
        channel_user_id="U1",
        user_id=other.id,
        name="Updated",
    )
    stored = await manager.ensure_profile("slack", claimed)
    assert stored.user_id == (owner.id if linked else None)
    assert stored.name == "Updated"
    persisted = await manager.profile("slack", "U1")
    assert persisted is not None
    assert persisted.user_id == stored.user_id


async def test_observing_a_stale_profile_cannot_restore_an_unlinked_account() -> None:
    user = await a_user(profiles={"im": "alice"})
    manager = UserManager()
    stale = await manager.profile("im", "alice")
    assert stale is not None
    await manager.unlink_profile(user, stale.id)
    assert (await manager.ensure_profile("im", stale)).user_id is None


async def test_ensure_profile_serializes_concurrent_first_sightings() -> None:
    manager = UserManager()

    profiles = await asyncio.gather(
        *(
            manager.ensure_profile(
                "slack", UserProfile(channel_user_id="U1", name="Lu")
            )
            for _ in range(3)
        )
    )

    assert len({profile.id for profile in profiles}) == 1
    assert {profile.user_id for profile in profiles} == {None}


@pytest.mark.parametrize(("channel_id", "user_id"), [("slack", "U2"), ("lark", "U1")])
async def test_ensure_locks_only_the_matching_profile(
    channel_id: str, user_id: str
) -> None:
    manager = UserManager()

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        async with manager.lock(("slack", "U1")):
            duplicate = tasks.create_task(
                manager.ensure_profile("slack", UserProfile(channel_user_id="U1"))
            )
            await asyncio.sleep(0)
            other = await manager.ensure_profile(
                channel_id, UserProfile(channel_user_id=user_id)
            )
            assert not duplicate.done()
        assert (await duplicate).id != other.id


async def test_profile_tracks_the_latest_channel_snapshot() -> None:
    manager = UserManager()
    first = await manager.ensure_profile(
        "lark", UserProfile(channel_user_id="ou_1", name="Original")
    )
    changed = await manager.ensure_profile(
        "lark", UserProfile(channel_user_id="ou_1", name="Changed")
    )
    blanked = await manager.ensure_profile(
        "lark", UserProfile(channel_user_id="ou_1", name="")
    )

    assert changed.id == first.id == blanked.id
    assert blanked.name == ""
    assert blanked.user_id is None


async def test_profile_finds_an_observed_identity_and_misses_an_unknown_one() -> None:
    manager = UserManager()
    observed = await manager.ensure_profile(
        "lark", UserProfile(channel_user_id="ou_1", name="Original")
    )

    found = await manager.profile("lark", "ou_1")
    assert found is not None
    assert found.id == observed.id
    assert await manager.profile("lark", "ou_2") is None
    assert await manager.profile("slack", "ou_1") is None


async def test_owner_loads_a_registered_user_with_a_fresh_manager() -> None:
    await a_user("luhui", profiles={"slack": "U1"})
    profile = await find_profile("slack", "U1")
    assert profile is not None

    owner = await UserManager().owner(profile)

    assert owner is not None
    assert owner.username == "luhui"


async def test_owner_reloads_updates_from_the_database() -> None:
    user = await a_user("luhui", name="Original", profiles={"slack": "U1"})
    async with async_session() as session:
        profile = await session.one_or_none(
            UserProfile, expressions=[UserProfile["user_id"] == user.id]
        )
        assert profile is not None
        related = await profile.user
        assert related is not None
        assert related.name == "Original"
    manager = UserManager()
    first = await manager.owner(profile)
    assert first is not None
    assert first.name == "Original"

    async with async_session() as session:
        stored = await session.get(User, user.id)
        assert stored is not None
        stored.name = "Updated"
        await session.commit()

    fresh = await manager.owner(profile)
    assert fresh is not None
    assert fresh.name == "Updated"


async def test_native_profile_reloads_updates_and_deletion_from_the_database() -> None:
    user = await a_user("original", name="Original")
    manager = UserManager()
    first = await manager.native_profile("claude", "original")
    assert first is not None
    assert first.user.value is not None
    assert first.user.value.id == user.id

    async with async_session() as session:
        stored = await session.get(User, user.id)
        assert stored is not None
        stored.name = "Updated"
        await session.commit()

    fresh = await manager.native_profile("claude", "original")
    assert fresh is not None
    assert fresh.user_id == user.id
    assert fresh.name == "Updated"
    assert fresh.user.value is not None
    assert fresh.user.value.name == "Updated"

    async with async_session() as session:
        stored = await session.get(User, user.id)
        assert stored is not None
        await session.delete(stored)
        await session.commit()
    assert await manager.native_profile("claude", "original") is None


async def test_linked_profiles_follow_a_registered_human(
    in_memory_engine: None,
) -> None:
    """The reverse of `owner`: not whose account this is, but where else they are."""
    await a_user("luhui", name="Kalynnka", profiles={"slack": "U1", "lark": "ou_1"})
    manager = UserManager()
    here = await manager.ensure_profile("slack", UserProfile(channel_user_id="U1"))

    linked = await manager.linked_profiles(here)

    assert [(p.channel_tentacle_id, p.channel_user_id) for p in linked] == [
        ("lark", "ou_1")
    ]

    async with async_session() as session:
        other = await session.get(UserProfile, linked[0].id)
        assert other is not None
        other.user_id = None
        await session.commit()
    assert await manager.linked_profiles(here) == []


async def test_linked_profiles_are_empty_for_a_visitor(
    in_memory_engine: None,
) -> None:
    # An unregistered account is one account: nothing links it anywhere, so a
    # cross-channel move can never follow a stranger.
    manager = UserManager()
    visitor = await manager.ensure_profile("slack", UserProfile(channel_user_id="U9"))

    assert await manager.linked_profiles(visitor) == []


async def test_native_identity_requires_explicit_linking() -> None:
    user = await a_user("lu")
    manager = UserManager()
    anchor = await manager.native_profile("claude", user.username)
    assert anchor is not None
    assert await manager.profile("claude", user.username) is None

    visitor = await manager.ensure_profile("claude", anchor)
    assert visitor.user_id is None
    linked = await manager.link_verified_profile("claude", user.username, user)
    assert linked.id == visitor.id
    assert linked.user_id == user.id
    assert linked.user.value is not None
    assert (await manager.ensure_profile("claude", anchor)).user_id == user.id


async def test_verified_link_creates_a_profile_once() -> None:
    user = await a_user("lu")
    manager = UserManager()
    first = await manager.link_verified_profile("trunkline", str(user.id), user)
    second = await manager.link_verified_profile("trunkline", str(user.id), user)
    assert first.id == second.id
    assert first.user_id == second.user_id == user.id
    assert first.name == user.name
    assert first.user.value is not None
    assert first.user.value.id == user.id


async def test_verified_link_cannot_replace_a_different_owner() -> None:
    owner = await a_user("alice", profiles={"claude": "bob"})
    other = await a_user("bob")
    manager = UserManager()
    with pytest.raises(ProfileAlreadyLinked):
        await manager.link_verified_profile("claude", other.username, other)
    stored = await manager.profile("claude", "bob")
    assert stored is not None
    assert stored.user_id == owner.id
