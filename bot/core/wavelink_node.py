import os
import asyncio
import logging
from typing import Optional, Dict, List, Any
from discord.ext import commands
import wavelink

logger = logging.getLogger("baoge.wavelink")

if wavelink is not None:
    class SafeWavelinkPlayer(wavelink.Player):
        async def on_voice_state_update(self, data, /) -> None:
            await super().on_voice_state_update(data)
            if data.get("channel_id"):
                voice = self._voice_state.get("voice") or {}
                if (
                    voice.get("session_id")
                    and voice.get("token")
                    and voice.get("endpoint")
                    and not self._connection_event.is_set()
                ):
                    await self._dispatch_voice_update()

        async def connect(
            self,
            *,
            timeout: float = 10.0,
            reconnect: bool,
            self_deaf: bool = False,
            self_mute: bool = False,
        ) -> None:
            try:
                await super().connect(
                    timeout=timeout,
                    reconnect=reconnect,
                    self_deaf=self_deaf,
                    self_mute=self_mute,
                )
            except wavelink.ChannelTimeoutException:
                try:
                    await self.disconnect()
                except Exception:
                    try:
                        self.cleanup()
                    except Exception:
                        pass
                raise
else:
    SafeWavelinkPlayer = None

LAVALINK_EQ_PRESETS: Dict[str, List[Dict[str, Any]]] = {
    "flat": [],
    "bass": [
        {"band": 0, "gain": 0.22},
        {"band": 1, "gain": 0.20},
        {"band": 2, "gain": 0.16},
        {"band": 3, "gain": 0.10},
    ],
    "vocal": [
        {"band": 0, "gain": -0.12},
        {"band": 1, "gain": -0.12},
        {"band": 2, "gain": -0.12},
        {"band": 7, "gain": 0.10},
        {"band": 8, "gain": 0.18},
        {"band": 9, "gain": 0.20},
        {"band": 10, "gain": 0.16},
        {"band": 11, "gain": 0.10},
        {"band": 13, "gain": -0.08},
        {"band": 14, "gain": -0.08},
    ],
    "treble": [
        {"band": 10, "gain": 0.08},
        {"band": 11, "gain": 0.14},
        {"band": 12, "gain": 0.20},
        {"band": 13, "gain": 0.24},
        {"band": 14, "gain": 0.24},
    ],
}


class WavelinkManager:
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.enabled = False
        self.node_uri = "http://lavalink:2333"
        self.node_password = "youshallnotpass"
        self.node: Optional[wavelink.Node] = None
        self._reconnect_task: Optional[asyncio.Task] = None
        self._refresh_config()

    def _refresh_config(self):
        self.enabled = os.getenv("LAVALINK_ENABLED", "false").lower() in ("true", "1", "yes")
        self.node_uri = os.getenv("LAVALINK_URI", "http://lavalink:2333")
        self.node_password = os.getenv("LAVALINK_PASSWORD", "youshallnotpass")

    async def _close_all_pool_nodes(self, extra_nodes=None):
        seen = set()
        nodes = list(getattr(wavelink.Pool, "nodes", {}).values())
        for ex in (extra_nodes or ()):
            if ex is not None:
                nodes.append(ex)
        for n in nodes:
            if id(n) in seen:
                continue
            seen.add(id(n))
            try:
                await n.close(eject=True)
            except Exception:
                pass
            ws = getattr(n, "_websocket", None)
            for sess in (getattr(n, "_session", None), getattr(ws, "_session", None)):
                if sess is not None and not getattr(sess, "closed", True):
                    try:
                        await sess.close()
                    except Exception:
                        pass
        try:
            await wavelink.Pool.close()
        except Exception:
            pass

    async def _try_connect_uri(self, uri: str) -> wavelink.Node:
        node = wavelink.Node(
            uri=uri,
            password=self.node_password,
            retries=0,
            resume_timeout=60,
            inactive_player_timeout=None,
        )
        try:
            await asyncio.wait_for(
                wavelink.Pool.connect(nodes=[node], client=self.bot, cache_capacity=100),
                timeout=6.0,
            )
            for _ in range(20):
                if getattr(node, "status", None) is wavelink.NodeStatus.CONNECTED:
                    return node
                await asyncio.sleep(0.1)
            raise ConnectionError(f"Lavalink node {uri} did not reach CONNECTED status (status={getattr(node, 'status', None)})")
        except BaseException:
            await self._close_all_pool_nodes(extra_nodes=[node])
            raise

    async def connect_node(self, attempts: int = 3, retry_delay: float = 2.0) -> Optional[wavelink.Node]:
        self._refresh_config()
        if not self.enabled:
            return None

        await self._close_all_pool_nodes()
        self.node = None

        uris = [self.node_uri]
        if not os.path.exists("/.dockerenv") and "://lavalink:" in self.node_uri:
            uris.append(self.node_uri.replace("://lavalink:", "://127.0.0.1:", 1))

        total_attempts = max(1, int(attempts))
        for attempt in range(total_attempts):
            for uri in uris:
                try:
                    node = await self._try_connect_uri(uri)
                    self.node = node
                    self.node_uri = uri
                    logger.info("Successfully connected to Lavalink node: %s", uri)
                    return node
                except Exception as e:
                    logger.warning("Failed to connect to Lavalink node (%s): %s", uri, e)
                    await self._close_all_pool_nodes()
                    self.node = None
            if attempt + 1 < total_attempts and retry_delay > 0:
                await asyncio.sleep(retry_delay)
        return None

    def start_reconnect_loop(self, on_connected=None, interval: float = 10.0):
        self._refresh_config()
        if not self.enabled:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return

        async def _loop():
            while not self.bot.is_closed():
                try:
                    await asyncio.sleep(interval)
                    if self.bot.is_closed() or not self.enabled:
                        break
                    if not self.is_connected():
                        node = await self.connect_node(attempts=1)
                        if node is not None and self.is_connected() and on_connected is not None:
                            try:
                                await on_connected()
                            except Exception:
                                pass
                except asyncio.CancelledError:
                    break
                except Exception:
                    pass

        self._reconnect_task = asyncio.create_task(_loop())

    async def close(self):
        task = getattr(self, "_reconnect_task", None)
        self._reconnect_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self._close_all_pool_nodes()
        self.node = None

    def is_connected(self) -> bool:
        return (
            self.node is not None
            and getattr(self.node, "status", None) is wavelink.NodeStatus.CONNECTED
        )
