import os
import json
import asyncio
import random
import time
import logging
import hashlib
from typing import Optional, Dict, Any
from collections import OrderedDict

def _load_dotenv_early():
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for env_path in (os.path.join(base_dir, ".env"), "/app/.env", os.path.join(os.getcwd(), ".env")):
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

_load_dotenv_early()

import discord
from discord import app_commands
from discord.ext import commands
try:
    import wavelink
except ImportError:
    wavelink = None
from core.resolver import UniversalResolver
from core.player import GuildPlayer, QueuePaginator, EQ_LABELS
from core.security import SecurityGateway
from core.entitlement import EntitlementManager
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
            if isinstance(exc_val, (discord.NotFound, discord.HTTPException)):
                if getattr(exc_val, "code", None) in (10062, 40060):
                    return False
        return True

logging.getLogger("discord.player").setLevel(logging.WARNING)
logging.getLogger("discord.app_commands.tree").addFilter(DiscordTimingNoiseFilter())

LOCALES_DIR = "/app/bot/locales" if os.path.exists("/app/bot/locales") else os.path.join(os.path.dirname(__file__), "locales")
COMMANDS_HASH_FILE = "/app/data/.commands_hash" if os.path.exists("/app/data") else os.path.join(os.path.dirname(__file__), ".commands_hash")
GUILD_CMDS_CLEARED_FILE = os.path.join("/app/data" if os.path.exists("/app/data") else "data", ".guild_cmds_cleared")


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


