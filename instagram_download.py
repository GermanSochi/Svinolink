from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from threading import Lock

import random
from contextlib import asynccontextmanager
from typing import AsyncIterator
from urllib.parse import urlsplit

import aiohttp
import aiohttp_socks

from config import settings
from instagram_urls import clean_instagram_url, is_instagram_media_url

logger = logging.getLogger(__name__)

TELEGRAM_MAX_BYTES = 52_428_800  # 50 MiB
INSTAGRAM_REQUEST_TIMEOUT = 20
DOWNLOAD_TOTAL_TIMEOUT_SEC = 90  # Render free tier — медленная сеть
DOWNLOAD_CHUNK_SIZE = 262144

_USER_AGENTS: list[str] = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Safari/605.1.15",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8 Pro) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 14; SM-S928B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (iPad; CPU OS 18_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Mobile/15E148 Safari/604.1",
]

def _random_ua() -> str:
    return random.choice(_USER_AGENTS)


# --- SOCKS5 proxy (xray local) ---
# yt-dlp/curl понимают socks5h://; python-socks/aiohttp-socks — только socks5:// (+ rdns).
PROXY_URL = os.environ.get("PROXY_URL", "socks5h://127.0.0.1:10808")
PROXY_ENABLED = os.environ.get("PROXY_ENABLED") == "1"


def _aiohttp_proxy_url(url: str) -> tuple[str, dict]:
    """Нормализует proxy URL для aiohttp-socks. Возвращает (url, from_url kwargs)."""
    raw = (url or "").strip()
    if raw.startswith("socks5h://"):
        return "socks5://" + raw[len("socks5h://"):], {"rdns": True}
    return raw, {}


@asynccontextmanager
async def _aiohttp_session(*, direct: bool = False) -> AsyncIterator[aiohttp.ClientSession]:
    timeout = aiohttp.ClientTimeout(total=INSTAGRAM_REQUEST_TIMEOUT)
    connector = None
    if PROXY_ENABLED and not direct:
        proxy_url, proxy_kw = _aiohttp_proxy_url(PROXY_URL)
        connector = aiohttp_socks.ProxyConnector.from_url(proxy_url, **proxy_kw)
    session = aiohttp.ClientSession(
        timeout=timeout, connector=connector,
        headers={"User-Agent": _random_ua()})
    try:
        yield session
    finally:
        await session.close()

RENDER_IP_BLOCK_MSG = (
    "❌ Ошибка: Сервера Instagram заблокировали IP-адрес хостинга Render. "
    "Требуются прокси или cookies."
)
COOKIES_EXPIRED_MSG = (
    "❌ Сессия Instagram истекла или сброшена. "
    "Обновите data/cookies.txt (Netscape) и перезапустите бот на Render."
)

INSTAGRAM_PAUSED_MSG = (
    "🐷 **Instagram на паузе** — бот **не заходит** в аккаунт и **не качает** видео.\n\n"
    "💬 Свин, поиск и память чата работают как обычно."
)

_ADMIN_COOKIES_ALERT = (
    "⚠️ **Instagram cookies протухли!**\n\n"
    "Пользователь попытался скачать видео, но сессия истекла.\n"
    "🔧 Обнови `INSTAGRAM_COOKIES_JSON` на Render."
)

_ADMIN_COOKIES_EXPIRING_SOON = (
    "⏳ **Instagram cookies скоро протухнут!**\n\n"
    "Куки `{name}` истекает **{days_left}д** ({date}).\n"
    "🔧 Обнови `INSTAGRAM_COOKIES_JSON` на Render заранее."
)

COOKIE_CHECK_INTERVAL_SEC = 6 * 3600  # каждые6 часов
COOKIE_WARN_DAYS = 3  # предупреждать за3 дня

_client = None
_last_admin_alert_ts: float = 0  # чтобы не спамить
_last_cookie_warn_ts: float = 0  # превентивное предупреждение
_instagrapi_lock: asyncio.Lock | None = None  # защита от конкурентного доступа


def _get_instagrapi_lock() -> asyncio.Lock:
    global _instagrapi_lock
    if _instagrapi_lock is None:
        _instagrapi_lock = asyncio.Lock()
    return _instagrapi_lock


async def _notify_admin_cookies_expired(bot) -> None:
    """Отправляет уведомление админу один раз в час при протухании cookies."""
    global _last_admin_alert_ts
    now = time.time()
    if now - _last_admin_alert_ts < 3600:
        return
    _last_admin_alert_ts = now
    try:
        for admin_id in settings.admin_ids:
            await bot.send_message(admin_id, _ADMIN_COOKIES_ALERT, parse_mode="Markdown")
    except Exception as exc:
        logger.warning("Failed to notify admin about expired cookies: %s", exc)


