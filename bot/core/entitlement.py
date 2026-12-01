import os
import time
import asyncio
from typing import Optional, Dict, Tuple
import discord
from discord.ext import commands

DEFAULT_SUPPORT_GUILD_ID = 1039860460389941338
DEFAULT_PATREON_ROLE_ID = 0


def _env_int(name: str, default: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip()
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError:
        return default


class EntitlementManager:
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.support_guild_id = _env_int("SUPPORT_GUILD_ID", DEFAULT_SUPPORT_GUILD_ID)
        self.patreon_role_id = _env_int("PATREON_ROLE_ID", DEFAULT_PATREON_ROLE_ID)
        self._cache: Dict[int, Tuple[float, bool]] = {}
        self._lock = asyncio.Lock()
        self._in_flight: Dict[int, asyncio.Future] = {}
        self._recon_task: Optional[asyncio.Task] = None
        try:
            loop = asyncio.get_running_loop()
            self._recon_task = loop.create_task(self._reconciliation_loop())
        except RuntimeError:
            pass

    def start_reconciliation(self):
        if self._recon_task is None or self._recon_task.done():
            loop = asyncio.get_running_loop()
            self._recon_task = loop.create_task(self._reconciliation_loop())

    def invalidate_user(self, user_id: int):
        self._cache.pop(user_id, None)

    async def handle_patron_revocation(self, user_id: int):
        self.invalidate_user(user_id)
        if not hasattr(self.bot, "players"):
            return
        for guild_id, player in list(self.bot.players.items()):
            try:
                if not player.auto_disconnect and getattr(player, "mode_247_enabled_by", None) == user_id:
                    player.auto_disconnect = True
                    player.mode_247_enabled_by = None
                    if hasattr(self.bot, "voice_reaper") and player.voice_client and player.voice_client.channel:
                        if self.bot.voice_reaper.is_channel_empty(player.voice_client.channel):
                            guild = self.bot.get_guild(guild_id)
                            if guild:
                                def _make_reap_dc(p, gid):
                                    async def _dc(g):
                                        try:
                                            if hasattr(p, "disconnect_voice"):
                                                await p.disconnect_voice()
                                            elif p.voice_client:
                                                p.stop_current()
                                                await p.voice_client.disconnect(force=True)
                                        except Exception:
                                            pass
                                        p.destroy()
                                        if hasattr(self.bot, "players") and self.bot.players.get(gid) is p:
                                            self.bot.players.pop(gid, None)
                                    return _dc
                                self.bot.voice_reaper.schedule_reap(guild, _make_reap_dc(player, guild_id))
                    asyncio.create_task(player.update_panel_inplace())

                if player.current_eq != "flat" and getattr(player, "eq_enabled_by", None) == user_id:
                    player.eq_enabled_by = None
                    asyncio.create_task(player.set_eq("flat"))
            except Exception:
                pass

    async def handle_member_update(self, before: discord.Member, after: discord.Member):
        if after.guild.id != self.support_guild_id:
            return
        had_role = any(r.id == self.patreon_role_id for r in before.roles)
        has_role = any(r.id == self.patreon_role_id for r in after.roles)
        if had_role and not has_role:
            await self.handle_patron_revocation(after.id)
        elif not had_role and has_role:
            self._cache[after.id] = (time.monotonic(), True)

    async def handle_member_remove(self, member: discord.Member):
        if member.guild.id != self.support_guild_id:
            return
        had_role = any(r.id == self.patreon_role_id for r in member.roles)
        if had_role:
            await self.handle_patron_revocation(member.id)
        else:
            self.invalidate_user(member.id)

    async def _reconciliation_loop(self):
        while not self.bot.is_closed():
            try:
                await asyncio.sleep(60.0)
                if not hasattr(self.bot, "players"):
                    continue
                for guild_id, player in list(self.bot.players.items()):
                    target_247 = getattr(player, "mode_247_enabled_by", None)
                    if not player.auto_disconnect and target_247:
                        is_valid = await self._check_patron_status(target_247)
                        if is_valid is False:
                            await self.handle_patron_revocation(target_247)

                    target_eq = getattr(player, "eq_enabled_by", None)
                    if player.current_eq != "flat" and target_eq:
                        is_valid = await self._check_patron_status(target_eq)
                        if is_valid is False:
                            await self.handle_patron_revocation(target_eq)
            except asyncio.CancelledError:
                break
            except Exception:
                pass

    async def _check_patron_status(self, user_id: int) -> Optional[bool]:
        if not self.support_guild_id or not self.patreon_role_id:
            return False

        now = time.monotonic()
        cached_entry = self._cache.get(user_id)
        if cached_entry is not None:
            cached_time, is_eligible = cached_entry
            ttl = 300.0 if is_eligible else 60.0
            if now - cached_time < ttl:
                return is_eligible

        is_owner = False
        async with self._lock:
            if user_id in self._in_flight:
                fut = self._in_flight[user_id]
            else:
                fut = asyncio.get_running_loop().create_future()
                self._in_flight[user_id] = fut
                is_owner = True

        if not is_owner:
            return await asyncio.shield(fut)

        result: Optional[bool] = None
        try:
            guild = self.bot.get_guild(self.support_guild_id)
            if not guild:
                try:
                    guild = await self.bot.fetch_guild(self.support_guild_id)
                except discord.NotFound:
                    self._cache[user_id] = (now, False)
                    result = False
                    if not fut.done():
                        fut.set_result(False)
                    return False
                except Exception:
                    fallback = cached_entry[1] if cached_entry is not None else None
                    if not fut.done():
                        fut.set_result(fallback)
                    return fallback

            member = guild.get_member(user_id)
            if not member:
                try:
                    member = await guild.fetch_member(user_id)
                except discord.NotFound:
                    self._cache[user_id] = (now, False)
                    result = False
                    if not fut.done():
                        fut.set_result(False)
                    return False
                except Exception:
                    fallback = cached_entry[1] if cached_entry is not None else None
                    if not fut.done():
                        fut.set_result(fallback)
                    return fallback

            is_eligible = any(r.id == self.patreon_role_id for r in member.roles)
            self._cache[user_id] = (now, is_eligible)
            if len(self._cache) > 10000:
                self._cache.pop(next(iter(self._cache)), None)

            result = is_eligible
            if not fut.done():
                fut.set_result(is_eligible)
            return is_eligible
        except Exception:
            fallback = cached_entry[1] if cached_entry is not None else None
            if not fut.done():
                fut.set_result(fallback)
            return fallback
        finally:
            if not fut.done():
                fut.set_result(result)
            async with self._lock:
                self._in_flight.pop(user_id, None)

    async def is_patron(self, user_id: int) -> bool:
        status = await self._check_patron_status(user_id)
        if status is None:
            cached_entry = self._cache.get(user_id)
            return bool(cached_entry[1]) if cached_entry is not None else False
        return bool(status)

    async def can_use_247(self, user_id: int) -> bool:
        return await self.is_patron(user_id)

    async def can_use_equalizer(self, user_id: int) -> bool:
        return await self.is_patron(user_id)

    async def can_use_premium_source(self, user_id: int) -> bool:
        return await self.is_patron(user_id)

    async def get_queue_limit(self, user_id: int) -> int:
        patron = await self.is_patron(user_id)
        return 200 if patron else 100