SUPPORT_GUILD_ID = _env_int("SUPPORT_GUILD_ID", 1039860460389941338)
ALERT_CHANNEL_ID = _env_int("ALERT_CHANNEL_ID", 1473748279627092094)
SUPPORT_INVITE_URL = os.getenv("SUPPORT_INVITE_URL", "https://discord.com/invite/92BB9zGRmS")
OFFICIAL_WEBSITE_URL = os.getenv("OFFICIAL_WEBSITE_URL", "https://musicbot.bybaoge.com/")
DONATE_URL = os.getenv("DONATE_URL", "https://donate.bybaoge.com/")
PATREON_URL = os.getenv("PATREON_URL", "https://patreon.bybaoge.com/")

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
            status=discord.Status.online
        )
        self.resolver = UniversalResolver()
        self.players = {}
        self.status_task = None
        self.watcher_task = None
        self._initialized = False
        self.guild_locales = self._load_guild_locales()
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
        self.tree.on_error = self.on_tree_error
        self._setup_resolver_alert(self.resolver)

    def _load_guild_locales(self) -> Dict[int, str]:
        if not os.path.isfile(GUILD_LOCALES_FILE):
            return {}
        try:
            with open(GUILD_LOCALES_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                return {}
            parsed: Dict[int, str] = {}
            for k, v in raw.items():
                if not str(k).isdigit():
                    continue
                parsed[int(k)] = str(v)
            return parsed
        except Exception:
            return {}

    def save_guild_locales(self):
        try:
            os.makedirs(os.path.dirname(GUILD_LOCALES_FILE), exist_ok=True)
            tmp_path = f"{GUILD_LOCALES_FILE}.tmp"
            payload = {str(k): v for k, v in self.guild_locales.items() if isinstance(k, int) and k > 0}
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp_path, GUILD_LOCALES_FILE)
        except Exception:
            pass

    def _load_guild_settings(self) -> Dict[int, Dict[str, Any]]:
        if not os.path.isfile(GUILD_SETTINGS_FILE):
            return {}
        try:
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
                if entry:
                    parsed[gid] = entry
            return parsed
        except Exception:
            return {}

    def save_guild_settings(self):
        try:
            os.makedirs(os.path.dirname(GUILD_SETTINGS_FILE), exist_ok=True)
            tmp_path = f"{GUILD_SETTINGS_FILE}.tmp"
            payload = {str(k): v for k, v in self.guild_settings.items()}
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp_path, GUILD_SETTINGS_FILE)
        except Exception:
            pass

    def get_guild_settings(self, guild_id: int) -> Dict[str, Any]:
        return dict(self.guild_settings.get(guild_id, {}))

    def update_guild_setting(self, guild_id: int, **kwargs):
        if not isinstance(guild_id, int) or guild_id <= 0:
            return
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
        if changed:
            self.save_guild_settings()

    async def on_tree_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        orig = getattr(error, "original", error)
        if isinstance(orig, (discord.NotFound, discord.HTTPException)) and getattr(orig, "code", None) in (10062, 40060):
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
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(msg_text, ephemeral=True)
            else:
                await interaction.followup.send(msg_text, ephemeral=True)
        except Exception:
            pass

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, (commands.CommandNotFound, commands.NotOwner)):
            return
        await super().on_command_error(ctx, error)

    def _setup_resolver_alert(self, resolver_instance):
        resolver_instance.alert_callback = lambda msg: self.loop.call_soon_threadsafe(
            lambda: asyncio.create_task(self.send_system_alert(msg))
        )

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

    async def close(self):
        save_playback_state(self)
        if hasattr(self, "voice_reaper") and self.voice_reaper:
            self.voice_reaper.cancel_all()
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
        hot_reloadable_core = {"resolver.py", "player.py", "wavelink_node.py"}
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
        await self.tree.set_translator(CommandTranslator())
        global_cmds = sorted([f"{c.name}:{getattr(c, 'description', '')}" for c in self.tree.get_commands()])
        guild_cmds = (
            sorted([f"{c.name}:{getattr(c, 'description', '')}" for c in self.tree.get_commands(guild=discord.Object(id=SUPPORT_GUILD_ID))])
            if SUPPORT_GUILD_ID
            else []
        )
        hash_payload = f"i18n_v4_eq4|{get_localization_hash()}|{''.join(global_cmds)}|{''.join(guild_cmds)}"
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
        await self.wavelink_manager.connect_node(attempts=3, retry_delay=2.0)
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
            print(f"Audio Backend: Lavalink 4.2+ ({self.wavelink_manager.node_uri}) + AudioBridge")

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
            async def _graceful_kicked_cleanup(target_guild: discord.Guild):
                await asyncio.sleep(5.0)
                vc_now = target_guild.voice_client
                if vc_now and getattr(vc_now, "channel", None):
                    return
                gp = self.players.get(target_guild.id)
                if gp and gp.voice_client is not None and not gp.vc_is_connected():
                    if hasattr(gp, "clear_panel_buttons"):
                        await gp.clear_panel_buttons()
                    gp.voice_client = None
                    gp.destroy()
                    if self.players.get(target_guild.id) is gp:
                        self.players.pop(target_guild.id, None)
            asyncio.create_task(_graceful_kicked_cleanup(guild))
            return

        async def _disconnect_cb(guild: discord.Guild):
            p = self.players.pop(guild.id, None)
            if p:
                if hasattr(p, "clear_panel_buttons"):
                    await p.clear_panel_buttons()
                p.stop_current()
                await p.disconnect_voice()
                p.destroy()
            if guild.voice_client:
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
        resumed = getattr(payload, "resumed", False)
        uri = getattr(node, "uri", None) or self.wavelink_manager.node_uri
        print(f"[Lavalink] Node ready ({uri}, resumed={resumed})")
        if hasattr(self, "audio_bridge") and self.audio_bridge and not self.audio_bridge.is_running:
            await self.audio_bridge.start()
        if not resumed and hasattr(self, "pot_manager") and self.pot_manager:
            self.pot_manager.trigger_refresh()

    def get_player(self, guild_id: int) -> GuildPlayer:
        if guild_id not in self.players:
            self.players[guild_id] = GuildPlayer(self, guild_id, self.resolver)
        return self.players[guild_id]

bot = MusicBot()