def _parse_cookie_expirations() -> list[tuple[str, float]]:
    """Возвращает [(name, expiry_ts), ...] из cookies (файл или env)."""
    result: list[tuple[str, float]] = []

    # Из файла
    path = _cookies_file()
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                try:
                    exp = float(parts[4])
                    if exp > 0:
                        result.append((parts[5], exp))
                except (ValueError, IndexError):
                    pass
        return result

    # Из env — не можем узнать expiry, но проверяем наличие ключевых cookies
    env = _load_cookies_from_env()
    if env:
        # sessionid обычно живет ~90 дней, ds_user_id ~90 дней
        # Без expiry не можем предупредить заранее
        pass
    return result


async def _check_cookie_expiration(bot) -> None:
    """Проверяет сроки годности cookies и предупреждает админа за3 дня."""
    global _last_cookie_warn_ts
    import datetime

    now = time.time()
    if now - _last_cookie_warn_ts < 12 * 3600:  # не чаще раза в12 часов
        return

    expirations = _parse_cookie_expirations()
    if not expirations:
        return

    warn_threshold = COOKIE_WARN_DAYS * 86400
    for name, exp_ts in expirations:
        remaining = exp_ts - now
        if 0 < remaining < warn_threshold:
            _last_cookie_warn_ts = now
            days_left = int(remaining /86400)
            date_str = datetime.datetime.fromtimestamp(exp_ts).strftime("%Y-%m-%d")
            msg = _ADMIN_COOKIES_EXPIRING_SOON.format(
                name=name, days_left=days_left, date=date_str
            )
            try:
                for admin_id in settings.admin_ids:
                    await bot.send_message(admin_id, msg, parse_mode="Markdown")
            except Exception as exc:
                logger.warning("Failed to notify admin about expiring cookies: %s", exc)
            break


async def cookie_health_loop(bot) -> None:
    """Фоновая задача: проверяет cookies каждые6 часов."""
    while True:
        await asyncio.sleep(COOKIE_CHECK_INTERVAL_SEC)
        try:
            await _check_cookie_expiration(bot)
        except Exception as exc:
            logger.warning("cookie_health_loop error: %s", exc)


async def ig_status_report() -> str:
    """Возвращает текстовый отчёт о состоянии Instagram для админа."""
    import datetime

    lines = ["📊 **Instagram Status**\n"]

    # Cookies source
    path = _cookies_file()
    env_cookies = _load_cookies_from_env()
    if path.is_file():
        lines.append(f"📁 Файл: `{path}` ({path.stat().st_size}б)")
    elif env_cookies:
        lines.append("📁 Источник: ENV `INSTAGRAM_COOKIES_JSON`")
    else:
        lines.append("📁 Источник: ❌ не найден")

    # Client status
    lines.append(f"🔑 Клиент: {'✅ готов' if _client and _ready else '❌ не инициализирован'}")
    lines.append(f"🍪 Cookies loaded: {_cookies_loaded}")

    # Cookie expirations
    expirations = _parse_cookie_expirations()
    if expirations:
        now = time.time()
        lines.append("\n📅 **Сроки годности cookies:**")
        for name, exp_ts in sorted(expirations, key=lambda x: x[1]):
            remaining = exp_ts - now
            date_str = datetime.datetime.fromtimestamp(exp_ts).strftime("%Y-%m-%d")
            if remaining <0:
                lines.append(f"  ❌ `{name}` — протух {date_str}")
            elif remaining <3 *86400:
                days = int(remaining /86400)
                lines.append(f"  ⚠️ `{name}` — истекает через {days}д ({date_str})")
            else:
                days = int(remaining /86400)
                lines.append(f"  ✅ `{name}` — {days}д ({date_str})")

    # Paused status
    if settings.instagram_paused:
        lines.append("\n⏸️ Instagram на паузе")

    return "\n".join(lines)
_client_lock = Lock()
_ready = False
_cookies_loaded = False
_download_semaphore = asyncio.Semaphore(3)  # макс 3 параллельных скачивания


def _downloads_dir() -> Path:
    d = settings.downloads_dir
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cookies_file() -> Path:
    return settings.instagram_cookies_file


def _parse_netscape_cookie_dict(path: Path) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            cookies[parts[5]] = parts[6]
    return cookies


