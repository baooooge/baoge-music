import asyncio
import contextlib
import json
import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple
import discord
from discord.ext import commands

if os.name == "nt":
    import msvcrt
else:
    import fcntl

DEFAULT_SUPPORT_GUILD_ID = 0
DEFAULT_PATREON_ROLE_ID = 0
PREMIUM_GUILDS_FILE = os.path.join(
    "/app/data" if os.path.exists("/app/data") else "data",
    "premium_guilds.json",
)
PREMIUM_GUILDS_LOCK_FILE = f"{PREMIUM_GUILDS_FILE}.lock"


@contextlib.contextmanager
def _cross_process_lock(lock_path: str):
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    fh = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            fh.seek(0)
            if os.path.getsize(lock_path) == 0:
                fh.write(b"\0")
                fh.flush()
            for attempt in range(50):
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if attempt == 49:
                        raise
                    time.sleep(0.02)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        fh.close()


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
        self.server_slots = max(1, _env_int("PATREON_SERVER_SLOTS", 3))
        self._cache: Dict[int, Tuple[float, bool]] = {}
        self._cache_gen: Dict[int, int] = {}
        self._lock = asyncio.Lock()
        self._file_asyncio_lock = asyncio.Lock()
        self._in_flight: Dict[int, asyncio.Future] = {}
        self._recon_task: Optional[asyncio.Task] = None
        self._guilds_cache: Dict[str, Dict[str, Any]] = {}
        self._guilds_mtime: float = -1.0
        try:
            loop = asyncio.get_running_loop()
            self._recon_task = loop.create_task(self._reconciliation_loop())
        except RuntimeError:
            pass

    def _is_gating_disabled(self) -> bool:
        return (not self.support_guild_id) or (not self.patreon_role_id)

    def _load_premium_guilds(self, force: bool = False) -> Dict[str, Dict[str, Any]]:
        path = PREMIUM_GUILDS_FILE
        if not os.path.isfile(path):
            self._guilds_cache = {}
            self._guilds_mtime = -1.0
            return {}
        try:
            mtime = os.path.getmtime(path)
            if not force and mtime == self._guilds_mtime and self._guilds_cache is not None:
                return dict(self._guilds_cache)
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            guilds = raw.get("guilds") if isinstance(raw, dict) else {}
            cleaned: Dict[str, Dict[str, Any]] = {}
            if isinstance(guilds, dict):
                for gid_str, info in guilds.items():
                    if str(gid_str).isdigit() and isinstance(info, dict) and info.get("activated_by"):
                        cleaned[str(gid_str)] = dict(info)
            self._guilds_cache = cleaned
            self._guilds_mtime = mtime
            return dict(cleaned)
        except Exception:
            return dict(self._guilds_cache)

    def _save_premium_guilds(self, guilds: Dict[str, Dict[str, Any]]) -> None:
        path = PREMIUM_GUILDS_FILE
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp_path = f"{path}.tmp.{os.getpid()}"
        payload = {"guilds": guilds}
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        try:
            for attempt in range(5):
                try:
                    os.replace(tmp_path, path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.03 * (attempt + 1))
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
            raise
        self._guilds_cache = {k: dict(v) for k, v in guilds.items()}
        try:
            self._guilds_mtime = os.path.getmtime(path)
        except OSError:
            self._guilds_mtime = time.time()

    def start_reconciliation(self):
        if self._recon_task is None or self._recon_task.done():
            loop = asyncio.get_running_loop()
            self._recon_task = loop.create_task(self._reconciliation_loop())

    def invalidate_user(self, user_id: int):
        self._cache_gen[user_id] = self._cache_gen.get(user_id, 0) + 1
        self._cache.pop(user_id, None)

    async def _reset_player_premium_features(
        self,
        guild_id: int,
        player: Any,
        target_user_id: Optional[int] = None,
        *,
        reset_247: Optional[bool] = None,
        reset_eq: Optional[bool] = None,
        reset_filter: Optional[bool] = None,
    ) -> None:
        try:
            if not player.auto_disconnect:
                enabled_by = getattr(player, "mode_247_enabled_by", None)
                should_reset_247 = (
                    reset_247
                    if reset_247 is not None
                    else (target_user_id is None or enabled_by == target_user_id)
                )
                if should_reset_247:
                    player.auto_disconnect = True
                    player.mode_247_enabled_by = None
                    if hasattr(self.bot, "voice_reaper") and player.voice_client and player.voice_client.channel:
                        if self.bot.voice_reaper.is_channel_empty(player.voice_client.channel):
                            guild = self.bot.get_guild(guild_id)
                            if guild:
                                def _make_reap_dc(p, gid):
                                    async def _dc(g):
                                        try:
                                            if hasattr(p, "clear_panel_buttons"):
                                                await p.clear_panel_buttons()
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

            if player.current_eq != "flat":
                eq_by = getattr(player, "eq_enabled_by", None)
                should_reset_eq = (
                    reset_eq
                    if reset_eq is not None
                    else (target_user_id is None or eq_by == target_user_id)
                )
                if should_reset_eq:
                    player.eq_enabled_by = None
                    asyncio.create_task(player.set_eq("flat"))

            if getattr(player, "current_filter", "off") != "off":
                flt_by = getattr(player, "filter_enabled_by", None)
                should_reset_flt = (
                    reset_filter
                    if reset_filter is not None
                    else (target_user_id is None or flt_by == target_user_id)
                )
                if should_reset_flt and hasattr(player, "set_filter"):
                    player.filter_enabled_by = None
                    asyncio.create_task(player.set_filter("off"))
        except Exception:
            pass

    async def handle_patron_revocation(self, user_id: int):
        self.invalidate_user(user_id)

        revoked_gids: List[int] = []
        async with self._file_asyncio_lock:
            def _remove_user_guilds():
                with _cross_process_lock(PREMIUM_GUILDS_LOCK_FILE):
                    guilds = self._load_premium_guilds(force=True)
                    r_gids = [
                        int(gid_str)
                        for gid_str, info in list(guilds.items())
                        if int(info.get("activated_by") or 0) == int(user_id)
                    ]
                    if r_gids:
                        for gid in r_gids:
                            guilds.pop(str(gid), None)
                        self._save_premium_guilds(guilds)
                    return r_gids

            try:
                revoked_gids = await asyncio.to_thread(_remove_user_guilds)
            except Exception:
                revoked_gids = []

        if not hasattr(self.bot, "players"):
            return
        for guild_id, player in list(self.bot.players.items()):
            if guild_id in revoked_gids:
                r247 = False
                req = False
                rflt = False
                if not player.auto_disconnect:
                    holder = getattr(player, "mode_247_enabled_by", None)
                    if not holder or not await self.is_patron(int(holder)):
                        r247 = True
                if player.current_eq != "flat":
                    holder = getattr(player, "eq_enabled_by", None)
                    if not holder or not await self.is_patron(int(holder)):
                        req = True
                if getattr(player, "current_filter", "off") != "off":
                    holder = getattr(player, "filter_enabled_by", None)
                    if not holder or not await self.is_patron(int(holder)):
                        rflt = True
                if r247 or req or rflt:
                    await self._reset_player_premium_features(
                        guild_id, player, reset_247=r247, reset_eq=req, reset_filter=rflt
                    )
            else:
                if not await self.is_guild_premium(guild_id):
                    await self._reset_player_premium_features(guild_id, player, target_user_id=user_id)

    def _has_patron_role(self, member: Any) -> bool:
        if not self.patreon_role_id:
            return False
        roles = getattr(member, "roles", ()) or ()
        return any(r.id == self.patreon_role_id for r in roles)

    async def handle_member_update(self, before: discord.Member, after: discord.Member):
        if after.guild.id != self.support_guild_id:
            return
        had_role = self._has_patron_role(before)
        has_role = self._has_patron_role(after)
        if had_role and not has_role:
            await self.handle_patron_revocation(after.id)
        elif not had_role and has_role:
            self._cache_gen[after.id] = self._cache_gen.get(after.id, 0) + 1
            self._cache[after.id] = (time.monotonic(), True)

    async def handle_member_remove(self, member: discord.Member):
        if member.guild.id != self.support_guild_id:
            return
        if self._has_patron_role(member):
            await self.handle_patron_revocation(member.id)
        else:
            self.invalidate_user(member.id)

    async def _reconciliation_loop(self):
        while not self.bot.is_closed():
            try:
                await asyncio.sleep(60.0)
                if not self._is_gating_disabled():
                    guilds_data = self._load_premium_guilds()
                    checked_owners: Dict[int, Optional[bool]] = {}
                    expired_gids: List[str] = []
                    for gid_str, info in list(guilds_data.items()):
                        owner_id = int(info.get("activated_by") or 0)
                        if not owner_id:
                            continue
                        if owner_id not in checked_owners:
                            checked_owners[owner_id] = await self._check_patron_status(owner_id)
                        if checked_owners[owner_id] is False:
                            expired_gids.append(gid_str)
                    if expired_gids:
                        async with self._file_asyncio_lock:
                            def _prune_expired():
                                with _cross_process_lock(PREMIUM_GUILDS_LOCK_FILE):
                                    fresh = self._load_premium_guilds(force=True)
                                    changed = False
                                    for g_key in expired_gids:
                                        cur_info = fresh.get(g_key)
                                        if cur_info and checked_owners.get(int(cur_info.get("activated_by") or 0)) is False:
                                            fresh.pop(g_key, None)
                                            changed = True
                                    if changed:
                                        self._save_premium_guilds(fresh)
                            try:
                                await asyncio.to_thread(_prune_expired)
                            except Exception:
                                pass

                if not hasattr(self.bot, "players") or self._is_gating_disabled():
                    continue
                revoked_users: set[int] = set()
                for guild_id, player in list(self.bot.players.items()):
                    if await self.is_guild_premium(guild_id):
                        continue
                    target_247 = getattr(player, "mode_247_enabled_by", None)
                    if not player.auto_disconnect:
                        if not target_247:
                            await self._reset_player_premium_features(guild_id, player, reset_247=True, reset_eq=False, reset_filter=False)
                        elif await self._check_patron_status(target_247) is False:
                            revoked_users.add(target_247)

                    target_eq = getattr(player, "eq_enabled_by", None)
                    if player.current_eq != "flat":
                        if not target_eq:
                            await self._reset_player_premium_features(guild_id, player, reset_247=False, reset_eq=True, reset_filter=False)
                        elif await self._check_patron_status(target_eq) is False:
                            revoked_users.add(target_eq)

                    target_flt = getattr(player, "filter_enabled_by", None)
                    if getattr(player, "current_filter", "off") != "off":
                        if not target_flt:
                            await self._reset_player_premium_features(guild_id, player, reset_247=False, reset_eq=False, reset_filter=True)
                        elif await self._check_patron_status(target_flt) is False:
                            revoked_users.add(target_flt)
                for uid in revoked_users:
                    await self.handle_patron_revocation(uid)
            except asyncio.CancelledError:
                break
            except Exception:
                logging.getLogger("discord.entitlement").exception("Entitlement reconciliation loop error")

    async def _check_patron_status(self, user_id: int) -> Optional[bool]:
        if self._is_gating_disabled():
            return True

        now = time.monotonic()
        cached_entry = self._cache.get(user_id)
        if cached_entry is not None:
            cached_time, is_eligible = cached_entry
            ttl = 300.0 if is_eligible else 60.0
            if now - cached_time < ttl:
                return bool(is_eligible)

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

        start_gen = self._cache_gen.get(user_id, 0)
        result: Optional[bool] = None
        try:
            guild = self.bot.get_guild(self.support_guild_id)
            if not guild:
                try:
                    guild = await self.bot.fetch_guild(self.support_guild_id)
                except discord.NotFound:
                    if self._cache_gen.get(user_id, 0) == start_gen:
                        self._cache[user_id] = (now, False)
                    result = False
                    if not fut.done():
                        fut.set_result(False)
                    return False
                except Exception:
                    fallback = bool(cached_entry[1]) if cached_entry is not None else None
                    if not fut.done():
                        fut.set_result(fallback)
                    return fallback

            member = guild.get_member(user_id)
            if not member:
                try:
                    member = await guild.fetch_member(user_id)
                except discord.NotFound:
                    if self._cache_gen.get(user_id, 0) == start_gen:
                        self._cache[user_id] = (now, False)
                    result = False
                    if not fut.done():
                        fut.set_result(False)
                    return False
                except Exception:
                    fallback = bool(cached_entry[1]) if cached_entry is not None else None
                    if not fut.done():
                        fut.set_result(fallback)
                    return fallback

            is_eligible = self._has_patron_role(member)
            if self._cache_gen.get(user_id, 0) == start_gen:
                self._cache[user_id] = (now, is_eligible)
                if len(self._cache) > 10000:
                    self._cache.pop(next(iter(self._cache)), None)

            result = is_eligible
            if not fut.done():
                fut.set_result(is_eligible)
            return is_eligible
        except Exception:
            fallback = bool(cached_entry[1]) if cached_entry is not None else None
            if not fut.done():
                fut.set_result(fallback)
            return fallback
        finally:
            if not fut.done():
                fut.set_result(result)
            async with self._lock:
                self._in_flight.pop(user_id, None)

    async def get_patron_tier(self, user_id: int) -> int:
        return 1 if await self.is_patron(user_id) else 0

    async def get_user_slot_limit(self, user_id: int) -> int:
        return self.server_slots if await self.is_patron(user_id) else 0

    def get_user_activated_guilds(self, user_id: int) -> List[Dict[str, Any]]:
        guilds = self._load_premium_guilds()
        res: List[Dict[str, Any]] = []
        for gid_str, info in guilds.items():
            if int(info.get("activated_by") or 0) == int(user_id):
                res.append({"guild_id": int(gid_str), **info})
        res.sort(key=lambda x: float(x.get("activated_at") or 0.0))
        return res

    def get_guild_premium_info(self, guild_id: int) -> Optional[Dict[str, Any]]:
        guilds = self._load_premium_guilds()
        info = guilds.get(str(guild_id))
        if not info:
            return None
        return {"guild_id": int(guild_id), **info}

    async def is_patron(self, user_id: int) -> bool:
        status = await self._check_patron_status(user_id)
        if status is None:
            cached_entry = self._cache.get(user_id)
            return bool(cached_entry[1]) if cached_entry is not None else False
        return bool(status)

    async def is_guild_premium(self, guild_id: Optional[int]) -> bool:
        if guild_id is None:
            return False
        if self._is_gating_disabled():
            return True
        guilds = self._load_premium_guilds()
        gid_key = str(guild_id)
        info = guilds.get(gid_key)
        if not info:
            return False
        activator = int(info.get("activated_by") or 0)
        if not activator:
            return False
        status = await self._check_patron_status(activator)
        if status is None:
            cached_entry = self._cache.get(activator)
            return bool(cached_entry[1]) if cached_entry is not None else True
        if status is False:
            async with self._file_asyncio_lock:
                def _remove_one():
                    with _cross_process_lock(PREMIUM_GUILDS_LOCK_FILE):
                        fresh = self._load_premium_guilds(force=True)
                        cur = fresh.get(gid_key)
                        if cur and int(cur.get("activated_by") or 0) == activator:
                            fresh.pop(gid_key, None)
                            self._save_premium_guilds(fresh)
                try:
                    await asyncio.to_thread(_remove_one)
                except Exception:
                    pass
            return False
        return True

    async def has_premium(self, user_id: int, guild_id: Optional[int] = None) -> bool:
        if await self.is_patron(user_id):
            return True
        if guild_id is not None and await self.is_guild_premium(guild_id):
            return True
        return False

    @staticmethod
    def _filter_user_guilds(guilds: Dict[str, Dict[str, Any]], user_id: int) -> List[Dict[str, Any]]:
        res: List[Dict[str, Any]] = []
        for gid_str, info in guilds.items():
            if int(info.get("activated_by") or 0) == int(user_id):
                res.append({"guild_id": int(gid_str), **info})
        res.sort(key=lambda x: float(x.get("activated_at") or 0.0))
        return res

    async def activate_guild(
        self,
        user_id: int,
        guild_id: int,
        guild_name: str = "",
    ) -> Tuple[bool, str, Dict[str, Any]]:
        limit = await self.get_user_slot_limit(user_id)
        if limit <= 0:
            return False, "NOT_PATRON", {"used": 0, "limit": 0, "guilds": []}

        gid_key = str(guild_id)
        pre_existing = self._load_premium_guilds().get(gid_key)
        other_owner_ok: Optional[bool] = None
        checked_other_owner = 0
        if pre_existing:
            other_owner = int(pre_existing.get("activated_by") or 0)
            if other_owner and other_owner != int(user_id):
                checked_other_owner = other_owner
                other_owner_ok = await self._check_patron_status(other_owner)

        async with self._file_asyncio_lock:
            def _do_activate():
                with _cross_process_lock(PREMIUM_GUILDS_LOCK_FILE):
                    guilds = self._load_premium_guilds(force=True)
                    existing = guilds.get(gid_key)
                    if existing:
                        owner_id = int(existing.get("activated_by") or 0)
                        if owner_id == int(user_id):
                            existing["guild_name"] = guild_name or existing.get("guild_name") or gid_key
                            self._save_premium_guilds(guilds)
                            used_list = self._filter_user_guilds(guilds, user_id)
                            return True, "ALREADY_ACTIVE", {"used": len(used_list), "limit": limit, "guilds": used_list}

                        if owner_id and (owner_id != checked_other_owner or other_owner_ok is None or other_owner_ok is True):
                            used_list = self._filter_user_guilds(guilds, user_id)
                            return False, "ALREADY_ACTIVATED_BY_OTHER", {
                                "activated_by": owner_id,
                                "used": len(used_list),
                                "limit": limit,
                                "guilds": used_list,
                            }

                    used_list = self._filter_user_guilds(guilds, user_id)
                    if len(used_list) >= limit:
                        return False, "SLOT_LIMIT_REACHED", {"used": len(used_list), "limit": limit, "guilds": used_list}

                    guilds[gid_key] = {
                        "activated_by": int(user_id),
                        "activated_at": time.time(),
                        "guild_name": guild_name or gid_key,
                    }
                    self._save_premium_guilds(guilds)
                    updated_list = self._filter_user_guilds(guilds, user_id)
                    return True, "ACTIVATED", {"used": len(updated_list), "limit": limit, "guilds": updated_list}

            return await asyncio.to_thread(_do_activate)

    async def deactivate_guild(
        self,
        user_id: int,
        guild_id: int,
        force: bool = False,
    ) -> Tuple[bool, str]:
        gid_key = str(guild_id)
        async with self._file_asyncio_lock:
            def _do_deactivate():
                with _cross_process_lock(PREMIUM_GUILDS_LOCK_FILE):
                    guilds = self._load_premium_guilds(force=True)
                    existing = guilds.get(gid_key)
                    if not existing:
                        return False, "NOT_ACTIVATED"
                    owner_id = int(existing.get("activated_by") or 0)
                    if owner_id != int(user_id) and not force:
                        return False, "NOT_ACTIVATOR"
                    guilds.pop(gid_key, None)
                    self._save_premium_guilds(guilds)
                    return True, "DEACTIVATED"

            ok, code = await asyncio.to_thread(_do_deactivate)
            if not ok:
                return ok, code

        if hasattr(self.bot, "players") and guild_id in self.bot.players and not self._is_gating_disabled():
            player = self.bot.players[guild_id]
            r247 = False
            req = False
            rflt = False
            if not player.auto_disconnect:
                holder = getattr(player, "mode_247_enabled_by", None)
                if not holder or not await self.is_patron(int(holder)):
                    r247 = True
            if player.current_eq != "flat":
                holder = getattr(player, "eq_enabled_by", None)
                if not holder or not await self.is_patron(int(holder)):
                    req = True
            if getattr(player, "current_filter", "off") != "off":
                holder = getattr(player, "filter_enabled_by", None)
                if not holder or not await self.is_patron(int(holder)):
                    rflt = True
            if r247 or req or rflt:
                await self._reset_player_premium_features(
                    guild_id, player, reset_247=r247, reset_eq=req, reset_filter=rflt
                )

        return True, "DEACTIVATED"

    async def can_use_247(self, user_id: int, guild_id: Optional[int] = None) -> bool:
        return await self.has_premium(user_id, guild_id)

    async def can_use_equalizer(self, user_id: int, guild_id: Optional[int] = None) -> bool:
        return await self.has_premium(user_id, guild_id)

    async def can_use_filter(self, user_id: int, guild_id: Optional[int] = None) -> bool:
        return await self.has_premium(user_id, guild_id)

    async def can_use_secondary_bot(self, user_id: int, guild_id: Optional[int] = None) -> bool:
        return await self.has_premium(user_id, guild_id)

    async def can_use_premium_source(self, user_id: int, guild_id: Optional[int] = None) -> bool:
        return await self.has_premium(user_id, guild_id)

    async def get_queue_limit(self, user_id: int, guild_id: Optional[int] = None) -> int:
        premium = await self.has_premium(user_id, guild_id)
        return 200 if premium else 100