@bot.tree.interaction_check
async def global_command_rate_limit(interaction: discord.Interaction) -> bool:
    if interaction.type != discord.InteractionType.application_command:
        return True
    ok, remaining = bot.security_gateway.enforce_cooldown(
        interaction.user.id, action_type="command", window=2.0
    )
    if not ok:
        loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
        msg = bot.i18n.get("RATE_LIMITED", loc, time=f"{remaining:.1f}")
        await interaction.response.send_message(msg, ephemeral=True)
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
    global_cmds = sorted([f"{c.name}:{getattr(c, 'description', '')}" for c in bot.tree.get_commands()])
    guild_cmds = (
        sorted([f"{c.name}:{getattr(c, 'description', '')}" for c in bot.tree.get_commands(guild=discord.Object(id=SUPPORT_GUILD_ID))])
        if SUPPORT_GUILD_ID
        else []
    )
    hash_payload = f"i18n_v4_eq4|{get_localization_hash()}|{''.join(global_cmds)}|{''.join(guild_cmds)}"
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
    if not listeners:
        return True, None
    if not interaction.user.voice or interaction.user.voice.channel != vc.channel:
        msgs = {
            "zh_TW": "你必須與機器人在同一個語音頻道中才能執行此操作。",
            "zh_CN": "你必须与机器人在同一个语音频道中才能执行此操作。",
            "en_US": "You must be in the same voice channel as the bot to perform this action.",
            "ja_JP": "この操作を行うにはボットと同じボイスチャンネルにいる必要があります。"
        }
        return False, msgs.get(loc, "You must be in the same voice channel.")
    return True, None


_AUTOCOMPLETE_THROTTLE: Dict[int, float] = {}


async def play_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    clean = (current or "").strip()[:100]
    if not clean or len(clean) < 2 or clean.startswith(("http://", "https://")):
        return []
    now_m = time.monotonic()
    last_t = _AUTOCOMPLETE_THROTTLE.get(interaction.user.id, 0.0)
    if (now_m - last_t) < 0.5:
        return []
    _AUTOCOMPLETE_THROTTLE[interaction.user.id] = now_m
    if len(_AUTOCOMPLETE_THROTTLE) > 5000:
        _AUTOCOMPLETE_THROTTLE.pop(next(iter(_AUTOCOMPLETE_THROTTLE)), None)
    try:
        suggestions = await asyncio.wait_for(bot.resolver.get_search_suggestions(clean), timeout=0.8)
        return [app_commands.Choice(name=s[:100], value=s[:100]) for s in suggestions[:5]]
    except Exception:
        return []