def _load_cookies_from_env() -> dict[str, str] | None:
    """Загружает cookies из env INSTAGRAM_COOKIES_JSON.

    Поддерживает:
    - Netscape format (многострочный, с табами)
    - Pipe-separated Netscape: cookie1|cookie2|cookie3
    - Simple key=value: sessionid=XXX|ds_user_id=YYY (самый надёжный для Render UI)
    """
    raw = os.environ.get("INSTAGRAM_COOKIES_JSON", "").strip()
    if not raw:
        return None

    cookies: dict[str, str] = {}

    # Формат 1: key=value|key=value (самый надёжный для Render)
    if "=" in raw and "\t" not in raw:
        for part in raw.split("|"):
            part = part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                k, v = k.strip(), v.strip()
                if k and v:
                    cookies[k] = v
        return cookies if cookies else None

    # Формат 2: pipe-separated Netscape (табы внутри)
    if "\n" not in raw and "|" in raw:
        lines = [l.strip() for l in raw.split("|") if l.strip()]
    else:
        lines = raw.splitlines()

    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            cookies[parts[5]] = parts[6]
    return cookies if cookies else None


def _parse_netscape_cookies_as_dict(path: Path) -> dict[str, str]:
    jar = MozillaCookieJar()
    jar.load(str(path), ignore_discard=True, ignore_expires=True)
    return {c.name: c.value for c in jar}


def _apply_netscape_cookies(cl, path: Path) -> None:
    cookie_dict = _parse_netscape_cookie_dict(path)
    if not cookie_dict:
        raise ValueError(f"файл cookies пустой или неверного формата: {path}")

    sessionid = cookie_dict.get("sessionid", "")
    jar = _parse_netscape_cookies_as_dict(path)
    cl.private.cookies.update(jar)
    cl.public.cookies.update(jar)
    cl.settings["cookies"] = dict(cookie_dict)
    if sessionid and cookie_dict.get("ds_user_id"):
        cl.authorization_data = {
            "ds_user_id": str(cookie_dict["ds_user_id"]),
            "sessionid": sessionid,
            "should_use_header_over_cookies": True,
        }
    cl.init()
    logger.info("instagrapi: Netscape cookies loaded from %s (user_id=%s)", path, cl.user_id)


def _load_cookies_into_client(cl, path: Path) -> None:
    """JSON settings instagrapi или Netscape cookies.txt (как в браузере)."""
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    first = lines[0].strip().lower() if lines else ""
    if first.startswith("# netscape") or (lines and "\t" in lines[0]):
        _apply_netscape_cookies(cl, path)
        return
    try:
        cl.load_settings(path)
        logger.info("instagrapi: settings loaded from %s", path)
    except Exception:
        _apply_netscape_cookies(cl, path)


def _apply_env_cookies(cl) -> None:
    """Применяет cookies из INSTAGRAM_COOKIES_JSON env var напрямую в клиент."""
    env_cookies = _load_cookies_from_env()
    if not env_cookies:
        return
    sessionid = env_cookies.get("sessionid", "")
    cl.private.cookies.update(env_cookies)
    cl.public.cookies.update(env_cookies)
    cl.settings["cookies"] = dict(env_cookies)
    if sessionid and env_cookies.get("ds_user_id"):
        cl.authorization_data = {
            "ds_user_id": str(env_cookies["ds_user_id"]),
            "sessionid": sessionid,
            "should_use_header_over_cookies": True,
        }
    cl.init()
    logger.info("instagrapi: env cookies applied (user_id=%s)", cl.user_id)


def _new_instagram_client():
    from instagrapi import Client

    return Client(request_timeout=INSTAGRAM_REQUEST_TIMEOUT)


def _build_client():
    """Синхронная инициализация instagrapi — вызывается один раз при старте."""
    global _client, _ready, _cookies_loaded

    with _client_lock:
        if _client is not None:
            _ready = True
            return _client

        cl = _new_instagram_client()
        cookies_path = _cookies_file()
        session_file = settings.instagram_session_file
        user = settings.instagram_username.strip()
        password = settings.instagram_password.strip()
        _cookies_loaded = False

        logger.info("instagrapi _build_client: file=%s env=%s",
                     cookies_path.is_file(), bool(_load_cookies_from_env()))

        if cookies_path.is_file():
            try:
                _load_cookies_into_client(cl, cookies_path)
                _cookies_loaded = True
            except Exception as exc:
                logger.error("instagrapi cookies load failed (%s): %s", cookies_path, exc)
                raise RuntimeError(COOKIES_EXPIRED_MSG) from exc
        elif _load_cookies_from_env():
            try:
                _apply_env_cookies(cl)
                _cookies_loaded = True
            except Exception as exc:
                logger.error("instagrapi env cookies failed: %s", exc)
                raise RuntimeError(COOKIES_EXPIRED_MSG) from exc
        elif session_file.is_file():
            try:
                cl.load_settings(session_file)
                logger.info("instagrapi: settings loaded from %s", session_file)
            except Exception as exc:
                logger.warning("instagrapi session load failed: %s", exc)
                cl = _new_instagram_client()

        cl.request_timeout = INSTAGRAM_REQUEST_TIMEOUT

        if not _cookies_loaded and user and password:
            try:
                cl.login(user, password)
                session_file.parent.mkdir(parents=True, exist_ok=True)
                cl.dump_settings(session_file)
                logger.info("instagrapi: login OK")
            except Exception as exc:
                logger.warning("instagrapi login failed: %s", exc)

        if cookies_path.is_file() and cl.user_id is None:
            raise RuntimeError(COOKIES_EXPIRED_MSG)

        _client = cl
        _ready = True
        logger.info(
            "instagrapi: client ready (cookies=%s user_id=%s)",
            _cookies_loaded,
            cl.user_id,
        )
        return _client


