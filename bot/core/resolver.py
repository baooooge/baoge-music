import os
import io
import asyncio
import copy
import json
import re
import gzip
import zlib
import time
import threading
import secrets
import socket
import ipaddress
import shlex
import functools
import logging
from logging.handlers import RotatingFileHandler
import urllib.parse
import urllib.request
from typing import Dict, Any, List, Optional
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import aiohttp
import unicodedata
from bs4 import BeautifulSoup
import yt_dlp
import html as html_lib
import base64
try:
    import zhconv
except ImportError:
    zhconv = None

_FALLBACK_TRANS_TABLE = str.maketrans({
    "喜": "喜", "欢": "歡", "酱": "醬", "单": "單", "发": "發",
    "行": "行", "輯": "輯", "辑": "輯", "选": "選", "選": "選",
    "听": "聽", "爱": "愛", "宝": "寶", "国": "國", "语": "語",
    "乐": "樂", "响": "響", "声": "聲", "录": "錄", "风": "風",
    "华": "華", "恋": "戀", "伤": "傷", "梦": "夢", "话": "話",
    "传": "傳", "变": "變", "专": "專", "编": "編", "续": "續",
    "独": "獨", "绝": "絕", "剧": "劇", "门": "門", "间": "間",
    "关": "關", "现": "現", "点": "點", "词": "詞", "蓝": "藍",
    "黄": "黃", "红": "紅", "绿": "綠", "线": "線", "给": "給"
})


_YT_VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|/(?:shorts|embed|live)/)([0-9A-Za-z_-]{11})(?![0-9A-Za-z_-])")


def _safe_to_duration_sec(val: Any, is_ms: bool = True) -> int:
    if val is None or isinstance(val, bool):
        return 0
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return 0
    if num <= 0:
        return 0
    return int(num / 1000.0) if is_ms else int(num)


@functools.lru_cache(maxsize=4096)
def _normalize_cjk_cached(text: str) -> str:
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", str(text))
    if zhconv is not None:
        try:
            return zhconv.convert(norm, "zh-hant").lower()
        except Exception:
            pass
    return norm.translate(_FALLBACK_TRANS_TABLE).lower()


def _url_host_matches(url: str, domains: tuple) -> bool:
    if not url or "\\" in url or any(c.isspace() for c in url):
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        if parsed.username or parsed.password or "@" in parsed.netloc:
            return False
        if parsed.port not in (None, 80, 443):
            return False
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        return any(host == d or host.endswith("." + d) for d in domains)
    except Exception:
        return False


def _format_ffmpeg_headers_opt(headers_dict: Dict[str, Any]) -> str:
    hdr_lines = []
    for k, v in (headers_dict or {}).items():
        if v is None:
            continue
        clean_k = re.sub(r"[\r\n\x00:]", "", str(k)).strip()
        clean_v = re.sub(r"[\r\n\x00]", "", str(v)).strip()
        if clean_k and clean_v:
            hdr_lines.append(f"{clean_k}: {clean_v}")
    if not hdr_lines:
        return ""
    payload = "\r\n".join(hdr_lines) + "\r\n"
    return f"-headers {shlex.quote(payload)}"


DEFAULT_BEFORE_OPTS = (
    "-loglevel fatal -nostats -reconnect 1 -reconnect_streamed 1 "
    "-reconnect_on_network_error 1 -reconnect_on_http_error 5xx,429 "
    "-reconnect_delay_max 5 -probesize 512k -analyzeduration 1500000 "
    "-fflags nobuffer+fastseek -flush_packets 1"
)


class YtdlSilentLogger:
    def debug(self, msg):
        pass
    def warning(self, msg):
        pass
    def error(self, msg):
        pass


class _YtdlCaptureLogger:
    def __init__(self):
        self.errors: List[str] = []
    def debug(self, msg):
        pass
    def warning(self, msg):
        pass
    def error(self, msg):
        if msg:
            self.errors.append(str(msg))

_COOKIE_AUTH_NAMES = {
    "SAPISID", "__Secure-1PSID", "__Secure-3PSID",
    "LOGIN_INFO", "SID", "HSID", "SSID", "APISID",
}
_COOKIE_COMPAT_CLIENTS = ["web_embedded", "web", "mweb"]
_DIRECT_YDL_POOL_TTL = 1200.0