@bot.tree.command(name="play", description=T("Play a song or playlist from title or URL", "cmd_play"))
@app_commands.guild_only()
@app_commands.describe(search=T("Track title or supported URL (YouTube, Spotify, StreetVoice, etc.)", "arg_search"))
@app_commands.autocomplete(search=play_autocomplete)
async def play(interaction: discord.Interaction, search: str):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))

    cooldown_ok, remaining = bot.security_gateway.enforce_cooldown(interaction.user.id, action_type="play", window=2.5)
    if not cooldown_ok:
        return await interaction.response.send_message(bot.i18n.get("RATE_LIMITED", loc, time=f"{remaining:.1f}"), ephemeral=True)

    search = bot.security_gateway.sanitize_and_truncate(search)
    if not search:
        return await interaction.response.send_message(bot.i18n.get("NO_AUDIO_FOUND", loc), ephemeral=True)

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
        bot.entitlement_manager.is_patron(interaction.user.id),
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
            wl_cls = SafeWavelinkPlayer or wavelink.Player
            return await target_channel.connect(cls=wl_cls, self_deaf=True, timeout=12.0, reconnect=True)
        return await target_channel.connect(self_deaf=True, timeout=12.0, reconnect=True)

    async def _reset_stale_voice(guild_obj, stale_vc=None):
        if stale_vc is not None:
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
                if vc.channel != voice_channel:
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
                    if vc.channel != voice_channel:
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
        return await interaction.followup.send(bot.i18n.get("VOICE_CONNECT_TIMEOUT", loc))
    except Exception as e:
        resolve_task.cancel()
        if str(e) == "CHANNEL_OCCUPIED":
            msgs = {
                "zh_TW": "機器人目前正在其他語音頻道播放中，且該頻道尚有聽眾，無法切換語音頻道。",
                "zh_CN": "机器人目前正在其他语音频道播放中，且该频道尚有听众，无法切换语音频道。",
                "en_US": "The bot is currently playing in another channel with active listeners and cannot be moved.",
                "ja_JP": "ボットは現在他のチャンネルで再生中であり、リスナーがいるため移動できません。"
            }
            return await interaction.followup.send(msgs.get(loc, "Bot is playing in another channel with listeners."))
        err_type = type(e).__name__
        err_body = str(e).strip()
        err_msg = f"{err_type}: {err_body}" if err_body else err_type
        logging.getLogger("discord.voice_state").error("Voice connection error: %s", err_msg, exc_info=True)
        return await interaction.followup.send(bot.i18n.get("CONNECT_FAIL", loc, error=err_msg or "Unknown error"))

    try:
        tracks = await resolve_task
    except Exception as e:
        logging.getLogger("discord.resolver").error("Resolution error: %s", e, exc_info=True)
        tracks = []

    if not tracks:
        logging.getLogger("discord.resolver").error(f"Resolution returned empty list for search: {search}")
        return await interaction.followup.send(bot.i18n.get("NO_AUDIO_FOUND", loc))

    async with player.lock:
        current_len = len(player.queue)
        max_limit = 200 if is_patron else 100
        user_current = sum(1 for t in player.queue if t.get("requester_id") == interaction.user.id)
        user_remain = max(0, max_limit - user_current)
        guild_remain = max(0, 500 - current_len)
        allowance = min(user_remain, guild_remain)
        if allowance <= 0:
            if guild_remain <= 0:
                return await interaction.followup.send(bot.i18n.get("SERVER_QUEUE_FULL", loc))
            return await interaction.followup.send(bot.i18n.get("USER_QUOTA_REACHED", loc, limit=max_limit))

        tracks = tracks[:allowance]
        is_playing = (player.current is not None or bool(player.queue))
        for track in tracks:
            t_copy = dict(track)
            t_copy["requester_id"] = interaction.user.id
            t_copy["requester_name"] = interaction.user.display_name
            player.queue.append(t_copy)
        player.ensure_audio_task()
        if is_playing and player.queue:
            if player.is_lavalink_vc():
                if len(player.queue) == 1:
                    asyncio.create_task(player._pre_resolve_lavalink_next(player.queue[0]))
            else:
                asyncio.create_task(player._preload_upcoming_track(player.queue[0]))

    if len(tracks) == 1:
        await interaction.followup.send(bot.i18n.get("ADDED_SINGLE", loc, title=tracks[0]['title']))
    else:
        await interaction.followup.send(bot.i18n.get("ADDED_BATCH", loc, count=len(tracks)))

