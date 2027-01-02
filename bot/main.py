import os
import sys
import re
import json
import asyncio
import random
import time
import logging
import hashlib
import secrets
from typing import Optional, Dict, Any
from collections import OrderedDict

HOT_RESTART_EXIT_CODE = 42


def _iter_dotenv_paths():
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    explicit = os.getenv("BOT_ENV_FILE", "").strip().strip("'\"")
    candidates = []
    if explicit:
        if os.path.isabs(explicit):
            candidates.append(explicit)
        else:
            candidates.append(os.path.join(base_dir, explicit))
            candidates.append(os.path.join(os.getcwd(), explicit))
    candidates.extend((os.path.join(base_dir, ".env"), "/app/.env", os.path.join(os.getcwd(), ".env")))
    return candidates


def _load_dotenv_early():
    for env_path in _iter_dotenv_paths():
        if os.path.isfile(env_path):
            try:
                with open(env_path, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            os.environ.setdefault(k.strip(), v.strip().strip("'\""))
            except Exception:
                pass
            break


def _apply_instance_env_overrides() -> str:
    inst_id = re.sub(r"[^a-zA-Z0-9_-]", "", os.getenv("BOT_INSTANCE_ID", "main").strip()) or "main"
    if inst_id.lower() in ("main", "default", "primary"):
        return inst_id
    inst_key = inst_id.upper()
    if not os.getenv("BOT_ENV_FILE", "").strip():
        inst_token = os.getenv(f"DISCORD_TOKEN_{inst_key}", "").strip().strip("'\"")
        os.environ["DISCORD_TOKEN"] = inst_token
    for base_var in ("AUDIO_BRIDGE_PORT", "AUDIO_BRIDGE_PUBLIC_URL", "BOT_REQUIRES_PREMIUM", "POT_LAVALINK_PUSH_ENABLED"):
        inst_val = os.getenv(f"{base_var}_{inst_key}", "").strip().strip("'\"")
        if inst_val:
            os.environ[base_var] = inst_val
    if not os.getenv(f"AUDIO_BRIDGE_PUBLIC_URL_{inst_key}", "").strip() and os.getenv(f"AUDIO_BRIDGE_PORT_{inst_key}", "").strip():
        os.environ.pop("AUDIO_BRIDGE_PUBLIC_URL", None)
    return inst_id


_load_dotenv_early()

BOT_INSTANCE_ID = _apply_instance_env_overrides()
_INST_SUFFIX = "" if BOT_INSTANCE_ID.lower() in ("main", "default", "primary") else f"_{BOT_INSTANCE_ID.lower()}"

import discord
from discord import app_commands
from discord.ext import commands
try:
    import wavelink
except ImportError:
    wavelink = None
from core.resolver import UniversalResolver
from core.player import (
    GuildPlayer,
    QueuePaginator,
    EQ_LABELS,
    FILTER_LABELS,
    _has_dj_permission,
    _is_benign_discord_error,
    _safe_interaction_reply as _safe_reply,
)


async def _safe_defer(interaction: discord.Interaction, *, ephemeral: bool = False) -> bool:
    if interaction.response.is_done():
        return True
    try:
        await interaction.response.defer(ephemeral=ephemeral)
        return True
    except (discord.NotFound, discord.HTTPException):
        return False
from core.security import SecurityGateway
from core.entitlement import EntitlementManager, _cross_process_lock
from core.voice_reaper import VoiceReaper
from core.wavelink_node import WavelinkManager, SafeWavelinkPlayer
from core.pot_manager import PotTokenManager
from core.audio_bridge import AudioBridge
from core.command_i18n import CommandTranslator, T, get_localization_hash
from core.stats import PlayStatsManager

if os.name != "nt":
    try:
        import uvloop
        asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
    except ImportError:
        pass

class DiscordTimingNoiseFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info:
            _, exc_val, _ = record.exc_info
            if isinstance(exc_val, (discord.NotFound, discord.HTTPException)) and _is_benign_discord_error(exc_val):
                return False
        return True

logging.getLogger("discord.player").setLevel(logging.WARNING)
logging.getLogger("discord.app_commands.tree").addFilter(DiscordTimingNoiseFilter())

LOCALES_DIR = "/app/bot/locales" if os.path.exists("/app/bot/locales") else os.path.join(os.path.dirname(__file__), "locales")
COMMANDS_HASH_FILE = ("/app/data/.commands_hash" if os.path.exists("/app/data") else os.path.join(os.path.dirname(__file__), ".commands_hash")) + _INST_SUFFIX
GUILD_CMDS_CLEARED_FILE = os.path.join("/app/data" if os.path.exists("/app/data") else "data", f".guild_cmds_cleared{_INST_SUFFIX}")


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


SUPPORT_GUILD_ID = _env_int("SUPPORT_GUILD_ID", 0)
ALERT_CHANNEL_ID = _env_int("ALERT_CHANNEL_ID", 0)
SUPPORT_INVITE_URL = os.getenv("SUPPORT_INVITE_URL", "https://discord.com/invite/92BB9zGRmS")
OFFICIAL_WEBSITE_URL = os.getenv("OFFICIAL_WEBSITE_URL", "https://musicbot.bybaoge.com/")
DONATE_URL = os.getenv("DONATE_URL", "https://donate.bybaoge.com/")
PATREON_URL = os.getenv("PATREON_URL", "https://patreon.bybaoge.com/")
SECONDARY_BOT_INVITE_URL = os.getenv("SECONDARY_BOT_INVITE_URL", "").strip()
BOT_REQUIRES_PREMIUM = os.getenv("BOT_REQUIRES_PREMIUM", "false").strip().lower() in ("true", "1", "yes")

_MEMBERSHIP_CACHE: OrderedDict = OrderedDict()
_MEMBERSHIP_LOCK: Optional[asyncio.Lock] = None
_IN_FLIGHT_AUTH: Dict[int, asyncio.Future] = {}

def get_membership_lock() -> asyncio.Lock:
    global _MEMBERSHIP_LOCK
    if _MEMBERSHIP_LOCK is None:
        _MEMBERSHIP_LOCK = asyncio.Lock()
    return _MEMBERSHIP_LOCK

def _evict_membership_cache(max_size: int = 5000):
    while len(_MEMBERSHIP_CACHE) > max_size:
        _MEMBERSHIP_CACHE.popitem(last=False)

async def check_official_guild_membership(bot: commands.Bot, user_id: int) -> bool:
    if not SUPPORT_GUILD_ID:
        return True

    now = time.time()
    if user_id in _MEMBERSHIP_CACHE:
        cached_time, is_member = _MEMBERSHIP_CACHE[user_id]
        if is_member and (now - cached_time < 600):
            _MEMBERSHIP_CACHE.move_to_end(user_id)
            return True
        if not is_member and (now - cached_time < 60):
            return False

    is_owner = False
    mem_lock = get_membership_lock()
    async with mem_lock:
        if user_id in _IN_FLIGHT_AUTH:
            fut = _IN_FLIGHT_AUTH[user_id]
        else:
            fut = asyncio.get_running_loop().create_future()
            _IN_FLIGHT_AUTH[user_id] = fut
            is_owner = True

    if not is_owner:
        return await asyncio.shield(fut)

    cached_entry = _MEMBERSHIP_CACHE.get(user_id)
    try:
        official_guild = bot.get_guild(SUPPORT_GUILD_ID)
        if not official_guild:
            try:
                official_guild = await bot.fetch_guild(SUPPORT_GUILD_ID)
            except discord.NotFound:
                _MEMBERSHIP_CACHE[user_id] = (now, False)
                _evict_membership_cache()
                _set_auth_result(fut, user_id, False)
                return False
            except Exception:
                fallback = cached_entry[1] if cached_entry is not None else True
                _set_auth_result(fut, user_id, fallback)
                return fallback

        member = official_guild.get_member(user_id)
        if not member:
            try:
                member = await official_guild.fetch_member(user_id)
            except discord.NotFound:
                _MEMBERSHIP_CACHE[user_id] = (now, False)
                _evict_membership_cache()
                _set_auth_result(fut, user_id, False)
                return False
            except Exception:
                fallback = cached_entry[1] if cached_entry is not None else True
                _set_auth_result(fut, user_id, fallback)
                return fallback

        is_member = member is not None
        _MEMBERSHIP_CACHE[user_id] = (now, is_member)
        _evict_membership_cache()
        _set_auth_result(fut, user_id, is_member)
        return is_member
    except Exception:
        fallback = cached_entry[1] if cached_entry is not None else True
        _set_auth_result(fut, user_id, fallback)
        return fallback
    finally:
        if not fut.done():
            fut.set_result(True)
        async with mem_lock:
            _IN_FLIGHT_AUTH.pop(user_id, None)

def _set_auth_result(fut: asyncio.Future, user_id: int, result: bool):
    if not fut.done():
        fut.set_result(result)

class LocalizationManager:
    def __init__(self):
        self.translations = {}
        self.default_locale = "zh_TW"
        self._load_locales()

    def _load_locales(self):
        if not os.path.exists(LOCALES_DIR):
            return
        for file in os.listdir(LOCALES_DIR):
            if file.endswith(".json"):
                lang = file[:-5]
                try:
                    with open(os.path.join(LOCALES_DIR, file), "r", encoding="utf-8") as f:
                        self.translations[lang] = json.load(f)
                except Exception:
                    pass

    def get(self, key: str, locale: str = "zh_TW", **kwargs) -> str:
        target = locale if locale in self.translations else self.default_locale
        text = self.translations.get(target, {}).get(key)
        if not text:
            text = self.translations.get(self.default_locale, {}).get(key, key)
        if kwargs:
            try:
                return text.format(**kwargs)
            except Exception:
                return text
        return text

i18n = LocalizationManager()

GUILD_LOCALES_FILE = os.path.join("/app/data" if os.path.exists("/app/data") else "data", "guild_locales.json")
GUILD_SETTINGS_FILE = os.path.join("/app/data" if os.path.exists("/app/data") else "data", "guild_settings.json")

class MusicBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.voice_states = True
        intents.guilds = True
        intents.members = True
        init_activity = discord.Activity(
            type=discord.ActivityType.listening,
            name="/play | 音樂機器人"
        )
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            chunk_guilds_at_startup=False,
            activity=init_activity,
            status=discord.Status.online,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.resolver = UniversalResolver()
        self.players = {}
        self.status_task = None
        self.watcher_task = None
        self._initialized = False
        self._guild_locales_mtime: float = -1.0
        self.guild_locales = self._load_guild_locales()
        self._guild_settings_mtime: float = -1.0
        self.guild_settings = self._load_guild_settings()
        self.i18n = i18n
        self._last_presence_text = ""
        self._last_presence_time = 0.0
        self._last_active_count = 0
        self._zero_active_since = 0.0
        self._last_alert_time = 0.0
        self.security_gateway = SecurityGateway()
        self.entitlement_manager = EntitlementManager(self)
        self.entitlement = self.entitlement_manager
        self.voice_reaper = VoiceReaper(
            is_247_predicate=lambda gid: bool((p := self.players.get(gid)) and not p.auto_disconnect)
        )
        self.wavelink_manager = WavelinkManager(self)
        self.pot_manager = PotTokenManager(self, self.wavelink_manager)
        self.audio_bridge = AudioBridge()
        self.play_stats = PlayStatsManager()
        self._hot_restart_requested: bool = False
        self._hot_restart_closing: bool = False
        self._failover_lock: asyncio.Lock = asyncio.Lock()
        self.tree.on_error = self.on_tree_error
        self._setup_resolver_alert(self.resolver)

    @staticmethod
    def _write_json_atomic(path: str, payload: Any, ensure_ascii: bool = False) -> bool:
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp_path = f"{path}.tmp.{BOT_INSTANCE_ID}.{os.getpid()}.{secrets.token_hex(4)}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=ensure_ascii)
            try:
                for attempt in range(5):
                    try:
                        os.replace(tmp_path, path)
                        return True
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
                return False
        except Exception:
            return False

    def _load_guild_locales(self) -> Dict[int, str]:
        if not os.path.isfile(GUILD_LOCALES_FILE):
            self._guild_locales_mtime = -1.0
            return {}
        try:
            mtime = os.path.getmtime(GUILD_LOCALES_FILE)
            with open(GUILD_LOCALES_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                return {}
            parsed: Dict[int, str] = {}
            for k, v in raw.items():
                if not str(k).isdigit():
                    continue
                parsed[int(k)] = str(v)
            self._guild_locales_mtime = mtime
            return parsed
        except Exception:
            return dict(getattr(self, "guild_locales", {}))

    def _sync_guild_locales_from_disk(self) -> None:
        if os.path.isfile(GUILD_LOCALES_FILE):
            try:
                cur_mtime = os.path.getmtime(GUILD_LOCALES_FILE)
                if cur_mtime != getattr(self, "_guild_locales_mtime", -1.0):
                    self.guild_locales = self._load_guild_locales()
            except OSError:
                pass

    def set_guild_locale(self, guild_id: int, locale_val: str) -> None:
        if not isinstance(guild_id, int) or guild_id <= 0:
            return
        try:
            with _cross_process_lock(f"{GUILD_LOCALES_FILE}.lock"):
                self._sync_guild_locales_from_disk()
                self.guild_locales[guild_id] = str(locale_val)
                payload = {str(k): v for k, v in self.guild_locales.items() if isinstance(k, int) and k > 0}
                if self._write_json_atomic(GUILD_LOCALES_FILE, payload, ensure_ascii=False):
                    try:
                        self._guild_locales_mtime = os.path.getmtime(GUILD_LOCALES_FILE)
                    except OSError:
                        self._guild_locales_mtime = time.time()
        except Exception:
            self.guild_locales[guild_id] = str(locale_val)

    def save_guild_locales(self):
        payload = {str(k): v for k, v in self.guild_locales.items() if isinstance(k, int) and k > 0}
        try:
            with _cross_process_lock(f"{GUILD_LOCALES_FILE}.lock"):
                if self._write_json_atomic(GUILD_LOCALES_FILE, payload, ensure_ascii=False):
                    try:
                        self._guild_locales_mtime = os.path.getmtime(GUILD_LOCALES_FILE)
                    except OSError:
                        self._guild_locales_mtime = time.time()
        except Exception:
            pass

    def _load_guild_settings(self) -> Dict[int, Dict[str, Any]]:
        if not os.path.isfile(GUILD_SETTINGS_FILE):
            self._guild_settings_mtime = -1.0
            return {}
        try:
            mtime = os.path.getmtime(GUILD_SETTINGS_FILE)
            with open(GUILD_SETTINGS_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                return {}
            parsed: Dict[int, Dict[str, Any]] = {}
            for k, v in raw.items():
                if not isinstance(v, dict) or not str(k).isdigit():
                    continue
                gid = int(k)
                entry: Dict[str, Any] = {}
                if "volume" in v:
                    try:
                        entry["volume"] = max(0.01, min(2.0, round(float(v["volume"]), 2)))
                    except (TypeError, ValueError):
                        pass
                if "autoplay" in v:
                    entry["autoplay"] = bool(v["autoplay"])
                if "dj_role_id" in v:
                    try:
                        rid = int(v["dj_role_id"])
                        if rid > 0:
                            entry["dj_role_id"] = rid
                    except (TypeError, ValueError):
                        pass
                if entry:
                    parsed[gid] = entry
            self._guild_settings_mtime = mtime
            return parsed
        except Exception:
            return dict(getattr(self, "guild_settings", {}))

    def save_guild_settings(self):
        payload = {str(k): v for k, v in self.guild_settings.items()}
        try:
            with _cross_process_lock(f"{GUILD_SETTINGS_FILE}.lock"):
                if self._write_json_atomic(GUILD_SETTINGS_FILE, payload, ensure_ascii=False):
                    try:
                        self._guild_settings_mtime = os.path.getmtime(GUILD_SETTINGS_FILE)
                    except OSError:
                        self._guild_settings_mtime = time.time()
        except Exception:
            pass

    def get_guild_settings(self, guild_id: int) -> Dict[str, Any]:
        if os.path.isfile(GUILD_SETTINGS_FILE):
            try:
                cur_mtime = os.path.getmtime(GUILD_SETTINGS_FILE)
                if cur_mtime != getattr(self, "_guild_settings_mtime", -1.0):
                    self.guild_settings = self._load_guild_settings()
            except OSError:
                pass
        return dict(self.guild_settings.get(guild_id, {}))

    def update_guild_setting(self, guild_id: int, **kwargs):
        if not isinstance(guild_id, int) or guild_id <= 0:
            return
        try:
            with _cross_process_lock(f"{GUILD_SETTINGS_FILE}.lock"):
                self.get_guild_settings(guild_id)
                entry = self.guild_settings.setdefault(guild_id, {})
                changed = False
                if "volume" in kwargs and kwargs["volume"] is not None:
                    vol = max(0.01, min(2.0, round(float(kwargs["volume"]), 2)))
                    if entry.get("volume") != vol:
                        entry["volume"] = vol
                        changed = True
                if "autoplay" in kwargs and kwargs["autoplay"] is not None:
                    ap = bool(kwargs["autoplay"])
                    if entry.get("autoplay") != ap:
                        entry["autoplay"] = ap
                        changed = True
                if "dj_role_id" in kwargs and kwargs["dj_role_id"] is not None:
                    try:
                        rid = int(kwargs["dj_role_id"])
                    except (TypeError, ValueError):
                        rid = 0
                    if rid > 0:
                        if entry.get("dj_role_id") != rid:
                            entry["dj_role_id"] = rid
                            changed = True
                    else:
                        if "dj_role_id" in entry:
                            entry.pop("dj_role_id", None)
                            changed = True
                if changed:
                    payload = {str(k): v for k, v in self.guild_settings.items()}
                    if self._write_json_atomic(GUILD_SETTINGS_FILE, payload, ensure_ascii=False):
                        try:
                            self._guild_settings_mtime = os.path.getmtime(GUILD_SETTINGS_FILE)
                        except OSError:
                            self._guild_settings_mtime = time.time()
        except Exception:
            pass

    async def on_tree_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.CheckFailure):
            if not interaction.response.is_done():
                loc = self.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
                if isinstance(error, app_commands.NoPrivateMessage):
                    msg = {
                        "zh_TW": "此指令僅能在伺服器中使用。",
                        "zh_CN": "此指令仅能在服务器中使用。",
                        "en_US": "This command can only be used inside a server.",
                        "ja_JP": "このコマンドはサーバー内でのみ使用できます。",
                    }.get(loc, "This command can only be used inside a server.")
                    await _safe_reply(interaction, content=msg, ephemeral=True)
                elif isinstance(error, (app_commands.MissingPermissions, app_commands.BotMissingPermissions)):
                    msg = {
                        "zh_TW": "❌ 權限不足，無法執行此指令。",
                        "zh_CN": "❌ 权限不足，无法执行此指令。",
                        "en_US": "❌ Missing required permissions to run this command.",
                        "ja_JP": "❌ このコマンドを実行する権限がありません。",
                    }.get(loc, "❌ Missing permissions.")
                    await _safe_reply(interaction, content=msg, ephemeral=True)
            return
        orig = getattr(error, "original", error)
        if isinstance(orig, (discord.NotFound, discord.HTTPException)) and _is_benign_discord_error(orig):
            return
        logging.getLogger("discord.app_commands.tree").exception(
            "App command error in %s",
            getattr(getattr(interaction, "command", None), "name", "unknown"),
            exc_info=orig,
        )
        loc = self.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
        err_msgs = {
            "zh_TW": "執行指令時發生內部錯誤，請稍後再試。",
            "zh_CN": "执行指令时发生内部错误，请稍后再试。",
            "en_US": "An internal error occurred while executing this command. Please try again later.",
            "ja_JP": "コマンドの実行中に内部エラーが発生しました。しばらくしてからもう一度お試しください。",
        }
        msg_text = err_msgs.get(loc, err_msgs["en_US"])
        await _safe_reply(interaction, content=msg_text, ephemeral=True)

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, (commands.CommandNotFound, commands.NotOwner)):
            return
        await super().on_command_error(ctx, error)

    def _setup_resolver_alert(self, resolver_instance):
        alert_fn = lambda msg: self.loop.call_soon_threadsafe(
            lambda: asyncio.create_task(self.send_system_alert(msg))
        )
        resolver_instance.alert_callback = alert_fn
        if getattr(self, "pot_manager", None) is not None:
            self.pot_manager.alert_callback = alert_fn

    async def send_system_alert(self, message: str):
        if not SUPPORT_GUILD_ID or not ALERT_CHANNEL_ID:
            return
        now = time.time()
        if now - getattr(self, "_last_alert_time", 0.0) < 600:
            return
        self._last_alert_time = now
        guild = self.get_guild(SUPPORT_GUILD_ID)
        if not guild:
            try:
                guild = await self.fetch_guild(SUPPORT_GUILD_ID)
            except Exception:
                guild = None
        if not guild:
            return

        channel = guild.get_channel(ALERT_CHANNEL_ID)
        if not channel:
            try:
                channel = await self.fetch_channel(ALERT_CHANNEL_ID)
            except Exception:
                channel = None

        if channel:
            me = getattr(guild, "me", None) or (guild.get_member(self.user.id) if self.user and hasattr(guild, "get_member") else None)
            perms = channel.permissions_for(me) if me is not None else None
            if perms is None or (perms.view_channel and perms.send_messages and perms.embed_links):
                embed = discord.Embed(
                    title="System Alert",
                    description=message,
                    color=0xE74C3C,
                    timestamp=discord.utils.utcnow()
                )
                embed.set_footer(text="BaoGe Music Core Monitor")
                try:
                    await channel.send(embed=embed)
                except Exception:
                    pass

    def is_closed(self) -> bool:
        return bool(getattr(self, "_hot_restart_closing", False)) or super().is_closed()

    async def close(self):
        if getattr(self, "_hot_restart_requested", False):
            if getattr(self, "_hot_restart_closing", False):
                return
            self._hot_restart_closing = True
            save_playback_state(self)
            if hasattr(self, "voice_reaper") and self.voice_reaper:
                self.voice_reaper.cancel_all()
            ent = getattr(self, "entitlement_manager", None)
            if ent and getattr(ent, "_recon_task", None) and not ent._recon_task.done():
                ent._recon_task.cancel()
            for p in list(getattr(self, "players", {}).values()):
                t = getattr(p, "audio_task", None)
                if t and not t.done():
                    t.cancel()
                if hasattr(p, "stop_ticker"):
                    p.stop_ticker()
            if self.watcher_task and not self.watcher_task.done():
                self.watcher_task.cancel()
            if self.status_task and not self.status_task.done():
                self.status_task.cancel()
            if hasattr(self, "resolver") and self.resolver and hasattr(self.resolver, "close"):
                await self.resolver.close()
            if hasattr(self, "pot_manager") and self.pot_manager:
                await self.pot_manager.close()
            if hasattr(self, "wavelink_manager") and self.wavelink_manager:
                await self.wavelink_manager.detach_for_restart()
            if hasattr(self, "audio_bridge") and self.audio_bridge:
                await self.audio_bridge.stop()
            try:
                if self.ws is not None and self.ws.open:
                    await self.ws.close(code=4000)
            except Exception:
                pass
            try:
                await self.http.close()
            except Exception:
                pass
            return

        save_playback_state(self)
        if hasattr(self, "voice_reaper") and self.voice_reaper:
            self.voice_reaper.cancel_all()
        ent = getattr(self, "entitlement_manager", None)
        if ent and getattr(ent, "_recon_task", None) and not ent._recon_task.done():
            ent._recon_task.cancel()
        for p in list(getattr(self, "players", {}).values()):
            t = getattr(p, "audio_task", None)
            if t and not t.done():
                t.cancel()
            if hasattr(p, "stop_ticker"):
                p.stop_ticker()
        if self.watcher_task and not self.watcher_task.done():
            self.watcher_task.cancel()
        if self.status_task and not self.status_task.done():
            self.status_task.cancel()
        if hasattr(self, "resolver") and self.resolver and hasattr(self.resolver, "close"):
            await self.resolver.close()
        if hasattr(self, "pot_manager") and self.pot_manager:
            await self.pot_manager.close()
        if hasattr(self, "wavelink_manager") and self.wavelink_manager:
            await self.wavelink_manager.close()
        if hasattr(self, "audio_bridge") and self.audio_bridge:
            await self.audio_bridge.stop()
        await super().close()

    async def auto_hot_reload_loop(self):
        core_dir = os.path.join(os.path.dirname(__file__), "core")
        watch_dirs = [core_dir, LOCALES_DIR]
        hot_reloadable_core = {"resolver.py", "player.py", "wavelink_node.py", "entitlement.py", "pot_manager.py"}
        mtimes = {}
        for d in watch_dirs:
            if os.path.exists(d):
                for f in os.listdir(d):
                    if not f.endswith((".py", ".json")):
                        continue
                    fp = os.path.join(d, f)
                    if os.path.isfile(fp):
                        try:
                            mtimes[fp] = os.path.getmtime(fp)
                        except Exception:
                            pass

        last_reload_time = time.time()
        while not self.is_closed():
            await asyncio.sleep(5)
            now = time.time()
            if now - last_reload_time < 30.0:
                continue

            hot_changed = []
            restart_only = []
            for d in watch_dirs:
                if os.path.exists(d):
                    for f in os.listdir(d):
                        if not f.endswith((".py", ".json")):
                            continue
                        fp = os.path.join(d, f)
                        if os.path.isfile(fp):
                            try:
                                current_mtime = os.path.getmtime(fp)
                                prev_mtime = mtimes.get(fp)
                                if prev_mtime is not None and abs(current_mtime - prev_mtime) > 0.001:
                                    if d == LOCALES_DIR or f in hot_reloadable_core:
                                        hot_changed.append(f)
                                    else:
                                        restart_only.append(f)
                                mtimes[fp] = current_mtime
                            except Exception:
                                pass

            if hot_changed:
                last_reload_time = now
                print(f"Detected core file changes ({', '.join(sorted(set(hot_changed)))}). Auto hot-reloading...")
                success, msg = await perform_hot_reload(self)
                print(f"Auto hot-reload result: {msg}")
            if restart_only:
                print(f"[HotReload] Changed module(s) requiring Python restart (Lavalink stays running): {', '.join(sorted(set(restart_only)))}")

    async def setup_hook(self):
        try:
            loop = asyncio.get_running_loop()
            prev_handler = loop.get_exception_handler()

            def _proactor_safe_exception_handler(loop_obj, context):
                exc = context.get("exception")
                msg = str(context.get("message") or "")
                handle_str = str(context.get("handle") or "")
                if (
                    isinstance(exc, ConnectionResetError)
                    and getattr(exc, "winerror", None) == 10054
                    and ("_ProactorBasePipeTransport._call_connection_lost" in msg or "_ProactorBasePipeTransport._call_connection_lost" in handle_str)
                ):
                    return
                if prev_handler is not None:
                    prev_handler(loop_obj, context)
                else:
                    loop_obj.default_exception_handler(context)

            loop.set_exception_handler(_proactor_safe_exception_handler)
        except Exception:
            pass
        try:
            app_info = await self.application_info()
            if app_info and getattr(app_info, "team", None):
                team_ids = {
                    m.id
                    for m in (getattr(app_info.team, "members", None) or [])
                    if getattr(m, "role", None) in (discord.TeamMemberRole.admin, discord.TeamMemberRole.developer)
                }
                if getattr(app_info.team, "owner_id", None):
                    team_ids.add(app_info.team.owner_id)
                if team_ids:
                    self.owner_ids = team_ids
                    self.owner_id = None
            elif app_info and getattr(app_info, "owner", None):
                self.owner_id = app_info.owner.id
        except Exception:
            pass
        await self.tree.set_translator(CommandTranslator())
        global_cmds = sorted([c.to_dict(self.tree) for c in self.tree.get_commands()], key=lambda x: x.get("name", ""))
        guild_cmds = (
            sorted([c.to_dict(self.tree) for c in self.tree.get_commands(guild=discord.Object(id=SUPPORT_GUILD_ID))], key=lambda x: x.get("name", ""))
            if SUPPORT_GUILD_ID
            else []
        )
        hash_payload = json.dumps(
            {"v": "i18n_v5_schema", "loc": get_localization_hash(), "g": global_cmds, "s": guild_cmds},
            ensure_ascii=False,
            sort_keys=True,
        )
        curr_hash = hashlib.sha256(hash_payload.encode("utf-8")).hexdigest()
        force_sync = os.getenv("FORCE_SYNC_COMMANDS", "0") == "1"
        prev_hash = ""
        if os.path.exists(COMMANDS_HASH_FILE):
            try:
                with open(COMMANDS_HASH_FILE, "r", encoding="utf-8") as f:
                    prev_hash = f.read().strip()
            except Exception:
                pass

        if force_sync or curr_hash != prev_hash:
            try:
                await self.tree.sync()
                if SUPPORT_GUILD_ID:
                    try:
                        await self.tree.sync(guild=discord.Object(id=SUPPORT_GUILD_ID))
                    except Exception as ge:
                        print(f"Support guild command sync warning: {ge}")
                with open(COMMANDS_HASH_FILE, "w", encoding="utf-8") as f:
                    f.write(curr_hash)
                print("Global application commands synced successfully.")
            except Exception as e:
                print(f"Command sync failed: {e}")
        else:
            print("Commands up to date. Skipped sync to prevent Gateway rate-limits.")
        saved_sessions = peek_saved_lavalink_sessions()
        await self.wavelink_manager.connect_nodes(attempts=3, retry_delay=2.0, saved_sessions=saved_sessions)
        if self.wavelink_manager.node is not None and not self.wavelink_manager.is_connected():
            for _ in range(20):
                if self.wavelink_manager.is_connected():
                    break
                await asyncio.sleep(0.1)

        async def _on_lavalink_connected():
            if hasattr(self, "audio_bridge") and self.audio_bridge and not self.audio_bridge.is_running:
                await self.audio_bridge.start()
            if hasattr(self, "pot_manager") and self.pot_manager:
                self.pot_manager.trigger_refresh()
            nodes_summary = ", ".join(
                f"{getattr(n, 'identifier', 'node')}={getattr(n, 'uri', '?')}"
                for n in self.wavelink_manager.get_connected_nodes()
            ) or self.wavelink_manager.node_uri
            print(f"Audio Backend: Lavalink 4.2+ ({nodes_summary}) + AudioBridge")

        if self.wavelink_manager.is_connected():
            await _on_lavalink_connected()
        else:
            print("Audio Backend: Standalone FFmpeg (Lavalink auto-reconnect active)")
        self.wavelink_manager.start_reconnect_loop(on_connected=_on_lavalink_connected)
        if hasattr(self, "pot_manager") and self.pot_manager:
            self.pot_manager.start()
        self.entitlement_manager.start_reconciliation()

    @staticmethod
    def _map_discord_locale(raw_loc: Optional[object]) -> Optional[str]:
        if not raw_loc:
            return None
        val = getattr(raw_loc, "value", raw_loc)
        clean = str(val).strip().replace("-", "_")
        low = clean.lower()
        if not low:
            return None
        if low in ("zh_tw", "zh_hk", "zh_mo") or "hant" in low:
            return "zh_TW"
        if low in ("zh_cn", "zh_sg") or "hans" in low:
            return "zh_CN"
        if low.startswith("zh"):
            return "zh_TW"
        if low.startswith("ja"):
            return "ja_JP"
        if low.startswith("en"):
            return "en_US"
        return None

    def get_guild_locale(self, guild: Optional[discord.Guild], user_locale: Optional[object] = None) -> str:
        self._sync_guild_locales_from_disk()
        if guild and guild.id in self.guild_locales:
            return self.guild_locales[guild.id]
        mapped_user = self._map_discord_locale(user_locale)
        if mapped_user:
            return mapped_user
        if guild and guild.preferred_locale:
            mapped_guild = self._map_discord_locale(guild.preferred_locale)
            if mapped_guild:
                return mapped_guild
        return "zh_TW"

    def get_active_playing_count(self) -> int:
        active_gids = set()
        for vc in self.voice_clients:
            if not getattr(vc, "guild", None):
                continue
            gid = vc.guild.id
            p = self.players.get(gid)
            if p:
                if p.vc_is_connected(vc) and (p.vc_is_playing(vc) or p.vc_is_paused(vc) or p.current or p.current_meta or bool(p.queue) or getattr(p, "is_restarting_stream", False)):
                    active_gids.add(gid)
            elif wavelink is not None and isinstance(vc, wavelink.Player):
                if vc.connected and (vc.playing or vc.paused):
                    active_gids.add(gid)
            elif vc.is_connected() and (vc.is_playing() or vc.is_paused()):
                active_gids.add(gid)

        for gid, p in self.players.items():
            if p.voice_client and p.vc_is_connected():
                if p.vc_is_playing() or p.vc_is_paused() or p.current or p.current_meta or bool(p.queue) or getattr(p, "is_restarting_stream", False):
                    active_gids.add(gid)
        return len(active_gids)

    async def update_presence_now(self, force: bool = False):
        try:
            if not self.is_ready():
                return
            raw_active_count = self.get_active_playing_count()
            guild_count = len(self.guilds)
            member_count = sum((g.member_count or 0) for g in self.guilds)
            now = time.time()

            if raw_active_count > 0:
                active_count = raw_active_count
                self._last_active_count = raw_active_count
                self._zero_active_since = 0.0
            else:
                if self._last_active_count > 0:
                    if self._zero_active_since == 0.0:
                        self._zero_active_since = now
                    if (now - self._zero_active_since) < 30.0:
                        active_count = self._last_active_count
                    else:
                        active_count = 0
                        self._last_active_count = 0
                else:
                    active_count = 0

            if active_count > 0:
                text = f"{active_count}播放中 | {guild_count}伺服器・{member_count:,}人"
            else:
                text = f"/play | {guild_count}伺服器・{member_count:,}人"

            current_activity = getattr(self, "activity", None)
            needs_update = (
                force or
                current_activity is None or
                getattr(current_activity, "name", None) != text or
                text != self._last_presence_text or
                (now - self._last_presence_time > 60)
            )

            if needs_update:
                activity = discord.Activity(
                    type=discord.ActivityType.listening,
                    name=text
                )
                await self.change_presence(activity=activity, status=discord.Status.online)
                self._last_presence_text = text
                self._last_presence_time = now
        except Exception:
            pass

    async def dynamic_presence_loop(self):
        await self.wait_until_ready()
        while not self.is_closed():
            await self.update_presence_now()
            await asyncio.sleep(20)

    async def send_welcome_announcement(self, guild: discord.Guild, inviter: Optional[discord.User] = None):
        loc = self.get_guild_locale(guild)

        target_user = inviter
        if not target_user:
            try:
                target_user = guild.owner or await self.fetch_user(guild.owner_id)
            except Exception:
                target_user = None

        if target_user and not target_user.bot:
            try:
                dm_embed = discord.Embed(
                    title=self.i18n.get("DM_TITLE", loc),
                    description=self.i18n.get("DM_DESC", loc, user=target_user.display_name, guild=guild.name),
                    color=0x3498db
                )
                dm_embed.add_field(name=self.i18n.get("DM_QUICKSTART_TITLE", loc), value=self.i18n.get("DM_QUICKSTART_VAL", loc), inline=False)
                dm_embed.add_field(name=self.i18n.get("DM_PERM_TITLE", loc), value=self.i18n.get("DM_PERM_VAL", loc), inline=False)
                dm_embed.add_field(name=self.i18n.get("DM_OFFICIAL_TITLE", loc), value=self.i18n.get("DM_OFFICIAL_VAL", loc), inline=False)

                view = discord.ui.View()
                view.add_item(discord.ui.Button(label=self.i18n.get("BTN_COMMUNITY", loc), url=SUPPORT_INVITE_URL, style=discord.ButtonStyle.link))
                view.add_item(discord.ui.Button(label=self.i18n.get("BTN_WEBSITE", loc), url=OFFICIAL_WEBSITE_URL, style=discord.ButtonStyle.link))
                view.add_item(discord.ui.Button(label=self.i18n.get("BTN_DONATE", loc), url=DONATE_URL, style=discord.ButtonStyle.link))

                await target_user.send(embed=dm_embed, view=view)
            except Exception:
                pass

        target_channel = None
        def _can_send_embed(ch) -> bool:
            perms = ch.permissions_for(guild.me)
            return bool(perms.view_channel and perms.send_messages and perms.embed_links)

        if guild.system_channel and _can_send_embed(guild.system_channel):
            target_channel = guild.system_channel
        else:
            candidates = ["公告", "general", "一般", "chat", "大廳", "聊天", "welcome", "雑談", "メイン"]
            sendable = [c for c in guild.text_channels if _can_send_embed(c)]
            for pattern in candidates:
                for c in sendable:
                    if pattern in c.name.lower():
                        target_channel = c
                        break
                if target_channel:
                    break
            if not target_channel and sendable:
                target_channel = sendable[0]

        if not target_channel:
            return

        embed = discord.Embed(
            title=self.i18n.get("WELCOME_TITLE", loc),
            description=self.i18n.get("WELCOME_DESC", loc),
            color=0x3498db
        )
        if self.user and self.user.avatar:
            embed.set_thumbnail(url=self.user.avatar.url)

        embed.add_field(name=self.i18n.get("WELCOME_TUTORIAL_TITLE", loc), value=self.i18n.get("WELCOME_TUTORIAL_VAL", loc), inline=False)
        embed.add_field(name=self.i18n.get("WELCOME_AUTH_TITLE", loc), value=self.i18n.get("WELCOME_AUTH_VAL", loc, invite_url=SUPPORT_INVITE_URL), inline=False)
        embed.add_field(name=self.i18n.get("WELCOME_HIGHLIGHT_TITLE", loc), value=self.i18n.get("WELCOME_HIGHLIGHT_VAL", loc), inline=False)
        embed.add_field(name=self.i18n.get("WELCOME_OFFICIAL_TITLE", loc), value=self.i18n.get("WELCOME_OFFICIAL_VAL", loc), inline=False)
        embed.set_footer(text=self.i18n.get("FOOTER_TEXT", loc, guild_id=guild.id))

        guild_view = discord.ui.View()
        guild_view.add_item(discord.ui.Button(label=self.i18n.get("BTN_COMMUNITY", loc), url=SUPPORT_INVITE_URL, style=discord.ButtonStyle.link))
        guild_view.add_item(discord.ui.Button(label=self.i18n.get("BTN_WEBSITE", loc), url=OFFICIAL_WEBSITE_URL, style=discord.ButtonStyle.link))
        guild_view.add_item(discord.ui.Button(label=self.i18n.get("BTN_DONATE", loc), url=DONATE_URL, style=discord.ButtonStyle.link))

        try:
            await target_channel.send(embed=embed, view=guild_view)
        except Exception:
            pass

    async def cleanup_duplicate_guild_commands(self, target_guilds=None) -> int:
        cleared = 0
        for g in (target_guilds if target_guilds is not None else list(self.guilds)):
            if SUPPORT_GUILD_ID and g.id == SUPPORT_GUILD_ID:
                continue
            try:
                existing = await self.tree.fetch_commands(guild=g)
                if existing:
                    self.tree.clear_commands(guild=g)
                    await self.tree.sync(guild=g)
                    cleared += 1
                    await asyncio.sleep(0.25)
            except Exception:
                pass
        return cleared

    async def _one_time_guild_cmd_cleanup(self):
        try:
            cleared = await self.cleanup_duplicate_guild_commands()
            os.makedirs(os.path.dirname(GUILD_CMDS_CLEARED_FILE), exist_ok=True)
            with open(GUILD_CMDS_CLEARED_FILE, "w", encoding="utf-8") as f:
                f.write(str(int(time.time())))
            if cleared > 0:
                print(f"Cleared duplicate guild-scoped commands in {cleared} guild(s).")
        except Exception:
            pass

    async def on_ready(self):
        print(f"Logged in as {self.user} (ID: {self.user.id})")
        await self.update_presence_now(force=True)
        if not self.status_task or self.status_task.done():
            self.status_task = asyncio.create_task(self.dynamic_presence_loop())
        if (not self.watcher_task or self.watcher_task.done()) and os.getenv("ENABLE_AUTO_RELOAD", "0") == "1":
            self.watcher_task = asyncio.create_task(self.auto_hot_reload_loop())
        if not self._initialized:
            self._initialized = True
            asyncio.create_task(restore_playback_state(self))
            if hasattr(self.resolver, "verify_cookies_task"):
                asyncio.create_task(self.resolver.verify_cookies_task())
            if not os.path.exists(GUILD_CMDS_CLEARED_FILE):
                asyncio.create_task(self._one_time_guild_cmd_cleanup())
        print("Ready and listening!")

    async def on_resumed(self):
        self._last_presence_text = ""
        await self.update_presence_now(force=True)

    async def on_guild_join(self, guild: discord.Guild):
        inviter = None
        if guild.me.guild_permissions.view_audit_log:
            try:
                async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.bot_add):
                    if entry.target and entry.target.id == self.user.id:
                        inviter = entry.user
                        break
            except Exception:
                pass

        await self.send_welcome_announcement(guild, inviter=inviter)
        asyncio.create_task(self.update_presence_now(force=True))

    async def on_guild_remove(self, guild: discord.Guild):
        if hasattr(self, "voice_reaper") and self.voice_reaper:
            self.voice_reaper.cancel_timer(guild.id)
        player = self.players.pop(guild.id, None)
        if player:
            if hasattr(player, "disconnect_voice"):
                await player.disconnect_voice()
            if hasattr(player, "destroy"):
                player.destroy()
            else:
                player.stop_ticker()
        asyncio.create_task(self.update_presence_now(force=True))

    async def on_member_join(self, member: discord.Member):
        if member.guild.id == SUPPORT_GUILD_ID:
            _MEMBERSHIP_CACHE[member.id] = (time.time(), True)
            _evict_membership_cache()

    async def on_member_remove(self, member: discord.Member):
        if member.guild.id == SUPPORT_GUILD_ID:
            _MEMBERSHIP_CACHE.pop(member.id, None)
            if hasattr(self, "entitlement_manager"):
                await self.entitlement_manager.handle_member_remove(member)

    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if after.guild.id == SUPPORT_GUILD_ID:
            _MEMBERSHIP_CACHE[after.id] = (time.time(), True)
            _evict_membership_cache()
            if hasattr(self, "entitlement_manager"):
                await self.entitlement_manager.handle_member_update(before, after)

    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        guild = member.guild
        if self.user and member.id == self.user.id and before.channel is not None and after.channel is None:
            self.voice_reaper.cancel_timer(guild.id)
            kicked_gp = self.players.get(guild.id)
            if kicked_gp and hasattr(kicked_gp, "update_voice_channel_status"):
                asyncio.create_task(kicked_gp.update_voice_channel_status("", channel=before.channel))
            async def _graceful_kicked_cleanup(target_guild: discord.Guild):
                await asyncio.sleep(5.0)
                if self._failover_lock.locked():
                    return
                gp = self.players.get(target_guild.id)
                if gp is None or gp.connect_lock.locked():
                    return
                vc_now = target_guild.voice_client
                if vc_now and gp.vc_is_connected(vc_now):
                    return
                if gp.voice_client is not None and not gp.vc_is_connected():
                    if hasattr(gp, "clear_panel_buttons"):
                        await gp.clear_panel_buttons()
                    gp.voice_client = None
                    gp.destroy()
                    if self.players.get(target_guild.id) is gp:
                        self.players.pop(target_guild.id, None)
            asyncio.create_task(_graceful_kicked_cleanup(guild))
            return

        if self.user and member.id == self.user.id and before.channel is not None and after.channel is not None and before.channel != after.channel:
            moved_gp = self.players.get(guild.id)
            if moved_gp and hasattr(moved_gp, "update_voice_channel_status"):
                asyncio.create_task(moved_gp.update_voice_channel_status("", channel=before.channel))
                if moved_gp.current:
                    status_text = moved_gp._format_voice_status("⏸️" if moved_gp.vc_is_paused() else "🎵", moved_gp.current.get("title"))
                    if status_text:
                        asyncio.create_task(moved_gp.update_voice_channel_status(status_text, channel=after.channel))

        async def _disconnect_cb(guild: discord.Guild):
            p = self.players.get(guild.id)
            if p:
                if self.players.get(guild.id) is p:
                    self.players.pop(guild.id, None)
                if hasattr(p, "clear_panel_buttons"):
                    await p.clear_panel_buttons()
                p.stop_current()
                await p.disconnect_voice()
                p.destroy()
            if self.players.get(guild.id) is None and guild.voice_client:
                try:
                    await guild.voice_client.disconnect(force=True)
                except Exception:
                    pass
                try:
                    if hasattr(guild.voice_client, "cleanup"):
                        guild.voice_client.cleanup()
                except Exception:
                    pass
        await self.voice_reaper.handle_voice_state_update(member, before, after, _disconnect_cb)

    async def on_wavelink_track_end(self, payload):
        player_vc = getattr(payload, "player", None)
        if not player_vc or not getattr(player_vc, "guild", None):
            return
        gp = self.players.get(player_vc.guild.id)
        if gp:
            gp.handle_lavalink_track_end(payload)

    async def on_wavelink_track_exception(self, payload):
        player_vc = getattr(payload, "player", None)
        if not player_vc or not getattr(player_vc, "guild", None):
            return
        gp = self.players.get(player_vc.guild.id)
        if gp:
            gp.handle_lavalink_track_exception(payload)

    async def on_wavelink_track_stuck(self, payload):
        player_vc = getattr(payload, "player", None)
        if not player_vc or not getattr(player_vc, "guild", None):
            return
        gp = self.players.get(player_vc.guild.id)
        if gp:
            gp.handle_lavalink_track_stuck(payload)

    async def on_wavelink_node_ready(self, payload):
        node = getattr(payload, "node", None)
        resumed = bool(getattr(payload, "resumed", False))
        uri = getattr(node, "uri", None) or self.wavelink_manager.node_uri
        nid = getattr(node, "identifier", "primary")
        print(f"[Lavalink] Node ready ([{nid}] {uri}, resumed={resumed})")
        self.wavelink_manager.mark_node_ready(nid, resumed)
        self.wavelink_manager._sync_primary_pointer()
        if hasattr(self, "audio_bridge") and self.audio_bridge and not self.audio_bridge.is_running:
            await self.audio_bridge.start()
        if not resumed and hasattr(self, "pot_manager") and self.pot_manager:
            self.pot_manager.invalidate_node(uri)
            self.pot_manager.trigger_refresh()
        if not resumed and node is not None and not getattr(self, "_hot_restart_requested", False):
            asyncio.create_task(self._recover_disconnected_players_to_node(node))

    async def on_wavelink_node_disconnected(self, payload):
        if getattr(self, "_hot_restart_requested", False) or self.is_closed():
            return
        dead_node = getattr(payload, "node", payload)
        nid = getattr(dead_node, "identifier", "?")
        uri = getattr(dead_node, "uri", "?")
        if hasattr(self, "pot_manager") and self.pot_manager and uri and uri != "?":
            self.pot_manager.invalidate_node(uri)
        self.wavelink_manager._sync_primary_pointer()
        standby = self.wavelink_manager.get_best_node()
        logging.getLogger("discord.player").warning(
            "[Lavalink] Node disconnected ([%s] %s); standby=%s",
            nid,
            uri,
            getattr(standby, "identifier", None),
        )
        if standby is not None and standby is not dead_node:
            asyncio.create_task(self._failover_players_from_node(dead_node, standby))
        else:
            asyncio.create_task(
                self.send_system_alert(
                    f"Lavalink Alert: Node `[{nid}]` disconnected and no standby node is available."
                )
            )

    async def _recover_disconnected_players_to_node(self, target_node):
        if wavelink is None or target_node is None:
            return
        async with self._failover_lock:
            if getattr(self, "_hot_restart_requested", False) or self.is_closed():
                return
            for gid, gp in list(self.players.items()):
                async with gp.connect_lock:
                    vc = gp.voice_client
                    if vc is None or not gp.is_lavalink_vc(vc):
                        continue
                    vc_node = getattr(vc, "node", None)
                    node_connected = (
                        vc_node is not None
                        and getattr(vc_node, "status", None) is wavelink.NodeStatus.CONNECTED
                    )
                    if node_connected and gp.vc_is_connected(vc):
                        continue
                    if not (gp.current or gp.queue or not getattr(gp, "auto_disconnect", True)):
                        continue
                    guild = self.get_guild(gid)
                    v_channel = getattr(vc, "channel", None)
                    if v_channel is None and guild and guild.me and guild.me.voice:
                        v_channel = guild.me.voice.channel
                    if v_channel is None:
                        continue

                    elapsed = gp.get_elapsed_seconds() if (gp.current and not gp.current.get("is_live")) else 0
                    cur_item = gp.current_meta or gp.current
                    try:
                        if hasattr(vc, "cleanup"):
                            vc.cleanup()
                    except Exception:
                        pass
                    if guild is not None:
                        try:
                            await guild.change_voice_state(channel=None)
                            await asyncio.sleep(0.4)
                        except Exception:
                            pass
                    try:
                        wl_cls = self.wavelink_manager.make_player_cls(target_node)
                        new_vc = await asyncio.wait_for(
                            v_channel.connect(cls=wl_cls, self_deaf=True, timeout=12.0, reconnect=True),
                            timeout=14.0,
                        )
                        gp.voice_client = new_vc
                    except Exception as exc:
                        if gp.voice_client is vc:
                            gp.voice_client = None
                        logging.getLogger("discord.player").warning(
                            "[Lavalink] Node reconnect recovery failed in guild %s: %s",
                            gid,
                            exc,
                        )
                        continue

                    if cur_item:
                        resume_item = dict(cur_item)
                        if elapsed > 0 and not resume_item.get("is_live"):
                            resume_item["start_offset"] = elapsed
                        resume_item["_is_resumed_segment"] = True
                        async with gp.lock:
                            gp.queue.insert(0, resume_item)
                    gp._active_playable_id = None
                    gp.play_next_event.set()
                    gp.queue_event.set()
                    if self.players.get(gid) is not gp:
                        self.players[gid] = gp
                    gp.ensure_audio_task()
                    logging.getLogger("discord.player").warning(
                        "[Lavalink] Recovered guild %s onto node [%s] (offset=%ss)",
                        gid,
                        getattr(target_node, "identifier", "?"),
                        elapsed,
                    )

    async def _failover_players_from_node(self, dead_node, standby_node):
        if wavelink is None or standby_node is None:
            return
        async with self._failover_lock:
            if getattr(self, "_hot_restart_requested", False) or self.is_closed():
                return
            dead_id = getattr(dead_node, "identifier", None)
            for gid, gp in list(self.players.items()):
                async with gp.connect_lock:
                    vc = gp.voice_client
                    if vc is None or not gp.is_lavalink_vc(vc):
                        continue
                    vc_node = getattr(vc, "node", None)
                    is_on_dead = (vc_node is dead_node) or (dead_id and getattr(vc_node, "identifier", None) == dead_id)
                    if not is_on_dead:
                        continue
                    if not (gp.current or gp.queue or not getattr(gp, "auto_disconnect", True)):
                        continue

                    guild = self.get_guild(gid)
                    v_channel = getattr(vc, "channel", None)
                    if v_channel is None and guild and guild.me and guild.me.voice:
                        v_channel = guild.me.voice.channel
                    if v_channel is None:
                        continue

                    elapsed = gp.get_elapsed_seconds() if (gp.vc_is_playing() or gp.vc_is_paused()) else 0
                    cur_item = gp.current_meta or gp.current
                    migrated = False
                    if SafeWavelinkPlayer is not None and hasattr(SafeWavelinkPlayer, "create_migrated"):
                        try:
                            gp.voice_client = await SafeWavelinkPlayer.create_migrated(self, v_channel, standby_node, vc)
                            migrated = True
                        except Exception as mig_exc:
                            logging.getLogger("discord.player").info(
                                "[Lavalink] Seamless migration fallback in guild %s: %s",
                                gid,
                                mig_exc,
                            )
                    if not migrated:
                        try:
                            if hasattr(vc, "cleanup"):
                                vc.cleanup()
                        except Exception:
                            pass
                        if guild is not None:
                            try:
                                await guild.change_voice_state(channel=None)
                                await asyncio.sleep(0.4)
                            except Exception:
                                pass
                        try:
                            wl_cls = self.wavelink_manager.make_player_cls(standby_node)
                            new_vc = await asyncio.wait_for(
                                v_channel.connect(cls=wl_cls, self_deaf=True, timeout=10.0, reconnect=True),
                                timeout=12.0,
                            )
                            gp.voice_client = new_vc
                        except Exception as exc:
                            gp.voice_client = None
                            logging.getLogger("discord.player").warning(
                                "[Lavalink] Standby failover connect failed in guild %s: %s",
                                gid,
                                exc,
                            )
                            continue

                    if cur_item:
                        resume_item = dict(cur_item)
                        if elapsed > 0 and not resume_item.get("is_live"):
                            resume_item["start_offset"] = elapsed
                        resume_item["_is_resumed_segment"] = True
                        async with gp.lock:
                            gp.queue.insert(0, resume_item)
                    gp._active_playable_id = None
                    gp.play_next_event.set()
                    gp.queue_event.set()
                    if self.players.get(gid) is not gp:
                        self.players[gid] = gp
                    gp.ensure_audio_task()
                    logging.getLogger("discord.player").warning(
                        "[Lavalink] Failed over guild %s from [%s] to standby [%s] (offset=%ss)",
                        gid,
                        dead_id,
                        getattr(standby_node, "identifier", "?"),
                        elapsed,
                    )

    def get_player(self, guild_id: int) -> GuildPlayer:
        if guild_id not in self.players:
            self.players[guild_id] = GuildPlayer(self, guild_id, self.resolver)
        return self.players[guild_id]

