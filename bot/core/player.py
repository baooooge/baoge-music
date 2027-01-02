import os
import sys
import copy
import contextlib
import logging
import asyncio
import random
import math
import time
import re
from typing import Optional, List, Dict, Any, Set
import discord
try:
    import wavelink
except ImportError:
    wavelink = None
try:
    from core.wavelink_node import LAVALINK_EQ_PRESETS
except ImportError:
    LAVALINK_EQ_PRESETS = {
        "flat": [],
        "bass": [{"band": 0, "gain": 0.22}, {"band": 1, "gain": 0.20}, {"band": 2, "gain": 0.16}, {"band": 3, "gain": 0.10}],
        "vocal": [{"band": 0, "gain": -0.12}, {"band": 1, "gain": -0.12}, {"band": 2, "gain": -0.12}, {"band": 7, "gain": 0.10}, {"band": 8, "gain": 0.18}, {"band": 9, "gain": 0.20}, {"band": 10, "gain": 0.16}, {"band": 11, "gain": 0.10}, {"band": 13, "gain": -0.08}, {"band": 14, "gain": -0.08}],
        "treble": [{"band": 10, "gain": 0.08}, {"band": 11, "gain": 0.14}, {"band": 12, "gain": 0.20}, {"band": 13, "gain": 0.24}, {"band": 14, "gain": 0.24}],
    }

if not discord.opus.is_loaded():
    candidates = [
        "libopus.so.0",
        "libopus.so",
        "opus",
        "opus.dll",
        "libopus-0.x64.dll",
        "libopus-0.dll",
        os.path.join(os.getcwd(), "opus.dll"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "opus.dll")
    ]
    if hasattr(discord, "__file__") and discord.__file__:
        candidates.append(os.path.join(os.path.dirname(discord.__file__), "bin", "libopus-0.x64.dll"))
    for opus_candidate in candidates:
        try:
            discord.opus.load_opus(opus_candidate)
            if discord.opus.is_loaded():
                break
        except Exception:
            pass

_DYING_TASKS: Set[asyncio.Task] = set()
_BENIGN_DISCORD_ERROR_CODES = (10008, 10015, 10062, 40060, 50027)


def _is_benign_discord_error(err: Exception) -> bool:
    code = getattr(err, "code", None)
    if code in _BENIGN_DISCORD_ERROR_CODES:
        return True
    err_str = str(err)
    return any(str(c) in err_str for c in _BENIGN_DISCORD_ERROR_CODES)


async def _safe_interaction_reply(
    interaction: discord.Interaction,
    *,
    content: Optional[str] = None,
    embed: Optional[discord.Embed] = None,
    view: Optional[discord.ui.View] = None,
    ephemeral: bool = True,
    allowed_mentions: Optional[discord.AllowedMentions] = None,
    edit: bool = False,
) -> None:
    try:
        kwargs: Dict[str, Any] = {}
        if content is not None:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if view is not None:
            kwargs["view"] = view
        elif edit:
            kwargs["view"] = None
        if edit:
            if not interaction.response.is_done():
                await interaction.response.edit_message(**kwargs)
            else:
                await interaction.edit_original_response(**kwargs)
            return
        kwargs["ephemeral"] = ephemeral
        if allowed_mentions is not None:
            kwargs["allowed_mentions"] = allowed_mentions
        elif not ephemeral:
            kwargs["allowed_mentions"] = discord.AllowedMentions.none()
        if not interaction.response.is_done():
            await interaction.response.send_message(**kwargs)
        else:
            await interaction.followup.send(**kwargs)
    except (discord.NotFound, discord.HTTPException):
        pass


async def _safe_interaction_modal(interaction: discord.Interaction, modal: discord.ui.Modal) -> bool:
    try:
        await interaction.response.send_modal(modal)
        return True
    except (discord.NotFound, discord.HTTPException):
        return False

EQ_PRESETS = {
    "flat": "",
    "bass": "bass=g=7:f=110:w=0.6",
    "vocal": "equalizer=f=1000:width_type=h:width=200:g=5,equalizer=f=3000:width_type=h:width=500:g=4,highpass=f=200,lowpass=f=8000",
    "treble": "treble=g=8:f=6000:w=0.6"
}

EQ_LABELS = {
    "zh_TW": {
        "flat": "關閉",
        "bass": "重低音",
        "vocal": "人聲",
        "treble": "高音"
    },
    "zh_CN": {
        "flat": "关闭",
        "bass": "重低音",
        "vocal": "人声",
        "treble": "高音"
    },
    "en_US": {
        "flat": "Off",
        "bass": "Bass",
        "vocal": "Vocal",
        "treble": "Treble"
    },
    "ja_JP": {
        "flat": "オフ",
        "bass": "重低音",
        "vocal": "ボーカル",
        "treble": "高音"
    }
}

FILTER_LABELS = {
    "zh_TW": {
        "off": "關閉",
        "nightcore": "Nightcore (加速升調)",
        "8d": "8D 環繞音效",
        "vaporwave": "Vaporwave (慢速降調)",
        "karaoke": "KTV 消人聲",
        "lowpass": "柔和低通濾波"
    },
    "zh_CN": {
        "off": "关闭",
        "nightcore": "Nightcore (加速升调)",
        "8d": "8D 环绕音效",
        "vaporwave": "Vaporwave (慢速降调)",
        "karaoke": "KTV 消人声",
        "lowpass": "柔和低通滤波"
    },
    "en_US": {
        "off": "Off",
        "nightcore": "Nightcore",
        "8d": "8D Audio",
        "vaporwave": "Vaporwave",
        "karaoke": "Karaoke",
        "lowpass": "Soft Low-Pass"
    },
    "ja_JP": {
        "off": "オフ",
        "nightcore": "ナイトコア",
        "8d": "8D 立体音響",
        "vaporwave": "ヴェイパーウェイヴ",
        "karaoke": "カラオケ",
        "lowpass": "ローパスフィルタ"
    }
}

DEFAULT_BEFORE_OPTS = (
    "-loglevel fatal -nostats -reconnect 1 -reconnect_streamed 1 "
    "-reconnect_on_network_error 1 -reconnect_on_http_error 5xx,429 "
    "-reconnect_delay_max 5 -probesize 512k -analyzeduration 1500000 "
    "-fflags nobuffer+fastseek -flush_packets 1"
)

_MAX_REASONABLE_DURATION_SEC = 86400 * 30  # Reject Lavaplayer Long.MAX_VALUE (9223372036854775807 ms) sentinels


def _sanitize_duration_sec(raw: Any) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    try:
        sec = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return 0
    if sec <= 0 or sec > _MAX_REASONABLE_DURATION_SEC:
        return 0
    return sec


def _format_ts(seconds: int) -> str:
    sec = max(0, int(seconds))
    if sec >= 3600:
        return f"{sec // 3600}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"
    return f"{sec // 60:02d}:{sec % 60:02d}"


def _playable_duration_sec(playable: Any, used_bridge: bool = False) -> int:
    if playable is None or used_bridge or bool(getattr(playable, "is_stream", False)):
        return 0
    raw_ms = getattr(playable, "length", 0) or 0
    try:
        ms = int(raw_ms)
    except (TypeError, ValueError, OverflowError):
        return 0
    if ms <= 0 or ms >= _MAX_REASONABLE_DURATION_SEC * 1000:
        return 0
    return ms // 1000


def _has_dj_permission(bot: Any, guild: Any, user: Any, voice_channel: Any = None) -> tuple[bool, Optional[int]]:
    if guild is None or bot is None or not hasattr(bot, "get_guild_settings"):
        return True, None
    settings = bot.get_guild_settings(guild.id)
    try:
        dj_role_id = int(settings.get("dj_role_id") or 0)
    except (TypeError, ValueError):
        dj_role_id = 0
    if dj_role_id <= 0:
        return True, None

    owner_id = getattr(bot, "owner_id", None)
    owner_ids = getattr(bot, "owner_ids", None)
    if owner_id is not None and getattr(user, "id", None) == owner_id:
        return True, dj_role_id
    if owner_ids and getattr(user, "id", None) in owner_ids:
        return True, dj_role_id

    perms = getattr(user, "guild_permissions", None)
    if perms and (getattr(perms, "administrator", False) or getattr(perms, "manage_guild", False)):
        return True, dj_role_id

    if voice_channel is not None:
        listeners = [m for m in getattr(voice_channel, "members", ()) if not getattr(m, "bot", False)]
        if len(listeners) <= 1:
            return True, dj_role_id

    roles = getattr(user, "roles", ()) or ()
    if any(getattr(r, "id", None) == dj_role_id for r in roles):
        return True, dj_role_id
    return False, dj_role_id

class SafeFFmpegPCMAudio(discord.FFmpegPCMAudio):
    def __init__(self, source, *args, **kwargs):
        if "executable" not in kwargs:
            if sys.platform == "win32":
                repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                candidates = [
                    os.path.join(os.getcwd(), "ffmpeg.exe"),
                    os.path.join(repo_root, "ffmpeg.exe"),
                    "ffmpeg.exe",
                    "ffmpeg"
                ]
                for c in candidates:
                    if os.path.isfile(c):
                        kwargs["executable"] = c
                        break
            else:
                kwargs["executable"] = "ffmpeg"
        super().__init__(source, *args, **kwargs)

    def cleanup(self):
        proc = self._process
        if proc is None:
            return
        self._process = None
        try:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.2)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=0.1)
                    except Exception:
                        pass
            if proc.stdin:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if proc.stdout:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            if proc.stderr:
                try:
                    proc.stderr.close()
                except Exception:
                    pass
        except Exception:
            pass