async def _set_language_handler(interaction: discord.Interaction, lang: app_commands.Choice[str]):
    if interaction.guild_id is None:
        return
    bot.guild_locales[interaction.guild_id] = lang.value
    bot.save_guild_locales()
    msg = bot.i18n.get("LANG_SWITCHED", lang.value)
    player = bot.players.get(interaction.guild_id)
    if player is not None:
        player._detected_locale = lang.value
    await interaction.response.send_message(msg)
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
    if player.current.get("is_live"):
        live_msgs = {
            "zh_TW": "直播串流不支援進度跳轉。",
            "zh_CN": "直播流不支持进度跳转。",
            "en_US": "Live streams cannot be seeked.",
            "ja_JP": "ライブ配信はシークできません。",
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
    await player.seek(seconds)
    await interaction.followup.send(
        bot.i18n.get("CMD_SEEKED", loc, timestamp=f"{seconds // 60:02d}:{seconds % 60:02d}")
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
    if not target_auto_disconnect:
        is_patron = await bot.entitlement_manager.can_use_247(interaction.user.id)
        if not is_patron:
            embed = discord.Embed(
                title=bot.i18n.get("PATREON_TITLE", loc),
                description=bot.i18n.get("PATREON_247_DESC", loc),
                color=0xf39c12
            )
            view = discord.ui.View()
            view.add_item(discord.ui.Button(label=bot.i18n.get("PATREON_BTN_LABEL", loc), url=PATREON_URL, style=discord.ButtonStyle.link))
            return await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
    player.auto_disconnect = target_auto_disconnect
    player.mode_247_enabled_by = interaction.user.id if not player.auto_disconnect else None
    if player.auto_disconnect and getattr(player.voice_client, "channel", None) and hasattr(bot, "voice_reaper"):
        if bot.voice_reaper.is_channel_empty(player.voice_client.channel):
            async def _dc(g: discord.Guild):
                p = bot.players.pop(g.id, None)
                if p:
                    if hasattr(p, "clear_panel_buttons"):
                        await p.clear_panel_buttons()
                    p.stop_current()
                    await p.disconnect_voice()
                    p.destroy()
            bot.voice_reaper.schedule_reap(interaction.guild, _dc)
    status = bot.i18n.get("STATUS_ON", loc) if player.auto_disconnect else bot.i18n.get("MODE_OFF", loc)
    auto_leave_label = bot.i18n.get("PANEL_AUTODISCONNECT", loc)
    await interaction.response.send_message(f"{auto_leave_label}: {status}")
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

    vc_ch = getattr(player.voice_client, "channel", None) if player.voice_client else None
    listeners = [m for m in vc_ch.members if not m.bot] if vc_ch else []
    if len(listeners) > 1:
        user_perms = getattr(interaction.user, "guild_permissions", None)
        is_admin = bool(user_perms and (user_perms.manage_guild or user_perms.administrator))
        is_owner = (interaction.user.id == getattr(bot, "owner_id", None)) or (interaction.user.id in (getattr(bot, "owner_ids", None) or ()))
        is_requester = bool(player.current_meta and interaction.user.id == player.current_meta.get("requester_id"))
        if not (is_admin or is_owner or is_requester):
            try:
                is_owner = await bot.is_owner(interaction.user)
            except Exception:
                is_owner = False
        if not (is_admin or is_owner or is_requester):
            denied_msgs = {
                "zh_TW": "多人收聽時，僅管理員或當前曲目點播者可直接使用跳轉指令。",
                "zh_CN": "多人收听时，仅管理员或当前曲目点播者可直接使用跳转指令。",
                "en_US": "When multiple listeners are present, only admins or the track requester can use /skipto.",
                "ja_JP": "複数人がリスニング中は、管理者またはリクエスト者のみ /skipto を使用できます。",
            }
            return await interaction.response.send_message(denied_msgs.get(loc, "Permission denied."), ephemeral=True)

    async with player.lock:
        if not player.queue or index < 1 or index > len(player.queue):
            return await interaction.response.send_message(bot.i18n.get("CMD_INVALID_INDEX", loc), ephemeral=True)
        del player.queue[:index - 1]
        if player.loop_mode == "single":
            player.loop_mode = "off"
        player.stop_current()
    player.ensure_audio_task()
    await interaction.response.send_message(bot.i18n.get("CMD_SKIPPED_TO", loc, index=index))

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
    if await player.pause_async():
        await interaction.response.send_message(bot.i18n.get("CMD_PAUSED", loc))
        await player.update_panel_inplace(force=True)
    else:
        await interaction.response.send_message(bot.i18n.get("CMD_NOT_PLAYING", loc), ephemeral=True)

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
    if await player.resume_async():
        await interaction.response.send_message(bot.i18n.get("CMD_RESUMED", loc))
        await player.update_panel_inplace(force=True)
    else:
        await interaction.response.send_message(bot.i18n.get("CMD_NOT_PAUSED", loc), ephemeral=True)

@bot.tree.command(name="stop", description=T("Stop playback, clear the queue, and disconnect", "cmd_stop"))
@app_commands.guild_only()
async def stop(interaction: discord.Interaction):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player:
        g_vc = interaction.guild.voice_client if interaction.guild else None
        if g_vc:
            try:
                await g_vc.disconnect(force=True)
            except Exception:
                pass
            return await interaction.response.send_message(bot.i18n.get("CMD_STOPPED", loc))
        return await interaction.response.send_message(bot.i18n.get("CMD_NOT_PLAYING", loc), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)
    await interaction.response.send_message(bot.i18n.get("CMD_STOPPED", loc))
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

    @discord.ui.button(emoji="🔄", style=discord.ButtonStyle.secondary)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
        ok, remaining = bot.security_gateway.enforce_cooldown(interaction.user.id, action_type="np_refresh", window=1.5)
        if not ok:
            return await interaction.response.send_message(
                bot.i18n.get("RATE_LIMITED", loc, time=f"{remaining:.1f}"),
                ephemeral=True,
            )
        player = bot.players.get(self.guild_id)
        if not player or not player.current:
            self.stop()
            return await interaction.response.edit_message(
                content=bot.i18n.get("CMD_NO_TRACK", loc),
                embed=None,
                view=None,
            )
        self.loc = loc
        self.refresh_btn.label = bot.i18n.get("BTN_REFRESH", loc)
        embed = _build_nowplaying_embed(player, loc)
        await interaction.response.edit_message(embed=embed, view=self)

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
    await interaction.response.defer()
    res = await bot.resolver.get_lyrics_with_meta(search_title, search_artist, duration=search_duration)
    if not res or not res.get("lyrics"):
        return await interaction.followup.send(bot.i18n.get("LYRICS_NOT_FOUND", loc, title=search_title[:150]))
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
    await interaction.followup.send(embed=embed)

@bot.tree.command(name="volume", description=T("Adjust playback volume percentage (1 - 200)", "cmd_volume"))
@app_commands.guild_only()
@app_commands.describe(level=T("Volume percentage (1 - 200)", "arg_level"))
async def volume(interaction: discord.Interaction, level: int):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    if level < 1 or level > 200:
        return await interaction.response.send_message(bot.i18n.get("CMD_VOLUME_RANGE", loc), ephemeral=True)
    player = bot.players.get(interaction.guild_id)
    if not player:
        bot.update_guild_setting(interaction.guild_id, volume=level / 100.0)
        return await interaction.response.send_message(bot.i18n.get("CMD_VOLUME_SET", loc, level=level))
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)
    try:
        await interaction.response.defer()
    except (discord.NotFound, discord.HTTPException):
        return
    await player.set_volume(level / 100.0)
    await interaction.followup.send(bot.i18n.get("CMD_VOLUME_SET", loc, level=level))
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
        return await interaction.response.send_message(bot.i18n.get("CMD_NO_TRACK", loc), ephemeral=True)
    if interaction.guild_id not in bot.guild_locales:
        player._detected_locale = loc
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)
    try:
        await interaction.response.defer(ephemeral=True)
    except (discord.NotFound, discord.HTTPException):
        return
    if preset.value != "flat":
        is_patron = await bot.entitlement_manager.can_use_equalizer(interaction.user.id)
        if not is_patron:
            embed = discord.Embed(
                title=bot.i18n.get("PATREON_TITLE", loc),
                description=bot.i18n.get("PATREON_EQ_DESC", loc),
                color=0xf39c12
            )
            view = discord.ui.View()
            view.add_item(discord.ui.Button(label=bot.i18n.get("PATREON_BTN_LABEL", loc), url=PATREON_URL, style=discord.ButtonStyle.link))
            return await interaction.followup.send(embed=embed, view=view, ephemeral=True)
    await player.set_eq(preset.value)
    player.eq_enabled_by = interaction.user.id if preset.value != "flat" else None
    eq_label = EQ_LABELS.get(loc, EQ_LABELS["zh_TW"]).get(preset.value, str(preset.name))
    await interaction.followup.send(bot.i18n.get("CMD_EQ_SET", loc, label=eq_label), ephemeral=True)