bot = MusicBot()

@bot.tree.interaction_check
async def global_command_rate_limit(interaction: discord.Interaction) -> bool:
    if interaction.type != discord.InteractionType.application_command:
        return True
    cmd_name = getattr(getattr(interaction, "command", None), "name", "")
    win = 2.5 if cmd_name == "play" else 2.0
    ok, remaining = bot.security_gateway.enforce_cooldown(
        interaction.user.id, action_type="command", window=win
    )
    if not ok:
        loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
        msg = bot.i18n.get("RATE_LIMITED", loc, time=f"{remaining:.1f}")
        await _safe_reply(interaction, content=msg, ephemeral=True)
        return False
    return True

@bot.command(name="sync")
@commands.is_owner()
async def sync(ctx: commands.Context, scope: str = "guild"):
    status_msg = await ctx.send("Syncing commands and clearing duplicate guild commands...")
    if bot.tree.translator is None:
        await bot.tree.set_translator(CommandTranslator())
    if scope.lower() == "all":
        cleared = await bot.cleanup_duplicate_guild_commands()
    elif ctx.guild:
        cleared = await bot.cleanup_duplicate_guild_commands([ctx.guild])
    else:
        cleared = 0
    global_synced = await bot.tree.sync()
    if SUPPORT_GUILD_ID:
        try:
            await bot.tree.sync(guild=discord.Object(id=SUPPORT_GUILD_ID))
        except Exception:
            pass
    global_cmds = sorted([c.to_dict(bot.tree) for c in bot.tree.get_commands()], key=lambda x: x.get("name", ""))
    guild_cmds = (
        sorted([c.to_dict(bot.tree) for c in bot.tree.get_commands(guild=discord.Object(id=SUPPORT_GUILD_ID))], key=lambda x: x.get("name", ""))
        if SUPPORT_GUILD_ID
        else []
    )
    hash_payload = json.dumps(
        {"v": "i18n_v5_schema", "loc": get_localization_hash(), "g": global_cmds, "s": guild_cmds},
        ensure_ascii=False,
        sort_keys=True,
    )
    curr_hash = hashlib.sha256(hash_payload.encode("utf-8")).hexdigest()
    try:
        with open(COMMANDS_HASH_FILE, "w", encoding="utf-8") as f:
            f.write(curr_hash)
    except Exception:
        pass
    await status_msg.edit(content=f"Synced {len(global_synced)} global commands; cleared duplicate guild commands in {cleared} guild(s).")