def scrub_instagram_secrets() -> None:
    """На паузе удаляем cookies/сессию с диска — чтобы instagrapi не дёргал Instagram."""
    if not settings.instagram_paused:
        return
    for path in (settings.instagram_cookies_file, settings.instagram_session_file):
        try:
            if path.is_file():
                path.unlink()
                logger.info("Instagram pause: removed %s", path)
        except OSError as exc:
            logger.warning("Instagram pause: could not remove %s: %s", path, exc)


def init_instagram_downloader() -> None:
    """Вызов при старте приложения (Render on_startup)."""
    scrub_instagram_secrets()
    if settings.instagram_paused:
        logger.info("Instagram downloader: PAUSED (INSTAGRAM_PAUSED)")
        return
    if not settings.instagram_has_credentials():
        logger.info("Instagram downloader: no cookies/session — skip init")
        return
    try:
        _build_client()
    except Exception as exc:
        logger.error("instagrapi init failed (downloads may fail): %s", exc, exc_info=True)


def _get_client():
    return _build_client()  # _build_client has internal lock + None-check


def _dest_path() -> Path:
    return _downloads_dir() / f"{uuid.uuid4().hex}.mp4"


def _dest_path_image() -> Path:
    return _downloads_dir() / f"{uuid.uuid4().hex}.jpg"


def is_photo_file(path: Path) -> bool:
    """Check if downloaded file is an image based on extension."""
    return path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}


# ── Private API: самый быстрый путь ──────────────────────────────────

_SHORTCODE_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"

def _shortcode_to_media_id(shortcode: str) -> int:
    """Конвертирует shortcode в numeric media_id (base64-like)."""
    result = 0
    for ch in shortcode:
        result = result * 64 + _SHORTCODE_CHARS.index(ch)
    return result


def _extract_shortcode(url: str) -> str | None:
    """Извлекает shortcode/media_id из URL.

    Поддерживает: /reel/XXX, /p/XXX, /tv/XXX, /stories/user/ID, /s/ID?story_media_id=XXX
    """
    import re
    from urllib.parse import urlparse, parse_qs

    # Stories: /stories/username/3121992728853110933
    m = re.search(r"/stories/[^/]+/(\d+)", url)
    if m:
        return m.group(1)

    # Highlights: /s/XXX?story_media_id=1823418211811645388
    if "/s/" in url:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        story_id = qs.get("story_media_id", [None])[0]
        if story_id:
            return story_id
        # Fallback: extract base64 ID from path
        m = re.search(r"/s/([A-Za-z0-9_-]+)", url)
        if m:
            return m.group(1)

    # Reels/Posts: /reel/XXX, /p/XXX, /tv/XXX
    m = re.search(r"/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", url)
    return m.group(1) if m else None


def _load_cookies_dict() -> dict[str, str]:
    """Загружает cookies для HTTP-запросов: файл + ENV (ENV перекрывает)."""
    path = _cookies_file()
    file_cookies = _parse_netscape_cookie_dict(path) if path.is_file() else {}
    env_cookies = _load_cookies_from_env() or {}
    return {**file_cookies, **env_cookies}


@dataclass(frozen=True)
class InstagramSource:
    video_url: str = ""
    photo_urls: tuple[str, ...] = ()
    caption: str = ""
    size: int | None = None
    direct_connection: bool = False
    audio_url: str = ""