@bot.tree.command(name="shuffle", description=T("Shuffle the current playback queue", "cmd_shuffle"))
@app_commands.guild_only()
async def shuffle(interaction: discord.Interaction):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player:
        return await interaction.response.send_message(bot.i18n.get("CMD_QUEUE_TOO_SHORT", loc), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)
    async with player.lock:
        if len(player.queue) < 2:
            return await interaction.response.send_message(bot.i18n.get("CMD_QUEUE_TOO_SHORT", loc), ephemeral=True)
        random.shuffle(player.queue)
    await interaction.response.send_message(bot.i18n.get("CMD_SHUFFLED", loc))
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
        return await interaction.response.send_message(bot.i18n.get("CMD_NO_TRACK", loc), ephemeral=True)
    if interaction.guild_id not in bot.guild_locales:
        player._detected_locale = loc
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)
    player.loop_mode = mode.value
    mode_keys = {"off": "MODE_OFF", "single": "MODE_SINGLE", "queue": "MODE_QUEUE"}
    mode_label = bot.i18n.get(mode_keys.get(mode.value, "MODE_OFF"), loc)
    await interaction.response.send_message(mode_label)
    await player.update_panel_inplace(force=True)

@bot.tree.command(name="remove", description=T("Remove a specific track from the queue", "cmd_remove"))
@app_commands.guild_only()
@app_commands.describe(index=T("Queue track number (starting from 1)", "arg_index"))
async def remove(interaction: discord.Interaction, index: int):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player:
        return await interaction.response.send_message(bot.i18n.get("CMD_INVALID_INDEX", loc), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)
    async with player.lock:
        if index < 1 or index > len(player.queue):
            return await interaction.response.send_message(bot.i18n.get("CMD_INVALID_INDEX", loc), ephemeral=True)
        removed = player.queue.pop(index - 1)
    await interaction.response.send_message(bot.i18n.get("CMD_REMOVED", loc, title=removed.get("title", "Unknown")))
    await player.update_panel_inplace(force=True)