def check_voice_control_permission(interaction: discord.Interaction, player: Optional[GuildPlayer]) -> tuple[bool, Optional[str]]:
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    if player is None:
        return True, None
    if interaction.guild_id not in bot.guild_locales:
        player._detected_locale = loc
    if not player.voice_client or not player.voice_client.channel:
        return True, None
    vc = player.voice_client
    listeners = [m for m in vc.channel.members if not m.bot]
    channel_empty = bot.voice_reaper.is_channel_empty(vc.channel) if hasattr(bot, "voice_reaper") else (len(listeners) == 0)
    if channel_empty:
        if not getattr(player, "auto_disconnect", True):
            dj_ok, dj_role_id = _has_dj_permission(bot, interaction.guild, interaction.user, voice_channel=None)
            if not dj_ok and dj_role_id:
                return False, bot.i18n.get("CMD_DJROLE_REQUIRED", loc, role=f"<@&{dj_role_id}>")
        return True, None
    if not interaction.user.voice or interaction.user.voice.channel != vc.channel:
        msgs = {
            "zh_TW": "你必須與機器人在同一個語音頻道中才能執行此操作。",
            "zh_CN": "你必须与机器人在同一个语音频道中才能执行此操作。",
            "en_US": "You must be in the same voice channel as the bot to perform this action.",
            "ja_JP": "この操作を行うにはボットと同じボイスチャンネルにいる必要があります。"
        }
        return False, msgs.get(loc, "You must be in the same voice channel.")
    dj_ok, dj_role_id = _has_dj_permission(bot, interaction.guild, interaction.user, vc.channel)
    if not dj_ok and dj_role_id:
        return False, bot.i18n.get("CMD_DJROLE_REQUIRED", loc, role=f"<@&{dj_role_id}>")
    return True, None