async def _private_source(url: str) -> InstagramSource | None:
    cookies = _load_cookies_dict()
    if not cookies.get("sessionid"):
        return None

    headers = {
        "User-Agent": "Instagram 275.0.0.27.98 Android",
        "X-IG-App-ID": "936619743392459",
        "Accept": "*/*",
        "Accept-Language": "en-US",
    }

    shortcode = _extract_shortcode(url)
    if not shortcode:
        return None
    if "/stories/" in url or "/s/" in url:
        if not shortcode.isdecimal():
            return None
        api_url = f"https://i.instagram.com/api/v1/media/{shortcode}/info/"
    else:
        api_url = f"https://www.instagram.com/api/v1/media/{_shortcode_to_media_id(shortcode)}/info/"

    try:
        async with _aiohttp_session() as _s:
            async with _s.get(api_url, headers=headers, cookies=cookies) as resp:
                if resp.status != 200:
                    logger.info("private API %s returned %s", shortcode, resp.status)
                    return None
                data = await resp.json()
        media = data.get("items", [{}])[0]

        caption = media.get("caption") or ""
        if isinstance(caption, dict):
            caption = caption.get("text") or ""
        items = media.get("carousel_media") or [media]
        for item in [media, *(media.get("carousel_media") or ())]:
            for version in item.get("video_versions") or ():
                if version.get("url", "").startswith("https://"):
                    size = version.get("file_size")
                    return InstagramSource(video_url=version["url"], caption=caption,
                                           size=size if isinstance(size, int) else None)

        if any(part in url for part in ("/reel/", "/reels/", "/tv/")):
            return None
        if not all(item.get("media_type") == 1 for item in items):
            return None
        photos = []
        for item in items:
            candidates = item.get("image_versions2", {}).get("candidates")
            if candidates and candidates[0].get("url"):
                photos.append(candidates[0]["url"])
        if photos:
            return InstagramSource(photo_urls=tuple(photos), caption=caption)
    except Exception as exc:
        logger.info("Instagram metadata unavailable: %s", type(exc).__name__)
    return None


async def _download_source(source: InstagramSource, post_url: str) -> tuple[list[Path], str]:
    from bot_messages import video_too_heavy_message

    if source.audio_url:
        return [await download_muxed_source(source, post_url)], source.caption
    urls = (source.video_url,) if source.video_url else source.photo_urls
    paths: list[Path] = []
    try:
        async with _aiohttp_session(direct=source.direct_connection) as session:
            for url in urls:
                dest = _dest_path() if source.video_url else _dest_path_image()
                try:
                    async with session.get(url) as resp:
                        resp.raise_for_status()
                        if resp.content_type.startswith("text/"):
                            raise ValueError("Instagram вернул страницу вместо медиа")
                        if resp.content_length and resp.content_length > TELEGRAM_MAX_BYTES:
                            raise MediaTooLargeError(video_too_heavy_message(post_url))
                        with dest.open("wb") as output:
                            async for chunk in resp.content.iter_chunked(DOWNLOAD_CHUNK_SIZE):
                                if output.tell() + len(chunk) > TELEGRAM_MAX_BYTES:
                                    raise MediaTooLargeError(video_too_heavy_message(post_url))
                                output.write(chunk)
                    if dest.stat().st_size < 1024:
                        raise ValueError("Пустой медиафайл")
                    paths.append(dest)
                except (aiohttp.ClientError, OSError):
                    if source.video_url:
                        raise
                finally:
                    if dest not in paths:
                        remove_file(dest)
        if not paths:
            raise ValueError("Нет медиа для отправки")
        return paths, source.caption
    except BaseException:
        remove_files(paths)
        raise


async def _download_via_private_api(url: str) -> tuple[list[Path], str] | None:
    source = await _private_source(url)
    if source is None:
        return None
    try:
        return await _download_source(source, url)
    except MediaTooLargeError:
        raise
    except Exception as exc:
        logger.info("Instagram media download failed: %s", type(exc).__name__)
        return None