@bot.tree.command(name="clear", description=T("Clear all tracks from the queue", "cmd_clear"))
@app_commands.guild_only()
async def clear(interaction: discord.Interaction):
    loc = bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
    player = bot.players.get(interaction.guild_id)
    if not player:
        return await interaction.response.send_message(bot.i18n.get("CMD_CLEARED", loc, count=0), ephemeral=True)
    allowed, err_msg = check_voice_control_permission(interaction, player)
    if not allowed:
        return await interaction.response.send_message(err_msg, ephemeral=True)
    async with player.lock:
        count = len(player.queue)
        player.queue.clear()
    await interaction.response.send_message(bot.i18n.get("CMD_CLEARED", loc, count=count))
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
        return await interaction.response.send_message(embed=embed)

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
    await interaction.response.send_message(embed=embed)

STATE_FILE = os.path.join("/app/data" if os.path.exists("/app/data") else "data", "state_snapshot.json")

def save_playback_state(bot_instance: commands.Bot):
    state = {}
    for guild_id, player in list(bot_instance.players.items()):
        if player.voice_client and getattr(player.voice_client, "channel", None) and (player.current or player.queue):
            elapsed = 0
            if (player.vc_is_playing() or player.vc_is_paused()) and player.track_start_time > 0:
                elapsed = player.get_elapsed_seconds()
            state[str(guild_id)] = {
                "voice_channel_id": player.voice_client.channel.id,
                "text_channel_id": player.current_text_channel.id if player.current_text_channel else None,
                "current": player.current_meta or player.current,
                "elapsed": elapsed,
                "queue": list(player.queue),
                "volume": player.volume,
                "loop_mode": player.loop_mode,
                "autoplay": player.autoplay,
                "current_eq": player.current_eq,
                "eq_enabled_by": getattr(player, "eq_enabled_by", None),
            }
    if state:
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            tmp_file = f"{STATE_FILE}.tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(state, f)
            os.replace(tmp_file, STATE_FILE)
        except Exception:
            pass


