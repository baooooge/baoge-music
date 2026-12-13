import asyncio
import logging
from typing import Dict, Optional, Callable, Awaitable
import discord

logger = logging.getLogger("baoge.voice_reaper")

REAP_TIMEOUT_SECONDS = 60.0

class VoiceReaper:
    def __init__(self, is_247_predicate: Optional[Callable[[int], bool]] = None):
        self._timers: Dict[int, asyncio.Task] = {}
        self._is_247_predicate = is_247_predicate

    def is_channel_empty(self, voice_channel: discord.VoiceChannel) -> bool:
        voice_states = getattr(voice_channel, "voice_states", None)
        if isinstance(voice_states, dict) and voice_states:
            guild = getattr(voice_channel, "guild", None)
            bot_id = getattr(getattr(guild, "me", None), "id", None)
            for uid in voice_states:
                if bot_id is not None and uid == bot_id:
                    continue
                member = guild.get_member(uid) if guild is not None and hasattr(guild, "get_member") else None
                if member is None or not getattr(member, "bot", False):
                    return False
            return True
        human_members = [m for m in getattr(voice_channel, "members", ()) if not getattr(m, "bot", False)]
        return len(human_members) == 0

    def cancel_timer(self, guild_id: int):
        task = self._timers.pop(guild_id, None)
        if task and not task.done():
            task.cancel()

    def cancel_all(self):
        for gid in list(self._timers.keys()):
            self.cancel_timer(gid)

    def schedule_reap(
        self,
        guild: discord.Guild,
        disconnect_callback: Callable[[discord.Guild], Awaitable[None]]
    ):
        guild_id = guild.id
        if self._is_247_predicate and self._is_247_predicate(guild_id):
            return

        if guild_id in self._timers and not self._timers[guild_id].done():
            return

        async def _countdown():
            try:
                await asyncio.sleep(REAP_TIMEOUT_SECONDS)
                if self._is_247_predicate and self._is_247_predicate(guild_id):
                    return
                vc = getattr(guild, "voice_client", None)
                if not vc or not getattr(vc, "channel", None) or not self.is_channel_empty(vc.channel):
                    return
                await disconnect_callback(guild)
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("VoiceReaper disconnect callback failed for guild %s: %s", guild_id, exc)
            finally:
                if self._timers.get(guild_id) is asyncio.current_task():
                    self._timers.pop(guild_id, None)

        self._timers[guild_id] = asyncio.create_task(_countdown())

    async def handle_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
        disconnect_callback: Callable[[discord.Guild], Awaitable[None]]
    ):
        guild = member.guild
        voice_client = guild.voice_client

        if not voice_client or not voice_client.channel:
            self.cancel_timer(guild.id)
            return

        bot_channel = voice_client.channel

        if before.channel == bot_channel or after.channel == bot_channel:
            if self.is_channel_empty(bot_channel):
                self.schedule_reap(guild, disconnect_callback)
            else:
                self.cancel_timer(guild.id)