_AUTOCOMPLETE_THROTTLE: Dict[int, tuple[float, list[str]]] = {}
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


async def play_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    raw = (current or "").strip()
    if not raw:
        return []
    if raw.startswith(("http://", "https://")) or bot.resolver.normalize_url_scheme(raw) != raw:
        return []
    clean = raw[:100]
    if len(clean) < 2 and not _has_cjk(clean):
        return [app_commands.Choice(name=clean, value=clean)]

    now_m = time.monotonic()
    last_entry = _AUTOCOMPLETE_THROTTLE.get(interaction.user.id)
    if last_entry is not None:
        last_t, last_items = last_entry
        if (now_m - last_t) < 0.35:
            merged: list[str] = [clean]
            seen = {clean.lower()}
            for item in last_items:
                s = item.strip()
                if s and s.lower() not in seen:
                    seen.add(s.lower())
                    merged.append(s)
                if len(merged) >= 8:
                    break
            return [app_commands.Choice(name=s[:100], value=s[:100]) for s in merged[:8]]

    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    suggestions: list[str] = []
    try:
        suggestions = await asyncio.wait_for(
            bot.resolver.get_search_suggestions(clean, locale=loc, limit=8),
            timeout=0.9,
        )
    except Exception:
        suggestions = []

    final_items: list[str] = [clean]
    seen = {clean.lower()}
    for item in suggestions:
        s = (item or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            final_items.append(s)
        if len(final_items) >= 8:
            break

    _AUTOCOMPLETE_THROTTLE[interaction.user.id] = (now_m, final_items)
    if len(_AUTOCOMPLETE_THROTTLE) > 5000:
        _AUTOCOMPLETE_THROTTLE.pop(next(iter(_AUTOCOMPLETE_THROTTLE)), None)
    return [app_commands.Choice(name=s[:100], value=s[:100]) for s in final_items[:8]]

@bot.tree.command(name="play", description=T("Play a song or playlist from title or URL", "cmd_play"))
@app_commands.guild_only()
@app_commands.describe(search=T("Track title or supported URL (YouTube, Spotify, StreetVoice, etc.)", "arg_search"))
@app_commands.autocomplete(search=play_autocomplete)
async def play(interaction: discord.Interaction, search: str):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))

    raw_search = search
    search = bot.security_gateway.sanitize_and_truncate(raw_search)
    if not search:
        return await interaction.response.send_message(bot.i18n.get("NO_AUDIO_FOUND", loc), ephemeral=True)

    search = bot.resolver.normalize_url_scheme(search)
    if not bot.security_gateway.is_url(search):
        extracted_url = bot.security_gateway.extract_embedded_url(raw_search)
        if extracted_url:
            search = bot.resolver.normalize_url_scheme(extracted_url)

    if bot.security_gateway.is_url(search):
        is_allowed, _ = bot.security_gateway.validate_url(search)
        if not is_allowed:
            return await interaction.response.send_message(bot.i18n.get("INVALID_URL_DOMAIN", loc), ephemeral=True)

    if not interaction.user.voice or not interaction.user.voice.channel:
        return await interaction.response.send_message(bot.i18n.get("JOIN_VOICE_FIRST", loc), ephemeral=True)

    voice_channel = interaction.user.voice.channel
    guild_me = interaction.guild.me
    if guild_me:
        perms = voice_channel.permissions_for(guild_me)
        if not perms.connect:
            return await interaction.response.send_message(bot.i18n.get("VOICE_NO_PERM_CONNECT", loc), ephemeral=True)
        if not perms.speak:
            return await interaction.response.send_message(bot.i18n.get("VOICE_NO_PERM_SPEAK", loc), ephemeral=True)
        if voice_channel.user_limit and len(voice_channel.members) >= voice_channel.user_limit and not perms.move_members:
            return await interaction.response.send_message(bot.i18n.get("VOICE_CHANNEL_FULL", loc), ephemeral=True)

    try:
        await interaction.response.defer()
    except (discord.NotFound, discord.HTTPException) as ex:
        if getattr(ex, "code", None) in (10062, 40060):
            return
        raise

    is_member, is_patron = await asyncio.gather(
        check_official_guild_membership(bot, interaction.user.id),
        bot.entitlement_manager.has_premium(interaction.user.id, interaction.guild_id),
    )
    if not is_member:
        embed = discord.Embed(
            title=bot.i18n.get("AUTH_REQUIRED_TITLE", loc),
            description=bot.i18n.get("AUTH_REQUIRED_DESC", loc, invite_url=SUPPORT_INVITE_URL, website_url=OFFICIAL_WEBSITE_URL, donate_url=DONATE_URL),
            color=0xe74c3c
        )
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label=bot.i18n.get("BTN_COMMUNITY", loc), url=SUPPORT_INVITE_URL, style=discord.ButtonStyle.link))
        view.add_item(discord.ui.Button(label=bot.i18n.get("BTN_WEBSITE", loc), url=OFFICIAL_WEBSITE_URL, style=discord.ButtonStyle.link))
        view.add_item(discord.ui.Button(label=bot.i18n.get("BTN_DONATE", loc), url=DONATE_URL, style=discord.ButtonStyle.link))
        return await interaction.followup.send(embed=embed, view=view)

    if BOT_REQUIRES_PREMIUM and not is_patron:
        embed = discord.Embed(
            title=bot.i18n.get("PATREON_TITLE", loc),
            description=bot.i18n.get("PATREON_SECONDARY_DESC", loc),
            color=0xf39c12,
        )
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label=bot.i18n.get("PATREON_BTN_LABEL", loc), url=PATREON_URL, style=discord.ButtonStyle.link))
        return await interaction.followup.send(embed=embed, view=view)

    player = bot.get_player(interaction.guild_id)
    if interaction.guild_id not in bot.guild_locales:
        player._detected_locale = loc
    player.current_text_channel = interaction.channel

    user_tracks = sum(1 for t in player.queue if t.get("requester_id") == interaction.user.id)
    quota_ok, quota_err = bot.security_gateway.check_queue_quota(len(player.queue), user_tracks, is_patron)
    if not quota_ok:
        if quota_err == "GUILD_QUEUE_FULL":
            return await interaction.followup.send(bot.i18n.get("SERVER_QUEUE_FULL", loc))
        limit_val = 200 if is_patron else 100
        return await interaction.followup.send(bot.i18n.get("USER_QUOTA_REACHED", loc, limit=limit_val))

    _timeout_excs = (asyncio.TimeoutError, TimeoutError) + ((wavelink.ChannelTimeoutException,) if wavelink is not None else ())

    async def _connect_vc(target_channel):
        if bot.wavelink_manager.is_connected() and wavelink is not None:
            wl_cls = bot.wavelink_manager.make_player_cls()
            return await target_channel.connect(cls=wl_cls, self_deaf=True, timeout=12.0, reconnect=True)
        return await target_channel.connect(self_deaf=True, timeout=12.0, reconnect=True)

    async def _reset_stale_voice(guild_obj, stale_vc=None):
        if stale_vc is not None:
            if player.voice_client is stale_vc:
                player.voice_client = None
            try:
                await stale_vc.disconnect(force=True)
            except Exception:
                pass
            try:
                if hasattr(stale_vc, "cleanup"):
                    stale_vc.cleanup()
            except Exception:
                pass
        if guild_obj is not None:
            try:
                await guild_obj.change_voice_state(channel=None)
            except Exception:
                pass

    async def _ensure_voice_connection():
        async with player.connect_lock:
            vc = interaction.guild.voice_client
            if vc and player.vc_is_connected(vc):
                player.voice_client = vc
                if vc.channel is not None and vc.channel != voice_channel:
                    listeners = [m for m in vc.channel.members if not m.bot]
                    if listeners:
                        raise RuntimeError("CHANNEL_OCCUPIED")
                    await vc.move_to(voice_channel)
                return

            if vc and not player.vc_is_connected(vc):
                await _reset_stale_voice(interaction.guild, vc)
                await asyncio.sleep(0.4)
            elif vc is None and interaction.guild and interaction.guild.me and interaction.guild.me.voice is not None:
                await _reset_stale_voice(interaction.guild, None)
                await asyncio.sleep(0.4)

            try:
                player.voice_client = await _connect_vc(voice_channel)
                return
            except discord.ClientException:
                vc = interaction.guild.voice_client
                if vc and player.vc_is_connected(vc):
                    player.voice_client = vc
                    if vc.channel is not None and vc.channel != voice_channel:
                        listeners = [m for m in vc.channel.members if not m.bot]
                        if listeners:
                            raise RuntimeError("CHANNEL_OCCUPIED")
                        await vc.move_to(voice_channel)
                    return
                await _reset_stale_voice(interaction.guild, vc)
                await asyncio.sleep(0.5)
                player.voice_client = await _connect_vc(voice_channel)
                return
            except _timeout_excs:
                stale_vc = interaction.guild.voice_client if interaction.guild else None
                await _reset_stale_voice(interaction.guild, stale_vc)
                await asyncio.sleep(0.6)
                player.voice_client = await _connect_vc(voice_channel)
                return

    async def _resolve_search():
        if bot.wavelink_manager.is_connected():
            fast_tracks = await player.fast_resolve_lavalink_query(search)
            if fast_tracks:
                return fast_tracks
            return await bot.resolver.resolve_metadata_batch(search, preload_stream=False)
        return await bot.resolver.resolve_metadata_batch(search, preload_stream=True)

    voice_task = asyncio.create_task(_ensure_voice_connection())
    resolve_task = asyncio.create_task(_resolve_search())

    try:
        await voice_task
    except _timeout_excs as e:
        resolve_task.cancel()
        logging.getLogger("discord.voice_state").warning(
            "Voice connection timed out in guild %s (%s): %s",
            interaction.guild_id,
            getattr(voice_channel, "name", voice_channel.id),
            e,
        )
        return await _safe_reply(interaction, content=bot.i18n.get("VOICE_CONNECT_TIMEOUT", loc), ephemeral=True)
    except Exception as e:
        resolve_task.cancel()
        if str(e) == "CHANNEL_OCCUPIED":
            msgs = {
                "zh_TW": "機器人目前正在其他語音頻道播放中，且該頻道尚有聽眾，無法切換語音頻道。",
                "zh_CN": "机器人目前正在其他语音频道播放中，且该频道尚有听众，无法切换语音频道。",
                "en_US": "The bot is currently playing in another channel with active listeners and cannot be moved.",
                "ja_JP": "ボットは現在他のチャンネルで再生中であり、リスナーがいるため移動できません。"
            }
            if SECONDARY_BOT_INVITE_URL.startswith("http"):
                view = discord.ui.View()
                view.add_item(
                    discord.ui.Button(
                        label=bot.i18n.get("INVITE_SECONDARY_BTN_LABEL", loc),
                        url=SECONDARY_BOT_INVITE_URL,
                        style=discord.ButtonStyle.link,
                    )
                )
                return await _safe_reply(interaction, content=msgs.get(loc, "Bot is playing in another channel with listeners."), view=view, ephemeral=False)
            return await _safe_reply(interaction, content=msgs.get(loc, "Bot is playing in another channel with listeners."), ephemeral=False)
        err_type = type(e).__name__
        err_body = str(e).strip()
        err_msg = f"{err_type}: {err_body}" if err_body else err_type
        logging.getLogger("discord.voice_state").error("Voice connection error: %s", err_msg, exc_info=True)
        return await _safe_reply(interaction, content=bot.i18n.get("CONNECT_FAIL", loc, error=err_msg or "Unknown error"), ephemeral=False)

    if bot.players.get(interaction.guild_id) is not player:
        bot.players[interaction.guild_id] = player

    try:
        tracks = await resolve_task
    except Exception as e:
        logging.getLogger("discord.resolver").error("Resolution error: %s", e, exc_info=True)
        tracks = []

    if not tracks:
        logging.getLogger("discord.resolver").error(f"Resolution returned empty list for search: {search}")
        if player.current is None and not player.queue and player.auto_disconnect:
            player.ensure_audio_task()
        return await _safe_reply(interaction, content=bot.i18n.get("NO_AUDIO_FOUND", loc), ephemeral=False)

    async with player.lock:
        current_len = len(player.queue)
        max_limit = 200 if is_patron else 100
        user_current = sum(1 for t in player.queue if t.get("requester_id") == interaction.user.id)
        user_remain = max(0, max_limit - user_current)
        guild_remain = max(0, 500 - current_len)
        allowance = min(user_remain, guild_remain)
        if allowance <= 0:
            if guild_remain <= 0:
                return await _safe_reply(interaction, content=bot.i18n.get("SERVER_QUEUE_FULL", loc), ephemeral=False)
            return await _safe_reply(interaction, content=bot.i18n.get("USER_QUOTA_REACHED", loc, limit=max_limit), ephemeral=False)

        tracks = tracks[:allowance]
        is_playing = (player.current is not None or bool(player.queue))
        player.reset_autoplay_breaker()
        for track in tracks:
            t_copy = dict(track)
            t_copy["requester_id"] = interaction.user.id
            t_copy["requester_name"] = interaction.user.display_name
            player.queue.append(t_copy)
        player.ensure_audio_task()
        if player.auto_disconnect and hasattr(bot, "voice_reaper") and player.voice_client and getattr(player.voice_client, "channel", None):
            if bot.voice_reaper.is_channel_empty(player.voice_client.channel):
                bot.voice_reaper.schedule_reap(interaction.guild, lambda g: player._reap_empty_guild(g))
        if is_playing and player.queue:
            if player.is_lavalink_vc():
                if len(player.queue) == 1:
                    asyncio.create_task(player._pre_resolve_lavalink_next(player.queue[0]))
            else:
                asyncio.create_task(player._preload_upcoming_track(player.queue[0]))

    if len(tracks) == 1:
        await _safe_reply(interaction, content=bot.i18n.get("ADDED_SINGLE", loc, title=tracks[0]['title']), ephemeral=False)
    else:
        await _safe_reply(interaction, content=bot.i18n.get("ADDED_BATCH", loc, count=len(tracks)), ephemeral=False)

async def _set_language_handler(interaction: discord.Interaction, lang: app_commands.Choice[str]):
    if interaction.guild_id is None:
        return
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    if not await _safe_defer(interaction, ephemeral=False):
        return
    perms = getattr(interaction.user, "guild_permissions", None)
    is_admin = bool(perms and (perms.administrator or perms.manage_guild))
    is_owner = await bot.is_owner(interaction.user)
    if not is_admin and not is_owner:
        denied = {
            "zh_TW": "❌ 只有伺服器管理員（`管理伺服器` 權限）可以變更顯示語言。",
            "zh_CN": "❌ 只有服务器管理员（`管理服务器` 权限）可以变更显示语言。",
            "en_US": "❌ Only server administrators (`Manage Server`) can change the server language.",
            "ja_JP": "❌ サーバー言語の変更はサーバー管理者（サーバー管理権限）のみ実行できます。",
        }
        return await _safe_reply(interaction, content=denied.get(loc, denied["en_US"]), ephemeral=True)
    bot.set_guild_locale(interaction.guild_id, lang.value)
    msg = bot.i18n.get("LANG_SWITCHED", lang.value)
    player = bot.players.get(interaction.guild_id)
    if player is not None:
        player._detected_locale = lang.value
    await _safe_reply(interaction, content=msg, ephemeral=False)
    if player is not None:
        await player.update_panel_inplace(force=True)

@bot.tree.command(name="language", description=T("Set the server display language", "cmd_language"))
@app_commands.guild_only()
@app_commands.describe(lang=T("Language to apply for this server", "arg_lang"))
@app_commands.choices(lang=[
    app_commands.Choice(name=T("Traditional Chinese", "choice_lang_zh_tw"), value="zh_TW"),
    app_commands.Choice(name=T("Simplified Chinese", "choice_lang_zh_cn"), value="zh_CN"),
    app_commands.Choice(name=T("English (US)", "choice_lang_en_us"), value="en_US"),
    app_commands.Choice(name=T("Japanese", "choice_lang_ja_jp"), value="ja_JP"),
])
@app_commands.default_permissions(manage_guild=True)
async def language(interaction: discord.Interaction, lang: app_commands.Choice[str]):
    await _set_language_handler(interaction, lang)

@bot.tree.command(name="lg", description=T("Set the server display language (short alias)", "cmd_lg"))
@app_commands.guild_only()
@app_commands.describe(lang=T("Language to apply for this server", "arg_lang"))
@app_commands.choices(lang=[
    app_commands.Choice(name=T("Traditional Chinese", "choice_lang_zh_tw"), value="zh_TW"),
    app_commands.Choice(name=T("Simplified Chinese", "choice_lang_zh_cn"), value="zh_CN"),
    app_commands.Choice(name=T("English (US)", "choice_lang_en_us"), value="en_US"),
    app_commands.Choice(name=T("Japanese", "choice_lang_ja_jp"), value="ja_JP"),
])
@app_commands.default_permissions(manage_guild=True)
async def lg(interaction: discord.Interaction, lang: app_commands.Choice[str]):
    await _set_language_handler(interaction, lang)

