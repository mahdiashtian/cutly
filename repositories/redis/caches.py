"""Cache repositories: one small class per cached entity."""
from __future__ import annotations

from pydantic import TypeAdapter

from repositories.redis import keys
from repositories.redis.base import NEGATIVE_MARKER, RedisCache
from schemas.channel import ChannelDTO
from schemas.link import LinkDTO
from schemas.settings import BotSettingsDTO
from schemas.user import UserDTO

_CHANNELS = TypeAdapter(list[ChannelDTO])
# "This code does not exist" is kept briefly: long enough to absorb repeated
# lookups, short enough that random codes cannot pile up in memory.
NEGATIVE_TTL_SECONDS = 300


class UserCache(RedisCache):
    async def get(self, user_id: int) -> UserDTO | None:
        return await self._get_model(keys.user(user_id), UserDTO)

    async def set(self, user: UserDTO) -> None:
        await self._set_model(keys.user(user.id), user)

    async def fill_user(self, user_id: int, version: str | None, user: UserDTO | None) -> None:
        if user is not None:
            await self.fill(keys.user(user_id), version, user.model_dump_json())


class LinkCache(RedisCache):
    async def get(self, code: str) -> LinkDTO | None:
        return await self._get_model(keys.link(code), LinkDTO)

    async def set(self, link: LinkDTO) -> None:
        await self._set_model(keys.link(link.code), link)

    async def set_absent(self, code: str) -> None:
        await self._set_model(keys.link(code), None, ttl=NEGATIVE_TTL_SECONDS)

    async def invalidate(self, code: str) -> None:
        await self._replace(keys.link(code), None)

    async def fill_link(self, code: str, version: str | None, link: LinkDTO | None) -> None:
        payload = NEGATIVE_MARKER if link is None else link.model_dump_json()
        await self.fill(keys.link(code), version, payload, ttl=NEGATIVE_TTL_SECONDS if link is None else None)


class ChannelCache(RedisCache):
    async def get(self) -> list[ChannelDTO]:
        return await self._get_list(keys.mandatory_channels(), _CHANNELS)

    async def set(self, channels: list[ChannelDTO]) -> None:
        await self._set_list(keys.mandatory_channels(), channels, _CHANNELS)

    async def fill_channels(self, version: str | None, channels: list[ChannelDTO]) -> None:
        await self.fill(keys.mandatory_channels(), version, _CHANNELS.dump_json(channels))


class SettingsCache(RedisCache):
    async def get(self) -> BotSettingsDTO | None:
        return await self._get_model(keys.settings(), BotSettingsDTO)

    async def set(self, settings: BotSettingsDTO) -> None:
        await self._set_model(keys.settings(), settings)

    async def fill_settings(self, version: str | None, settings: BotSettingsDTO) -> None:
        await self.fill(keys.settings(), version, settings.model_dump_json())