class UniversalResolver:
    @staticmethod
    def _is_yt_bot_or_rate_limit(err_msg: str) -> bool:
        low = (err_msg or "").lower()
        if not low:
            return False
        # Age-restricted videos say "Sign in to confirm your age" — NOT a bot/rate-limit block.
        if "confirm your age" in low or "age-restricted" in low or "inappropriate for some users" in low:
            return False
        return any(k in low for k in (
            "confirm you're not a bot",
            "confirm you\u2019re not a bot",
            "sign in to confirm you're not",
            "sign in to confirm you\u2019re not",
            "rate-limit",
            "too many requests",
            "http error 429",
            " 429",
        ))

    @staticmethod
    def _parse_cookie_file(path: Optional[str]) -> tuple[Optional[str], int, bool, str]:
        if not path or not os.path.isfile(path):
            return None, 0, False, "file does not exist"
        try:
            if os.path.getsize(path) < 10:
                return None, 0, False, "file is empty or too small (< 10 bytes)"
            with open(path, "r", encoding="utf-8-sig", errors="ignore") as f:
                content = f.read()
        except PermissionError:
            return None, 0, False, "permission denied (check file ownership/chmod)"
        except OSError as e:
            return None, 0, False, str(e)

        valid_count = 0
        has_yt_auth = False
        non_comment_sample = ""
        for raw_line in content.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            check_line = raw_line.rstrip("\r\n").lstrip()
            is_http_only = check_line.startswith("#HttpOnly_")
            if is_http_only:
                check_line = check_line[len("#HttpOnly_"):]
            elif check_line.startswith("#"):
                continue

            if not non_comment_sample:
                non_comment_sample = check_line

            cols = check_line.split("\t")
            if len(cols) >= 7:
                valid_count += 1
                domain = cols[0].strip().lower()
                cname = cols[5].strip()
                if ("youtube.com" in domain or "google.com" in domain) and cname in _COOKIE_AUTH_NAMES:
                    has_yt_auth = True

        if valid_count > 0:
            return content, valid_count, has_yt_auth, ""

        if non_comment_sample.startswith(("[", "{")):
            return None, 0, False, "looks like JSON format; export in Netscape cookies.txt format"
        if non_comment_sample and " " in non_comment_sample and "\t" not in non_comment_sample:
            return None, 0, False, "missing tab delimiters (looks space-separated instead of Netscape tab-separated)"
        return None, 0, False, "no valid 7-column Netscape cookie entries found"

    @staticmethod
    def _is_valid_cookie_file(path: Optional[str]) -> bool:
        return UniversalResolver._parse_cookie_file(path)[1] > 0

    @staticmethod
    def _normalize_yt_proxy(raw: str) -> str:
        val = (raw or "").strip()
        if not val:
            return ""
        if any(c in val for c in ("\r", "\n", "\x00")) or any(c.isspace() for c in val):
            print("[WARNING] Ignoring invalid YT_PROXY containing whitespace or control characters.")
            return ""
        try:
            parsed = urllib.parse.urlparse(val)
            scheme = parsed.scheme.lower()
            if scheme not in ("http", "https", "socks4", "socks4a", "socks5", "socks5h") or not parsed.hostname:
                print(f"[WARNING] Ignoring unsupported YT_PROXY value: {val}")
                return ""
            return val
        except Exception:
            print(f"[WARNING] Ignoring malformed YT_PROXY value: {val}")
            return ""

    @staticmethod
    def _is_youtube_target(target: str) -> bool:
        clean = (target or "").strip()
        if not clean or not clean.startswith(("http://", "https://")):
            return True
        return _url_host_matches(clean, ("youtube.com", "youtu.be", "music.youtube.com", "googlevideo.com"))

    def _build_youtube_extractor_args(self, youtube_args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Build YouTube + PoToken extractor_args consistently across initial and retry yt-dlp options."""
        yt_merged = dict(youtube_args or {})
        if not getattr(self, "pot_enabled", True):
            yt_merged["fetch_pot"] = ["never"]
            return {"youtube": yt_merged}
        return {
            "youtube": yt_merged,
            "youtubepot-bgutilhttp": {"base_url": [self.pot_provider_url]},
        }

    @staticmethod
    def _load_dotenv_if_missing() -> None:
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        explicit = os.getenv("BOT_ENV_FILE", "").strip().strip("'\"")
        candidates = []
        if explicit:
            if os.path.isabs(explicit):
                candidates.append(explicit)
            else:
                candidates.append(os.path.join(project_root, explicit))
                candidates.append(os.path.join(os.getcwd(), explicit))
        candidates.extend([
            os.path.join(project_root, ".env"),
            "/app/.env",
            os.path.join(os.getcwd(), ".env"),
        ])
        for env_path in candidates:
            if os.path.isfile(env_path):
                try:
                    with open(env_path, "r", encoding="utf-8", errors="ignore") as f:
                        for line in f:
                            line = line.strip()
                            if line and not line.startswith("#") and "=" in line:
                                k, v = line.split("=", 1)
                                k, v = k.strip(), v.strip().strip("'\"")
                                if k not in os.environ:
                                    os.environ[k] = v
                except Exception:
                    pass
                break

    def __init__(self):
        self._load_dotenv_if_missing()
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
            "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7"
        }
        
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        self._cookie_candidate_paths = list(dict.fromkeys([
            "/app/data/cookies.txt",
            os.path.abspath(os.path.join(project_root, "data", "cookies.txt")),
            os.path.abspath(os.path.join(os.getcwd(), "data", "cookies.txt")),
        ]))
        self.cookie_path: Optional[str] = None
        self._cookie_text: Optional[str] = None
        self._cookie_loaded_path: Optional[str] = None
        self._cookie_mtime: float = 0.0
        self._cookie_size: int = -1
        self._cookie_gen: int = 0
        self._cookie_last_check_ts: float = 0.0
        self._cookie_last_fail_sig: Optional[tuple[str, float, int]] = None
        self._cookie_lock = threading.Lock()

        self.pot_enabled = os.getenv("POT_ENABLED", "true").strip().lower() in ("true", "1", "yes")
        pot_url = os.getenv("POT_PROVIDER_URL", "http://127.0.0.1:4416").strip().rstrip("/") or "http://127.0.0.1:4416"
        if not os.path.exists("/.dockerenv") and "://bgutil-provider:" in pot_url:
            pot_url = pot_url.replace("://bgutil-provider:", "://127.0.0.1:", 1)
        self.pot_provider_url = pot_url
        self.yt_proxy = self._normalize_yt_proxy(os.getenv("YT_PROXY", ""))
        self.yt_cookies_first = os.getenv("YT_COOKIES_FIRST", "0").strip().lower() in ("1", "true", "yes")

        youtube_meta_extractor_args = self._build_youtube_extractor_args({
            "player_client": ["android", "ios", "mweb", "web"]
        })
        youtube_stream_extractor_args = self._build_youtube_extractor_args({
            "player_client": ["android", "ios", "mweb", "web"]
        })

        self.ydl_opts_meta = {
            "format": "bestaudio/ba/best[height<=720]/b",
            "extract_flat": True,
            "skip_download": True,
            "quiet": True,
            "no_warnings": True,
            "logger": YtdlSilentLogger(),
            "default_search": "ytsearch",
            "playlistend": 100,
            "ignoreerrors": True,
            "extractor_retries": 1,
            "socket_timeout": 5,
            "source_address": "0.0.0.0",
            "http_headers": self.headers,
            "js_runtimes": {"deno": {}, "node": {}},
            "remote_components": ["ejs:github"],
            "extractor_args": youtube_meta_extractor_args,
            "youtube_include_dash_manifest": False,
            "youtube_include_hls_manifest": False
        }
        if self.yt_proxy:
            self.ydl_opts_meta["proxy"] = self.yt_proxy

        self.ydl_opts_stream = {
            "format": "bestaudio/ba/best[height<=720]/b",
            "noplaylist": True,
            "skip_download": True,
            "quiet": True,
            "no_warnings": True,
            "logger": YtdlSilentLogger(),
            "extract_flat": False,
            "extractor_retries": 1,
            "socket_timeout": 5,
            "source_address": "0.0.0.0",
            "http_headers": self.headers,
            "js_runtimes": {"deno": {}, "node": {}},
            "remote_components": ["ejs:github"],
            "extractor_args": youtube_stream_extractor_args,
            "youtube_include_dash_manifest": False,
            "youtube_include_hls_manifest": False
        }
        if self.yt_proxy:
            self.ydl_opts_stream["proxy"] = self.yt_proxy

        self._pool_lock = threading.Lock()
        self._meta_pool = []
        self._stream_pool = []
        self._direct_fast_pool = []
        self._direct_pot_pool = []

        self.executor = ThreadPoolExecutor(max_workers=min(32, max(8, (os.cpu_count() or 4) * 4)))
        self._meta_cache = OrderedDict()
        self._stream_cache = OrderedDict()
        self._cache_lock = asyncio.Lock()
        self._session: Optional[aiohttp.ClientSession] = None
        self._extract_semaphore = asyncio.Semaphore(min(24, max(8, (os.cpu_count() or 4) * 3)))
        self._flight_lock = asyncio.Lock()
        self._in_flight_searches: Dict[str, asyncio.Future] = {}
        self._in_flight_streams: Dict[str, asyncio.Future] = {}
        self._preload_locks: Dict[str, asyncio.Lock] = {}
        self._sponsorblock_cache = OrderedDict()

        self.kkbox_client_id = os.getenv("KKBOX_CLIENT_ID", "")
        self.kkbox_client_secret = os.getenv("KKBOX_CLIENT_SECRET", "")
        self.kkbox_cookie = os.getenv("KKBOX_COOKIE", "")
        self._kkbox_token = None
        self._kkbox_token_expiry = 0
        self.spotify_client_id = os.getenv("SPOTIFY_CLIENT_ID", "")
        self.spotify_client_secret = os.getenv("SPOTIFY_CLIENT_SECRET", "")
        self._spotify_token = None
        self._spotify_token_expiry = 0
        self.youtube_api_key = os.getenv("YOUTUBE_API_KEY", "").strip()
        self.alert_callback = None
        self._cookie_rate_limited_until = 0.0
        self._prefer_pot_direct_until = 0.0
        self._prefer_cookie_direct_until = 0.0
        self._last_bot_alert_time = 0.0
        self._bg_tasks: set = set()
        self._debug_logger = self._init_debug_logger()
        self._refresh_cookie_file(force=True)

    def _init_debug_logger(self) -> Optional[logging.Logger]:
        logger = logging.getLogger("baoge.resolver")
        if logger.handlers:
            return logger
        logger.setLevel(logging.INFO)
        logger.propagate = False
        inst_id = re.sub(r"[^a-zA-Z0-9_-]", "", os.getenv("BOT_INSTANCE_ID", "main").strip()).lower() or "main"
        suffix = "" if inst_id in ("main", "default", "primary") else f"_{inst_id}"
        log_name = f"spotify_debug{suffix}.log"
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        log_paths = [
            os.path.join(project_root, "data", log_name),
            f"/app/data/{log_name}",
            os.path.join(os.getcwd(), "data", log_name)
        ]
        for lp in log_paths:
            try:
                os.makedirs(os.path.dirname(lp), exist_ok=True)
                handler = RotatingFileHandler(lp, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
                handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
                logger.addHandler(handler)
                return logger
            except Exception:
                continue
        return None

    def _debug_log(self, msg: str):
        if self._debug_logger:
            try:
                self._debug_logger.info(msg)
            except Exception:
                pass

    def _spawn_bg_task(self, coro):
        try:
            task = asyncio.create_task(coro)
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
            return task
        except Exception:
            return None

    def _emit_bot_alert(self, msg: str):
        now = time.time()
        if now - getattr(self, "_last_bot_alert_time", 0.0) < 300.0:
            return
        self._last_bot_alert_time = now
        print(f"[WARNING] {msg}")
        if self.alert_callback:
            try:
                self.alert_callback(msg)
            except Exception:
                pass

    async def _is_safe_public_url(self, url: str) -> bool:
        if not url or "\\" in url or any(c.isspace() for c in url):
            return False
        try:
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https"):
                return False
            if parsed.username or parsed.password or "@" in parsed.netloc:
                return False
            host = (parsed.hostname or "").strip().lower()
            if not host or host in ("localhost", "localhost.localdomain"):
                return False
            try:
                ip_obj = ipaddress.ip_address(host)
                return bool(ip_obj.is_global)
            except ValueError:
                pass
            loop = asyncio.get_running_loop()
            infos = await asyncio.wait_for(
                loop.getaddrinfo(host, None, type=socket.SOCK_STREAM),
                timeout=2.5,
            )
            if not infos:
                return False
            for info in infos:
                addr = info[4][0]
                ip_obj = ipaddress.ip_address(addr.split("%")[0])
                if not ip_obj.is_global:
                    return False
            return True
        except Exception:
            return False

    async def _parse_html(self, html: str) -> BeautifulSoup:
        return await asyncio.to_thread(BeautifulSoup, html, "html.parser")

    def _clear_ydl_pools(self):
        with self._pool_lock:
            old_pooled = (
                list(self._meta_pool)
                + list(self._stream_pool)
                + list(self._direct_fast_pool)
                + list(self._direct_pot_pool)
            )
            self._meta_pool.clear()
            self._stream_pool.clear()
            self._direct_fast_pool.clear()
            self._direct_pot_pool.clear()
        for ydl_inst in old_pooled:
            try:
                ydl_inst.close()
            except Exception:
                pass

    def _refresh_cookie_file(self, force: bool = False) -> None:
        now = time.monotonic()
        pools_to_clear = False
        log_msg: Optional[str] = None
        warn_msg: Optional[str] = None

        with self._cookie_lock:
            manual_path = self.cookie_path
            if manual_path and manual_path != self._cookie_loaded_path and manual_path not in self._cookie_candidate_paths:
                text, count, has_auth, err_reason = self._parse_cookie_file(manual_path)
                if text is not None and count > 0:
                    self._cookie_text = text
                    self._cookie_loaded_path = manual_path
                    self._cookie_gen += 1
                    self._cookie_last_fail_sig = None
                    pools_to_clear = True
                    log_msg = f"[Cookies] Loaded {count} cookies from {manual_path} (YouTube auth: {'YES' if has_auth else 'NO'})"
                    if not has_auth:
                        warn_msg = f"[WARNING] [Cookies] {manual_path} has no YouTube/Google login cookies (SAPISID/LOGIN_INFO/PSID)."
                else:
                    self.cookie_path = None
                    self._cookie_text = None
                    self._cookie_loaded_path = None
                    warn_msg = f"[WARNING] [Cookies] Failed to load {manual_path}: {err_reason}"
            else:
                if not force and (now - self._cookie_last_check_ts) < 5.0:
                    return
                self._cookie_last_check_ts = now
                cand = next((p for p in self._cookie_candidate_paths if os.path.isfile(p)), None)
                if cand is not None:
                    try:
                        st = os.stat(cand)
                        sig = (cand, st.st_mtime, st.st_size)
                    except OSError as e:
                        sig = (cand, 0.0, -1)
                        if sig != self._cookie_last_fail_sig:
                            self._cookie_last_fail_sig = sig
                            warn_msg = f"[WARNING] [Cookies] Cannot stat {cand}: {e}"
                        cand = None

                    if cand is not None:
                        if (
                            not force
                            and cand == self._cookie_loaded_path
                            and (sig[1], sig[2]) == (self._cookie_mtime, self._cookie_size)
                            and self._cookie_text is not None
                        ):
                            return
                        if not force and sig == self._cookie_last_fail_sig and self._cookie_text is None:
                            return

                        text, count, has_auth, err_reason = self._parse_cookie_file(cand)
                        if text is not None and count > 0:
                            changed = (
                                cand != self._cookie_loaded_path
                                or (sig[1], sig[2]) != (self._cookie_mtime, self._cookie_size)
                                or self._cookie_text is None
                            )
                            self.cookie_path = cand
                            self._cookie_text = text
                            self._cookie_loaded_path = cand
                            self._cookie_mtime = sig[1]
                            self._cookie_size = sig[2]
                            self._cookie_last_fail_sig = None
                            if changed:
                                self._cookie_rate_limited_until = 0.0
                                self._prefer_cookie_direct_until = 0.0
                                self._cookie_gen += 1
                                pools_to_clear = True
                                log_msg = f"[Cookies] Loaded {count} cookies from {cand} (YouTube auth: {'YES' if has_auth else 'NO'})"
                                if not has_auth:
                                    warn_msg = (
                                        f"[WARNING] [Cookies] {cand} has no YouTube/Google login cookies "
                                        "(SAPISID/LOGIN_INFO/PSID). Re-export while logged into youtube.com."
                                    )
                        else:
                            had_loaded = self._cookie_text is not None
                            self.cookie_path = None
                            self._cookie_text = None
                            self._cookie_loaded_path = None
                            self._cookie_mtime = 0.0
                            self._cookie_size = -1
                            if had_loaded:
                                self._cookie_gen += 1
                                pools_to_clear = True
                            if sig != self._cookie_last_fail_sig or force:
                                self._cookie_last_fail_sig = sig
                                warn_msg = f"[WARNING] [Cookies] Found {cand} but failed to load: {err_reason}"
                else:
                    had_loaded = self._cookie_loaded_path is not None
                    if force or had_loaded:
                        self.cookie_path = None
                        self._cookie_text = None
                        self._cookie_loaded_path = None
                        self._cookie_mtime = 0.0
                        self._cookie_size = -1
                        self._cookie_last_fail_sig = None
                        if had_loaded:
                            self._cookie_gen += 1
                            pools_to_clear = True
                        log_msg = "[Cookies] No data/cookies.txt found (running cookieless + PoToken)."

        if pools_to_clear:
            self._clear_ydl_pools()
        if log_msg:
            print(log_msg)
        if warn_msg:
            print(warn_msg)

    def _has_active_cookies(self, now: Optional[float] = None) -> bool:
        self._refresh_cookie_file()
        cur = time.time() if now is None else now
        return bool(self._cookie_text and cur >= getattr(self, "_cookie_rate_limited_until", 0.0))

    def _attach_cookie_opts(self, opts: Dict[str, Any], allow_cookie: bool = True) -> bool:
        self._refresh_cookie_file()
        if allow_cookie and self._cookie_text and time.time() >= getattr(self, "_cookie_rate_limited_until", 0.0):
            opts["cookiefile"] = io.StringIO(self._cookie_text)
            ex_args = opts.get("extractor_args")
            yt_args = dict((ex_args or {}).get("youtube") or {})
            clients = yt_args.get("player_client") or []
            if any(c in ("android", "ios") for c in clients):
                yt_args["player_client"] = list(_COOKIE_COMPAT_CLIENTS)
                opts["extractor_args"] = self._build_youtube_extractor_args(yt_args)
            return True
        opts.pop("cookiefile", None)
        return False

    def _acquire_ydl_meta(self) -> yt_dlp.YoutubeDL:
        self._refresh_cookie_file()
        gen = self._cookie_gen
        is_cookie_blocked = time.time() < self._cookie_rate_limited_until
        if not is_cookie_blocked:
            with self._pool_lock:
                while self._meta_pool:
                    inst = self._meta_pool.pop()
                    if getattr(inst, "_baoge_cookie_gen", -1) == gen:
                        return inst
                    try:
                        inst.close()
                    except Exception:
                        pass
        opts = copy.deepcopy(self.ydl_opts_meta)
        self._attach_cookie_opts(opts, allow_cookie=not is_cookie_blocked)
        inst = yt_dlp.YoutubeDL(opts)
        inst._baoge_cookie_gen = -1 if is_cookie_blocked else gen
        return inst

    def _release_ydl_meta(self, ydl_inst: yt_dlp.YoutubeDL):
        if time.time() < self._cookie_rate_limited_until or getattr(ydl_inst, "_baoge_cookie_gen", -1) != self._cookie_gen:
            try:
                ydl_inst.close()
            except Exception:
                pass
            return
        max_pool = min(24, max(8, (os.cpu_count() or 4) * 2))
        returned = False
        with self._pool_lock:
            if len(self._meta_pool) < max_pool:
                self._meta_pool.append(ydl_inst)
                returned = True
        if not returned:
            try:
                ydl_inst.close()
            except Exception:
                pass

    def _acquire_ydl_stream(self) -> yt_dlp.YoutubeDL:
        self._refresh_cookie_file()
        gen = self._cookie_gen
        is_cookie_blocked = time.time() < self._cookie_rate_limited_until
        if not is_cookie_blocked:
            with self._pool_lock:
                while self._stream_pool:
                    inst = self._stream_pool.pop()
                    if getattr(inst, "_baoge_cookie_gen", -1) == gen:
                        return inst
                    try:
                        inst.close()
                    except Exception:
                        pass
        opts = copy.deepcopy(self.ydl_opts_stream)
        self._attach_cookie_opts(opts, allow_cookie=not is_cookie_blocked)
        inst = yt_dlp.YoutubeDL(opts)
        inst._baoge_cookie_gen = -1 if is_cookie_blocked else gen
        return inst

    def _release_ydl_stream(self, ydl_inst: yt_dlp.YoutubeDL):
        if time.time() < self._cookie_rate_limited_until or getattr(ydl_inst, "_baoge_cookie_gen", -1) != self._cookie_gen:
            try:
                ydl_inst.close()
            except Exception:
                pass
            return
        max_pool = min(24, max(8, (os.cpu_count() or 4) * 2))
        returned = False
        with self._pool_lock:
            if len(self._stream_pool) < max_pool:
                self._stream_pool.append(ydl_inst)
                returned = True
        if not returned:
            try:
                ydl_inst.close()
            except Exception:
                pass

    def _acquire_direct_ydl(self, pool_name: str, opts: Dict[str, Any]) -> tuple[Any, bool]:
        pool = self._direct_fast_pool if pool_name == "fast" else self._direct_pot_pool
        now_m = time.monotonic()
        stale: list[Any] = []
        valid_inst = None
        with self._pool_lock:
            while pool:
                cand = pool.pop()
                if (now_m - float(getattr(cand, "_baoge_created_at", 0.0) or 0.0)) < _DIRECT_YDL_POOL_TTL:
                    valid_inst = cand
                    break
                stale.append(cand)
        for old_inst in stale:
            if hasattr(old_inst, "close"):
                try:
                    old_inst.close()
                except Exception:
                    pass
        if valid_inst is not None:
            return valid_inst, True
        inst = yt_dlp.YoutubeDL(opts)
        inst._baoge_created_at = time.monotonic()
        params = getattr(inst, "params", None)
        poolable = (
            isinstance(params, dict)
            and hasattr(inst, "close")
            and not isinstance(params.get("cookiefile"), io.StringIO)
        )
        return inst, poolable

    def _release_direct_ydl(self, pool_name: str, ydl_inst: Any, keep_in_pool: bool):
        pool = self._direct_fast_pool if pool_name == "fast" else self._direct_pot_pool
        now_m = time.monotonic()
        is_fresh = (now_m - float(getattr(ydl_inst, "_baoge_created_at", 0.0) or 0.0)) < _DIRECT_YDL_POOL_TTL
        returned = False
        if keep_in_pool and is_fresh:
            with self._pool_lock:
                if len(pool) < 8:
                    pool.append(ydl_inst)
                    returned = True
        if not returned and hasattr(ydl_inst, "close"):
            try:
                ydl_inst.close()
            except Exception:
                pass

    def evict_direct_pools(self) -> None:
        evicted: list[Any] = []
        with self._pool_lock:
            if self._direct_fast_pool:
                evicted.extend(self._direct_fast_pool)
                self._direct_fast_pool.clear()
            if self._direct_pot_pool:
                evicted.extend(self._direct_pot_pool)
                self._direct_pot_pool.clear()
        for inst in evicted:
            if hasattr(inst, "close"):
                try:
                    inst.close()
                except Exception:
                    pass

    async def get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                limit=150,
                limit_per_host=30,
                ttl_dns_cache=600,
                keepalive_timeout=60,
                enable_cleanup_closed=True,
                family=socket.AF_INET
            )
            self._session = aiohttp.ClientSession(
                connector=connector,
                headers=self.headers,
                timeout=aiohttp.ClientTimeout(total=8, connect=2.5)
            )
        return self._session

    async def close(self):
        for t in list(self._bg_tasks):
            if not t.done():
                t.cancel()
        self._bg_tasks.clear()
        self._clear_ydl_pools()
        if self._session and not self._session.closed:
            await self._session.close()
            await asyncio.sleep(0.01)
        self.executor.shutdown(wait=False)

    async def graceful_close(self, drain_timeout: float = 30.0):
        t0 = time.time()
        while time.time() - t0 < drain_timeout:
            async with self._flight_lock:
                if not self._in_flight_searches and not self._in_flight_streams:
                    break
            await asyncio.sleep(0.5)
        await self.close()

    @staticmethod
    def _normalize_stream_cache_key(target: str) -> str:
        clean_target = (target or "").strip()
        if not clean_target:
            return ""
        if _url_host_matches(clean_target, ("youtube.com", "youtu.be")):
            yt_m = re.search(r"(?:v=|youtu\.be/|/(?:shorts|embed|live)/)([0-9A-Za-z_-]{11})(?![0-9A-Za-z_-])", clean_target)
            if yt_m:
                clean_target = f"https://www.youtube.com/watch?v={yt_m.group(1)}"
        return clean_target

    async def invalidate_stream_cache(self, target: str):
        norm = self._normalize_stream_cache_key(target)
        async with self._cache_lock:
            self._stream_cache.pop(target, None)
            if norm:
                self._stream_cache.pop(norm, None)
                self._stream_cache.pop(f"direct_yt:{norm}", None)

    async def get_search_suggestions(self, current: str, locale: str = "zh_TW", limit: int = 8) -> List[str]:
        raw = (current or "").strip()
        if not raw or raw.startswith(("http://", "https://")) or self.normalize_url_scheme(raw) != raw:
            return []
        limit = max(1, int(limit or 8))
        locale_map = {
            "zh_TW": ("zh-TW", "TW"),
            "zh_CN": ("zh-CN", "CN"),
            "ja_JP": ("ja", "JP"),
        }
        hl, gl = locale_map.get(locale, ("en", "US"))
        if not hasattr(self, "_suggest_cache"):
            self._suggest_cache: OrderedDict[tuple[str, str], tuple[float, List[str]]] = OrderedDict()
        cache_key = (hl, raw.lower())
        now = time.monotonic()
        cached = self._suggest_cache.get(cache_key)
        if cached is not None:
            cached_at, cached_items = cached
            if (now - cached_at) < 60.0:
                self._suggest_cache.move_to_end(cache_key)
                return list(cached_items[:limit])
            self._suggest_cache.pop(cache_key, None)

        allow_hash = raw.startswith("#")
        url = (
            "https://suggestqueries.google.com/complete/search"
            f"?client=youtube&ds=yt&hl={hl}&gl={gl}&q={urllib.parse.quote(raw, safe='')}"
        )
        try:
            session = await self.get_session()
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=1.5)) as resp:
                if resp.status == 200:
                    text = await resp.text()
                    match = re.search(r"window\.google\.ac\.h\((.*)\)", text)
                    if match:
                        data = json.loads(match.group(1))
                        items = data[1] if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list) else []
                        results: List[str] = []
                        seen: set[str] = set()
                        for item in items:
                            if not item or not isinstance(item[0], str):
                                continue
                            s = item[0].strip()
                            if not s:
                                continue
                            if not allow_hash and s.startswith("#"):
                                continue
                            low = s.lower()
                            if low in seen:
                                continue
                            seen.add(low)
                            results.append(s)
                        self._suggest_cache[cache_key] = (now, results)
                        self._suggest_cache.move_to_end(cache_key)
                        while len(self._suggest_cache) > 500:
                            self._suggest_cache.popitem(last=False)
                        return list(results[:limit])
        except Exception:
            pass
        return []

    @staticmethod
    def normalize_url_scheme(query: str) -> str:
        q = (query or "").strip()
        if not q or q.startswith(("http://", "https://")):
            return q
        if re.match(
            r"^(?:www\.|m\.|music\.|open\.|play\.)?(?:bilibili\.com|b23\.tv|youtube\.com|youtu\.be|spotify\.com|spotify\.link|spotify\.app\.link|apple\.com|soundcloud\.com|on\.soundcloud\.com|streetvoice\.com|kkbox\.com)/",
            q,
            re.IGNORECASE,
        ):
            return f"https://{q}"
        return q

    async def resolve_metadata_batch(self, query: str, preload_stream: bool = True) -> List[Dict[str, Any]]:
        query = self.normalize_url_scheme(query)
        now = time.time()
        async with self._cache_lock:
            if query in self._meta_cache:
                cached_time, cached_val = self._meta_cache[query]
                if now - cached_time < 7200:
                    self._meta_cache.move_to_end(query)
                    return [dict(x) for x in cached_val]
                del self._meta_cache[query]

        is_owner = False
        async with self._flight_lock:
            if query in self._in_flight_searches:
                fut = self._in_flight_searches[query]
            else:
                fut = asyncio.get_running_loop().create_future()
                self._in_flight_searches[query] = fut
                is_owner = True

        if not is_owner:
            res = await asyncio.shield(fut)
            return [dict(x) for x in res] if res else []

        try:
            res = []
            url_m = re.search(r"https?://[^\s]+", query)
            matched_url = url_m.group(0).rstrip("，。！？、）】」』>\"'") if url_m else ""
            if _url_host_matches(query, ("streetvoice.com",)):
                res = await self._resolve_streetvoice(query)
            elif _url_host_matches(query, ("kkbox.com",)):
                res = await self._resolve_kkbox(query)
            elif _url_host_matches(query, ("spotify.com", "spotify.link", "spotify.app.link")):
                res = await self._resolve_spotify(query)
            elif _url_host_matches(query, ("music.apple.com",)):
                res = await self._resolve_apple_music(query)
            elif _url_host_matches(query, ("bilibili.com", "b23.tv")) or (
                matched_url and _url_host_matches(matched_url, ("bilibili.com", "b23.tv"))
            ):
                res = await self._resolve_bilibili(query)
            elif _url_host_matches(query, ("soundcloud.com", "on.soundcloud.com")) or (
                matched_url and _url_host_matches(matched_url, ("soundcloud.com", "on.soundcloud.com"))
            ):
                res = await self._resolve_soundcloud(query)
            else:
                res = await self._resolve_raw_search(query, preload_stream=preload_stream)

            if res:
                async with self._cache_lock:
                    if len(self._meta_cache) > 2000:
                        self._meta_cache.popitem(last=False)
                    self._meta_cache[query] = (now, [dict(x) for x in res])

                if preload_stream and len(res) == 1 and res[0].get("search_query"):
                    self._spawn_bg_task(
                        self.get_live_stream(
                            res[0]["search_query"],
                            expected_duration=int(res[0].get("expected_duration") or 0)
                        )
                    )

            if not fut.done():
                fut.set_result(res)
            return [dict(x) for x in res]
        except Exception:
            if not fut.done():
                fut.set_result([])
            return []
        finally:
            if not fut.done():
                fut.set_result([])
            async with self._flight_lock:
                self._in_flight_searches.pop(query, None)

    @staticmethod
    def _strip_sensitive_headers_on_cross_origin(
        prev_url: str,
        next_url: str,
        headers: Optional[Dict[str, str]],
    ) -> Optional[Dict[str, str]]:
        if not headers:
            return headers
        p1 = urllib.parse.urlparse(prev_url or "")
        p2 = urllib.parse.urlparse(next_url or "")
        origin1 = (p1.scheme.lower(), (p1.hostname or "").lower(), p1.port)
        origin2 = (p2.scheme.lower(), (p2.hostname or "").lower(), p2.port)
        if origin1 != origin2:
            sensitive = {"authorization", "cookie", "proxy-authorization"}
            return {k: v for k, v in headers.items() if k.lower() not in sensitive}
        return headers

    async def _safe_get_raw(
        self,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 8.0,
        max_redirects: int = 5,
        max_bytes: int = 10 * 1024 * 1024,
    ) -> tuple[Optional[int], bytes, str]:
        session = await self.get_session()
        curr = url
        req_headers = dict(headers) if headers else None
        for _ in range(max(1, max_redirects)):
            if not curr.startswith(("http://", "https://")) or not await self._is_safe_public_url(curr):
                return None, b"", curr
            async with session.get(
                curr,
                headers=req_headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location", "")
                    if not loc:
                        return resp.status, b"", curr
                    next_url = urllib.parse.urljoin(curr, loc)
                    req_headers = self._strip_sensitive_headers_on_cross_origin(curr, next_url, req_headers)
                    curr = next_url
                    continue
                chunks: List[bytes] = []
                total = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        return None, b"", str(resp.url)
                    chunks.append(chunk)
                return resp.status, b"".join(chunks), str(resp.url)
        return None, b"", curr

    @staticmethod
    def _parse_iso8601_duration(val: Optional[str]) -> int:
        if not val or not isinstance(val, str):
            return 0
        m = re.match(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$", val.strip().upper())
        if not m or not any(m.groups()):
            return 0
        days = int(m.group(1) or 0)
        hours = int(m.group(2) or 0)
        minutes = int(m.group(3) or 0)
        seconds = int(float(m.group(4) or 0))
        total = days * 86400 + hours * 3600 + minutes * 60 + seconds
        if total <= 0 or total > 86400 * 30:
            return 0
        return total

    async def _resolve_streetvoice(self, url: str) -> List[Dict[str, Any]]:
        clean_url = url.split("#")[0].split("?")[0]
        if not _url_host_matches(clean_url, ("streetvoice.com",)) or not await self._is_safe_public_url(clean_url):
            return []

        status, raw_html, _ = await self._safe_get_raw(clean_url, timeout=8.0)
        if status != 200 or not raw_html:
            return []
        html = raw_html.decode("utf-8", errors="ignore")

        soup = await self._parse_html(html)

        if "/songs/album/" in clean_url or "/playlists/" in clean_url:
            skip_zone_re = re.compile(r"sidebar|recommend|related|trending|popular|chart", re.I)

            def _extract_sv_links(root_el):
                found_items = []
                seen_ids = set()
                for a in root_el.find_all("a", href=re.compile(r"/songs/(\d+)")):
                    in_excluded = False
                    for anc in a.parents:
                        if anc is root_el:
                            break
                        if getattr(anc, "name", None) in ("nav", "header", "footer", "aside"):
                            in_excluded = True
                            break
                        anc_cls = " ".join(anc.get("class") or []) if hasattr(anc, "get") else ""
                        anc_id = str(anc.get("id") or "") if hasattr(anc, "get") else ""
                        if skip_zone_re.search(anc_cls) or skip_zone_re.search(anc_id):
                            in_excluded = True
                            break
                    if in_excluded:
                        continue
                    href = a.get("href", "")
                    m = re.search(r"/songs/(\d+)", href)
                    if not m:
                        continue
                    song_id = m.group(1)
                    if song_id in seen_ids:
                        continue
                    seen_ids.add(song_id)

                    title = a.get_text().strip()
                    if not title:
                        parent_row = a.find_parent(["tr", "li", "div"])
                        if parent_row:
                            title_el = parent_row.find(class_=re.compile(r"title|name", re.IGNORECASE))
                            if title_el:
                                title = title_el.get_text().strip()

                    if not title:
                        title = f"StreetVoice Track {song_id}"

                    if href.startswith("/"):
                        full_url = f"https://streetvoice.com{href}"
                    elif _url_host_matches(href, ("streetvoice.com",)):
                        full_url = href
                    else:
                        full_url = f"https://streetvoice.com/songs/{song_id}/"
                    found_items.append({
                        "title": title,
                        "search_query": full_url,
                        "source_type": "streetvoice",
                        "id": song_id,
                        "song_id": song_id,
                        "webpage_url": full_url
                    })
                    if len(found_items) >= 100:
                        break
                return found_items

            container = (
                soup.find("main")
                or soup.find(id=re.compile(r"content|album|playlist|track|song", re.I))
                or soup.find(class_=re.compile(r"playlist|album|track-?list|song-?list", re.I))
                or soup
            )
            results = _extract_sv_links(container)
            if not results and container is not soup:
                results = _extract_sv_links(soup)
            return results

        song_match = re.search(r"/songs/(\d+)", clean_url)
        if song_match:
            song_id = song_match.group(1)
            og_title = soup.find("meta", property="og:title")
            raw_title = og_title["content"].strip() if (og_title and og_title.get("content")) else "StreetVoice Track"
            cleaned_title = re.sub(r"[\s\-\|]+(StreetVoice|街聲).*$", "", raw_title, flags=re.IGNORECASE).strip()

            duration_sec = 0
            uploader_name = ""
            thumb_url = ""
            try:
                for script_el in soup.find_all("script", type="application/ld+json"):
                    raw_ld = (script_el.string or script_el.get_text() or "").strip()
                    if not raw_ld:
                        continue
                    parsed_ld = json.loads(raw_ld)
                    ld_items = parsed_ld if isinstance(parsed_ld, list) else [parsed_ld]
                    for ld in ld_items:
                        if not isinstance(ld, dict):
                            continue
                        ld_type = str(ld.get("@type") or "")
                        if ld_type and ld_type != "MusicRecording" and "duration" not in ld:
                            continue
                        if not duration_sec:
                            duration_sec = self._parse_iso8601_duration(ld.get("duration"))
                        if not uploader_name:
                            artist_obj = ld.get("byArtist")
                            if isinstance(artist_obj, dict):
                                uploader_name = str(artist_obj.get("name") or "").strip()
                            elif isinstance(artist_obj, list):
                                names = [
                                    str(a.get("name") or "").strip()
                                    for a in artist_obj
                                    if isinstance(a, dict) and str(a.get("name") or "").strip()
                                ]
                                uploader_name = ", ".join(names)
                        if not thumb_url:
                            img_val = ld.get("image")
                            if isinstance(img_val, str) and img_val.startswith("http"):
                                thumb_url = img_val.strip()
                            elif isinstance(img_val, list) and img_val and isinstance(img_val[0], str) and img_val[0].startswith("http"):
                                thumb_url = img_val[0].strip()
                            elif isinstance(img_val, dict):
                                u_val = str(img_val.get("url") or "").strip()
                                if u_val.startswith("http"):
                                    thumb_url = u_val
            except Exception:
                pass

            if not thumb_url:
                og_img = soup.find("meta", property="og:image")
                if og_img and og_img.get("content") and str(og_img["content"]).startswith("http"):
                    thumb_url = str(og_img["content"]).strip()

            item: Dict[str, Any] = {
                "title": cleaned_title,
                "search_query": clean_url,
                "source_type": "streetvoice",
                "id": song_id,
                "song_id": song_id,
                "webpage_url": clean_url,
                "duration": duration_sec,
            }
            if uploader_name:
                item["uploader"] = uploader_name
            if thumb_url:
                item["thumbnail"] = thumb_url
            return [item]

        return []

    async def _get_kkbox_token(self) -> Optional[str]:
        now = time.time()
        if self._kkbox_token and now < (self._kkbox_token_expiry - 60):
            return self._kkbox_token
        if not self.kkbox_client_id or not self.kkbox_client_secret:
            return None
        url = "https://account.kkbox.com/oauth2/token"
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        data = {
            "grant_type": "client_credentials",
            "client_id": self.kkbox_client_id,
            "client_secret": self.kkbox_client_secret
        }
        try:
            session = await self.get_session()
            async with session.post(url, data=data, headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    self._kkbox_token = payload.get("access_token")
                    expires_in = int(payload.get("expires_in", 3600))
                    self._kkbox_token_expiry = now + expires_in
                    return self._kkbox_token
        except Exception:
            pass
        return None

    @staticmethod
    def _strip_artist_alias(artist: str) -> str:
        raw = str(artist or "").strip()
        if not raw:
            return ""
        stripped = re.sub(r"\s*[\(（][^)）]+[\)）]\s*$", "", raw).strip()
        return stripped or raw

    async def _resolve_kkbox_api(self, url: str) -> List[Dict[str, Any]]:
        token = await self._get_kkbox_token()
        if not token:
            return []
        headers = {"Authorization": f"Bearer {token}"}
        clean_url = url.split("?")[0].rstrip("/")
        terr_m = re.search(r"kkbox\.com/(tw|hk|jp|sg|my)/", clean_url, re.I)
        terr = terr_m.group(1).upper() if terr_m else "TW"
        m_pl = re.search(r"/playlist/([a-zA-Z0-9_\-]+)", clean_url)
        m_album = re.search(r"/album/([a-zA-Z0-9_\-]+)", clean_url)
        m_artist = re.search(r"/artist/([a-zA-Z0-9_\-]+)", clean_url)
        m_song = re.search(r"/(?:song|track)/([a-zA-Z0-9_\-]+)", clean_url)
        results = []

        def _build_kkbox_entry(item: Dict[str, Any], default_artist: str = "") -> Optional[Dict[str, Any]]:
            name = (item.get("name") or "").strip()
            if not name:
                return None
            artist = (((item.get("album") or {}).get("artist") or {}).get("name") or "").strip() or default_artist
            clean_artist = self._strip_artist_alias(artist)
            exp_dur = _safe_to_duration_sec(item.get("duration"), is_ms=True)
            isrc = str(item.get("isrc") or "").strip()
            q = f"{name} {clean_artist}".strip() if clean_artist else name
            entry: Dict[str, Any] = {
                "title": q,
                "search_query": q,
                "webpage_url": clean_url,
                "expected_duration": exp_dur,
                "track_name": name,
                "artist_name": clean_artist,
            }
            if isrc:
                entry["isrc"] = isrc
            return entry

        try:
            session = await self.get_session()
            if m_pl:
                p_id = m_pl.group(1)
                api_urls = [
                    f"https://api.kkbox.com/v1.1/shared-playlists/{p_id}/tracks?territory={terr}&limit=100",
                    f"https://api.kkbox.com/v1.1/featured-playlists/{p_id}/tracks?territory={terr}&limit=100",
                    f"https://api.kkbox.com/v1.1/charts/{p_id}/tracks?territory={terr}&limit=100",
                ]
                for a_url in api_urls:
                    async with session.get(a_url, headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                        if resp.status == 401:
                            self._kkbox_token = None
                            break
                        if resp.status == 200:
                            payload = await resp.json()
                            for item in (payload.get("data") or []):
                                if not isinstance(item, dict):
                                    continue
                                entry = _build_kkbox_entry(item)
                                if entry:
                                    results.append(entry)
                            if results:
                                return results
            elif m_album:
                a_id = m_album.group(1)

                async def _fetch_kkbox_json(u: str) -> Optional[Dict[str, Any]]:
                    async with session.get(u, headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as r:
                        if r.status == 401:
                            self._kkbox_token = None
                            return None
                        return await r.json() if r.status == 200 else None

                alb_meta, tracks_payload = await asyncio.gather(
                    _fetch_kkbox_json(f"https://api.kkbox.com/v1.1/albums/{a_id}?territory={terr}"),
                    _fetch_kkbox_json(f"https://api.kkbox.com/v1.1/albums/{a_id}/tracks?territory={terr}&limit=100"),
                    return_exceptions=True,
                )
                album_artist = ""
                if isinstance(alb_meta, dict):
                    album_artist = ((alb_meta.get("artist") or {}).get("name") or "").strip()
                if isinstance(tracks_payload, dict):
                    for item in (tracks_payload.get("data") or []):
                        if not isinstance(item, dict):
                            continue
                        entry = _build_kkbox_entry(item, default_artist=album_artist)
                        if entry:
                            results.append(entry)
                    return results
            elif m_artist:
                art_id = m_artist.group(1)
                api_url = f"https://api.kkbox.com/v1.1/artists/{art_id}/top-tracks?territory={terr}&limit=50"
                async with session.get(api_url, headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status == 401:
                        self._kkbox_token = None
                    elif resp.status == 200:
                        payload = await resp.json()
                        for item in (payload.get("data") or []):
                            if not isinstance(item, dict):
                                continue
                            entry = _build_kkbox_entry(item)
                            if entry:
                                results.append(entry)
                        if results:
                            return results
            elif m_song:
                s_id = m_song.group(1)
                api_url = f"https://api.kkbox.com/v1.1/tracks/{s_id}?territory={terr}"
                async with session.get(api_url, headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status == 401:
                        self._kkbox_token = None
                    elif resp.status == 200:
                        item = await resp.json()
                        if isinstance(item, dict):
                            entry = _build_kkbox_entry(item)
                            if entry:
                                return [entry]
        except Exception:
            pass
        return results

    async def _resolve_kkbox(self, url: str) -> List[Dict[str, Any]]:
        api_results = await self._resolve_kkbox_api(url)
        if api_results:
            return api_results[:100]

        clean_url = url.split("?")[0].rstrip("/")
        results = []
        session = await self.get_session()

        terr_m = re.search(r"kkbox\.com/(tw|hk|jp|sg|my)/", clean_url, re.I)
        terr = terr_m.group(1).upper() if terr_m else "TW"
        m_pl = re.search(r"/playlist/([a-zA-Z0-9_\-]+)", clean_url)
        m_album = re.search(r"/album/([a-zA-Z0-9_\-]+)", clean_url)
        m_song = re.search(r"/(?:song|track)/([a-zA-Z0-9_\-]+)", clean_url)

        item_id = None
        item_type = None
        if m_pl:
            item_id = m_pl.group(1)
            item_type = "playlist"
        elif m_album:
            item_id = m_album.group(1)
            item_type = "album"
        elif m_song:
            item_id = m_song.group(1)
            item_type = "song"

        if item_id and item_type:
            widget_lang = "ja" if terr == "JP" else ("en" if terr in ("SG", "MY") else "tc")
            widget_url = f"https://widget.kkbox.com/v1/?id={item_id}&type={item_type}&terr={terr}&lang={widget_lang}"
            widget_headers = {
                "User-Agent": self.headers["User-Agent"],
                "Referer": "https://www.kkbox.com/"
            }
            try:
                async with session.get(widget_url, headers=widget_headers, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status == 200:
                        w_html = await resp.text()
                        m_state = re.search(r'data-state="([^"]+)"', w_html)
                        if m_state:
                            state_data = json.loads(html_lib.unescape(m_state.group(1)))
                            feed = state_data.get("feed", {})
                            feed_data = feed.get("data", {})

                            songlist = feed_data.get("songlist", [])
                            if isinstance(songlist, list) and songlist:
                                for item in songlist:
                                    s_name = (item.get("song_name") or item.get("name") or "").strip()
                                    a_name = self._strip_artist_alias((item.get("artist_name") or item.get("artist") or "").strip())
                                    if s_name:
                                        q = f"{s_name} {a_name}".strip() if a_name else s_name
                                        if q and q not in [r["title"] for r in results]:
                                            results.append({"title": q, "search_query": q, "webpage_url": clean_url, "track_name": s_name, "artist_name": a_name})
                                if results:
                                    return results[:100]

                            if "song_name" in feed_data:
                                s_name = feed_data.get("song_name", "").strip()
                                a_name = self._strip_artist_alias(feed_data.get("artist_name", "").strip())
                                if s_name:
                                    q = f"{s_name} {a_name}".strip() if a_name else s_name
                                    return [{"title": q, "search_query": q, "webpage_url": clean_url, "track_name": s_name, "artist_name": a_name}]

                            token = feed.get("accessToken")
                            if token and item_type == "playlist":
                                api_urls = [
                                    f"https://api.kkbox.com/v1.1/featured-playlists/{item_id}/tracks?territory={terr}&limit=100",
                                    f"https://api.kkbox.com/v1.1/charts/{item_id}/tracks?territory={terr}&limit=100",
                                    f"https://api.kkbox.com/v1.1/shared-playlists/{item_id}/tracks?territory={terr}&limit=100"
                                ]
                                for a_url in api_urls:
                                    try:
                                        async with session.get(a_url, headers={"Authorization": f"Bearer {token}", "User-Agent": self.headers["User-Agent"]}, timeout=aiohttp.ClientTimeout(total=5)) as api_resp:
                                            if api_resp.status == 200:
                                                payload = await api_resp.json()
                                                for it in (payload.get("data") or []):
                                                    if not isinstance(it, dict):
                                                        continue
                                                    t_name = (it.get("name") or "").strip()
                                                    t_art = self._strip_artist_alias((((it.get("album") or {}).get("artist") or {}).get("name") or "").strip())
                                                    q = f"{t_name} {t_art}".strip() if t_art else t_name
                                                    if q and q not in [r["title"] for r in results]:
                                                        results.append({"title": q, "search_query": q, "webpage_url": clean_url, "track_name": t_name, "artist_name": t_art})
                                                if results:
                                                    return results[:100]
                                    except Exception:
                                        pass
            except Exception:
                pass

        if not _url_host_matches(clean_url, ("kkbox.com",)) or not await self._is_safe_public_url(clean_url):
            return []

        req_headers = {
            "User-Agent": self.headers["User-Agent"],
            "Accept-Language": self.headers["Accept-Language"],
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": "https://www.kkbox.com/"
        }
        if self.kkbox_cookie:
            req_headers["Cookie"] = self.kkbox_cookie

        html = ""
        try:
            curr_fetch_url = clean_url
            for _ in range(3):
                if not _url_host_matches(curr_fetch_url, ("kkbox.com",)) or not await self._is_safe_public_url(curr_fetch_url):
                    break
                async with session.get(curr_fetch_url, headers=req_headers, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("Location", "")
                        if not loc:
                            break
                        curr_fetch_url = urllib.parse.urljoin(curr_fetch_url, loc)
                        continue
                    if resp.status == 200:
                        html = await resp.text()
                    break
        except Exception:
            pass

        if not html:
            return []

        soup = await self._parse_html(html)

        def _extract_ld_artist(by_art: Any) -> str:
            if isinstance(by_art, dict):
                return (by_art.get("name") or "").strip()
            if isinstance(by_art, list):
                for el in by_art:
                    if isinstance(el, dict) and (el.get("name") or "").strip():
                        return (el.get("name") or "").strip()
                    if isinstance(el, str) and el.strip():
                        return el.strip()
            elif isinstance(by_art, str):
                return by_art.strip()
            return ""

        for s in soup.find_all("script", type="application/ld+json"):
            if not s.string:
                continue
            try:
                data = json.loads(s.string)
                items = data if isinstance(data, list) else [data]
                for node in items:
                    if not isinstance(node, dict):
                        continue
                    if node.get("@type") in ("MusicPlaylist", "MusicAlbum") and "track" in node:
                        album_art = _extract_ld_artist(node.get("byArtist"))
                        raw_tr_list = node["track"]
                        tr_list = raw_tr_list if isinstance(raw_tr_list, list) else ([raw_tr_list] if isinstance(raw_tr_list, dict) else [])
                        for tr in tr_list:
                            if not isinstance(tr, dict):
                                continue
                            t_name = (tr.get("name") or "").strip()
                            art = _extract_ld_artist(tr.get("byArtist")) or album_art
                            q = f"{t_name} {art}".strip() if art else t_name
                            if q and q not in [r["title"] for r in results]:
                                results.append({"title": q, "search_query": q, "webpage_url": clean_url, "track_name": t_name, "artist_name": art})
                    elif node.get("@type") == "MusicRecording":
                        t_name = (node.get("name") or "").strip()
                        art = _extract_ld_artist(node.get("byArtist"))
                        q = f"{t_name} {art}".strip() if art else t_name
                        if q and q not in [r["title"] for r in results]:
                            results.append({"title": q, "search_query": q, "webpage_url": clean_url, "track_name": t_name, "artist_name": art})
            except Exception:
                pass

        if results:
            return results[:100]

        script = soup.find("script", id="__NEXT_DATA__")
        if script and script.string:
            try:
                data = json.loads(script.string)
                props = data.get("props", {}).get("pageProps", {})
                init_data = props.get("initData", {}) or props.get("playlist", {}) or props.get("album", {}) or props

                if "song_name" in init_data or ("name" in init_data and "tracks" not in init_data):
                    s_name = init_data.get("name") or init_data.get("song_name") or ""
                    art_obj = init_data.get("artist")
                    artist = init_data.get("artist_name") or (art_obj.get("name") if isinstance(art_obj, dict) else (art_obj if isinstance(art_obj, str) else "")) or ""
                    q = f"{s_name} {artist}".strip() if artist else s_name
                    if q:
                        return [{"title": q, "search_query": q, "webpage_url": clean_url, "track_name": s_name, "artist_name": artist}]

                track_items = []
                for key in ["tracks", "trackList", "songs", "data"]:
                    val = init_data.get(key)
                    if isinstance(val, dict):
                        track_items = val.get("data", []) or val.get("items", [])
                        if track_items:
                            break
                    elif isinstance(val, list):
                        track_items = val
                        break

                if isinstance(track_items, list):
                    for item in track_items:
                        if not isinstance(item, dict):
                            continue
                        s_name = item.get("name") or item.get("song_name") or item.get("title") or ""
                        artist_raw = item.get("artist_name") or item.get("artist") or {}
                        a_name = artist_raw.get("name", "") if isinstance(artist_raw, dict) else str(artist_raw)
                        q = f"{s_name} {a_name}".strip() if a_name else s_name
                        if q and q not in [r["title"] for r in results]:
                            results.append({"title": q, "search_query": q, "webpage_url": clean_url, "track_name": s_name, "artist_name": a_name})
            except Exception:
                pass

        if results:
            return results[:100]

        song_elements = soup.find_all("a", href=re.compile(r"/song/"))
        for el in song_elements:
            s_name = el.get_text().strip()
            if not s_name:
                continue
            parent = el.find_parent(["li", "tr", "div"])
            a_name = ""
            if parent:
                art_el = parent.find("a", href=re.compile(r"/artist/"))
                if art_el:
                    a_name = art_el.get_text().strip()
            q = f"{s_name} {a_name}".strip() if a_name else s_name
            if q and q not in [r["title"] for r in results]:
                results.append({"title": q, "search_query": q, "webpage_url": clean_url, "track_name": s_name, "artist_name": a_name})

        if not results:
            og_title = soup.find("meta", property="og:title")
            if og_title and og_title.get("content"):
                t = og_title["content"].split(" - ")[0].strip()
                if t and "KKBOX" not in t:
                    results.append({"title": t, "search_query": t, "webpage_url": clean_url})

        return results[:100]

    async def _get_spotify_token(self) -> Optional[str]:
        now = time.time()
        if self._spotify_token and now < (self._spotify_token_expiry - 60):
            return self._spotify_token
        if not self.spotify_client_id or not self.spotify_client_secret:
            return None
        url = "https://accounts.spotify.com/api/token"
        auth_bytes = f"{self.spotify_client_id}:{self.spotify_client_secret}".encode("utf-8")
        auth_b64 = base64.b64encode(auth_bytes).decode("ascii")
        headers = {
            "Authorization": f"Basic {auth_b64}",
            "Content-Type": "application/x-www-form-urlencoded"
        }
        data = {"grant_type": "client_credentials"}
        try:
            session = await self.get_session()
            async with session.post(url, data=data, headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    self._spotify_token = payload.get("access_token")
                    expires_in = int(payload.get("expires_in", 3600))
                    self._spotify_token_expiry = now + expires_in
                    return self._spotify_token
        except Exception:
            pass
        return None

    async def _resolve_spotify_api(self, item_type: str, item_id: str, canonical_url: str) -> List[Dict[str, Any]]:
        token = await self._get_spotify_token()
        if not token:
            return []
        session = await self.get_session()
        headers = {"Authorization": f"Bearer {token}"}
        try:
            if item_type in ("track", "episode"):
                api_url = f"https://api.spotify.com/v1/{item_type}s/{item_id}"
                async with session.get(api_url, headers=headers, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                    if resp.status == 401:
                        self._spotify_token = None
                    elif resp.status == 200:
                        data = await resp.json()
                        title = (data.get("name") or "").strip()
                        artists = [a.get("name", "") for a in data.get("artists", []) if a.get("name")]
                        primary = artists[0] if artists else ""
                        all_art = " ".join(artists)
                        dur_ms = data.get("duration_ms") or 0
                        exp_dur = int(dur_ms / 1000) if dur_ms > 0 else 0
                        if title:
                            disp = f"{title} - {all_art}".strip(" -")
                            sq = f"{title} {primary}".strip() if primary else title
                            return [{
                                "title": disp,
                                "search_query": sq,
                                "webpage_url": canonical_url,
                                "expected_duration": exp_dur,
                                "track_name": title,
                                "artist_name": primary,
                                "isrc": (data.get("external_ids") or {}).get("isrc", "")
                            }]
            elif item_type == "album":
                api_url = f"https://api.spotify.com/v1/albums/{item_id}"
                async with session.get(api_url, headers=headers, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                    if resp.status == 401:
                        self._spotify_token = None
                    elif resp.status == 200:
                        data = await resp.json()
                        tracks_page = data.get("tracks") or {}
                        track_items = list(tracks_page.get("items") or [])
                        next_url = tracks_page.get("next")
                        while next_url and len(track_items) < 100:
                            if not _url_host_matches(str(next_url), ("api.spotify.com",)):
                                break
                            async with session.get(str(next_url), headers=headers, timeout=aiohttp.ClientTimeout(total=6)) as nresp:
                                if nresp.status == 401:
                                    self._spotify_token = None
                                    break
                                if nresp.status != 200:
                                    break
                                n_data = await nresp.json()
                                more = n_data.get("items") or []
                                if not more:
                                    break
                                track_items.extend(more)
                                next_url = n_data.get("next")
                        track_items = track_items[:100]
                        res = []
                        for t in track_items:
                            title = (t.get("name") or "").strip()
                            artists = [a.get("name", "") for a in t.get("artists", []) if a.get("name")]
                            primary = artists[0] if artists else ""
                            all_art = " ".join(artists)
                            dur_ms = t.get("duration_ms") or 0
                            exp_dur = int(dur_ms / 1000) if dur_ms > 0 else 0
                            if title:
                                res.append({
                                    "title": f"{title} - {all_art}".strip(" -"),
                                    "search_query": f"{title} {primary}".strip() if primary else title,
                                    "webpage_url": canonical_url,
                                    "expected_duration": exp_dur,
                                    "track_name": title,
                                    "artist_name": primary,
                                    "isrc": (t.get("external_ids") or {}).get("isrc", "")
                                })
                        if res:
                            return res
            elif item_type == "playlist":
                api_url = f"https://api.spotify.com/v1/playlists/{item_id}/tracks?limit=100"
                async with session.get(api_url, headers=headers, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                    if resp.status == 401:
                        self._spotify_token = None
                    elif resp.status == 200:
                        data = await resp.json()
                        track_items = data.get("items", [])[:100]
                        res = []
                        for item in track_items:
                            t = item.get("track") or {}
                            if not t or not isinstance(t, dict):
                                continue
                            title = (t.get("name") or "").strip()
                            artists = [a.get("name", "") for a in t.get("artists", []) if a.get("name")]
                            primary = artists[0] if artists else ""
                            all_art = " ".join(artists)
                            dur_ms = t.get("duration_ms") or 0
                            exp_dur = int(dur_ms / 1000) if dur_ms > 0 else 0
                            if title:
                                res.append({
                                    "title": f"{title} - {all_art}".strip(" -"),
                                    "search_query": f"{title} {primary}".strip() if primary else title,
                                    "webpage_url": canonical_url,
                                    "expected_duration": exp_dur,
                                    "track_name": title,
                                    "artist_name": primary,
                                    "isrc": (t.get("external_ids") or {}).get("isrc", "")
                                })
                        if res:
                            return res
            elif item_type == "artist":
                api_url = f"https://api.spotify.com/v1/artists/{item_id}/top-tracks?market=TW"
                async with session.get(api_url, headers=headers, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                    if resp.status == 401:
                        self._spotify_token = None
                    elif resp.status == 200:
                        data = await resp.json()
                        track_items = data.get("tracks", [])[:100]
                        res = []
                        for t in track_items:
                            title = (t.get("name") or "").strip()
                            artists = [a.get("name", "") for a in t.get("artists", []) if a.get("name")]
                            primary = artists[0] if artists else ""
                            all_art = " ".join(artists)
                            dur_ms = t.get("duration_ms") or 0
                            exp_dur = int(dur_ms / 1000) if dur_ms > 0 else 0
                            if title:
                                res.append({
                                    "title": f"{title} - {all_art}".strip(" -"),
                                    "search_query": f"{title} {primary}".strip() if primary else title,
                                    "webpage_url": canonical_url,
                                    "expected_duration": exp_dur,
                                    "track_name": title,
                                    "artist_name": primary,
                                    "isrc": (t.get("external_ids") or {}).get("isrc", "")
                                })
                        if res:
                            return res
        except Exception:
            pass
        return []

    async def _resolve_spotify(self, url: str) -> List[Dict[str, Any]]:
        clean_url = url.split("?")[0].strip()
        session = await self.get_session()

        if _url_host_matches(url, ("spotify.link", "spotify.app.link")) and await self._is_safe_public_url(url):
            try:
                _, raw_body, final_url = await self._safe_get_raw(url, timeout=6.0, max_redirects=5)
                if _url_host_matches(final_url, ("open.spotify.com", "spotify.com")):
                    clean_url = final_url.split("?")[0].strip()
                elif raw_body:
                    body_txt = raw_body.decode("utf-8", errors="ignore")
                    m_sp = re.search(
                        r"https://open\.spotify\.com/(?:intl-[a-zA-Z0-9_-]+/)?(?:track|album|playlist|artist|episode|show)/[a-zA-Z0-9]+",
                        body_txt,
                    )
                    if m_sp:
                        clean_url = m_sp.group(0).strip()
            except Exception:
                pass

        match = re.search(
            r"(?:open\.)?spotify\.com/(?:intl-[a-zA-Z0-9_-]+/)?(?:user/[^/]+/)?(track|album|playlist|artist|episode|show)/([a-zA-Z0-9]+)",
            clean_url
        )
        if not match:
            self._debug_log(f"Spotify regex failed for: {clean_url}")
            return []

        item_type, item_id = match.groups()
        canonical_url = f"https://open.spotify.com/{item_type}/{item_id}"
        embed_url = f"https://open.spotify.com/embed/{item_type}/{item_id}"
        self._debug_log(f"Processing Spotify item_type={item_type}, item_id={item_id}")

        if self.spotify_client_id and self.spotify_client_secret and item_type in ("track", "album", "episode", "playlist", "artist"):
            try:
                api_tracks = await self._resolve_spotify_api(item_type, item_id, canonical_url)
                if api_tracks:
                    self._debug_log(f"Spotify API success: {len(api_tracks)} items")
                    return api_tracks
                self._debug_log(f"Spotify API empty/failed for {item_id}, falling back to scraper")
            except Exception as e:
                self._debug_log(f"Spotify API exception for {item_id}: {e}")

        self._debug_log(f"Scraper processing {item_type}/{item_id}")

        spider_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            "Accept-Encoding": "gzip"
        }

        html = ""
        try:
            status, raw_bytes, _ = await self._safe_get_raw(embed_url, headers=spider_headers, timeout=8.0)
            if status == 200 and raw_bytes:
                html = raw_bytes.decode("utf-8", errors="ignore")
            elif status is not None:
                self._debug_log(f"Embed HTTP status {status} for {embed_url}")
        except Exception as e:
            self._debug_log(f"Async fetch failed for {embed_url}: {e}")

        if not html:
            try:
                def _fetch_sync():
                    max_sync_bytes = 10 * 1024 * 1024
                    req = urllib.request.Request(embed_url, headers=spider_headers)
                    with urllib.request.urlopen(req, timeout=6) as sync_resp:
                        raw = sync_resp.read(max_sync_bytes + 1)
                        if len(raw) > max_sync_bytes:
                            return ""
                        if sync_resp.info().get("Content-Encoding") == "gzip":
                            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
                            raw = decomp.decompress(raw, max_sync_bytes)
                            if decomp.unconsumed_tail:
                                return ""
                        return raw.decode("utf-8", errors="ignore")
                html = await asyncio.to_thread(_fetch_sync)
                self._debug_log(f"Sync fallback fetch succeeded, length={len(html)}")
            except Exception as e:
                self._debug_log(f"Sync fallback fetch failed: {e}")

        soup = None
        if html:
            soup = await self._parse_html(html)
            script = soup.find("script", id="__NEXT_DATA__")
            raw_json = (script.string or script.get_text()) if script else ""
            if raw_json:
                try:
                    data = json.loads(raw_json)
                    entity = data.get("props", {}).get("pageProps", {}).get("state", {}).get("data", {}).get("entity", {})
                    if not entity or not isinstance(entity, dict):
                        def _search_entity(node):
                            if isinstance(node, dict):
                                if "trackList" in node or ("name" in node and ("artists" in node or "uri" in node)):
                                    return node
                                for sub in node.values():
                                    found = _search_entity(sub)
                                    if found:
                                        return found
                            return None
                        entity = _search_entity(data) or {}

                    if item_type in ("track", "episode"):
                        raw_title = (entity.get("name") or entity.get("title") or "").strip()
                        raw_title = unicodedata.normalize("NFKC", raw_title.replace("\xa0", " ")).strip()
                        artist_list = [unicodedata.normalize("NFKC", (a.get("name") or "").replace("\xa0", " ")).strip() for a in (entity.get("artists") or []) if isinstance(a, dict) and a.get("name")]
                        subtitle = unicodedata.normalize("NFKC", (entity.get("subtitle") or "").replace("\xa0", " ")).strip()
                        if not artist_list and subtitle:
                            artist_list = [subtitle]
                        primary_artist = artist_list[0] if artist_list else ""
                        all_artists = " ".join(artist_list)
                        exp_dur = _safe_to_duration_sec(entity.get("duration_ms") or entity.get("duration"), is_ms=True)
                        if raw_title:
                            disp = f"{raw_title} - {all_artists}".strip(" -")
                            search_q = f"{raw_title} {primary_artist}".strip() if primary_artist else raw_title
                            self._debug_log(f"Scraper extracted track: {disp}")
                            return [{
                                "title": disp,
                                "search_query": search_q,
                                "webpage_url": canonical_url,
                                "expected_duration": exp_dur,
                                "track_name": raw_title,
                                "artist_name": primary_artist
                            }]
                    elif item_type in ("album", "playlist", "artist", "show"):
                        track_list = (entity.get("trackList") or [])[:100]
                        meta_list = []
                        for t in track_list:
                            if not isinstance(t, dict):
                                continue
                            raw_t = (t.get("title") or t.get("name") or "").strip()
                            raw_t = unicodedata.normalize("NFKC", raw_t.replace("\xa0", " ")).strip()
                            raw_sub = (t.get("subtitle") or "").strip()
                            raw_sub = unicodedata.normalize("NFKC", raw_sub.replace("\xa0", " ")).strip()
                            primary_sub = raw_sub.split(",")[0].strip() if raw_sub else ""
                            exp_dur = _safe_to_duration_sec(t.get("duration") or t.get("duration_ms"), is_ms=True)
                            if raw_t:
                                disp = f"{raw_t} - {raw_sub}".strip(" -")
                                search_q = f"{raw_t} {primary_sub}".strip() if primary_sub else raw_t
                                meta_list.append({
                                    "title": disp,
                                    "search_query": search_q,
                                    "webpage_url": canonical_url,
                                    "expected_duration": exp_dur,
                                    "track_name": raw_t,
                                    "artist_name": primary_sub
                                })
                        if meta_list:
                            self._debug_log(f"Scraper extracted {len(meta_list)} tracks from {item_type}")
                            return meta_list
                except Exception as e:
                    self._debug_log(f"JSON parsing error: {e}")

        try:
            oembed_url = f"https://open.spotify.com/oembed?url={urllib.parse.quote(canonical_url)}"
            async with session.get(oembed_url, timeout=aiohttp.ClientTimeout(total=5)) as oresp:
                if oresp.status == 200:
                    odata = await oresp.json()
                    otitle = (odata.get("title") or "").strip()
                    if otitle:
                        self._debug_log(f"oEmbed fallback extracted: {otitle}")
                        return [{
                            "title": otitle,
                            "search_query": otitle,
                            "webpage_url": canonical_url,
                            "expected_duration": 0
                        }]
        except Exception as e:
            self._debug_log(f"oEmbed fallback failed: {e}")

        if soup is not None:
            if item_type in ("track", "episode"):
                links = soup.find_all("a")
                link_texts = [a.get_text().strip() for a in links if a.get_text().strip()]
                if len(link_texts) >= 2:
                    dom_title = link_texts[0]
                    dom_artist = link_texts[1]
                    disp = f"{dom_title} - {dom_artist}".strip(" -")
                    self._debug_log(f"DOM fallback extracted: {disp}")
                    return [{
                        "title": disp,
                        "search_query": disp,
                        "webpage_url": canonical_url,
                        "expected_duration": 0
                    }]

            og_title = soup.find("meta", property="og:title")
            og_desc = soup.find("meta", property="og:description")
            if og_title and og_title.get("content"):
                title = og_title["content"].strip()
                desc = og_desc.get("content", "").strip() if og_desc else ""
                q = f"{title} {desc}".strip() if desc else title
                self._debug_log(f"OpenGraph fallback extracted: {title}")
                return [{
                    "title": title,
                    "search_query": q,
                    "webpage_url": canonical_url,
                    "expected_duration": 0
                }]

        self._debug_log(f"Scraper returned empty for {url}")
        return []

    async def _resolve_apple_music(self, url: str) -> List[Dict[str, Any]]:
        if not _url_host_matches(url, ("music.apple.com",)) or not await self._is_safe_public_url(url):
            return []
        unquoted_url = urllib.parse.unquote(url)
        target_id_m = re.search(r"[?&]i=(\d+)", unquoted_url)
        target_id = target_id_m.group(1) if target_id_m else None
        country_m = re.search(r"music\.apple\.com/([a-z]{2})(?:-([a-z]{2,4}))?/", unquoted_url, re.I)
        if country_m:
            c_lang = country_m.group(1).lower()
            c_sub = (country_m.group(2) or "").lower()
            if c_lang == "zh" and c_sub in ("hant", "tw"):
                country = "tw"
            elif c_lang == "zh" and c_sub in ("hk",):
                country = "hk"
            elif c_lang == "zh" and c_sub in ("hans", "cn"):
                country = "cn"
            elif c_sub and len(c_sub) == 2:
                country = c_sub
            else:
                country = c_lang
        else:
            country = "us"
        album_m = re.search(r"/album/(?:[^/]+/)?(\d+)", unquoted_url)
        album_id = album_m.group(1) if album_m else None
        song_m = re.search(r"/song/(?:[^/]+/)?(\d+)", unquoted_url)
        song_id = song_m.group(1) if song_m else None

        lookup_single_id = song_id or (target_id if not album_id else None)
        if album_id or lookup_single_id:
            try:
                if album_id:
                    api_url = f"https://itunes.apple.com/lookup?id={album_id}&entity=song&country={country}&limit=200"
                else:
                    api_url = f"https://itunes.apple.com/lookup?id={lookup_single_id}&country={country}"
                api_status, api_raw, _ = await self._safe_get_raw(api_url, timeout=6.0)
                if api_status == 200 and api_raw:
                    api_data = json.loads(api_raw.decode("utf-8", errors="ignore"))
                    api_results = []
                    selected_idx = None
                    for item in (api_data.get("results") or []):
                        if not isinstance(item, dict) or item.get("wrapperType") != "track":
                            continue
                        t_name = str(item.get("trackName") or "").strip()
                        if not t_name:
                            continue
                        art_name = str(item.get("artistName") or "").strip()
                        dur_ms = int(item.get("trackTimeMillis") or 0)
                        dur_s = dur_ms // 1000 if dur_ms > 0 else 0
                        disp = f"{art_name} - {t_name}" if art_name else t_name
                        q = f"{art_name} {t_name}".strip() if art_name else t_name
                        api_results.append({
                            "title": disp,
                            "search_query": q,
                            "webpage_url": str(item.get("trackViewUrl") or url),
                            "expected_duration": dur_s,
                            "track_name": t_name,
                            "artist_name": art_name,
                        })
                        if not album_id and lookup_single_id:
                            return api_results
                        if album_id and target_id and selected_idx is None and str(item.get("trackId", "")) == target_id:
                            selected_idx = len(api_results) - 1
                        if len(api_results) >= 100:
                            break
                    if api_results:
                        if selected_idx is not None and 0 < selected_idx < len(api_results):
                            api_results = api_results[selected_idx:] + api_results[:selected_idx]
                        return api_results
            except Exception:
                pass

        try:
            status, raw_html, _ = await self._safe_get_raw(url, timeout=8.0)
            if status != 200 or not raw_html:
                return []
            html = raw_html.decode("utf-8", errors="ignore")
        except Exception:
            return []

        soup = await self._parse_html(html)
        results = []

        ssd_artist_by_id: Dict[str, str] = {}
        ssd_artist_by_title: Dict[str, str] = {}
        server_script = soup.find("script", id="serialized-server-data")
        parsed_server_data = None
        if server_script:
            raw_server = server_script.string or server_script.get_text() or ""
            if raw_server.strip():
                try:
                    parsed_server_data = json.loads(raw_server.strip())
                    walk_stack = [parsed_server_data]
                    while walk_stack:
                        cur = walk_stack.pop()
                        if isinstance(cur, dict):
                            art_cand = str(cur.get("artistName") or "").strip()
                            if not art_cand:
                                sub_links = cur.get("subtitleLinks")
                                if isinstance(sub_links, list) and sub_links and isinstance(sub_links[0], dict):
                                    art_cand = str(sub_links[0].get("title") or "").strip()
                            ttl_cand = str(cur.get("title") or cur.get("name") or "").strip()
                            raw_id = str(cur.get("id") or "").strip()
                            if art_cand and ttl_cand and "header" not in raw_id.lower():
                                m_tid = re.search(r"(?:^|-\s*)(\d{5,})$", raw_id)
                                if m_tid:
                                    ssd_artist_by_id.setdefault(m_tid.group(1), art_cand)
                                cd = cur.get("contentDescriptor")
                                if isinstance(cd, dict):
                                    idents = cd.get("identifiers")
                                    if isinstance(idents, dict):
                                        adam_id = str(idents.get("storeAdamID") or "").strip()
                                        if adam_id.isdigit():
                                            ssd_artist_by_id.setdefault(adam_id, art_cand)
                                dur_val = cur.get("duration")
                                if raw_id.startswith("track-lockup") or (isinstance(dur_val, (int, float)) and dur_val > 0):
                                    ssd_artist_by_title.setdefault(ttl_cand.lower(), art_cand)
                            for v in cur.values():
                                if isinstance(v, (dict, list)):
                                    walk_stack.append(v)
                        elif isinstance(cur, list):
                            for v in cur:
                                if isinstance(v, (dict, list)):
                                    walk_stack.append(v)
                except Exception:
                    parsed_server_data = None

        for s in soup.find_all("script", type=re.compile(r"application/ld\+json", re.I)):
            raw_text = s.string or s.get_text() or ""
            if not raw_text.strip():
                continue
            try:
                data = json.loads(raw_text.strip())
                items = data if isinstance(data, list) else [data]
                for node in items:
                    if not isinstance(node, dict):
                        continue
                    ntype = node.get("@type", "")

                    if ntype in ("MusicComposition", "MusicRecording"):
                        s_name = (node.get("name") or "").strip()
                        art_node = node.get("byArtist") or (node.get("audio") or {}).get("byArtist") or []
                        art_name = ""
                        if isinstance(art_node, list) and art_node and isinstance(art_node[0], dict):
                            art_name = (art_node[0].get("name") or "").strip()
                        elif isinstance(art_node, dict):
                            art_name = (art_node.get("name") or "").strip()

                        dur_s = self._parse_iso8601_duration(node.get("duration", ""))
                        isrc_val = str(node.get("isrcCode") or "").strip()
                        if s_name:
                            disp = f"{art_name} - {s_name}" if art_name else s_name
                            q = f"{art_name} {s_name}".strip() if art_name else s_name
                            entry_obj: Dict[str, Any] = {
                                "title": disp,
                                "search_query": q,
                                "webpage_url": url,
                                "expected_duration": dur_s,
                                "track_name": s_name,
                                "artist_name": art_name
                            }
                            if isrc_val:
                                entry_obj["isrc"] = isrc_val
                            return [entry_obj]

                    elif ntype in ("MusicAlbum", "MusicPlaylist"):
                        album_art_node = node.get("byArtist", [])
                        album_artist = ""
                        if isinstance(album_art_node, list) and album_art_node and isinstance(album_art_node[0], dict):
                            album_artist = (album_art_node[0].get("name") or "").strip()
                        elif isinstance(album_art_node, dict):
                            album_artist = (album_art_node.get("name") or "").strip()

                        tracks = node.get("tracks") or node.get("track") or []
                        selected_idx = None
                        album_results = []

                        for tr in tracks:
                            if not isinstance(tr, dict):
                                continue
                            tr_name = (tr.get("name") or "").strip()
                            if not tr_name:
                                continue
                            tr_url = tr.get("url") or ""
                            tr_art_node = tr.get("byArtist", [])
                            tr_art = ""
                            if isinstance(tr_art_node, list) and tr_art_node and isinstance(tr_art_node[0], dict):
                                tr_art = (tr_art_node[0].get("name") or "").strip()
                            elif isinstance(tr_art_node, dict):
                                tr_art = (tr_art_node.get("name") or "").strip()

                            tr_dur = self._parse_iso8601_duration(tr.get("duration", ""))
                            tr_isrc = str(tr.get("isrcCode") or "").strip()
                            if not tr_art:
                                tr_id = str(tr.get("id") or "").strip()
                                if not tr_id.isdigit():
                                    m_i = re.search(r"[?&]i=(\d+)", tr_url)
                                    if m_i:
                                        tr_id = m_i.group(1)
                                    else:
                                        m_u = re.search(r"/(\d+)(?:\?|$)", tr_url)
                                        tr_id = m_u.group(1) if m_u else ""
                                if tr_id:
                                    tr_art = ssd_artist_by_id.get(tr_id, "")
                                if not tr_art and tr_name:
                                    tr_art = ssd_artist_by_title.get(tr_name.lower(), "")
                            final_art = tr_art or album_artist
                            disp = f"{final_art} - {tr_name}" if final_art else tr_name
                            q = f"{final_art} {tr_name}".strip() if final_art else tr_name
                            item_obj = {
                                "title": disp,
                                "search_query": q,
                                "webpage_url": tr_url or url,
                                "expected_duration": tr_dur,
                                "track_name": tr_name,
                                "artist_name": final_art
                            }
                            if tr_isrc:
                                item_obj["isrc"] = tr_isrc

                            id_matched = bool(target_id and (
                                str(tr.get("id", "")) == target_id
                                or re.search(rf"(?:[?&]i=|/){re.escape(target_id)}(?:\D|$)", tr_url)
                            ))
                            album_results.append(item_obj)
                            if id_matched and selected_idx is None:
                                selected_idx = len(album_results) - 1

                        if album_results:
                            if selected_idx is not None and 0 < selected_idx < len(album_results):
                                album_results = album_results[selected_idx:] + album_results[:selected_idx]
                            return album_results[:100]

                    elif ntype in ("MusicGroup", "Person"):
                        group_art = (node.get("name") or "").strip()
                        tracks = node.get("tracks") or node.get("track") or []
                        group_results = []
                        for tr in tracks:
                            if not isinstance(tr, dict):
                                continue
                            tr_name = (tr.get("name") or "").strip()
                            tr_dur = self._parse_iso8601_duration(tr.get("duration", ""))
                            if tr_name:
                                disp = f"{group_art} - {tr_name}" if group_art else tr_name
                                q = f"{group_art} {tr_name}".strip() if group_art else tr_name
                                group_results.append({
                                    "title": disp,
                                    "search_query": q,
                                    "webpage_url": url,
                                    "expected_duration": tr_dur,
                                    "track_name": tr_name,
                                    "artist_name": group_art
                                })
                        if not target_id and group_results:
                            return group_results[:100]
            except Exception:
                pass

        if parsed_server_data is not None:
            try:
                s_data = parsed_server_data
                if isinstance(s_data, list):
                    first_entry = s_data[0] if s_data and isinstance(s_data[0], dict) else {}
                elif isinstance(s_data, dict):
                    data_list = s_data.get("data")
                    first_entry = data_list[0] if isinstance(data_list, list) and data_list and isinstance(data_list[0], dict) else {}
                else:
                    first_entry = {}
                sections = (first_entry.get("data") or {}).get("sections", [])

                artist_name = ""
                for sec in sections:
                    if not isinstance(sec, dict):
                        continue
                    if sec.get("kind") == "artistDetailHeader" or sec.get("itemKind") == "artistDetailHeader":
                        for it in (sec.get("items") or []):
                            if not isinstance(it, dict):
                                continue
                            artist_name = (it.get("title") or it.get("name") or "").strip()
                            if artist_name:
                                break
                    if artist_name:
                        break

                artist_tracks = []
                selected_ssd_idx = None

                def _extract_ssd_track(tr_obj: Dict[str, Any]) -> Optional[tuple]:
                    t_title = (tr_obj.get("title") or tr_obj.get("name") or "").strip()
                    if not t_title:
                        return None
                    raw_tid = str(tr_obj.get("id") or "").strip()
                    t_id = ""
                    cd = tr_obj.get("contentDescriptor")
                    if isinstance(cd, dict):
                        idents = cd.get("identifiers")
                        if isinstance(idents, dict):
                            adam_id = str(idents.get("storeAdamID") or "").strip()
                            if adam_id.isdigit():
                                t_id = adam_id
                    if not t_id:
                        m_tid = re.search(r"(?:^|-\s*)(\d{5,})$", raw_tid)
                        t_id = m_tid.group(1) if m_tid else raw_tid
                    t_artist = str(tr_obj.get("artistName") or "").strip()
                    if not t_artist:
                        sub_links = tr_obj.get("subtitleLinks") or []
                        if isinstance(sub_links, list) and sub_links and isinstance(sub_links[0], dict):
                            t_artist = str(sub_links[0].get("title") or "").strip()
                    if not t_artist:
                        t_artist = artist_name
                    raw_dur = tr_obj.get("duration")
                    dur_s = _safe_to_duration_sec(raw_dur, is_ms=isinstance(raw_dur, (int, float)) and raw_dur > 10000)
                    disp = f"{t_artist} - {t_title}" if t_artist else t_title
                    q = f"{t_artist} {t_title}".strip() if t_artist else t_title
                    item_obj: Dict[str, Any] = {
                        "title": disp,
                        "search_query": q,
                        "webpage_url": url,
                        "track_name": t_title,
                        "artist_name": t_artist,
                    }
                    if dur_s > 0:
                        item_obj["expected_duration"] = dur_s
                    return t_id, item_obj

                for sec in sections:
                    if not isinstance(sec, dict):
                        continue
                    for it in (sec.get("items") or []):
                        if not isinstance(it, dict):
                            continue
                        nested_tracks = it.get("tracks") or []
                        if nested_tracks:
                            for tr in nested_tracks:
                                if not isinstance(tr, dict):
                                    continue
                                extracted = _extract_ssd_track(tr)
                                if not extracted:
                                    continue
                                t_id, item_obj = extracted
                                if target_id and target_id == t_id:
                                    return [item_obj]
                                if item_obj not in artist_tracks:
                                    artist_tracks.append(item_obj)
                        else:
                            raw_it_id = str(it.get("id") or "")
                            if raw_it_id.startswith("track-lockup") or (
                                isinstance(it.get("duration"), (int, float)) and it.get("duration") > 0 and it.get("title")
                            ):
                                extracted = _extract_ssd_track(it)
                                if not extracted:
                                    continue
                                t_id, item_obj = extracted
                                if item_obj not in artist_tracks:
                                    if target_id and target_id == t_id and selected_ssd_idx is None:
                                        selected_ssd_idx = len(artist_tracks)
                                    artist_tracks.append(item_obj)

                if artist_tracks:
                    if selected_ssd_idx is not None and 0 < selected_ssd_idx < len(artist_tracks):
                        artist_tracks = artist_tracks[selected_ssd_idx:] + artist_tracks[:selected_ssd_idx]
                    return artist_tracks[:100]
            except Exception:
                pass

        if target_id:
            apple_title_meta = soup.find("meta", attrs={"name": "apple:title"})
            song_title = apple_title_meta.get("content", "").strip() if apple_title_meta else ""

            artist_name = ""
            artist_link = soup.find("a", href=re.compile(r"/artist/"))
            if artist_link:
                artist_name = artist_link.get_text().strip()

            og_title_meta = soup.find("meta", property="og:title")
            raw_og = og_title_meta.get("content", "").strip() if og_title_meta else ""

            if not song_title and raw_og:
                raw_og = urllib.parse.unquote(raw_og)
                m = re.search(r"^(.*?)(?:在\s*Apple\s*Music\s*上的《(.*?)》|on Apple Music.*$)", raw_og)
                if m:
                    if m.group(2):
                        artist_name = artist_name or m.group(1).strip()
                        song_title = m.group(2).strip()
                    else:
                        song_title = m.group(1).strip()

            if song_title:
                disp = f"{artist_name} - {song_title}" if artist_name else song_title
                q = f"{artist_name} {song_title}".strip() if artist_name else song_title
                return [{"title": disp, "search_query": q, "webpage_url": url}]

        song_metas = soup.find_all("meta", property="music:song")
        if not target_id and song_metas:
            artist_name = ""
            artist_link = soup.find("a", href=re.compile(r"/artist/"))
            if artist_link:
                artist_name = artist_link.get_text().strip()

            album_songs = []
            for sm in song_metas:
                s_url = sm.get("content", "").strip()
                if not s_url:
                    continue
                m = re.search(r"/song/([^/]+)/", s_url)
                slug = urllib.parse.unquote(m.group(1)) if m else ""
                clean_name = slug.replace("-", " ").title() if slug else "Track"
                disp = f"{artist_name} - {clean_name}" if artist_name else clean_name
                q = f"{artist_name} {clean_name}".strip() if artist_name else clean_name
                album_songs.append({"title": disp, "search_query": q, "webpage_url": s_url})
                if len(album_songs) >= 100:
                    break
            if album_songs:
                return album_songs

        og_title_meta = soup.find("meta", property="og:title")
        raw_og = og_title_meta.get("content", "").strip() if og_title_meta else ""
        if raw_og:
            raw_og = urllib.parse.unquote(raw_og)
            m1 = re.search(r"^(.*?)(?:在\s*Apple\s*Music\s*上的《(.*?)》|在\s*Apple\s*Music\s*上的\s*(.*?)$)", raw_og)
            m2 = re.search(r"^《(.*?)》\s*(?:by|—|-)\s*(.*?)(?:\s+on\s+Apple\s+Music|$)", raw_og, re.IGNORECASE)
            if m1:
                art = m1.group(1).strip()
                sng = (m1.group(2) or m1.group(3) or "").strip()
                return [{"title": f"{art} - {sng}" if (art and sng) else (art or sng), "search_query": f"{art} {sng}".strip(), "webpage_url": url}]
            elif m2:
                sng = m2.group(1).strip()
                art = m2.group(2).strip()
                return [{"title": f"{art} - {sng}", "search_query": f"{art} {sng}".strip(), "webpage_url": url}]
            else:
                clean = re.sub(r"(?i)\s*(?:-|—|on)\s*Apple\s*Music.*$", "", raw_og).strip()
                clean = re.sub(r"[\(\[【《『].*?[\)\]】》』]", "", clean).strip()
                return [{"title": clean, "search_query": clean, "webpage_url": url}]

        return []

    async def _resolve_bilibili(self, url: str) -> List[Dict[str, Any]]:
        target_url = url.strip()
        url_match = re.search(r"https?://[^\s]+", target_url)
        if url_match:
            target_url = url_match.group(0).rstrip("，。！？、）】」』>\"'")

        if _url_host_matches(target_url, ("b23.tv",)) and await self._is_safe_public_url(target_url):
            try:
                bili_headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
                }
                status, raw_body, final_url = await self._safe_get_raw(target_url, headers=bili_headers, timeout=5.0)
                if status == 200 and raw_body:
                    body_sample = raw_body.decode("utf-8", errors="ignore")
                    if '"code":-404' in body_sample or '"code": -404' in body_sample:
                        return []
                if _url_host_matches(final_url, ("bilibili.com", "b23.tv")):
                    target_url = final_url
            except Exception:
                pass

        bv_match = re.search(r"(BV[0-9A-Za-z]{10})", target_url)
        av_match = re.search(r"/(av\d+)", target_url, re.IGNORECASE) if not bv_match else None
        bvid = bv_match.group(1) if bv_match else (av_match.group(1) if av_match else None)
        p_match = re.search(r"[?&]p=(\d+)", target_url)
        p_suffix = f"?p={p_match.group(1)}" if p_match else ""
        if bvid:
            video_page_url = f"https://www.bilibili.com/video/{bvid}/{p_suffix}"
        else:
            video_page_url = target_url
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Referer": "https://www.bilibili.com/",
            "Accept-Encoding": "gzip",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        }

        def _parse_bili_video_data(video_data: Dict[str, Any]) -> List[Dict[str, Any]]:
            if not isinstance(video_data, dict) or not video_data:
                return []
            bvid_resolved = video_data.get("bvid") or bvid or ""
            owner_name = ((video_data.get("owner") or {}).get("name") or "").strip() or "Bilibili"
            v_title = (video_data.get("title") or "").strip()

            ugc_season = video_data.get("ugc_season") or {}
            if ugc_season and "sections" in ugc_season:
                all_eps = []
                for sec in (ugc_season.get("sections") or []):
                    for ep in (sec.get("episodes") or []):
                        ep_bvid = ep.get("bvid") or bvid_resolved
                        ep_title = (ep.get("title") or v_title or "").strip()
                        if not ep_title:
                            continue
                        ep_url = f"https://www.bilibili.com/video/{ep_bvid}/"
                        ep_arc = ep.get("arc") or {}
                        all_eps.append({
                            "title": ep_title,
                            "search_query": ep_url,
                            "id": ep_bvid,
                            "duration": int(ep_arc.get("duration") or 0),
                            "uploader": owner_name,
                            "thumbnail": ep_arc.get("pic") or video_data.get("pic") or "",
                            "webpage_url": ep_url
                        })
                if all_eps:
                    target_idx = next((i for i, item in enumerate(all_eps) if item["id"] == bvid_resolved), 0)
                    ordered_eps = all_eps[target_idx:] + all_eps[:target_idx]
                    return ordered_eps[:100]

            pages = video_data.get("pages") or []
            if len(pages) > 1 and bvid_resolved:
                all_pages = []
                for p in pages:
                    p_num = p.get("page", 1)
                    p_title = (p.get("part") or (f"{v_title} P{p_num}" if v_title else "")).strip()
                    if not p_title:
                        continue
                    p_url = f"https://www.bilibili.com/video/{bvid_resolved}/?p={p_num}"
                    all_pages.append({
                        "title": p_title,
                        "search_query": p_url,
                        "id": f"{bvid_resolved}_p{p_num}",
                        "duration": int(p.get("duration") or 0),
                        "uploader": owner_name,
                        "thumbnail": video_data.get("pic") or "",
                        "webpage_url": p_url,
                        "_p_num": p_num
                    })
                if all_pages:
                    target_p = int(p_match.group(1)) if p_match else 1
                    target_idx = next((i for i, item in enumerate(all_pages) if item.get("_p_num") == target_p), 0)
                    ordered_pages = all_pages[target_idx:] + all_pages[:target_idx]
                    for item in ordered_pages:
                        item.pop("_p_num", None)
                    return ordered_pages[:100]

            if not v_title:
                return []
            return [{
                "title": v_title,
                "search_query": video_page_url,
                "id": bvid_resolved or None,
                "duration": int(video_data.get("duration") or 0),
                "uploader": owner_name,
                "thumbnail": video_data.get("pic") or "",
                "webpage_url": video_page_url
            }]

        if bvid and bvid.startswith("BV"):
            try:
                session = await self.get_session()
                api_hdrs = {
                    "User-Agent": headers["User-Agent"],
                    "Referer": "https://www.bilibili.com/",
                    "Accept": "application/json, text/plain, */*",
                }
                async with session.get(
                    "https://api.bilibili.com/x/web-interface/view",
                    params={"bvid": bvid},
                    headers=api_hdrs,
                    timeout=aiohttp.ClientTimeout(total=5.0),
                ) as resp:
                    if resp.status == 200:
                        payload = await resp.json(content_type=None)
                        if isinstance(payload, dict) and payload.get("code") == 0:
                            parsed = _parse_bili_video_data(payload.get("data") or {})
                            if parsed:
                                return parsed
            except Exception:
                pass

        html = ""
        try:
            status, raw, _ = await self._safe_get_raw(video_page_url, headers=headers, timeout=8.0)
            if status == 200 and raw:
                if raw[:2] == b"\x1f\x8b":
                    html = gzip.decompress(raw).decode("utf-8", errors="ignore")
                else:
                    html = raw.decode("utf-8", errors="ignore")
        except Exception:
            pass

        if html:
            m = re.search(r"window\.__INITIAL_STATE__\s*=\s*\{", html)
            if m:
                try:
                    brace_idx = m.end() - 1
                    state, _ = json.JSONDecoder().raw_decode(html, brace_idx)
                    parsed = _parse_bili_video_data(state.get("videoData") or {})
                    if parsed:
                        return parsed
                except Exception:
                    pass

            try:
                soup = await self._parse_html(html)
                og_title = soup.find("meta", property="og:title")
                if og_title and og_title.get("content"):
                    t_str = re.split(r"_(?:哔哩哔哩|嗶哩嗶哩|bilibili)", og_title["content"], maxsplit=1, flags=re.IGNORECASE)[0].strip()
                    if t_str and t_str.lower() not in ("bilibili", "哔哩哔哩", "嗶哩嗶哩", "出错啦", "出錯啦"):
                        og_pic = soup.find("meta", property="og:image")
                        pic_url = og_pic.get("content", "") if og_pic else ""
                        author_meta = soup.find("meta", attrs={"name": "author"})
                        u_name = (author_meta.get("content") or "").strip() if author_meta else ""
                        return [{
                            "title": t_str,
                            "search_query": video_page_url,
                            "id": f"{bvid}_p{p_match.group(1)}" if (bvid and p_match) else bvid,
                            "duration": 0,
                            "uploader": u_name or "Bilibili",
                            "thumbnail": pic_url,
                            "webpage_url": video_page_url
                        }]
            except Exception:
                pass

        loop = asyncio.get_running_loop()
        opts = dict(self.ydl_opts_meta)
        opts.pop("proxy", None)
        opts["extract_flat"] = False
        opts["playlistend"] = 100
        opts["http_headers"] = {
            **self.headers,
            "Referer": "https://www.bilibili.com/",
            "Origin": "https://www.bilibili.com"
        }
        try:
            def _extract_bili():
                with yt_dlp.YoutubeDL(opts) as ydl:
                    return ydl.extract_info(video_page_url, download=False)

            async with self._extract_semaphore:
                info = await asyncio.wait_for(
                    loop.run_in_executor(self.executor, _extract_bili),
                    timeout=20.0,
                )
            if info:
                entries = info.get("entries")
                if entries:
                    expanded = []
                    for e in list(entries)[:100]:
                        if not isinstance(e, dict):
                            continue
                        e_url = e.get("webpage_url") or e.get("url") or ""
                        if not e_url or not str(e_url).startswith(("http://", "https://")):
                            e_id = str(e.get("id") or "").strip()
                            if e_id.startswith("BV"):
                                if "_p" in e_id:
                                    base_bv, p_num = e_id.split("_p", 1)
                                    e_url = f"https://www.bilibili.com/video/{base_bv}/?p={p_num}"
                                else:
                                    e_url = f"https://www.bilibili.com/video/{e_id}/"
                            else:
                                continue
                        e_title = (e.get("title") or "").strip() or "Bilibili Track"
                        expanded.append({
                            "title": e_title,
                            "search_query": str(e_url),
                            "id": e.get("id") or None,
                            "duration": int(e.get("duration") or 0),
                            "uploader": (e.get("uploader") or info.get("uploader") or "").strip() or "Bilibili",
                            "thumbnail": e.get("thumbnail") or info.get("thumbnail") or "",
                            "webpage_url": str(e_url),
                        })
                    if expanded:
                        return expanded
                single_id = info.get("id") or bvid
                if single_id and p_match and "_p" not in str(single_id):
                    single_id = f"{single_id}_p{p_match.group(1)}"
                return [{
                    "title": (info.get("title") or "").strip() or "Bilibili Track",
                    "search_query": video_page_url,
                    "id": single_id,
                    "duration": int(info.get("duration") or 0),
                    "uploader": (info.get("uploader") or "").strip() or "Bilibili",
                    "thumbnail": info.get("thumbnail") or "",
                    "webpage_url": video_page_url
                }]
        except Exception:
            pass

        return []

    @staticmethod
    def _is_sc_preview_format(fmt_or_info: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(fmt_or_info, dict):
            return False
        u = str(fmt_or_info.get("url") or "").lower()
        fid = str(fmt_or_info.get("format_id") or "").lower()
        return ("/preview/" in u) or ("preview" in fid)

    async def _resolve_soundcloud(self, url: str) -> List[Dict[str, Any]]:
        target_url = url.strip()
        url_match = re.search(r"https?://[^\s]+", target_url)
        if url_match:
            target_url = url_match.group(0).rstrip("，。！？、）】」』>\"'")

        if _url_host_matches(target_url, ("on.soundcloud.com",)) and await self._is_safe_public_url(target_url):
            try:
                _, _, final_url = await self._safe_get_raw(
                    target_url,
                    headers={"User-Agent": self.headers["User-Agent"]},
                    timeout=6.0,
                )
                if final_url and _url_host_matches(final_url, ("soundcloud.com", "on.soundcloud.com")):
                    target_url = final_url
            except Exception:
                pass

        try:
            parsed_u = urllib.parse.urlparse(target_url)
            host_low = (parsed_u.hostname or "").lower()
            if host_low in ("m.soundcloud.com", "www.soundcloud.com"):
                canonical_url = urllib.parse.urlunparse(parsed_u._replace(netloc="soundcloud.com"))
            else:
                canonical_url = target_url
        except Exception:
            canonical_url = target_url

        def _clean_sc_title(raw_title: str, raw_author: str) -> str:
            t = (raw_title or "").strip()
            a = (raw_author or "").strip()
            if t and a:
                suffix = f" by {a}"
                if t.lower().endswith(suffix.lower()):
                    t = t[:-len(suffix)].strip()
            return t

        def _is_preview_only(info_obj: Dict[str, Any]) -> bool:
            if self._is_sc_preview_format(info_obj):
                return True
            fmts = info_obj.get("formats") or []
            if fmts:
                has_full = any(not self._is_sc_preview_format(f) for f in fmts if f.get("url"))
                if not has_full:
                    return True
            return False

        loop = asyncio.get_running_loop()
        opts = copy.deepcopy(self.ydl_opts_meta)
        opts.pop("proxy", None)
        opts.pop("cookiefile", None)
        opts["extract_flat"] = "in_playlist"
        opts["playlistend"] = 100
        try:
            def _extract_sc():
                with yt_dlp.YoutubeDL(opts) as ydl:
                    return ydl.extract_info(canonical_url, download=False)

            async with self._extract_semaphore:
                info = await asyncio.wait_for(
                    loop.run_in_executor(self.executor, _extract_sc),
                    timeout=15.0,
                )
            if info:
                entries = info.get("entries")
                if entries is not None:
                    results: List[Dict[str, Any]] = []
                    for e in list(entries)[:100]:
                        if not e:
                            continue
                        e_url = e.get("webpage_url") or e.get("url") or ""
                        e_title = (e.get("title") or "").strip()
                        if not e_title and isinstance(e_url, str) and e_url.startswith("http") and _url_host_matches(e_url, ("soundcloud.com", "on.soundcloud.com")):
                            segs = [s for s in urllib.parse.urlparse(e_url).path.split("/") if s]
                            if segs:
                                e_title = urllib.parse.unquote(segs[-1]).replace("-", " ").strip()
                        if not e_title:
                            continue
                        e_uploader = (e.get("uploader") or e.get("channel") or "").strip()
                        e_dur = int(e.get("duration") or 0)
                        if isinstance(e_url, str) and e_url.startswith("http") and "/preview/" not in e_url.lower():
                            e_sq = e_url
                        else:
                            e_sq = f"{e_title} {e_uploader}".strip()
                        results.append({
                            "title": e_title,
                            "search_query": e_sq,
                            "id": str(e.get("id")) if e.get("id") is not None else None,
                            "duration": e_dur,
                            "expected_duration": e_dur,
                            "uploader": e_uploader or "SoundCloud",
                            "thumbnail": e.get("thumbnail") or "",
                            "webpage_url": e_url if (isinstance(e_url, str) and e_url.startswith("http")) else canonical_url,
                            "track_name": e_title,
                            "artist_name": e_uploader,
                        })
                    if results:
                        return results
                else:
                    s_title = (info.get("title") or "").strip()
                    s_uploader = (info.get("uploader") or info.get("channel") or "").strip()
                    s_dur = int(info.get("duration") or 0)
                    s_web = info.get("webpage_url") or canonical_url
                    if s_title:
                        preview_only = _is_preview_only(info)
                        sq = f"{s_title} {s_uploader}".strip() if preview_only else s_web
                        return [{
                            "title": s_title,
                            "search_query": sq,
                            "id": str(info.get("id")) if info.get("id") is not None else None,
                            "duration": s_dur,
                            "expected_duration": s_dur,
                            "uploader": s_uploader or "SoundCloud",
                            "thumbnail": info.get("thumbnail") or "",
                            "webpage_url": s_web,
                            "track_name": s_title,
                            "artist_name": s_uploader,
                        }]
        except Exception as e:
            self._debug_log(f"SoundCloud yt-dlp resolve failed for {canonical_url}: {e}")

        try:
            session = await self.get_session()
            async with session.get(
                "https://soundcloud.com/oembed",
                params={"format": "json", "url": canonical_url},
                headers={"User-Agent": self.headers["User-Agent"]},
                timeout=aiohttp.ClientTimeout(total=6.0),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict):
                        raw_author = (data.get("author_name") or "").strip()
                        title = _clean_sc_title(data.get("title") or "", raw_author)
                        if title:
                            return [{
                                "title": title,
                                "search_query": f"{title} {raw_author}".strip(),
                                "id": None,
                                "duration": 0,
                                "uploader": raw_author or "SoundCloud",
                                "thumbnail": data.get("thumbnail_url") or "",
                                "webpage_url": canonical_url,
                                "track_name": title,
                                "artist_name": raw_author,
                            }]
        except Exception:
            pass

        try:
            status, raw, _ = await self._safe_get_raw(
                canonical_url,
                headers={"User-Agent": self.headers["User-Agent"]},
                timeout=6.0,
            )
            if status == 200 and raw:
                html = gzip.decompress(raw).decode("utf-8", errors="ignore") if raw[:2] == b"\x1f\x8b" else raw.decode("utf-8", errors="ignore")
                soup = await self._parse_html(html)
                og_title = soup.find("meta", property="og:title")
                if og_title and og_title.get("content"):
                    raw_t = og_title["content"].strip()
                    raw_t = re.sub(r"\s*\|\s*Listen online.*$", "", raw_t, flags=re.IGNORECASE).strip()
                    if raw_t and raw_t.lower() not in ("soundcloud",):
                        og_pic = soup.find("meta", property="og:image")
                        artist_val = ""
                        track_val = raw_t
                        if " by " in raw_t:
                            t_part, a_part = raw_t.rsplit(" by ", 1)
                            if t_part.strip() and a_part.strip():
                                track_val, artist_val = t_part.strip(), a_part.strip()
                        return [{
                            "title": track_val,
                            "search_query": f"{track_val} {artist_val}".strip(),
                            "id": None,
                            "duration": 0,
                            "uploader": artist_val or "SoundCloud",
                            "thumbnail": og_pic.get("content", "") if og_pic else "",
                            "webpage_url": canonical_url,
                            "track_name": track_val,
                            "artist_name": artist_val,
                        }]
        except Exception:
            pass

        try:
            parsed_u = urllib.parse.urlparse(canonical_url)
            parts = [urllib.parse.unquote(p) for p in parsed_u.path.split("/") if p]
            if len(parts) >= 2 and parts[1].lower() not in ("sets", "likes", "reposts", "tracks", "albums"):
                artist_slug = parts[0].replace("-", " ").strip()
                track_slug = re.sub(r"[-_]+", " ", parts[1]).strip()
                if track_slug:
                    return [{
                        "title": track_slug,
                        "search_query": f"{track_slug} {artist_slug}".strip(),
                        "id": None,
                        "duration": 0,
                        "uploader": artist_slug or "SoundCloud",
                        "thumbnail": "",
                        "webpage_url": canonical_url,
                        "track_name": track_slug,
                        "artist_name": artist_slug,
                    }]
        except Exception:
            pass

        return []

    @staticmethod
    def _kw_hit(kw: str, text: str) -> bool:
        if not kw or not text:
            return False
        if re.search(r"[\u4e00-\u9fff]", kw):
            return kw in text
        return re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", text) is not None

    @classmethod
    def clean_for_search(cls, t: str) -> str:
        if not t:
            return ""
        norm = unicodedata.normalize("NFKC", str(t))
        norm = re.sub(r"\s*[\(\[（【](feat|ft|with)\.?[^\)\]）】]*[\)\]）】]", "", norm, flags=re.I)
        norm = re.sub(r"\s*[\(\[（【](official\s*(music\s*video|mv|audio|video|lyric\s*video|lyrics)?|mv|audio|lyrics?|full\s*song|hq|hd|4k)[^\)\]）】]*[\)\]）】]", "", norm, flags=re.I)
        norm = re.sub(r"\s*-\s*(\d{4}\s*)?(remaster(ed)?|radio edit|single version|mono|stereo|album version).*$", "", norm, flags=re.I)
        norm = re.sub(r"\s+", " ", norm).strip()
        return norm

    @classmethod
    def _normalize_cjk(cls, text: str) -> str:
        if not text:
            return ""
        return _normalize_cjk_cached(str(text))

    @classmethod
    def _clean_title_for_comparison(cls, title: str) -> str:
        if not title:
            return ""
        if title.startswith("http://") or title.startswith("https://"):
            return ""
        t = cls._normalize_cjk(title)
        t = re.sub(r"[()\[\]【】《》『』〈〉「」|/—\-_]+", " ", t)
        t = re.sub(r"(?i)\b(official\s*(music\s*video|mv|audio|video|lyric\s*video|lyrics)?|full\s*(ver|version|song)|mv|hd|hq|4k|1080p|audio|lyrics?)\b", " ", t)
        t = re.sub(r"\s+", " ", t).strip()
        return t

    @classmethod
    def _text_match_ratio(cls, needle_clean: str, haystack_clean: str) -> float:
        if not needle_clean or not haystack_clean:
            return 0.0
        if needle_clean in haystack_clean:
            return 1.0
        cjk_chars = re.findall(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", needle_clean)
        latin_all = re.findall(r"[a-z0-9]+", needle_clean)
        latin_words = [w for w in latin_all if len(w) > 1] or latin_all
        total = len(cjk_chars) + len(latin_words)
        if total == 0:
            return 1.0 if needle_clean in haystack_clean else 0.0
        matched = sum(1 for ch in cjk_chars if ch in haystack_clean)
        hay_words = set(re.findall(r"[a-z0-9]+", haystack_clean))
        for w in latin_words:
            if w in hay_words or (len(w) >= 3 and w in haystack_clean):
                matched += 1
        return matched / total

    def _score_music_candidate(
        self,
        title: str,
        uploader: str,
        query: str = "",
        duration: int = 0,
        view_count: int = 0,
        expected_duration: int = 0,
        track_name: str = "",
        artist_name: str = "",
        is_ytm: bool = False,
        artwork_url: str = "",
        rank_index: int = -1,
    ) -> int:
        score = 0
        t = self._normalize_cjk(title)
        u = self._normalize_cjk(uploader)
        u_base = re.sub(r"\s*-\s*topic\s*$", "", u).strip()
        u_clean = self._clean_title_for_comparison(u_base) or u_base
        q = self._normalize_cjk(query).strip() if query else ""
        combined_q = f"{q} {self._normalize_cjk(track_name)} {self._normalize_cjk(artist_name)}".strip()

        clean_q = self._clean_title_for_comparison(q)
        clean_t = self._clean_title_for_comparison(title) or self._normalize_cjk(title)

        def _valid_token(tok: str) -> bool:
            return len(tok) > 1 or bool(re.search(r"[\u4e00-\u9fff]", tok))

        def _part_matches(part_clean: str, target_clean: str) -> bool:
            if not part_clean or not target_clean:
                return False
            if self._text_match_ratio(part_clean, target_clean) >= 0.6:
                return True
            for w in part_clean.split():
                if len(w) >= 3 or bool(re.search(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", w)):
                    if self._kw_hit(w, target_clean):
                        return True
            return False

        if track_name:
            clean_track = self._clean_title_for_comparison(track_name) or self._normalize_cjk(track_name)
            clean_artist = self._clean_title_for_comparison(artist_name) or self._normalize_cjk(artist_name)
            title_ratio = self._text_match_ratio(clean_track, clean_t)
            if title_ratio < 0.5:
                return -25000
            score += int(title_ratio * 5500)
            if clean_track and clean_track == clean_t:
                score += 2500
            if clean_artist:
                base_artist = self._clean_title_for_comparison(self._strip_artist_alias(artist_name))
                art_in_u = self._text_match_ratio(clean_artist, u_clean)
                art_in_t = self._text_match_ratio(clean_artist, clean_t)
                if base_artist and base_artist != clean_artist:
                    art_in_u = max(art_in_u, self._text_match_ratio(base_artist, u_clean))
                    art_in_t = max(art_in_t, self._text_match_ratio(base_artist, clean_t))
                if art_in_u < 0.6 and any(sep in artist_name for sep in (",", "、", "&", "/")):
                    for seg in re.split(r"\s*(?:,|、|&|/)\s*", self._strip_artist_alias(artist_name)):
                        seg = seg.strip()
                        if len(seg) >= 3:
                            seg_clean = self._clean_title_for_comparison(seg)
                            if seg_clean and self._text_match_ratio(seg_clean, u_clean) >= 0.8:
                                art_in_u = max(art_in_u, 1.0)
                                break
                if art_in_u >= 0.6:
                    score += 5500
                elif art_in_t >= 0.6:
                    score += 1500
                else:
                    score -= 6000
        else:
            q_parts = [p.strip() for p in re.split(r"\s+[-—|]\s+|\s*[—|]\s*", q) if p.strip()]
            if len(q_parts) < 2:
                q_parts = [p.strip() for p in re.split(r"\s*/\s*", q) if p.strip()]

            if len(q_parts) >= 2:
                p0 = self._clean_title_for_comparison(q_parts[0])
                p1 = self._clean_title_for_comparison(q_parts[1])

                p0_in_t = _part_matches(p0, clean_t)
                p1_in_t = _part_matches(p1, clean_t)
                p0_in_u = _part_matches(p0, u_clean)
                p1_in_u = _part_matches(p1, u_clean)

                if p0_in_t and (p1_in_t or p1_in_u):
                    score += 4000
                    if p1_in_u:
                        score += 4500
                    if p0 and p0 == clean_t:
                        score += 1200
                elif p1_in_t and (p0_in_t or p0_in_u):
                    score += 4000
                    if p0_in_u:
                        score += 4500
                    if p1 and p1 == clean_t:
                        score += 1200
                elif p0_in_t or p1_in_t:
                    score += 1500
                else:
                    return -20000
            else:
                ratio = self._text_match_ratio(clean_q, f"{clean_t} {u_clean}".strip())
                if clean_q and ratio < 0.35:
                    return -15000
                score += int(ratio * 3000)

                q_tokens = [w for w in clean_q.split() if _valid_token(w)]
                if len(q_tokens) >= 2:
                    t_matched = [tok for tok in q_tokens if self._text_match_ratio(tok, clean_t) >= 0.6]
                    u_matched = [tok for tok in q_tokens if len(tok) >= 2 and self._text_match_ratio(tok, u_clean) >= 0.6]
                    if t_matched and u_matched:
                        score += 5500
                        if clean_t in t_matched:
                            score += 1000
                elif clean_q and clean_t:
                    if clean_q == clean_t:
                        score += 5000
                    elif len(clean_q) <= 2 and len(clean_t) >= len(clean_q) + 3:
                        score -= 1500

        is_official_art = bool(artwork_url and "lh3.googleusercontent.com" in artwork_url.lower())
        is_topic = (" - topic" in u or u.endswith(" topic"))
        is_vevo = ("vevo" in u)
        official_label_kws = [
            "official", "官方", "公式", "records", "唱片", "entertainment", "娛樂", "工作室",
            "sony", "索尼", "universal", "環球", "warner", "華納", "avex", "愛貝克思",
            "king records", "lantis", "jyp", "hybe", "smtown", "bighit", "yg entertainment",
            "滾石", "相信音樂", "華研", "杰威爾", "福茂", "海蝶", "種子", "添翼", "顏社",
            "角頭", "摩登天空", "亞神", "豐華", "him international", "binmusic", "rock records",
            "jvr music", "linfair"
        ]
        is_official_label = any(self._normalize_cjk(k) in u for k in official_label_kws)
        is_official_source = is_topic or is_vevo or is_official_label or is_official_art

        if is_ytm:
            score += 4500
        if is_official_art:
            score += 3000
        if is_topic:
            score += 5500
        elif is_vevo:
            score += 4500
        elif is_official_label:
            score += 3500
        elif any(k in u for k in ("music", "音樂", "音乐")):
            score += 500

        if rank_index >= 0:
            score += max(0, 600 - rank_index * 100)

        if any(self._normalize_cjk(k) in t for k in ["official audio", "official track", "官方音源", "官方音檔"]):
            score += 3000
        elif any(self._normalize_cjk(k) in t for k in ["official lyric", "official lyrics", "官方歌詞"]):
            score += 2400
        elif any(self._normalize_cjk(k) in t for k in ["official music video", "official mv", "官方mv", "官方完整版"]):
            score += 2200
        elif any(k in t for k in ["studio version", "album version", "original version"]):
            score += 1800

        unofficial_lyric_kws = [
            "歌詞", "歌詞版", "歌詞同步", "lyrics", "lyric", "字幕", "拼音", "粵拼", "羅馬拼音", "空耳"
        ]
        has_official_in_title = any(self._normalize_cjk(k) in t for k in ["official", "官方", "公式"])
        if not is_official_source and not has_official_in_title:
            if any(
                self._kw_hit(self._normalize_cjk(lk), t)
                and not self._kw_hit(self._normalize_cjk(lk), combined_q)
                for lk in unofficial_lyric_kws
            ):
                score -= 8000

        if view_count >= 1_000_000:
            score += 2500
        elif view_count >= 500_000:
            score += 1800
        elif view_count >= 100_000:
            score += 1200
        elif view_count >= 10_000:
            score += 400

        remix_words = [
            "remix", "mix", "8d", "slowed", "reverb", "speed up", "sped up",
            "nightcore", "mashup", "dj", "bass boosted", "trap", "lofi", "lo-fi", "edit"
        ]
        for rk in remix_words:
            if self._kw_hit(rk, t) and not self._kw_hit(rk, combined_q):
                score -= 50000

        cover_keywords = [
            "cover", "guitar cover", "piano cover", "drum cover", "dance cover",
            "acoustic cover", "karaoke", "flip"
        ]
        for ck in cover_keywords:
            if self._kw_hit(ck, t) and not self._kw_hit(ck, combined_q):
                score -= 50000

        spam_keywords = [
            "reaction", "instrumental", "bgm", "podcast", "review",
            "\u7d55\u7f8e\u7684\u756b\u9762", "\u597d\u807d\u7684\u65cb\u5f8b", "\u7d55\u7f8e",
            "\u4e2d\u5b57", "\u7e41\u4e2d", "\u52d5\u614b\u6b4c\u8a5e", "\u526a\u8f2f",
            "\u89e3\u8aaa", "\u96fb\u5f71\u7247\u6bb5", "\u96fb\u8996\u5287", "\u53cd\u61c9",
            "\u7d14\u4eab", "\u7d14\u97f3\u6a02", "\u4f34\u594f", "\u5408\u96c6",
            "\u76e4\u9ede", "\u7cbe\u9078", "\u7ffb\u5531", "\u6539\u7de8",
            "\u65e5\u63a8", "\u6b4c\u55ae", "\u6b4c\u5355", "\u7cbe\u9009", "\u5408\u8f91",
            "\u65e0\u635f", "\u79c1\u85cf", "lawpj", "1 hour", "10 hours", "loop",
            "compilation", "greatest hits", "full album", "album mix", "\u4e32\u71d2", "\u4e32\u70e7"
        ]
        for sk in spam_keywords:
            norm_sk = self._normalize_cjk(sk)
            if self._kw_hit(norm_sk, t) and not self._kw_hit(norm_sk, combined_q):
                score -= 60000

        live_keywords = [
            "live", "concert", "fancam", "現場", "演唱會", "音樂節", "音樂祭",
            "金音獎", "金曲獎", "大團誕生", "live house", "live session", "unplugged",
            "stage", "純享版"
        ]
        for lk in live_keywords:
            norm_lk = self._normalize_cjk(lk)
            if self._kw_hit(norm_lk, t) and not self._kw_hit(norm_lk, combined_q):
                score -= 6000

        if expected_duration > 0 and duration > 0:
            d = abs(duration - expected_duration)
            if d <= 3:
                score += 5000
            elif d <= 8:
                score += 2500
            elif d > 60:
                score -= 20000
            elif d > 25:
                score -= 8000
            elif d > 15:
                score -= 3000
        elif 90 <= duration <= 480:
            score += 200
        elif 481 <= duration <= 600:
            score += 50
        elif duration > 720 or (0 < duration < 45):
            score -= 5000

        return score

    async def _fetch_youtube_api_videos(self, video_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        if not self.youtube_api_key or not video_ids:
            return {}
        seen = set()
        clean_ids: List[str] = []
        for raw_id in video_ids:
            vid = str(raw_id or "").strip()
            if re.match(r"^[0-9A-Za-z_-]{11}$", vid) and vid not in seen:
                seen.add(vid)
                clean_ids.append(vid)
        if not clean_ids:
            return {}
        results: Dict[str, Dict[str, Any]] = {}
        session = await self.get_session()
        for i in range(0, len(clean_ids), 50):
            chunk = clean_ids[i:i + 50]
            try:
                async with session.get(
                    "https://www.googleapis.com/youtube/v3/videos",
                    params={
                        "part": "snippet,contentDetails",
                        "id": ",".join(chunk),
                        "key": self.youtube_api_key,
                    },
                    timeout=aiohttp.ClientTimeout(total=6),
                ) as resp:
                    if resp.status != 200:
                        self._debug_log(f"YouTube API videos.list HTTP {resp.status}")
                        continue
                    data = await resp.json()
                    for item in data.get("items") or []:
                        vid = item.get("id") or ""
                        if not vid:
                            continue
                        snippet = item.get("snippet") or {}
                        content = item.get("contentDetails") or {}
                        title = (snippet.get("title") or "").strip()
                        if not title or title in ("Private video", "Deleted video"):
                            continue
                        channel = (snippet.get("channelTitle") or "YouTube").strip()
                        dur_sec = self._parse_iso8601_duration(content.get("duration") or "")
                        thumbs = snippet.get("thumbnails") or {}
                        thumb = (
                            (thumbs.get("high") or {}).get("url")
                            or (thumbs.get("medium") or {}).get("url")
                            or (thumbs.get("default") or {}).get("url")
                            or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                        )
                        url = f"https://www.youtube.com/watch?v={vid}"
                        results[vid] = {
                            "id": vid,
                            "title": title,
                            "uploader": channel,
                            "duration": dur_sec,
                            "thumbnail": thumb,
                            "webpage_url": url,
                            "search_query": url,
                        }
            except Exception as e:
                self._debug_log(f"YouTube API videos.list failed: {e}")
        return results

    async def _resolve_youtube_api_playlist(self, playlist_id: str, max_items: int = 200) -> List[Dict[str, Any]]:
        if not self.youtube_api_key or not playlist_id:
            return []
        session = await self.get_session()
        snippets: List[tuple[str, Dict[str, Any]]] = []
        ordered_ids: List[str] = []
        page_token: Optional[str] = None
        while len(ordered_ids) < max_items:
            params: Dict[str, Any] = {
                "part": "snippet,contentDetails",
                "playlistId": playlist_id,
                "maxResults": min(50, max_items - len(ordered_ids)),
                "key": self.youtube_api_key,
            }
            if page_token:
                params["pageToken"] = page_token
            try:
                async with session.get(
                    "https://www.googleapis.com/youtube/v3/playlistItems",
                    params=params,
                    timeout=aiohttp.ClientTimeout(total=6),
                ) as resp:
                    if resp.status != 200:
                        self._debug_log(f"YouTube API playlistItems.list HTTP {resp.status} for {playlist_id}")
                        break
                    data = await resp.json()
            except Exception as e:
                self._debug_log(f"YouTube API playlistItems.list failed for {playlist_id}: {e}")
                break
            items = data.get("items") or []
            if not items:
                break
            for item in items:
                snippet = item.get("snippet") or {}
                content = item.get("contentDetails") or {}
                title = (snippet.get("title") or "").strip()
                vid = (content.get("videoId") or (snippet.get("resourceId") or {}).get("videoId") or "").strip()
                if not vid or not re.match(r"^[0-9A-Za-z_-]{11}$", vid):
                    continue
                if title in ("Private video", "Deleted video"):
                    continue
                ordered_ids.append(vid)
                snippets.append((vid, snippet))
                if len(ordered_ids) >= max_items:
                    break
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        if not ordered_ids:
            return []
        details = await self._fetch_youtube_api_videos(ordered_ids)
        tracks: List[Dict[str, Any]] = []
        for vid, snippet in snippets:
            if vid in details:
                tracks.append(details[vid])
                continue
            title = (snippet.get("title") or "").strip()
            if not title or title in ("Private video", "Deleted video"):
                continue
            thumbs = snippet.get("thumbnails") or {}
            thumb = (
                (thumbs.get("high") or {}).get("url")
                or (thumbs.get("medium") or {}).get("url")
                or (thumbs.get("default") or {}).get("url")
                or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
            )
            url = f"https://www.youtube.com/watch?v={vid}"
            tracks.append({
                "id": vid,
                "title": title,
                "uploader": (snippet.get("videoOwnerChannelTitle") or snippet.get("channelTitle") or "YouTube").strip(),
                "duration": 0,
                "thumbnail": thumb,
                "webpage_url": url,
                "search_query": url,
            })
        return tracks

    async def _resolve_youtube_api_video(self, video_id: str) -> Optional[Dict[str, Any]]:
        if not self.youtube_api_key or not video_id:
            return None
        details = await self._fetch_youtube_api_videos([video_id])
        return details.get(video_id)

    async def _resolve_raw_search(self, query: str, expected_duration: int = 0, preload_stream: bool = True) -> List[Dict[str, Any]]:
        loop = asyncio.get_running_loop()
        is_url = query.startswith(("http://", "https://"))
        if is_url and not await self._is_safe_public_url(query):
            return []
        is_bili = _url_host_matches(query, ("bilibili.com", "b23.tv"))
        use_yt_proxy = bool(self.yt_proxy and (not is_url or self._is_youtube_target(query)))
        opts = dict(self.ydl_opts_meta)
        if not use_yt_proxy:
            opts.pop("proxy", None)

        if is_bili:
            opts["http_headers"] = {
                **self.headers,
                "Referer": "https://www.bilibili.com/",
                "Origin": "https://www.bilibili.com"
            }

        def _run_extract_with_ydl(ydl_opts, t_query):
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                return ydl.extract_info(t_query, download=False)

        def _extract_initial(target_query, custom_playlistend: Optional[int] = None):
            if is_bili:
                try:
                    return _run_extract_with_ydl(opts, target_query), ""
                except Exception:
                    return None, ""
            if self.yt_proxy and not use_yt_proxy:
                non_yt_opts = copy.deepcopy(opts)
                cap_logger = _YtdlCaptureLogger()
                non_yt_opts["logger"] = cap_logger
                if custom_playlistend is not None:
                    non_yt_opts["playlistend"] = custom_playlistend
                try:
                    res_info = _run_extract_with_ydl(non_yt_opts, target_query)
                    if res_info is None and cap_logger.errors:
                        raise yt_dlp.utils.DownloadError(" | ".join(cap_logger.errors))
                    return res_info, ""
                except Exception as ex:
                    return None, (str(ex) + " " + " ".join(cap_logger.errors)).lower()
            ydl_inst = self._acquire_ydl_meta()
            cap_logger = _YtdlCaptureLogger()
            old_logger = ydl_inst.params.get("logger")
            old_playlistend = ydl_inst.params.get("playlistend")
            ydl_inst.params["logger"] = cap_logger
            if custom_playlistend is not None:
                ydl_inst.params["playlistend"] = custom_playlistend
            try:
                res_info = ydl_inst.extract_info(target_query, download=False)
                if res_info is None and cap_logger.errors:
                    raise yt_dlp.utils.DownloadError(" | ".join(cap_logger.errors))
                return res_info, ""
            except Exception as ex:
                err_msg = (str(ex) + " " + " ".join(cap_logger.errors)).lower()
                return None, err_msg
            finally:
                ydl_inst.params["logger"] = old_logger
                ydl_inst.params["playlistend"] = old_playlistend
                self._release_ydl_meta(ydl_inst)

        async def _safe_extract(target_query: str, custom_playlistend: Optional[int] = None):
            deadline = time.monotonic() + 25.0

            async def _run_step(fn):
                rem = deadline - time.monotonic()
                if rem <= 1.0:
                    return None
                async with self._extract_semaphore:
                    return await asyncio.wait_for(loop.run_in_executor(self.executor, fn), timeout=rem)

            try:
                had_cookie = self._has_active_cookies()
                res_info, err_msg = await _run_step(lambda: _extract_initial(target_query, custom_playlistend))
                if res_info is not None:
                    return res_info
                is_bot_or_limit = self._is_yt_bot_or_rate_limit(err_msg)
                if is_bot_or_limit and had_cookie:
                    self._cookie_rate_limited_until = time.time() + 1800
                    self._emit_bot_alert("YouTube bot/rate-limit triggered. Falling back to cookieless extraction; check cookies.txt.")
                if not is_bili and had_cookie:
                    retry_opts = copy.deepcopy(self.ydl_opts_meta)
                    retry_opts.pop("cookiefile", None)
                    if not use_yt_proxy:
                        retry_opts.pop("proxy", None)
                    if custom_playlistend is not None:
                        retry_opts["playlistend"] = custom_playlistend
                    retry_opts["source_address"] = "0.0.0.0"
                    retry_opts["extractor_args"] = self._build_youtube_extractor_args({
                        "player_client": ["android", "ios", "mweb", "web"]
                    })
                    try:
                        res_cookieless = await _run_step(lambda: _run_extract_with_ydl(retry_opts, target_query))
                        if res_cookieless is not None:
                            return res_cookieless
                    except Exception:
                        pass
                if not is_bili and ("confirm your age" in err_msg or "sign in" in err_msg or "format is not available" in err_msg or "requested format" in err_msg):
                    tv_opts = copy.deepcopy(opts)
                    tv_opts.pop("cookiefile", None)
                    if not use_yt_proxy:
                        tv_opts.pop("proxy", None)
                    if custom_playlistend is not None:
                        tv_opts["playlistend"] = custom_playlistend
                    tv_opts["source_address"] = "0.0.0.0"
                    tv_opts["format"] = "bestaudio/ba/best[height<=720]/best/b"
                    tv_opts["extractor_args"] = self._build_youtube_extractor_args({
                        "player_client": ["tv_embedded", "tv", "android"]
                    })
                    try:
                        return await _run_step(lambda: _run_extract_with_ydl(tv_opts, target_query))
                    except Exception:
                        return None
                return None
            except Exception:
                return None

        is_yt_mix = is_url and bool(re.search(r"[?&]list=(?:RD|UL)[0-9A-Za-z_-]+", query))
        target_playlistend = 25 if is_yt_mix else None
        if is_yt_mix:
            opts["playlistend"] = 25

        try:
            if is_url:
                if self.youtube_api_key and not is_yt_mix and _url_host_matches(query, ("youtube.com", "youtu.be")):
                    pl_match = re.search(r"[?&]list=([A-Za-z0-9_-]{10,})", query)
                    if pl_match and not pl_match.group(1).startswith(("RD", "UL")):
                        try:
                            api_tracks = await self._resolve_youtube_api_playlist(pl_match.group(1))
                            if api_tracks:
                                self._debug_log(f"YouTube API playlist success: {len(api_tracks)} items")
                                return api_tracks
                        except Exception as e:
                            self._debug_log(f"YouTube API playlist error: {e}")
                if preload_stream and not re.search(r"[?&]list=", query):
                    self._spawn_bg_task(self.get_live_stream(query))
                info = await _safe_extract(query, target_playlistend)
                if not info or ("entries" in info and not any(info.get("entries") or [])):
                    v_match = _YT_VIDEO_ID_RE.search(query)
                    if v_match:
                        single_url = f"https://www.youtube.com/watch?v={v_match.group(1)}"
                        if single_url != query:
                            info = await _safe_extract(single_url, target_playlistend)
            else:
                opts["playlistend"] = 8
                search_q = self.clean_for_search(query) or query
                search_target = f"ytsearch8:{search_q}"
                info = await _safe_extract(search_target, 8)

            if not info:
                if is_url and _url_host_matches(query, ("youtube.com", "youtu.be")):
                    v_match = _YT_VIDEO_ID_RE.search(query)
                    if self.youtube_api_key and v_match:
                        try:
                            api_vid = await self._resolve_youtube_api_video(v_match.group(1))
                            if api_vid:
                                return [api_vid]
                        except Exception as e:
                            self._debug_log(f"YouTube API video fallback error: {e}")
                    fallback_title = await self._fetch_title_from_oembed(query)
                    if fallback_title:
                        vid_id = v_match.group(1) if v_match else None
                        return [{
                            "title": fallback_title,
                            "search_query": query,
                            "id": vid_id,
                            "duration": 0,
                            "uploader": "YouTube",
                            "thumbnail": f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg" if vid_id else "",
                            "webpage_url": query
                        }]
                return []

            entries = [e for e in info.get("entries", [info]) if e]
            if not entries:
                return []

            if not is_url and len(entries) > 1:
                ranked = sorted(
                    entries,
                    key=lambda x: self._score_music_candidate(
                        x.get("title", ""),
                        x.get("uploader") or x.get("channel") or "",
                        query=query,
                        duration=int(x.get("duration") or 0),
                        view_count=int(x.get("view_count") or 0),
                        expected_duration=expected_duration
                    ),
                    reverse=True
                )
                if ranked and self._score_music_candidate(
                    ranked[0].get("title", ""),
                    ranked[0].get("uploader") or ranked[0].get("channel") or "",
                    query=query,
                    duration=int(ranked[0].get("duration") or 0),
                    view_count=int(ranked[0].get("view_count") or 0),
                    expected_duration=expected_duration
                ) < 0:
                    search_q = self.clean_for_search(query) or query
                    retry_targets = [
                        f"ytsearch8:{search_q} official audio",
                        f"ytsearch8:{search_q} topic"
                    ]
                    for r_tgt in retry_targets:
                        retry_info = await _safe_extract(r_tgt)
                        if retry_info and retry_info.get("entries"):
                            retry_entries = [e for e in retry_info["entries"] if e]
                            if retry_entries:
                                ranked_retry = sorted(
                                    retry_entries,
                                    key=lambda x: self._score_music_candidate(
                                        x.get("title", ""),
                                        x.get("uploader") or x.get("channel") or "",
                                        query=query,
                                        duration=int(x.get("duration") or 0),
                                        view_count=int(x.get("view_count") or 0),
                                        expected_duration=expected_duration
                                    ),
                                    reverse=True
                                )
                                if ranked_retry and self._score_music_candidate(
                                    ranked_retry[0].get("title", ""),
                                    ranked_retry[0].get("uploader") or ranked_retry[0].get("channel") or "",
                                    query=query,
                                    duration=int(ranked_retry[0].get("duration") or 0),
                                    view_count=int(ranked_retry[0].get("view_count") or 0),
                                    expected_duration=expected_duration
                                ) > self._score_music_candidate(
                                    ranked[0].get("title", ""),
                                    ranked[0].get("uploader") or ranked[0].get("channel") or "",
                                    query=query,
                                    duration=int(ranked[0].get("duration") or 0),
                                    view_count=int(ranked[0].get("view_count") or 0),
                                    expected_duration=expected_duration
                                ):
                                    ranked = ranked_retry
                                    break
                chosen = ranked[0]
                vid_id = chosen.get("id", "")
                final_target = f"https://www.youtube.com/watch?v={vid_id}" if re.match(r"^[0-9A-Za-z_-]{11}$", str(vid_id)) else (chosen.get("webpage_url") or chosen.get("url") or query)
                if preload_stream:
                    self._spawn_bg_task(self.get_live_stream(final_target))
                return [{
                    "title": chosen.get("title", query),
                    "search_query": final_target,
                    "id": vid_id if re.match(r"^[0-9A-Za-z_-]{11}$", str(vid_id)) else None,
                    "duration": int(chosen.get("duration") or 0),
                    "uploader": chosen.get("uploader") or chosen.get("channel") or "Unknown",
                    "thumbnail": chosen.get("thumbnail") or "",
                    "webpage_url": final_target
                }]

            if is_url and len(entries) > 1:
                target_idx = None
                v_m = re.search(r"[?&]v=([0-9A-Za-z_-]{11})", query)
                if v_m:
                    target_vid = v_m.group(1)
                    target_idx = next((i for i, item in enumerate(entries) if item.get("id") == target_vid), None)
                if target_idx is None:
                    idx_m = re.search(r"[?&]index=(\d+)", query)
                    if idx_m:
                        val = int(idx_m.group(1)) - 1
                        if 0 <= val < len(entries):
                            target_idx = val
                if target_idx is None:
                    p_m = re.search(r"[?&]p=(\d+)", query)
                    if p_m:
                        val = int(p_m.group(1)) - 1
                        if 0 <= val < len(entries):
                            target_idx = val
                if target_idx is not None and target_idx > 0:
                    entries = entries[target_idx:] + entries[:target_idx]

            results = []
            info_extractor = str(info.get("extractor_key") or info.get("extractor") or "").lower()
            for item in entries[:100]:
                vid_id = str(item.get("id") or "")
                web_url = item.get("webpage_url") or item.get("url") or query
                item_ie = str(item.get("ie_key") or item.get("extractor_key") or info_extractor).lower()
                is_yt_entry = (
                    (not is_bili)
                    and bool(vid_id)
                    and bool(re.match(r"^[0-9A-Za-z_-]{11}$", vid_id))
                    and (
                        item_ie.startswith("youtube")
                        or _url_host_matches(str(web_url), ("youtube.com", "youtu.be"))
                        or (not is_url)
                    )
                )

                if is_bili:
                    target = web_url if str(web_url).startswith(("http://", "https://")) else f"https://www.bilibili.com/video/{vid_id}"
                elif is_yt_entry:
                    target = f"https://www.youtube.com/watch?v={vid_id}"
                else:
                    target = web_url

                results.append({
                    "title": item.get("title", "Unknown"),
                    "search_query": target,
                    "id": vid_id if is_yt_entry else None,
                    "duration": int(item.get("duration") or 0),
                    "uploader": item.get("uploader", "Unknown"),
                    "thumbnail": item.get("thumbnail") or "",
                    "webpage_url": target
                })
            return results
        except Exception as e:
            err_str = str(e).lower()
            if self._is_yt_bot_or_rate_limit(err_str):
                self._emit_bot_alert("YouTube bot detection triggered (Sign in to confirm you're not a bot). Cookies may be missing or expired in cookies.txt.")
            return []

    def get_cached_sponsorblock_offset(self, video_id: str) -> Optional[float]:
        key = str(video_id or "")
        val = self._sponsorblock_cache.get(key)
        if val is None:
            return None
        if isinstance(val, tuple) and len(val) == 2:
            ts, off = val
            if (time.time() - float(ts)) > 86400.0:
                self._sponsorblock_cache.pop(key, None)
                return None
            return float(off)
        return float(val)

    async def _fetch_sponsorblock_offset(self, video_id: str) -> float:
        if not video_id or not re.match(r"^[0-9A-Za-z_-]{11}$", str(video_id)):
            return 0.0
        cached = self.get_cached_sponsorblock_offset(video_id)
        if cached is not None:
            return cached

        url = f"https://sponsor.ajay.app/api/skipSegments?videoID={video_id}&categories=[\"music_offtopic\",\"intro\",\"preview\",\"filler\"]"
        offset = 0.0
        should_cache = False
        try:
            session = await self.get_session()
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=0.8)) as resp:
                if resp.status == 200:
                    should_cache = True
                    segments = await resp.json()
                    sorted_segs = sorted(
                        [s.get("segment", []) for s in segments if len(s.get("segment", [])) == 2],
                        key=lambda x: x[0]
                    )
                    curr_pos = 0.0
                    for start, end in sorted_segs:
                        if start <= (curr_pos + 6.0) and end > curr_pos:
                            curr_pos = float(end)
                    if curr_pos >= 3.0:
                        offset = curr_pos
                elif resp.status == 404:
                    should_cache = True
        except Exception:
            pass

        if should_cache:
            if len(self._sponsorblock_cache) > 2000:
                self._sponsorblock_cache.popitem(last=False)
            self._sponsorblock_cache[video_id] = (time.time(), offset)
        return offset

    async def get_youtube_direct_stream(
        self,
        target_url: str,
        force_refresh: bool = False,
        prefer_alt_client: bool = False,
        force_pot_client: bool = False,
    ) -> Optional[Dict[str, Any]]:
        clean_target = (target_url or "").strip()
        if not clean_target:
            return None
        if clean_target.startswith(("http://", "https://")) and not await self._is_safe_public_url(clean_target):
            return None
        v_match = re.search(r"(?:v=|youtu\.be/|/(?:shorts|embed|live)/)([0-9A-Za-z_-]{11})(?![0-9A-Za-z_-])", clean_target)
        vid_id = v_match.group(1) if v_match else None
        if vid_id:
            clean_target = f"https://www.youtube.com/watch?v={vid_id}"

        cache_key = f"direct_yt:{clean_target}"
        flight_key = f"{cache_key}:alt={int(prefer_alt_client)}:pot={int(force_pot_client)}"
        now = time.time()
        async with self._cache_lock:
            if force_refresh:
                self._stream_cache.pop(cache_key, None)
            elif cache_key in self._stream_cache:
                cached_time, cached_val = self._stream_cache[cache_key]
                if now - cached_time < 3600:
                    self._stream_cache.move_to_end(cache_key)
                    return dict(cached_val)
                del self._stream_cache[cache_key]

        is_owner = False
        async with self._flight_lock:
            if not force_refresh and flight_key in self._in_flight_streams:
                fut = self._in_flight_streams[flight_key]
            else:
                fut = asyncio.get_running_loop().create_future()
                self._in_flight_streams[flight_key] = fut
                is_owner = True

        if not is_owner:
            res = await asyncio.shield(fut)
            return dict(res) if res else None

        try:
            loop = asyncio.get_running_loop()

            def _extract_strategy(opts: Dict[str, Any]) -> tuple[Optional[Dict[str, Any]], str]:
                cap_logger = _YtdlCaptureLogger()
                run_opts = dict(opts)
                use_cookie = bool(run_opts.pop("_use_cookie", False))
                pool_key = run_opts.pop("_pool_key", "")
                run_opts["logger"] = cap_logger
                if use_cookie and self._cookie_text:
                    run_opts["cookiefile"] = io.StringIO(self._cookie_text)
                def _pick_direct_url(res_obj: Optional[Dict[str, Any]]) -> Optional[str]:
                    if not isinstance(res_obj, dict):
                        return None
                    top_u = res_obj.get("url")
                    if top_u:
                        return str(top_u)
                    for key in ("requested_formats", "formats"):
                        fmts = res_obj.get(key) or []
                        a_fmts = [f for f in fmts if isinstance(f, dict) and f.get("acodec") != "none" and f.get("url")]
                        if a_fmts:
                            a_only = [f for f in a_fmts if f.get("vcodec") == "none"]
                            chosen = (a_only or a_fmts)[-1]
                            if not res_obj.get("http_headers") and chosen.get("http_headers"):
                                res_obj["http_headers"] = dict(chosen["http_headers"])
                            return str(chosen["url"])
                    return None

                if pool_key and not use_cookie:
                    ydl_inst, poolable = self._acquire_direct_ydl(pool_key, run_opts)
                    old_logger = ydl_inst.params.get("logger") if hasattr(ydl_inst, "params") else None
                    if hasattr(ydl_inst, "params"):
                        ydl_inst.params["logger"] = cap_logger
                    had_error = False
                    try:
                        res = ydl_inst.extract_info(clean_target, download=False)
                        if res and "entries" in res and res["entries"]:
                            entries = [e for e in res["entries"] if e]
                            res = entries[0] if entries else None
                        picked_u = _pick_direct_url(res)
                        if res and picked_u:
                            res["url"] = picked_u
                            return res, ""
                        had_error = True
                        return None, " ".join(cap_logger.errors).lower()
                    except Exception as ex:
                        had_error = True
                        return None, (str(ex) + " " + " ".join(cap_logger.errors)).lower()
                    finally:
                        if hasattr(ydl_inst, "params"):
                            ydl_inst.params["logger"] = old_logger
                        self._release_direct_ydl(pool_key, ydl_inst, poolable and not had_error)
                try:
                    with yt_dlp.YoutubeDL(run_opts) as ydl:
                        res = ydl.extract_info(clean_target, download=False)
                    if res and "entries" in res and res["entries"]:
                        entries = [e for e in res["entries"] if e]
                        res = entries[0] if entries else None
                    picked_u = _pick_direct_url(res)
                    if res and picked_u:
                        res["url"] = picked_u
                        return res, ""
                    return None, " ".join(cap_logger.errors).lower()
                except Exception as ex:
                    return None, (str(ex) + " " + " ".join(cap_logger.errors)).lower()

            fast_default_strategy = {
                "format": "bestaudio[acodec=opus]/bestaudio/best",
                "noplaylist": True,
                "skip_download": True,
                "quiet": True,
                "no_warnings": True,
                "socket_timeout": 6,
                "source_address": "0.0.0.0",
                "youtube_include_dash_manifest": False,
                "youtube_include_hls_manifest": False,
                "_pool_key": "fast",
                "extractor_args": {"youtube": {"fetch_pot": ["never"]}},
            }
            if self.yt_proxy:
                fast_default_strategy["proxy"] = self.yt_proxy

            https_audio_fmt = (
                "bestaudio[acodec=opus][protocol=https]/bestaudio[protocol=https]/"
                "bestaudio/best[protocol=https]/best"
            )

            pot_strategy = None
            if getattr(self, "pot_enabled", True):
                pot_strategy = {
                    "format": https_audio_fmt,
                    "noplaylist": True,
                    "skip_download": True,
                    "quiet": True,
                    "no_warnings": True,
                    "socket_timeout": 6,
                    "source_address": "0.0.0.0",
                    "youtube_include_dash_manifest": False,
                    "youtube_include_hls_manifest": False,
                    "js_runtimes": {"deno": {}, "node": {}},
                    "remote_components": ["ejs:github"],
                    "_pool_key": "pot",
                    "extractor_args": self._build_youtube_extractor_args({
                        "player_client": ["web_embedded"],
                    }),
                }
                if self.yt_proxy:
                    pot_strategy["proxy"] = self.yt_proxy

            android_strategy = {
                "format": "bestaudio/best",
                "noplaylist": True,
                "skip_download": True,
                "quiet": True,
                "no_warnings": True,
                "socket_timeout": 5,
                "source_address": "0.0.0.0",
                "youtube_include_dash_manifest": False,
                "youtube_include_hls_manifest": False,
                "extractor_args": self._build_youtube_extractor_args({
                    "player_client": ["android"],
                    "player_skip": ["webpage", "configs", "js"],
                }),
            }
            if self.yt_proxy:
                android_strategy["proxy"] = self.yt_proxy

            cookie_strategy = None
            if self._has_active_cookies(now):
                cookie_strategy = {
                    "format": https_audio_fmt,
                    "noplaylist": True,
                    "skip_download": True,
                    "quiet": True,
                    "no_warnings": True,
                    "socket_timeout": 6,
                    "source_address": "0.0.0.0",
                    "youtube_include_dash_manifest": False,
                    "youtube_include_hls_manifest": False,
                    "js_runtimes": {"deno": {}, "node": {}},
                    "remote_components": ["ejs:github"],
                    "_use_cookie": True,
                    "extractor_args": self._build_youtube_extractor_args({
                        "player_client": list(_COOKIE_COMPAT_CLIENTS),
                    }),
                }
                if self.yt_proxy:
                    cookie_strategy["proxy"] = self.yt_proxy

            if force_pot_client:
                strategies = [
                    s for s in (pot_strategy, cookie_strategy, android_strategy)
                    if s is not None
                ]
            elif prefer_alt_client:
                cookie_or_pot_was_primary = (
                    (cookie_strategy is not None and (
                        getattr(self, "yt_cookies_first", False)
                        or now < getattr(self, "_prefer_cookie_direct_until", 0.0)
                    ))
                    or (pot_strategy is not None and now < getattr(self, "_prefer_pot_direct_until", 0.0))
                )
                if cookie_or_pot_was_primary:
                    strategies = [
                        s for s in (fast_default_strategy, pot_strategy, cookie_strategy, android_strategy)
                        if s is not None
                    ]
                else:
                    strategies = [
                        s for s in (pot_strategy, fast_default_strategy, cookie_strategy, android_strategy)
                        if s is not None
                    ]
            elif cookie_strategy is not None and (
                getattr(self, "yt_cookies_first", False)
                or now < getattr(self, "_prefer_cookie_direct_until", 0.0)
            ):
                strategies = [
                    s for s in (cookie_strategy, pot_strategy, fast_default_strategy, android_strategy)
                    if s is not None
                ]
            elif pot_strategy is not None and now < getattr(self, "_prefer_pot_direct_until", 0.0):
                strategies = [
                    s for s in (pot_strategy, cookie_strategy, fast_default_strategy, android_strategy)
                    if s is not None
                ]
            else:
                strategies = [
                    s for s in (fast_default_strategy, pot_strategy, cookie_strategy, android_strategy)
                    if s is not None
                ]

            info = None
            fast_failed = False
            cookieless_failed = False
            saw_bot_on_cookieless = False
            deadline = time.monotonic() + 20.0
            for strat in strategies:
                rem = deadline - time.monotonic()
                if rem <= 1.0:
                    break
                used_cookie = bool(strat.get("_use_cookie"))
                strat_pool_key = strat.get("_pool_key") or ""
                try:
                    async with self._extract_semaphore:
                        cand, err_msg = await asyncio.wait_for(
                            loop.run_in_executor(self.executor, lambda s=strat: _extract_strategy(s)),
                            timeout=min(rem, 8.0),
                        )
                except asyncio.TimeoutError:
                    if strat_pool_key == "fast":
                        fast_failed = True
                    if not used_cookie:
                        cookieless_failed = True
                    continue
                if err_msg and self._is_yt_bot_or_rate_limit(err_msg):
                    if used_cookie:
                        self._cookie_rate_limited_until = time.time() + 1800
                        self._prefer_cookie_direct_until = 0.0
                        self._emit_bot_alert("YouTube bot/rate-limit triggered with cookies during direct stream lookup; check cookies.txt.")
                    else:
                        saw_bot_on_cookieless = True
                if cand is not None:
                    if used_cookie and saw_bot_on_cookieless and not prefer_alt_client and not force_pot_client:
                        self._prefer_cookie_direct_until = time.time() + 1800
                    elif strat_pool_key == "pot" and fast_failed and saw_bot_on_cookieless:
                        self._prefer_pot_direct_until = time.time() + 1800
                    info = cand
                    break
                else:
                    if strat_pool_key == "fast":
                        fast_failed = True
                    if not used_cookie:
                        cookieless_failed = True

            if info is None and saw_bot_on_cookieless:
                self._emit_bot_alert("YouTube bot/rate-limit triggered during direct stream lookup; check cookies.txt or YT_PROXY.")

            if not info or not info.get("url"):
                if not fut.done():
                    fut.set_result(None)
                return None

            res_vid = info.get("id") or vid_id
            res_dict = {
                "id": res_vid,
                "title": info.get("title") or "Unknown",
                "uploader": info.get("uploader") or info.get("channel") or "Unknown",
                "duration": int(info.get("duration") or 0),
                "thumbnail": info.get("thumbnail") or (f"https://i.ytimg.com/vi/{res_vid}/hqdefault.jpg" if res_vid else ""),
                "webpage_url": info.get("webpage_url") or clean_target,
                "stream_url": info["url"],
                "is_live": bool(info.get("is_live", False)),
                "start_offset": 0.0,
                "http_headers": dict(info.get("http_headers") or {}),
            }
            async with self._cache_lock:
                if len(self._stream_cache) > 2000:
                    self._stream_cache.popitem(last=False)
                self._stream_cache[cache_key] = (time.time(), res_dict)
            if not fut.done():
                fut.set_result(res_dict)
            return dict(res_dict)
        except Exception:
            if not fut.done():
                fut.set_result(None)
            return None
        finally:
            if not fut.done():
                fut.set_result(None)
            async with self._flight_lock:
                if self._in_flight_streams.get(flight_key) is fut:
                    self._in_flight_streams.pop(flight_key, None)

    async def get_live_stream(self, target: str, expected_duration: int = 0) -> Optional[Dict[str, Any]]:
        clean_target = self._normalize_stream_cache_key(target)
        if not clean_target:
            return None
        if clean_target.startswith(("http://", "https://")) and not await self._is_safe_public_url(clean_target):
            return None

        cache_key = clean_target
        now = time.time()
        async with self._cache_lock:
            if cache_key in self._stream_cache:
                cached_time, cached_val = self._stream_cache[cache_key]
                if now - cached_time < 3600:
                    self._stream_cache.move_to_end(cache_key)
                    return dict(cached_val)
                del self._stream_cache[cache_key]

        is_owner = False
        async with self._flight_lock:
            if cache_key in self._in_flight_streams:
                fut = self._in_flight_streams[cache_key]
            else:
                fut = asyncio.get_running_loop().create_future()
                self._in_flight_streams[cache_key] = fut
                is_owner = True

        if not is_owner:
            res = await asyncio.shield(fut)
            return dict(res) if res else None

        try:
            reconnect_flags = (
                "-loglevel fatal -nostats -reconnect 1 -reconnect_streamed 1 "
                "-reconnect_on_network_error 1 -reconnect_on_http_error 5xx,429 "
                "-reconnect_delay_max 5 -probesize 512k -analyzeduration 1500000"
            )

            if _url_host_matches(clean_target, ("streetvoice.com",)):
                song_match = re.search(r"/songs/(\d+)", clean_target)
                if song_match:
                    song_id = song_match.group(1)
                    canonical_sv_ref = f"https://streetvoice.com/songs/{song_id}/"
                    api_url = f"https://streetvoice.com/api/v3/songs/{song_id}/hls/"
                    sv_headers = {
                        **self.headers,
                        "Referer": canonical_sv_ref,
                        "Origin": "https://streetvoice.com"
                    }
                    try:
                        session = await self.get_session()
                        async with session.post(api_url, headers=sv_headers, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                                if resp.status == 200:
                                    data = await resp.json()
                                    file_url = data.get("file")
                                    if file_url and await self._is_safe_public_url(file_url):
                                        hdr_opt = _format_ffmpeg_headers_opt({
                                            "User-Agent": self.headers["User-Agent"],
                                            "Referer": canonical_sv_ref,
                                            "Origin": "https://streetvoice.com",
                                        })
                                        before_opts = f"{hdr_opt} {reconnect_flags}".strip()
                                        res_dict = {
                                            "id": song_id,
                                            "title": "StreetVoice Track",
                                            "uploader": "StreetVoice",
                                            "duration": 0,
                                            "thumbnail": "",
                                            "webpage_url": canonical_sv_ref,
                                            "stream_url": file_url,
                                            "is_live": False,
                                            "before_options": before_opts,
                                            "start_offset": 0.0,
                                            "http_headers": sv_headers
                                        }
                                        async with self._cache_lock:
                                            if len(self._stream_cache) > 2000:
                                                self._stream_cache.popitem(last=False)
                                            self._stream_cache[cache_key] = (now, dict(res_dict))
                                        if not fut.done():
                                            fut.set_result(res_dict)
                                        return dict(res_dict)
                    except Exception:
                        pass

            loop = asyncio.get_running_loop()
            is_bili = _url_host_matches(clean_target, ("bilibili.com", "b23.tv"))
            search_q = self.clean_for_search(clean_target) or clean_target
            search_target = f"ytsearch5:{search_q}"
            is_http_target = clean_target.startswith(("http://", "https://"))
            extract_input = clean_target if is_http_target else search_target
            use_yt_proxy = bool(self.yt_proxy and (not is_http_target or self._is_youtube_target(clean_target)))

            opts = dict(self.ydl_opts_stream)
            if not use_yt_proxy:
                opts.pop("proxy", None)
            if is_bili:
                opts["http_headers"] = {
                    **self.headers,
                    "Referer": "https://www.bilibili.com/",
                    "Origin": "https://www.bilibili.com"
                }

            def _extract_stream_with_opts(ydl_opts, t_in):
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    return ydl.extract_info(t_in, download=False)

            def _extract_stream_initial():
                if is_bili:
                    try:
                        return _extract_stream_with_opts(opts, extract_input), ""
                    except Exception:
                        return None, ""
                if self.yt_proxy and not use_yt_proxy:
                    non_yt_opts = copy.deepcopy(opts)
                    cap_logger = _YtdlCaptureLogger()
                    non_yt_opts["logger"] = cap_logger
                    try:
                        res_info = _extract_stream_with_opts(non_yt_opts, extract_input)
                        if res_info is None and cap_logger.errors:
                            raise yt_dlp.utils.DownloadError(" | ".join(cap_logger.errors))
                        return res_info, ""
                    except Exception as ex:
                        return None, (str(ex) + " " + " ".join(cap_logger.errors)).lower()
                ydl_inst = self._acquire_ydl_stream()
                cap_logger = _YtdlCaptureLogger()
                old_logger = ydl_inst.params.get("logger")
                ydl_inst.params["logger"] = cap_logger
                try:
                    res_info = ydl_inst.extract_info(extract_input, download=False)
                    if res_info is None and cap_logger.errors:
                        raise yt_dlp.utils.DownloadError(" | ".join(cap_logger.errors))
                    return res_info, ""
                except Exception as ex:
                    return None, (str(ex) + " " + " ".join(cap_logger.errors)).lower()
                finally:
                    ydl_inst.params["logger"] = old_logger
                    self._release_ydl_stream(ydl_inst)

            info = None
            stream_deadline = time.monotonic() + 25.0

            async def _run_stream_step(fn):
                rem = stream_deadline - time.monotonic()
                if rem <= 1.0:
                    return None
                async with self._extract_semaphore:
                    return await asyncio.wait_for(loop.run_in_executor(self.executor, fn), timeout=rem)

            try:
                had_cookie = self._has_active_cookies()
                info, err_msg = await _run_stream_step(_extract_stream_initial)
                if info is None and not is_bili:
                    if had_cookie and self._is_yt_bot_or_rate_limit(err_msg):
                        self._cookie_rate_limited_until = time.time() + 1800
                        self._emit_bot_alert("YouTube bot/rate-limit triggered. Falling back to cookieless stream extraction; check cookies.txt.")
                    if had_cookie:
                        retry_opts = copy.deepcopy(self.ydl_opts_stream)
                        retry_opts.pop("cookiefile", None)
                        if not use_yt_proxy:
                            retry_opts.pop("proxy", None)
                        retry_opts["source_address"] = "0.0.0.0"
                        retry_opts["format"] = "bestaudio/ba/best[height<=720]/best/b"
                        retry_opts["extractor_args"] = self._build_youtube_extractor_args({
                            "player_client": ["android", "ios", "mweb", "web"]
                        })
                        try:
                            info = await _run_stream_step(lambda: _extract_stream_with_opts(retry_opts, extract_input))
                        except Exception:
                            info = None
                    if info is None and ("confirm your age" in err_msg or "sign in" in err_msg or "format is not available" in err_msg or "requested format" in err_msg):
                        tv_opts = copy.deepcopy(opts)
                        tv_opts.pop("cookiefile", None)
                        if not use_yt_proxy:
                            tv_opts.pop("proxy", None)
                        tv_opts["source_address"] = "0.0.0.0"
                        tv_opts["format"] = "bestaudio/ba/best[height<=720]/best/b"
                        tv_opts["extractor_args"] = self._build_youtube_extractor_args({
                            "player_client": ["tv_embedded", "tv", "android"]
                        })
                        try:
                            info = await _run_stream_step(lambda: _extract_stream_with_opts(tv_opts, extract_input))
                        except Exception:
                            info = None
            except Exception:
                info = None

            if not info:
                if not fut.done():
                    fut.set_result(None)
                return None
            if "entries" in info and info["entries"]:
                valid_entries = [e for e in info["entries"] if e]
                if len(valid_entries) > 1 and not is_http_target:
                    ranked = sorted(
                        valid_entries,
                        key=lambda x: self._score_music_candidate(
                            x.get("title", ""),
                            x.get("uploader") or x.get("channel") or "",
                            query=clean_target,
                            duration=int(x.get("duration") or 0),
                            view_count=int(x.get("view_count") or 0),
                            expected_duration=expected_duration
                        ),
                        reverse=True
                    )
                    if ranked and self._score_music_candidate(
                        ranked[0].get("title", ""),
                        ranked[0].get("uploader") or ranked[0].get("channel") or "",
                        query=clean_target,
                        duration=int(ranked[0].get("duration") or 0),
                        view_count=int(ranked[0].get("view_count") or 0),
                        expected_duration=expected_duration
                    ) < 0:
                        retry_audio_q = f"ytsearch8:{search_q} official audio"
                        def _extract_audio_retry():
                            ydl_inst = self._acquire_ydl_stream()
                            try:
                                return ydl_inst.extract_info(retry_audio_q, download=False)
                            except Exception:
                                return None
                            finally:
                                self._release_ydl_stream(ydl_inst)
                        try:
                            async with self._extract_semaphore:
                                retry_info = await asyncio.wait_for(
                                    loop.run_in_executor(self.executor, _extract_audio_retry),
                                    timeout=20.0,
                                )
                            if retry_info and retry_info.get("entries"):
                                r_entries = [e for e in retry_info["entries"] if e]
                                if r_entries:
                                    ranked_retry = sorted(
                                        r_entries,
                                        key=lambda x: self._score_music_candidate(
                                            x.get("title", ""),
                                            x.get("uploader") or x.get("channel") or "",
                                            query=clean_target,
                                            duration=int(x.get("duration") or 0),
                                            view_count=int(x.get("view_count") or 0),
                                            expected_duration=expected_duration
                                        ),
                                        reverse=True
                                    )
                                    if ranked_retry and self._score_music_candidate(
                                        ranked_retry[0].get("title", ""),
                                        ranked_retry[0].get("uploader") or ranked_retry[0].get("channel") or "",
                                        query=clean_target,
                                        duration=int(ranked_retry[0].get("duration") or 0),
                                        view_count=int(ranked_retry[0].get("view_count") or 0),
                                        expected_duration=expected_duration
                                    ) > self._score_music_candidate(
                                        ranked[0].get("title", ""),
                                        ranked[0].get("uploader") or ranked[0].get("channel") or "",
                                        query=clean_target,
                                        duration=int(ranked[0].get("duration") or 0),
                                        view_count=int(ranked[0].get("view_count") or 0),
                                        expected_duration=expected_duration
                                    ):
                                        ranked = ranked_retry
                        except Exception:
                            pass
                    info = ranked[0]
                elif valid_entries:
                    info = valid_entries[0]
                else:
                    info = None

            if not info:
                if not fut.done():
                    fut.set_result(None)
                return None

            stream_url = info.get("url")
            chosen_format = None
            if is_bili and info.get("formats") and (
                not stream_url or "akamaized.net" in str(stream_url).lower()
            ):
                bili_audio = [
                    f for f in (info.get("formats") or [])
                    if f.get("acodec") != "none" and f.get("vcodec") == "none" and f.get("url")
                ]
                non_akam = [f for f in bili_audio if "akamaized.net" not in str(f.get("url")).lower()]
                if non_akam:
                    non_akam.sort(key=lambda f: float(f.get("abr") or f.get("tbr") or 0.0), reverse=True)
                    chosen_format = non_akam[0]
                    stream_url = chosen_format.get("url")
            if not stream_url:
                formats = info.get("formats", [])
                audio_formats = [f for f in formats if f.get("acodec") != "none"]
                if audio_formats:
                    chosen_format = audio_formats[-1]
                    stream_url = chosen_format.get("url")

            if not stream_url:
                try:
                    retry_opts = dict(self.ydl_opts_stream)
                    retry_opts.pop("cookiefile", None)
                    if not use_yt_proxy:
                        retry_opts.pop("proxy", None)
                    retry_opts["format"] = "bestaudio/ba/best[height<=720]/best/b"
                    retry_opts["socket_timeout"] = 5
                    retry_opts["extractor_args"] = self._build_youtube_extractor_args({
                        "player_client": ["android"]
                    })
                    def _extract_retry():
                        with yt_dlp.YoutubeDL(retry_opts) as ydl_retry:
                            return ydl_retry.extract_info(extract_input, download=False)
                    async with self._extract_semaphore:
                        retry_info = await asyncio.wait_for(
                            loop.run_in_executor(self.executor, _extract_retry),
                            timeout=20.0,
                        )
                    if retry_info:
                        if "entries" in retry_info and retry_info["entries"]:
                            r_entries = [e for e in retry_info["entries"] if e]
                            retry_info = r_entries[0] if r_entries else None
                    if retry_info:
                        stream_url = retry_info.get("url")
                        if stream_url:
                            info = retry_info
                        else:
                            afs = [f for f in retry_info.get("formats", []) if f.get("acodec") != "none"]
                            if afs:
                                chosen_format = afs[-1]
                                stream_url = chosen_format.get("url")
                                info = retry_info
                except Exception:
                    pass

            if not stream_url or not stream_url.startswith(("http://", "https://")) or not await self._is_safe_public_url(stream_url):
                if not fut.done():
                    fut.set_result(None)
                return None

            raw_id = str(info.get("id") or "")
            if re.match(r"^(?:[0-9A-Za-z_-]{11}|BV[0-9A-Za-z]{10}(?:_p\d+)?)$", raw_id):
                video_id = raw_id
            else:
                video_id = None
            if is_bili and video_id and str(video_id).startswith("BV") and "_p" not in str(video_id):
                p_q_match = re.search(r"[?&]p=(\d+)", clean_target)
                if p_q_match:
                    video_id = f"{video_id}_p{p_q_match.group(1)}"

            start_offset = 0.0
            stream_ext = str(info.get("extractor_key") or info.get("extractor") or "").lower()
            stream_web = str(info.get("webpage_url") or clean_target or "")
            is_yt_stream = (
                (not is_bili)
                and bool(video_id)
                and bool(re.match(r"^[0-9A-Za-z_-]{11}$", video_id))
                and (stream_ext.startswith("youtube") or _url_host_matches(stream_web, ("youtube.com", "youtu.be")))
            )
            if is_yt_stream:
                start_offset = await self._fetch_sponsorblock_offset(video_id)
                if start_offset <= 0.0 and info.get("chapters"):
                    chaps = info.get("chapters", [])
                    if len(chaps) >= 2 and float(chaps[0].get("start_time", 0.0)) <= 3.0:
                        chap_title = str(chaps[0].get("title", "")).lower()
                        if any(k in chap_title for k in ["intro", "prologue", "plot", "story", "drama", "scene", "opening", "preview"]):
                            start_offset = float(chaps[1].get("start_time", 0.0))

            http_headers = (chosen_format.get("http_headers") if chosen_format else None) or info.get("http_headers") or {}
            ci_headers = {str(k).lower(): v for k, v in http_headers.items()}
            user_agent = ci_headers.get("user-agent") or self.headers["User-Agent"]

            reconnect_flags = (
                "-loglevel fatal -nostats -reconnect 1 -reconnect_streamed 1 "
                "-reconnect_on_network_error 1 -reconnect_on_http_error 5xx,429 "
                "-reconnect_delay_max 5 -probesize 512k -analyzeduration 1500000 "
                "-fflags nobuffer+fastseek -flush_packets 1"
            )

            sanitized_hdrs: Dict[str, Any] = {"User-Agent": user_agent}
            if is_bili:
                base_bvid = str(video_id).split("_p")[0] if (video_id and str(video_id).startswith("BV")) else ""
                bili_ref = f"https://www.bilibili.com/video/{base_bvid}/" if base_bvid else "https://www.bilibili.com/"
                sanitized_hdrs["Referer"] = bili_ref
                sanitized_hdrs["Origin"] = "https://www.bilibili.com"
            elif ci_headers.get("referer"):
                sanitized_hdrs["Referer"] = ci_headers["referer"]

            for hk, hv in http_headers.items():
                if str(hk).lower() not in ("user-agent", "referer", "origin", "accept-encoding", "host"):
                    sanitized_hdrs[str(hk)] = hv

            if "googlevideo.com" in stream_url or "youtube.com" in stream_url:
                if (
                    use_yt_proxy
                    and self.yt_proxy.lower().startswith(("http://", "https://"))
                    and not any(c in self.yt_proxy for c in ('"', "'", "\r", "\n"))
                ):
                    before_opts = f'-http_proxy "{self.yt_proxy}" -protocol_whitelist http,https,httpproxy,tcp,tls,crypto {reconnect_flags}'
                else:
                    before_opts = reconnect_flags
            else:
                hdr_opt = _format_ffmpeg_headers_opt(sanitized_hdrs)
                before_opts = f"{hdr_opt} {reconnect_flags}".strip()

            if start_offset > 0.0:
                before_opts += f" -ss {start_offset}"

            raw_title = info.get("title")
            if raw_title and (raw_title == "videoplayback" or re.match(r"^\d+-\d+-\d+$", str(raw_title))):
                title = "Unknown"
            else:
                title = raw_title or "Unknown"

            web_url = info.get("webpage_url") or clean_target
            if is_bili and ("bilivideo.com" in web_url or "akamaized.net" in web_url):
                web_url = clean_target

            duration = int(info.get("duration") or 0)
            is_sc_preview = (
                (stream_ext.startswith("soundcloud") or _url_host_matches(web_url, ("soundcloud.com", "on.soundcloud.com")))
                and (
                    self._is_sc_preview_format(chosen_format)
                    or self._is_sc_preview_format({"url": stream_url, "format_id": info.get("format_id")})
                )
            )

            res_dict = {
                "id": video_id,
                "title": title,
                "uploader": info.get("uploader") or info.get("channel") or "Unknown",
                "duration": duration,
                "thumbnail": info.get("thumbnail") or "",
                "webpage_url": web_url,
                "stream_url": stream_url,
                "is_live": False if duration > 0 else info.get("is_live", False),
                "is_preview": bool(is_sc_preview),
                "before_options": before_opts,
                "start_offset": start_offset,
                "http_headers": sanitized_hdrs
            }
            async with self._cache_lock:
                if len(self._stream_cache) > 2000:
                    self._stream_cache.popitem(last=False)
                self._stream_cache[cache_key] = (now, dict(res_dict))

            if not fut.done():
                fut.set_result(res_dict)
            return dict(res_dict)
        except Exception as e:
            err_str = str(e)
            if self._is_yt_bot_or_rate_limit(err_str):
                self._emit_bot_alert("YouTube bot detection triggered (Sign in to confirm you're not a bot). Cookies may be missing or expired in cookies.txt.")
            if not fut.done():
                fut.set_result(None)
            return None
        finally:
            if not fut.done():
                fut.set_result(None)
            async with self._flight_lock:
                if self._in_flight_streams.get(cache_key) is fut:
                    self._in_flight_streams.pop(cache_key, None)

    def _clean_title_for_fallback(self, title: str) -> str:
        return self._clean_title_for_comparison(title)

    async def _fetch_title_from_oembed(self, url: str) -> str:
        if not await self._is_safe_public_url(url):
            return ""
        try:
            session = await self.get_session()
            oembed_url = f"https://www.youtube.com/oembed?url={urllib.parse.quote(url, safe='')}&format=json"
            async with session.get(oembed_url, timeout=aiohttp.ClientTimeout(total=3)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return data.get("title", "")
        except Exception:
            pass
        return ""

    async def _search_bilibili_stream(self, title: str) -> Optional[Dict[str, Any]]:
        encoded_title = urllib.parse.quote(title)
        url = f"https://search.bilibili.com/all?keyword={encoded_title}"
        session = await self.get_session()
        headers = {
            **self.headers,
            "Referer": "https://www.bilibili.com/",
            "Origin": "https://www.bilibili.com"
        }

        blacklist = [
            "cover", "翻唱", "翻弹", "翻彈", "demo", "remix", "二创", "二創",
            "剪辑", "剪輯", "反应", "反應", "reaction", "吉他", "钢琴", "鋼琴",
            "伴奏", "纯音", "自制", "自製", "手书", "手書", "mad", "amv", "mmd",
            "舞蹈", "教学", "教學", "游戏", "遊戲", "解说", "解說", "鬼畜", "试听",
            "試聽", "片段", "卡拉ok", "karaoke"
        ]

        q_norm = self._normalize_cjk(title)
        q_words = [w for w in re.split(r'[\s\-_|/]+', q_norm) if len(w) > 0]

        try:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status == 200:
                    html = await resp.text()
                    cards = re.findall(r'<div class="bili-video-card__wrap"[^>]*>(.*?)</div>\s*</div>\s*</div>', html, re.DOTALL)
                    candidates = []
                    for c in cards:
                        bv_m = re.search(r'/video/(BV[0-9A-Za-z]{10})', c)
                        t_m = re.search(r'alt=[\'"]([^\'"]+)[\'"]', c) or re.search(r'<h3[^>]*title=[\'"]([^\'"]+)[\'"]', c)
                        dur_m = re.search(r'class="bili-video-card__stats__duration"[^>]*>([^<]+)</span>', c)
                        if not bv_m or not t_m:
                            continue
                        bvid = bv_m.group(1)
                        clean_t = re.sub(r'<[^>]+>', '', t_m.group(1)).strip()
                        t_lower = clean_t.lower()
                        t_norm = self._normalize_cjk(clean_t)

                        if any(self._normalize_cjk(bad) in t_norm and self._normalize_cjk(bad) not in q_norm for bad in blacklist):
                            continue

                        if q_words:
                            matched = sum(1 for w in q_words if w in t_norm)
                            if matched < min(len(q_words), 2):
                                continue

                        dur_str = dur_m.group(1) if dur_m else "0:00"
                        dur_parts = [p.strip() for p in dur_str.split(":")]
                        dur_sec = 0
                        try:
                            if len(dur_parts) == 2 and all(p.isdigit() for p in dur_parts):
                                dur_sec = int(dur_parts[0]) * 60 + int(dur_parts[1])
                            elif len(dur_parts) == 3 and all(p.isdigit() for p in dur_parts):
                                dur_sec = int(dur_parts[0]) * 3600 + int(dur_parts[1]) * 60 + int(dur_parts[2])
                        except ValueError:
                            dur_sec = 0

                        if dur_sec > 0 and (dur_sec < 45 or dur_sec > 900):
                            continue

                        score = 0
                        if any(k in t_lower for k in ["official", "music video", "mv", "原版", "正版"]):
                            score += 5000
                        if "live" in t_lower:
                            score -= 500

                        candidates.append((score, bvid))

                    if candidates:
                        candidates.sort(key=lambda x: x[0], reverse=True)
                        for _, best_bvid in candidates[:3]:
                            target_url = f"https://www.bilibili.com/video/{best_bvid}/"
                            res = await self.get_live_stream(target_url)
                            if res and res.get("stream_url"):
                                return res
        except Exception:
            pass
        return None

    async def _search_soundcloud_stream(self, title: str) -> Optional[Dict[str, Any]]:
        loop = asyncio.get_running_loop()
        opts = dict(self.ydl_opts_stream)
        opts.pop("proxy", None)
        def _extract():
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(f"scsearch1:{title}", download=False)
        try:
            async with self._extract_semaphore:
                info = await asyncio.wait_for(
                    loop.run_in_executor(self.executor, _extract),
                    timeout=15.0,
                )
            if info:
                entry = info["entries"][0] if "entries" in info and info["entries"] else info
                if not isinstance(entry, dict):
                    return None
                stream_url = entry.get("url")
                if not stream_url:
                    formats = [f for f in entry.get("formats", []) if f.get("acodec") != "none"]
                    if formats:
                        stream_url = formats[-1].get("url")
                if stream_url and stream_url.startswith(("http://", "https://")) and await self._is_safe_public_url(stream_url):
                    http_headers = entry.get("http_headers", {})
                    user_agent = http_headers.get("User-Agent") or self.headers["User-Agent"]
                    hdr_opt = _format_ffmpeg_headers_opt({"User-Agent": user_agent})
                    before_opts = f"{hdr_opt} {DEFAULT_BEFORE_OPTS}".strip()
                    return {
                        "id": str(entry.get("id")),
                        "title": entry.get("title", title),
                        "uploader": entry.get("uploader", "SoundCloud"),
                        "duration": int(entry.get("duration") or 0),
                        "thumbnail": entry.get("thumbnail") or "",
                        "webpage_url": entry.get("webpage_url") or "",
                        "stream_url": stream_url,
                        "is_live": False,
                        "before_options": before_opts,
                        "start_offset": 0.0,
                        "http_headers": http_headers
                    }
        except Exception:
            pass
        return None

    async def get_fallback_stream(self, title_or_url: str) -> Optional[Dict[str, Any]]:
        target_title = title_or_url
        if target_title.startswith("http://") or target_title.startswith("https://"):
            oembed_title = await self._fetch_title_from_oembed(target_title)
            if oembed_title:
                target_title = oembed_title
            else:
                return None

        clean_title = self._clean_title_for_comparison(target_title)
        query = clean_title or target_title

        original_vid = None
        if _url_host_matches(title_or_url, ("youtube.com", "youtu.be")):
            v_m = _YT_VIDEO_ID_RE.search(title_or_url)
            if v_m:
                original_vid = v_m.group(1)

        try:
            yt_candidates = await self._resolve_raw_search(query)
            if yt_candidates:
                for cand in yt_candidates:
                    cand_id = cand.get("id")
                    if original_vid and cand_id == original_vid:
                        continue
                    cand_url = cand.get("webpage_url") or (f"https://www.youtube.com/watch?v={cand_id}" if cand_id else None)
                    if cand_url:
                        res = await self.get_live_stream(cand_url)
                        if res and res.get("stream_url"):
                            return res
        except Exception:
            pass

        sc_stream = await self._search_soundcloud_stream(query)
        if sc_stream and sc_stream.get("stream_url"):
            return sc_stream

        if os.getenv("ENABLE_BILI_FALLBACK", "0") == "1":
            bili_stream = await self._search_bilibili_stream(query)
            if bili_stream and bili_stream.get("stream_url"):
                return bili_stream

        return None

    async def get_autoplay_recommendation(self, current_info: Dict[str, Any], history_ids: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
        if history_ids is None:
            history_ids = []
        loop = asyncio.get_running_loop()
        video_id = current_info.get("id")

        if video_id and re.match(r"^[0-9A-Za-z_-]{11}$", str(video_id)):
            mix_url = f"https://www.youtube.com/watch?v={video_id}&list=RD{video_id}"
            opts = copy.deepcopy(self.ydl_opts_meta)
            opts["playlistend"] = 15
            self._attach_cookie_opts(opts)

            def _extract_mix():
                with yt_dlp.YoutubeDL(opts) as ydl:
                    return ydl.extract_info(mix_url, download=False)

            try:
                async with self._extract_semaphore:
                    info = await asyncio.wait_for(
                        loop.run_in_executor(self.executor, _extract_mix),
                        timeout=15.0,
                    )
                if info and "entries" in info:
                    fallback_rec = None
                    for entry in info["entries"]:
                        if not entry:
                            continue
                        e_id = entry.get("id")
                        if e_id and re.match(r"^[0-9A-Za-z_-]{11}$", str(e_id)) and e_id != video_id and e_id not in history_ids:
                            rec = {
                                "title": entry.get("title", "Recommended Track"),
                                "search_query": f"https://www.youtube.com/watch?v={e_id}",
                                "id": e_id
                            }
                            if fallback_rec is None:
                                fallback_rec = rec
                            sc = self._score_music_candidate(
                                entry.get("title", ""),
                                entry.get("uploader") or entry.get("channel") or "",
                                duration=int(entry.get("duration") or 0),
                            )
                            if sc >= 0:
                                return rec
                    if fallback_rec is not None:
                        return fallback_rec
            except Exception:
                pass

        query_seed = current_info.get("title", "")
        if current_info.get("uploader") and current_info["uploader"] != "Unknown":
            query_seed = f"{query_seed} {current_info['uploader']}"

        clean_seed = re.sub(r"[\(\[【《『].*?[\)\]】》』]", "", query_seed).strip()
        search_query = f"ytsearch5:{clean_seed} official audio"
        opts = copy.deepcopy(self.ydl_opts_meta)
        opts["playlistend"] = 5

        def _extract_search(q_target):
            run_opts = copy.deepcopy(opts)
            self._attach_cookie_opts(run_opts)
            with yt_dlp.YoutubeDL(run_opts) as ydl:
                return ydl.extract_info(q_target, download=False)

        try:
            async with self._extract_semaphore:
                info = await asyncio.wait_for(
                    loop.run_in_executor(self.executor, lambda: _extract_search(search_query)),
                    timeout=15.0,
                )
            valid_entries = []
            if info and "entries" in info:
                valid_entries = [
                    e for e in info["entries"]
                    if e and e.get("id") and re.match(r"^[0-9A-Za-z_-]{11}$", str(e.get("id")))
                    and e.get("id") != video_id and e.get("id") not in history_ids
                ]

            if not valid_entries:
                simple_title = re.sub(r"[【】《》『』\[\]\(\)\-_/]+", " ", current_info.get("title", "")).strip()
                if simple_title:
                    fallback_query = f"ytsearch5:{simple_title} official"
                    async with self._extract_semaphore:
                        fallback_info = await asyncio.wait_for(
                            loop.run_in_executor(self.executor, lambda: _extract_search(fallback_query)),
                            timeout=15.0,
                        )
                    if fallback_info and "entries" in fallback_info:
                        valid_entries = [
                            e for e in fallback_info["entries"]
                            if e and e.get("id") and re.match(r"^[0-9A-Za-z_-]{11}$", str(e.get("id")))
                            and e.get("id") != video_id and e.get("id") not in history_ids
                        ]

            if valid_entries:
                ranked = sorted(
                    valid_entries,
                    key=lambda x: self._score_music_candidate(
                        x.get("title", ""),
                        x.get("uploader") or x.get("channel") or "",
                        query=clean_seed or current_info.get("title", ""),
                        duration=int(x.get("duration") or 0)
                    ),
                    reverse=True
                )
                best = ranked[0]
                return {
                    "title": best.get("title", "Recommended Track"),
                    "search_query": f"https://www.youtube.com/watch?v={best.get('id')}",
                    "id": best.get("id")
                }
        except Exception:
            pass

        return None

    async def get_lyrics_with_meta(
        self,
        title: str,
        artist: str = "",
        duration: int = 0,
    ) -> Optional[Dict[str, Any]]:
        raw_title = (title or "").strip()
        if not raw_title:
            return None

        clean_title = self.clean_for_search(raw_title)
        clean_title = re.sub(r"[\(\[（【].*?[\)\]）】]", "", clean_title).strip()
        clean_title = re.sub(r"[\"'「」『』《》〈〉]", "", clean_title).strip()
        if not clean_title:
            return None

        def _extract_artist_aliases(raw_art: str) -> List[str]:
            if not raw_art:
                return []
            base = unicodedata.normalize("NFKC", str(raw_art)).strip()
            base = re.sub(r"\s*-\s*Topic$", "", base, flags=re.I)
            base = re.sub(r"\b(VEVO|Official|Channel|Music)\b", "", base, flags=re.I).strip()
            aliases: List[str] = []
            if base:
                aliases.append(base)
            for part in re.split(r"\s*(?:[_/|,&×✕]|feat\.|ft\.)\s*", base, flags=re.I):
                part_c = part.strip(" -–—")
                if part_c and part_c not in aliases:
                    aliases.append(part_c)
            return aliases

        def _clean_lrc(raw: Optional[str]) -> Optional[str]:
            if not raw:
                return None
            return re.sub(r"\[\d{1,2}:\d{2}(?:\.\d{1,3})?\]\s*", "", raw).strip() or None

        def _item_lyrics(item: Dict[str, Any]) -> Optional[str]:
            return (item.get("plainLyrics") or "").strip() or _clean_lrc(item.get("syncedLyrics"))

        artist_aliases = _extract_artist_aliases(artist)
        artist_aliases_norm = {self._normalize_cjk(a) for a in artist_aliases if self._normalize_cjk(a)}

        candidate_pairs: List[tuple[str, str]] = []
        title_candidates: List[str] = [clean_title]
        sep_match = re.search(r"\s+[-—–]\s+", clean_title)
        if sep_match:
            left = clean_title[:sep_match.start()].strip()
            right = clean_title[sep_match.end():].strip()
            if left and right:
                left_norm = self._normalize_cjk(left)
                right_norm = self._normalize_cjk(right)
                left_is_art = any(a in left_norm or left_norm in a for a in artist_aliases_norm if len(a) >= 2)
                right_is_art = any(a in right_norm or right_norm in a for a in artist_aliases_norm if len(a) >= 2)
                if right_is_art and not left_is_art:
                    candidate_pairs.append((left, right))
                    title_candidates.insert(0, left)
                elif left_is_art and not right_is_art:
                    candidate_pairs.append((right, left))
                    title_candidates.insert(0, right)
                else:
                    candidate_pairs.append((right, left))
                    candidate_pairs.append((left, right))
                    title_candidates.extend([right, left])

        for t_cand in list(dict.fromkeys(title_candidates)):
            if artist_aliases:
                for a_cand in artist_aliases[:3]:
                    candidate_pairs.append((t_cand, a_cand))
            else:
                candidate_pairs.append((t_cand, ""))

        dedup_pairs: List[tuple[str, str]] = []
        seen_pairs = set()
        for pt, pa in candidate_pairs:
            k = (pt.lower(), pa.lower())
            if pt and k not in seen_pairs:
                seen_pairs.add(k)
                dedup_pairs.append((pt, pa))

        # Include extracted dash-artist aliases for scoring against LRCLIB results
        for _, pa in dedup_pairs:
            pa_norm = self._normalize_cjk(pa)
            if pa_norm:
                artist_aliases_norm.add(pa_norm)
        expected_titles_norm = [self._normalize_cjk(t) for t in dict.fromkeys(title_candidates) if self._normalize_cjk(t)]

        session = await self.get_session()

        # Stage 1: Exact /api/get when both track & artist are known
        for cand_t, cand_a in dedup_pairs[:4]:
            if not cand_a:
                continue
            url = (
                f"https://lrclib.net/api/get?track_name={urllib.parse.quote(cand_t)}"
                f"&artist_name={urllib.parse.quote(cand_a)}"
            )
            if duration and duration > 0:
                url += f"&duration={int(duration)}"
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        lyrics = _item_lyrics(data)
                        if lyrics:
                            item_dur = float(data.get("duration") or 0)
                            if duration <= 0 or item_dur <= 0 or abs(item_dur - duration) <= 20:
                                return {
                                    "lyrics": lyrics,
                                    "matched_title": str(data.get("trackName") or cand_t),
                                    "matched_artist": str(data.get("artistName") or cand_a),
                                    "confidence": "high",
                                }
            except Exception:
                pass

        # Stage 2: Search across structured + free-text queries (plus simplified CJK variant) and score
        search_urls: List[str] = []
        for cand_t, cand_a in dedup_pairs[:3]:
            if cand_a:
                search_urls.append(
                    f"https://lrclib.net/api/search?track_name={urllib.parse.quote(cand_t)}&artist_name={urllib.parse.quote(cand_a)}"
                )
                search_urls.append(f"https://lrclib.net/api/search?q={urllib.parse.quote(f'{cand_t} {cand_a}')}")

        for base_t in list(dict.fromkeys(title_candidates))[:2]:
            search_urls.append(f"https://lrclib.net/api/search?q={urllib.parse.quote(base_t)}")
            if zhconv is not None:
                try:
                    simp_t = zhconv.convert(base_t, "zh-hans")
                    if simp_t and simp_t != base_t:
                        search_urls.append(f"https://lrclib.net/api/search?q={urllib.parse.quote(simp_t)}")
                except Exception:
                    pass

        search_urls = list(dict.fromkeys(search_urls))[:6]

        collected: List[Dict[str, Any]] = []
        seen_ids = set()

        async def _fetch_search(s_url: str):
            try:
                async with session.get(s_url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data if isinstance(data, list) else []
            except Exception:
                pass
            return []

        results_batches = await asyncio.gather(*[_fetch_search(u) for u in search_urls], return_exceptions=True)
        for batch in results_batches:
            if not isinstance(batch, list):
                continue
            for item in batch:
                if not isinstance(item, dict):
                    continue
                item_id = item.get("id") or (item.get("trackName"), item.get("artistName"), item.get("duration"))
                if item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                collected.append(item)

        def _score_candidate(item: Dict[str, Any]) -> Optional[tuple[int, str, Dict[str, Any]]]:
            lyrics = _item_lyrics(item)
            if not lyrics:
                return None

            raw_it_title = str(item.get("trackName") or item.get("name") or "").strip()
            raw_it_artist = str(item.get("artistName") or "").strip()
            stripped_it_title = re.sub(r"[\(\[（【].*?[\)\]）】]", "", raw_it_title).strip()
            it_title_norm = self._normalize_cjk(stripped_it_title or raw_it_title)
            it_title_full_norm = self._normalize_cjk(raw_it_title)
            it_artist_norm = self._normalize_cjk(raw_it_artist)

            title_score = 0
            title_exact = False
            for exp_t in expected_titles_norm:
                if not exp_t or not it_title_norm:
                    continue
                if it_title_norm == exp_t or it_title_full_norm == exp_t:
                    title_score = 115 if it_title_full_norm == exp_t else 100
                    title_exact = True
                    break
                if len(exp_t) >= 2 and len(it_title_norm) >= 2 and (exp_t in it_title_norm or it_title_norm in exp_t):
                    title_score = max(title_score, 50)
            if title_score == 0:
                return None

            score = title_score
            artist_matched = False
            if artist_aliases_norm:
                for exp_a in artist_aliases_norm:
                    if not exp_a or not it_artist_norm:
                        continue
                    if exp_a == it_artist_norm or (len(exp_a) >= 2 and len(it_artist_norm) >= 2 and (exp_a in it_artist_norm or it_artist_norm in exp_a)):
                        artist_matched = True
                        break
                if artist_matched:
                    score += 120
                else:
                    score -= 80
                    if it_title_full_norm != it_title_norm:
                        score -= 20

            item_dur = float(item.get("duration") or 0)
            dur_close = False
            dur_bad = False
            if duration > 0 and item_dur > 0:
                diff = abs(item_dur - duration)
                if diff <= 3:
                    score += 80
                    dur_close = True
                elif diff <= 8:
                    score += 40
                    dur_close = True
                elif diff > 25:
                    score -= 60
                    dur_bad = True

            if len(lyrics) > 40:
                score += 5

            if score < 0:
                return None

            if (artist_matched and not dur_bad) or (not artist_aliases_norm and title_exact and dur_close):
                confidence = "high"
            else:
                confidence = "uncertain"

            return (
                score,
                confidence,
                {
                    "lyrics": lyrics,
                    "matched_title": raw_it_title or clean_title,
                    "matched_artist": raw_it_artist or "Unknown",
                    "confidence": confidence,
                },
            )

        best_scored: Optional[tuple[int, str, Dict[str, Any]]] = None
        for item in collected:
            scored = _score_candidate(item)
            if scored and (best_scored is None or scored[0] > best_scored[0]):
                best_scored = scored

        return best_scored[2] if best_scored else None

    async def get_lyrics(self, title: str, artist: str = "", duration: int = 0) -> Optional[str]:
        res = await self.get_lyrics_with_meta(title, artist, duration=duration)
        return res["lyrics"] if res else None

    async def verify_cookies_task(self):
        self._refresh_cookie_file(force=True)
        if not self._cookie_text:
            if self.alert_callback:
                try:
                    self.alert_callback("System Alert: cookies.txt was not detected. YouTube streams may face rate limits.")
                except Exception:
                    pass
            return

        loop = asyncio.get_running_loop()

        def _check():
            opts = copy.deepcopy(self.ydl_opts_meta)
            opts["playlistend"] = 1
            opts["ignoreerrors"] = False
            cap_logger = _YtdlCaptureLogger()
            opts["logger"] = cap_logger
            self._attach_cookie_opts(opts, allow_cookie=True)
            with yt_dlp.YoutubeDL(opts) as ydl:
                res = ydl.extract_info("https://www.youtube.com/watch?v=dQw4w9WgXcQ", download=False)
                if not res and cap_logger.errors:
                    raise yt_dlp.utils.DownloadError(" | ".join(cap_logger.errors))
                return res

        try:
            async with self._extract_semaphore:
                info = await asyncio.wait_for(
                    loop.run_in_executor(self.executor, _check),
                    timeout=15.0,
                )
            if not info:
                if self.alert_callback:
                    try:
                        self.alert_callback("YouTube Cookie Alert: Verification check returned empty metadata (cookies may be expired).")
                    except Exception:
                        pass
        except Exception as e:
            err_msg = str(e)
            if any(k in err_msg.lower() for k in ("bot", "sign in", "login", "confirm")):
                if self.alert_callback:
                    try:
                        self.alert_callback(f"YouTube Cookie Alert: Verification triggered or cookies expired: {err_msg[:120]}")
                    except Exception:
                        pass

    def _cleanup_audio_cache(self, max_bytes: int = 1024 * 1024 * 1024):
        cache_dir = os.path.join("/app/uploads" if os.path.exists("/app/uploads") else "uploads", "cache")
        if not os.path.exists(cache_dir):
            return
        try:
            entries = []
            total_size = 0
            for f in os.listdir(cache_dir):
                fp = os.path.join(cache_dir, f)
                if os.path.isfile(fp):
                    st = os.stat(fp)
                    total_size += st.st_size
                    entries.append((st.st_mtime, st.st_size, fp))
            if total_size > max_bytes:
                entries.sort(key=lambda x: x[0])
                for _, size, path in entries:
                    try:
                        os.remove(path)
                        total_size -= size
                    except Exception:
                        pass
                    if total_size <= int(max_bytes * 0.75):
                        break
        except Exception:
            pass

    def get_cached_track_path(self, track_id: str) -> Optional[str]:
        if not track_id:
            return None
        safe_id = re.sub(r"[^0-9A-Za-z_-]", "_", str(track_id))[:80]
        if not safe_id:
            return None
        cache_dir = os.path.join("/app/uploads" if os.path.exists("/app/uploads") else "uploads", "cache")
        target_path = os.path.join(cache_dir, f"{safe_id}.audio")
        if os.path.exists(target_path) and os.path.getsize(target_path) > 10240:
            return target_path
        return None

    async def preload_track_audio(self, stream_url: str, http_headers: Dict[str, Any], track_id: str) -> Optional[str]:
        if not stream_url or not track_id or ".m3u8" in stream_url.lower():
            return None
        if self.yt_proxy and _url_host_matches(stream_url, ("googlevideo.com", "youtube.com", "youtu.be")):
            return None
        if not await self._is_safe_public_url(stream_url):
            return None
        safe_id = re.sub(r"[^0-9A-Za-z_-]", "_", str(track_id))[:80]
        if not safe_id:
            return None
        cache_dir = os.path.join("/app/uploads" if os.path.exists("/app/uploads") else "uploads", "cache")
        try:
            os.makedirs(cache_dir, exist_ok=True)
        except Exception:
            return None

        target_path = os.path.join(cache_dir, f"{safe_id}.audio")
        part_path = os.path.join(cache_dir, f"{safe_id}.{os.getpid()}.{secrets.token_hex(4)}.part")
        if os.path.exists(target_path) and os.path.getsize(target_path) > 10240:
            return target_path

        if len(self._preload_locks) > 200:
            for k in list(self._preload_locks.keys()):
                if len(self._preload_locks) <= 100:
                    break
                lk = self._preload_locks.get(k)
                if lk is not None and not lk.locked():
                    self._preload_locks.pop(k, None)

        track_lock = self._preload_locks.setdefault(safe_id, asyncio.Lock())
        async with track_lock:
            if os.path.exists(target_path) and os.path.getsize(target_path) > 10240:
                return target_path

            session = await self.get_session()
            loop = asyncio.get_running_loop()
            fh = None
            try:
                req_headers = dict(http_headers or {})
                if "User-Agent" not in req_headers:
                    req_headers["User-Agent"] = self.headers["User-Agent"]
                curr_url = stream_url
                resp = None
                for _ in range(5):
                    if not curr_url.startswith(("http://", "https://")) or not await self._is_safe_public_url(curr_url):
                        return None
                    resp = await session.get(
                        curr_url,
                        headers=req_headers,
                        allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=45, connect=5, sock_read=15),
                    )
                    if resp.status in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("Location", "")
                        await resp.release()
                        resp = None
                        if not loc:
                            return None
                        next_url = urllib.parse.urljoin(curr_url, loc)
                        req_headers = self._strip_sensitive_headers_on_cross_origin(curr_url, next_url, req_headers)
                        curr_url = next_url
                        continue
                    break
                if resp is None:
                    return None
                async with resp:
                    if resp.status not in (200, 206):
                        return None
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if any(bad in ctype for bad in ("text/", "application/vnd.apple.mpegurl", "application/x-mpegurl", "application/json", "application/xml")):
                        return None
                    content_length = resp.headers.get("Content-Length")
                    expected_bytes = int(content_length) if content_length and content_length.isdigit() else None
                    if expected_bytes and expected_bytes > 60 * 1024 * 1024:
                        return None

                    fh = await loop.run_in_executor(self.executor, open, part_path, "wb")
                    downloaded_bytes = 0
                    while True:
                        chunk = await resp.content.read(512 * 1024)
                        if not chunk:
                            break
                        downloaded_bytes += len(chunk)
                        if downloaded_bytes > 60 * 1024 * 1024:
                            return None
                        await loop.run_in_executor(self.executor, fh.write, chunk)

                    await loop.run_in_executor(self.executor, fh.close)
                    fh = None

                    if expected_bytes and downloaded_bytes < expected_bytes:
                        return None

                    if os.path.exists(part_path) and os.path.getsize(part_path) > 10240:
                        os.replace(part_path, target_path)
                        await loop.run_in_executor(self.executor, self._cleanup_audio_cache)
                        return target_path
            except Exception:
                pass
            finally:
                if fh is not None:
                    try:
                        await loop.run_in_executor(self.executor, fh.close)
                    except Exception:
                        pass
                if os.path.exists(part_path):
                    try:
                        os.remove(part_path)
                    except Exception:
                        pass
            return None