@bot.tree.command(name="previous", description=T("Play the previous track", "cmd_previous"))
@app_commands.guild_only()
async def previous(interaction: discord.Interaction):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player or not player.voice_client:
        return await interaction.response.send_message(bot.i18n.get("CMD_NO_TRACK", loc), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)
    await player.play_previous(interaction)

@bot.tree.command(name="seek", description=T("Seek to a timestamp in the current track", "cmd_seek"))
@app_commands.guild_only()
@app_commands.describe(timestamp=T("Target timestamp, e.g. 1:30 or 90", "arg_timestamp"))
async def seek(interaction: discord.Interaction, timestamp: str):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player or not player.current:
        return await interaction.response.send_message(bot.i18n.get("CMD_NO_TRACK", loc), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)
    if not player.can_seek():
        live_msgs = {
            "zh_TW": "目前串流不支援進度跳轉。",
            "zh_CN": "当前流不支持进度跳转。",
            "en_US": "This stream cannot be seeked.",
            "ja_JP": "このストリームはシークできません。",
        }
        return await interaction.response.send_message(live_msgs.get(loc, "Live stream."), ephemeral=True)

    ts = (timestamp or "").strip()
    seconds = 0
    if ":" in ts:
        parts = [p.strip() for p in ts.split(":")]
        if not all(p.isdigit() for p in parts):
            return await interaction.response.send_message(bot.i18n.get("CMD_INVALID_TIMESTAMP", loc), ephemeral=True)
        nums = [int(p) for p in parts]
        if len(nums) == 2:
            if nums[1] >= 60:
                return await interaction.response.send_message(bot.i18n.get("CMD_INVALID_TIMESTAMP", loc), ephemeral=True)
            seconds = nums[0] * 60 + nums[1]
        elif len(nums) == 3:
            if nums[1] >= 60 or nums[2] >= 60:
                return await interaction.response.send_message(bot.i18n.get("CMD_INVALID_TIMESTAMP", loc), ephemeral=True)
            seconds = nums[0] * 3600 + nums[1] * 60 + nums[2]
        else:
            return await interaction.response.send_message(bot.i18n.get("CMD_INVALID_TIMESTAMP", loc), ephemeral=True)
    else:
        if not ts.isdigit():
            return await interaction.response.send_message(bot.i18n.get("CMD_INVALID_SECONDS", loc), ephemeral=True)
        seconds = int(ts)

    dur = int(player.current.get("duration") or 0)
    if dur <= 0 or dur > 86400 * 30:
        dur = 0
    if dur > 0:
        seconds = min(seconds, max(0, dur - 1))
    seconds = max(0, seconds)
    try:
        await interaction.response.defer()
    except (discord.NotFound, discord.HTTPException):
        return
    ok = await player.seek(seconds)
    if not ok:
        return await _safe_reply(interaction, content=bot.i18n.get("CMD_NOT_PLAYING", loc), ephemeral=True)
    await _safe_reply(
        interaction,
        content=bot.i18n.get("CMD_SEEKED", loc, timestamp=_format_np_ts(seconds)),
        ephemeral=False,
    )

@bot.tree.command(name="autoleave", description=T("Toggle auto-disconnect / 24/7 stay mode", "cmd_autoleave"))
@app_commands.guild_only()
@app_commands.describe(mode=T("Optional: turn auto-leave on or off (leave blank to toggle)", "arg_autoleave_mode"))
@app_commands.choices(mode=[
    app_commands.Choice(name=T("On", "choice_on"), value="on"),
    app_commands.Choice(name=T("Off", "choice_off"), value="off"),
])
async def autoleave(interaction: discord.Interaction, mode: Optional[app_commands.Choice[str]] = None):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player or not player.voice_client:
        return await interaction.response.send_message(bot.i18n.get("CMD_NO_TRACK", loc), ephemeral=True)
    if interaction.guild_id not in bot.guild_locales:
        player._detected_locale = loc
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)
    target_auto_disconnect = (mode.value == "on") if mode is not None else (not player.auto_disconnect)
    try:
        await interaction.response.defer()
    except (discord.NotFound, discord.HTTPException):
        return
    if not target_auto_disconnect:
        is_patron = await bot.entitlement_manager.can_use_247(interaction.user.id, interaction.guild_id)
        if not is_patron:
            embed = discord.Embed(
                title=bot.i18n.get("PATREON_TITLE", loc),
                description=bot.i18n.get("PATREON_247_DESC", loc),
                color=0xf39c12
            )
            view = discord.ui.View()
            view.add_item(discord.ui.Button(label=bot.i18n.get("PATREON_BTN_LABEL", loc), url=PATREON_URL, style=discord.ButtonStyle.link))
            return await _safe_reply(interaction, embed=embed, view=view, ephemeral=True)
    player.auto_disconnect = target_auto_disconnect
    player.mode_247_enabled_by = interaction.user.id if not player.auto_disconnect else None
    if not player.auto_disconnect and hasattr(bot, "voice_reaper"):
        bot.voice_reaper.cancel_timer(interaction.guild_id)
    elif player.auto_disconnect and getattr(player.voice_client, "channel", None) and hasattr(bot, "voice_reaper"):
        if bot.voice_reaper.is_channel_empty(player.voice_client.channel):
            bot.voice_reaper.schedule_reap(interaction.guild, lambda g: player._reap_empty_guild(g))
    status = bot.i18n.get("STATUS_ON", loc) if player.auto_disconnect else bot.i18n.get("MODE_OFF", loc)
    auto_leave_label = bot.i18n.get("PANEL_AUTODISCONNECT", loc)
    await _safe_reply(interaction, content=f"{auto_leave_label}: {status}", ephemeral=False)
    await player.update_panel_inplace(force=True)

@bot.tree.command(name="skip", description=T("Skip the current track (supports voting)", "cmd_skip"))
@app_commands.guild_only()
async def skip(interaction: discord.Interaction):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player:
        return await interaction.response.send_message(bot.i18n.get("CMD_NO_TRACK", loc), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)
    await player.process_skip(interaction)

@bot.tree.command(name="skipto", description=T("Jump to a specific track number in the queue", "cmd_skipto"))
@app_commands.guild_only()
@app_commands.describe(index=T("Queue track number (starting from 1)", "arg_index"))
async def skipto(interaction: discord.Interaction, index: int):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player:
        return await interaction.response.send_message(bot.i18n.get("CMD_NO_TRACK", loc), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)

    if not await _safe_defer(interaction, ephemeral=False):
        return

    vc_ch = getattr(player.voice_client, "channel", None) if player.voice_client else None
    listeners = [m for m in vc_ch.members if not m.bot] if vc_ch else []
    if len(listeners) > 1:
        user_perms = getattr(interaction.user, "guild_permissions", None)
        is_admin = bool(user_perms and (user_perms.manage_guild or user_perms.administrator))
        is_owner = (interaction.user.id == getattr(bot, "owner_id", None)) or (interaction.user.id in (getattr(bot, "owner_ids", None) or ()))
        settings = bot.get_guild_settings(interaction.guild_id)
        dj_id = int(settings.get("dj_role_id") or 0)
        is_dj = bool(dj_id > 0 and any(r.id == dj_id for r in (getattr(interaction.user, "roles", ()) or ())))
        is_requester = bool(player.current_meta and interaction.user.id == player.current_meta.get("requester_id"))
        if not (is_admin or is_owner or is_dj or is_requester):
            try:
                is_owner = await bot.is_owner(interaction.user)
            except Exception:
                is_owner = False
        if not (is_admin or is_owner or is_dj or is_requester):
            denied_msgs = {
                "zh_TW": "多人收聽時，僅管理員、DJ 身分組或當前曲目點播者可直接使用跳轉指令。",
                "zh_CN": "多人收听时，仅管理员、DJ 身份组或当前曲目点播者可直接使用跳转指令。",
                "en_US": "When multiple listeners are present, only admins, DJ role members, or the track requester can use /skipto.",
                "ja_JP": "複数人がリスニング中は、管理者・DJ・リクエスト者のみ /skipto を使用できます。",
            }
            return await _safe_reply(interaction, content=denied_msgs.get(loc, "Permission denied."), ephemeral=True)

    async with player.lock:
        if not player.queue or index < 1 or index > len(player.queue):
            return await _safe_reply(interaction, content=bot.i18n.get("CMD_INVALID_INDEX", loc), ephemeral=True)
        del player.queue[:index - 1]
        if player.loop_mode == "single":
            player.loop_mode = "off"
        player.stop_current()
    player.ensure_audio_task()
    await _safe_reply(interaction, content=bot.i18n.get("CMD_SKIPPED_TO", loc, index=index), ephemeral=False)

@bot.tree.command(name="pause", description=T("Pause playback", "cmd_pause"))
@app_commands.guild_only()
async def pause(interaction: discord.Interaction):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player:
        return await interaction.response.send_message(bot.i18n.get("CMD_NOT_PLAYING", loc), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)
    try:
        await interaction.response.defer()
    except (discord.NotFound, discord.HTTPException):
        return
    if await player.pause_async():
        await _safe_reply(interaction, content=bot.i18n.get("CMD_PAUSED", loc), ephemeral=False)
        await player.update_panel_inplace(force=True)
    else:
        await _safe_reply(interaction, content=bot.i18n.get("CMD_NOT_PLAYING", loc), ephemeral=True)

@bot.tree.command(name="resume", description=T("Resume playback", "cmd_resume"))
@app_commands.guild_only()
async def resume(interaction: discord.Interaction):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player:
        return await interaction.response.send_message(bot.i18n.get("CMD_NOT_PAUSED", loc), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)
    try:
        await interaction.response.defer()
    except (discord.NotFound, discord.HTTPException):
        return
    if await player.resume_async():
        await _safe_reply(interaction, content=bot.i18n.get("CMD_RESUMED", loc), ephemeral=False)
        await player.update_panel_inplace(force=True)
    else:
        await _safe_reply(interaction, content=bot.i18n.get("CMD_NOT_PAUSED", loc), ephemeral=True)

@bot.tree.command(name="stop", description=T("Stop playback, clear the queue, and disconnect", "cmd_stop"))
@app_commands.guild_only()
async def stop(interaction: discord.Interaction):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player:
        g_vc = interaction.guild.voice_client if interaction.guild else None
        if g_vc:
            g_ch = getattr(g_vc, "channel", None)
            if g_ch is not None:
                listeners = [m for m in g_ch.members if not m.bot]
                if listeners and (not interaction.user.voice or interaction.user.voice.channel != g_ch):
                    same_msgs = {
                        "zh_TW": "你必須與機器人在同一個語音頻道中才能執行此操作。",
                        "zh_CN": "你必须与机器人在同一个语音频道中才能执行此操作。",
                        "en_US": "You must be in the same voice channel as the bot to perform this action.",
                        "ja_JP": "この操作を行うにはボットと同じボイスチャンネルにいる必要があります。",
                    }
                    return await interaction.response.send_message(same_msgs.get(loc, same_msgs["en_US"]), ephemeral=True)
                dj_ok, dj_role_id = _has_dj_permission(bot, interaction.guild, interaction.user, g_ch)
                if not dj_ok and dj_role_id:
                    return await interaction.response.send_message(bot.i18n.get("CMD_DJROLE_REQUIRED", loc, role=f"<@&{dj_role_id}>"), ephemeral=True)
            try:
                await interaction.response.defer()
            except (discord.NotFound, discord.HTTPException):
                return
            try:
                await g_vc.disconnect(force=True)
            except Exception:
                pass
            return await interaction.followup.send(bot.i18n.get("CMD_STOPPED", loc))
        return await interaction.response.send_message(bot.i18n.get("CMD_NOT_PLAYING", loc), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await _safe_reply(interaction, content=err_msg, ephemeral=True)
    await _safe_reply(interaction, content=bot.i18n.get("CMD_STOPPED", loc), ephemeral=False)
    async with player.lock:
        player.autoplay = False
        player.loop_mode = "off"
        player.current = None
        player.current_meta = None
        player.stop_ticker()
        player.destroy()
    await player.clear_panel_buttons()
    await player.disconnect_voice()
    if bot.players.get(interaction.guild_id) is player:
        bot.players.pop(interaction.guild_id, None)
    if bot.players.get(interaction.guild_id) is None:
        g_vc = interaction.guild.voice_client if interaction.guild else None
        if g_vc:
            try:
                await g_vc.disconnect(force=True)
            except Exception:
                pass

@bot.tree.command(name="queue", description=T("View the current playback queue", "cmd_queue"))
@app_commands.guild_only()
async def queue(interaction: discord.Interaction):
    player = bot.players.get(interaction.guild_id)
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    if player is not None and interaction.guild_id not in bot.guild_locales:
        player._detected_locale = loc
    paginator = QueuePaginator(player.queue if player else [], player.current if player else None, locale=loc)
    await interaction.response.send_message(embed=paginator.make_embed(), view=paginator)
    try:
        paginator.message = await interaction.original_response()
    except Exception:
        pass

def _format_np_ts(seconds: int) -> str:
    sec = max(0, int(seconds))
    if sec >= 3600:
        return f"{sec // 3600}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"
    return f"{sec // 60:02d}:{sec % 60:02d}"


def _build_nowplaying_embed(player: GuildPlayer, loc: str) -> discord.Embed:
    curr = player.current or {}
    is_paused = player.vc_is_paused() if hasattr(player, "vc_is_paused") else False
    safe_title = str(curr.get("title") or "Unknown").replace("[", "\\[").replace("]", "\\]")
    web_url = str(curr.get("webpage_url") or "")
    desc = f"[{safe_title}]({web_url})" if web_url.startswith("http") else safe_title
    embed = discord.Embed(
        title=bot.i18n.get("PANEL_TITLE_PAUSED" if is_paused else "PANEL_TITLE", loc),
        description=desc[:4000],
        color=0xf39c12 if is_paused else 0x3498db,
    )
    thumb = curr.get("thumbnail") or ""
    if thumb.startswith("http"):
        embed.set_thumbnail(url=thumb)

    elapsed = player.get_elapsed_seconds()
    dur_sec = int(curr.get("duration") or 0)
    if dur_sec <= 0 or dur_sec > 86400 * 30:
        dur_sec = 0
    icon = "⏸️" if is_paused else "▶️"
    if curr.get("is_live"):
        progress_val = f"🔴 **{bot.i18n.get('PANEL_LIVE', loc)}** • `{_format_np_ts(elapsed)}`"
    elif dur_sec > 0:
        clamped = min(max(0, elapsed), dur_sec)
        bar_len = 14
        knob = min(bar_len - 1, int((clamped / dur_sec) * bar_len))
        bar = "━" * knob + "🔘" + "─" * (bar_len - 1 - knob)
        pct = min(100, int((clamped / dur_sec) * 100))
        progress_val = f"{icon} `{bar}` `{_format_np_ts(clamped)} / {_format_np_ts(dur_sec)}` ({pct}%)"
    else:
        progress_val = f"{icon} `{_format_np_ts(elapsed)} / --:--`"

    embed.add_field(name=bot.i18n.get("PANEL_PROGRESS", loc), value=progress_val, inline=False)
    embed.add_field(name=bot.i18n.get("PANEL_UPLOADER", loc), value=(curr.get("uploader") or "Unknown")[:1024], inline=True)
    embed.add_field(name=bot.i18n.get("PANEL_VOLUME", loc), value=f"{int(player.volume * 100)}%", inline=True)
    embed.add_field(name=bot.i18n.get("PANEL_QUEUE", loc), value=f"{len(player.queue)}", inline=True)

    loop_labels = {"off": bot.i18n.get("MODE_OFF", loc), "single": bot.i18n.get("MODE_SINGLE", loc), "queue": bot.i18n.get("MODE_QUEUE", loc)}
    footer_parts = []
    if player.current_meta and "requester_name" in player.current_meta:
        footer_parts.append(bot.i18n.get("PANEL_REQUESTER", loc, user=player.current_meta.get("requester_name", "Unknown")))
    footer_parts.append(f"{bot.i18n.get('PANEL_LOOP', loc)}: {loop_labels.get(player.loop_mode, 'Off')}")
    embed.set_footer(text=" • ".join(footer_parts)[:2048])
    return embed


class NowPlayingView(discord.ui.View):
    def __init__(self, guild_id: int, loc: str):
        super().__init__(timeout=300.0)
        self.guild_id = guild_id
        self.loc = loc
        self.message: Optional[discord.Message] = None
        self.refresh_btn.label = bot.i18n.get("BTN_REFRESH", loc)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        if isinstance(error, (discord.NotFound, discord.HTTPException)) and _is_benign_discord_error(error):
            return
        await super().on_error(interaction, error, item)

    @discord.ui.button(emoji="🔄", style=discord.ButtonStyle.secondary)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
        ok, remaining = bot.security_gateway.enforce_cooldown(interaction.user.id, action_type="np_refresh", window=1.5)
        if not ok:
            return await _safe_reply(
                interaction,
                content=bot.i18n.get("RATE_LIMITED", loc, time=f"{remaining:.1f}"),
                ephemeral=True,
            )
        player = bot.players.get(self.guild_id)
        if not player or not player.current:
            self.stop()
            return await _safe_reply(
                interaction,
                content=bot.i18n.get("CMD_NO_TRACK", loc),
                embed=None,
                view=None,
                edit=True,
            )
        self.loc = loc
        self.refresh_btn.label = bot.i18n.get("BTN_REFRESH", loc)
        embed = _build_nowplaying_embed(player, loc)
        await _safe_reply(interaction, embed=embed, view=self, edit=True)

    async def on_timeout(self):
        for item in self.children:
            if hasattr(item, "disabled"):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except (discord.HTTPException, discord.NotFound):
                pass


async def _handle_nowplaying(interaction: discord.Interaction):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player or not player.current:
        return await interaction.response.send_message(bot.i18n.get("CMD_NO_TRACK", loc), ephemeral=True)
    if interaction.guild_id not in bot.guild_locales:
        player._detected_locale = loc
    embed = _build_nowplaying_embed(player, loc)
    view = NowPlayingView(interaction.guild_id, loc)
    await interaction.response.send_message(embed=embed, view=view)
    try:
        view.message = await interaction.original_response()
    except Exception:
        pass


@bot.tree.command(name="nowplaying", description=T("Show playback progress and details for the current track", "cmd_nowplaying"))
@app_commands.guild_only()
async def nowplaying(interaction: discord.Interaction):
    await _handle_nowplaying(interaction)


@bot.tree.command(name="np", description=T("Show playback progress for the current track (short alias)", "cmd_np"))
@app_commands.guild_only()
async def np(interaction: discord.Interaction):
    await _handle_nowplaying(interaction)

@bot.tree.command(name="lyrics", description=T("View lyrics for the current track or a song query", "cmd_lyrics"))
@app_commands.describe(
    query=T("Optional: song title to search", "arg_query"),
    artist=T("Optional: artist name for more accurate matching", "arg_lyrics_artist"),
)
async def lyrics(interaction: discord.Interaction, query: Optional[str] = None, artist: Optional[str] = None):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id) if interaction.guild_id is not None else None
    if player is not None and interaction.guild_id not in bot.guild_locales:
        player._detected_locale = loc
    search_duration = 0
    if query and query.strip():
        search_title = bot.security_gateway.sanitize_and_truncate(query)[:150]
        search_artist = bot.security_gateway.sanitize_and_truncate(artist)[:100] if artist else ""
    else:
        if player is None or (not player.current and not player.current_meta):
            return await interaction.response.send_message(bot.i18n.get("LYRICS_NO_TRACK", loc), ephemeral=True)
        meta = player.current_meta or {}
        curr = player.current or {}
        search_title = meta.get("track_name") or curr.get("title") or meta.get("title") or ""
        raw_art = bot.security_gateway.sanitize_and_truncate(artist)[:100] if artist else ""
        search_artist = raw_art or meta.get("artist_name") or curr.get("uploader") or meta.get("uploader") or ""
        if search_artist in ("Unknown", "YouTube", "StreetVoice", "Bilibili", "SoundCloud"):
            search_artist = ""
        search_duration = int(curr.get("duration") or meta.get("duration") or 0)
    if not await _safe_defer(interaction, ephemeral=False):
        return
    res = await bot.resolver.get_lyrics_with_meta(search_title, search_artist, duration=search_duration)
    if not res or not res.get("lyrics"):
        return await _safe_reply(interaction, content=bot.i18n.get("LYRICS_NOT_FOUND", loc, title=search_title[:150]), ephemeral=False)
    text = res["lyrics"]
    matched_artist = res.get("matched_artist") or "Unknown"
    matched_track = res.get("matched_title") or search_title
    prefix = ""
    if res.get("confidence") == "uncertain":
        prefix = f"> {bot.i18n.get('LYRICS_UNCERTAIN_NOTE', loc, artist=matched_artist, track=matched_track)}\n\n"
    max_body = max(500, 3950 - len(prefix))
    body = text if len(text) <= max_body else text[: max_body - 3] + "..."
    embed = discord.Embed(
        title=bot.i18n.get("LYRICS_TITLE", loc, title=matched_track or search_title)[:256],
        description=f"{prefix}{body}",
        color=0xf39c12 if res.get("confidence") == "uncertain" else 0x3498db,
    )
    embed.set_footer(text=bot.i18n.get("LYRICS_FOOTER_MATCHED", loc, artist=matched_artist, track=matched_track)[:2048])
    await _safe_reply(interaction, embed=embed, ephemeral=False)

