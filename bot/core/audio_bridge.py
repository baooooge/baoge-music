import os
import re
import sys
import math
import time
import hmac
import socket
import base64
import struct
import asyncio
import ipaddress
import logging
import secrets
from typing import Optional, Dict, Any
from urllib.parse import urlparse, unquote
from aiohttp import web

logger = logging.getLogger("baoge.audio_bridge")
MAX_BRIDGE_CACHE_BYTES = 60 * 1024 * 1024
STALE_PART_AGE_SECONDS = 1800.0


class _Socks5HttpRelay:
    """Minimal loopback HTTP CONNECT/forwarding relay over an upstream SOCKS5/SOCKS5H proxy."""

    def __init__(self, socks_url: str):
        parsed = urlparse(socks_url)
        scheme = parsed.scheme.lower()
        if scheme not in ("socks5", "socks5h") or not parsed.hostname:
            raise ValueError(f"Unsupported SOCKS5 URL: {socks_url}")
        self.socks_url = socks_url
        self.socks_host = parsed.hostname
        self.socks_port = int(parsed.port or 1080)
        self.socks_user = unquote(parsed.username) if parsed.username is not None else None
        self.socks_pass = unquote(parsed.password or "") if parsed.username is not None else None

        self._auth_user = secrets.token_hex(8)
        self._auth_pass = secrets.token_hex(12)
        expected_raw = f"{self._auth_user}:{self._auth_pass}".encode("utf-8")
        self._expected_auth = f"Basic {base64.b64encode(expected_raw).decode('ascii')}"

        self._server: Optional[asyncio.AbstractServer] = None
        self.port: int = 0
        self.http_proxy_url: str = ""
        self._client_tasks: set = set()

    async def start(self) -> str:
        if self._server is not None and self.port:
            return self.http_proxy_url
        self._server = await asyncio.start_server(self._on_client, host="127.0.0.1", port=0)
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])
        self.http_proxy_url = f"http://{self._auth_user}:{self._auth_pass}@127.0.0.1:{self.port}"
        return self.http_proxy_url

    def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._client_tasks.add(task)
        task.add_done_callback(self._client_tasks.discard)

    @staticmethod
    def _parse_host_port(authority: str, default_port: int) -> tuple[str, int]:
        auth = authority.strip()
        if auth.startswith("["):
            end = auth.find("]")
            if end == -1:
                raise ValueError("Invalid IPv6 host")
            host = auth[1:end]
            rest = auth[end + 1:]
            port = int(rest[1:]) if rest.startswith(":") else default_port
            return host, port
        if ":" in auth:
            host, port_str = auth.rsplit(":", 1)
            return host, int(port_str)
        return auth, default_port

    async def _dial_socks5(self, target_host: str, target_port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        up_reader, up_writer = await asyncio.wait_for(
            asyncio.open_connection(self.socks_host, self.socks_port),
            timeout=10.0,
        )
        try:
            has_creds = self.socks_user is not None
            methods = b"\x00\x02" if has_creds else b"\x00"
            up_writer.write(bytes((0x05, len(methods))) + methods)
            await asyncio.wait_for(up_writer.drain(), timeout=5.0)

            ver, method = await asyncio.wait_for(up_reader.readexactly(2), timeout=5.0)
            if ver != 0x05 or method == 0xFF:
                raise OSError(f"SOCKS5 greeting rejected (ver={ver}, method={method})")

            if method == 0x02:
                if not has_creds:
                    raise OSError("SOCKS5 proxy requires authentication")
                u_bytes = (self.socks_user or "").encode("utf-8")[:255]
                p_bytes = (self.socks_pass or "").encode("utf-8")[:255]
                up_writer.write(b"\x01" + bytes((len(u_bytes),)) + u_bytes + bytes((len(p_bytes),)) + p_bytes)
                await asyncio.wait_for(up_writer.drain(), timeout=5.0)
                auth_ver, auth_status = await asyncio.wait_for(up_reader.readexactly(2), timeout=5.0)
                if auth_ver != 0x01 or auth_status != 0x00:
                    raise OSError("SOCKS5 authentication failed")
            elif method != 0x00:
                raise OSError(f"Unsupported SOCKS5 auth method: {method}")

            host_bytes = target_host.encode("idna")
            if not host_bytes or len(host_bytes) > 255:
                raise ValueError(f"Invalid target host length: {target_host}")
            req = b"\x05\x01\x00\x03" + bytes((len(host_bytes),)) + host_bytes + struct.pack("!H", int(target_port))
            up_writer.write(req)
            await asyncio.wait_for(up_writer.drain(), timeout=5.0)

            r_ver, r_rep, _, r_atyp = await asyncio.wait_for(up_reader.readexactly(4), timeout=10.0)
            if r_atyp == 0x01:
                await asyncio.wait_for(up_reader.readexactly(6), timeout=5.0)
            elif r_atyp == 0x04:
                await asyncio.wait_for(up_reader.readexactly(18), timeout=5.0)
            elif r_atyp == 0x03:
                d_len = (await asyncio.wait_for(up_reader.readexactly(1), timeout=5.0))[0]
                await asyncio.wait_for(up_reader.readexactly(d_len + 2), timeout=5.0)
            else:
                raise OSError(f"Unknown SOCKS5 ATYP: {r_atyp}")

            if r_ver != 0x05 or r_rep != 0x00:
                raise OSError(f"SOCKS5 CONNECT failed with code {r_rep}")
            return up_reader, up_writer
        except BaseException:
            up_writer.close()
            raise

    @staticmethod
    async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter):
        try:
            while True:
                data = await src.read(65536)
                if not data:
                    break
                dst.write(data)
                await dst.drain()
        except Exception:
            pass
        finally:
            try:
                if dst.can_write_eof():
                    dst.write_eof()
            except Exception:
                pass

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        up_writer: Optional[asyncio.StreamWriter] = None
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            if len(raw_head) > 16384:
                writer.write(b"HTTP/1.1 431 Request Header Fields Too Large\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return

            text = raw_head.decode("latin-1")
            lines = text.split("\r\n")
            req_line = lines[0]
            parts = req_line.split(" ", 2)
            if len(parts) != 3:
                writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            method, target, version = parts

            headers: list[tuple[str, str]] = []
            proxy_auth = ""
            for hline in lines[1:]:
                if not hline or ":" not in hline:
                    continue
                hk, hv = hline.split(":", 1)
                hk_clean = hk.strip()
                hv_clean = hv.strip()
                if hk_clean.lower() == "proxy-authorization":
                    proxy_auth = hv_clean
                headers.append((hk_clean, hv_clean))

            if not hmac.compare_digest(proxy_auth, self._expected_auth):
                writer.write(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b'Proxy-Authenticate: Basic realm="AudioBridge"\r\n'
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                return

            if method.upper() == "CONNECT":
                target_host, target_port = self._parse_host_port(target, 443)
                up_reader, up_writer = await self._dial_socks5(target_host, target_port)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
            else:
                parsed = urlparse(target)
                if not parsed.hostname:
                    writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    return
                target_host = parsed.hostname
                target_port = int(parsed.port or (443 if parsed.scheme.lower() == "https" else 80))
                up_reader, up_writer = await self._dial_socks5(target_host, target_port)
                rel_path = parsed.path or "/"
                if parsed.query:
                    rel_path = f"{rel_path}?{parsed.query}"
                out_lines = [f"{method} {rel_path} {version}"]
                has_conn = False
                for hk, hv in headers:
                    kl = hk.lower()
                    if kl in ("proxy-authorization", "proxy-connection"):
                        continue
                    if kl == "connection":
                        has_conn = True
                    out_lines.append(f"{hk}: {hv}")
                if not has_conn:
                    out_lines.append("Connection: close")
                up_writer.write(("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1"))
                await up_writer.drain()

            t1 = asyncio.create_task(self._pipe(reader, up_writer))
            t2 = asyncio.create_task(self._pipe(up_reader, writer))
            try:
                await asyncio.gather(t1, t2)
            finally:
                for t in (t1, t2):
                    if not t.done():
                        t.cancel()
        except Exception:
            try:
                if up_writer is None:
                    writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                    await writer.drain()
            except Exception:
                pass
        finally:
            if up_writer is not None:
                try:
                    up_writer.close()
                except Exception:
                    pass
            try:
                writer.close()
            except Exception:
                pass

    async def close(self):
        for t in list(self._client_tasks):
            if not t.done():
                t.cancel()
        self._client_tasks.clear()
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
            except Exception:
                pass
            self._server = None
        self.port = 0
        self.http_proxy_url = ""


class AudioBridge:
    """Lightweight internal HTTP bridge that transcodes custom-header/HLS streams to OGG/Opus for Lavalink."""

    def __init__(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        public_base_url: Optional[str] = None,
        token_ttl: float = 3600.0,
    ):
        default_host = "0.0.0.0" if os.path.exists("/.dockerenv") else "127.0.0.1"
        self.host = host or (os.getenv("AUDIO_BRIDGE_HOST", "").strip() or default_host)
        self.port = int(port or os.getenv("AUDIO_BRIDGE_PORT", "8765"))
        self.token_ttl = token_ttl
        self.public_base_url = (public_base_url or self._detect_public_base_url(self.port)).rstrip("/")
        self._tokens: Dict[str, Dict[str, Any]] = {}
        self._active_procs: set = set()
        self._bg_tasks: set = set()
        self._socks_relays: Dict[str, _Socks5HttpRelay] = {}
        self._relay_lock = asyncio.Lock()
        self._transcode_sem = asyncio.Semaphore(max(1, int(os.getenv("AUDIO_BRIDGE_MAX_TRANSCODES", "8"))))
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._cache_dir = os.path.join(
            "/app/uploads" if os.path.exists("/app/uploads") else "uploads",
            "cache",
        )

    def _spawn_bg_task(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    @staticmethod
    def _detect_public_base_url(port: int) -> str:
        env_url = os.getenv("AUDIO_BRIDGE_PUBLIC_URL", "").strip()
        if env_url:
            return env_url
        if os.path.exists("/.dockerenv"):
            return f"http://baoge-music:{port}"
        return f"http://127.0.0.1:{port}"

    @property
    def is_running(self) -> bool:
        return self._runner is not None and self._site is not None

    @staticmethod
    def _find_ffmpeg() -> str:
        if sys.platform == "win32":
            repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            for c in (
                os.path.join(os.getcwd(), "ffmpeg.exe"),
                os.path.join(repo_root, "ffmpeg.exe"),
                "ffmpeg.exe",
                "ffmpeg",
            ):
                if os.path.isfile(c):
                    return c
        return "ffmpeg"

    def _prune_tokens(self):
        now = time.monotonic()
        expired = [k for k, v in self._tokens.items() if (now - v["created_at"]) > self.token_ttl]
        for k in expired:
            self._tokens.pop(k, None)
        while len(self._tokens) > 500:
            oldest_key = next(iter(self._tokens))
            self._tokens.pop(oldest_key, None)

    @staticmethod
    def _validate_stream_url(stream_url: str) -> None:
        raw = str(stream_url or "").strip()
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in ("http", "https"):
            raise ValueError(f"Unsupported stream scheme: {parsed.scheme}")
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if not host:
            raise ValueError("Missing stream host")
        if host in ("localhost", "localhost.localdomain", "lavalink", "bgutil-provider", "pot-provider", "baoge-music", "redis"):
            raise ValueError(f"Forbidden internal stream host: {host}")
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
                raise ValueError(f"Forbidden non-public stream IP: {host}")
            return
        except ValueError as exc:
            if "Forbidden" in str(exc):
                raise
        if "." not in host or host.endswith((".local", ".internal", ".localhost")):
            raise ValueError(f"Forbidden non-public domain host: {host}")

    async def _validate_stream_url_async(self, stream_url: str, has_proxy: bool = False) -> None:
        self._validate_stream_url(stream_url)
        if has_proxy:
            return
        parsed = urlparse(str(stream_url or "").strip())
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        try:
            ipaddress.ip_address(host)
            return
        except ValueError:
            pass
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not infos:
            raise ValueError(f"Unable to resolve stream host: {host}")
        for info in infos:
            addr = info[4][0]
            ip = ipaddress.ip_address(addr)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
                raise ValueError(f"Forbidden resolved stream IP: {addr}")

    @staticmethod
    def _sanitize_start_seconds(start_seconds: Any) -> float:
        try:
            val = float(start_seconds or 0.0)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(val) or val <= 0.0:
            return 0.0
        return val

    def register_stream(
        self,
        stream_url: str,
        http_headers: Optional[Dict[str, str]] = None,
        track_id: Optional[str] = None,
        is_live: bool = False,
        source_prefix: str = "",
        proxy_url: Optional[str] = None,
        start_seconds: float = 0.0,
    ) -> str:
        self._validate_stream_url(stream_url)
        self._prune_tokens()
        token = secrets.token_urlsafe(24)
        self._tokens[token] = {
            "stream_url": stream_url,
            "http_headers": dict(http_headers or {}),
            "track_id": str(track_id) if track_id else None,
            "is_live": bool(is_live),
            "source_prefix": re.sub(r"[^0-9A-Za-z_-]", "", str(source_prefix or ""))[:16],
            "proxy_url": (proxy_url or "").strip(),
            "start_seconds": 0.0 if bool(is_live) else self._sanitize_start_seconds(start_seconds),
            "created_at": time.monotonic(),
        }
        return f"{self.public_base_url}/stream/{token}.mp3"

    async def _resolve_ffmpeg_http_proxy(self, proxy_url: Optional[str]) -> Optional[str]:
        raw = (proxy_url or "").strip()
        if not raw:
            return None
        if any(c in raw for c in ("\r", "\n", "\x00")) or any(c.isspace() for c in raw):
            raise ValueError("Invalid control characters or whitespace in proxy URL")
        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()
        if not parsed.hostname:
            raise ValueError("Missing proxy hostname")
        if scheme in ("http", "https"):
            return raw
        if scheme in ("socks5", "socks5h"):
            async with self._relay_lock:
                relay = self._socks_relays.get(raw)
                if relay is not None and relay.http_proxy_url:
                    return relay.http_proxy_url
                relay = _Socks5HttpRelay(raw)
                http_url = await relay.start()
                self._socks_relays[raw] = relay
                return http_url
        raise ValueError(f"Unsupported proxy scheme: {scheme}")

    def _cleanup_bridge_cache(self, max_bytes: int = 500 * 1024 * 1024):
        if not os.path.isdir(self._cache_dir):
            return
        try:
            now = time.time()
            entries = []
            total_size = 0
            for f in os.listdir(self._cache_dir):
                if not f.startswith("bridge_"):
                    continue
                fp = os.path.join(self._cache_dir, f)
                if not os.path.isfile(fp):
                    continue
                if f.endswith((".mp3.part", ".ogg.part")):
                    try:
                        if (now - os.path.getmtime(fp)) > STALE_PART_AGE_SECONDS:
                            os.remove(fp)
                    except Exception:
                        pass
                    continue
                if f.endswith((".mp3", ".ogg")):
                    st = os.stat(fp)
                    total_size += st.st_size
                    entries.append((st.st_mtime, st.st_size, fp))
            if total_size > max_bytes:
                entries.sort(key=lambda x: x[0])
                target_bytes = int(max_bytes * 0.75)
                for _, size, path in entries:
                    try:
                        os.remove(path)
                        total_size -= size
                    except Exception:
                        pass
                    if total_size <= target_bytes:
                        break
        except Exception:
            pass

    def _get_cache_paths(self, track_id: Optional[str], source_prefix: str = "") -> tuple[Optional[str], Optional[str]]:
        if not track_id:
            return None, None
        safe_id = re.sub(r"[^0-9A-Za-z_-]", "_", str(track_id))[:80]
        if not safe_id:
            return None, None
        safe_prefix = re.sub(r"[^0-9A-Za-z_-]", "", str(source_prefix or ""))[:16]
        stem = f"bridge_{safe_prefix}_{safe_id}" if safe_prefix else f"bridge_{safe_id}"
        cache_path = os.path.join(self._cache_dir, f"{stem}.mp3")
        part_path = os.path.join(self._cache_dir, f"{stem}_{secrets.token_hex(4)}.mp3.part")
        return cache_path, part_path

    def _build_ffmpeg_args(
        self,
        stream_url: str,
        http_headers: Dict[str, str],
        http_proxy: Optional[str] = None,
        start_seconds: float = 0.0,
    ) -> list[str]:
        self._validate_stream_url(stream_url)
        args = [self._find_ffmpeg(), "-loglevel", "fatal", "-nostats"]
        hdr_lines = []
        for k, v in (http_headers or {}).items():
            kl = str(k).strip().lower()
            if kl in ("host", "accept-encoding", "content-length"):
                continue
            clean_k = re.sub(r"[\r\n:]", "", str(k)).strip()
            clean_v = re.sub(r"[\r\n]", "", str(v)).strip()
            if clean_k and clean_v:
                hdr_lines.append(f"{clean_k}: {clean_v}")
        if hdr_lines and stream_url.startswith(("http://", "https://")):
            args.extend(["-headers", "\r\n".join(hdr_lines) + "\r\n"])

        protocol_whitelist = "http,https,tcp,tls,crypto"
        if http_proxy and stream_url.startswith(("http://", "https://")):
            clean_proxy = re.sub(r"[\r\n\x00]", "", str(http_proxy)).strip()
            p_parsed = urlparse(clean_proxy)
            if p_parsed.scheme.lower() not in ("http", "https") or not p_parsed.hostname:
                raise ValueError(f"Unsupported FFmpeg HTTP proxy: {clean_proxy}")
            args.extend(["-http_proxy", clean_proxy])
            protocol_whitelist = "http,https,httpproxy,tcp,tls,crypto"

        if stream_url.startswith(("http://", "https://")):
            args.extend([
                "-probesize", "262144",
                "-analyzeduration", "1500000",
                "-reconnect", "1",
                "-reconnect_streamed", "1",
                "-reconnect_on_network_error", "1",
                "-reconnect_on_http_error", "5xx,429",
                "-reconnect_delay_max", "2",
            ])

        args.extend(["-protocol_whitelist", protocol_whitelist])
        clean_start = self._sanitize_start_seconds(start_seconds)
        if clean_start > 0.0:
            args.extend(["-ss", f"{clean_start:.3f}"])
        args.extend([
            "-i", stream_url,
            "-vn", "-sn", "-dn",
            "-c:a", "libmp3lame",
            "-b:a", "192k",
            "-ar", "48000",
            "-ac", "2",
            "-f", "mp3",
            "pipe:1",
        ])
        return args

    async def _handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "tokens": len(self._tokens)})

    async def _handle_stream(self, request: web.Request) -> web.StreamResponse:
        raw_token = request.match_info.get("token", "")
        if raw_token.endswith((".mp3", ".ogg")):
            token = raw_token[:-4]
        else:
            token = raw_token
        entry = self._tokens.get(token)
        if not entry or (time.monotonic() - entry["created_at"]) > self.token_ttl:
            self._tokens.pop(token, None)
            return web.Response(status=404, text="Stream token not found or expired")
        entry["created_at"] = time.monotonic()

        stream_url = entry["stream_url"]
        is_live = bool(entry.get("is_live"))
        start_sec = 0.0 if is_live else self._sanitize_start_seconds(entry.get("start_seconds"))
        is_uncacheable = is_live or start_sec > 0.0
        if is_uncacheable:
            cache_path, part_path = None, None
        else:
            cache_path, part_path = self._get_cache_paths(entry.get("track_id"), entry.get("source_prefix", ""))

        if cache_path and os.path.isfile(cache_path) and os.path.getsize(cache_path) > 4096:
            return web.FileResponse(cache_path, headers={"Content-Type": "audio/mpeg"})

        if request.method == "HEAD":
            return web.Response(
                status=200,
                headers={"Content-Type": "audio/mpeg", "Cache-Control": "no-store", "Accept-Ranges": "none"},
            )

        try:
            effective_proxy = await self._resolve_ffmpeg_http_proxy(entry.get("proxy_url"))
            await self._validate_stream_url_async(stream_url, has_proxy=bool(effective_proxy))
            args = self._build_ffmpeg_args(
                stream_url,
                entry["http_headers"],
                http_proxy=effective_proxy,
                start_seconds=start_sec,
            )
        except ValueError as e:
            logger.warning("AudioBridge rejected stream URL/proxy: %s", e)
            return web.Response(status=403, text="Forbidden stream URL")
        except OSError as e:
            logger.warning("AudioBridge SOCKS5 relay failed: %s", e)
            return web.Response(status=502, text="Upstream proxy relay unavailable")

        proc = None
        fh = None
        resp = None
        completed_cleanly = False
        written_bytes = 0
        cancelled = False
        sem_acquired = False

        try:
            try:
                await asyncio.wait_for(self._transcode_sem.acquire(), timeout=15.0)
                sem_acquired = True
            except asyncio.TimeoutError:
                logger.warning("AudioBridge transcode semaphore exhausted")
                return web.Response(status=503, text="AudioBridge busy")

            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self._active_procs.add(proc)

            assert proc.stdout is not None
            first_chunk = await asyncio.wait_for(proc.stdout.read(1024), timeout=25.0)
            if not first_chunk:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
                return web.Response(status=502, text="Upstream transcode returned empty stream")

            resp = web.StreamResponse(
                status=200,
                headers={"Content-Type": "audio/mpeg", "Cache-Control": "no-store", "Accept-Ranges": "none"},
            )
            await resp.prepare(request)

            if part_path:
                try:
                    os.makedirs(self._cache_dir, exist_ok=True)
                    fh = open(part_path, "wb")
                except Exception:
                    fh = None

            chunk = first_chunk
            while chunk:
                if fh is not None:
                    if written_bytes + len(chunk) > MAX_BRIDGE_CACHE_BYTES:
                        try:
                            fh.close()
                        except Exception:
                            pass
                        fh = None
                        try:
                            if os.path.isfile(part_path):
                                os.remove(part_path)
                        except Exception:
                            pass
                    else:
                        try:
                            fh.write(chunk)
                            written_bytes += len(chunk)
                        except Exception:
                            try:
                                fh.close()
                            except Exception:
                                pass
                            fh = None
                            try:
                                if os.path.isfile(part_path):
                                    os.remove(part_path)
                            except Exception:
                                pass
                await resp.write(chunk)
                chunk = await asyncio.wait_for(proc.stdout.read(65536), timeout=25.0)

            try:
                rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                rc = -1
            completed_cleanly = (rc == 0)
            if completed_cleanly:
                await resp.write_eof()
                return resp
            logger.warning("AudioBridge FFmpeg exited abnormally (rc=%s) for track=%s", rc, entry.get("track_id"))
            if getattr(request, "transport", None) is not None:
                try:
                    request.transport.close()
                except Exception:
                    pass
            return resp
        except asyncio.CancelledError:
            cancelled = True
            raise
        except (ConnectionError, BrokenPipeError):
            return resp if resp is not None else web.Response(status=499)
        except asyncio.TimeoutError:
            logger.warning("AudioBridge stream read timed out")
            if resp is not None:
                if getattr(request, "transport", None) is not None:
                    try:
                        request.transport.close()
                    except Exception:
                        pass
                return resp
            return web.Response(status=504, text="Upstream stream timed out")
        except Exception as e:
            err_lower = str(e).lower()
            err_type = type(e).__name__.lower()
            if (
                "connection lost" in err_lower
                or "closing transport" in err_lower
                or "clientconnectionreseterror" in err_type
            ):
                return resp if resp is not None else web.Response(status=499)
            logger.warning("AudioBridge stream error: %s", e)
            if resp is not None:
                if getattr(request, "transport", None) is not None:
                    try:
                        request.transport.close()
                    except Exception:
                        pass
                return resp
            return web.Response(status=502, text="Upstream transcode error")
        finally:
            if sem_acquired:
                try:
                    self._transcode_sem.release()
                except Exception:
                    pass
            if proc is not None:
                self._active_procs.discard(proc)
            if proc is not None and proc.returncode is None:
                try:
                    if cancelled:
                        proc.kill()
                        try:
                            await asyncio.shield(asyncio.wait_for(proc.wait(), timeout=2.0))
                        except BaseException:
                            pass
                    else:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                except BaseException:
                    try:
                        proc.kill()
                        await asyncio.shield(asyncio.wait_for(proc.wait(), timeout=2.0))
                    except BaseException:
                        pass
            if proc is not None:
                try:
                    if getattr(proc, "_transport", None) is not None:
                        proc._transport.close()
                except Exception:
                    pass
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass
            if part_path and os.path.isfile(part_path):
                if completed_cleanly and cache_path and written_bytes <= MAX_BRIDGE_CACHE_BYTES and os.path.getsize(part_path) > 4096:
                    try:
                        os.replace(part_path, cache_path)
                        self._spawn_bg_task(asyncio.to_thread(self._cleanup_bridge_cache))
                    except Exception:
                        try:
                            os.remove(part_path)
                        except Exception:
                            pass
                else:
                    try:
                        os.remove(part_path)
                    except Exception:
                        pass

    async def start(self) -> bool:
        if self.is_running:
            return True
        try:
            app = web.Application()
            app.router.add_get("/health", self._handle_health)
            app.router.add_get("/stream/{token}", self._handle_stream)
            runner = web.AppRunner(app, access_log=None)
            self._runner = runner
            await runner.setup()
            site = web.TCPSite(runner, self.host, self.port)
            await site.start()
            self._site = site
            self._spawn_bg_task(asyncio.to_thread(self._cleanup_bridge_cache))
            logger.info("AudioBridge listening on %s:%s (public: %s)", self.host, self.port, self.public_base_url)
            return True
        except Exception as e:
            logger.error("Failed to start AudioBridge: %s", e)
            await self.stop()
            return False

    async def stop(self):
        killed = []
        for proc in list(self._active_procs):
            try:
                if proc.returncode is None:
                    proc.kill()
                    killed.append(proc)
            except Exception:
                pass
        if killed:
            await asyncio.gather(
                *(asyncio.wait_for(p.wait(), timeout=2.0) for p in killed),
                return_exceptions=True,
            )
        self._active_procs.clear()
        for t in list(self._bg_tasks):
            if not t.done():
                t.cancel()
        self._bg_tasks.clear()
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:
                pass
        self._runner = None
        self._site = None
        self._tokens.clear()
        for relay in list(self._socks_relays.values()):
            try:
                await relay.close()
            except Exception:
                pass
        self._socks_relays.clear()