async def restore_playback_state(bot_instance: commands.Bot, delay_interval: float = 1.5):
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        os.remove(STATE_FILE)
    except Exception:
        return

    sem = asyncio.Semaphore(2)

    async def _restore_single_guild(guild_id_str, data, delay_seq: float):
        await asyncio.sleep(delay_seq)
        async with sem:
            guild_id = int(guild_id_str)
            guild = bot_instance.get_guild(guild_id)
            if not guild:
                return
            v_channel = guild.get_channel(data.get("voice_channel_id"))
            if not v_channel:
                return

            player = bot_instance.get_player(guild_id)
            if data.get("text_channel_id"):
                player.current_text_channel = guild.get_channel(data["text_channel_id"])

            try:
                if not player.voice_client or not player.vc_is_connected():
                    if getattr(bot_instance, "wavelink_manager", None) and bot_instance.wavelink_manager.is_connected() and wavelink is not None:
                        wl_cls = SafeWavelinkPlayer or wavelink.Player
                        player.voice_client = await asyncio.wait_for(
                            v_channel.connect(cls=wl_cls, self_deaf=True, timeout=10.0, reconnect=True),
                            timeout=10.0,
                        )
                    else:
                        player.voice_client = await asyncio.wait_for(v_channel.connect(self_deaf=True, timeout=10.0), timeout=10.0)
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
            saved_eq = data.get("current_eq", "flat")
            saved_eq_by = data.get("eq_enabled_by")
            if saved_eq != "flat" and saved_eq in EQ_LABELS["zh_TW"]:
                is_eq_patron = False
                if saved_eq_by and hasattr(bot_instance, "entitlement_manager"):
                    is_eq_patron = await bot_instance.entitlement_manager.can_use_equalizer(int(saved_eq_by))
                if is_eq_patron:
                    player.current_eq = saved_eq
                    player.eq_enabled_by = int(saved_eq_by)
                else:
                    player.current_eq = "flat"
                    player.eq_enabled_by = None
            else:
                player.current_eq = "flat"
                player.eq_enabled_by = None

            restored_queue = list(data.get("queue", []))
            current_item = data.get("current")
            if current_item:
                seek_pos = data.get("elapsed", 0)
                if seek_pos > 0:
                    current_item["start_offset"] = seek_pos
                restored_queue.insert(0, current_item)

            async with player.lock:
                player.queue = restored_queue
            player.ensure_audio_task()

    tasks = [_restore_single_guild(gid, d, idx * delay_interval) for idx, (gid, d) in enumerate(state.items())]
    await asyncio.gather(*tasks, return_exceptions=True)

async def perform_hot_reload(bot_instance: commands.Bot) -> tuple[bool, str]:
    global GuildPlayer, QueuePaginator, UniversalResolver, EQ_LABELS, WavelinkManager, SafeWavelinkPlayer
    try:
        import importlib
        import core.wavelink_node
        import core.pot_manager
        import core.resolver
        import core.player
        bot_instance.i18n._load_locales()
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
        if getattr(bot_instance, "wavelink_manager", None) is not None:
            bot_instance.wavelink_manager.__class__ = WavelinkManager
            if not hasattr(bot_instance.wavelink_manager, "_reconnect_task"):
                bot_instance.wavelink_manager._reconnect_task = None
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
            if not hasattr(p, "_active_playable_id"):
                p._active_playable_id = None
            if not hasattr(p, "_pending_seek_pos"):
                p._pending_seek_pos = None
                p._pending_seek_at = 0.0
            if not hasattr(p, "_disconnected_since"):
                p._disconnected_since = 0.0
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
        if not await bot.is_owner(interaction.user):
            return await interaction.response.send_message("Only the bot owner can reload modules.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        success, msg = await perform_hot_reload(bot)
        await interaction.followup.send(msg, ephemeral=True)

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
        if not await bot.is_owner(interaction.user):
            return await interaction.response.send_message("Only the bot owner can use this command.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        success, failed = await execute_server_broadcast(bot, message, title)
        await interaction.followup.send(f"Broadcast complete: Sent to {success} guilds ({failed} failed/skipped).", ephemeral=True)

if __name__ == "__main__":
    if not os.getenv("DISCORD_TOKEN"):
        for env_path in (os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"), os.path.join(os.getcwd(), ".env")):
            if os.path.isfile(env_path):
                with open(env_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            os.environ.setdefault(k.strip(), v.strip().strip("'\""))
                break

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