@bot.tree.command(name="volume", description=T("Adjust playback volume percentage (1 - 200)", "cmd_volume"))
@app_commands.guild_only()
@app_commands.describe(level=T("Volume percentage (1 - 200)", "arg_level"))
async def volume(interaction: discord.Interaction, level: int):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    if level < 1 or level > 200:
        return await _safe_reply(interaction, content=bot.i18n.get("CMD_VOLUME_RANGE", loc), ephemeral=True)
    player = bot.players.get(interaction.guild_id)
    if not player:
        dj_ok, dj_role_id = _has_dj_permission(bot, interaction.guild, interaction.user, voice_channel=None)
        if not dj_ok and dj_role_id:
            return await _safe_reply(interaction, content=bot.i18n.get("CMD_DJROLE_REQUIRED", loc, role=f"<@&{dj_role_id}>"), ephemeral=True)
        perms = getattr(interaction.user, "guild_permissions", None)
        is_admin = bool(perms and (perms.administrator or perms.manage_guild))
        if not is_admin and not dj_role_id:
            owner_id = getattr(bot, "owner_id", None)
            owner_ids = getattr(bot, "owner_ids", None)
            if owner_id is not None:
                is_owner = (interaction.user.id == owner_id)
            elif owner_ids:
                is_owner = (interaction.user.id in owner_ids)
            else:
                if not await _safe_defer(interaction, ephemeral=False):
                    return
                is_owner = await bot.is_owner(interaction.user)
            if not is_owner:
                denied_vol = {
                    "zh_TW": "❌ 未播放時僅伺服器管理員（或 DJ 身分組）可變更預設音量。",
                    "zh_CN": "❌ 未播放时仅服务器管理员（或 DJ 身份组）可变更默认音量。",
                    "en_US": "❌ When nothing is playing, only admins (or DJ role) can change the saved server volume.",
                    "ja_JP": "❌ 未再生時は管理者（または DJ ロール）のみサーバー音量を変更できます。",
                }
                return await _safe_reply(interaction, content=denied_vol.get(loc, denied_vol["en_US"]), ephemeral=True)
        if not await _safe_defer(interaction, ephemeral=False):
            return
        bot.update_guild_setting(interaction.guild_id, volume=level / 100.0)
        return await _safe_reply(interaction, content=bot.i18n.get("CMD_VOLUME_SET", loc, level=level), ephemeral=False)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await _safe_reply(interaction, content=err_msg, ephemeral=True)
    if not await _safe_defer(interaction, ephemeral=False):
        return
    await player.set_volume(level / 100.0)
    await _safe_reply(interaction, content=bot.i18n.get("CMD_VOLUME_SET", loc, level=level), ephemeral=False)
    await player.update_panel_inplace(force=True)

@bot.tree.command(name="equalizer", description=T("Switch EQ preset (slight delay on switch)", "cmd_equalizer"))
@app_commands.guild_only()
@app_commands.describe(preset=T("Choose an audio equalizer preset", "arg_preset"))
@app_commands.choices(preset=[
    app_commands.Choice(name=T("Off", "choice_eq_flat"), value="flat"),
    app_commands.Choice(name=T("Bass", "choice_eq_bass"), value="bass"),
    app_commands.Choice(name=T("Vocal", "choice_eq_vocal"), value="vocal"),
    app_commands.Choice(name=T("Treble", "choice_eq_treble"), value="treble"),
])
async def equalizer(interaction: discord.Interaction, preset: app_commands.Choice[str]):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player or not player.voice_client:
        return await _safe_reply(interaction, content=bot.i18n.get("CMD_NO_TRACK", loc), ephemeral=True)
    if interaction.guild_id not in bot.guild_locales:
        player._detected_locale = loc
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await _safe_reply(interaction, content=err_msg, ephemeral=True)
    if not await _safe_defer(interaction, ephemeral=True):
        return
    if preset.value != "flat":
        is_patron = await bot.entitlement_manager.can_use_equalizer(interaction.user.id, interaction.guild_id)
        if not is_patron:
            embed = discord.Embed(
                title=bot.i18n.get("PATREON_TITLE", loc),
                description=bot.i18n.get("PATREON_EQ_DESC", loc),
                color=0xf39c12
            )
            view = discord.ui.View()
            view.add_item(discord.ui.Button(label=bot.i18n.get("PATREON_BTN_LABEL", loc), url=PATREON_URL, style=discord.ButtonStyle.link))
            return await _safe_reply(interaction, embed=embed, view=view, ephemeral=True)
    player.eq_enabled_by = interaction.user.id if preset.value != "flat" else None
    await player.set_eq(preset.value)
    eq_label = EQ_LABELS.get(loc, EQ_LABELS["zh_TW"]).get(preset.value, str(preset.name))
    await _safe_reply(interaction, content=bot.i18n.get("CMD_EQ_SET", loc, label=eq_label), ephemeral=True)


@bot.tree.command(name="filter", description=T("Apply real-time DSP audio effect filter (Premium)", "cmd_filter"))
@app_commands.guild_only()
@app_commands.describe(preset=T("Select audio effect filter", "arg_filter_preset"))
@app_commands.choices(preset=[
    app_commands.Choice(name=T("Off", "choice_filter_off"), value="off"),
    app_commands.Choice(name=T("Nightcore", "choice_filter_nightcore"), value="nightcore"),
    app_commands.Choice(name=T("8D Audio", "choice_filter_8d"), value="8d"),
    app_commands.Choice(name=T("Vaporwave", "choice_filter_vaporwave"), value="vaporwave"),
    app_commands.Choice(name=T("Karaoke", "choice_filter_karaoke"), value="karaoke"),
    app_commands.Choice(name=T("Soft Low-Pass", "choice_filter_lowpass"), value="lowpass"),
])
async def filter_cmd(interaction: discord.Interaction, preset: app_commands.Choice[str]):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player or not player.voice_client:
        return await _safe_reply(interaction, content=bot.i18n.get("CMD_NO_TRACK", loc), ephemeral=True)
    if not player.is_lavalink_vc():
        return await _safe_reply(interaction, content=bot.i18n.get("CMD_FILTER_LAVALINK_ONLY", loc), ephemeral=True)
    if interaction.guild_id not in bot.guild_locales:
        player._detected_locale = loc
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await _safe_reply(interaction, content=err_msg, ephemeral=True)
    if not await _safe_defer(interaction, ephemeral=True):
        return
    if preset.value != "off":
        has_vip = await bot.entitlement_manager.can_use_filter(interaction.user.id, interaction.guild_id)
        if not has_vip:
            embed = discord.Embed(
                title=bot.i18n.get("PATREON_TITLE", loc),
                description=bot.i18n.get("PATREON_FILTER_DESC", loc),
                color=0xf39c12,
            )
            view = discord.ui.View()
            view.add_item(discord.ui.Button(label=bot.i18n.get("PATREON_BTN_LABEL", loc), url=PATREON_URL, style=discord.ButtonStyle.link))
            return await _safe_reply(interaction, embed=embed, view=view, ephemeral=True)
    player.filter_enabled_by = interaction.user.id if preset.value != "off" else None
    await player.set_filter(preset.value)
    flt_label = FILTER_LABELS.get(loc, FILTER_LABELS["zh_TW"]).get(preset.value, str(preset.name))
    await _safe_reply(interaction, content=bot.i18n.get("CMD_FILTER_SET", loc, label=flt_label), ephemeral=True)


@bot.tree.command(name="premium", description=T("Manage Patreon VIP server slots and check status", "cmd_premium"))
@app_commands.guild_only()
@app_commands.describe(action=T("Action: status, activate server VIP, or deactivate", "arg_premium_action"))
@app_commands.choices(action=[
    app_commands.Choice(name=T("Status", "choice_premium_status"), value="status"),
    app_commands.Choice(name=T("Activate", "choice_premium_activate"), value="activate"),
    app_commands.Choice(name=T("Deactivate", "choice_premium_deactivate"), value="deactivate"),
])
async def premium_cmd(interaction: discord.Interaction, action: Optional[app_commands.Choice[str]] = None):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    act = action.value if action is not None else "status"
    try:
        await interaction.response.defer(ephemeral=True)
    except (discord.NotFound, discord.HTTPException):
        return

    ent = bot.entitlement_manager
    uid = interaction.user.id
    gid = interaction.guild_id
    gname = interaction.guild.name if interaction.guild else str(gid)

    if act == "activate":
        ok, code, info = await ent.activate_guild(uid, gid, gname)
        if code == "ACTIVATED":
            msgs = {
                "zh_TW": f"✅ 已為 **{gname}** 啟用全伺服器 VIP 特權！（名額使用：`{info['used']}/{info['limit']}`）\n本群所有成員現在都能使用 24/7 掛台、15 段 EQ、`/filter` 音效濾鏡、200 首點歌上限與分身機器人。",
                "zh_CN": f"✅ 已为 **{gname}** 启用全服务器 VIP 特权！（名额使用：`{info['used']}/{info['limit']}`）\n本群所有成员现在都能使用 24/7 挂台、15 段 EQ、`/filter` 音效滤镜、200 首点歌上限与分身机器人。",
                "en_US": f"✅ Activated server-wide VIP perks for **{gname}**! (Slots used: `{info['used']}/{info['limit']}`)\nEveryone in this server can now use 24/7 mode, 15-band EQ, `/filter` FX, 200-track queue limit, and secondary bot access.",
                "ja_JP": f"✅ **{gname}** のサーバー全体 VIP 特典を有効化しました！（スロット使用：`{info['used']}/{info['limit']}`）",
            }
            return await interaction.followup.send(msgs.get(loc, msgs["en_US"]), ephemeral=True)
        if code == "ALREADY_ACTIVE":
            msgs = {
                "zh_TW": f"ℹ️ **{gname}** 目前已由你啟用伺服器 VIP 特權（名額：`{info['used']}/{info['limit']}`）。",
                "zh_CN": f"ℹ️ **{gname}** 目前已由你启用服务器 VIP 特权（名额：`{info['used']}/{info['limit']}`）。",
                "en_US": f"ℹ️ **{gname}** is already activated by you (Slots: `{info['used']}/{info['limit']}`).",
                "ja_JP": f"ℹ️ **{gname}** はすでにあなたによって VIP 有効化されています（スロット：`{info['used']}/{info['limit']}`）。",
            }
            return await interaction.followup.send(msgs.get(loc, msgs["en_US"]), ephemeral=True)
        if code == "ALREADY_ACTIVATED_BY_OTHER":
            msgs = {
                "zh_TW": f"ℹ️ **{gname}** 目前已由其他贊助者（<@{info.get('activated_by')}>）啟用伺服器 VIP，無需重複消耗你的名額。",
                "zh_CN": f"ℹ️ **{gname}** 目前已由其他赞助者（<@{info.get('activated_by')}>）启用服务器 VIP，无需重复消耗你的名额。",
                "en_US": f"ℹ️ **{gname}** already has server VIP activated by <@{info.get('activated_by')}>.",
                "ja_JP": f"ℹ️ **{gname}** はすでに別の支援者（<@{info.get('activated_by')}>）により VIP 有効化されています。",
            }
            return await interaction.followup.send(msgs.get(loc, msgs["en_US"]), ephemeral=True)
        if code == "SLOT_LIMIT_REACHED":
            bound_lines = "\n".join(
                f"• `{g.get('guild_name') or g.get('guild_id')}` (`{g.get('guild_id')}`)"
                for g in (info.get("guilds") or [])
            )
            msgs = {
                "zh_TW": f"⚠️ 你的伺服器 VIP 名額已滿（`{info['used']}/{info['limit']}`）。請先在舊伺服器執行 `/premium action:Deactivate` 釋放名額。\n已綁定伺服器：\n{bound_lines}",
                "zh_CN": f"⚠️ 你的服务器 VIP 名额已满（`{info['used']}/{info['limit']}`）。请先在旧服务器执行 `/premium action:Deactivate` 释放名额。\n已绑定服务器：\n{bound_lines}",
                "en_US": f"⚠️ All of your server VIP slots are in use (`{info['used']}/{info['limit']}`). Run `/premium action:Deactivate` in a previous server first.\nActivated servers:\n{bound_lines}",
                "ja_JP": f"⚠️ サーバー VIP スロットの上限に達しています（`{info['used']}/{info['limit']}`）。先に旧サーバーで `/premium action:Deactivate` を実行してください。\n{bound_lines}",
            }
            return await interaction.followup.send(msgs.get(loc, msgs["en_US"]), ephemeral=True)

        embed = discord.Embed(
            title=bot.i18n.get("PATREON_TITLE", loc),
            description=bot.i18n.get("PATREON_SECONDARY_DESC", loc),
            color=0xf39c12,
        )
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label=bot.i18n.get("PATREON_BTN_LABEL", loc), url=PATREON_URL, style=discord.ButtonStyle.link))
        return await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    if act == "deactivate":
        is_owner = await bot.is_owner(interaction.user)
        ok, code = await ent.deactivate_guild(uid, gid, force=is_owner)
        if ok:
            msgs = {
                "zh_TW": f"✅ 已釋放 **{gname}** 的伺服器 VIP 綁定，名額已歸還。",
                "zh_CN": f"✅ 已释放 **{gname}** 的服务器 VIP 绑定，名额已归还。",
                "en_US": f"✅ Deactivated server VIP for **{gname}**. Your slot has been freed.",
                "ja_JP": f"✅ **{gname}** のサーバー VIP 設定を解除しました。",
            }
            return await interaction.followup.send(msgs.get(loc, msgs["en_US"]), ephemeral=True)
        if code == "NOT_ACTIVATED":
            msgs = {
                "zh_TW": "ℹ️ 目前這個伺服器尚未啟用伺服器 VIP。",
                "zh_CN": "ℹ️ 目前这个服务器尚未启用服务器 VIP。",
                "en_US": "ℹ️ Server VIP is not currently active in this server.",
                "ja_JP": "ℹ️ このサーバーでは現在サーバー VIP は有効化されていません。",
            }
            return await interaction.followup.send(msgs.get(loc, msgs["en_US"]), ephemeral=True)
        msgs = {
            "zh_TW": "❌ 只有原本啟用此伺服器的贊助者（或機器人擁有者）可以釋放名額。",
            "zh_CN": "❌ 只有原本启用此服务器的赞助者（或机器人拥有者）可以释放名额。",
            "en_US": "❌ Only the patron who activated this server (or the bot owner) can deactivate it.",
            "ja_JP": "❌ 有効化した本人のみ解除できます。",
        }
        return await interaction.followup.send(msgs.get(loc, msgs["en_US"]), ephemeral=True)

    # action == "status"
    tier = await ent.get_patron_tier(uid)
    slot_limit = await ent.get_user_slot_limit(uid)
    user_guilds = ent.get_user_activated_guilds(uid)
    guild_vip = await ent.is_guild_premium(gid)
    guild_info = ent.get_guild_premium_info(gid)

    tier_names = {
        "zh_TW": {0: "免費會員", 1: "Patreon VIP 會員"},
        "zh_CN": {0: "免费会员", 1: "Patreon VIP 会员"},
        "en_US": {0: "Free Tier", 1: "Patreon VIP Member"},
        "ja_JP": {0: "無料プラン", 1: "Patreon VIP メンバー"},
    }
    t_str = tier_names.get(loc, tier_names["en_US"]).get(1 if tier > 0 else 0, "Free")
    if ent._is_gating_disabled():
        guild_vip_str = bot.i18n.get("PREMIUM_GUILD_VIP_FREE", loc)
    elif guild_vip and guild_info:
        guild_vip_str = bot.i18n.get("PREMIUM_GUILD_VIP_BY", loc, user_id=guild_info.get("activated_by"))
    elif guild_vip:
        guild_vip_str = bot.i18n.get("PREMIUM_GUILD_VIP_ON", loc)
    else:
        guild_vip_str = bot.i18n.get("PREMIUM_GUILD_VIP_OFF", loc)

    embed = discord.Embed(
        title=bot.i18n.get("PREMIUM_STATUS_TITLE", loc),
        color=0xf1c40f if (tier > 0 or guild_vip) else 0x95a5a6,
    )
    embed.add_field(
        name=bot.i18n.get("PREMIUM_FIELD_PATRON", loc),
        value=bot.i18n.get("PREMIUM_FIELD_PATRON_VALUE", loc, tier=t_str, used=len(user_guilds), limit=slot_limit),
        inline=False,
    )
    embed.add_field(
        name=bot.i18n.get("PREMIUM_FIELD_GUILD", loc, guild=gname)[:256],
        value=guild_vip_str,
        inline=False,
    )
    embed.add_field(
        name=bot.i18n.get("PREMIUM_FIELD_PERKS", loc),
        value=bot.i18n.get("PREMIUM_PERKS_DESC", loc, slots=ent.server_slots),
        inline=False,
    )
    view = discord.utils.MISSING
    if tier == 0 and not ent._is_gating_disabled():
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label=bot.i18n.get("PATREON_BTN_LABEL", loc), url=PATREON_URL, style=discord.ButtonStyle.link))
    await interaction.followup.send(embed=embed, view=view, ephemeral=True)


