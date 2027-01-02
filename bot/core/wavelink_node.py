import asyncio
import json
import logging
import os
import time
from typing import Any, Callable, Dict, List, Optional

from discord.ext import commands
import wavelink

logger = logging.getLogger("baoge.wavelink")


def _patch_wavelink_ws_closed_payload() -> None:
    if wavelink is None:
        return
    try:
        from wavelink import enums as _wl_enums, payloads as _wl_payloads
    except Exception:
        return
    cls = getattr(_wl_payloads, "WebsocketClosedEventPayload", None)
    if cls is None or getattr(cls, "_baoge_safe_code_patched", False):
        return
    _orig_init = cls.__init__

    def _safe_init(self, player, code: int, reason: str, by_remote: bool) -> None:
        try:
            _orig_init(self, player, code, reason, by_remote)
            self.raw_code = code
        except ValueError:
            self.player = player
            try:
                self.code = _wl_enums.DiscordVoiceCloseType.DISCONNECTED
            except Exception:
                self.code = code
            self.raw_code = code
            self.reason = reason
            self.by_remote = by_remote
            logger.warning(
                "Mapped unknown Discord voice close code %s to DISCONNECTED (reason=%s)",
                code,
                reason,
            )

    cls.__init__ = _safe_init
    cls._baoge_safe_code_patched = True


_patch_wavelink_ws_closed_payload()