class SkipToModal(discord.ui.Modal):
    def __init__(self, player, locale: Optional[str] = None):
        loc = locale or player.locale
        titles = {
            "zh_TW": "跳至指定曲目",
            "zh_CN": "跳至指定曲目",
            "en_US": "Skip to Track",
            "ja_JP": "指定曲へジャンプ"
        }
        super().__init__(title=titles.get(loc, "Skip to Track"))
        self.player = player
        self.modal_locale = loc
        labels = {
            "zh_TW": "輸入歌曲序號",
            "zh_CN": "输入歌曲序号",
            "en_US": "Enter track number",
            "ja_JP": "曲番号を入力"
        }
        self.index_input = discord.ui.TextInput(
            label=labels.get(loc, "Track Number"),
            placeholder="3",
            min_length=1,
            max_length=4,
            required=True
        )
        self.add_item(self.index_input)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        if isinstance(error, (discord.NotFound, discord.HTTPException)) and _is_benign_discord_error(error):
            return
        await super().on_error(interaction, error)

    async def on_submit(self, interaction: discord.Interaction):
        if hasattr(self.player.bot, "get_guild_locale"):
            loc = self.player.bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
        else:
            loc = self.modal_locale or self.player.locale

        vc = self.player.voice_client
        vc_ch = getattr(vc, "channel", None) if vc else None
        listeners = [m for m in getattr(vc_ch, "members", ()) if not getattr(m, "bot", False)] if vc_ch else []
        if vc_ch is not None:
            if listeners and (not interaction.user.voice or interaction.user.voice.channel != vc_ch):
                msgs = {
                    "zh_TW": "你必須與機器人在同一個語音頻道中才能跳轉曲目。",
                    "zh_CN": "你必须与机器人在同一个语音频道中才能跳转曲目。",
                    "en_US": "You must be in the same voice channel as the bot.",
                    "ja_JP": "ボットと同じボイスチャンネルにいる必要があります。"
                }
                return await _safe_interaction_reply(interaction, content=msgs.get(loc, "You must be in the bot's voice channel."), ephemeral=True)
            dj_vc = None if (not listeners and not self.player.auto_disconnect) else vc_ch
            dj_ok, dj_role_id = _has_dj_permission(self.player.bot, interaction.guild, interaction.user, dj_vc)
            if not dj_ok and dj_role_id:
                return await _safe_interaction_reply(
                    interaction,
                    content=self.player.bot.i18n.get("CMD_DJROLE_REQUIRED", loc, role=f"<@&{dj_role_id}>"),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )

        try:
            target_index = int(self.index_input.value)
        except ValueError:
            msgs = {
                "zh_TW": "請輸入有效的數字！",
                "zh_CN": "请输入有效的数字！",
                "en_US": "Please enter a valid number!",
                "ja_JP": "有効な数値を入力してください！"
            }
            return await _safe_interaction_reply(interaction, content=msgs.get(loc, "Invalid number!"), ephemeral=True)

        try:
            await interaction.response.defer(ephemeral=False)
        except (discord.NotFound, discord.HTTPException):
            return

        err_msg = None
        async with self.player.lock:
            q_len = len(self.player.queue)
            if target_index < 1 or target_index > q_len:
                msgs = {
                    "zh_TW": f"無效序號，目前隊列共有 1 到 {q_len} 首。",
                    "zh_CN": f"无效序号，当前队列共有 1 到 {q_len} 首。",
                    "en_US": f"Invalid number. Queue range is 1 to {q_len}.",
                    "ja_JP": f"無効な番号です。1 〜 {q_len} の範囲で入力してください。"
                }
                err_msg = msgs.get(loc, "Invalid range.")
            else:
                if len(listeners) > 1:
                    is_owner = getattr(self.player.bot, "owner_id", None) == interaction.user.id or interaction.user.id in (getattr(self.player.bot, "owner_ids", None) or ())
                    perms = getattr(interaction.user, "guild_permissions", None)
                    is_admin = bool(perms and (perms.administrator or perms.manage_guild))
                    settings = self.player.bot.get_guild_settings(interaction.guild_id) if hasattr(self.player.bot, "get_guild_settings") else {}
                    dj_id = int(settings.get("dj_role_id") or 0)
                    is_dj = bool(dj_id > 0 and any(r.id == dj_id for r in (getattr(interaction.user, "roles", ()) or ())))
                    is_requester = (self.player.queue[target_index - 1].get("requester_id") == interaction.user.id)
                    if not (is_admin or is_owner or is_dj or is_requester):
                        msgs = {
                            "zh_TW": "多人聽歌時，只有管理員、DJ 身分組或目標歌曲點播者才能跳轉。",
                            "zh_CN": "多人听歌时，只有管理员、DJ 身份组或目标歌曲点播者才能跳转。",
                            "en_US": "Only an admin, DJ role member, or track requester can jump tracks while others are listening.",
                            "ja_JP": "複数人で聴いている時は、管理者・DJ・リクエスト者のみジャンプできます。"
                        }
                        err_msg = msgs.get(loc, "Permission denied.")
                if not err_msg:
                    del self.player.queue[:target_index - 1]
                    if self.player.loop_mode == "single":
                        self.player.loop_mode = "off"
                    self.player.stop_current()

        if err_msg:
            return await _safe_interaction_reply(interaction, content=err_msg, ephemeral=True)

        self.player.ensure_audio_task()
        msgs = {
            "zh_TW": f"已跳至第 {target_index} 首歌曲。",
            "zh_CN": f"已跳至第 {target_index} 首歌曲。",
            "en_US": f"Skipped to track #{target_index}.",
            "ja_JP": f"#{target_index} 曲目へジャンプしました。"
        }
        await _safe_interaction_reply(
            interaction,
            content=f"{interaction.user.mention} {msgs.get(loc, 'Skipped.')}",
            ephemeral=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

class EQSelect(discord.ui.Select):
    def __init__(self, player):
        self.player = player
        loc = player.locale
        labels = EQ_LABELS.get(loc, EQ_LABELS["zh_TW"])
        options = [
            discord.SelectOption(label=labels["flat"], value="flat", default=(player.current_eq == "flat")),
            discord.SelectOption(label=labels["bass"], value="bass", default=(player.current_eq == "bass")),
            discord.SelectOption(label=labels["vocal"], value="vocal", default=(player.current_eq == "vocal")),
            discord.SelectOption(label=labels["treble"], value="treble", default=(player.current_eq == "treble")),
        ]
        placeholder = player.bot.i18n.get("EQ_PLACEHOLDER", loc)
        super().__init__(placeholder=placeholder, min_values=1, max_values=1, options=options, row=4)

    async def callback(self, interaction: discord.Interaction):
        selected = self.values[0]
        if hasattr(self.player.bot, "get_guild_locale"):
            loc = self.player.bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
        else:
            loc = self.player.locale
        try:
            await interaction.response.defer(ephemeral=True)
        except (discord.NotFound, discord.HTTPException):
            return

        if selected != "flat" and hasattr(self.player.bot, "entitlement_manager"):
            is_patron = await self.player.bot.entitlement_manager.can_use_equalizer(
                interaction.user.id,
                interaction.guild_id,
            )
            if not is_patron:
                patreon_url = os.getenv("PATREON_URL", "https://patreon.bybaoge.com/")
                embed = discord.Embed(
                    title=self.player.bot.i18n.get("PATREON_TITLE", loc),
                    description=self.player.bot.i18n.get("PATREON_EQ_DESC", loc),
                    color=0xf39c12
                )
                view = discord.ui.View()
                view.add_item(discord.ui.Button(label=self.player.bot.i18n.get("PATREON_BTN_LABEL", loc), url=patreon_url, style=discord.ButtonStyle.link))
                return await _safe_interaction_reply(interaction, embed=embed, view=view, ephemeral=True)

        if selected != "flat":
            self.player.eq_enabled_by = interaction.user.id
        else:
            self.player.eq_enabled_by = None
        await self.player.set_eq(selected)
        label = EQ_LABELS.get(loc, EQ_LABELS["zh_TW"])[selected]
        await _safe_interaction_reply(
            interaction,
            content=self.player.bot.i18n.get("CMD_EQ_SET", loc, label=label),
            ephemeral=True,
        )

class PlayerControls(discord.ui.View):
    def __init__(self, player):
        super().__init__(timeout=None)
        self.player = player
        loc = player.locale
        i18n = player.bot.i18n

        # Row 0: Core transport controls
        self.prev_btn.label = None
        self.prev_btn.emoji = "⏮️"
        is_paused = player.vc_is_paused() if hasattr(player, "vc_is_paused") else False
        self.play_btn.label = None
        self.play_btn.emoji = "▶️" if is_paused else "⏸️"
        self.play_btn.style = discord.ButtonStyle.danger if is_paused else discord.ButtonStyle.success
        self.skip_btn.label = None
        self.skip_btn.emoji = "⏭️"
        self.stop_btn.label = i18n.get("BTN_STOP", loc)

        # Row 1: Queue & lyrics tools
        q_count = len(getattr(player, "queue", []) or [])
        q_label = i18n.get("BTN_QUEUE", loc)
        self.queue_btn.label = f"{q_label} ({q_count})" if q_count > 0 else q_label
        self.lyrics_btn.label = i18n.get("BTN_LYRICS", loc)
        self.skipto_btn.label = i18n.get("BTN_SKIPTO", loc)
        self.shuffle_btn.label = i18n.get("BTN_SHUFFLE", loc)

        # Row 2: Seek & playback modes
        self.rewind_15.label = i18n.get("BTN_REWIND", loc)
        self.fast_forward_15.label = i18n.get("BTN_FORWARD", loc)
        loop_mode = getattr(player, "loop_mode", "off")
        if loop_mode == "single":
            self.loop_btn.label = f"{i18n.get('BTN_LOOP', loc)}: {i18n.get('MODE_SINGLE', loc)}"
            self.loop_btn.style = discord.ButtonStyle.success
        elif loop_mode == "queue":
            self.loop_btn.label = f"{i18n.get('BTN_LOOP', loc)}: {i18n.get('MODE_QUEUE', loc)}"
            self.loop_btn.style = discord.ButtonStyle.success
        else:
            self.loop_btn.label = i18n.get("BTN_LOOP", loc)
            self.loop_btn.style = discord.ButtonStyle.secondary
        self.autoplay_btn.label = i18n.get("BTN_AUTOPLAY", loc)
        self.autoplay_btn.style = discord.ButtonStyle.success if getattr(player, "autoplay", False) else discord.ButtonStyle.secondary

        # Row 3: Volume & clear
        self.voldown_btn.label = i18n.get("BTN_VOL_DOWN", loc)
        self.volup_btn.label = i18n.get("BTN_VOL_UP", loc)
        self.volreset_btn.label = i18n.get("BTN_VOL_RESET", loc)
        self.clear_btn.label = i18n.get("BTN_CLEAR", loc)

        # Row 4: Equalizer select
        self.add_item(EQSelect(player))

    def _resolve_loc(self, interaction: discord.Interaction) -> str:
        if hasattr(self.player.bot, "get_guild_locale"):
            return self.player.bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
        return self.player.locale

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        if isinstance(error, (discord.NotFound, discord.HTTPException)) and _is_benign_discord_error(error):
            return
        await super().on_error(interaction, error, item)

    async def _safe_send(
        self,
        interaction: discord.Interaction,
        content: str = None,
        embed: discord.Embed = None,
        view: discord.ui.View = None,
        ephemeral: bool = True,
        allowed_mentions: Optional[discord.AllowedMentions] = None,
    ):
        await _safe_interaction_reply(
            interaction,
            content=content,
            embed=embed,
            view=view,
            ephemeral=ephemeral,
            allowed_mentions=allowed_mentions,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        loc = self._resolve_loc(interaction)
        if self.player.voice_client and self.player.voice_client.channel:
            listeners = [m for m in self.player.voice_client.channel.members if not m.bot]
            if listeners:
                if not interaction.user.voice or interaction.user.voice.channel != self.player.voice_client.channel:
                    msgs = {
                        "zh_TW": "你必須與機器人在同一個語音頻道中才能操作面板。",
                        "zh_CN": "你必须与机器人在同一个语音频道中才能操作面板。",
                        "en_US": "You must be in the same voice channel as the bot to control playback.",
                        "ja_JP": "再生を操作するにはボットと同じボイスチャンネルにいる必要があります。"
                    }
                    await self._safe_send(interaction, msgs.get(loc, "You must be in the bot's voice channel."), ephemeral=True)
                    return False

        if hasattr(self.player.bot, "security_gateway"):
            ok, remaining = self.player.bot.security_gateway.enforce_cooldown(
                interaction.user.id, action_type="button", window=1.2
            )
            if not ok:
                i18n = self.player.bot.i18n
                msg = i18n.get("RATE_LIMITED", loc, time=f"{remaining:.1f}")
                await self._safe_send(interaction, msg, ephemeral=True)
                return False

        clicked_id = (interaction.data or {}).get("custom_id") if isinstance(interaction.data, dict) else None
        read_only_ids = (
            getattr(self.queue_btn, "custom_id", None),
            getattr(self.lyrics_btn, "custom_id", None),
        )
        if clicked_id not in read_only_ids:
            vc_ch = self.player.voice_client.channel if self.player.voice_client else None
            listeners_for_dj = [m for m in getattr(vc_ch, "members", ()) if not getattr(m, "bot", False)] if vc_ch else []
            dj_vc = None if (not listeners_for_dj and not self.player.auto_disconnect) else vc_ch
            dj_ok, dj_role_id = _has_dj_permission(self.player.bot, interaction.guild, interaction.user, dj_vc)
            if not dj_ok and dj_role_id:
                msg = self.player.bot.i18n.get("CMD_DJROLE_REQUIRED", loc, role=f"<@&{dj_role_id}>")
                await self._safe_send(
                    interaction,
                    msg,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return False
        return True

    @discord.ui.button(emoji="⏮️", style=discord.ButtonStyle.secondary, row=0)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.player.play_previous(interaction)

    @discord.ui.button(emoji="⏸️", style=discord.ButtonStyle.success, row=0)
    async def play_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = self._resolve_loc(interaction)
        i18n = self.player.bot.i18n
        if not self.player.voice_client:
            msgs = {
                "zh_TW": "目前沒有連線至語音頻道。",
                "zh_CN": "当前未连接到语音频道。",
                "en_US": "Not connected to any voice channel.",
                "ja_JP": "ボイスチャンネルに接続されていません。"
            }
            return await self._safe_send(interaction, msgs.get(loc, "Not connected."), ephemeral=True)
        if self.player.vc_is_paused():
            try:
                await interaction.response.defer(ephemeral=False)
            except (discord.NotFound, discord.HTTPException):
                return
            ok = await self.player.resume_async()
            if not ok:
                return await self._safe_send(interaction, i18n.get("CMD_NOT_PLAYING", loc), ephemeral=True)
            await self._safe_send(interaction, f"{interaction.user.mention} {i18n.get('CMD_RESUMED', loc)}", ephemeral=False)
        elif self.player.vc_is_playing():
            try:
                await interaction.response.defer(ephemeral=False)
            except (discord.NotFound, discord.HTTPException):
                return
            ok = await self.player.pause_async()
            if not ok:
                return await self._safe_send(interaction, i18n.get("CMD_NOT_PLAYING", loc), ephemeral=True)
            await self._safe_send(interaction, f"{interaction.user.mention} {i18n.get('CMD_PAUSED', loc)}", ephemeral=False)
        else:
            await self._safe_send(interaction, i18n.get("CMD_NOT_PLAYING", loc), ephemeral=True)
            return
        asyncio.create_task(self.player.update_panel_inplace(force=True))

    @discord.ui.button(emoji="⏭️", style=discord.ButtonStyle.secondary, row=0)
    async def skip_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.player.process_skip(interaction)

    @discord.ui.button(label="停止", style=discord.ButtonStyle.danger, row=0)
    async def stop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = self._resolve_loc(interaction)
        msgs = {
            "zh_TW": "已清空隊列並離開語音頻道。",
            "zh_CN": "已清空队列并离开语音频道。",
            "en_US": "Stopped playback and disconnected.",
            "ja_JP": "再生を停止し、ボイスチャンネルから退出しました。"
        }
        await self._safe_send(interaction, f"{interaction.user.mention} {msgs.get(loc, 'Stopped.')}", ephemeral=False)
        async with self.player.lock:
            self.player.autoplay = False
            self.player.loop_mode = "off"
            self.player.current = None
            self.player.current_meta = None
            self.player.stop_ticker()
            self.player.destroy()
        await self.player.clear_panel_buttons()
        await self.player.disconnect_voice()
        if hasattr(self.player.bot, "players") and self.player.bot.players.get(self.player.guild_id) is self.player:
            self.player.bot.players.pop(self.player.guild_id, None)

    @discord.ui.button(label="隊列", style=discord.ButtonStyle.secondary, row=1)
    async def queue_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = self._resolve_loc(interaction)
        paginator = QueuePaginator(self.player.queue, self.player.current, locale=loc)
        await self._safe_send(interaction, embed=paginator.make_embed(), view=paginator, ephemeral=True)
        try:
            paginator.message = await interaction.original_response()
        except Exception:
            pass

    @discord.ui.button(label="歌詞", style=discord.ButtonStyle.secondary, row=1)
    async def lyrics_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = self._resolve_loc(interaction)
        i18n = self.player.bot.i18n
        if not self.player.current and not self.player.current_meta:
            return await self._safe_send(interaction, i18n.get("LYRICS_NO_TRACK", loc), ephemeral=True)
        try:
            await interaction.response.defer(ephemeral=True)
        except (discord.NotFound, discord.HTTPException):
            return
        meta = self.player.current_meta or {}
        curr = self.player.current or {}
        track_title = meta.get("track_name") or curr.get("title") or meta.get("title") or ""
        track_artist = meta.get("artist_name") or curr.get("uploader") or meta.get("uploader") or ""
        if track_artist in ("Unknown", "YouTube", "StreetVoice", "Bilibili", "SoundCloud"):
            track_artist = ""
        track_dur = int(curr.get("duration") or meta.get("duration") or 0)
        res = await self.player.bot.resolver.get_lyrics_with_meta(track_title, track_artist, duration=track_dur)
        if not res or not res.get("lyrics"):
            return await self._safe_send(interaction, i18n.get("LYRICS_NOT_FOUND", loc, title=track_title), ephemeral=True)
        lyrics_body = res["lyrics"]
        matched_artist = res.get("matched_artist") or "Unknown"
        matched_track = res.get("matched_title") or track_title
        prefix = ""
        if res.get("confidence") == "uncertain":
            prefix = f"> {i18n.get('LYRICS_UNCERTAIN_NOTE', loc, artist=matched_artist, track=matched_track)}\n\n"
        max_body = max(500, 3950 - len(prefix))
        display_lyrics = lyrics_body if len(lyrics_body) <= max_body else lyrics_body[: max_body - 3] + "..."
        embed = discord.Embed(
            title=i18n.get("LYRICS_TITLE", loc, title=matched_track or track_title)[:256],
            description=f"{prefix}{display_lyrics}",
            color=0xf39c12 if res.get("confidence") == "uncertain" else 0x3498db,
        )
        embed.set_footer(text=i18n.get("LYRICS_FOOTER_MATCHED", loc, artist=matched_artist, track=matched_track)[:2048])
        await self._safe_send(interaction, embed=embed, ephemeral=True)

    @discord.ui.button(label="跳至指定", style=discord.ButtonStyle.secondary, row=1)
    async def skipto_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = self._resolve_loc(interaction)
        if not self.player.queue:
            msgs = {
                "zh_TW": "目前隊列中沒有後續曲目可跳轉。",
                "zh_CN": "当前队列中没有后续曲目可跳转。",
                "en_US": "Queue is empty.",
                "ja_JP": "キューが空です。"
            }
            return await self._safe_send(interaction, msgs.get(loc, "Queue empty."), ephemeral=True)
        await _safe_interaction_modal(interaction, SkipToModal(self.player, locale=loc))

    @discord.ui.button(label="打亂", style=discord.ButtonStyle.secondary, row=1)
    async def shuffle_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = self._resolve_loc(interaction)
        try:
            await interaction.response.defer(ephemeral=False)
        except (discord.NotFound, discord.HTTPException):
            return
        enough = True
        async with self.player.lock:
            if len(self.player.queue) < 2:
                enough = False
            else:
                random.shuffle(self.player.queue)
        if not enough:
            msgs = {
                "zh_TW": "佇列歌曲不足以打亂。",
                "zh_CN": "队列歌曲不足以打乱。",
                "en_US": "Not enough tracks to shuffle.",
                "ja_JP": "シャッフルできる曲が足りません。"
            }
            return await self._safe_send(interaction, msgs.get(loc, "Not enough tracks."), ephemeral=True)
        msgs = {
            "zh_TW": "已隨機打亂佇列順序。",
            "zh_CN": "已随机打乱队列顺序。",
            "en_US": "Queue shuffled.",
            "ja_JP": "キューの曲順をシャッフルしました。"
        }
        await self._safe_send(interaction, f"{interaction.user.mention} {msgs.get(loc, 'Shuffled.')}", ephemeral=False)
        asyncio.create_task(self.player.update_panel_inplace(force=True))

    @discord.ui.button(label="-15s", style=discord.ButtonStyle.secondary, row=2)
    async def rewind_15(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = self._resolve_loc(interaction)
        i18n = self.player.bot.i18n
        if not self.player.voice_client or not self.player.current:
            return await self._safe_send(interaction, i18n.get("CMD_NOT_PLAYING", loc), ephemeral=True)
        if not self.player.can_seek():
            live_msgs = {
                "zh_TW": "目前串流不支援進度跳轉。",
                "zh_CN": "当前流不支持进度跳转。",
                "en_US": "This stream cannot be seeked.",
                "ja_JP": "このストリームはシークできません。"
            }
            return await self._safe_send(interaction, live_msgs.get(loc, "Live stream."), ephemeral=True)
        current_pos = self.player.get_elapsed_seconds()
        new_pos = max(0, current_pos - 15)
        try:
            await interaction.response.defer(ephemeral=False)
        except (discord.NotFound, discord.HTTPException):
            return
        ok = await self.player.seek(new_pos)
        if not ok:
            return await self._safe_send(interaction, i18n.get("CMD_NOT_PLAYING", loc), ephemeral=True)
        await self._safe_send(
            interaction,
            f"{interaction.user.mention} {i18n.get('CMD_SEEKED', loc, timestamp=_format_ts(new_pos))}",
            ephemeral=False,
        )

    @discord.ui.button(label="+15s", style=discord.ButtonStyle.secondary, row=2)
    async def fast_forward_15(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = self._resolve_loc(interaction)
        i18n = self.player.bot.i18n
        if not self.player.voice_client or not self.player.current:
            return await self._safe_send(interaction, i18n.get("CMD_NOT_PLAYING", loc), ephemeral=True)
        if not self.player.can_seek():
            live_msgs = {
                "zh_TW": "目前串流不支援進度跳轉。",
                "zh_CN": "当前流不支持进度跳转。",
                "en_US": "This stream cannot be seeked.",
                "ja_JP": "このストリームはシークできません。"
            }
            return await self._safe_send(interaction, live_msgs.get(loc, "Live stream."), ephemeral=True)
        current_pos = self.player.get_elapsed_seconds()
        dur = _sanitize_duration_sec(self.player.current.get("duration"))
        new_pos = current_pos + 15
        if dur > 0:
            new_pos = min(new_pos, max(0, dur - 1))
        try:
            await interaction.response.defer(ephemeral=False)
        except (discord.NotFound, discord.HTTPException):
            return
        ok = await self.player.seek(new_pos)
        if not ok:
            return await self._safe_send(interaction, i18n.get("CMD_NOT_PLAYING", loc), ephemeral=True)
        await self._safe_send(
            interaction,
            f"{interaction.user.mention} {i18n.get('CMD_SEEKED', loc, timestamp=_format_ts(new_pos))}",
            ephemeral=False,
        )

    @discord.ui.button(label="循環", style=discord.ButtonStyle.secondary, row=2)
    async def loop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        modes = ["off", "single", "queue"]
        current_idx = modes.index(self.player.loop_mode) if self.player.loop_mode in modes else 0
        self.player.loop_mode = modes[(current_idx + 1) % len(modes)]
        loc = self._resolve_loc(interaction)
        i18n = self.player.bot.i18n
        labels = {"off": i18n.get("MODE_OFF", loc), "single": i18n.get("MODE_SINGLE", loc), "queue": i18n.get("MODE_QUEUE", loc)}
        msgs = {
            "zh_TW": f"循環模式切換為：{labels[self.player.loop_mode]}",
            "zh_CN": f"循环模式切换为：{labels[self.player.loop_mode]}",
            "en_US": f"Loop mode set to: {labels[self.player.loop_mode]}",
            "ja_JP": f"ループモードを {labels[self.player.loop_mode]} に設定しました"
        }
        await self._safe_send(interaction, msgs.get(loc, "Loop mode updated."), ephemeral=True)
        asyncio.create_task(self.player.update_panel_inplace(force=True))

    @discord.ui.button(label="自動續播", style=discord.ButtonStyle.secondary, row=2)
    async def autoplay_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.player.autoplay = not self.player.autoplay
        if self.player.autoplay:
            self.player.reset_autoplay_breaker()
        if hasattr(self.player.bot, "update_guild_setting"):
            self.player.bot.update_guild_setting(self.player.guild_id, autoplay=self.player.autoplay)
        loc = self._resolve_loc(interaction)
        msgs = {
            "zh_TW": f"自動推薦續播模式已{'開啟' if self.player.autoplay else '關閉'}。",
            "zh_CN": f"自动推荐续播模式已{'开启' if self.player.autoplay else '关闭'}。",
            "en_US": f"Autoplay {'enabled' if self.player.autoplay else 'disabled'}.",
            "ja_JP": f"自動連続再生を{'有効' if self.player.autoplay else '無効'}にしました。"
        }
        await self._safe_send(interaction, msgs.get(loc, "Autoplay updated."), ephemeral=True)
        asyncio.create_task(self.player.update_panel_inplace(force=True))

    @discord.ui.button(label="音量 -10%", style=discord.ButtonStyle.secondary, row=3)
    async def voldown_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = self._resolve_loc(interaction)
        try:
            await interaction.response.defer(ephemeral=True)
        except (discord.NotFound, discord.HTTPException):
            return
        new_vol = max(0.1, round(self.player.volume - 0.1, 2))
        await self.player.set_volume(new_vol)
        msgs = {
            "zh_TW": f"音量調整為：{int(new_vol * 100)}%",
            "zh_CN": f"音量调整为：{int(new_vol * 100)}%",
            "en_US": f"Volume set to: {int(new_vol * 100)}%",
            "ja_JP": f"音量を {int(new_vol * 100)}% に変更しました"
        }
        await self._safe_send(interaction, msgs.get(loc, f"Volume: {int(new_vol * 100)}%"), ephemeral=True)
        asyncio.create_task(self.player.update_panel_inplace(force=True))

    @discord.ui.button(label="音量 +10%", style=discord.ButtonStyle.secondary, row=3)
    async def volup_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = self._resolve_loc(interaction)
        try:
            await interaction.response.defer(ephemeral=True)
        except (discord.NotFound, discord.HTTPException):
            return
        new_vol = min(2.0, round(self.player.volume + 0.1, 2))
        await self.player.set_volume(new_vol)
        msgs = {
            "zh_TW": f"音量調整為：{int(new_vol * 100)}%",
            "zh_CN": f"音量调整为：{int(new_vol * 100)}%",
            "en_US": f"Volume set to: {int(new_vol * 100)}%",
            "ja_JP": f"音量を {int(new_vol * 100)}% に変更しました"
        }
        await self._safe_send(interaction, msgs.get(loc, f"Volume: {int(new_vol * 100)}%"), ephemeral=True)
        asyncio.create_task(self.player.update_panel_inplace(force=True))

    @discord.ui.button(label="100%", style=discord.ButtonStyle.secondary, row=3)
    async def volreset_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = self._resolve_loc(interaction)
        try:
            await interaction.response.defer(ephemeral=True)
        except (discord.NotFound, discord.HTTPException):
            return
        await self.player.set_volume(1.0)
        msgs = {
            "zh_TW": "音量已重設為 100%",
            "zh_CN": "音量已重置为 100%",
            "en_US": "Volume reset to 100%",
            "ja_JP": "音量を 100% にリセットしました"
        }
        await self._safe_send(interaction, msgs.get(loc, "Volume reset."), ephemeral=True)
        asyncio.create_task(self.player.update_panel_inplace(force=True))

    @discord.ui.button(label="清空", style=discord.ButtonStyle.secondary, row=3)
    async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        loc = self._resolve_loc(interaction)
        async with self.player.lock:
            count = len(self.player.queue)
            self.player.queue.clear()
        msgs = {
            "zh_TW": f"已清空佇列中的 {count} 首歌曲。",
            "zh_CN": f"已清空队列中的 {count} 首歌曲。",
            "en_US": f"Cleared {count} tracks from queue.",
            "ja_JP": f"キュー内の {count} 曲を消去しました。"
        }
        await self._safe_send(interaction, f"{interaction.user.mention} {msgs.get(loc, 'Cleared queue.')}", ephemeral=False)
        asyncio.create_task(self.player.update_panel_inplace(force=True))

class QueuePaginator(discord.ui.View):
    def __init__(self, queue: List[Dict[str, Any]], current: Optional[Dict[str, Any]], page: int = 0, locale: str = "zh_TW"):
        super().__init__(timeout=60)
        self.queue = [dict(x) for x in queue]
        self.current = dict(current) if current else None
        self.page = page
        self.locale = locale
        self.per_page = 10
        self.max_page = max(1, (len(self.queue) + self.per_page - 1) // self.per_page)

        prev_labels = {"zh_TW": "上一頁", "zh_CN": "上一页", "en_US": "Previous", "ja_JP": "前へ"}
        next_labels = {"zh_TW": "下一頁", "zh_CN": "下一页", "en_US": "Next", "ja_JP": "次へ"}
        self.prev_btn.label = prev_labels.get(locale, "Previous")
        self.next_btn.label = next_labels.get(locale, "Next")
        self.update_buttons()

    def update_buttons(self):
        self.prev_btn.disabled = self.page == 0
        self.next_btn.disabled = self.page >= self.max_page - 1

    async def on_timeout(self):
        for item in self.children:
            if hasattr(item, "disabled"):
                item.disabled = True
        msg = getattr(self, "message", None)
        if msg is not None:
            try:
                await msg.edit(view=self)
            except Exception:
                pass

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        if isinstance(error, (discord.NotFound, discord.HTTPException)) and _is_benign_discord_error(error):
            return
        await super().on_error(interaction, error, item)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        client = interaction.client
        if hasattr(client, "security_gateway"):
            ok, remaining = client.security_gateway.enforce_cooldown(
                interaction.user.id, action_type="button", window=0.8
            )
            if not ok:
                msg = client.i18n.get("RATE_LIMITED", self.locale, time=f"{remaining:.1f}") if hasattr(client, "i18n") else f"Please wait {remaining:.1f}s."
                await _safe_interaction_reply(interaction, content=msg, ephemeral=True)
                return False
        return True

    def make_embed(self) -> discord.Embed:
        titles = {"zh_TW": "當前播放隊列", "zh_CN": "当前播放队列", "en_US": "Playback Queue", "ja_JP": "現在のキュー"}
        embed = discord.Embed(title=titles.get(self.locale, "Playback Queue"), color=0x9b59b6)
        if self.current:
            now_labels = {"zh_TW": "正在播放", "zh_CN": "正在播放", "en_US": "Now Playing", "ja_JP": "再生中"}
            cur_title = str(self.current.get("title") or "Unknown").replace("[", "\\[").replace("]", "\\]")
            cur_url = self.current.get("webpage_url") or ""
            now_val = f"[{cur_title}]({cur_url})" if cur_url.startswith("http") else cur_title
            embed.add_field(name=now_labels.get(self.locale, "Now Playing"), value=now_val[:1024], inline=False)
        start = self.page * self.per_page
        end = start + self.per_page
        items = self.queue[start:end]
        if not items:
            empties = {"zh_TW": "隊列目前為空。", "zh_CN": "队列目前为空。", "en_US": "Queue is empty.", "ja_JP": "キューは空です。"}
            embed.description = empties.get(self.locale, "Queue is empty.")
        else:
            req_labels = {"zh_TW": "點播者", "zh_CN": "点播者", "en_US": "Requester", "ja_JP": "リクエスト"}
            r_str = req_labels.get(self.locale, "Requester")
            lines = []
            for i, item in enumerate(items):
                raw_title = str(item.get('title', 'Unknown'))
                title_clean = raw_title[:70] + ("..." if len(raw_title) > 70 else "")
                lines.append(f"`{start + i + 1}.` {title_clean} ({r_str}: <@{item.get('requester_id', 'Unknown')}>)")
            embed.description = "\n".join(lines)[:4000]

        footers = {
            "zh_TW": f"第 {self.page + 1} / {self.max_page} 頁 • 總計 {len(self.queue)} 首",
            "zh_CN": f"第 {self.page + 1} / {self.max_page} 页 • 总计 {len(self.queue)} 首",
            "en_US": f"Page {self.page + 1} / {self.max_page} • Total {len(self.queue)} tracks",
            "ja_JP": f"{self.page + 1} / {self.max_page} ページ • 合計 {len(self.queue)} 曲"
        }
        embed.set_footer(text=footers.get(self.locale, f"Page {self.page + 1} / {self.max_page}"))
        return embed

    @discord.ui.button(label="上一頁", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page > 0:
            self.page -= 1
        self.update_buttons()
        await _safe_interaction_reply(interaction, embed=self.make_embed(), view=self, edit=True)

    @discord.ui.button(label="下一頁", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page < self.max_page - 1:
            self.page += 1
        self.update_buttons()
        await _safe_interaction_reply(interaction, embed=self.make_embed(), view=self, edit=True)

class GuildPlayer:
    def __init__(self, bot, guild_id: int, resolver):
        self.bot = bot
        self.guild_id = guild_id
        self.resolver = resolver
        self.lock = asyncio.Lock()
        self.queue: List[Dict[str, Any]] = []
        self.history: List[Dict[str, Any]] = []
        self.current: Optional[Dict[str, Any]] = None
        self.current_meta: Optional[Dict[str, Any]] = None
        self.last_played_meta: Optional[Dict[str, Any]] = None
        self.voice_client: Optional[discord.VoiceClient] = None
        self.current_text_channel: Optional[discord.TextChannel] = None
        self.panel_message: Optional[discord.Message] = None
        self.panel_view: Optional[discord.ui.View] = None
        self.connect_lock = asyncio.Lock()
        self.stream_token: int = 0
        self.play_next_event = asyncio.Event()
        self.queue_event = asyncio.Event()
        saved = bot.get_guild_settings(guild_id) if hasattr(bot, "get_guild_settings") else {}
        self.autoplay = bool(saved.get("autoplay", True))
        self.loop_mode = "off"
        self.volume = max(0.01, min(2.0, float(saved.get("volume", 1.0))))
        self.current_eq = "flat"
        self.current_filter = "off"
        self.track_start_time = 0.0
        self.pause_time = 0.0
        self.is_restarting_stream = False
        self.is_manual_interruption = False
        self.auto_disconnect = True
        self.mode_247_enabled_by: Optional[int] = None
        self.eq_enabled_by: Optional[int] = None
        self.filter_enabled_by: Optional[int] = None
        self.skip_votes: Set[int] = set()
        self.last_panel_update = 0.0
        self._panel_lock = asyncio.Lock()
        self._seek_lock = asyncio.Lock()
        self._filter_lock = asyncio.Lock()
        self._vc_status_lock = asyncio.Lock()
        self._vc_status_gen: int = 0
        self._pre_resolved_cache: Dict[str, tuple[float, Any, Dict[str, Any]]] = {}
        self._consecutive_lavalink_failures: int = 0
        self._consecutive_autoplay_empty: int = 0
        self._autoplay_paused: bool = False
        self._track_stuck_pending_stop: bool = False
        self._last_track_was_stuck: bool = False
        self._last_track_failed: bool = False
        self._track_ended_with_error: bool = False
        self._active_playable_id: Optional[str] = None
        self._stop_in_flight_token: int = -1
        self._pending_seek_pos: Optional[int] = None
        self._pending_seek_at: float = 0.0
        self._disconnected_since: float = 0.0
        self._resumed_active_track: bool = False
        self._current_used_bridge: bool = False
        self._bridge_time_offset: float = 0.0
        self._last_vc_status_key: Optional[tuple[int, str]] = None
        self._vc_status_forbidden_until: Dict[int, float] = {}
        try:
            self.loop = asyncio.get_running_loop()
        except RuntimeError:
            self.loop = asyncio.get_event_loop()
        self.audio_task = self.loop.create_task(self.audio_loop())

    def reset_autoplay_breaker(self) -> None:
        self._autoplay_paused = False
        self._consecutive_lavalink_failures = 0
        self._consecutive_autoplay_empty = 0

    def _target_lavalink_node(self):
        vc = self.voice_client
        if vc is not None and self.is_lavalink_vc(vc) and self.vc_is_connected(vc):
            node = getattr(vc, "node", None)
            if node is not None and (wavelink is None or getattr(node, "status", None) is wavelink.NodeStatus.CONNECTED):
                return node
        wl_mgr = getattr(self.bot, "wavelink_manager", None)
        if wl_mgr and hasattr(wl_mgr, "get_best_node"):
            return wl_mgr.get_best_node()
        return None

    def _build_lavalink_filters(self, base_filters=None):
        if wavelink is None:
            return None
        filters = copy.deepcopy(base_filters) if base_filters is not None else wavelink.Filters()
        bands = LAVALINK_EQ_PRESETS.get(self.current_eq, [])
        if bands:
            filters.equalizer.set(bands=bands)
        else:
            filters.equalizer.reset()

        filters.timescale.reset()
        filters.rotation.reset()
        filters.karaoke.reset()
        filters.low_pass.reset()
        flt = getattr(self, "current_filter", "off")
        if flt == "nightcore":
            filters.timescale.set(speed=1.18, pitch=1.18, rate=1.0)
        elif flt == "vaporwave":
            filters.timescale.set(speed=0.85, pitch=0.85, rate=1.0)
        elif flt == "8d":
            filters.rotation.set(rotation_hz=0.2)
        elif flt == "karaoke":
            filters.karaoke.set(level=1.0, mono_level=1.0, filter_band=220.0, filter_width=100.0)
        elif flt == "lowpass":
            filters.low_pass.set(smoothing=20.0)
        return filters

    def _append_history(self, item: Dict[str, Any]):
        self.history.append(item)
        while len(self.history) > 50:
            self.history.pop(0)

    @staticmethod
    def _clean_loop_copy(item: Dict[str, Any]) -> Dict[str, Any]:
        cleaned = dict(item)
        for tmp_k in (
            "start_offset",
            "_from_previous",
            "_is_resumed_segment",
            "_lavalink_http_fallback",
            "_http_retry_count",
            "_force_refresh_http",
            "_prefer_bridge",
            "_prefer_alt_client",
            "_skip_sponsorblock",
            "_resume_retries",
        ):
            cleaned.pop(tmp_k, None)
        return cleaned

    def ensure_audio_task(self):
        self.queue_event.set()
        if self.audio_task is None or self.audio_task.done():
            self.audio_task = self.loop.create_task(self.audio_loop())

    @property
    def locale(self) -> str:
        guild = self.bot.get_guild(self.guild_id)
        if guild and guild.id in getattr(self.bot, "guild_locales", {}):
            return self.bot.guild_locales[guild.id]
        detected = getattr(self, "_detected_locale", None)
        if detected:
            return detected
        return self.bot.get_guild_locale(guild) if guild else "zh_TW"

    def start_ticker(self):
        pass

    def stop_ticker(self):
        pass

    def destroy(self):
        self.queue.clear()
        self.history.clear()
        self._pre_resolved_cache.clear()
        self.stop_current()
        if hasattr(self, "stop_ticker"):
            self.stop_ticker()
        task = self.audio_task
        self.audio_task = None
        try:
            curr = asyncio.current_task()
        except RuntimeError:
            curr = None
        if task and not task.done() and task is not curr:
            _DYING_TASKS.add(task)
            task.add_done_callback(_DYING_TASKS.discard)
            task.cancel()

    def is_lavalink_vc(self, vc=None) -> bool:
        target = vc if vc is not None else self.voice_client
        return wavelink is not None and isinstance(target, wavelink.Player)

    def vc_is_connected(self, vc=None) -> bool:
        target = vc if vc is not None else self.voice_client
        if not target:
            return False
        if self.is_lavalink_vc(target):
            return bool(getattr(target, "connected", False))
        return bool(target.is_connected())

    def vc_is_playing(self, vc=None) -> bool:
        target = vc if vc is not None else self.voice_client
        if not target:
            return False
        if self.is_lavalink_vc(target):
            return bool(getattr(target, "playing", False) and not getattr(target, "paused", False))
        return bool(target.is_playing())

    def vc_is_paused(self, vc=None) -> bool:
        target = vc if vc is not None else self.voice_client
        if not target:
            return False
        if self.is_lavalink_vc(target):
            return bool(getattr(target, "playing", False) and getattr(target, "paused", False))
        return bool(target.is_paused())

    def get_elapsed_seconds(self) -> int:
        if self.is_lavalink_vc():
            pending_pos = getattr(self, "_pending_seek_pos", None)
            pending_at = getattr(self, "_pending_seek_at", 0.0)
            if pending_pos is not None and (time.time() - pending_at) < 6.0:
                extra = 0.0 if self.vc_is_paused() else max(0.0, time.time() - pending_at)
                return max(0, int(pending_pos + extra))
            base_pos = int(getattr(self.voice_client, "position", 0) // 1000)
            bridge_off = float(getattr(self, "_bridge_time_offset", 0.0) or 0.0)
            elapsed = max(0, int(base_pos + bridge_off))
            dur = _sanitize_duration_sec((self.current or {}).get("duration"))
            if dur > 0:
                elapsed = min(elapsed, dur)
            return elapsed
        if self.pause_time > 0.0:
            return max(0, int(self.pause_time - self.track_start_time))
        return max(0, int(time.time() - self.track_start_time))

    async def set_volume(self, new_vol: float):
        new_vol = max(0.01, min(2.0, float(new_vol)))
        self.volume = new_vol
        if hasattr(self.bot, "update_guild_setting"):
            self.bot.update_guild_setting(self.guild_id, volume=new_vol)
        vc = self.voice_client
        if not vc:
            return
        if self.is_lavalink_vc(vc):
            try:
                await vc.set_volume(int(round(new_vol * 100)))
            except Exception as ex:
                logging.getLogger("discord.player").warning("Lavalink set_volume failed in guild %s: %s", self.guild_id, ex)
        elif getattr(vc, "source", None):
            vc.source.volume = new_vol

    async def apply_lavalink_eq(self, eq_name: str):
        vc = self.voice_client
        if not self.is_lavalink_vc(vc) or not self.vc_is_connected(vc):
            return
        lock = getattr(self, "_filter_lock", None)
        async with (lock if lock is not None else contextlib.nullcontext()):
            try:
                base = getattr(vc, "filters", None)
                filters = copy.deepcopy(base) if base is not None else wavelink.Filters()
                bands = LAVALINK_EQ_PRESETS.get(eq_name, [])
                if bands:
                    filters.equalizer.set(bands=bands)
                else:
                    filters.equalizer.reset()
                await vc.set_filters(filters)
            except Exception as ex:
                logging.getLogger("discord.player").warning("apply_lavalink_eq(%s) failed: %s", eq_name, ex)

    async def apply_lavalink_filter(self, filter_name: str):
        vc = self.voice_client
        if not self.is_lavalink_vc(vc) or not self.vc_is_connected(vc):
            return
        lock = getattr(self, "_filter_lock", None)
        async with (lock if lock is not None else contextlib.nullcontext()):
            try:
                base = getattr(vc, "filters", None)
                filters = copy.deepcopy(base) if base is not None else wavelink.Filters()
                filters.timescale.reset()
                filters.rotation.reset()
                filters.karaoke.reset()
                filters.low_pass.reset()
                if filter_name == "nightcore":
                    filters.timescale.set(speed=1.18, pitch=1.18, rate=1.0)
                elif filter_name == "vaporwave":
                    filters.timescale.set(speed=0.85, pitch=0.85, rate=1.0)
                elif filter_name == "8d":
                    filters.rotation.set(rotation_hz=0.2)
                elif filter_name == "karaoke":
                    filters.karaoke.set(level=1.0, mono_level=1.0, filter_band=220.0, filter_width=100.0)
                elif filter_name == "lowpass":
                    filters.low_pass.set(smoothing=20.0)
                await vc.set_filters(filters)
            except Exception as ex:
                logging.getLogger("discord.player").warning("apply_lavalink_filter(%s) failed: %s", filter_name, ex)

    async def set_filter(self, filter_name: str):
        if filter_name not in FILTER_LABELS["zh_TW"]:
            return
        self.current_filter = filter_name
        if self.is_lavalink_vc() and self.vc_is_connected():
            await self.apply_lavalink_filter(filter_name)
        await self.update_panel_inplace(force=True)

    @staticmethod
    def _format_voice_status(icon: str, title: Any) -> str:
        clean = str(title or "").strip()
        if not clean:
            return ""
        short = (clean[:59] + "…") if len(clean) > 60 else clean
        return f"{icon} {short} • Powered by BaoGe Music"

    async def update_voice_channel_status(self, text: Optional[str] = None, channel: Any = None) -> None:
        ch = channel or (self.voice_client.channel if self.voice_client else None)
        ch_id = getattr(ch, "id", None)
        if not ch_id or not hasattr(self.bot, "http"):
            return
        ch_type = getattr(ch, "type", None)
        if ch_type is not None and ch_type != discord.ChannelType.voice:
            return
        clean_text = str(text or "").strip()[:120]

        has_gen = hasattr(self, "_vc_status_gen")
        my_gen = 0
        if has_gen:
            self._vc_status_gen += 1
            my_gen = self._vc_status_gen

        lock = getattr(self, "_vc_status_lock", None)
        async with (lock if lock is not None else contextlib.nullcontext()):
            if has_gen and clean_text and my_gen != self._vc_status_gen:
                return
            if self._vc_status_forbidden_until.get(ch_id, 0.0) > time.monotonic():
                return

            guild = getattr(ch, "guild", None)
            me = getattr(guild, "me", None) if guild else None
            if me is not None and hasattr(ch, "permissions_for"):
                perms = ch.permissions_for(me)
                if hasattr(perms, "set_voice_channel_status") and not getattr(perms, "set_voice_channel_status"):
                    self._vc_status_forbidden_until[ch_id] = time.monotonic() + 300.0
                    return

            if self._last_vc_status_key == (ch_id, clean_text):
                return

            try:
                route = discord.http.Route("PUT", "/channels/{channel_id}/voice-status", channel_id=ch_id)
                await asyncio.wait_for(self.bot.http.request(route, json={"status": clean_text}), timeout=4.0)
                self._last_vc_status_key = (ch_id, clean_text)
            except discord.Forbidden:
                self._vc_status_forbidden_until[ch_id] = time.monotonic() + 3600.0
            except discord.HTTPException as e:
                status = getattr(e, "status", None)
                if status in (400, 403, 404):
                    self._vc_status_forbidden_until[ch_id] = time.monotonic() + 3600.0
                elif status == 429:
                    retry_after = float(getattr(e, "retry_after", 30.0) or 30.0)
                    self._vc_status_forbidden_until[ch_id] = time.monotonic() + max(5.0, retry_after)
            except Exception:
                pass

    async def pause_async(self) -> bool:
        if self.is_lavalink_vc() and self.vc_is_playing():
            try:
                await self.voice_client.pause(True)
            except Exception as ex:
                logging.getLogger("discord.player").warning("Lavalink pause failed: %s", ex)
                return False
            self.pause_time = time.time()
            if self.current:
                status_text = self._format_voice_status("⏸️", self.current.get("title"))
                if status_text:
                    asyncio.create_task(self.update_voice_channel_status(status_text))
            return True
        return self.pause()

    async def resume_async(self) -> bool:
        if self.is_lavalink_vc() and self.vc_is_paused():
            try:
                await self.voice_client.pause(False)
            except Exception as ex:
                logging.getLogger("discord.player").warning("Lavalink resume failed: %s", ex)
                return False
            if self.pause_time > 0.0:
                self.track_start_time += time.time() - self.pause_time
                self.pause_time = 0.0
            if self.current:
                status_text = self._format_voice_status("🎵", self.current.get("title"))
                if status_text:
                    asyncio.create_task(self.update_voice_channel_status(status_text))
            return True
        return self.resume()

    async def disconnect_voice(self):
        vc = self.voice_client
        ch = getattr(vc, "channel", None) if vc else None
        self.voice_client = None
        if not vc:
            return
        if ch is not None and not getattr(self.bot, "_hot_restart_requested", False):
            try:
                await asyncio.wait_for(self.update_voice_channel_status("", channel=ch), timeout=2.0)
            except Exception:
                pass
        try:
            if self.is_lavalink_vc(vc):
                try:
                    await vc.stop()
                except Exception:
                    pass
                await vc.disconnect()
            else:
                try:
                    vc.stop()
                except Exception:
                    pass
                await vc.disconnect(force=True)
                if hasattr(vc, "cleanup"):
                    vc.cleanup()
        except Exception:
            pass

    async def _safe_vc_stop(self, vc, expected_token: Optional[int] = None):
        if expected_token is not None and expected_token != self.stream_token:
            return
        try:
            await vc.stop()
        except Exception:
            if expected_token is None or expected_token == self.stream_token:
                if self.voice_client is vc and hasattr(vc, "_current"):
                    try:
                        vc._current = None
                    except Exception:
                        pass
                self.stop_ticker()
                self.play_next_event.set()
            return
        if expected_token is not None:
            try:
                await asyncio.wait_for(self.play_next_event.wait(), timeout=0.35)
            except (asyncio.TimeoutError, TimeoutError):
                if expected_token == self.stream_token and not self.play_next_event.is_set():
                    logging.getLogger("discord.player").warning(
                        "Lavalink stop() succeeded but TrackEndEvent did not arrive within 0.35s in guild %s; forcing advance",
                        self.guild_id,
                    )
                    if self.voice_client is vc and hasattr(vc, "_current"):
                        try:
                            vc._current = None
                        except Exception:
                            pass
                    self.stop_ticker()
                    self.play_next_event.set()
                    wl_mgr = getattr(self.bot, "wavelink_manager", None)
                    if wl_mgr is not None and hasattr(wl_mgr, "ensure_ws_alive"):
                        asyncio.create_task(wl_mgr.ensure_ws_alive(getattr(vc, "node", None)))

    @staticmethod
    async def _safe_vc_pause_call(vc, paused: bool):
        try:
            await vc.pause(paused)
        except Exception:
            pass

    def handle_lavalink_track_end(self, payload):
        reason = str(getattr(payload, "reason", "")).lower()
        if reason == "replaced" or self.is_restarting_stream:
            return
        payload_id = getattr(getattr(payload, "track", None), "identifier", None)
        active_id = getattr(self, "_active_playable_id", None)
        if not active_id:
            return
        if payload_id and str(payload_id) != str(active_id):
            return
        if reason in ("load_failed", "loadfailed") or getattr(self, "_last_track_failed", False):
            self._consecutive_lavalink_failures = getattr(self, "_consecutive_lavalink_failures", 0) + 1
            self._last_track_failed = False
            self._track_ended_with_error = True
        elif reason in ("finished", "stopped"):
            self._consecutive_lavalink_failures = 0
            self._track_ended_with_error = False
        self.stop_ticker()
        self.play_next_event.set()

    def handle_lavalink_track_exception(self, payload):
        payload_id = getattr(getattr(payload, "track", None), "identifier", None)
        active_id = getattr(self, "_active_playable_id", None)
        if not active_id:
            return
        if payload_id and str(payload_id) != str(active_id):
            return
        exc = getattr(payload, "exception", None)
        self._last_track_failed = True
        self._last_track_exception_msg = str(exc or "")
        if "302" in self._last_track_exception_msg:
            logging.getLogger("discord.player").warning(
                "Lavalink HTTP 302 redirect in guild %s; retrying via AudioBridge",
                self.guild_id,
            )
        else:
            logging.getLogger("discord.player").error("Lavalink track exception in guild %s: %s", self.guild_id, exc)

    def handle_lavalink_track_stuck(self, payload):
        payload_id = getattr(getattr(payload, "track", None), "identifier", None)
        active_id = getattr(self, "_active_playable_id", None)
        if not active_id:
            return
        if payload_id and str(payload_id) != str(active_id):
            return
        threshold = getattr(payload, "threshold", 0)
        logging.getLogger("discord.player").warning("Lavalink track stuck (%sms) in guild %s", threshold, self.guild_id)
        self._track_ended_with_error = True
        self._last_track_was_stuck = True
        self._track_stuck_pending_stop = True
        self.stop_ticker()
        self.play_next_event.set()

    def pause(self) -> bool:
        if self.vc_is_playing():
            if self.is_lavalink_vc():
                asyncio.create_task(self._safe_vc_pause_call(self.voice_client, True))
            else:
                self.voice_client.pause()
            self.pause_time = time.time()
            if self.current:
                status_text = self._format_voice_status("⏸️", self.current.get("title"))
                if status_text:
                    asyncio.create_task(self.update_voice_channel_status(status_text))
            return True
        return False

    def resume(self) -> bool:
        if self.vc_is_paused():
            if self.is_lavalink_vc():
                asyncio.create_task(self._safe_vc_pause_call(self.voice_client, False))
            else:
                self.voice_client.resume()
            if self.pause_time > 0.0:
                self.track_start_time += time.time() - self.pause_time
                self.pause_time = 0.0
            if self.current:
                status_text = self._format_voice_status("🎵", self.current.get("title"))
                if status_text:
                    asyncio.create_task(self.update_voice_channel_status(status_text))
            return True
        return False

    def stop_current(self):
        self.is_manual_interruption = True
        vc = self.voice_client
        if vc and (self.vc_is_playing(vc) or self.vc_is_paused(vc)):
            if self.is_lavalink_vc(vc):
                tok = self.stream_token
                if getattr(self, "_stop_in_flight_token", -1) != tok:
                    self._stop_in_flight_token = tok
                    asyncio.create_task(self._safe_vc_stop(vc, expected_token=tok))
            else:
                try:
                    vc.stop()
                except Exception:
                    pass

    def can_seek(self) -> bool:
        if not self.voice_client or not self.current:
            return False
        if self.current.get("is_live"):
            return False
        if self.is_lavalink_vc():
            if bool(getattr(self, "_current_used_bridge", False)):
                bridge = getattr(self.bot, "audio_bridge", None)
                raw_stream_url = str((self.current or {}).get("stream_url") or "")
                return bool(
                    bridge
                    and bridge.is_running
                    and raw_stream_url.startswith(("http://", "https://"))
                    and wavelink is not None
                )
            vc_cur = getattr(self.voice_client, "current", None)
            if vc_cur is None or not getattr(vc_cur, "is_seekable", True):
                return False
            return True
        return bool(self.current.get("stream_url"))

    async def seek(self, seconds: int) -> bool:
        if not self.voice_client or not self.current:
            return False
        if self.current.get("is_live"):
            return False
        use_bridge_seek = bool(getattr(self, "_current_used_bridge", False))
        if self.is_lavalink_vc() and not use_bridge_seek:
            vc_cur = getattr(self.voice_client, "current", None)
            if vc_cur is None or not getattr(vc_cur, "is_seekable", True):
                return False
        seconds = max(0, int(seconds))
        dur = _sanitize_duration_sec(self.current.get("duration"))
        if dur > 0:
            seconds = min(seconds, max(0, dur - 1))
        if self.is_lavalink_vc():
            if not self.vc_is_connected():
                return False
            async with self._seek_lock:
                cur = self.current
                expected_token = self.stream_token
                if not cur or not self.vc_is_connected():
                    return False
                if use_bridge_seek:
                    bridge = getattr(self.bot, "audio_bridge", None)
                    raw_stream_url = str(cur.get("stream_url") or "")
                    if not bridge or not bridge.is_running or not raw_stream_url.startswith(("http://", "https://")) or wavelink is None:
                        return False
                    try:
                        bridge_url = bridge.register_stream(
                            raw_stream_url,
                            http_headers=dict(cur.get("http_headers") or {}),
                            track_id=cur.get("id"),
                            is_live=False,
                            source_prefix=str(cur.get("_bridge_source_prefix") or "stream"),
                            proxy_url=cur.get("_bridge_proxy_url"),
                            start_seconds=float(seconds),
                        )
                        try:
                            found = await wavelink.Playable.search(bridge_url, node=self._target_lavalink_node())
                            cands = self._extract_lavalink_candidates(found)
                        except Exception:
                            cands = []
                        if not cands:
                            refreshed_meta = None
                            web_u = str(cur.get("webpage_url") or "")
                            sq_u = str((self.current_meta or {}).get("search_query") or web_u)
                            cur_id = str(cur.get("id") or "")
                            if web_u and ("youtube.com" in web_u or "youtu.be" in web_u):
                                yt_refresh_u = web_u
                            elif "googlevideo.com" in raw_stream_url.lower() and re.match(r"^[0-9A-Za-z_-]{11}$", cur_id):
                                yt_refresh_u = f"https://www.youtube.com/watch?v={cur_id}"
                            else:
                                yt_refresh_u = ""
                            if yt_refresh_u:
                                refreshed_meta = await self.resolver.get_youtube_direct_stream(yt_refresh_u, force_refresh=True)
                            elif sq_u:
                                cache_k = self.resolver._normalize_stream_cache_key(sq_u)
                                async with self.resolver._cache_lock:
                                    self.resolver._stream_cache.pop(cache_k, None)
                                refreshed_meta = await self.resolver.get_live_stream(sq_u)
                            if self.stream_token != expected_token or self.current is not cur or not self.vc_is_connected():
                                return False
                            if refreshed_meta and refreshed_meta.get("stream_url"):
                                raw_stream_url = refreshed_meta["stream_url"]
                                new_hdrs = dict(refreshed_meta.get("http_headers") or cur.get("http_headers") or {})
                                cur["stream_url"] = raw_stream_url
                                cur["http_headers"] = new_hdrs
                                bridge_url = bridge.register_stream(
                                    raw_stream_url,
                                    http_headers=new_hdrs,
                                    track_id=cur.get("id") or refreshed_meta.get("id"),
                                    is_live=False,
                                    source_prefix=str(cur.get("_bridge_source_prefix") or "stream"),
                                    proxy_url=cur.get("_bridge_proxy_url"),
                                    start_seconds=float(seconds),
                                )
                                try:
                                    found = await wavelink.Playable.search(bridge_url, node=self._target_lavalink_node())
                                    cands = self._extract_lavalink_candidates(found)
                                except Exception:
                                    cands = []
                        if self.stream_token != expected_token or self.current is not cur or not self.vc_is_connected():
                            return False
                        if not cands:
                            return False
                        new_playable = cands[0]
                        was_paused = self.vc_is_paused()
                        play_filters = self._build_lavalink_filters()
                        self.is_restarting_stream = True
                        prev_playable_id = self._active_playable_id
                        try:
                            self._active_playable_id = getattr(new_playable, "identifier", None)
                            await self.voice_client.play(
                                new_playable,
                                start=0,
                                volume=int(round(self.volume * 100)),
                                paused=was_paused,
                                filters=play_filters,
                            )
                        except Exception:
                            self._active_playable_id = prev_playable_id
                            raise
                        finally:
                            self.is_restarting_stream = False
                        now_ts = time.time()
                        self._bridge_time_offset = float(seconds)
                        self._pending_seek_pos = None
                        self._pending_seek_at = 0.0
                        cur["start_offset"] = float(seconds)
                        self.track_start_time = now_ts - seconds
                        if was_paused:
                            self.pause_time = now_ts
                        await self.update_panel_inplace(force=True)
                        return True
                    except Exception as ex:
                        self._pending_seek_pos = None
                        logging.getLogger("discord.player").error("AudioBridge seek failed: %s", ex)
                        return False
                try:
                    self._pending_seek_pos = seconds
                    self._pending_seek_at = time.time()
                    await self.voice_client.seek(seconds * 1000)
                    now_ts = time.time()
                    self._bridge_time_offset = 0.0
                    if self.current:
                        self.current["start_offset"] = 0.0
                    self.track_start_time = now_ts - seconds
                    if self.pause_time > 0.0:
                        self.pause_time = now_ts
                    await self.update_panel_inplace(force=True)
                    return True
                except Exception as ex:
                    self._pending_seek_pos = None
                    logging.getLogger("discord.player").error("Lavalink seek failed: %s", ex)
                    return False
        if not self.current.get("stream_url"):
            return False

        async with self._seek_lock:
            if not self.voice_client or not self.current:
                return False
            self.stream_token += 1
            curr_token = self.stream_token
            self.is_restarting_stream = True
            try:
                if self.voice_client.is_playing() or self.voice_client.is_paused():
                    self.voice_client.stop()

                base_opts = "-loglevel fatal -nostats -vn -nostdin -sn -dn -threads 1"
                eq_filter = EQ_PRESETS.get(self.current_eq, "")
                if eq_filter:
                    base_opts += f' -af "{eq_filter}"'

                play_target = self.current["stream_url"]
                if not play_target or not isinstance(play_target, str) or not play_target.strip():
                    return False

                before_opts = None
                if not self.current.get("is_live", False) and hasattr(self.resolver, "get_cached_track_path"):
                    track_uid = self.current.get("id") or (self.current_meta.get("id") if self.current_meta else None) or str(abs(hash(play_target)))
                    cached_file = self.resolver.get_cached_track_path(track_uid)
                    if cached_file:
                        play_target = cached_file
                        before_opts = f"-loglevel fatal -nostats -ss {seconds}"

                if before_opts is None:
                    raw_before = self.current.get("before_options", DEFAULT_BEFORE_OPTS)
                    clean_before = re.sub(r"-ss\s+[\d\.]+", "", raw_before).strip()
                    clean_before = re.sub(r"-rw_timeout\s+\d+|-timeout\s+\d+", "", clean_before)
                    if "-reconnect_streamed 1" not in clean_before:
                        clean_before = f"{clean_before} -reconnect_streamed 1"
                    before_opts = f"{clean_before.strip()} -ss {seconds}"

                try:
                    raw_source = SafeFFmpegPCMAudio(
                        play_target,
                        before_options=before_opts,
                        options=base_opts
                    )
                    audio_source = discord.PCMVolumeTransformer(raw_source, volume=self.volume)
                    self.track_start_time = time.time() - seconds
                    self.pause_time = 0.0
                    self.voice_client.play(audio_source, after=self._make_after_callback(curr_token))
                    await asyncio.sleep(0.3)
                    ok_seek = True
                except Exception:
                    self.play_next_event.set()
                    ok_seek = False
            finally:
                self.is_restarting_stream = False
        await self.update_panel_inplace(force=True)
        return ok_seek

    async def set_eq(self, eq_name: str):
        if eq_name not in EQ_PRESETS:
            return
        self.current_eq = eq_name
        if self.is_lavalink_vc():
            if self.vc_is_connected():
                await self.apply_lavalink_eq(eq_name)
            await self.update_panel_inplace(force=True)
            return
        if not self.current or self.current.get("is_live"):
            await self.update_panel_inplace(force=True)
            return
        elapsed = self.get_elapsed_seconds()
        ok = await self.seek(elapsed)
        if not ok:
            await self.update_panel_inplace(force=True)

    def _make_after_callback(self, token: int):
        def _cb(error):
            if error:
                logging.getLogger("discord.player").error("Audio playback callback error: %s", error, exc_info=error)
            if token != self.stream_token:
                return
            self.stop_ticker()
            self.loop.call_soon_threadsafe(self.play_next_event.set)
        return _cb

    def _after_playback(self, error):
        if error:
            logging.getLogger("discord.player").error("Audio playback callback error: %s", error, exc_info=error)
        if self.is_restarting_stream:
            return
        self.stop_ticker()
        self.loop.call_soon_threadsafe(self.play_next_event.set)

    async def play_previous(self, interaction: Optional[discord.Interaction] = None):
        if interaction and hasattr(self.bot, "get_guild_locale"):
            loc = self.bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
        else:
            loc = self.locale

        if not self.voice_client:
            if interaction:
                msgs = {
                    "zh_TW": "目前沒有連線至語音頻道。",
                    "zh_CN": "当前未连接至语音频道。",
                    "en_US": "Not connected to a voice channel.",
                    "ja_JP": "ボイスチャンネルに接続されていません。"
                }
                await _safe_interaction_reply(interaction, content=msgs.get(loc, "Not connected."), ephemeral=True)
            return

        if interaction and not interaction.response.is_done():
            try:
                await interaction.response.defer(ephemeral=False)
            except (discord.NotFound, discord.HTTPException):
                pass

        prev_item = None
        async with self.lock:
            while self.history:
                cand = self.history.pop()
                if isinstance(cand, dict) and (cand.get("search_query") or cand.get("webpage_url")):
                    prev_item = cand
                    break

            if prev_item is not None:
                prev_item = dict(prev_item)
                for tmp_k in (
                    "start_offset",
                    "_is_resumed_segment",
                    "_lavalink_http_fallback",
                    "_http_retry_count",
                    "_force_refresh_http",
                    "_prefer_bridge",
                    "_prefer_alt_client",
                    "_skip_sponsorblock",
                ):
                    prev_item.pop(tmp_k, None)
                prev_item["_from_previous"] = True

                already_queued_prev = bool(self.queue and self.queue[0].get("_from_previous"))
                if self.current_meta and not already_queued_prev:
                    curr_copy = dict(self.current_meta)
                    if self.current:
                        for k in ("id", "title", "uploader", "duration", "thumbnail", "webpage_url"):
                            if self.current.get(k) and (k not in curr_copy or curr_copy.get(k) in (None, "", "Unknown")):
                                curr_copy[k] = self.current[k]
                        cur_web = self.current.get("webpage_url") or ""
                        if ("youtube.com" in cur_web or "youtu.be" in cur_web) and not str(curr_copy.get("search_query", "")).startswith("http"):
                            curr_copy["search_query"] = cur_web
                    for tmp_k in ("_from_previous", "_is_resumed_segment", "_lavalink_http_fallback", "_http_retry_count", "_force_refresh_http", "_prefer_bridge", "start_offset"):
                        curr_copy.pop(tmp_k, None)
                    self.queue.insert(0, curr_copy)
                elif already_queued_prev:
                    self.queue[0].pop("_from_previous", None)

                self.queue.insert(0, prev_item)
                if self.loop_mode == "single":
                    self.loop_mode = "off"
                self.stop_current()
                self.ensure_audio_task()

        if prev_item is None:
            if interaction:
                msgs = {
                    "zh_TW": "沒有上一首歌曲的播放紀錄。",
                    "zh_CN": "没有上一首歌曲的播放记录。",
                    "en_US": "No previous track history.",
                    "ja_JP": "再生履歴がありません。"
                }
                await _safe_interaction_reply(interaction, content=msgs.get(loc, "No history."), ephemeral=True)
            return

        if interaction:
            prev_title = prev_item.get("title", "Unknown")
            msgs = {
                "zh_TW": f"正在切換至上一首：{prev_title}",
                "zh_CN": f"正在切换至上一首：{prev_title}",
                "en_US": f"Playing previous track: {prev_title}",
                "ja_JP": f"前の曲を再生します：{prev_title}"
            }
            text = msgs.get(loc, f"Playing previous: {prev_title}")
            msg_out = f"{interaction.user.mention} {text}" if interaction.type == discord.InteractionType.component else text
            await _safe_interaction_reply(
                interaction,
                content=msg_out,
                ephemeral=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def process_skip(self, interaction: discord.Interaction):
        if hasattr(self.bot, "get_guild_locale"):
            loc = self.bot.get_guild_locale(interaction.guild, getattr(interaction, "locale", None))
        else:
            loc = self.locale
        if not self.voice_client or not getattr(self.voice_client, "channel", None) or not (self.vc_is_playing() or self.vc_is_paused()):
            msgs = {
                "zh_TW": "目前沒有正在播放的音樂。",
                "zh_CN": "当前没有正在播放的音乐。",
                "en_US": "No music is currently playing.",
                "ja_JP": "現在再生中の曲はありません。"
            }
            return await _safe_interaction_reply(interaction, content=msgs.get(loc, "No music playing."), ephemeral=True)

        user = interaction.user
        is_owner = False
        try:
            owner_id = getattr(self.bot, "owner_id", None)
            owner_ids = getattr(self.bot, "owner_ids", None)
            if owner_id is not None:
                is_owner = (user.id == owner_id)
            elif owner_ids:
                is_owner = (user.id in owner_ids)
            else:
                if not interaction.response.is_done():
                    try:
                        await interaction.response.defer(ephemeral=False)
                    except (discord.NotFound, discord.HTTPException):
                        pass
                is_owner = await self.bot.is_owner(user)
        except Exception:
            is_owner = False

        user_perms = getattr(user, "guild_permissions", None)
        is_admin = bool(user_perms and (user_perms.manage_guild or user_perms.administrator))
        is_requester = bool(self.current_meta and user.id == self.current_meta.get("requester_id"))
        dj_ok, dj_role_id = _has_dj_permission(self.bot, interaction.guild, user, self.voice_client.channel)
        is_dj = bool(dj_role_id and dj_ok)

        if is_owner or is_admin or is_requester or is_dj:
            self.skip_votes.clear()
            if self.loop_mode == "single":
                self.loop_mode = "off"
            self.stop_current()
            roles = {
                "zh_TW": "管理員" if (is_owner or is_admin) else ("DJ" if is_dj else "點播者"),
                "zh_CN": "管理员" if (is_owner or is_admin) else ("DJ" if is_dj else "点播者"),
                "en_US": "Admin" if (is_owner or is_admin) else ("DJ" if is_dj else "Requester"),
                "ja_JP": "管理者" if (is_owner or is_admin) else ("DJ" if is_dj else "リクエスト者")
            }
            r_str = roles.get(loc, "Admin")
            msgs = {
                "zh_TW": f"{r_str} <@{user.id}> 已強制跳過此曲目。",
                "zh_CN": f"{r_str} <@{user.id}> 已强制跳过此曲目。",
                "en_US": f"{r_str} <@{user.id}> force-skipped the track.",
                "ja_JP": f"{r_str} <@{user.id}> が曲をスキップしました。"
            }
            return await _safe_interaction_reply(
                interaction,
                content=msgs.get(loc, "Skipped track."),
                ephemeral=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        listeners = [m for m in self.voice_client.channel.members if not m.bot]
        if listeners and (not user.voice or user.voice.channel != self.voice_client.channel):
            msgs = {
                "zh_TW": "你必須在同一個語音頻道中才能執行跳過或參與投票。",
                "zh_CN": "你必须在同一个语音频道中才能执行跳过或参与投票。",
                "en_US": "You must be in the voice channel to skip or vote.",
                "ja_JP": "スキップまたは投票を行うには同じボイスチャンネルにいる必要があります。"
            }
            return await _safe_interaction_reply(interaction, content=msgs.get(loc, "You must be in the voice channel to skip."), ephemeral=True)

        total_listeners = len(listeners)
        if total_listeners <= 1:
            self.skip_votes.clear()
            if self.loop_mode == "single":
                self.loop_mode = "off"
            self.stop_current()
            msgs = {
                "zh_TW": "已跳過此曲目。",
                "zh_CN": "已跳过此曲目。",
                "en_US": "Skipped track.",
                "ja_JP": "曲をスキップしました。"
            }
            return await _safe_interaction_reply(interaction, content=msgs.get(loc, "Skipped."), ephemeral=False)

        required_votes = math.ceil(total_listeners / 2)
        if user.id in self.skip_votes:
            msgs = {
                "zh_TW": f"你已經投過跳過票了！(目前: {len(self.skip_votes)}/{required_votes})",
                "zh_CN": f"你已经投过跳过票了！(当前: {len(self.skip_votes)}/{required_votes})",
                "en_US": f"You already voted! ({len(self.skip_votes)}/{required_votes})",
                "ja_JP": f"既に投票済みです！(現在: {len(self.skip_votes)}/{required_votes})"
            }
            return await _safe_interaction_reply(interaction, content=msgs.get(loc, "Already voted."), ephemeral=True)

        self.skip_votes.add(user.id)
        current_votes = len(self.skip_votes)
        if current_votes >= required_votes:
            self.skip_votes.clear()
            if self.loop_mode == "single":
                self.loop_mode = "off"
            self.stop_current()
            msgs = {
                "zh_TW": f"投票通過 ({current_votes}/{required_votes})，已跳過當前歌曲！",
                "zh_CN": f"投票通过 ({current_votes}/{required_votes})，已跳过当前歌曲！",
                "en_US": f"Vote passed! ({current_votes}/{required_votes}) Skipped track.",
                "ja_JP": f"投票が可決されました！({current_votes}/{required_votes}) 曲をスキップします。"
            }
            return await _safe_interaction_reply(interaction, content=msgs.get(loc, "Vote passed."), ephemeral=False)
        else:
            msgs = {
                "zh_TW": f"跳過投票已記錄：目前 {current_votes}/{required_votes} 票。",
                "zh_CN": f"跳过投票已记录：当前 {current_votes}/{required_votes} 票。",
                "en_US": f"Skip vote registered: {current_votes}/{required_votes}.",
                "ja_JP": f"スキップ投票を受け付けました：現在 {current_votes}/{required_votes} 票。"
            }
            return await _safe_interaction_reply(interaction, content=msgs.get(loc, "Vote recorded."), ephemeral=False)

    def _rank_lavalink_candidates(
        self,
        candidates: List[Any],
        query: str,
        expected_duration: int,
        track_name: str,
        artist_name: str,
        is_ytm: bool = False,
    ):
        if not candidates:
            return None, -999999
        scored = []
        for idx, tr in enumerate(candidates[:8]):
            sc = self.resolver._score_music_candidate(
                tr.title or "",
                tr.author or "",
                query=query,
                duration=_playable_duration_sec(tr),
                expected_duration=expected_duration,
                track_name=track_name,
                artist_name=artist_name,
                is_ytm=is_ytm,
                artwork_url=str(getattr(tr, "artwork", "") or ""),
                rank_index=idx,
            )
            scored.append((sc, tr))
        scored.sort(key=lambda x: x[0], reverse=True)
        return scored[0][1], scored[0][0]

    @staticmethod
    def _make_lavalink_cache_key(item: Dict[str, Any]) -> str:
        sq = (item.get("search_query") or "").strip()
        track_name = (item.get("track_name") or "").strip()
        artist_name = (item.get("artist_name") or "").strip()
        isrc = (item.get("isrc") or "").strip()
        return f"{sq}|{track_name}|{artist_name}|{isrc}"

    def _store_pre_resolved(self, cache_key: str, playable: Any, track_info: Dict[str, Any]):
        while len(self._pre_resolved_cache) >= 20:
            self._pre_resolved_cache.pop(next(iter(self._pre_resolved_cache)), None)
        self._pre_resolved_cache[cache_key] = (time.monotonic(), playable, dict(track_info))

    def _build_lavalink_entry(self, playable: Any, fallback_query: str = "") -> tuple[Dict[str, Any], Dict[str, Any]]:
        vid_id = getattr(playable, "identifier", None)
        title_val = getattr(playable, "title", None) or fallback_query or "Unknown"
        uploader_val = getattr(playable, "author", None) or "Unknown"
        dur_sec = _playable_duration_sec(playable)
        thumb_val = getattr(playable, "artwork", None) or ""
        web_val = getattr(playable, "uri", None) or fallback_query
        if not thumb_val and vid_id and re.match(r"^[0-9A-Za-z_-]{11}$", str(vid_id)):
            thumb_val = f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg"
        is_live = bool(getattr(playable, "is_stream", False))
        cached_offset = 0.0
        if vid_id and re.match(r"^[0-9A-Za-z_-]{11}$", str(vid_id)):
            sb_off = self.resolver.get_cached_sponsorblock_offset(str(vid_id))
            if sb_off is not None:
                cached_offset = sb_off

        queue_item = {
            "id": vid_id if (vid_id and re.match(r"^[0-9A-Za-z_-]{11}$", str(vid_id))) else None,
            "title": title_val,
            "search_query": web_val,
            "duration": dur_sec,
            "uploader": uploader_val,
            "thumbnail": thumb_val,
            "webpage_url": web_val,
        }
        track_info = {
            "id": vid_id,
            "title": title_val,
            "uploader": uploader_val,
            "duration": dur_sec,
            "thumbnail": thumb_val,
            "webpage_url": web_val,
            "stream_url": web_val,
            "is_live": is_live,
            "start_offset": cached_offset,
        }
        return queue_item, track_info

    @staticmethod
    def _extract_lavalink_candidates(found: Any) -> List[Any]:
        if isinstance(found, Exception) or not found:
            return []
        if wavelink is not None and isinstance(found, wavelink.Playlist):
            return list(found.tracks or [])
        if hasattr(found, "tracks"):
            return list(getattr(found, "tracks", None) or [])
        return list(found)

    def _is_lavalink_yt_playback_blocked(self) -> bool:
        if os.getenv("LAVALINK_YT_DIRECT_HTTP", "1").lower() in ("1", "true", "yes"):
            return True
        return time.monotonic() < float(getattr(self.bot, "_lavalink_yt_direct_blocked_until", 0.0))

    async def _load_youtube_via_lavalink_http(
        self,
        yt_url: str,
        fallback_item: Optional[Dict[str, Any]] = None,
        force_refresh: bool = False,
        prefer_bridge: bool = False,
        prefer_alt_client: bool = False,
        allow_bridge: bool = True,
    ) -> Optional[tuple[Any, Dict[str, Any]]]:
        if wavelink is None or not yt_url or not hasattr(self.resolver, "get_youtube_direct_stream"):
            return None
        stream_meta = await self.resolver.get_youtube_direct_stream(
            yt_url, force_refresh=force_refresh, prefer_alt_client=prefer_alt_client
        )
        if prefer_alt_client and (not stream_meta or not stream_meta.get("stream_url")):
            stream_meta = await self.resolver.get_youtube_direct_stream(
                yt_url, force_refresh=force_refresh, prefer_alt_client=False
            )
        if not stream_meta or not stream_meta.get("stream_url"):
            return None

        fb = fallback_item or {}
        skip_sb = bool(fb.get("_skip_sponsorblock"))
        vid_id_pre = stream_meta.get("id") or fb.get("id")
        start_off = float(fb.get("start_offset") or 0.0)
        if start_off <= 0.0 and not skip_sb and vid_id_pre and re.match(r"^[0-9A-Za-z_-]{11}$", str(vid_id_pre)):
            sb_off = self.resolver.get_cached_sponsorblock_offset(str(vid_id_pre))
            if sb_off is not None:
                start_off = sb_off
            elif not allow_bridge:
                try:
                    start_off = await self.resolver._fetch_sponsorblock_offset(str(vid_id_pre))
                except Exception:
                    pass

        def _is_large_webm_seek(s_meta: Optional[Dict[str, Any]]) -> bool:
            if start_off < 25.0 or not s_meta or bool(s_meta.get("is_live", False)):
                return False
            u = str(s_meta.get("stream_url") or "").lower()
            return (
                "mime=audio%2fwebm" in u
                or "mime=audio/webm" in u
                or "itag=251" in u
                or "itag=250" in u
                or "itag=249" in u
            )

        yt_proxy = getattr(self.resolver, "yt_proxy", "") or ""
        effective_prefer_bridge = bool(prefer_bridge or yt_proxy or _is_large_webm_seek(stream_meta))
        if effective_prefer_bridge and not allow_bridge:
            return None

        async def _try_load_stream(s_meta: Optional[Dict[str, Any]], use_bridge_only: bool):
            if not s_meta or not s_meta.get("stream_url"):
                return None, False, "", False
            s_url = s_meta["stream_url"]
            loaded_playable = None
            loaded_bridge = False
            bridge_applied = False
            force_bridge = use_bridge_only or _is_large_webm_seek(s_meta)

            if not force_bridge and ".m3u8" not in s_url.lower():
                try:
                    found = await wavelink.Playable.search(s_url, node=self._target_lavalink_node())
                    cands = self._extract_lavalink_candidates(found)
                    loaded_playable = cands[0] if cands else None
                except Exception:
                    loaded_playable = None

            if loaded_playable is None and allow_bridge:
                bridge = getattr(self.bot, "audio_bridge", None)
                if bridge and bridge.is_running:
                    try:
                        is_live_stream = bool(s_meta.get("is_live", False))
                        bridge_start = start_off if (not is_live_stream and start_off > 0.0) else 0.0
                        bridge_kwargs = {
                            "http_headers": s_meta.get("http_headers") or {},
                            "track_id": s_meta.get("id") or fb.get("id"),
                            "is_live": is_live_stream,
                            "source_prefix": "yt",
                            "proxy_url": yt_proxy or None,
                        }
                        if bridge_start > 0.0:
                            bridge_kwargs["start_seconds"] = bridge_start
                        bridge_url = bridge.register_stream(s_url, **bridge_kwargs)
                        found = await wavelink.Playable.search(bridge_url, node=self._target_lavalink_node())
                        cands = self._extract_lavalink_candidates(found)
                        loaded_playable = cands[0] if cands else None
                        if loaded_playable is not None:
                            loaded_bridge = True
                            bridge_applied = bridge_start > 0.0
                    except Exception:
                        loaded_playable = None
            return loaded_playable, loaded_bridge, s_url, bridge_applied

        playable, used_bridge, stream_url, bridge_applied_offset = await _try_load_stream(
            stream_meta, effective_prefer_bridge
        )
        if playable is None:
            if hasattr(self.resolver, "evict_direct_pools"):
                self.resolver.evict_direct_pools()

            def _extract_yt_client(url: str) -> str:
                m = re.search(r"[?&]c=([^&]+)", url or "")
                return m.group(1).upper() if m else ""

            tried_urls = {stream_url} if stream_url else set()
            tried_clients = {_extract_yt_client(stream_url)} - {""}

            alt_meta = await self.resolver.get_youtube_direct_stream(
                yt_url, force_refresh=True, prefer_alt_client=not prefer_alt_client
            )
            if alt_meta and alt_meta.get("stream_url"):
                alt_stream_url = alt_meta["stream_url"]
                alt_client = _extract_yt_client(alt_stream_url)
                tried_urls.add(alt_stream_url)
                if not allow_bridge and alt_client and alt_client in tried_clients:
                    pass
                else:
                    if alt_client:
                        tried_clients.add(alt_client)
                    alt_playable, alt_bridge, alt_url, alt_applied = await _try_load_stream(
                        alt_meta, effective_prefer_bridge
                    )
                    if alt_playable is not None:
                        stream_meta = alt_meta
                        playable = alt_playable
                        used_bridge = alt_bridge
                        stream_url = alt_url
                        bridge_applied_offset = alt_applied

            if playable is None and not (not allow_bridge and "WEB_EMBEDDED_PLAYER" in tried_clients):
                try:
                    pot_meta = await self.resolver.get_youtube_direct_stream(
                        yt_url, force_refresh=True, prefer_alt_client=True, force_pot_client=True
                    )
                except TypeError:
                    pot_meta = None
                if pot_meta and pot_meta.get("stream_url") and pot_meta["stream_url"] not in tried_urls:
                    pot_playable, pot_bridge, pot_url, pot_applied = await _try_load_stream(
                        pot_meta, effective_prefer_bridge
                    )
                    if pot_playable is not None:
                        stream_meta = pot_meta
                        playable = pot_playable
                        used_bridge = pot_bridge
                        stream_url = pot_url
                        bridge_applied_offset = pot_applied

        if playable is None:
            return None

        vid_id = stream_meta.get("id") or fb.get("id")
        title_val = fb.get("title") or stream_meta.get("title") or "Unknown"
        uploader_val = fb.get("uploader") or stream_meta.get("uploader") or "Unknown"
        dur_sec = _playable_duration_sec(playable, used_bridge=used_bridge) or _sanitize_duration_sec(
            stream_meta.get("duration") or fb.get("duration")
        )
        thumb_val = fb.get("thumbnail") or stream_meta.get("thumbnail") or (
            f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg" if vid_id else ""
        )
        web_val = fb.get("webpage_url") or stream_meta.get("webpage_url") or yt_url
        if start_off <= 0.0 and not skip_sb and vid_id and re.match(r"^[0-9A-Za-z_-]{11}$", str(vid_id)):
            sb_off = self.resolver.get_cached_sponsorblock_offset(str(vid_id))
            if sb_off is not None:
                start_off = sb_off

        track_info = {
            "id": vid_id,
            "title": title_val,
            "uploader": uploader_val,
            "duration": dur_sec,
            "thumbnail": thumb_val,
            "webpage_url": web_val,
            "stream_url": stream_url,
            "is_live": bool(stream_meta.get("is_live", False)),
            "start_offset": start_off,
            "_used_bridge": used_bridge,
            "_bridge_applied_offset": bridge_applied_offset,
            "http_headers": dict(stream_meta.get("http_headers") or {}),
            "_bridge_source_prefix": "yt",
            "_bridge_proxy_url": yt_proxy or None,
        }
        return playable, track_info

    def _spawn_direct_yt_warmup(self, yt_url: str) -> None:
        clean_url = (yt_url or "").strip()
        if not clean_url or not ("youtube.com" in clean_url or "youtu.be" in clean_url):
            return
        if not hasattr(self.resolver, "get_youtube_direct_stream"):
            return

        async def _warmup():
            try:
                await self.resolver.get_youtube_direct_stream(clean_url)
            except Exception:
                pass

        try:
            asyncio.create_task(_warmup())
        except Exception:
            pass

    async def fast_resolve_lavalink_query(self, query: str) -> Optional[List[Dict[str, Any]]]:
        if wavelink is None:
            return None
        wl_mgr = getattr(self.bot, "wavelink_manager", None)
        if not wl_mgr or not wl_mgr.is_connected():
            return None

        q = (query or "").strip()
        if not q:
            return None

        yt_blocked = self._is_lavalink_yt_playback_blocked()
        preload_first_http = yt_blocked and (self.current is None and not self.queue)
        is_url = q.startswith("http://") or q.startswith("https://")
        if is_url:
            if not any(d in q.lower() for d in ("youtube.com", "youtu.be")):
                return None
            try:
                found = await asyncio.wait_for(
                    wavelink.Playable.search(q, node=self._target_lavalink_node()),
                    timeout=10.0,
                )
            except Exception:
                return None

            if isinstance(found, wavelink.Playlist):
                tracks_list = list(found.tracks or [])
                if not tracks_list:
                    return None
                selected = getattr(found, "selected", None)
                if isinstance(selected, int) and 0 < selected < len(tracks_list):
                    tracks_list = tracks_list[selected:] + tracks_list[:selected]
                limit = 25 if re.search(r"[?&]list=(?:RD|UL)[0-9A-Za-z_-]+", q) else 100
                results = []
                for idx, tr in enumerate(tracks_list[:limit]):
                    q_item, t_info = self._build_lavalink_entry(tr, fallback_query=q)
                    results.append(q_item)
                    is_yt_tr = getattr(tr, "source", "") == "youtube"
                    if idx == 0 and is_yt_tr and preload_first_http:
                        self._spawn_direct_yt_warmup(q_item["search_query"])
                    elif idx < 2 and not (yt_blocked and is_yt_tr):
                        self._store_pre_resolved(self._make_lavalink_cache_key(q_item), tr, t_info)
                return results or None

            cands = self._extract_lavalink_candidates(found)
            if not cands:
                return None
            tr = cands[0]
            q_item, t_info = self._build_lavalink_entry(tr, fallback_query=q)
            is_yt_tr = getattr(tr, "source", "") == "youtube"
            if is_yt_tr and preload_first_http:
                self._spawn_direct_yt_warmup(q_item["search_query"])
            elif not (yt_blocked and is_yt_tr):
                self._store_pre_resolved(self._make_lavalink_cache_key(q_item), tr, t_info)
            return [q_item]

        clean_q = self.resolver.clean_for_search(q) or q
        target_node = self._target_lavalink_node()
        try:
            ytm_res, yt_res = await asyncio.wait_for(
                asyncio.gather(
                    wavelink.Playable.search(clean_q, source=wavelink.TrackSource.YouTubeMusic, node=target_node),
                    wavelink.Playable.search(clean_q, source=wavelink.TrackSource.YouTube, node=target_node),
                    return_exceptions=True,
                ),
                timeout=10.0,
            )
        except Exception:
            return None

        best_cand = None
        best_score = -999999
        for is_ytm_pool, res_pool in ((True, ytm_res), (False, yt_res)):
            cands = self._extract_lavalink_candidates(res_pool)
            cand, sc = self._rank_lavalink_candidates(cands, q, 0, "", "", is_ytm=is_ytm_pool)
            if cand is not None and sc > best_score:
                best_cand, best_score = cand, sc

        if best_cand is None or best_score < 3000:
            try:
                retry_found = await asyncio.wait_for(
                    wavelink.Playable.search(
                        f"{clean_q} official audio",
                        source=wavelink.TrackSource.YouTubeMusic,
                        node=target_node,
                    ),
                    timeout=10.0,
                )
                retry_cands = self._extract_lavalink_candidates(retry_found)
                cand, sc = self._rank_lavalink_candidates(retry_cands, q, 0, "", "", is_ytm=True)
                if cand is not None and sc > best_score:
                    best_cand, best_score = cand, sc
            except Exception:
                pass

        if best_cand is None:
            return None
        q_item, t_info = self._build_lavalink_entry(best_cand, fallback_query=q)
        is_yt_cand = getattr(best_cand, "source", "") == "youtube"
        if is_yt_cand and preload_first_http:
            self._spawn_direct_yt_warmup(q_item["search_query"])
        elif not (yt_blocked and is_yt_cand):
            self._store_pre_resolved(self._make_lavalink_cache_key(q_item), best_cand, t_info)
        return [q_item]

    async def _pre_resolve_lavalink_next(self, next_track: Dict[str, Any]):
        try:
            if not next_track or not self.is_lavalink_vc():
                return
            await self._resolve_lavalink_playable(next_track, store_cache=True)
        except Exception:
            pass

    async def _resolve_lavalink_playable(self, next_item: Dict[str, Any], store_cache: bool = False):
        if wavelink is None:
            return None
        sq = (next_item.get("search_query") or "").strip()
        track_name = (next_item.get("track_name") or "").strip()
        artist_name = (next_item.get("artist_name") or "").strip()
        isrc = (next_item.get("isrc") or "").strip()
        is_url = sq.startswith("http://") or sq.startswith("https://")
        exp_dur = int(next_item.get("expected_duration") or 0)

        cache_key = self._make_lavalink_cache_key(next_item)
        if next_item.get("_force_refresh_http") or next_item.get("_prefer_bridge") or next_item.get("_prefer_alt_client"):
            self._pre_resolved_cache.pop(cache_key, None)
        else:
            now = time.monotonic()
            cached = self._pre_resolved_cache.get(cache_key)
            if cached and (now - cached[0]) < 600.0:
                if not store_cache:
                    self._pre_resolved_cache.pop(cache_key, None)
                return cached[1], dict(cached[2])

        playable = None
        stream_meta = None

        if next_item.get("_lavalink_http_fallback"):
            yt_fb_url = sq if (is_url and ("youtube.com" in sq or "youtu.be" in sq)) else (next_item.get("webpage_url") or "")
            if yt_fb_url and ("youtube.com" in yt_fb_url or "youtu.be" in yt_fb_url):
                direct_res = await self._load_youtube_via_lavalink_http(
                    yt_fb_url,
                    next_item,
                    force_refresh=bool(next_item.get("_force_refresh_http")),
                    prefer_bridge=bool(next_item.get("_prefer_bridge")),
                    prefer_alt_client=bool(next_item.get("_prefer_alt_client")),
                    allow_bridge=not store_cache,
                )
                if direct_res:
                    if store_cache and not direct_res[1].get("_used_bridge"):
                        self._store_pre_resolved(cache_key, direct_res[0], direct_res[1])
                    return direct_res
                if self._is_lavalink_yt_playback_blocked():
                    return None

        target_node = self._target_lavalink_node()
        if is_url and any(d in sq for d in ("youtube.com", "youtu.be")):
            try:
                found = await wavelink.Playable.search(sq, node=target_node)
                cands = self._extract_lavalink_candidates(found)
                playable = cands[0] if cands else None
            except Exception:
                playable = None

        if not playable and not is_url and isrc:
            raw_q = f"{track_name} {artist_name}".strip() if track_name else sq
            clean_q = self.resolver.clean_for_search(raw_q) or raw_q
            isrc_res, ytm_res = await asyncio.gather(
                wavelink.Playable.search(isrc, source=wavelink.TrackSource.YouTubeMusic, node=target_node),
                wavelink.Playable.search(clean_q, source=wavelink.TrackSource.YouTubeMusic, node=target_node) if clean_q else asyncio.sleep(0, result=[]),
                return_exceptions=True,
            )
            isrc_cands = self._extract_lavalink_candidates(isrc_res)
            if isrc_cands:
                isrc_upper = isrc.upper()
                exact_isrc = next(
                    (c for c in isrc_cands if str(getattr(c, "isrc", "") or "").strip().upper() == isrc_upper),
                    None,
                )
                if exact_isrc is not None:
                    playable = exact_isrc
                else:
                    best_isrc, best_isrc_score = self._rank_lavalink_candidates(
                        isrc_cands, sq, exp_dur, track_name, artist_name, is_ytm=True
                    )
                    if best_isrc is not None and best_isrc_score >= 0:
                        playable = best_isrc

            if not playable:
                best_cand = None
                best_score = -999999
                ytm_cands = self._extract_lavalink_candidates(ytm_res)
                if ytm_cands:
                    cand, sc = self._rank_lavalink_candidates(ytm_cands, sq, exp_dur, track_name, artist_name, is_ytm=True)
                    if cand is not None and sc > best_score:
                        best_cand, best_score = cand, sc

                yt_threshold = 1800 if track_name else 800
                if (best_cand is None or best_score < yt_threshold) and clean_q:
                    try:
                        yt_found = await wavelink.Playable.search(clean_q, source=wavelink.TrackSource.YouTube, node=target_node)
                        yt_cands = self._extract_lavalink_candidates(yt_found)
                        cand, sc = self._rank_lavalink_candidates(yt_cands, sq, exp_dur, track_name, artist_name, is_ytm=False)
                        if cand is not None and sc > best_score:
                            best_cand, best_score = cand, sc
                    except Exception:
                        pass

                if (best_cand is None or best_score < 0) and clean_q:
                    try:
                        retry_found = await wavelink.Playable.search(
                            f"{clean_q} official audio",
                            source=wavelink.TrackSource.YouTubeMusic,
                            node=target_node,
                        )
                        retry_cands = self._extract_lavalink_candidates(retry_found)
                        cand, sc = self._rank_lavalink_candidates(retry_cands, sq, exp_dur, track_name, artist_name, is_ytm=True)
                        if cand is not None and sc > best_score:
                            best_cand, best_score = cand, sc
                    except Exception:
                        pass

                playable = best_cand

        if not playable and not is_url and (sq or track_name):
            raw_q = f"{track_name} {artist_name}".strip() if track_name else sq
            clean_q = self.resolver.clean_for_search(raw_q) or raw_q
            best_cand = None
            best_score = -999999

            ytm_res, yt_res = await asyncio.gather(
                wavelink.Playable.search(clean_q, source=wavelink.TrackSource.YouTubeMusic, node=target_node),
                wavelink.Playable.search(clean_q, source=wavelink.TrackSource.YouTube, node=target_node),
                return_exceptions=True,
            )
            for is_ytm_pool, res_pool in ((True, ytm_res), (False, yt_res)):
                cands = self._extract_lavalink_candidates(res_pool)
                cand, sc = self._rank_lavalink_candidates(cands, sq, exp_dur, track_name, artist_name, is_ytm=is_ytm_pool)
                if cand is not None and sc > best_score:
                    best_cand, best_score = cand, sc

            if best_cand is None or best_score < 3000:
                try:
                    retry_found = await wavelink.Playable.search(
                        f"{clean_q} official audio",
                        source=wavelink.TrackSource.YouTubeMusic,
                        node=target_node,
                    )
                    retry_cands = self._extract_lavalink_candidates(retry_found)
                    cand, sc = self._rank_lavalink_candidates(retry_cands, sq, exp_dur, track_name, artist_name, is_ytm=True)
                    if cand is not None and sc > best_score:
                        best_cand, best_score = cand, sc
                except Exception:
                    pass

            playable = best_cand

        used_bridge = False
        bridge_applied_offset = False
        bridge_src_prefix = "stream"
        bridge_proxy_val = None
        if not playable:
            is_sc_url = is_url and (
                "soundcloud.com" in sq.lower()
                or "soundcloud.com" in str(next_item.get("webpage_url", "")).lower()
            )
            if next_item.get("_force_refresh_http") and sq:
                cache_k = self.resolver._normalize_stream_cache_key(sq)
                async with self.resolver._cache_lock:
                    self.resolver._stream_cache.pop(cache_k, None)
            stream_meta = await self.resolver.get_live_stream(
                sq or next_item.get("title", ""),
                expected_duration=exp_dur,
            )
            if is_sc_url and (
                not stream_meta
                or not stream_meta.get("stream_url")
                or bool(stream_meta.get("is_preview"))
                or "/preview/" in str(stream_meta.get("stream_url") or "").lower()
            ):
                sc_query = f"{track_name} {artist_name}".strip() or next_item.get("title") or ""
                clean_sc_q = self.resolver.clean_for_search(sc_query) or sc_query
                if clean_sc_q and not clean_sc_q.startswith(("http://", "https://")):
                    ytm_res, yt_res = await asyncio.gather(
                        wavelink.Playable.search(clean_sc_q, source=wavelink.TrackSource.YouTubeMusic, node=target_node),
                        wavelink.Playable.search(clean_sc_q, source=wavelink.TrackSource.YouTube, node=target_node),
                        return_exceptions=True,
                    )
                    best_cand = None
                    best_score = -999999
                    for is_ytm_pool, res_pool in ((True, ytm_res), (False, yt_res)):
                        cands = self._extract_lavalink_candidates(res_pool)
                        cand, sc_score = self._rank_lavalink_candidates(cands, clean_sc_q, exp_dur, track_name, artist_name, is_ytm=is_ytm_pool)
                        if cand is not None and sc_score > best_score:
                            best_cand, best_score = cand, sc_score
                    if best_cand is not None:
                        playable = best_cand
                        stream_meta = None
            if not playable and (not stream_meta or not stream_meta.get("stream_url")):
                track_title = next_item.get("title") or sq
                stream_meta = await self.resolver.get_fallback_stream(track_title)
            if not playable and stream_meta and stream_meta.get("stream_url"):
                raw_stream_url = stream_meta["stream_url"]
                hdrs = stream_meta.get("http_headers") or {}
                yt_proxy = getattr(self.resolver, "yt_proxy", "") or ""
                is_yt_raw = any(h in raw_stream_url.lower() for h in ("googlevideo.com", "youtube.com", "youtu.be"))
                needs_bridge = (
                    "streetvoice.com" in sq
                    or "streetvoice.com" in str(next_item.get("webpage_url", ""))
                    or "bilibili.com" in sq
                    or "b23.tv" in sq
                    or "bilibili.com" in str(next_item.get("webpage_url", ""))
                    or is_sc_url
                    or ".m3u8" in raw_stream_url.lower()
                    or any(k.lower() in ("referer", "origin") for k in hdrs)
                    or (bool(yt_proxy) and is_yt_raw)
                    or bool(next_item.get("_prefer_bridge"))
                )
                if not needs_bridge:
                    try:
                        found = await wavelink.Playable.search(raw_stream_url, node=target_node)
                        cands = self._extract_lavalink_candidates(found)
                        playable = cands[0] if cands else None
                    except Exception:
                        playable = None

                if playable is None and not store_cache:
                    bridge = getattr(self.bot, "audio_bridge", None)
                    if bridge and bridge.is_running:
                        try:
                            if "streetvoice.com" in (sq + str(next_item.get("webpage_url", ""))):
                                src_prefix = "sv"
                            elif "bilibili.com" in sq or "b23.tv" in sq or "bilibili.com" in str(next_item.get("webpage_url", "")):
                                src_prefix = "bili"
                            elif is_sc_url:
                                src_prefix = "sc"
                            elif is_yt_raw:
                                src_prefix = "yt"
                            else:
                                src_prefix = "stream"
                            is_live_stream = bool(stream_meta.get("is_live", False))
                            bridge_start_off = float(next_item.get("start_offset") or stream_meta.get("start_offset") or 0.0)
                            effective_bridge_start = bridge_start_off if (not is_live_stream and bridge_start_off > 0.0) else 0.0
                            ni_id = str(next_item.get("id") or "").strip()
                            sm_id = str(stream_meta.get("id") or "").strip()
                            bridge_track_id = ni_id if ("_p" in ni_id) else (sm_id or ni_id or None)
                            bridge_url = bridge.register_stream(
                                raw_stream_url,
                                http_headers=hdrs,
                                track_id=bridge_track_id,
                                is_live=is_live_stream,
                                source_prefix=src_prefix,
                                proxy_url=(yt_proxy if (yt_proxy and is_yt_raw) else None),
                                start_seconds=effective_bridge_start,
                            )
                            try:
                                found = await wavelink.Playable.search(bridge_url, node=target_node)
                                cands = self._extract_lavalink_candidates(found)
                                playable = cands[0] if cands else None
                            except Exception:
                                playable = None
                            if playable is not None:
                                used_bridge = True
                                bridge_applied_offset = effective_bridge_start > 0.0
                                bridge_src_prefix = src_prefix
                                bridge_proxy_val = (yt_proxy if (yt_proxy and is_yt_raw) else None)
                            elif src_prefix in ("bili", "sv", "sc", "stream"):
                                cache_k = self.resolver._normalize_stream_cache_key(sq)
                                async with self.resolver._cache_lock:
                                    self.resolver._stream_cache.pop(cache_k, None)
                                retry_meta = await self.resolver.get_live_stream(sq, expected_duration=exp_dur)
                                if retry_meta and retry_meta.get("stream_url"):
                                    stream_meta = retry_meta
                                    retry_is_live = bool(retry_meta.get("is_live", False))
                                    retry_start_off = float(next_item.get("start_offset") or retry_meta.get("start_offset") or 0.0)
                                    retry_bridge_start = retry_start_off if (not retry_is_live and retry_start_off > 0.0) else 0.0
                                    r_sm_id = str(retry_meta.get("id") or "").strip()
                                    retry_track_id = ni_id if ("_p" in ni_id) else (r_sm_id or ni_id or None)
                                    retry_bridge_url = bridge.register_stream(
                                        retry_meta["stream_url"],
                                        http_headers=retry_meta.get("http_headers") or hdrs,
                                        track_id=retry_track_id,
                                        is_live=retry_is_live,
                                        source_prefix=src_prefix,
                                        start_seconds=retry_bridge_start,
                                    )
                                    found = await wavelink.Playable.search(retry_bridge_url, node=target_node)
                                    cands = self._extract_lavalink_candidates(found)
                                    playable = cands[0] if cands else None
                                    if playable is not None:
                                        used_bridge = True
                                        bridge_applied_offset = retry_bridge_start > 0.0
                                        bridge_src_prefix = src_prefix
                                        bridge_proxy_val = None
                        except Exception:
                            playable = None

        if not playable:
            return None

        if getattr(playable, "source", "") == "youtube" and self._is_lavalink_yt_playback_blocked():
            yt_url = getattr(playable, "uri", None) or (sq if is_url else "")
            if yt_url and ("youtube.com" in yt_url or "youtu.be" in yt_url):
                merged_fb = {
                    "id": next_item.get("id") or getattr(playable, "identifier", None),
                    "title": next_item.get("title") or getattr(playable, "title", None) or "Unknown",
                    "uploader": next_item.get("uploader") or getattr(playable, "author", None) or "Unknown",
                    "duration": _sanitize_duration_sec(next_item.get("duration")) or _playable_duration_sec(playable),
                    "thumbnail": next_item.get("thumbnail") or getattr(playable, "artwork", None) or "",
                    "webpage_url": next_item.get("webpage_url") or yt_url,
                    "start_offset": next_item.get("start_offset") or 0.0,
                    "_skip_sponsorblock": bool(next_item.get("_skip_sponsorblock")),
                }
                direct_res = await self._load_youtube_via_lavalink_http(
                    yt_url,
                    merged_fb,
                    force_refresh=bool(next_item.get("_force_refresh_http")),
                    prefer_bridge=bool(next_item.get("_prefer_bridge")),
                    prefer_alt_client=bool(next_item.get("_prefer_alt_client")),
                    allow_bridge=not store_cache,
                )
                if direct_res:
                    if store_cache and not direct_res[1].get("_used_bridge"):
                        self._store_pre_resolved(cache_key, direct_res[0], direct_res[1])
                    return direct_res
                if store_cache:
                    return None
                logging.getLogger("discord.player").warning(
                    "Direct YouTube extraction failed for %s; skipping unavailable track.",
                    yt_url,
                )
                return None

        _ni_id_raw = str(next_item.get("id") or "").strip()
        vid_id = _ni_id_raw if ("_p" in _ni_id_raw) else ((stream_meta or {}).get("id") or next_item.get("id") or getattr(playable, "identifier", None))
        dur_sec = _playable_duration_sec(playable, used_bridge=used_bridge) or _sanitize_duration_sec(
            (stream_meta or {}).get("duration") or next_item.get("duration")
        )
        start_off = float(next_item.get("start_offset") or (stream_meta or {}).get("start_offset") or 0.0)
        if start_off <= 0.0 and vid_id and re.match(r"^[0-9A-Za-z_-]{11}$", str(vid_id)):
            sb_off = self.resolver.get_cached_sponsorblock_offset(str(vid_id))
            if sb_off is not None:
                start_off = sb_off
            elif store_cache:
                start_off = await self.resolver._fetch_sponsorblock_offset(str(vid_id))

        is_http_playable = used_bridge or getattr(playable, "source", "") == "http" or getattr(playable, "title", None) in (None, "", "Unknown title")
        if is_http_playable:
            placeholder_titles = ("", "Unknown", "Unknown title", "Bilibili Track")
            placeholder_uploaders = ("", "Unknown", "Bilibili", "SoundCloud")
            ni_title = str(next_item.get("title") or "").strip()
            sm_title = str((stream_meta or {}).get("title") or "").strip()
            ni_up = str(next_item.get("uploader") or "").strip()
            sm_up = str((stream_meta or {}).get("uploader") or "").strip()
            title_val = (ni_title if ni_title not in placeholder_titles else sm_title) or ni_title or sm_title or "Unknown"
            uploader_val = (ni_up if ni_up not in placeholder_uploaders else sm_up) or ni_up or sm_up or "Unknown"
            thumb_val = next_item.get("thumbnail") or (stream_meta or {}).get("thumbnail") or ""
            web_val = next_item.get("webpage_url") or (stream_meta or {}).get("webpage_url") or ""
            stream_val = (stream_meta or {}).get("stream_url") or web_val
        else:
            title_val = getattr(playable, "title", None) or (stream_meta or {}).get("title") or next_item.get("title") or "Unknown"
            uploader_val = getattr(playable, "author", None) or (stream_meta or {}).get("uploader") or next_item.get("uploader") or "Unknown"
            thumb_val = getattr(playable, "artwork", None) or (stream_meta or {}).get("thumbnail") or next_item.get("thumbnail") or ""
            web_val = getattr(playable, "uri", None) or (stream_meta or {}).get("webpage_url") or next_item.get("webpage_url") or ""
            stream_val = getattr(playable, "uri", None) or (stream_meta or {}).get("stream_url") or ""

        track_info = {
            "id": vid_id,
            "title": title_val,
            "uploader": uploader_val,
            "duration": dur_sec,
            "thumbnail": thumb_val,
            "webpage_url": web_val,
            "stream_url": stream_val,
            "is_live": bool(getattr(playable, "is_stream", False)) if not used_bridge else bool((stream_meta or {}).get("is_live", False)),
            "start_offset": start_off,
            "_used_bridge": used_bridge,
            "_bridge_applied_offset": bridge_applied_offset,
            "http_headers": dict((stream_meta or {}).get("http_headers") or {}),
            "_bridge_source_prefix": bridge_src_prefix,
            "_bridge_proxy_url": bridge_proxy_val,
        }
        if store_cache and not used_bridge:
            self._store_pre_resolved(cache_key, playable, track_info)
        return playable, track_info

    async def _apply_background_sponsorblock(self, vid_id: str, expected_token: int):
        try:
            offset = await self.resolver._fetch_sponsorblock_offset(vid_id)
            if offset < 3.0:
                return
            curr_snap = self.current or {}
            if curr_snap.get("is_live", False):
                return
            curr_dur = _sanitize_duration_sec(curr_snap.get("duration"))
            if curr_dur > 0 and offset >= (curr_dur - 5):
                return
            curr_stream = str(curr_snap.get("stream_url") or "")
            active_id = str(getattr(self, "_active_playable_id", "") or "")
            if "googlevideo.com" in curr_stream.lower() or "googlevideo.com" in active_id.lower():
                return
            while True:
                if self.stream_token != expected_token or self.is_manual_interruption:
                    return
                if not self.is_lavalink_vc() or not self.vc_is_playing():
                    return
                if getattr(self, "_current_used_bridge", False) or getattr(self, "_pending_seek_pos", None) is not None:
                    return
                started_at = float(getattr(self, "track_start_time", 0.0) or 0.0)
                remaining = 1.5 - (time.time() - started_at)
                if remaining <= 0.0:
                    break
                await asyncio.sleep(min(0.25, remaining))
            elapsed = self.get_elapsed_seconds()
            if elapsed < (offset - 1.0):
                await self.voice_client.seek(int(offset * 1000))
                self._bridge_time_offset = 0.0
                self.track_start_time = time.time() - offset
                if self.current:
                    self.current["start_offset"] = offset
        except Exception:
            pass

    def _record_play_stat(self, next_item: Dict[str, Any]):
        if not next_item or next_item.get("_is_resumed_segment") or next_item.get("_lavalink_http_fallback"):
            return
        stats_mgr = getattr(self.bot, "play_stats", None)
        if not stats_mgr:
            return
        req_id = next_item.get("requester_id")
        bot_uid = getattr(getattr(self.bot, "user", None), "id", None)
        if not req_id or (bot_uid is not None and req_id == bot_uid):
            return
        curr = self.current or {}
        track_id = str(curr.get("id") or next_item.get("id") or "")
        title = str(curr.get("title") or next_item.get("title") or "Unknown")
        uploader = str(curr.get("uploader") or next_item.get("uploader") or "Unknown")
        web_url = str(curr.get("webpage_url") or next_item.get("webpage_url") or "")
        try:
            task = asyncio.create_task(
                stats_mgr.record_play(self.guild_id, int(req_id), track_id, title, uploader, web_url)
            )
            _DYING_TASKS.add(task)
            task.add_done_callback(_DYING_TASKS.discard)
        except Exception:
            pass

    async def _reap_empty_guild(self, guild_obj) -> None:
        await self.clear_panel_buttons()
        await self.disconnect_voice()
        if self.current_text_channel:
            msgs = {
                "zh_TW": "語音頻道內無人收聽，已自動離開。",
                "zh_CN": "语音频道内无人收听，已自动离开。",
                "en_US": "Voice channel empty. Disconnected.",
                "ja_JP": "ボイスチャンネルに誰もいないため自動退出しました。"
            }
            try:
                await self.current_text_channel.send(msgs.get(self.locale, "Disconnected."))
            except Exception:
                pass
        self.destroy()
        if hasattr(self.bot, "players") and self.bot.players.get(self.guild_id) is self:
            self.bot.players.pop(self.guild_id, None)

    async def _wait_lavalink_track_finish(self) -> None:
        """Wait until the active Lavalink track finishes or the watchdog detects an idle end."""
        stopped_ticks = 0
        disconnected_ticks = 0
        while not self.play_next_event.is_set() and not self.bot.is_closed():
            try:
                await asyncio.wait_for(self.play_next_event.wait(), timeout=5.0)
                break
            except (asyncio.TimeoutError, TimeoutError):
                if self.voice_client is None:
                    break
                if not self.vc_is_connected():
                    disconnected_ticks += 1
                    if disconnected_ticks >= 3:
                        break
                    continue
                disconnected_ticks = 0
                vc = self.voice_client
                if self.is_lavalink_vc(vc) and not self.is_restarting_stream:
                    curr_snap = self.current or {}
                    exp_dur = _sanitize_duration_sec(curr_snap.get("duration"))
                    overtime = (
                        not self.vc_is_paused()
                        and exp_dur > 0
                        and not curr_snap.get("is_live", False)
                        and (time.time() - self.track_start_time) > (exp_dur + 15.0)
                    )
                    if self.is_manual_interruption or overtime:
                        node = getattr(vc, "node", None)
                        if node is not None and hasattr(node, "fetch_player_info"):
                            try:
                                info = await asyncio.wait_for(node.fetch_player_info(self.guild_id), timeout=2.5)
                            except Exception:
                                info = "ERR"
                            if info != "ERR" and (info is None or getattr(info, "track", None) is None):
                                logging.getLogger("discord.player").warning(
                                    "Lavalink watchdog verified no active track on server in guild %s; forcing advance",
                                    self.guild_id,
                                )
                                if hasattr(vc, "_current"):
                                    try:
                                        vc._current = None
                                    except Exception:
                                        pass
                                self.stop_ticker()
                                wl_mgr = getattr(self.bot, "wavelink_manager", None)
                                if wl_mgr is not None and hasattr(wl_mgr, "ensure_ws_alive"):
                                    asyncio.create_task(wl_mgr.ensure_ws_alive(node))
                                break
                if not self.vc_is_playing() and not self.vc_is_paused() and not self.is_restarting_stream:
                    stopped_ticks += 1
                    if stopped_ticks >= 2:
                        logging.getLogger("discord.player").warning(
                            "Lavalink watchdog recovered stalled track_end in guild %s",
                            self.guild_id,
                        )
                        break
                else:
                    stopped_ticks = 0

    async def audio_loop(self):
        if hasattr(self.bot, "wait_until_ready"):
            try:
                await self.bot.wait_until_ready()
            except Exception:
                pass
        idle_counter = 0
        idle_playback_counter = 0
        disconnected_idle_counter = 0
        while not self.bot.is_closed():
            try:
                self.play_next_event.clear()
                self.skip_votes.clear()

                if getattr(self, "_resumed_active_track", False) and self.current and self.is_lavalink_vc() and self.vc_is_connected():
                    self._resumed_active_track = False
                    self.start_ticker()
                    if self.queue:
                        asyncio.create_task(self._pre_resolve_lavalink_next(self.queue[0]))
                    if not self._active_playable_id:
                        self._active_playable_id = getattr(getattr(self.voice_client, "current", None), "identifier", None)
                    await self._wait_lavalink_track_finish()
                    self._active_playable_id = None
                    continue

                if self.voice_client is not None and not self.vc_is_connected():
                    if self._disconnected_since == 0.0:
                        self._disconnected_since = time.monotonic()
                    elif (time.monotonic() - self._disconnected_since) > 15.0:
                        await self.clear_panel_buttons()
                        await self.disconnect_voice()
                        self.destroy()
                        if hasattr(self.bot, "players") and self.bot.players.get(self.guild_id) is self:
                            self.bot.players.pop(self.guild_id, None)
                        break
                    await asyncio.sleep(1.0)
                    continue
                else:
                    self._disconnected_since = 0.0

                if self.auto_disconnect and self.vc_is_connected() and getattr(self.voice_client, "channel", None):
                    if hasattr(self.bot, "voice_reaper"):
                        reaper = self.bot.voice_reaper
                        if reaper.is_channel_empty(self.voice_client.channel):
                            guild_obj = self.bot.get_guild(self.guild_id) or getattr(self.voice_client.channel, "guild", None)
                            if guild_obj is not None:
                                reaper.schedule_reap(guild_obj, lambda g: self._reap_empty_guild(g))
                    else:
                        listeners = [m for m in self.voice_client.channel.members if not m.bot]
                        if not listeners:
                            idle_counter += 1
                            if idle_counter >= 30:
                                await self._reap_empty_guild(self.bot.get_guild(self.guild_id))
                                break
                        else:
                            idle_counter = 0

                seed_info = None
                async with self.lock:
                    if self.loop_mode == "off" and not self.queue and self.autoplay and not getattr(self, "_autoplay_paused", False):
                        if getattr(self, "_consecutive_lavalink_failures", 0) >= 3:
                            logging.getLogger("discord.player").warning(
                                "Paused Autoplay in guild %s after %s consecutive Lavalink load failures.",
                                self.guild_id,
                                self._consecutive_lavalink_failures,
                            )
                            self._autoplay_paused = True
                        else:
                            seed_info = self.current or self.current_meta or self.last_played_meta or (self.history[-1] if self.history else None)

                if seed_info and not self.queue and self.loop_mode == "off" and not getattr(self, "_autoplay_paused", False):
                    hist_ids = [str(h.get("id")) for h in self.history if h.get("id")]
                    rec = await self.resolver.get_autoplay_recommendation(seed_info, hist_ids)
                    if rec:
                        self._consecutive_autoplay_empty = 0
                        rec["requester_id"] = getattr(getattr(self.bot, "user", None), "id", None)
                        ap_names = {
                            "zh_TW": "自動推薦續播",
                            "zh_CN": "自动推荐续播",
                            "en_US": "Autoplay",
                            "ja_JP": "自動連續再生"
                        }
                        rec["requester_name"] = ap_names.get(self.locale, "Autoplay")
                        async with self.lock:
                            if not self.queue and self.autoplay and self.loop_mode == "off" and not getattr(self, "_autoplay_paused", False):
                                self.queue.append(rec)
                    else:
                        self._consecutive_autoplay_empty = getattr(self, "_consecutive_autoplay_empty", 0) + 1
                        if self._consecutive_autoplay_empty >= 3:
                            self._autoplay_paused = True

                next_item = None
                async with self.lock:
                    if self.loop_mode == "single" and self.current_meta and not (self.queue and (self.queue[0].get("_from_previous") or self.queue[0].get("_is_resumed_segment"))):
                        next_item = self._clean_loop_copy(self.current_meta)
                    elif self.queue:
                        next_item = self.queue.pop(0)
                        from_prev = bool(next_item.pop("_from_previous", False))
                        if next_item.get("requester_id") != getattr(getattr(self.bot, "user", None), "id", None):
                            self._consecutive_lavalink_failures = 0
                            self._autoplay_paused = False
                        if self.current_meta and self.loop_mode != "single" and not next_item.get("_is_resumed_segment") and not from_prev:
                            hist_copy = dict(self.current_meta)
                            if self.current:
                                for k in ("id", "title", "uploader", "duration", "thumbnail", "webpage_url"):
                                    if self.current.get(k) and (k not in hist_copy or hist_copy.get(k) in (None, "", "Unknown")):
                                        hist_copy[k] = self.current[k]
                                cur_web = self.current.get("webpage_url") or ""
                                if ("youtube.com" in cur_web or "youtu.be" in cur_web) and not str(hist_copy.get("search_query", "")).startswith("http"):
                                    hist_copy["search_query"] = cur_web
                            hist_copy = self._clean_loop_copy(hist_copy)
                            self._append_history(hist_copy)
                        if self.loop_mode == "queue" and self.current_meta and not from_prev and not next_item.get("_is_resumed_segment"):
                            self.queue.append(self._clean_loop_copy(self.current_meta))
                    elif self.loop_mode == "queue" and self.current_meta:
                        next_item = self._clean_loop_copy(self.current_meta)

                    if not next_item:
                        if self.current_meta and self.loop_mode != "single" and not self.current_meta.get("_is_resumed_segment") and not self.current_meta.get("_from_previous"):
                            hist_copy = dict(self.current_meta)
                            if self.current:
                                for k in ("id", "title", "uploader", "duration", "thumbnail", "webpage_url"):
                                    if self.current.get(k) and (k not in hist_copy or hist_copy.get(k) in (None, "", "Unknown")):
                                        hist_copy[k] = self.current[k]
                                cur_web = self.current.get("webpage_url") or ""
                                if ("youtube.com" in cur_web or "youtu.be" in cur_web) and not str(hist_copy.get("search_query", "")).startswith("http"):
                                    hist_copy["search_query"] = cur_web
                            self._append_history(self._clean_loop_copy(hist_copy))
                        self.current = None
                        self.current_meta = None
                        self._active_playable_id = None
                        self._bridge_time_offset = 0.0
                        self.queue_event.clear()

                if not next_item:
                    if getattr(self, "_track_stuck_pending_stop", False):
                        self._track_stuck_pending_stop = False
                        if self.voice_client and self.is_lavalink_vc(self.voice_client):
                            await self._safe_vc_stop(self.voice_client)
                    if self.panel_message:
                        await self.clear_panel_buttons()
                    if not getattr(self.bot, "_hot_restart_requested", False) and self.vc_is_connected():
                        asyncio.create_task(self.update_voice_channel_status(""))
                    if self.auto_disconnect and self.vc_is_connected():
                        disconnected_idle_counter = 0
                        idle_playback_counter += 1
                        if idle_playback_counter >= 90:
                            await self.clear_panel_buttons()
                            await self.disconnect_voice()
                            if self.current_text_channel:
                                msgs = {
                                    "zh_TW": "播放已結束且閒置超過 3 分鐘，已自動離開語音頻道。",
                                    "zh_CN": "播放已结束且闲置超过 3 分钟，已自动离开语音频道。",
                                    "en_US": "Playback finished and idle for 3 minutes. Disconnected.",
                                    "ja_JP": "再生が終了し、3分間待機したため自動退出しました。"
                                }
                                try:
                                    await self.current_text_channel.send(msgs.get(self.locale, "Disconnected due to inactivity."))
                                except Exception:
                                    pass
                            self.destroy()
                            if self.bot.players.get(self.guild_id) is self:
                                self.bot.players.pop(self.guild_id, None)
                            break
                    elif not self.vc_is_connected():
                        disconnected_idle_counter += 1
                        if disconnected_idle_counter >= 30:
                            self.destroy()
                            if hasattr(self.bot, "players") and self.bot.players.get(self.guild_id) is self:
                                self.bot.players.pop(self.guild_id, None)
                            break
                    try:
                        await asyncio.wait_for(self.queue_event.wait(), timeout=2.0)
                    except (asyncio.TimeoutError, TimeoutError):
                        pass
                    continue
                else:
                    idle_playback_counter = 0
                    disconnected_idle_counter = 0

                if self.is_lavalink_vc():
                    if not self.vc_is_connected():
                        if not self.voice_client:
                            self.current = None
                            self.current_meta = None
                            self.destroy()
                            if self.bot.players.get(self.guild_id) is self:
                                self.bot.players.pop(self.guild_id, None)
                            break
                        async with self.lock:
                            self.queue.insert(0, next_item)
                        await asyncio.sleep(1.0)
                        continue

                    resolved = await self._resolve_lavalink_playable(next_item)
                    if not resolved:
                        logging.getLogger("discord.player").warning(
                            "Failed to resolve playable for %s in guild %s",
                            next_item.get("title"),
                            self.guild_id,
                        )
                        if self.current_text_channel and not next_item.get("_is_autoplay"):
                            try:
                                guild_obj = getattr(self.current_text_channel, "guild", None) or (self.bot.get_guild(self.guild_id) if hasattr(self.bot, "get_guild") else None)
                                loc = self.bot.get_guild_locale(guild_obj) if hasattr(self.bot, "get_guild_locale") else "zh_TW"
                                fail_title = str(next_item.get("title") or next_item.get("search_query") or "Unknown")[:120]
                                fail_msgs = {
                                    "zh_TW": f"⚠️ 無法載入《{fail_title}》，已略過。",
                                    "zh_CN": f"⚠️ 无法加载《{fail_title}》，已跳过。",
                                    "ja_JP": f"⚠️ 「{fail_title}」を読み込めなかったためスキップしました。",
                                    "en_US": f"⚠️ Failed to load **{fail_title}**; skipped.",
                                }
                                await self.current_text_channel.send(fail_msgs.get(loc, fail_msgs["en_US"]))
                            except Exception:
                                pass
                        self._consecutive_lavalink_failures = getattr(self, "_consecutive_lavalink_failures", 0) + 1
                        self.current = None
                        self.current_meta = None
                        self._active_playable_id = None
                        self._bridge_time_offset = 0.0
                        if next_item.get("id"):
                            self._append_history({"id": next_item["id"]})
                        await asyncio.sleep(1.5)
                        continue

                    playable, track_stream = resolved
                    self.current = track_stream
                    self.current_meta = next_item
                    self.last_played_meta = next_item
                    self._current_used_bridge = bool(track_stream.get("_used_bridge", False))

                    if next_item.get("title") and (track_stream.get("title") in ["Unknown", "StreetVoice Song", "StreetVoice Track"] or re.match(r"^\d+-\d+-\d+$", str(track_stream.get("title", "")))):
                        self.current["title"] = next_item["title"]
                    if next_item.get("uploader") and next_item["uploader"] != "Unknown":
                        self.current["uploader"] = next_item["uploader"]
                    if next_item.get("duration", 0) > 0 and self.current.get("duration", 0) == 0:
                        self.current["duration"] = next_item["duration"]
                    if next_item.get("thumbnail") and not self.current.get("thumbnail"):
                        self.current["thumbnail"] = next_item["thumbnail"]
                    if next_item.get("webpage_url") and not self.current.get("webpage_url", "").startswith("http"):
                        self.current["webpage_url"] = next_item["webpage_url"]

                    self.stream_token += 1
                    curr_token = self.stream_token
                    self.play_next_event.clear()
                    self.is_manual_interruption = False
                    self._last_track_failed = False
                    self._last_track_was_stuck = False
                    self._track_ended_with_error = False
                    self._last_track_exception_msg = ""
                    self._pending_seek_pos = None
                    self._pending_seek_at = 0.0
                    start_off = float(self.current.get("start_offset") or next_item.get("start_offset") or 0.0)
                    start_paused = bool(next_item.pop("_start_paused", False))
                    if track_stream.get("_bridge_applied_offset") and start_off > 0.0:
                        self._bridge_time_offset = start_off
                        play_start_ms = 0
                    elif self._current_used_bridge:
                        self._bridge_time_offset = 0.0
                        play_start_ms = 0
                    else:
                        self._bridge_time_offset = 0.0
                        play_start_ms = max(0, int(start_off * 1000))
                    self.track_start_time = time.time() - start_off
                    self.pause_time = time.time() if start_paused else 0.0
                    self._active_playable_id = getattr(playable, "identifier", None)
                    self._track_stuck_pending_stop = False
                    self.play_next_event.clear()
                    play_filters = self._build_lavalink_filters()
                    try:
                        await self.voice_client.play(
                            playable,
                            start=play_start_ms,
                            volume=int(round(self.volume * 100)),
                            paused=start_paused,
                            filters=play_filters,
                        )
                    except Exception as ex:
                        logging.getLogger("discord.player").error("Lavalink play failed: %s", ex, exc_info=True)
                        self._consecutive_lavalink_failures = getattr(self, "_consecutive_lavalink_failures", 0) + 1
                        self.current = None
                        self.current_meta = None
                        self._active_playable_id = None
                        self._bridge_time_offset = 0.0
                        await asyncio.sleep(1.5)
                        continue

                    vid_id = self.current.get("id")
                    self._record_play_stat(next_item)
                    if (
                        start_off <= 0.0
                        and not next_item.get("_skip_sponsorblock")
                        and not self._current_used_bridge
                        and vid_id
                        and re.match(r"^[0-9A-Za-z_-]{11}$", str(vid_id))
                        and self.resolver.get_cached_sponsorblock_offset(str(vid_id)) is None
                    ):
                        asyncio.create_task(self._apply_background_sponsorblock(str(vid_id), curr_token))

                    if not ((next_item.get("_lavalink_http_fallback") or next_item.get("_is_resumed_segment")) and self.panel_message):
                        asyncio.create_task(self.post_new_panel())
                    status_icon = "⏸️" if start_paused else "🎵"
                    status_text = self._format_voice_status(status_icon, self.current.get("title"))
                    if status_text:
                        asyncio.create_task(self.update_voice_channel_status(status_text))
                    self.start_ticker()
                    if self.queue:
                        asyncio.create_task(self._pre_resolve_lavalink_next(self.queue[0]))
                    await self._wait_lavalink_track_finish()
                    self._active_playable_id = None

                    if (
                        getattr(self, "_track_ended_with_error", False)
                        and not self.is_manual_interruption
                        and not next_item.get("_lavalink_http_fallback")
                        and getattr(playable, "source", "") == "youtube"
                    ):
                        self._track_ended_with_error = False
                        fail_cnt = getattr(self.bot, "_lavalink_yt_direct_fail_count", 0) + 1
                        self.bot._lavalink_yt_direct_fail_count = fail_cnt
                        if fail_cnt >= 2:
                            self.bot._lavalink_yt_direct_blocked_until = time.monotonic() + 1800.0
                            logging.getLogger("discord.player").warning(
                                "YouTube plugin clients failed %s times; routing YouTube playback via direct HTTP into Lavalink for 30 minutes.",
                                fail_cnt,
                            )

                        fb_url = (self.current or {}).get("webpage_url") or next_item.get("webpage_url") or ""
                        if fb_url and ("youtube.com" in fb_url or "youtu.be" in fb_url):
                            retry_item = dict(next_item)
                            if self.current:
                                retry_item["id"] = self.current.get("id") or retry_item.get("id")
                                retry_item["title"] = self.current.get("title") or retry_item.get("title")
                                retry_item["uploader"] = self.current.get("uploader") or retry_item.get("uploader")
                                retry_item["duration"] = self.current.get("duration") or retry_item.get("duration")
                                retry_item["thumbnail"] = self.current.get("thumbnail") or retry_item.get("thumbnail")
                                retry_item["webpage_url"] = fb_url
                            retry_item["search_query"] = fb_url
                            retry_item["_lavalink_http_fallback"] = True
                            retry_item["_is_resumed_segment"] = True
                            self._consecutive_lavalink_failures = max(0, getattr(self, "_consecutive_lavalink_failures", 1) - 1)
                            async with self.lock:
                                self.queue.insert(0, retry_item)
                            continue
                    elif (
                        getattr(self, "_track_ended_with_error", False)
                        and not self.is_manual_interruption
                        and (getattr(playable, "source", "") == "http" or getattr(self, "_current_used_bridge", False))
                        and next_item.get("_http_retry_count", 0) < (2 if getattr(self, "_last_track_was_stuck", False) else 1)
                    ):
                        was_stuck = bool(getattr(self, "_last_track_was_stuck", False))
                        self._track_ended_with_error = False
                        self._last_track_was_stuck = False
                        fb_url = (self.current or {}).get("webpage_url") or next_item.get("webpage_url") or ""
                        vid_id_fb = (self.current or {}).get("id") or next_item.get("id") or ""
                        if fb_url and ("youtube.com" in fb_url or "youtu.be" in fb_url):
                            yt_fb_url = fb_url
                        elif (not fb_url or not fb_url.startswith(("http://", "https://"))) and vid_id_fb and re.match(r"^[0-9A-Za-z_-]{11}$", str(vid_id_fb)):
                            yt_fb_url = f"https://www.youtube.com/watch?v={vid_id_fb}"
                        else:
                            yt_fb_url = ""
                        exc_msg = getattr(self, "_last_track_exception_msg", "")
                        is_yt_fb = bool(yt_fb_url)
                        is_302_http = "302" in exc_msg
                        retry_url = yt_fb_url or fb_url
                        if retry_url and (is_yt_fb or is_302_http or was_stuck or getattr(self, "_current_used_bridge", False)):
                            retry_num = next_item.get("_http_retry_count", 0) + 1
                            retry_item = dict(next_item)
                            if self.current:
                                retry_item["id"] = self.current.get("id") or retry_item.get("id")
                                retry_item["title"] = self.current.get("title") or retry_item.get("title")
                                retry_item["uploader"] = self.current.get("uploader") or retry_item.get("uploader")
                                retry_item["duration"] = self.current.get("duration") or retry_item.get("duration")
                                retry_item["thumbnail"] = self.current.get("thumbnail") or retry_item.get("thumbnail")
                                retry_item["webpage_url"] = fb_url or retry_url
                            retry_item["search_query"] = retry_url
                            if is_yt_fb:
                                retry_item["_lavalink_http_fallback"] = True
                                if not was_stuck:
                                    retry_item["_prefer_alt_client"] = True
                                    if hasattr(self.resolver, "evict_direct_pools"):
                                        self.resolver.evict_direct_pools()
                            retry_item["_force_refresh_http"] = True
                            retry_item["_http_retry_count"] = retry_num
                            retry_item["_is_resumed_segment"] = True
                            is_live_cur = bool((self.current or {}).get("is_live", False))
                            if was_stuck:
                                retry_item["_prefer_bridge"] = True
                                retry_item["_prefer_alt_client"] = True
                                if retry_num >= 2 or is_live_cur:
                                    retry_item["start_offset"] = 0
                                    retry_item["_skip_sponsorblock"] = True
                                else:
                                    last_pos_ms = getattr(self.voice_client, "_last_position", None)
                                    if last_pos_ms is None:
                                        last_pos_ms = getattr(self.voice_client, "position", 0) or 0
                                    raw_last_pos_sec = max(0, int(int(last_pos_ms) // 1000))
                                    bridge_off = float(getattr(self, "_bridge_time_offset", 0.0) or 0.0)
                                    cur_start_off = float((self.current or {}).get("start_offset") or start_off or 0.0)
                                    if raw_last_pos_sec > 0 or bridge_off > 0.0:
                                        actual_elapsed = int(raw_last_pos_sec + bridge_off)
                                        if cur_start_off > 0.0 and raw_last_pos_sec < int(cur_start_off) and getattr(self, "_pending_seek_pos", None) is None:
                                            actual_elapsed = max(actual_elapsed, int(cur_start_off))
                                    else:
                                        actual_elapsed = int(cur_start_off)
                                    retry_item["start_offset"] = actual_elapsed if actual_elapsed >= 3 else 0
                            else:
                                wall_elapsed = max(0.0, (self.pause_time if self.pause_time > 0.0 else time.time()) - self.track_start_time)
                                elapsed = max(self.get_elapsed_seconds(), int(wall_elapsed))
                                if is_302_http:
                                    retry_item["_prefer_bridge"] = True
                                if not is_live_cur and elapsed >= 3.0:
                                    retry_item["start_offset"] = max(0, int(elapsed))
                                elif is_live_cur:
                                    retry_item["start_offset"] = 0
                            self._consecutive_lavalink_failures = max(0, getattr(self, "_consecutive_lavalink_failures", 1) - 1)
                            async with self.lock:
                                self.queue.insert(0, retry_item)
                            continue
                    elif not getattr(self, "_track_ended_with_error", False) and (
                        getattr(playable, "source", "") == "http" or getattr(self, "_current_used_bridge", False)
                    ):
                        curr_snap = self.current or {}
                        exp_dur = _sanitize_duration_sec(curr_snap.get("duration"))
                        last_pos_ms = getattr(self.voice_client, "_last_position", None)
                        bridge_off = float(getattr(self, "_bridge_time_offset", 0.0) or 0.0)
                        last_pos_sec = int(int(last_pos_ms) // 1000) if last_pos_ms is not None else 0
                        flt = getattr(self, "current_filter", "off")
                        ts_speed = 1.18 if flt == "nightcore" else (0.85 if flt == "vaporwave" else 1.0)
                        seg_wall = max(
                            0.0,
                            (self.pause_time if self.pause_time > 0.0 else time.time()) - (self.track_start_time + start_off),
                        )
                        wall_elapsed = int(start_off + seg_wall * ts_speed)
                        best_elapsed = max(int(last_pos_sec + bridge_off), wall_elapsed) if last_pos_sec > 0 else wall_elapsed
                        if (
                            not self.is_manual_interruption
                            and not self.is_restarting_stream
                            and not curr_snap.get("is_live", False)
                            and exp_dur > 20
                            and 3 <= best_elapsed < (exp_dur - 8)
                            and next_item.get("_http_retry_count", 0) < 2
                        ):
                            fb_url = curr_snap.get("webpage_url") or next_item.get("webpage_url") or next_item.get("search_query") or ""
                            if fb_url:
                                retry_num = next_item.get("_http_retry_count", 0) + 1
                                retry_item = dict(next_item)
                                if self.current:
                                    retry_item["id"] = self.current.get("id") or retry_item.get("id")
                                    retry_item["title"] = self.current.get("title") or retry_item.get("title")
                                    retry_item["uploader"] = self.current.get("uploader") or retry_item.get("uploader")
                                    retry_item["duration"] = self.current.get("duration") or retry_item.get("duration")
                                    retry_item["thumbnail"] = self.current.get("thumbnail") or retry_item.get("thumbnail")
                                    retry_item["webpage_url"] = fb_url
                                if "youtube.com" in fb_url or "youtu.be" in fb_url:
                                    retry_item["search_query"] = fb_url
                                    retry_item["_lavalink_http_fallback"] = True
                                retry_item["_force_refresh_http"] = True
                                retry_item["_prefer_bridge"] = True
                                retry_item["_http_retry_count"] = retry_num
                                retry_item["_is_resumed_segment"] = True
                                retry_item["start_offset"] = best_elapsed
                                async with self.lock:
                                    self.queue.insert(0, retry_item)
                                await asyncio.sleep(0.5)
                                continue
                    elif not getattr(self, "_track_ended_with_error", False) and getattr(playable, "source", "") == "youtube":
                        self.bot._lavalink_yt_direct_fail_count = 0
                    continue

                track_stream = await self.resolver.get_live_stream(
                    next_item["search_query"],
                    expected_duration=int(next_item.get("expected_duration") or 0)
                )
                if track_stream and track_stream.get("stream_url", "").startswith("https://b23.tv"):
                    track_stream = None

                if not track_stream or not track_stream.get("stream_url"):
                    is_third_party = any(
                        domain in next_item.get("search_query", "") or domain in next_item.get("webpage_url", "")
                        for domain in ("bilibili.com", "b23.tv", "streetvoice.com", "kkbox.com", "spotify.com", "apple.com", "spotify.link")
                    )
                    if not is_third_party:
                        track_stream = await self.resolver.get_live_stream(
                            next_item.get("title", next_item["search_query"]),
                            expected_duration=int(next_item.get("expected_duration") or 0)
                        )
                    if not track_stream or not track_stream.get("stream_url"):
                        track_title = next_item.get("title") or next_item.get("search_query", "")
                        track_stream = await self.resolver.get_fallback_stream(track_title)

                    if not track_stream or not track_stream.get("stream_url"):
                        self.current = None
                        self.current_meta = None
                        if next_item.get("id"):
                            self._append_history({"id": next_item["id"]})
                        await asyncio.sleep(1.0)
                        continue

                self.current = track_stream
                self.current_meta = next_item
                self.last_played_meta = next_item

                if next_item.get("title") and (track_stream.get("title") in ["Unknown", "StreetVoice Song", "StreetVoice Track"] or re.match(r"^\d+-\d+-\d+$", str(track_stream.get("title", "")))):
                    self.current["title"] = next_item["title"]

                if next_item.get("uploader") and next_item["uploader"] != "Unknown":
                    self.current["uploader"] = next_item["uploader"]

                if next_item.get("duration", 0) > 0 and self.current.get("duration", 0) == 0:
                    self.current["duration"] = next_item["duration"]

                if next_item.get("thumbnail") and not self.current.get("thumbnail"):
                    self.current["thumbnail"] = next_item["thumbnail"]

                if next_item.get("webpage_url") and not self.current.get("webpage_url", "").startswith("http"):
                    self.current["webpage_url"] = next_item["webpage_url"]

                base_opts = "-loglevel fatal -nostats -vn -nostdin -sn -dn -threads 1"
                eq_filter = EQ_PRESETS.get(self.current_eq, "")
                if eq_filter:
                    base_opts += f' -af "{eq_filter}"'

                self.is_manual_interruption = False
                play_target = self.current["stream_url"]
                if not play_target or not isinstance(play_target, str) or not play_target.strip():
                    self.current = None
                    self.current_meta = None
                    continue

                before_opts = self.current.get("before_options", DEFAULT_BEFORE_OPTS)
                start_off = float(self.current.get("start_offset") or next_item.get("start_offset") or 0.0)

                if not self.current.get("is_live", False) and hasattr(self.resolver, "get_cached_track_path"):
                    track_uid = self.current.get("id") or next_item.get("id") or str(abs(hash(self.current["stream_url"])))
                    cached_file = self.resolver.get_cached_track_path(track_uid)
                    if cached_file:
                        play_target = cached_file
                        before_opts = "-loglevel fatal -nostats"

                if start_off > 0.0 and "-ss" not in before_opts:
                    before_opts = f"{before_opts} -ss {start_off}"

                if self.voice_client and self.vc_is_connected():
                    try:
                        raw_source = SafeFFmpegPCMAudio(
                            play_target,
                            before_options=before_opts,
                            options=base_opts
                        )
                        audio_source = discord.PCMVolumeTransformer(raw_source, volume=self.volume)
                    except Exception as ex:
                        logging.getLogger("discord.player").error("SafeFFmpegPCMAudio initialization failed: %s", ex, exc_info=True)
                        self.current = None
                        self.current_meta = None
                        continue

                    self.track_start_time = time.time() - start_off
                    self.pause_time = 0.0
                    self._current_used_bridge = False
                    self.stream_token += 1
                    curr_token = self.stream_token
                    try:
                        self.voice_client.play(audio_source, after=self._make_after_callback(curr_token))
                    except Exception as ex:
                        logging.getLogger("discord.player").error("voice_client.play failed: %s", ex, exc_info=True)
                        if audio_source:
                            try:
                                audio_source.cleanup()
                            except Exception:
                                pass
                        self.current = None
                        self.current_meta = None
                        continue
                    self._record_play_stat(next_item)
                    await self.post_new_panel()
                    status_text = self._format_voice_status("🎵", self.current.get("title"))
                    if status_text:
                        asyncio.create_task(self.update_voice_channel_status(status_text))
                    self.start_ticker()
                    if self.queue:
                        asyncio.create_task(self._preload_upcoming_track(self.queue[0]))
                    await self.play_next_event.wait()
                    curr = self.current
                    if not curr:
                        continue
                    elapsed = self.get_elapsed_seconds()
                    exp_dur = curr.get("duration", 0)
                    if (
                        not self.is_manual_interruption
                        and not self.is_restarting_stream
                        and not curr.get("is_live", False)
                        and exp_dur > 20
                        and elapsed >= 3.0
                        and elapsed < (exp_dur - 8)
                        and next_item.get("_resume_retries", 0) < 2
                    ):
                        next_item["_resume_retries"] = next_item.get("_resume_retries", 0) + 1
                        next_item["_is_resumed_segment"] = True
                        next_item["start_offset"] = max(0, int(elapsed))
                        if hasattr(self.resolver, "invalidate_stream_cache"):
                            await self.resolver.invalidate_stream_cache(next_item["search_query"])
                        async with self.lock:
                            self.queue.insert(0, next_item)
                        await asyncio.sleep(1.0)
                        continue

                    if elapsed < 3.0 and not self.is_restarting_stream and not self.is_manual_interruption:
                        if next_item.get("id"):
                            self._append_history({
                                "id": next_item["id"],
                                "title": next_item.get("title", "Unknown"),
                                "uploader": next_item.get("uploader", "Unknown"),
                                "webpage_url": next_item.get("webpage_url", ""),
                                "search_query": next_item.get("search_query", "")
                            })
                        if hasattr(self.resolver, "invalidate_stream_cache"):
                            await self.resolver.invalidate_stream_cache(next_item["search_query"])
                else:
                    if not self.voice_client:
                        self.current = None
                        self.current_meta = None
                        self.destroy()
                        if self.bot.players.get(self.guild_id) is self:
                            self.bot.players.pop(self.guild_id, None)
                        break
                    async with self.lock:
                        self.queue.insert(0, next_item)
                    await asyncio.sleep(1.0)

            except Exception:
                logging.getLogger("discord.player").exception("Audio playback error in guild %s", self.guild_id)
                await asyncio.sleep(2)

    async def _preload_upcoming_track(self, next_track: Dict[str, Any]):
        try:
            if not next_track or self.is_lavalink_vc():
                return
            sq = next_track.get("search_query", "")
            if not sq:
                return
            exp_dur = int(next_track.get("expected_duration") or 0)
            stream_info = await self.resolver.get_live_stream(sq, expected_duration=exp_dur)
            if stream_info and stream_info.get("stream_url") and hasattr(self.resolver, "preload_track_audio"):
                t_id = stream_info.get("id") or next_track.get("id") or str(abs(hash(stream_info["stream_url"])))
                await self.resolver.preload_track_audio(
                    stream_info["stream_url"],
                    stream_info.get("http_headers", {}),
                    t_id
                )
        except Exception:
            pass

    def _build_embed(self) -> discord.Embed:
        loc = self.locale
        i18n = self.bot.i18n
        curr = self.current or {}
        target_url = curr.get("webpage_url", "")
        if not target_url or not target_url.startswith("http"):
            target_url = "https://discord.com"

        is_paused = self.vc_is_paused() if hasattr(self, "vc_is_paused") else False
        embed = discord.Embed(
            title=i18n.get("PANEL_TITLE_PAUSED" if is_paused else "PANEL_TITLE", loc),
            description=f"**[{curr.get('title', 'Unknown')}]({target_url})**",
            color=0xf39c12 if is_paused else 0x3498db,
        )

        thumb = curr.get("thumbnail")
        if thumb and thumb.startswith("http"):
            embed.set_thumbnail(url=thumb)

        if curr.get("is_live"):
            dur_str = i18n.get("PANEL_LIVE", loc)
        else:
            dur_sec = _sanitize_duration_sec(curr.get("duration"))
            if dur_sec >= 3600:
                dur_str = f"{dur_sec // 3600}:{(dur_sec % 3600) // 60:02d}:{dur_sec % 60:02d}"
            elif dur_sec > 0:
                dur_str = f"{dur_sec // 60:02d}:{dur_sec % 60:02d}"
            else:
                dur_str = "--:--"

        loop_labels = {"off": i18n.get("MODE_OFF", loc), "single": i18n.get("MODE_SINGLE", loc), "queue": i18n.get("MODE_QUEUE", loc)}
        eq_map = EQ_LABELS.get(loc, EQ_LABELS["zh_TW"])
        eq_label = eq_map.get(self.current_eq, eq_map["flat"])
        flt_name = getattr(self, "current_filter", "off")
        if flt_name and flt_name != "off":
            flt_map = FILTER_LABELS.get(loc, FILTER_LABELS["zh_TW"])
            flt_label = flt_map.get(flt_name, flt_name)
            eq_display = f"{eq_label} • {flt_label}" if self.current_eq != "flat" else flt_label
        else:
            eq_display = eq_label

        embed.add_field(name=i18n.get("PANEL_UPLOADER", loc), value=curr.get("uploader", "Unknown"), inline=True)
        embed.add_field(name=i18n.get("PANEL_DURATION", loc), value=dur_str, inline=True)
        embed.add_field(name=i18n.get("PANEL_QUEUE", loc), value=f"{len(self.queue)}", inline=True)
        embed.add_field(name=i18n.get("PANEL_LOOP", loc), value=loop_labels.get(self.loop_mode, "Off"), inline=True)
        embed.add_field(name=i18n.get("PANEL_VOLUME", loc), value=f"{int(self.volume * 100)}%", inline=True)
        embed.add_field(name=i18n.get("PANEL_EQ", loc), value=eq_display, inline=True)

        footer_parts = []
        if self.current_meta and "requester_name" in self.current_meta:
            footer_parts.append(i18n.get("PANEL_REQUESTER", loc, user=self.current_meta.get("requester_name", "Unknown")))
        autoplay_val = i18n.get("STATUS_ON", loc) if self.autoplay else i18n.get("MODE_OFF", loc)
        footer_parts.append(f"{i18n.get('PANEL_AUTOPLAY', loc)}: {autoplay_val}")
        leave_val = i18n.get("STATUS_ON", loc) if self.auto_disconnect else i18n.get("MODE_OFF", loc)
        footer_parts.append(f"{i18n.get('PANEL_AUTODISCONNECT', loc)}: {leave_val}")
        embed.set_footer(text=" • ".join(footer_parts))
        return embed

    async def clear_panel_buttons(self):
        async with self._panel_lock:
            msg = self.panel_message
            view = self.panel_view
            self.panel_message = None
            self.panel_view = None
            if msg is not None:
                try:
                    await msg.edit(view=None)
                except Exception:
                    pass
            if view and not view.is_finished():
                try:
                    view.stop()
                except Exception:
                    pass

    async def post_new_panel(self):
        async with self._panel_lock:
            if not self.current_text_channel or not self.current:
                return

            old_msg = self.panel_message
            old_view = self.panel_view
            self.panel_message = None
            self.panel_view = None

            if old_msg:
                try:
                    await old_msg.edit(view=None)
                except Exception:
                    pass

            embed = self._build_embed()
            view = PlayerControls(self)
            try:
                sent_msg = await self.current_text_channel.send(embed=embed, view=view)
                self.panel_message = sent_msg
                self.panel_view = view
            except Exception as e:
                view.stop()
                print(f"Error sending control panel: {e}")
            finally:
                if old_view and not old_view.is_finished():
                    try:
                        old_view.stop()
                    except Exception:
                        pass

    async def update_panel_inplace(self, force: bool = False):
        async with self._panel_lock:
            if not self.panel_message or not self.current:
                return
            now = time.time()
            elapsed_since = now - self.last_panel_update
            if not force and elapsed_since < 4.0:
                return
            if force and elapsed_since < 0.75:
                await asyncio.sleep(0.75 - elapsed_since)
                if not self.panel_message or not self.current:
                    return
            embed = self._build_embed()
            old_view = self.panel_view
            new_view = PlayerControls(self)
            try:
                await self.panel_message.edit(embed=embed, view=new_view)
                self.last_panel_update = time.time()
                self.panel_view = new_view
                if old_view and not old_view.is_finished():
                    try:
                        old_view.stop()
                    except Exception:
                        pass
            except discord.NotFound:
                new_view.stop()
                self.panel_message = None
                self.panel_view = None
                if old_view and not old_view.is_finished():
                    try:
                        old_view.stop()
                    except Exception:
                        pass
            except discord.HTTPException as e:
                new_view.stop()
                if getattr(e, "status", None) == 404:
                    self.panel_message = None
                    self.panel_view = None
                    if old_view and not old_view.is_finished():
                        try:
                            old_view.stop()
                        except Exception:
                            pass
            except Exception:
                new_view.stop()