@bot.tree.command(name="djrole", description=T("Set or clear the DJ role allowed to control playback", "cmd_djrole"))
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(role=T("Role to assign as DJ (leave empty to disable DJ mode)", "arg_dj_role"))
async def djrole_cmd(interaction: discord.Interaction, role: Optional[discord.Role] = None):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    if not await _safe_defer(interaction, ephemeral=True):
        return
    perms = getattr(interaction.user, "guild_permissions", None)
    is_admin = bool(perms and (perms.administrator or perms.manage_guild))
    is_owner = await bot.is_owner(interaction.user)
    if not is_admin and not is_owner:
        return await _safe_reply(
            interaction,
            content=bot.i18n.get("CMD_DJROLE_NO_PERM", loc),
            ephemeral=True,
        )

    if role is None:
        bot.update_guild_setting(interaction.guild_id, dj_role_id=0)
        return await _safe_reply(
            interaction,
            content=bot.i18n.get("CMD_DJROLE_CLEARED", loc),
            ephemeral=True,
        )

    bot.update_guild_setting(interaction.guild_id, dj_role_id=role.id)
    await _safe_reply(
        interaction,
        content=bot.i18n.get("CMD_DJROLE_SET", loc, role=role.mention),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )

@bot.tree.command(name="shuffle", description=T("Shuffle the current playback queue", "cmd_shuffle"))
@app_commands.guild_only()
async def shuffle(interaction: discord.Interaction):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player:
        return await _safe_reply(interaction, content=bot.i18n.get("CMD_QUEUE_TOO_SHORT", loc), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await _safe_reply(interaction, content=err_msg, ephemeral=True)
    if not await _safe_defer(interaction, ephemeral=False):
        return
    async with player.lock:
        if len(player.queue) < 2:
            return await _safe_reply(interaction, content=bot.i18n.get("CMD_QUEUE_TOO_SHORT", loc), ephemeral=True)
        random.shuffle(player.queue)
    await _safe_reply(interaction, content=bot.i18n.get("CMD_SHUFFLED", loc), ephemeral=False)
    await player.update_panel_inplace(force=True)

@bot.tree.command(name="loop", description=T("Set the playback loop mode", "cmd_loop"))
@app_commands.guild_only()
@app_commands.describe(mode=T("Choose loop playback mode", "arg_mode"))
@app_commands.choices(mode=[
    app_commands.Choice(name=T("Off", "choice_loop_off"), value="off"),
    app_commands.Choice(name=T("Single Track", "choice_loop_single"), value="single"),
    app_commands.Choice(name=T("Queue", "choice_loop_queue"), value="queue"),
])
async def loop(interaction: discord.Interaction, mode: app_commands.Choice[str]):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player or not player.voice_client:
        return await _safe_reply(interaction, content=bot.i18n.get("CMD_NO_TRACK", loc), ephemeral=True)
    if interaction.guild_id not in bot.guild_locales:
        player._detected_locale = loc
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await _safe_reply(interaction, content=err_msg, ephemeral=True)
    player.loop_mode = mode.value
    mode_keys = {"off": "MODE_OFF", "single": "MODE_SINGLE", "queue": "MODE_QUEUE"}
    mode_label = bot.i18n.get(mode_keys.get(mode.value, "MODE_OFF"), loc)
    await _safe_reply(interaction, content=mode_label, ephemeral=False)
    await player.update_panel_inplace(force=True)

@bot.tree.command(name="remove", description=T("Remove a specific track from the queue", "cmd_remove"))
@app_commands.guild_only()
@app_commands.describe(index=T("Queue track number (starting from 1)", "arg_index"))
async def remove(interaction: discord.Interaction, index: int):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player:
        return await _safe_reply(interaction, content=bot.i18n.get("CMD_INVALID_INDEX", loc), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await _safe_reply(interaction, content=err_msg, ephemeral=True)
    if not await _safe_defer(interaction, ephemeral=False):
        return
    async with player.lock:
        if index < 1 or index > len(player.queue):
            return await _safe_reply(interaction, content=bot.i18n.get("CMD_INVALID_INDEX", loc), ephemeral=True)
        removed = player.queue.pop(index - 1)
    await _safe_reply(interaction, content=bot.i18n.get("CMD_REMOVED", loc, title=removed.get("title", "Unknown")), ephemeral=False)
    await player.update_panel_inplace(force=True)

@bot.tree.command(name="clear", description=T("Clear all tracks from the queue", "cmd_clear"))
@app_commands.guild_only()
async def clear(interaction: discord.Interaction):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player:
        return await _safe_reply(interaction, content=bot.i18n.get("CMD_CLEARED", loc, count=0), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await _safe_reply(interaction, content=err_msg, ephemeral=True)
    if not await _safe_defer(interaction, ephemeral=False):
        return
    async with player.lock:
        count = len(player.queue)
        player.queue.clear()
    await _safe_reply(interaction, content=bot.i18n.get("CMD_CLEARED", loc, count=count), ephemeral=False)
    await player.update_panel_inplace(force=True)

@bot.tree.command(name="top", description=T("View monthly or all-time top music charts", "cmd_top"))
@app_commands.guild_only()
@app_commands.describe(scope=T("Ranking scope (defaults to this server's monthly chart)", "arg_top_scope"))
@app_commands.choices(scope=[
    app_commands.Choice(name=T("This Server (This Month)", "choice_top_guild_month"), value="guild_month"),
    app_commands.Choice(name=T("This Server (All Time)", "choice_top_guild_all"), value="guild_all"),
    app_commands.Choice(name=T("Global (This Month)", "choice_top_global_month"), value="global_month"),
])
async def top(interaction: discord.Interaction, scope: Optional[app_commands.Choice[str]] = None):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    scope_val = scope.value if scope else "guild_month"
    try:
        await interaction.response.defer()
    except (discord.NotFound, discord.HTTPException):
        return
    stats = await bot.play_stats.get_top_stats(interaction.guild_id or 0, scope=scope_val)

    title_keys = {
        "guild_month": "TOP_TITLE_GUILD_MONTH",
        "guild_all": "TOP_TITLE_GUILD_ALL",
        "global_month": "TOP_TITLE_GLOBAL_MONTH",
    }
    title = bot.i18n.get(title_keys.get(scope_val, "TOP_TITLE_GUILD_MONTH"), loc, month=stats["month_key"])
    tracks = stats.get("tracks") or []
    if not tracks:
        embed = discord.Embed(title=title, description=bot.i18n.get("TOP_EMPTY", loc), color=0xf1c40f)
        return await interaction.followup.send(embed=embed)

    medals = ("🥇", "🥈", "🥉")
    lines = []
    for idx, tr in enumerate(tracks):
        rank_badge = medals[idx] if idx < 3 else f"`#{idx + 1}`"
        raw_title = str(tr.get("title") or "Unknown").replace("[", "\\[").replace("]", "\\]")
        short_title = raw_title[:48] + ("..." if len(raw_title) > 48 else "")
        web_url = str(tr.get("webpage_url") or "")
        label = f"[{short_title}]({web_url})" if web_url.startswith("http") else f"**{short_title}**"
        plays_str = bot.i18n.get("TOP_PLAYS_UNIT", loc, count=tr["count"])
        lines.append(f"{rank_badge} {label} — {plays_str}")

    embed = discord.Embed(
        title=title,
        description="\n".join(lines)[:4000],
        color=0xf1c40f,
    )
    if interaction.guild and interaction.guild.icon and scope_val != "global_month":
        embed.set_thumbnail(url=interaction.guild.icon.url)

    requesters = stats.get("requesters") or []
    if requesters:
        req_lines = [
            f"{medals[i] if i < 3 else f'`#{i + 1}`'} <@{r['user_id']}> — {bot.i18n.get('TOP_PLAYS_UNIT', loc, count=r['count'])}"
            for i, r in enumerate(requesters)
        ]
        embed.add_field(
            name=bot.i18n.get("TOP_REQUESTERS_HEADER", loc),
            value="\n".join(req_lines),
            inline=False,
        )

    embed.set_footer(text=bot.i18n.get("TOP_FOOTER", loc, total=stats.get("total_plays", 0)))
    await interaction.followup.send(embed=embed)

STATE_FILE = os.path.join("/app/data" if os.path.exists("/app/data") else "data", f"state_snapshot{_INST_SUFFIX}.json")


def peek_saved_lavalink_sessions(max_age_sec: float = 55.0) -> Dict[str, Dict[str, str]]:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict) or raw.get("version") != 2:
            return {}
        saved_at = float(raw.get("saved_at") or 0.0)
        if saved_at <= 0.0 or (time.time() - saved_at) > max_age_sec:
            return {}
        sessions = raw.get("lavalink_sessions")
        return sessions if isinstance(sessions, dict) else {}
    except Exception:
        return {}


def save_playback_state(bot_instance: commands.Bot):
    guilds_state: Dict[str, Any] = {}
    for guild_id, player in list(bot_instance.players.items()):
        if player.voice_client and getattr(player.voice_client, "channel", None) and (
            player.current or player.queue or not getattr(player, "auto_disconnect", True)
        ):
            elapsed = 0
            if (player.vc_is_playing() or player.vc_is_paused()) and player.track_start_time > 0:
                elapsed = player.get_elapsed_seconds()
            panel_msg = getattr(player, "panel_message", None)
            panel_ch = getattr(panel_msg, "channel", None) if panel_msg else None
            vc_node = getattr(player.voice_client, "node", None)
            guilds_state[str(guild_id)] = {
                "voice_channel_id": player.voice_client.channel.id,
                "text_channel_id": player.current_text_channel.id if player.current_text_channel else None,
                "panel_channel_id": panel_ch.id if panel_ch else None,
                "panel_message_id": panel_msg.id if panel_msg else None,
                "node_identifier": getattr(vc_node, "identifier", None),
                "used_bridge": bool(getattr(player, "_current_used_bridge", False)),
                "paused": bool(player.vc_is_paused()),
                "active_playable_id": getattr(player, "_active_playable_id", None),
                "current": dict(player.current) if isinstance(player.current, dict) else (
                    dict(player.current_meta) if isinstance(player.current_meta, dict) else None
                ),
                "current_meta": dict(player.current_meta) if isinstance(player.current_meta, dict) else (
                    dict(player.current) if isinstance(player.current, dict) else None
                ),
                "elapsed": elapsed,
                "queue": list(player.queue),
                "history": list(getattr(player, "history", []) or [])[-20:],
                "volume": player.volume,
                "loop_mode": player.loop_mode,
                "autoplay": player.autoplay,
                "auto_disconnect": getattr(player, "auto_disconnect", True),
                "mode_247_enabled_by": getattr(player, "mode_247_enabled_by", None),
                "current_eq": player.current_eq,
                "eq_enabled_by": getattr(player, "eq_enabled_by", None),
                "current_filter": getattr(player, "current_filter", "off"),
                "filter_enabled_by": getattr(player, "filter_enabled_by", None),
            }

    wl_mgr = getattr(bot_instance, "wavelink_manager", None)
    lavalink_sessions = wl_mgr.get_active_sessions() if (wl_mgr and hasattr(wl_mgr, "get_active_sessions")) else {}
    should_write = bool(guilds_state) or (
        bool(getattr(bot_instance, "_hot_restart_requested", False)) and bool(lavalink_sessions)
    )
    if should_write:
        payload = {
            "version": 2,
            "saved_at": time.time(),
            "lavalink_sessions": lavalink_sessions,
            "guilds": guilds_state,
        }
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            tmp_file = f"{STATE_FILE}.tmp.{os.getpid()}"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(tmp_file, STATE_FILE)
        except Exception:
            pass


async def restore_playback_state(bot_instance: commands.Bot, delay_interval: float = 1.5):
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        os.remove(STATE_FILE)
    except Exception:
        return

    if isinstance(raw, dict) and raw.get("version") == 2 and isinstance(raw.get("guilds"), dict):
        state = raw["guilds"]
    elif isinstance(raw, dict):
        state = {k: v for k, v in raw.items() if str(k).isdigit() and isinstance(v, dict)}
    else:
        return

    if not state:
        return

    live_players: Dict[int, tuple[Any, Any]] = {}
    wl_mgr = getattr(bot_instance, "wavelink_manager", None)
    if wl_mgr and wavelink is not None and hasattr(wl_mgr, "get_connected_nodes"):
        for node in wl_mgr.get_connected_nodes():
            try:
                fetched = await asyncio.wait_for(node.fetch_players(), timeout=5.0)
                for lp in fetched or ():
                    live_players[int(lp.guild_id)] = (node, lp)
            except Exception as exc:
                logging.getLogger("discord.player").warning(
                    "[HotRestart] fetch_players failed on node %s: %s",
                    getattr(node, "identifier", "?"),
                    exc,
                )

    sem = asyncio.Semaphore(2)

    async def _restore_single_guild(guild_id_str, data, delay_seq: float):
        guild_id = int(guild_id_str)
        guild = bot_instance.get_guild(guild_id)
        if not guild:
            return

        live_entry = live_players.get(guild_id)
        if live_entry is not None and SafeWavelinkPlayer is not None:
            node, lp = live_entry
            lp_track = getattr(lp, "track", None)
            lp_state = getattr(lp, "state", None)
            lp_connected = bool(getattr(lp_state, "connected", False)) if lp_state is not None else False
            lp_uri = str(getattr(lp_track, "uri", "") or "")
            me_voice_ch = guild.me.voice.channel if (guild.me and guild.me.voice) else None
            if (
                lp_track is not None
                and lp_connected
                and not data.get("used_bridge")
                and "/stream/" not in lp_uri
                and me_voice_ch is not None
            ):
                player = bot_instance.get_player(guild_id)
                if data.get("text_channel_id"):
                    player.current_text_channel = guild.get_channel(data["text_channel_id"])

                player.voice_client = SafeWavelinkPlayer.create_resumed(bot_instance, me_voice_ch, node, lp)
                cur_dict = data.get("current") or data.get("current_meta")
                meta_dict = data.get("current_meta") or data.get("current")
                player.current = dict(cur_dict) if isinstance(cur_dict, dict) else None
                player.current_meta = dict(meta_dict) if isinstance(meta_dict, dict) else None
                player.last_played_meta = dict(player.current_meta) if isinstance(player.current_meta, dict) else None
                player._active_playable_id = data.get("active_playable_id") or getattr(lp_track, "identifier", None)
                player._current_used_bridge = False

                pos_ms = int(getattr(lp_state, "position", 0) or 0) if lp_state is not None else 0
                pos_sec = (pos_ms / 1000.0) if pos_ms > 0 else float(data.get("elapsed", 0) or 0.0)
                is_paused = bool(getattr(lp, "paused", data.get("paused", False)))
                now_ts = time.time()
                player.track_start_time = now_ts - pos_sec
                player.pause_time = now_ts if is_paused else 0.0

                player.volume = data.get("volume", 1.0)
                player.loop_mode = data.get("loop_mode", "off")
                player.autoplay = data.get("autoplay", True)

                saved_auto_dc = data.get("auto_disconnect", True)
                saved_247_by = data.get("mode_247_enabled_by")
                if not saved_auto_dc:
                    is_247_patron = True
                    if hasattr(bot_instance, "entitlement_manager"):
                        if saved_247_by:
                            is_247_patron = await bot_instance.entitlement_manager.can_use_247(int(saved_247_by), guild_id)
                        else:
                            is_247_patron = await bot_instance.entitlement_manager.is_guild_premium(guild_id)
                    player.auto_disconnect = not is_247_patron
                    player.mode_247_enabled_by = int(saved_247_by) if (is_247_patron and saved_247_by) else None
                else:
                    player.auto_disconnect = True
                    player.mode_247_enabled_by = None

                saved_eq = data.get("current_eq", "flat")
                saved_eq_by = data.get("eq_enabled_by")
                if saved_eq != "flat" and saved_eq in EQ_LABELS["zh_TW"]:
                    is_eq_patron = True
                    if hasattr(bot_instance, "entitlement_manager"):
                        if saved_eq_by:
                            is_eq_patron = await bot_instance.entitlement_manager.can_use_equalizer(int(saved_eq_by), guild_id)
                        else:
                            is_eq_patron = await bot_instance.entitlement_manager.is_guild_premium(guild_id)
                    player.current_eq = saved_eq if is_eq_patron else "flat"
                    player.eq_enabled_by = int(saved_eq_by) if (is_eq_patron and saved_eq_by) else None
                    if not is_eq_patron:
                        asyncio.create_task(player.apply_lavalink_eq("flat"))
                else:
                    player.current_eq = "flat"
                    player.eq_enabled_by = None

                saved_flt = data.get("current_filter", "off")
                saved_flt_by = data.get("filter_enabled_by")
                if saved_flt != "off" and saved_flt in FILTER_LABELS["zh_TW"]:
                    is_flt_patron = True
                    if hasattr(bot_instance, "entitlement_manager"):
                        if saved_flt_by:
                            is_flt_patron = await bot_instance.entitlement_manager.can_use_filter(int(saved_flt_by), guild_id)
                        else:
                            is_flt_patron = await bot_instance.entitlement_manager.is_guild_premium(guild_id)
                    player.current_filter = saved_flt if is_flt_patron else "off"
                    player.filter_enabled_by = int(saved_flt_by) if (is_flt_patron and saved_flt_by) else None
                    if not is_flt_patron:
                        asyncio.create_task(player.apply_lavalink_filter("off"))
                else:
                    player.current_filter = "off"
                    player.filter_enabled_by = None

                player.history = list(data.get("history", []))
                async with player.lock:
                    player.queue = list(data.get("queue", []))

                panel_cid = data.get("panel_channel_id")
                panel_mid = data.get("panel_message_id")
                if panel_cid and panel_mid:
                    panel_ch = guild.get_channel(int(panel_cid))
                    if panel_ch is not None and hasattr(panel_ch, "get_partial_message"):
                        player.panel_message = panel_ch.get_partial_message(int(panel_mid))
                        asyncio.create_task(player.update_panel_inplace(force=True))

                if player.auto_disconnect and hasattr(bot_instance, "voice_reaper") and me_voice_ch is not None:
                    if bot_instance.voice_reaper.is_channel_empty(me_voice_ch):
                        bot_instance.voice_reaper.schedule_reap(guild, lambda g: player._reap_empty_guild(g))

                player._resumed_active_track = True
                player.ensure_audio_task()
                print(f"[HotRestart] Seamlessly resumed guild {guild_id} (0ms interruption)")
                return

        if delay_seq > 0:
            await asyncio.sleep(delay_seq)
        async with sem:
            v_channel = guild.get_channel(data.get("voice_channel_id"))
            if not v_channel:
                return

            player = bot_instance.get_player(guild_id)
            if data.get("text_channel_id"):
                player.current_text_channel = guild.get_channel(data["text_channel_id"])

            try:
                if not player.voice_client or not player.vc_is_connected():
                    if wl_mgr and wl_mgr.is_connected() and wavelink is not None:
                        wl_cls = wl_mgr.make_player_cls()
                        player.voice_client = await asyncio.wait_for(
                            v_channel.connect(cls=wl_cls, self_deaf=True, timeout=10.0, reconnect=True),
                            timeout=12.0,
                        )
                    else:
                        player.voice_client = await asyncio.wait_for(v_channel.connect(self_deaf=True, timeout=10.0), timeout=12.0)
            except Exception:
                stale_vc = guild.voice_client
                if stale_vc and not player.vc_is_connected(stale_vc):
                    try:
                        await stale_vc.disconnect(force=True)
                    except Exception:
                        pass
                    try:
                        if hasattr(stale_vc, "cleanup"):
                            stale_vc.cleanup()
                    except Exception:
                        pass
                player.destroy()
                if bot_instance.players.get(guild_id) is player:
                    bot_instance.players.pop(guild_id, None)
                return

            player.volume = data.get("volume", 1.0)
            player.loop_mode = data.get("loop_mode", "off")
            player.autoplay = data.get("autoplay", True)

            saved_auto_dc = data.get("auto_disconnect", True)
            saved_247_by = data.get("mode_247_enabled_by")
            if not saved_auto_dc:
                is_247_patron = True
                if hasattr(bot_instance, "entitlement_manager"):
                    if saved_247_by:
                        is_247_patron = await bot_instance.entitlement_manager.can_use_247(int(saved_247_by), guild_id)
                    else:
                        is_247_patron = await bot_instance.entitlement_manager.is_guild_premium(guild_id)
                player.auto_disconnect = not is_247_patron
                player.mode_247_enabled_by = int(saved_247_by) if (is_247_patron and saved_247_by) else None
            else:
                player.auto_disconnect = True
                player.mode_247_enabled_by = None

            player.history = list(data.get("history", []))
            saved_eq = data.get("current_eq", "flat")
            saved_eq_by = data.get("eq_enabled_by")
            if saved_eq != "flat" and saved_eq in EQ_LABELS["zh_TW"]:
                is_eq_patron = True
                if hasattr(bot_instance, "entitlement_manager"):
                    if saved_eq_by:
                        is_eq_patron = await bot_instance.entitlement_manager.can_use_equalizer(int(saved_eq_by), guild_id)
                    else:
                        is_eq_patron = await bot_instance.entitlement_manager.is_guild_premium(guild_id)
                if is_eq_patron:
                    player.current_eq = saved_eq
                    player.eq_enabled_by = int(saved_eq_by) if saved_eq_by else None
                else:
                    player.current_eq = "flat"
                    player.eq_enabled_by = None
            else:
                player.current_eq = "flat"
                player.eq_enabled_by = None

            saved_flt = data.get("current_filter", "off")
            saved_flt_by = data.get("filter_enabled_by")
            if saved_flt != "off" and saved_flt in FILTER_LABELS["zh_TW"]:
                is_flt_patron = True
                if hasattr(bot_instance, "entitlement_manager"):
                    if saved_flt_by:
                        is_flt_patron = await bot_instance.entitlement_manager.can_use_filter(int(saved_flt_by), guild_id)
                    else:
                        is_flt_patron = await bot_instance.entitlement_manager.is_guild_premium(guild_id)
                if is_flt_patron:
                    player.current_filter = saved_flt
                    player.filter_enabled_by = int(saved_flt_by) if saved_flt_by else None
                else:
                    player.current_filter = "off"
                    player.filter_enabled_by = None
            else:
                player.current_filter = "off"
                player.filter_enabled_by = None

            panel_cid = data.get("panel_channel_id")
            panel_mid = data.get("panel_message_id")
            if panel_cid and panel_mid:
                panel_ch = guild.get_channel(int(panel_cid))
                if panel_ch is not None and hasattr(panel_ch, "get_partial_message"):
                    player.panel_message = panel_ch.get_partial_message(int(panel_mid))

            restored_queue = list(data.get("queue", []))
            current_item = data.get("current_meta") or data.get("current")
            if current_item:
                current_copy = dict(current_item)
                current_copy["_is_resumed_segment"] = True
                if data.get("paused"):
                    current_copy["_start_paused"] = True
                seek_pos = data.get("elapsed", 0)
                if seek_pos > 0 and not current_copy.get("is_live"):
                    current_copy["start_offset"] = seek_pos
                restored_queue.insert(0, current_copy)

            async with player.lock:
                player.queue = restored_queue
            if player.auto_disconnect and hasattr(bot_instance, "voice_reaper") and getattr(player.voice_client, "channel", None):
                if bot_instance.voice_reaper.is_channel_empty(player.voice_client.channel):
                    bot_instance.voice_reaper.schedule_reap(guild, lambda g: player._reap_empty_guild(g))
            player.ensure_audio_task()

    tasks = [_restore_single_guild(gid, d, idx * delay_interval) for idx, (gid, d) in enumerate(state.items())]
    await asyncio.gather(*tasks, return_exceptions=True)

async def perform_hot_reload(bot_instance: commands.Bot) -> tuple[bool, str]:
    global GuildPlayer, QueuePaginator, UniversalResolver, EQ_LABELS, FILTER_LABELS, WavelinkManager, SafeWavelinkPlayer, _has_dj_permission
    try:
        import importlib
        import core.entitlement
        import core.wavelink_node
        import core.pot_manager
        import core.resolver
        import core.player
        bot_instance.i18n._load_locales()
        importlib.reload(core.entitlement)
        importlib.reload(core.wavelink_node)
        importlib.reload(core.pot_manager)
        importlib.reload(core.resolver)
        importlib.reload(core.player)
        WavelinkManager = core.wavelink_node.WavelinkManager
        SafeWavelinkPlayer = core.wavelink_node.SafeWavelinkPlayer
        UniversalResolver = core.resolver.UniversalResolver
        GuildPlayer = core.player.GuildPlayer
        QueuePaginator = core.player.QueuePaginator
        EQ_LABELS = core.player.EQ_LABELS
        FILTER_LABELS = core.player.FILTER_LABELS
        _has_dj_permission = core.player._has_dj_permission
        if getattr(bot_instance, "entitlement_manager", None) is not None:
            bot_instance.entitlement_manager.__class__ = core.entitlement.EntitlementManager
            bot_instance.entitlement_manager.server_slots = max(1, core.entitlement._env_int("PATREON_SERVER_SLOTS", 3))
            if not hasattr(bot_instance.entitlement_manager, "_file_asyncio_lock"):
                bot_instance.entitlement_manager._file_asyncio_lock = asyncio.Lock()
            if not hasattr(bot_instance.entitlement_manager, "_guilds_cache"):
                bot_instance.entitlement_manager._guilds_cache = {}
                bot_instance.entitlement_manager._guilds_mtime = -1.0
        if getattr(bot_instance, "wavelink_manager", None) is not None:
            bot_instance.wavelink_manager.__class__ = WavelinkManager
            if not hasattr(bot_instance.wavelink_manager, "_reconnect_task"):
                bot_instance.wavelink_manager._reconnect_task = None
            if not hasattr(bot_instance.wavelink_manager, "_connect_lock"):
                bot_instance.wavelink_manager._connect_lock = asyncio.Lock()
        if getattr(bot_instance, "pot_manager", None) is not None:
            bot_instance.pot_manager.__class__ = core.pot_manager.PotTokenManager
        old_resolver = getattr(bot_instance, "resolver", None)
        bot_instance.resolver = UniversalResolver()
        if hasattr(bot_instance, "_setup_resolver_alert"):
            bot_instance._setup_resolver_alert(bot_instance.resolver)
        if old_resolver:
            if hasattr(old_resolver, "graceful_close"):
                asyncio.create_task(old_resolver.graceful_close(drain_timeout=30.0))
            elif hasattr(old_resolver, "close"):
                asyncio.create_task(old_resolver.close())
        async def _smooth_panel_refresh(target_player, delay_sec):
            try:
                await asyncio.sleep(delay_sec)
                await target_player.update_panel_inplace(force=True)
            except Exception:
                pass

        for idx, p in enumerate(list(bot_instance.players.values())):
            p.__class__ = GuildPlayer
            p.resolver = bot_instance.resolver
            if not hasattr(p, "lock") or p.lock is None:
                p.lock = asyncio.Lock()
            if not hasattr(p, "connect_lock") or p.connect_lock is None:
                p.connect_lock = asyncio.Lock()
            if not hasattr(p, "_panel_lock") or p._panel_lock is None:
                p._panel_lock = asyncio.Lock()
            if not hasattr(p, "_seek_lock") or p._seek_lock is None:
                p._seek_lock = asyncio.Lock()
            if not hasattr(p, "_filter_lock") or p._filter_lock is None:
                p._filter_lock = asyncio.Lock()
            if not hasattr(p, "_vc_status_lock") or p._vc_status_lock is None:
                p._vc_status_lock = asyncio.Lock()
            if not hasattr(p, "_vc_status_gen"):
                p._vc_status_gen = 0
            if not hasattr(p, "_autoplay_paused"):
                p._autoplay_paused = False
            if not hasattr(p, "_track_stuck_pending_stop"):
                p._track_stuck_pending_stop = False
            if not hasattr(p, "_last_track_was_stuck"):
                p._last_track_was_stuck = False
            if not hasattr(p, "_active_playable_id"):
                p._active_playable_id = None
            if not hasattr(p, "_pending_seek_pos"):
                p._pending_seek_pos = None
                p._pending_seek_at = 0.0
            if not hasattr(p, "_disconnected_since"):
                p._disconnected_since = 0.0
            if not hasattr(p, "_resumed_active_track"):
                p._resumed_active_track = False
            if not hasattr(p, "_current_used_bridge"):
                p._current_used_bridge = False
            if not hasattr(p, "_bridge_time_offset"):
                p._bridge_time_offset = 0.0
            if not hasattr(p, "current_filter"):
                p.current_filter = "off"
            if not hasattr(p, "filter_enabled_by"):
                p.filter_enabled_by = None
            if not hasattr(p, "_last_vc_status_key"):
                p._last_vc_status_key = None
            if not hasattr(p, "_vc_status_forbidden_until"):
                p._vc_status_forbidden_until = {}
            if not hasattr(p, "_pre_resolved_cache") or p._pre_resolved_cache is None:
                p._pre_resolved_cache = {}
            if not hasattr(p, "skip_votes") or p.skip_votes is None:
                p.skip_votes = set()
            if not hasattr(p, "history") or p.history is None:
                p.history = []
            if not hasattr(p, "play_next_event") or p.play_next_event is None:
                p.play_next_event = asyncio.Event()
            if not hasattr(p, "queue_event") or p.queue_event is None:
                p.queue_event = asyncio.Event()
            if not hasattr(p, "stream_token"):
                p.stream_token = 0
            p.ensure_audio_task()
            if p.panel_message:
                asyncio.create_task(_smooth_panel_refresh(p, idx * 0.05))
        return True, "Core modules and locales hot-reloaded successfully. Voice playback uninterrupted."
    except Exception as e:
        return False, f"Hot-reload failed: {e}"

@bot.command(name="reload")
@commands.is_owner()
async def cmd_reload(ctx: commands.Context):
    status_msg = await ctx.send("Reloading core modules and locales...")
    success, msg = await perform_hot_reload(bot)
    await status_msg.edit(content=msg)


def schedule_hot_restart(bot_instance: commands.Bot) -> None:
    bot_instance._hot_restart_requested = True

    async def _do_restart():
        await asyncio.sleep(0.3)
        await bot_instance.close()

    asyncio.create_task(_do_restart())


@bot.command(name="restart")
@commands.is_owner()
async def cmd_restart(ctx: commands.Context):
    await ctx.send("Initiating zero-downtime hot restart (Lavalink voice sessions will be preserved)...")
    schedule_hot_restart(bot)

async def execute_server_broadcast(bot_instance: commands.Bot, message: str, title: str) -> tuple[int, int]:
    embed = discord.Embed(
        title=title,
        description=message,
        color=0xf1c40f
    )
    if bot_instance.user and bot_instance.user.avatar:
        embed.set_author(name=bot_instance.user.name, icon_url=bot_instance.user.avatar.url)
    embed.set_footer(text="BaoGe Music Official Broadcast")

    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Discord Community", url=SUPPORT_INVITE_URL, style=discord.ButtonStyle.link))
    view.add_item(discord.ui.Button(label="Official Website", url=OFFICIAL_WEBSITE_URL, style=discord.ButtonStyle.link))
    view.add_item(discord.ui.Button(label="Donate / 贊助", url=DONATE_URL, style=discord.ButtonStyle.link))

    sem = asyncio.Semaphore(5)
    success = 0
    failed = 0

    async def _send(guild: discord.Guild):
        nonlocal success, failed
        async with sem:
            target_channel = None
            def _can_send_embed(ch) -> bool:
                perms = ch.permissions_for(guild.me)
                return bool(perms.view_channel and perms.send_messages and perms.embed_links)

            if guild.system_channel and _can_send_embed(guild.system_channel):
                target_channel = guild.system_channel
            else:
                candidates = ["公告", "general", "一般", "chat", "大廳", "聊天", "welcome", "雑談", "メイン"]
                sendable = [c for c in guild.text_channels if _can_send_embed(c)]
                for pattern in candidates:
                    for c in sendable:
                        if pattern in c.name.lower():
                            target_channel = c
                            break
                    if target_channel:
                        break
                if not target_channel and sendable:
                    target_channel = sendable[0]

            if target_channel:
                try:
                    await target_channel.send(embed=embed, view=view)
                    success += 1
                    await asyncio.sleep(0.05)
                    return
                except Exception:
                    pass
            failed += 1

    tasks = [_send(g) for g in bot_instance.guilds]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    return success, failed

@bot.command(name="broadcast")
@commands.is_owner()
async def cmd_broadcast(ctx: commands.Context, *, message: str):
    status_msg = await ctx.send("Broadcasting message to all servers...")
    success, failed = await execute_server_broadcast(bot, message, "官方系統公告 / Official Announcement")
    await status_msg.edit(content=f"Broadcast complete: Sent to {success} guilds ({failed} failed/skipped).")

if SUPPORT_GUILD_ID:
    _support_guild_obj = discord.Object(id=SUPPORT_GUILD_ID)

    @bot.tree.command(
        name="reload",
        description=T("[Owner Only] Hot reload core modules and locales", "cmd_reload"),
        guild=_support_guild_obj,
    )
    @app_commands.default_permissions(administrator=True)
    async def _reload_command(interaction: discord.Interaction):
        if not await _safe_defer(interaction, ephemeral=True):
            return
        if not await bot.is_owner(interaction.user):
            return await _safe_reply(interaction, content="Only the bot owner can reload modules.", ephemeral=True)
        success, msg = await perform_hot_reload(bot)
        await _safe_reply(interaction, content=msg, ephemeral=True)

    @bot.tree.command(
        name="restart",
        description=T("[Owner Only] Zero-downtime hot restart (preserves active playback)", "cmd_restart"),
        guild=_support_guild_obj,
    )
    @app_commands.default_permissions(administrator=True)
    async def _restart_command(interaction: discord.Interaction):
        if not await _safe_defer(interaction, ephemeral=True):
            return
        if not await bot.is_owner(interaction.user):
            return await _safe_reply(interaction, content="Only the bot owner can restart the bot.", ephemeral=True)
        await _safe_reply(
            interaction,
            content="正在執行零中斷完全熱重啟（語音與音樂將由 Lavalink 維持不斷線，Bot 約數秒內自動接回）...",
            ephemeral=True,
        )
        schedule_hot_restart(bot)

    @bot.tree.command(
        name="broadcast",
        description=T("[Owner Only] Broadcast an announcement to all servers", "cmd_broadcast"),
        guild=_support_guild_obj,
    )
    @app_commands.describe(
        message=T("Announcement content", "arg_broadcast_message"),
        title=T("Announcement title (optional)", "arg_broadcast_title"),
    )
    @app_commands.default_permissions(administrator=True)
    async def slash_broadcast(interaction: discord.Interaction, message: str, title: Optional[str] = "官方系統公告 / Official Announcement"):
        if not await _safe_defer(interaction, ephemeral=True):
            return
        if not await bot.is_owner(interaction.user):
            return await _safe_reply(interaction, content="Only the bot owner can use this command.", ephemeral=True)
        success, failed = await execute_server_broadcast(bot, message, title)
        await _safe_reply(interaction, content=f"Broadcast complete: Sent to {success} guilds ({failed} failed/skipped).", ephemeral=True)

if __name__ == "__main__":
    if not os.getenv("DISCORD_TOKEN"):
        _load_dotenv_early()
    _apply_instance_env_overrides()

    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise ValueError("DISCORD_TOKEN environment variable not set.")
    if os.name != "nt":
        try:
            import signal

            def _handle_shutdown(s, f):
                loop = getattr(bot, "loop", None)
                if loop and not loop.is_closed():
                    loop.call_soon_threadsafe(lambda: asyncio.create_task(bot.close()))

            signal.signal(signal.SIGTERM, _handle_shutdown)
            signal.signal(signal.SIGINT, _handle_shutdown)
            signal.signal(signal.SIGHUP, lambda s, f: (bot.loop.call_soon_threadsafe(lambda: asyncio.create_task(perform_hot_reload(bot))) if getattr(bot, "loop", None) and not bot.loop.is_closed() else None))
        except Exception:
            pass
    bot.run(token)
    if getattr(bot, "_hot_restart_requested", False):
        sys.exit(HOT_RESTART_EXIT_CODE)