async def _run_ytdlp(url: str, work: str, options: list[str], timeout: int, *,
                     public: bool = False, via_proxy: bool = False, playlist_items: str = "1") -> bytes:
    cmd = ["yt-dlp", "--ignore-config", "--no-cache-dir", "--yes-playlist" if playlist_items != "1" else "--no-playlist",
           "--playlist-items", playlist_items, "--no-progress", "--no-warnings",
           "--socket-timeout", "10", "--retries", "1", *options]
    if public:
        cmd.extend(["--proxy", PROXY_URL if via_proxy and PROXY_ENABLED else ""])
    elif PROXY_ENABLED:
        cmd.extend(["--proxy", PROXY_URL])
    cookies = _cookies_file()
    if not public and cookies.is_file():
        # yt-dlp saves its cookie jar on exit. Give each job a private copy.
        job_cookies = Path(work) / "cookies.txt"
        shutil.copyfile(cookies, job_cookies)
        cmd.extend(["--cookies", str(job_cookies)])
    proc = await asyncio.create_subprocess_exec(
        *cmd, "--", url, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.communicate()
    if proc.returncode:
        raise RuntimeError(f"yt-dlp: {stderr.decode(errors='replace')[-240:].strip()}")
    return stdout


async def _ytdlp_source(url: str, *, public: bool, via_proxy: bool = False) -> InstagramSource | None:
    with tempfile.TemporaryDirectory() as work:
        options = ["--dump-single-json", "-f", "b[ext=mp4][protocol=https]/bv[ext=mp4][protocol=https]"]
        raw = await _run_ytdlp(url, work, options, timeout=12, public=public, via_proxy=via_proxy)
    info = json.loads(raw)
    if "entries" in info:
        info = next((entry for entry in info["entries"] if entry), {})
    return _source_from_formats(info, direct_connection=public and not via_proxy)


def _source_from_formats(info: dict, *, direct_connection: bool) -> InstagramSource | None:
    # yt-dlp lists formats in increasing order of preference. A selected video-only
    # track may coexist with a complete MP4 or a separate AAC audio track.
    formats = [info, *reversed(info.get("formats") or [])]
    streams = [f for f in formats if f.get("protocol") == "https"
               and urlsplit(f.get("url") or "").scheme == "https" and not f.get("requested_formats")]
    videos = [f for f in streams if f.get("ext") == "mp4" and f.get("vcodec") != "none"]
    if not videos:
        return None
    video = next((f for f in videos if f.get("acodec") != "none"), videos[0])
    audio_url = ""
    if video.get("acodec") == "none":
        audio_url = next((f["url"] for f in streams if f.get("ext") == "m4a"
                          and f.get("vcodec") == "none" and f.get("acodec") != "none"), "")
    return InstagramSource(video_url=video["url"], audio_url=audio_url, size=video.get("filesize"),
                           caption=info.get("description") or "", direct_connection=direct_connection)


async def download_muxed_source(source: InstagramSource, post_url: str) -> Path:
    tracks = []
    try:
        for url in (source.video_url, source.audio_url):
            paths, _ = await _download_source(InstagramSource(video_url=url, direct_connection=source.direct_connection), post_url)
            tracks.extend(paths)
        with tempfile.TemporaryDirectory(dir=_downloads_dir()) as work:
            output = Path(work) / "media.mp4"
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(tracks[0]), "-i", str(tracks[1]),
                "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart", str(output),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                await asyncio.wait_for(proc.wait(), 30)
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    await proc.wait()
            if proc.returncode or not output.is_file():
                raise ValueError("Could not combine Instagram tracks")
            check_file_size(output, source_url=post_url)
            return output.replace(_dest_path())
    finally:
        remove_files(tracks)


async def resolve_instagram_source(url: str) -> InstagramSource | None:
    """Keep anonymous public lookup independent of the authenticated proxy route."""
    has_credentials = settings.instagram_has_credentials()
    if "/stories/" in url or "/s/" in url:
        return await _private_source(url) if has_credentials else None
    lookups = [_ytdlp_source(url, public=True)]
    if has_credentials and "/share/" not in url:
        lookups.append(asyncio.wait_for(_private_source(url), timeout=12))
    elif PROXY_ENABLED:
        lookups.append(_ytdlp_source(url, public=False))
    tasks = [asyncio.create_task(lookup) for lookup in lookups]
    try:
        for result in asyncio.as_completed(tasks):
            try:
                source = await result
            except Exception as exc:
                logger.info("Instagram source lookup failed: %s", type(exc).__name__)
                continue
            if source is not None:
                return source
        return None
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _download_ytdlp_video(url: str, *, public: bool = False, via_proxy: bool = False,
                                playlist_items: str = "1") -> Path:
    """Скачивает MP4, объединяя раздельные видео- и аудиодорожки при необходимости."""
    with tempfile.TemporaryDirectory(dir=_downloads_dir()) as work:
        options = ["--max-filesize", str(TELEGRAM_MAX_BYTES),
                   "-f", "b[ext=mp4]/bv[ext=mp4]+ba[ext=m4a]/bv[ext=mp4]",
                   "--merge-output-format", "mp4", "-o", str(Path(work) / "media.%(ext)s")]
        await _run_ytdlp(url, work, options, timeout=45, public=public, via_proxy=via_proxy,
                         playlist_items=playlist_items)
        media = Path(work) / "media.mp4"
        if not media.is_file() or media.stat().st_size < 1024:
            raise RuntimeError("yt-dlp не вернул видеофайл")
        check_file_size(media, source_url=url)
        dest = _dest_path()
        media.replace(dest)
        return dest


def _is_timeout_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    msg = str(exc).lower()
    return "timeout" in msg or "timed out" in msg


def _is_session_error(exc: Exception) -> bool:
    from instagrapi.exceptions import ClientLoginRequired, LoginRequired

    if isinstance(exc, (ClientLoginRequired, LoginRequired)):
        return True
    msg = str(exc).lower()
    needles = (
        "login_required",
        "login required",
        "please wait",
        "challenge",
        "checkpoint",
        "consent_required",
        "sessionid",
        "session expired",
        "user_has_logged_out",
    )
    return any(n in msg for n in needles)


def _is_block_or_network_error(exc: Exception) -> bool:
    from instagrapi.exceptions import ClientError, ClientLoginRequired

    if _is_session_error(exc):
        return False
    if isinstance(exc, (ClientError, ClientLoginRequired, ConnectionError, TimeoutError, OSError)):
        return True
    msg = str(exc).lower()
    needles = (
        "403",
        "401",
        "429",
        "blocked",
        "forbidden",
        "timeout",
        "connection",
        "connect",
        "ssl",
        "proxy",
        "sentry",
    )
    return any(n in msg for n in needles)


RENDER_NETWORK_BLOCK_MSG = (
    "🐷 Instagram **временно блокирует** запросы с сервера.\n\n"
    "⏳ Попробуй ещё раз через минуту — обычно помогает."
)


def _runtime_error_for(exc: Exception) -> RuntimeError:
    if _is_timeout_error(exc):
        return RuntimeError(
            "❌ Instagram не ответил вовремя после нескольких попыток. "
            "Отправь ссылку ещё раз."
        )
    if _is_session_error(exc):
        return RuntimeError(COOKIES_EXPIRED_MSG)
    if _cookies_loaded and _is_block_or_network_error(exc):
        # Сетевая ошибка ≠ протухшие cookies. Показываем пользователю, не молчим.
        return RuntimeError(RENDER_NETWORK_BLOCK_MSG)
    if _is_block_or_network_error(exc):
        return RuntimeError(RENDER_IP_BLOCK_MSG)
    return RuntimeError(f"❌ Ошибка instagrapi: {exc}")


class MediaTooLargeError(ValueError):
    """Файл превышает лимит загрузки бота."""


def check_file_size(path: Path, *, source_url: str = "") -> None:
    from bot_messages import video_too_heavy_message

    size = os.path.getsize(path)
    if size > TELEGRAM_MAX_BYTES:
        path.unlink(missing_ok=True)
        raise MediaTooLargeError(video_too_heavy_message(source_url or None))


async def _download_instagram_video_once(clean: str) -> Path:
    t_lock = time.monotonic()
    async with _get_instagrapi_lock():
        lock_wait_ms = int((time.monotonic() - t_lock) * 1000)
        if lock_wait_ms > 100:
            logger.info("instagrapi-video lock-wait %dms for %s", lock_wait_ms, clean)
        def _sync() -> Path:
            cl = _get_client()
            if cl.user_id is None and _cookies_file().is_file():
                raise RuntimeError(COOKIES_EXPIRED_MSG)

            media_pk = cl.media_pk_from_url(clean)
            folder = _downloads_dir()

            try:
                raw_path = cl.clip_download(media_pk, folder=folder)
            except Exception as exc:
                if _is_timeout_error(exc):
                    raise
                logger.info("clip_download failed, trying video_download: %s", exc)
                raw_path = cl.video_download(media_pk, folder=folder)

            # Переименовываем вместо копирования — экономим время и диск
            dest = _dest_path()
            os.rename(str(raw_path), str(dest))
            check_file_size(dest, source_url=clean)
            logger.info("instagrapi OK %s -> %s (%s bytes)", clean, dest, dest.stat().st_size)
            return dest

        return await asyncio.to_thread(_sync)


async def _download_photo_via_instagrapi(url: str) -> tuple[list[Path], str] | None:
    """Скачивание фото через instagrapi.photo_download (тот же клиент, что и для видео).

    Использует media_info_v1 + photo_download_by_url. Работает в thread pool,
    чтобы не блокировать async event loop.
    """
    t_lock = time.monotonic()
    async with _get_instagrapi_lock():
        lock_wait_ms = int((time.monotonic() - t_lock) * 1000)
        if lock_wait_ms > 100:
            logger.info("instagrapi-photo lock-wait %dms for %s", lock_wait_ms, url)
        def _sync() -> tuple[list[Path], str]:
            cl = _get_client()
            if cl.user_id is None and _cookies_file().is_file():
                raise RuntimeError(COOKIES_EXPIRED_MSG)
            media_pk = cl.media_pk_from_url(url)
            media = cl.media_info(media_pk)
            folder = _downloads_dir()

            # media_type: 1=photo, 2=video, 8=album
            if media.media_type not in (1, 8) or any(r.media_type != 1 for r in media.resources or []):
                return None

            paths: list[Path] = []

            # Для альбомов (media_type==8) thumbnail_url ОТСУТСТВУЕТ — берём из resources
            if media.resources:
                for res in media.resources:
                    if res.media_type == 1 and res.thumbnail_url:
                        p = cl.photo_download_by_url(res.thumbnail_url, folder=folder)
                        paths.append(p)
            elif media.media_type == 1 and media.thumbnail_url:
                # Одиночное фото (media_type==1) — thumbnail_url = largest candidate
                p = cl.photo_download_by_url(media.thumbnail_url, folder=folder)
                paths.append(p)
            else:
                # Fallback: пробуем media_info_v1 напрямую
                try:
                    raw = cl.media_info_v1(media_pk)
                    if hasattr(raw, "resources") and raw.resources:
                        for res in raw.resources:
                            if res.media_type == 1 and res.thumbnail_url:
                                p = cl.photo_download_by_url(res.thumbnail_url, folder=folder)
                                paths.append(p)
                    elif raw.media_type == 1 and raw.thumbnail_url:
                        p = cl.photo_download_by_url(raw.thumbnail_url, folder=folder)
                        paths.append(p)
                except Exception as v1_exc:
                    logger.warning("instagrapi media_info_v1 fallback failed: %s", v1_exc)

            if not paths:
                raise RuntimeError("instagrapi: no photo URL found")

            caption = media.caption_text or ""
            # Перемещаем в стандартные имена
            result: list[Path] = []
            for p in paths:
                dest = _dest_path_image()
                os.rename(str(p), str(dest))
                check_file_size(dest, source_url=url)
                result.append(dest)
            logger.info("instagrapi-photo OK %s -> %d images (%s bytes total)", url, len(result), sum(d.stat().st_size for d in result))
            return result, caption

        return await asyncio.to_thread(_sync)


async def download_instagram_video(
    url: str, *, source: InstagramSource | None = None, source_lookup_done: bool = False,
) -> tuple[list[Path], str]:
    from bot_stats import DownloadStat, bot_stats

    if settings.instagram_paused:
        raise RuntimeError(INSTAGRAM_PAUSED_MSG)
    clean = clean_instagram_url(url)
    if not is_instagram_media_url(clean):
        raise ValueError("Нужна ссылка на публикацию Instagram")

    started = time.monotonic()
    has_credentials = settings.instagram_has_credentials() and "/share/" not in clean
    method = "private-api"
    try:
        result = None
        if source is not None:
            method = "cdn-upload"
            try:
                result = await _download_source(source, clean)
            except MediaTooLargeError:
                raise
            except Exception as exc:
                logger.info("Resolved media unavailable; refreshing from Instagram: %s", type(exc).__name__)
        if result is None and has_credentials and (source is not None or not source_lookup_done):
            method = "private-api"
            result = await _download_via_private_api(clean)
        if result is None:
            method = "yt-dlp"
            try:
                result = [await _download_ytdlp_video(clean)], ""
            except MediaTooLargeError:
                raise
            except Exception as exc:
                if not has_credentials:
                    raise
                logger.info("yt-dlp failed for %s: %s", clean, exc)

        if result is None and "/p/" in clean:
            method = "instagrapi-photo"
            try:
                result = await _download_photo_via_instagrapi(clean)
            except MediaTooLargeError:
                raise
            except Exception as exc:
                logger.info("photo lookup failed for %s: %s", clean, exc)

        if result is None:
            method = "instagrapi-video"
            try:
                result = [await _download_instagram_video_once(clean)], ""
            except (ValueError, RuntimeError):
                raise
            except Exception as exc:
                raise _runtime_error_for(exc) from exc
    except Exception as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        bot_stats.record_download(DownloadStat(clean, False, method, 0, elapsed, time.time(), str(exc)[:120]))
        raise

    paths, caption = result
    elapsed = int((time.monotonic() - started) * 1000)
    size = sum(path.stat().st_size for path in paths)
    bot_stats.record_download(DownloadStat(clean, True, method, size, elapsed, time.time()))
    return paths, caption


def remove_file(path: Path | None) -> None:
    if not path:
        return
    try:
        if path.is_file():
            path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("remove_file %s: %s", path, exc)


def remove_files(paths: list[Path] | None) -> None:
    """Удаляет список файлов (для каруселей)."""
    if not paths:
        return
    for p in paths:
        remove_file(p)
