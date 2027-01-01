import asyncio
import datetime
import logging
import os
import time
from typing import Any, Dict, Optional

import aiohttp

logger = logging.getLogger("baoge.pot")

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class PotTokenManager:
    """Manages periodic YouTube PoToken generation and hot-pushing to Lavalink."""

    def __init__(self, bot: Any, wavelink_manager: Any):
        self.bot = bot
        self.wavelink_manager = wavelink_manager
        self.enabled: bool = True
        self.provider_url: str = "http://127.0.0.1:4416"
        self.refresh_interval: int = 14400
        self._task: Optional[asyncio.Task] = None
        self._wake_event: asyncio.Event = asyncio.Event()
        self._refresh_lock: asyncio.Lock = asyncio.Lock()
        self._last_success_at: float = 0.0
        self._last_pushed_at: float = 0.0
        self._next_refresh_at: float = 0.0
        self._warned_unreachable: bool = False
        self._pushed_node_uris: set[str] = set()
        self.alert_callback = None
        self._consecutive_failures: int = 0
        self._refresh_config()

    def _refresh_config(self) -> None:
        self.yt_dlp_enabled = os.getenv("POT_ENABLED", "true").strip().lower() in ("true", "1", "yes")
        raw_push = os.getenv("POT_LAVALINK_PUSH_ENABLED", "").strip().lower()
        if raw_push:
            self.enabled = self.yt_dlp_enabled and (raw_push in ("true", "1", "yes"))
        else:
            inst_id = os.getenv("BOT_INSTANCE_ID", "main").strip().lower()
            is_main = inst_id in ("", "main", "default", "primary")
            self.enabled = self.yt_dlp_enabled and is_main
        url = os.getenv("POT_PROVIDER_URL", "http://127.0.0.1:4416").strip().rstrip("/")
        if not url:
            url = "http://127.0.0.1:4416"
        if not os.path.exists("/.dockerenv") and "://bgutil-provider:" in url:
            url = url.replace("://bgutil-provider:", "://127.0.0.1:", 1)
        self.provider_url = url

        raw_interval = os.getenv("POT_REFRESH_INTERVAL", "14400").strip()
        try:
            interval = int(float(raw_interval))
        except (TypeError, ValueError):
            interval = 14400
        self.refresh_interval = max(600, interval)

    @staticmethod
    def _parse_expires_at(raw_exp: Any) -> Optional[float]:
        if raw_exp is None or isinstance(raw_exp, bool):
            return None
        if isinstance(raw_exp, (int, float)):
            val = float(raw_exp)
            if val > 1e12:
                val /= 1000.0
            return val if val > 0 else None
        if isinstance(raw_exp, str):
            text = raw_exp.strip()
            if not text:
                return None
            try:
                val = float(text)
                if val > 1e12:
                    val /= 1000.0
                return val if val > 0 else None
            except ValueError:
                pass
            try:
                if text.endswith("Z"):
                    text = text[:-1] + "+00:00"
                dt = datetime.datetime.fromisoformat(text)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.timezone.utc)
                return dt.timestamp()
            except ValueError:
                return None
        return None

    async def _fetch_visitor_data(self, session: aiohttp.ClientSession) -> Optional[str]:
        url = "https://youtubei.googleapis.com/youtubei/v1/visitor_id"
        payload = {
            "context": {
                "client": {
                    "clientName": "WEB",
                    "clientVersion": "2.20260101.00.00",
                }
            }
        }
        headers = {
            "Content-Type": "application/json",
            "User-Agent": _USER_AGENT,
        }
        yt_proxy = os.getenv("YT_PROXY", "").strip()
        proxy_arg = yt_proxy if yt_proxy.startswith(("http://", "https://")) else None
        post_kwargs: Dict[str, Any] = {
            "json": payload,
            "headers": headers,
            "timeout": aiohttp.ClientTimeout(total=8.0),
        }
        if proxy_arg:
            post_kwargs["proxy"] = proxy_arg
        async with session.post(url, **post_kwargs) as resp:
            if resp.status != 200:
                logger.warning("[PoToken] visitor_id endpoint returned HTTP %s", resp.status)
                return None
            data = await resp.json(content_type=None)
        vd = (data or {}).get("responseContext", {}).get("visitorData")
        if isinstance(vd, str) and vd.strip():
            return vd.strip()
        logger.warning("[PoToken] visitor_id response missing visitorData")
        return None

    def _record_refresh_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures == 3 and self.alert_callback:
            try:
                self.alert_callback(
                    "PoToken Alert: Failed to refresh PoToken 3 consecutive times. Check bgutil-provider."
                )
            except Exception:
                pass

    async def _ping_provider(self, session: aiohttp.ClientSession) -> bool:
        ping_url = f"{self.provider_url}/ping"
        try:
            async with session.get(
                ping_url,
                timeout=aiohttp.ClientTimeout(total=3.0),
            ) as resp:
                if resp.status == 200:
                    self._warned_unreachable = False
                    return True
        except Exception:
            pass
        if not self._warned_unreachable:
            self._warned_unreachable = True
            logger.info(
                "[PoToken] Provider not reachable at %s; running without PoToken (non-fatal).",
                self.provider_url,
            )
        return False

    async def _fetch_pot_from_provider(
        self,
        session: aiohttp.ClientSession,
        visitor_data: str,
    ) -> Optional[Dict[str, Any]]:
        if not await self._ping_provider(session):
            return None
        pot_url = f"{self.provider_url}/get_pot"
        async with session.post(
            pot_url,
            json={"content_binding": visitor_data, "bypass_cache": True},
            timeout=aiohttp.ClientTimeout(total=25.0),
        ) as resp:
            if resp.status != 200:
                logger.warning("[PoToken] Provider /get_pot returned HTTP %s", resp.status)
                return None
            data = await resp.json(content_type=None)

        if not isinstance(data, dict):
            logger.warning("[PoToken] Provider /get_pot returned non-object JSON")
            return None

        po_token = data.get("poToken")
        if not isinstance(po_token, str) or not po_token.strip():
            logger.warning("[PoToken] Provider /get_pot response missing poToken")
            return None

        content_binding = data.get("contentBinding")
        if not isinstance(content_binding, str) or not content_binding.strip():
            content_binding = visitor_data

        return {
            "poToken": po_token.strip(),
            "visitorData": content_binding.strip(),
            "expiresAt": self._parse_expires_at(data.get("expiresAt")),
        }

    def invalidate_node(self, uri: Optional[str] = None) -> None:
        if uri is None:
            self._pushed_node_uris.clear()
        else:
            norm = str(uri).strip().rstrip("/")
            if norm:
                self._pushed_node_uris.discard(norm)

    async def _push_to_lavalink(
        self,
        session: aiohttp.ClientSession,
        po_token: str,
        visitor_data: str,
    ) -> bool:
        targets = []
        if hasattr(self.wavelink_manager, "get_connected_nodes"):
            for n in self.wavelink_manager.get_connected_nodes():
                uri = str(getattr(n, "uri", "") or "").strip().rstrip("/")
                pw = str(getattr(n, "password", "") or "")
                if uri:
                    targets.append((uri, pw))
        if not targets:
            node_uri = getattr(self.wavelink_manager, "node_uri", None)
            node_password = getattr(self.wavelink_manager, "node_password", "")
            if node_uri:
                targets.append((str(node_uri).strip().rstrip("/"), str(node_password)))
        if not targets:
            return False

        payload = {
            "poToken": po_token,
            "visitorData": visitor_data,
        }
        all_ok = len(targets) > 0
        for uri, pw in targets:
            target_url = f"{uri}/youtube"
            headers = {
                "Authorization": pw,
                "Content-Type": "application/json",
            }
            try:
                async with session.post(
                    target_url,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=8.0),
                ) as resp:
                    if resp.status in (200, 204):
                        self._pushed_node_uris.add(uri)
                    else:
                        all_ok = False
                        self._pushed_node_uris.discard(uri)
                        logger.warning("[PoToken] Lavalink POST /youtube (%s) returned HTTP %s", uri, resp.status)
            except Exception as exc:
                all_ok = False
                self._pushed_node_uris.discard(uri)
                logger.warning("[PoToken] Failed pushing to Lavalink (%s): %s", uri, type(exc).__name__)
        return all_ok

    async def refresh_now(self, force: bool = False) -> bool:
        async with self._refresh_lock:
            self._refresh_config()
            if not self.enabled:
                return False
            if not self.wavelink_manager or not self.wavelink_manager.is_connected():
                return False

            now = time.time()
            connected_uris = set()
            if hasattr(self.wavelink_manager, "get_connected_nodes"):
                connected_uris = {
                    str(getattr(n, "uri", "")).strip().rstrip("/")
                    for n in self.wavelink_manager.get_connected_nodes()
                    if getattr(n, "uri", None)
                }
            elif getattr(self.wavelink_manager, "node_uri", None):
                connected_uris = {str(self.wavelink_manager.node_uri).strip().rstrip("/")}
            has_unpushed_node = bool(connected_uris - getattr(self, "_pushed_node_uris", set()))
            if not force and not has_unpushed_node and (now - self._last_pushed_at) < 30.0:
                return True

            try:
                async with aiohttp.ClientSession() as session:
                    if not await self._ping_provider(session):
                        self._record_refresh_failure()
                        return False

                    visitor_data = await self._fetch_visitor_data(session)
                    if not visitor_data:
                        self._record_refresh_failure()
                        return False

                    pot_data = await self._fetch_pot_from_provider(session, visitor_data)
                    if not pot_data:
                        self._record_refresh_failure()
                        return False

                    pushed = await self._push_to_lavalink(
                        session,
                        pot_data["poToken"],
                        pot_data["visitorData"],
                    )
                    if not pushed:
                        self._record_refresh_failure()
                        return False

                done_at = time.time()
                self._consecutive_failures = 0
                self._last_success_at = done_at
                self._last_pushed_at = done_at

                expires_at = pot_data.get("expiresAt")
                if expires_at and expires_at > (done_at + 60.0):
                    next_delay = min(float(self.refresh_interval), max(600.0, expires_at - done_at - 600.0))
                else:
                    next_delay = float(self.refresh_interval)
                self._next_refresh_at = done_at + next_delay

                msg = (
                    f"[PoToken] Refreshed and pushed to Lavalink "
                    f"(token_len={len(pot_data['poToken'])}, next refresh in ~{int(round(next_delay / 60.0))}m)"
                )
                print(msg)
                logger.info(msg)
                return True
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._record_refresh_failure()
                logger.warning("[PoToken] Refresh failed (non-fatal): %s", type(e).__name__)
                return False

    def trigger_refresh(self) -> None:
        self._wake_event.set()

    def start(self) -> None:
        self._refresh_config()
        if not self.enabled:
            return
        if self._task is not None and not self._task.done():
            return

        async def _loop():
            try:
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    pass

                while not self.bot.is_closed():
                    self._refresh_config()
                    if not self.enabled:
                        break

                    force_wake = self._wake_event.is_set()
                    self._wake_event.clear()

                    if self.wavelink_manager and self.wavelink_manager.is_connected():
                        ok = await self.refresh_now(force=force_wake)
                        if ok:
                            sleep_for = max(600.0, self._next_refresh_at - time.time())
                        else:
                            sleep_for = 300.0
                    else:
                        sleep_for = 30.0

                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=sleep_for)
                    except asyncio.TimeoutError:
                        pass
            except asyncio.CancelledError:
                return

        self._task = asyncio.create_task(_loop())

    async def close(self) -> None:
        task = getattr(self, "_task", None)
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