if wavelink is not None:
    class SafeWavelinkPlayer(wavelink.Player):
        @classmethod
        def create_resumed(
            cls,
            client: Any,
            channel: Any,
            node: wavelink.Node,
            payload: Any,
        ) -> "SafeWavelinkPlayer":
            player = cls(client, channel, nodes=[node])
            guild = getattr(channel, "guild", None)
            player._guild = guild
            player._connected = True
            player._connection_event.set()
            player._current = getattr(payload, "track", None)
            player._original = getattr(payload, "track", None)
            player._paused = bool(getattr(payload, "paused", False))
            player._volume = int(getattr(payload, "volume", 100) or 100)

            state = getattr(payload, "state", None)
            player._last_position = int(getattr(state, "position", 0) or 0)
            player._last_update = time.monotonic_ns()
            player._ping = int(getattr(state, "ping", -1) if state is not None else -1)
            if getattr(payload, "filters", None) is not None:
                player._filters = payload.filters

            vs = getattr(payload, "voice_state", None)
            ch_id = str(getattr(vs, "channel_id", None) or getattr(channel, "id", "") or "")
            voice_dict: Dict[str, Any] = {}
            if vs is not None:
                if getattr(vs, "session_id", None):
                    voice_dict["session_id"] = vs.session_id
                if getattr(vs, "token", None):
                    voice_dict["token"] = vs.token
                if getattr(vs, "endpoint", None):
                    voice_dict["endpoint"] = vs.endpoint
            new_vs: Dict[str, Any] = {"voice": voice_dict}
            if ch_id:
                new_vs["channel_id"] = ch_id
            player._voice_state = new_vs

            guild_id = getattr(guild, "id", None)
            if guild_id is not None:
                node._players[guild_id] = player
                conn = getattr(client, "_connection", None)
                if conn is not None and hasattr(conn, "_add_voice_client"):
                    conn._add_voice_client(guild_id, player)
            return player

        @classmethod
        async def create_migrated(
            cls,
            client: Any,
            channel: Any,
            node: wavelink.Node,
            old_vc: Any,
        ) -> "SafeWavelinkPlayer":
            old_vs = dict(getattr(old_vc, "_voice_state", None) or {})
            old_voice = dict(old_vs.get("voice") or {})
            if not (old_voice.get("session_id") and old_voice.get("token") and old_voice.get("endpoint")):
                raise RuntimeError("Incomplete _voice_state on old player")

            guild = getattr(channel, "guild", None)
            guild_id = getattr(guild, "id", None)
            if guild_id is None:
                raise RuntimeError("Missing guild on channel")

            old_filters = getattr(old_vc, "filters", None) or getattr(old_vc, "_filters", None)
            old_vol = int(getattr(old_vc, "_volume", getattr(old_vc, "volume", 100)) or 100)
            ch_id = str(old_vs.get("channel_id") or getattr(channel, "id", "") or "")

            try:
                if hasattr(old_vc, "cleanup"):
                    old_vc.cleanup()
            except Exception:
                pass

            player = cls(client, channel, nodes=[node])
            player._guild = guild
            player._voice_state = {"voice": old_voice}
            if ch_id:
                player._voice_state["channel_id"] = ch_id
            if old_filters is not None:
                player._filters = old_filters
            player._volume = old_vol

            node._players[guild_id] = player
            conn = getattr(client, "_connection", None)
            if conn is not None and hasattr(conn, "_add_voice_client"):
                conn._add_voice_client(guild_id, player)

            try:
                await asyncio.wait_for(player._dispatch_voice_update(), timeout=8.0)
                if node._players.get(guild_id) is not player or not (getattr(player, "_voice_state", None) or {}).get("voice"):
                    raise RuntimeError("Voice update rejected by standby node")
            except Exception:
                if node._players.get(guild_id) is player:
                    node._players.pop(guild_id, None)
                if conn is not None and hasattr(conn, "_remove_voice_client"):
                    try:
                        conn._remove_voice_client(guild_id)
                    except Exception:
                        pass
                raise

            player._connected = True
            player._connection_event.set()
            return player

        async def on_voice_state_update(self, data, /) -> None:
            prev_ch = (getattr(self, "_voice_state", None) or {}).get("channel_id")
            await super().on_voice_state_update(data)
            new_ch = data.get("channel_id")
            if new_ch:
                voice = self._voice_state.get("voice") or {}
                moved = str(new_ch) != str(prev_ch or "")
                if (
                    voice.get("session_id")
                    and voice.get("token")
                    and voice.get("endpoint")
                    and (not self._connection_event.is_set() or moved)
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
        self.enabled: bool = False
        self.node_uri: str = "http://lavalink:2333"
        self.node_password: str = "youshallnotpass"
        self.node: Optional[wavelink.Node] = None
        self.nodes: Dict[str, wavelink.Node] = {}
        self.node_passwords: Dict[str, str] = {}
        self.node_configs: List[Dict[str, Any]] = []
        self.resumed_nodes: set[str] = set()
        self._reconnect_task: Optional[asyncio.Task] = None
        self._connect_lock: asyncio.Lock = asyncio.Lock()
        self._refresh_config()

    def mark_node_ready(self, node_id: str, resumed: bool) -> None:
        if not node_id:
            return
        if resumed:
            self.resumed_nodes.add(node_id)
        else:
            self.resumed_nodes.discard(node_id)
        node = self.nodes.get(node_id)
        cfg = next((c for c in self.node_configs if c["id"] == node_id), None)
        if cfg is not None and node is not None:
            self._attach_ws_watchdog(cfg, node)

    @staticmethod
    def is_ws_alive(node: Optional[wavelink.Node]) -> bool:
        if node is None:
            return False
        ws = getattr(node, "_websocket", None)
        if ws is None:
            return False
        sock = getattr(ws, "socket", None)
        if sock is None or getattr(sock, "closed", True):
            return False
        ka = getattr(ws, "keep_alive_task", None)
        return ka is not None and not ka.done()

    def _attach_ws_watchdog(self, cfg: Dict[str, Any], node: Optional[wavelink.Node]) -> None:
        if node is None:
            return
        ws = getattr(node, "_websocket", None)
        ka = getattr(ws, "keep_alive_task", None) if ws is not None else None
        if ka is None or getattr(ka, "_baoge_watched", False):
            return
        ka._baoge_watched = True

        def _on_ka_done(task: asyncio.Task) -> None:
            if task.cancelled() or self.bot.is_closed() or getattr(self.bot, "_hot_restart_requested", False):
                return
            try:
                exc = task.exception()
            except BaseException:
                exc = None
            if exc is not None:
                logger.error("Lavalink WebSocket keep_alive crashed on [%s]: %s", cfg["id"], exc, exc_info=exc)
            else:
                logger.warning("Lavalink WebSocket keep_alive exited unexpectedly on [%s]", cfg["id"])
            try:
                asyncio.create_task(self._recover_dead_ws(cfg, node))
            except Exception:
                pass

        ka.add_done_callback(_on_ka_done)

    async def _recover_dead_ws(self, cfg: Dict[str, Any], node: wavelink.Node) -> None:
        if wavelink is None or self.bot.is_closed() or getattr(self.bot, "_hot_restart_requested", False):
            return
        nid = cfg["id"]
        saved_sid = getattr(node, "session_id", None)
        need_full_reconnect = False
        async with self._connect_lock:
            if self.nodes.get(nid) is not node:
                return
            if self.is_ws_alive(node):
                self._attach_ws_watchdog(cfg, node)
                return
            ws = getattr(node, "_websocket", None)
            if ws is not None:
                sock = getattr(ws, "socket", None)
                if sock is not None and not getattr(sock, "closed", True):
                    try:
                        await sock.close()
                    except Exception:
                        pass
                try:
                    await asyncio.wait_for(ws.connect(), timeout=10.0)
                    self._attach_ws_watchdog(cfg, node)
                    if self.is_ws_alive(node):
                        logger.info("Recovered dead Lavalink WebSocket on [%s] via ws.connect()", nid)
                        return
                except Exception as e:
                    logger.warning("Lavalink ws.connect() recovery failed on [%s]: %s; reconnecting node", nid, e)
            await self._close_single_node(node)
            if self.nodes.get(nid) is node:
                self.nodes.pop(nid, None)
            need_full_reconnect = True

        if need_full_reconnect:
            await self._connect_single_node(cfg, saved_session_id=saved_sid)
            self._sync_primary_pointer()

    async def ensure_ws_alive(self, node: Optional[wavelink.Node]) -> None:
        if node is None or wavelink is None or self.is_ws_alive(node):
            return
        nid = getattr(node, "identifier", None)
        cfg = next((c for c in self.node_configs if c["id"] == nid), None)
        if cfg is None:
            for c_id, n in list(self.nodes.items()):
                if n is node:
                    cfg = next((c for c in self.node_configs if c["id"] == c_id), None)
                    break
        if cfg is None:
            uri = self._normalize_uri(getattr(node, "uri", self.node_uri))
            pw = str(getattr(node, "password", self.node_password))
            cfg = {"id": str(nid or "primary"), "uri": uri, "password": pw, "uris": self._expand_candidate_uris(uri)}
        await self._recover_dead_ws(cfg, node)

    @staticmethod
    def _normalize_uri(uri: str) -> str:
        return str(uri or "").strip().rstrip("/")

    def _expand_candidate_uris(self, uri: str) -> List[str]:
        norm = self._normalize_uri(uri)
        uris = [norm] if norm else []
        if norm and not os.path.exists("/.dockerenv") and "://lavalink:" in norm:
            uris.append(norm.replace("://lavalink:", "://127.0.0.1:", 1))
        return uris

    def _parse_node_configs(self, default_uri: str, default_pw: str) -> List[Dict[str, Any]]:
        raw_nodes = os.getenv("LAVALINK_NODES", "").strip()
        parsed: List[Dict[str, Any]] = []

        if raw_nodes:
            if raw_nodes.startswith("["):
                try:
                    items = json.loads(raw_nodes)
                    if isinstance(items, list):
                        for idx, item in enumerate(items):
                            if not isinstance(item, dict):
                                continue
                            uri = self._normalize_uri(item.get("uri", ""))
                            if not uri:
                                continue
                            nid = str(item.get("id") or ("primary" if idx == 0 else f"node{idx + 1}")).strip()
                            pw = str(item.get("password") if item.get("password") is not None else default_pw)
                            parsed.append({"id": nid, "uri": uri, "password": pw, "uris": self._expand_candidate_uris(uri)})
                except Exception as e:
                    logger.warning("Failed to parse LAVALINK_NODES JSON (%s); falling back to LAVALINK_URI", e)
            else:
                for idx, chunk in enumerate(raw_nodes.split(",")):
                    entry = chunk.strip()
                    if not entry:
                        continue
                    parts = [p.strip() for p in entry.split("|")]
                    if len(parts) >= 3:
                        nid, uri, pw = parts[0], parts[1], parts[2]
                    elif len(parts) == 2:
                        nid, uri, pw = parts[0], parts[1], default_pw
                    else:
                        nid = "primary" if idx == 0 else f"node{idx + 1}"
                        uri, pw = parts[0], default_pw
                    uri = self._normalize_uri(uri)
                    if not uri:
                        continue
                    if not nid:
                        nid = "primary" if idx == 0 else f"node{idx + 1}"
                    parsed.append({"id": nid, "uri": uri, "password": pw, "uris": self._expand_candidate_uris(uri)})

        if not parsed:
            norm_uri = self._normalize_uri(default_uri) or "http://lavalink:2333"
            parsed = [{"id": "primary", "uri": norm_uri, "password": default_pw, "uris": self._expand_candidate_uris(norm_uri)}]

        seen_ids = set()
        for idx, cfg in enumerate(parsed):
            base_id = cfg["id"]
            nid = base_id
            suffix = 2
            while nid in seen_ids:
                nid = f"{base_id}_{suffix}"
                suffix += 1
            seen_ids.add(nid)
            cfg["id"] = nid
            cfg["priority"] = idx
        return parsed

    def _refresh_config(self) -> None:
        self.enabled = os.getenv("LAVALINK_ENABLED", "false").lower() in ("true", "1", "yes")
        default_uri = os.getenv("LAVALINK_URI", "http://lavalink:2333")
        default_pw = os.getenv("LAVALINK_PASSWORD", "youshallnotpass")
        self.node_configs = self._parse_node_configs(default_uri, default_pw)
        if self.node_configs:
            self.node_uri = self.node_configs[0]["uri"]
            self.node_password = self.node_configs[0]["password"]
        else:
            self.node_uri = self._normalize_uri(default_uri)
            self.node_password = default_pw

    def _sync_primary_pointer(self) -> None:
        best = self.get_best_node()
        self.node = best
        if best is not None:
            self.node_uri = self._normalize_uri(getattr(best, "uri", self.node_uri))
            self.node_password = str(getattr(best, "password", self.node_password))
        elif self.node_configs:
            self.node_uri = self.node_configs[0]["uri"]
            self.node_password = self.node_configs[0]["password"]

    def get_connected_nodes(self) -> List[wavelink.Node]:
        if wavelink is None:
            return []
        ordered: List[wavelink.Node] = []
        seen_ids = set()
        for cfg in self.node_configs:
            n = self.nodes.get(cfg["id"])
            if n is not None and getattr(n, "status", None) is wavelink.NodeStatus.CONNECTED:
                ordered.append(n)
                seen_ids.add(cfg["id"])
        for nid, n in list(self.nodes.items()):
            if nid not in seen_ids and n is not None and getattr(n, "status", None) is wavelink.NodeStatus.CONNECTED:
                ordered.append(n)
        return ordered

    def get_best_node(self) -> Optional[wavelink.Node]:
        connected = self.get_connected_nodes()
        return connected[0] if connected else None

    def make_player_cls(self, preferred_node: Optional[wavelink.Node] = None) -> Callable[..., Any]:
        target = (
            preferred_node
            if preferred_node is not None and getattr(preferred_node, "status", None) is wavelink.NodeStatus.CONNECTED
            else self.get_best_node()
        )
        if SafeWavelinkPlayer is not None and target is not None:
            return lambda client, channel: SafeWavelinkPlayer(client, channel, nodes=[target])
        return SafeWavelinkPlayer or wavelink.Player

    def get_active_sessions(self) -> Dict[str, Dict[str, str]]:
        sessions: Dict[str, Dict[str, str]] = {}
        for cfg in self.node_configs:
            nid = cfg["id"]
            n = self.nodes.get(nid)
            if n is not None and getattr(n, "status", None) is wavelink.NodeStatus.CONNECTED:
                sid = getattr(n, "session_id", None)
                if sid:
                    sessions[nid] = {
                        "uri": self._normalize_uri(getattr(n, "uri", cfg["uri"])),
                        "session_id": str(sid),
                    }
        return sessions

    async def _close_single_node(self, node: Optional[wavelink.Node]) -> None:
        if node is None:
            return
        try:
            await node.close(eject=True)
        except Exception:
            pass
        ws = getattr(node, "_websocket", None)
        for sess in (getattr(node, "_session", None), getattr(ws, "_session", None)):
            if sess is not None and not getattr(sess, "closed", True):
                try:
                    await sess.close()
                except Exception:
                    pass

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
            await self._close_single_node(n)
        try:
            await wavelink.Pool.close()
        except Exception:
            pass

    async def _try_connect_uri(
        self,
        uri: str,
        *,
        identifier: str = "primary",
        password: Optional[str] = None,
        saved_session_id: Optional[str] = None,
    ) -> wavelink.Node:
        pw = self.node_password if password is None else password
        node = wavelink.Node(
            identifier=identifier,
            uri=uri,
            password=pw,
            retries=0,
            resume_timeout=60,
            inactive_player_timeout=None,
        )
        if saved_session_id:
            node._session_id = str(saved_session_id)
        try:
            await asyncio.wait_for(
                wavelink.Pool.connect(nodes=[node], client=self.bot, cache_capacity=None),
                timeout=6.0,
            )
            for _ in range(20):
                status = getattr(node, "status", None)
                if status is wavelink.NodeStatus.CONNECTED:
                    return node
                if getattr(node, "_websocket", None) is None and status is wavelink.NodeStatus.DISCONNECTED:
                    break
                await asyncio.sleep(0.1)
            raise ConnectionError(f"Lavalink node {uri} did not reach CONNECTED status (status={getattr(node, 'status', None)})")
        except BaseException:
            await self._close_single_node(node)
            raise

    @staticmethod
    def _match_saved_session(cfg: Dict[str, Any], saved_sessions: Optional[Dict[str, Any]]) -> Optional[str]:
        if not isinstance(saved_sessions, dict) or not saved_sessions:
            return None
        nid = cfg["id"]
        entry = saved_sessions.get(nid)
        if isinstance(entry, dict) and entry.get("session_id"):
            return str(entry["session_id"])
        cfg_uris = set(cfg.get("uris") or [cfg["uri"]])
        for val in saved_sessions.values():
            if not isinstance(val, dict):
                continue
            saved_uri = str(val.get("uri", "")).strip().rstrip("/")
            if saved_uri and saved_uri in cfg_uris and val.get("session_id"):
                return str(val["session_id"])
        return None

    async def _connect_single_node(
        self,
        cfg: Dict[str, Any],
        saved_session_id: Optional[str] = None,
    ) -> Optional[wavelink.Node]:
        async with self._connect_lock:
            nid = cfg["id"]
            existing = self.nodes.get(nid)
            existing_status = getattr(existing, "status", None) if existing is not None else None
            if existing is not None and existing_status is wavelink.NodeStatus.CONNECTED and self.is_ws_alive(existing):
                self._attach_ws_watchdog(cfg, existing)
                return existing
            if existing is not None and existing_status is wavelink.NodeStatus.CONNECTING:
                return None

            pool_nodes = getattr(wavelink.Pool, "nodes", {})
            if nid in pool_nodes:
                pool_node = pool_nodes[nid]
                pool_status = getattr(pool_node, "status", None)
                if pool_status is wavelink.NodeStatus.CONNECTED and self.is_ws_alive(pool_node):
                    self.nodes[nid] = pool_node
                    self.node_passwords[nid] = cfg["password"]
                    self._attach_ws_watchdog(cfg, pool_node)
                    return pool_node
                if pool_status is wavelink.NodeStatus.CONNECTING:
                    return None
                await self._close_single_node(pool_node)
            if existing is not None:
                await self._close_single_node(existing)
                self.nodes.pop(nid, None)

            session_attempts = [saved_session_id, None] if saved_session_id else [None]
            for idx, sid in enumerate(session_attempts):
                for uri in cfg.get("uris") or [cfg["uri"]]:
                    try:
                        node = await self._try_connect_uri(
                            uri,
                            identifier=nid,
                            password=cfg["password"],
                            saved_session_id=sid,
                        )
                        self.nodes[nid] = node
                        self.node_passwords[nid] = cfg["password"]
                        if sid and bool(getattr(node, "_session_id", None) == sid):
                            self.resumed_nodes.add(nid)
                        self._attach_ws_watchdog(cfg, node)
                        logger.info(
                            "Successfully connected to Lavalink node [%s]: %s (resumed_attempt=%s)",
                            nid,
                            uri,
                            bool(sid),
                        )
                        return node
                    except Exception as e:
                        if idx == 0 and sid:
                            logger.warning(
                                "Failed to resume Lavalink node [%s] (%s) with saved session; retrying fresh: %s",
                                nid,
                                uri,
                                e,
                            )
                        else:
                            logger.warning("Failed to connect to Lavalink node [%s] (%s): %s", nid, uri, e)
            return None

    async def connect_nodes(
        self,
        attempts: int = 3,
        retry_delay: float = 2.0,
        saved_sessions: Optional[Dict[str, Any]] = None,
    ) -> Optional[wavelink.Node]:
        self._refresh_config()
        if not self.enabled:
            return None

        self.resumed_nodes.clear()
        total_attempts = max(1, int(attempts))
        for attempt in range(total_attempts):
            all_connected = True
            for cfg in self.node_configs:
                nid = cfg["id"]
                cur = self.nodes.get(nid)
                if cur is not None and getattr(cur, "status", None) is wavelink.NodeStatus.CONNECTED:
                    continue
                sid = self._match_saved_session(cfg, saved_sessions)
                node = await self._connect_single_node(cfg, saved_session_id=sid)
                if node is None:
                    all_connected = False
            self._sync_primary_pointer()
            if all_connected:
                return self.node
            if attempt + 1 < total_attempts and retry_delay > 0:
                await asyncio.sleep(retry_delay)

        self._sync_primary_pointer()
        return self.node

    connect_node = connect_nodes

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
                    newly_connected = False
                    for cfg in self.node_configs:
                        nid = cfg["id"]
                        cur = self.nodes.get(nid)
                        cur_status = getattr(cur, "status", None) if cur is not None else None
                        if cur is None or cur_status not in (wavelink.NodeStatus.CONNECTED, wavelink.NodeStatus.CONNECTING):
                            node = await self._connect_single_node(cfg)
                            if node is not None:
                                newly_connected = True
                        elif cur_status is wavelink.NodeStatus.CONNECTED and not self.is_ws_alive(cur):
                            logger.warning("Lavalink node [%s] has dead WebSocket keep_alive; recovering", nid)
                            await self._recover_dead_ws(cfg, cur)
                    self._sync_primary_pointer()
                    if newly_connected and self.is_connected() and on_connected is not None:
                        try:
                            await on_connected()
                        except Exception:
                            pass
                except asyncio.CancelledError:
                    break
                except Exception:
                    pass

        self._reconnect_task = asyncio.create_task(_loop())

    async def detach_for_restart(self) -> None:
        task = getattr(self, "_reconnect_task", None)
        self._reconnect_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        seen = set()
        all_nodes = list(self.nodes.values()) + list(getattr(wavelink.Pool, "nodes", {}).values())
        for n in all_nodes:
            if n is None or id(n) in seen:
                continue
            seen.add(id(n))
            ws = getattr(n, "_websocket", None)
            if ws is not None:
                ka = getattr(ws, "keep_alive_task", None)
                if ka is not None and not ka.done():
                    ka.cancel()
                    try:
                        await ka
                    except (asyncio.CancelledError, Exception):
                        pass
                sock = getattr(ws, "socket", None)
                if sock is not None and not getattr(sock, "closed", True):
                    try:
                        await sock.close()
                    except Exception:
                        pass
            for sess in (getattr(n, "_session", None), getattr(ws, "_session", None)):
                if sess is not None and not getattr(sess, "closed", True):
                    try:
                        await sess.close()
                    except Exception:
                        pass
        self.nodes.clear()
        self.node = None

    async def close(self):
        task = getattr(self, "_reconnect_task", None)
        self._reconnect_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self._close_all_pool_nodes(extra_nodes=list(self.nodes.values()))
        self.nodes.clear()
        self.node = None

    def is_connected(self) -> bool:
        return self.get_best_node() is not None
