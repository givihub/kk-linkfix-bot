"""kk-linkfix-bot — превращает ссылки Instagram/TikTok/X в группе в инлайн-видео.

Механика: бот видит сообщение со ссылкой, удаляет его и отправляет вместо него
сообщение с видео. Под видео: автор/текст поста (из OG-метатегов фиксера, если
доступны; Instagram метаданные не отдаёт), строка «от кого» (кликабельное имя
отправителя) и инлайн-кнопка со ссылкой на оригинал.
Видео-превью генерируется по скрытому фикс-адресу (link_preview_options.url).
Для удаления чужих сообщений боту нужны права админа («Удаление сообщений»);
без прав бот мягко деградирует: оригинал остаётся, замена всё равно приходит.

Скачивания видео нет — превью отдаёт Telegram, боту хватает минимума ресурсов.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import socket
import tempfile
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime
from html import escape, unescape
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import DefaultResolver
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatType, MessageEntityType, ParseMode
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ChatMemberUpdated,
    LinkPreviewOptions,
    Message,
)

from linkfix import FixedLink, convert

_log_handlers: list[logging.Handler] = [logging.StreamHandler()]
if os.path.isdir("/logs"):  # примонтированный каталог — логи переживают пересборку
    from logging.handlers import RotatingFileHandler

    _log_handlers.append(
        RotatingFileHandler("/logs/bot.log", maxBytes=5_000_000, backupCount=3)
    )
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=_log_handlers,
)
log = logging.getLogger("kk-linkfix-bot")

router = Router()

PROXY_URL = os.getenv("PROXY_URL") or None

# Откуда брать автора и текст поста (og:title / og:description).
# Пусто = для этой платформы текст не подтягиваем.
CAPTION_DOMAINS = {
    "tiktok": os.getenv("TIKTOK_CAPTION_DOMAIN", "tnktok.com"),
    "x": os.getenv("TWITTER_CAPTION_DOMAIN", "fixupx.com"),
    "instagram": os.getenv("INSTAGRAM_CAPTION_DOMAIN", ""),
}

_UA = {"User-Agent": "TelegramBot (like TwitterBot)"}
_BROWSER_UA = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
}
# Лимит размера видео. Облачный Bot API: 45 (потолок Telegram — 50 МБ).
# С локальным Bot API сервером (BOT_API_URL) можно ставить до ~1900.
_MAX_VIDEO = int(os.getenv("MAX_VIDEO_MB", "45")) * 1024 * 1024
# Локальный Bot API сервер (пусто = облачный api.telegram.org)
BOT_API_URL = os.getenv("BOT_API_URL") or None
# Предпочтения качества yt-dlp
_YTDLP_SORT = os.getenv("YTDLP_SORT", "res:720,vcodec:h264")
# Отдельный прокси только для YouTube (yt-dlp): домашний VPN-каскад отдаёт
# googlevideo по 0.2–1 МБ/с, через GW-09 — 5+ МБ/с. Пусто = общий PROXY_URL.
_YT_PROXY = os.getenv("YOUTUBE_PROXY_URL") or os.getenv("MEDIA_PROXY_URL") or PROXY_URL
# SOCKS-прокси для скачивания медиа с CDN и опроса фиксеров (Instagram/TikTok/X).
# Через домашний каскад CDN Instagram местами отдаёт 150 КБ/с (40 МБ = 4 мин),
# через GW-09 — 2.7 МБ/с. При недоступности прокси — откат на прямой путь.
MEDIA_PROXY_URL = os.getenv("MEDIA_PROXY_URL") or None
# YouTube в группах: shorts — только Shorts (по умолчанию), all — любые ролики
# не длиннее YT_GROUP_MAX_MIN минут, off — не трогать. Обычные видео Telegram
# и так играет сам; в личке с ботом ограничений нет.
_YT_GROUP_MODE = os.getenv("YT_GROUP_MODE", "shorts").strip().lower()
_YT_GROUP_MAX_MIN = int(os.getenv("YT_GROUP_MAX_MIN", "30"))


# Маршрут для YouTube: напрямую (через домашний каскад) или через прокси.
# С декабря 2026 YouTube с GW-09 (Москва) недоступен, а в сентябре, наоборот,
# был быстрее каскада — поэтому бот запоминает, какой путь сработал последним,
# и при сбое пробует второй.
_YT_USE_PROXY = False


def _yt_route(alt: bool = False) -> str | None:
    return _YT_PROXY if (_YT_USE_PROXY != alt) else PROXY_URL


def _proxy_for(url: str) -> str | None:
    """Прокси для yt-dlp по адресу: YouTube — свой, остальное — общий."""
    host = urlsplit(url).netloc.lower()
    if host.endswith(("youtube.com", "youtu.be")):
        return _yt_route()
    return PROXY_URL

# Режим тишины: с QUIET_FROM до QUIET_TO часов (по QUIET_TZ) сообщения без звука
_QUIET_TZ = ZoneInfo(os.getenv("QUIET_TZ", "Europe/Moscow"))
_QUIET_FROM = int(os.getenv("QUIET_FROM", "23"))
_QUIET_TO = int(os.getenv("QUIET_TO", "8"))


def _silent_now() -> bool:
    h = datetime.now(_QUIET_TZ).hour
    if _QUIET_FROM > _QUIET_TO:  # интервал через полночь, напр. 23 → 8
        return h >= _QUIET_FROM or h < _QUIET_TO
    return _QUIET_FROM <= h < _QUIET_TO
_OG_PATTERNS = (
    re.compile(
        r'<meta[^>]*?property=["\']og:(title|description)["\'][^>]*?content=["\']([^"\']*)',
        re.I | re.S,
    ),
    re.compile(
        r'<meta[^>]*?content=["\']([^"\']*)["\'][^>]*?property=["\']og:(title|description)',
        re.I | re.S,
    ),
)

_http: aiohttp.ClientSession | None = None
_http_media: aiohttp.ClientSession | None = None  # через MEDIA_PROXY_URL


def _routes() -> list[tuple[str, aiohttp.ClientSession, str | None]]:
    """Пути для запросов к фиксерам/CDN: сначала медиа-прокси, потом прямой."""
    out: list[tuple[str, aiohttp.ClientSession, str | None]] = []
    if _http_media is not None:
        out.append(("proxy", _http_media, None))
    if _http is not None:
        out.append(("direct", _http, PROXY_URL))
    return out


class DoHFallbackResolver(AbstractResolver):
    """Системный DNS, а при отказе — DNS-over-HTTPS (Cloudflare).

    Нужен дома: провайдерский резолвер не отдаёт имена некоторых фиксеров
    (kkinstagram.com), хотя сами серверы доступны. Внешние DNS роутер режет,
    а DoH проходит как обычный HTTPS.
    """

    def __init__(self) -> None:
        self._sys = DefaultResolver()
        self._cache: dict[str, tuple[float, list[str]]] = {}

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        try:
            return await self._sys.resolve(host, port, family)
        except OSError:
            pass
        ips = await self._doh(host)
        if not ips:
            raise OSError(f"DoH: не удалось разрешить {host}")
        return [
            {"hostname": host, "host": ip, "port": port,
             "family": socket.AF_INET, "proto": 0, "flags": socket.AI_NUMERICHOST}
            for ip in ips
        ]

    async def _doh(self, host: str) -> list[str]:
        now = time.time()
        cached = self._cache.get(host)
        if cached and cached[0] > now:
            return cached[1]
        ips: list[str] = []
        try:
            async with aiohttp.ClientSession() as s:  # cloudflare-dns.com резолвится штатно
                async with s.get(
                    "https://cloudflare-dns.com/dns-query",
                    params={"name": host, "type": "A"},
                    headers={"accept": "application/dns-json"},
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as r:
                    j = await r.json(content_type=None)
            ips = [a["data"] for a in j.get("Answer", []) if a.get("type") == 1]
            log.info("DoH: %s → %s", host, ips)
        except Exception as e:  # noqa: BLE001
            log.warning("DoH: %s не разрешён: %s", host, e)
        self._cache[host] = (now + 300, ips)
        return ips

    async def close(self) -> None:
        await self._sys.close()


def _caption_url(fixed: FixedLink) -> str | None:
    domain = CAPTION_DOMAINS.get(fixed.platform)
    if not domain:
        return None
    parts = urlsplit(fixed.embed)
    return urlunsplit((parts.scheme, domain, parts.path, parts.query, ""))


async def _fetch_meta(fixed: FixedLink) -> dict[str, str]:
    """og:title/og:description со страницы фиксера. Fail-soft: {} при любой ошибке."""
    url = _caption_url(fixed)
    if not url or _http is None:
        return {}
    try:
        async with _http.get(
            url,
            proxy=PROXY_URL,
            allow_redirects=True,
            headers=_UA,
            timeout=aiohttp.ClientTimeout(total=4),
        ) as resp:
            ctype = resp.headers.get("Content-Type", "")
            if resp.status != 200 or "html" not in ctype:
                return {}
            raw = await resp.content.read(262_144)
    except Exception:  # noqa: BLE001
        return {}
    html_text = raw.decode("utf-8", "ignore")
    meta: dict[str, str] = {}
    for key, val in _OG_PATTERNS[0].findall(html_text):
        meta.setdefault(key.lower(), unescape(val).strip())
    for val, key in _OG_PATTERNS[1].findall(html_text):
        meta.setdefault(key.lower(), unescape(val).strip())
    return meta


# Редирект на сам соцсеть-сайт = фиксер расписался в бессилии, это не видео
_PLATFORM_HOSTS = ("instagram.com", "tiktok.com", "x.com", "twitter.com")


def _is_platform_host(url: str) -> bool:
    host = urlsplit(url).netloc.split("@")[-1].split(":")[0].lower()
    return any(host == h or host.endswith("." + h) for h in _PLATFORM_HOSTS)


_OG_VIDEO_PATTERNS = (
    re.compile(
        r'<meta[^>]*?property=["\']og:video(?::url)?["\'][^>]*?content=["\']([^"\']+)',
        re.I,
    ),
    re.compile(
        r'<meta[^>]*?content=["\']([^"\']+)["\'][^>]*?property=["\']og:video(?::url)?["\']',
        re.I,
    ),
)


async def _probe_candidate(url: str) -> str | None:
    """Спросить у одного фиксера прямой URL медиа (redirect или og:video)."""
    netloc = urlsplit(url).netloc
    for route, sess, proxy in _routes():
        try:
            return await _probe_once(sess, proxy, url, netloc)
        except Exception as e:  # noqa: BLE001
            log.info("probe %s [%s]: ошибка %s", netloc, route, e or type(e).__name__)
    return None


async def _probe_once(
    sess: aiohttp.ClientSession, proxy: str | None, url: str, netloc: str
) -> str | None:
    """Один запрос к фиксеру. Сетевые ошибки пробрасываются (для отката)."""
    async with sess.get(
        url,
        proxy=proxy,
        allow_redirects=False,
        headers=_UA,
        timeout=aiohttp.ClientTimeout(total=6),
    ) as resp:
        loc = resp.headers.get("Location", "")
        if resp.status in (301, 302, 303, 307, 308) and loc.startswith("http"):
            if _is_platform_host(loc):
                log.info("probe %s: redirect обратно на соцсеть — мимо", netloc)
                return None
            log.info("probe %s: redirect → медиа", netloc)
            return loc
        if resp.status == 200 and "html" in resp.headers.get("Content-Type", ""):
            html_text = (await resp.content.read(262_144)).decode("utf-8", "ignore")
            for pat in _OG_VIDEO_PATTERNS:
                m = pat.search(html_text)
                if m and m.group(1).startswith("http"):
                    log.info("probe %s: og:video → медиа", netloc)
                    return unescape(m.group(1))
        log.info(
            "probe %s: status=%s type=%s — медиа не отдал",
            netloc, resp.status, resp.headers.get("Content-Type", "?"),
        )
    return None


def _media_kind(data: bytes) -> str | None:
    """video | photo | None по сигнатуре файла."""
    head = bytes(data[:64])
    if b"ftyp" in head:
        return "video"
    if head[:3] == b"\xff\xd8\xff" or head[:8] == b"\x89PNG\r\n\x1a\n" or head[:4] == b"RIFF":
        return "photo"
    return None


async def _fetch_media(fixed: FixedLink) -> tuple[str, bytes] | None:
    """Перебрать всю цепочку фиксеров. Приоритет — видео; если видео нет
    нигде, но кто-то отдал картинку (фото-пост) — вернём её."""
    if not _routes():
        return None
    photo: bytes | None = None
    for url in fixed.candidates:
        media_url = await _probe_candidate(url)
        if not media_url:
            continue
        data = await _download_video(media_url)
        if not data:
            # у некоторых фиксеров (vxinstagram) файл генерируется с задержкой —
            # одна повторная попытка после короткой паузы
            await asyncio.sleep(2.5)
            data = await _download_video(media_url)
        if not data:
            continue
        kind = _media_kind(data)
        if kind == "video":
            return "video", data
        if kind == "photo" and photo is None:
            log.info("Фиксер %s отдал картинку — запомню, ищу видео дальше", urlsplit(url).netloc)
            photo = data
    if photo is not None:
        return "photo", photo
    log.warning("Медиа не найдено ни у одного фиксера: %s", fixed.original)
    return None


# Признаки «контент закрыт владельцем / нужен логин» в ошибках yt-dlp
_RESTRICTED_MARKERS = (
    "cookies", "login", "logged-in", "logged in", "empty media response",
    "age-restricted", "restricted video", "private", "registered users",
    "rate-limit reached or login required",
    "isn't available to everyone", "certain audiences",
    "not available to everyone",
)


def _read_ytdlp_meta(path: str) -> dict[str, str]:
    """meta.txt от --print-to-file: строка 1 — название, строка 2 — канал."""
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            lines = [ln.strip() for ln in f.read().splitlines()]
    except OSError:
        return {}
    title = lines[0] if lines else ""
    author = lines[1] if len(lines) > 1 else ""
    if title in ("NA", ""):
        return {}
    return {"title": title, "author": "" if author == "NA" else author}


# Сетевые сбои yt-dlp, после которых стоит повторить (другим маршрутом)
_TRANSIENT_MARKERS = (
    "connection reset", "timed out", "timeout", "unable to download webpage",
    "connection aborted", "remote end closed", "http error 5", "temporary failure",
    "eof occurred", "unable to download api page", "ssl:", "unable to download video data",
)


async def _ytdlp_fetch(
    url: str,
    item: int | None = None,
    platform: str = "",
    max_minutes: int = 0,
    fmt: str | None = None,
    alt_route: bool = False,
) -> tuple[tuple[str, bytes] | None, str, dict[str, str]]:
    """Последний рубеж: yt-dlp напрямую с платформы (без авторизации).

    item — номер слайда карусели (Instagram img_index). Без него из карусели
    берётся первое видео (фото-слайды пропускаются).
    platform — для YouTube берём HLS-поток и качаем фрагменты параллельно:
    прогрессивные DASH-ссылки YouTube троттлит непредсказуемо (один и тот же
    ролик 72 МБ — от 15 с до 4 мин, бывают 403), HLS даёт стабильную минуту.
    max_minutes > 0 — ролики длиннее (и прямые эфиры) пропускаем без скачивания.
    Возвращает (media, status, meta): media = ("video", bytes) при успехе;
    status — "ok" | "restricted" (закрыто владельцем / нужен логин) |
    "skipped" (не прошёл фильтр длительности) | "retry" (403, стоит
    повторить) | "fail"; meta — название и
    автор ролика по данным yt-dlp (для подписи, когда фиксеры их не дают).
    """
    proxy = _yt_route(alt_route) if platform == "youtube" else PROXY_URL
    # alt_route: повтор после сетевого сбоя идёт другим путём — через
    # медиа-прокси (GW-09) вместо прямого; оба пути до Instagram нестабильны
    if alt_route and platform != "youtube" and MEDIA_PROXY_URL:
        proxy = MEDIA_PROXY_URL
    # HLS + параллельные фрагменты — костыль против троттлинга DASH через
    # домашний каскад; с отдельным YouTube-прокси DASH качается за секунды
    yt_hls = platform == "youtube" and not proxy
    try:
        with tempfile.TemporaryDirectory(dir="/tmp") as td:
            # playlist_index: для каруселей — номер слайда, для одиночных — 0
            out = os.path.join(td, "v%(playlist_index|0)s.mp4")
            cmd = [
                "yt-dlp", "-q", "--no-warnings",
                "--max-filesize", f"{max(_MAX_VIDEO // 1048576, 200)}M",
                # качество из _YTDLP_SORT (по умолчанию до 720p, кодек h264);
                # видео+звук склеиваются ffmpeg'ом при раздельных дорожках (DASH)
                "-S", _YTDLP_SORT + (",proto:m3u8" if yt_hls else ""),
                "--merge-output-format", "mp4",
                # детектор зависания: 30 с без данных от CDN — обрыв и ретрай
                "--socket-timeout", "30", "--retries", "3", "--fragment-retries", "10",
            ]
            if yt_hls:
                cmd += ["--concurrent-fragments", "16"]
            # Формат. Instagram: сначала готовый файл «видео+звук» (h264+aac,
            # тот же, что отдают фиксеры) — без склейки DASH-дорожек, на которой
            # звук иногда теряется, и без перекодирования vp9; DASH — запасной.
            sel = fmt or ("b/bv*+ba" if platform == "instagram" else None)
            if sel:
                cmd += ["-f", sel]
            if max_minutes > 0:
                # yt-dlp тихо пропускает ролик: rc=0, файла нет, stderr пуст
                cmd += ["--match-filters", f"duration<={max_minutes * 60} & !is_live"]
            if item:
                cmd += ["--playlist-items", str(item)]
            else:
                # карусель без номера: фото-слайды дают ошибку — игнорируем,
                # останавливаемся на первом успешно скачанном видео
                cmd += ["--ignore-errors", "--max-downloads", "1"]
            # Название и канал — в файл рядом с видео (для подписи);
            # --no-simulate: иначе --print-to-file отключает скачивание
            meta_path = os.path.join(td, "meta.txt")
            cmd += ["--no-simulate", "--print-to-file",
                    "%(title|)s\n%(channel,uploader|)s", meta_path]
            cmd += ["-o", out, url]
            if proxy:
                cmd += ["--proxy", proxy]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                # Длинные ролики (YouTube в личке) качаются минутами —
                # даём до 10 минут; зависание на CDN отсечёт --socket-timeout
                _, err = await asyncio.wait_for(proc.communicate(), timeout=600)
            except asyncio.TimeoutError:
                proc.kill()
                log.warning("yt-dlp: таймаут (10 мин)")
                return None, "fail", {}
            files = sorted(
                f for f in os.listdir(td)
                if f.endswith(".mp4") and os.path.getsize(os.path.join(td, f)) > 10_000
                # v0.f232.mp4 — промежуточная дорожка (только видео, без звука):
                # остаётся, если склейка не случилась. Это не результат.
                and not re.search(r"\.f\d+(-\d+)?\.mp4$", f)
            )
            if files:
                with open(os.path.join(td, files[0]), "rb") as f:
                    data = f.read()
                log.info("yt-dlp: видео добыто напрямую (%d КБ, %s)", len(data) // 1024, files[0])
                if platform == "youtube" and alt_route and _YT_PROXY != PROXY_URL:
                    global _YT_USE_PROXY
                    _YT_USE_PROXY = not _YT_USE_PROXY
                    log.info(
                        "YouTube: основной маршрут теперь — %s",
                        "прокси" if _YT_USE_PROXY else "напрямую",
                    )
                return ("video", data), "ok", _read_ytdlp_meta(meta_path)
            err_text = (err or b"").decode("utf-8", "ignore").lower()
            if max_minutes > 0 and proc.returncode == 0 and not err_text.strip():
                log.info("yt-dlp: ролик длиннее %d мин или стрим — пропускаю", max_minutes)
                return None, "skipped", {}
            restricted = any(m in err_text for m in _RESTRICTED_MARKERS)
            log.info("yt-dlp: не вышло (restricted=%s): %s", restricted, err_text[-250:])
            if restricted:
                return None, "restricted", {}
            # 403 от googlevideo — транзиентный (ссылка на CDN «протухла»
            # или не совпала привязка), повторная выдача обычно проходит
            if "403" in err_text or any(m in err_text for m in _TRANSIENT_MARKERS):
                return None, "retry", {}
            return None, "fail", {}
    except Exception as e:  # noqa: BLE001
        log.warning("yt-dlp: ошибка запуска: %s", e)
        return None, "fail", {}


async def _download_video(url: str) -> bytes | None:
    """Скачать медиафайл в память: сначала через медиа-прокси, при сбое —
    напрямую. None, если не вышло ни так, ни так."""
    for route, sess, proxy in _routes():
        data = await _download_once(sess, proxy, url, route)
        if data is not None:
            return data
    return None


async def _download_once(
    sess: aiohttp.ClientSession, proxy: str | None, url: str, route: str
) -> bytes | None:
    t0 = time.monotonic()
    try:
        async with sess.get(
            url,
            proxy=proxy,
            # НЕ браузерный UA: на «браузер» CDN Instagram отвечает 302 на
            # video.xx.fbcdn.net, который из РФ (GW-09) недоступен, а через
            # каскад часто виснет. С ботовым UA файл отдаётся сразу.
            headers=_UA,
            # Детектор зависания: 30 с без единого байта — обрыв (а не 2 минуты
            # ожидания); общий потолок 10 минут — для больших файлов
            # (через прокси — 8 с на соединение: часть узлов CDN из РФ
            # заблокирована, быстрее уйти на прямой путь)
            timeout=aiohttp.ClientTimeout(
                total=600, sock_connect=8 if route == "proxy" else 15, sock_read=30
            ),
        ) as resp:
            if resp.status != 200:
                log.info("CDN ответил %s на %s", resp.status, url[:80])
                return None
            clen = int(resp.headers.get("Content-Length") or 0)
            if clen > _MAX_VIDEO:
                log.warning("Видео слишком большое: %d МБ", clen // 1048576)
                return None
            buf = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                buf.extend(chunk)
                if len(buf) > _MAX_VIDEO:
                    log.warning("Видео превысило лимит %d МБ при скачивании", _MAX_VIDEO // 1048576)
                    return None
            # Минимальный санити-чек: не пустышка и не страница ошибки
            if len(buf) < 5_000:
                log.warning("Скачанное подозрительно мало (%d байт) — отбрасываю", len(buf))
                return None
            log.info(
                "Скачано %d КБ с %s [%s, %.1f с]",
                len(buf) // 1024, urlsplit(url).netloc, route, time.monotonic() - t0,
            )
            return bytes(buf)
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось скачать видео [%s]: %s", route, e or type(e).__name__)
        return None


async def _run(cmd: list[str]) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    return proc.returncode or 0, out or b""


async def _has_audio(data: bytes) -> bool:
    """Есть ли в файле звуковая дорожка. При ошибке ffprobe — считаем, что есть
    (чтобы не запускать лишние перекачки из-за сбоя проверки)."""
    try:
        with tempfile.TemporaryDirectory(dir="/tmp") as td:
            src = os.path.join(td, "a.mp4")
            with open(src, "wb") as f:
                f.write(data)
            rc, out = await _run(
                ["ffprobe", "-v", "error", "-select_streams", "a",
                 "-show_entries", "stream=codec_name", "-of", "csv=p=0", src]
            )
            return rc != 0 or bool(out.strip())
    except Exception as e:  # noqa: BLE001
        log.warning("Проверка звука не удалась: %s", e)
        return True


async def _ensure_audio(
    fixed: FixedLink, media: tuple[str, bytes]
) -> tuple[str, bytes]:
    """Видео пришло без звуковой дорожки — пробуем достать вариант со звуком.

    Бывает, когда платформа отдала только видеодорожку DASH (звук лежит
    отдельно). Если звука нет ни в одном варианте — ролик и правда немой,
    возвращаем что было."""
    if media[0] != "video" or fixed.platform == "youtube":
        return media
    if await _has_audio(media[1]):
        return media
    log.warning("Видео без звуковой дорожки: %s — ищу вариант со звуком", fixed.original)
    for sel in ("bv*+ba", "b"):
        alt, _, _ = await _ytdlp_fetch(
            fixed.original, fixed.item, fixed.platform, 0, fmt=sel
        )
        if alt is not None and await _has_audio(alt[1]):
            log.info("Нашёл вариант со звуком (формат %s)", sel)
            return alt
    log.info("Вариантов со звуком нет — похоже, ролик немой: %s", fixed.original)
    return media


async def _prepare_video(data: bytes) -> tuple[bytes, dict, bytes | None]:
    """Faststart-ремукс (чтобы Telegram стримил) + размеры/длительность + обложка.

    Fail-soft: при любой ошибке возвращаем исходные байты без метаданных.
    """
    meta: dict = {}
    thumb: bytes | None = None
    try:
        with tempfile.TemporaryDirectory(dir="/tmp") as td:
            src = os.path.join(td, "in.mp4")
            dst = os.path.join(td, "out.mp4")
            th = os.path.join(td, "thumb.jpg")
            with open(src, "wb") as f:
                f.write(data)
            # Кодек видеодорожки: клиенты Telegram играют только h264 в mp4.
            # VP9/AV1 (частый случай у yt-dlp/DASH) — статичный кадр со звуком.
            rc, out = await _run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=codec_name", "-of", "csv=p=0", src]
            )
            # У файлов из HLS ffprobe печатает кодек дважды (секция programs +
            # streams) — берём первую непустую строку, иначе "h264\n\nh264" ≠ h264
            # и 23-минутный ролик уходил в ненужное перекодирование
            codec_lines = [
                ln.strip().lower()
                for ln in out.decode("utf-8", "ignore").splitlines()
                if ln.strip()
            ] if rc == 0 else []
            codec = codec_lines[0] if codec_lines else ""
            # Перекодируем, если кодек несовместим ИЛИ файл не влезает в лимит
            if (codec and codec != "h264") or len(data) > _MAX_VIDEO:
                # Потолок битрейта из длительности: файл должен влезть в 45 МБ
                rc, out = await _run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                     "-of", "csv=p=0", src]
                )
                try:
                    dur = float(out.decode().strip()) if rc == 0 else 0.0
                except ValueError:
                    dur = 0.0
                kbps = 6000
                if dur > 1:
                    cap = int(_MAX_VIDEO * 8 * 0.9 / dur / 1000) - 128
                    kbps = max(300, min(6000, cap))
                log.info("Кодек %s — перекодирую в h264 (%d kbps, %.0f c)", codec, kbps, dur)
                t0 = time.monotonic()
                rc, _ = await _run(
                    ["ffmpeg", "-y", "-i", src,
                     "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                     "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k",
                     "-c:a", "aac", "-b:a", "128k",
                     "-movflags", "+faststart", dst]
                )
                log.info("Перекодирование заняло %.0f с (rc=%d)", time.monotonic() - t0, rc)
            else:
                rc, _ = await _run(
                    ["ffmpeg", "-y", "-i", src, "-c", "copy", "-movflags", "+faststart", dst]
                )
            target = dst if rc == 0 and os.path.getsize(dst) > 0 else src
            if target == dst:
                with open(dst, "rb") as f:
                    data = f.read()
            rc, out = await _run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height:format=duration",
                 "-of", "json", target]
            )
            if rc == 0:
                j = json.loads(out.decode("utf-8", "ignore") or "{}")
                st = (j.get("streams") or [{}])[0]
                dur = (j.get("format") or {}).get("duration") or 0
                meta = {
                    "width": st.get("width"),
                    "height": st.get("height"),
                    "duration": int(float(dur)) or None,
                }
            rc, _ = await _run(
                ["ffmpeg", "-y", "-i", target, "-ss", "0.1", "-frames:v", "1",
                 "-vf", "scale=320:-2", th]
            )
            if rc == 0 and os.path.exists(th):
                with open(th, "rb") as f:
                    thumb = f.read()
    except Exception as e:  # noqa: BLE001
        log.warning("ffmpeg-подготовка не удалась: %s", e)
    return data, meta, thumb


def _sender_mention(message: Message) -> str:
    u = message.from_user
    if message.sender_chat is not None:
        # анонимный админ (sender_chat = сама группа) или пост от имени канала
        return escape(message.sender_chat.title or "аноним")
    if u is None:
        return "аноним"
    return f'<a href="tg://user?id={u.id}">{escape(u.full_name)}</a>'


def _build_text(fixed: FixedLink, meta: dict[str, str], sender: str | None) -> str:
    lines: list[str] = []
    title = meta.get("title", "").strip()
    if title:
        if len(title) > 80:
            title = title[:79] + "…"
        lines.append(f"<b>{escape(title)}</b>")
    author = meta.get("author", "").strip()
    if author:  # канал YouTube — под названием, курсивом
        lines.append(f"<i>{escape(author)}</i>")
    desc = meta.get("description", "").strip()
    if desc:
        if len(desc) > 750:  # лимит подписи к видео — 1024 видимых символа
            desc = desc[:749] + "…"
        lines.append(f"<blockquote expandable>{escape(desc)}</blockquote>")
    if sender:  # в личке с ботом подпись «от кого» не нужна
        lines.append(f"👤 от {sender}")
    # Пустая строка допустима: у видео/фото подпись опциональна
    return "\n".join(lines)


@asynccontextmanager
async def _chat_action(bot: Bot, chat_id: int, action: str):
    """Держит индикатор «отправляет видео…» в шапке чата, пока идёт работа.

    Telegram показывает chat action ~5 с, а добыча ролика с YouTube может
    занять минуты — без повтора пользователь думает, что бот умер.
    """

    async def _loop() -> None:
        while True:
            try:
                await bot.send_chat_action(chat_id, action)
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(4.5)

    task = asyncio.create_task(_loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass


# Очередь: ролики обрабатываются строго по одному. Параллельная обработка
# на 4 ядрах даёт толкотню за CPU (ffmpeg) и сеть, а одна и та же ссылка
# в двух чатах — двойное скачивание.
_WORK_LOCK = asyncio.Lock()

# Кэш доставленных медиа: канонический URL → (тип, file_id, срок годности).
# Та же ссылка во втором чате уходит мгновенно по file_id без скачивания.
_RECENT: OrderedDict[str, tuple[str, str, dict[str, str], float]] = OrderedDict()
_RECENT_TTL = 3600.0


def _recent_get(fixed: FixedLink) -> tuple[str, str, dict[str, str]] | None:
    rec = _RECENT.get(fixed.original)
    if rec is None:
        return None
    kind, file_id, meta, exp = rec
    if exp < time.monotonic():
        _RECENT.pop(fixed.original, None)
        return None
    return kind, file_id, meta


def _recent_put(fixed: FixedLink, kind: str, file_id: str, meta: dict[str, str]) -> None:
    _RECENT[fixed.original] = (kind, file_id, meta, time.monotonic() + _RECENT_TTL)
    while len(_RECENT) > 200:
        _RECENT.popitem(last=False)


# Кэш «кнопка → ссылка» для извлечения звука (callback_data ограничена 64 байтами)
_AUDIO_CACHE: OrderedDict[str, str] = OrderedDict()


def _remember_audio(url: str) -> str:
    key = secrets.token_urlsafe(6)
    _AUDIO_CACHE[key] = url
    while len(_AUDIO_CACHE) > 500:
        _AUDIO_CACHE.popitem(last=False)
    return key


def _keyboard(fixed: FixedLink, with_audio: bool = False) -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton(text=fixed.label, url=fixed.original)]
    if with_audio:
        row.append(
            InlineKeyboardButton(
                text="🎵 Звук",
                callback_data=f"aud:{_remember_audio(fixed.original)}",
            )
        )
    return InlineKeyboardMarkup(inline_keyboard=[row])


async def _ytdlp_audio(url: str) -> bytes | None:
    """Достать аудиодорожку (mp3) через yt-dlp. None при ошибке."""
    try:
        with tempfile.TemporaryDirectory(dir="/tmp") as td:
            out = os.path.join(td, "a.%(ext)s")
            cmd = [
                "yt-dlp", "-q", "--no-warnings", "--no-playlist",
                "--max-filesize", "200M",
                "-x", "--audio-format", "mp3", "--audio-quality", "192K",
                "-o", out, url,
            ]
            if _proxy_for(url):
                cmd += ["--proxy", _proxy_for(url)]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(proc.communicate(), timeout=300)
            except asyncio.TimeoutError:
                proc.kill()
                return None
            p = os.path.join(td, "a.mp3")
            if os.path.exists(p) and os.path.getsize(p) > 10_000:
                with open(p, "rb") as f:
                    return f.read()
    except Exception as e:  # noqa: BLE001
        log.warning("yt-dlp audio: %s", e)
    return None


async def _expand_playlist(url: str) -> list[str]:
    """Первые 10 роликов плейлиста YouTube (только для лички)."""
    cmd = ["yt-dlp", "-q", "--no-warnings", "--flat-playlist",
           "--playlist-end", "10", "--print", "url", url]
    if _yt_route():  # плейлисты — только YouTube
        cmd += ["--proxy", _yt_route()]
    rc, out = await _run(cmd)
    urls = [l.strip() for l in out.decode("utf-8", "ignore").splitlines()
            if l.strip().startswith("http")]
    log.info("Плейлист: беру %d роликов (лимит 10)", len(urls))
    return urls


async def _resolve_share(fixed: FixedLink) -> FixedLink:
    """instagram.com/share/… → настоящий /reel/<id>/ по редиректу Instagram.
    Fail-soft: при любой ошибке возвращаем ссылку как есть."""
    for route, sess, proxy in _routes():
        try:
            async with sess.get(
                fixed.original,
                proxy=proxy,
                headers=_BROWSER_UA,
                allow_redirects=True,
                max_redirects=5,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                final = str(resp.url)
            resolved = convert(final)
            if resolved and not resolved.needs_resolve:
                log.info("share-ссылка раскрыта [%s]: %s", route, resolved.original)
                return resolved
            log.info("share-ссылка не раскрылась [%s]: %s", route, final[:120])
        except Exception as e:  # noqa: BLE001
            log.info("share-ссылка: ошибка [%s] %s", route, e or type(e).__name__)
    return fixed


def _url_hosts(message: Message) -> list[str]:
    """Метаданные для лога: host + первый сегмент пути у ссылок сообщения
    (без полного адреса и без текста — минимизация данных)."""
    text = message.text or message.caption or ""
    out: list[str] = []
    for ent in message.entities or message.caption_entities or []:
        if ent.type == MessageEntityType.URL:
            url = ent.extract_from(text)
        elif ent.type == MessageEntityType.TEXT_LINK and ent.url:
            url = ent.url
        else:
            continue
        try:
            parts = urlsplit(url if "://" in url else "https://" + url)
        except ValueError:
            continue
        seg = (parts.path or "/").strip("/").split("/")[0]
        out.append(f"{parts.netloc.lower()}/{seg}")
    return out


def _extract_links(message: Message) -> list[FixedLink]:
    """Достать из сообщения все конвертируемые ссылки (по entities)."""
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []
    found: list[FixedLink] = []
    seen: set[str] = set()
    for ent in entities:
        if ent.type == MessageEntityType.URL:
            url = ent.extract_from(text)
        elif ent.type == MessageEntityType.TEXT_LINK and ent.url:
            url = ent.url
        else:
            continue
        fixed = convert(url)
        if fixed and fixed.embed not in seen:
            seen.add(fixed.embed)
            found.append(fixed)
    return found


@router.message(
    F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP, ChatType.PRIVATE})
)
async def on_message(message: Message, bot: Bot) -> None:
    # Сообщения других ботов пропускаем. Но анонимный админ группы и посты
    # «от имени канала/группы» Telegram тоже присылает от служебного бота
    # (@GroupAnonymousBot / 136817688) — у них есть sender_chat, их обрабатываем.
    if message.from_user and message.from_user.is_bot and message.sender_chat is None:
        if _url_hosts(message):
            log.info(
                "chat=%s: ссылку прислал бот @%s — пропускаю",
                message.chat.id, message.from_user.username,
            )
        return
    links = _extract_links(message)
    is_private = message.chat.type == ChatType.PRIVATE

    # YouTube в группах: по умолчанию только Shorts (см. YT_GROUP_MODE)
    if not is_private:
        if _YT_GROUP_MODE == "shorts":
            links = [
                f for f in links
                if f.platform != "youtube" or "/shorts/" in f.original
            ]
        elif _YT_GROUP_MODE != "all":
            links = [f for f in links if f.platform != "youtube"]
    yt_max_min = 0 if is_private else _YT_GROUP_MAX_MIN

    # Плейлисты YouTube — только в личке, первые 10 роликов
    if is_private:
        text_all = message.text or message.caption or ""
        m = re.search(r"https?://\S*youtube\.com/playlist\?\S+", text_all)
        if m:
            for u in await _expand_playlist(m.group(0)):
                fx = convert(u)
                if fx and fx.embed not in {f.embed for f in links}:
                    links.append(fx)

    if not links:
        hosts = _url_hosts(message)
        if hosts:
            # ссылка была, но бот её не взял — пишем в лог, чтобы было видно
            # почему «не работает» (формат не поддерживается / YouTube в группе)
            log.info(
                "chat=%s (%s): ссылки пропущены, не поддерживаются: %s",
                message.chat.id, message.chat.type, hosts,
            )
        return

    # Короткие share-ссылки Instagram раскрываем до обработки
    links = [await _resolve_share(f) if f.needs_resolve else f for f in links]

    log.info(
        "chat=%s user=%s links=%s",
        message.chat.id,
        message.from_user.id if message.from_user else "?",
        [f.original for f in links],
    )

    # Режим «заменить»: бот шлёт видео с подписью и кнопкой-ссылкой,
    # затем удаляет исходное сообщение (если хватает прав).
    # В группах подписываем автора ссылки; в личке с ботом — не нужно
    sender = (
        _sender_mention(message) if message.chat.type != ChatType.PRIVATE else None
    )
    sent_all = True
    all_video = True  # оригинал удаляем только если видео реально доставлено
    # Очередь: ролики обрабатываем по одному — без толкотни за CPU/сеть.
    # Пока ждём и работаем — в шапке чата крутится «отправляет видео…»
    async with _chat_action(bot, message.chat.id, "upload_video"), _WORK_LOCK:
        for fixed in links:
            # Кэш: ту же ссылку недавно уже доставляли — шлём по file_id,
            # без повторного скачивания и перекодирования
            cached = _recent_get(fixed)
            if cached:
                ckind, file_id, cmeta = cached
                try:
                    meta = await _fetch_meta(fixed) or cmeta
                    text = _build_text(fixed, meta, sender)
                    if ckind == "video":
                        await message.answer_video(
                            video=file_id,
                            caption=text or None,
                            reply_markup=_keyboard(fixed, with_audio=True),
                            disable_notification=_silent_now(),
                        )
                    else:
                        await message.answer_photo(
                            photo=file_id,
                            caption=text or None,
                            reply_markup=_keyboard(fixed),
                            disable_notification=_silent_now(),
                        )
                    log.info("chat=%s: %s отправлено из кэша (file_id)", message.chat.id, fixed.original)
                    continue
                except Exception as e:  # noqa: BLE001
                    log.warning("Отправка из кэша не удалась (%s) — качаю заново", e)
                    _RECENT.pop(fixed.original, None)

            # Текст поста и поиск медиа — параллельно (экономит до ~4 с)
            meta_task = asyncio.create_task(_fetch_meta(fixed))
            media = await _fetch_media(fixed) if fixed.candidates else None
            if media is None and fixed.candidates:
                # у фиксеров бывают транзиентные 5xx — второй проход цепочки
                await asyncio.sleep(4)
                media = await _fetch_media(fixed)
            status = "fail"
            yt_meta: dict[str, str] = {}
            if media is None or media[0] == "photo":
                # Последний рубеж: yt-dlp напрямую с платформы, мимо фиксеров.
                # Запускаем и когда фиксеры нашли только картинку: возможно,
                # это видео-пост, у которого фиксеры видят лишь обложку.
                yt_media, status, yt_meta = await _ytdlp_fetch(
                    fixed.original,
                    fixed.item,
                    fixed.platform,
                    yt_max_min if fixed.platform == "youtube" else 0,
                )
                if yt_media is None and status == "retry":
                    await asyncio.sleep(3)
                    log.info("yt-dlp: повтор после сбоя (другим маршрутом)")
                    yt_media, status, yt_meta = await _ytdlp_fetch(
                        fixed.original,
                        fixed.item,
                        fixed.platform,
                        yt_max_min if fixed.platform == "youtube" else 0,
                        alt_route=True,
                    )
                if yt_media is not None:
                    media = yt_media  # видео побеждает фото
            if media is not None:
                media = await _ensure_audio(fixed, media)
            if media is None and status == "skipped":
                # Длинный ролик/стрим YouTube в группе: оставляем как есть —
                # Telegram покажет своё превью, нам добавить нечего
                meta_task.cancel()
                all_video = False
                continue
            restricted = status == "restricted"
            meta = await meta_task
            if not meta.get("title") and yt_meta:
                meta = yt_meta  # название/канал от yt-dlp (YouTube и др.)
            text = _build_text(fixed, meta, sender)
            sent = False

            # Основной путь: скачанное медиа загружаем в Telegram файлом —
            # не зависит ни от кэша превью, ни от блокировок CDN.
            if media:
                kind, data = media
                try:
                    if kind == "video":
                        data, vmeta, thumb = await _prepare_video(data)
                        sent_msg = await message.answer_video(
                            video=BufferedInputFile(data, filename="video.mp4"),
                            caption=text or None,
                            reply_markup=_keyboard(fixed, with_audio=True),
                            disable_notification=_silent_now(),
                            supports_streaming=True,
                            width=vmeta.get("width"),
                            height=vmeta.get("height"),
                            duration=vmeta.get("duration"),
                            thumbnail=BufferedInputFile(thumb, "thumb.jpg") if thumb else None,
                            request_timeout=300,
                        )
                        if sent_msg.video:
                            _recent_put(fixed, "video", sent_msg.video.file_id, meta)
                    else:  # photo — фото-пост без видео
                        sent_msg = await message.answer_photo(
                            photo=BufferedInputFile(data, filename="photo.jpg"),
                            caption=text or None,
                            reply_markup=_keyboard(fixed),
                            disable_notification=_silent_now(),
                            request_timeout=120,
                        )
                        if sent_msg.photo:
                            _recent_put(fixed, "photo", sent_msg.photo[-1].file_id, meta)
                    sent = True
                except Exception as e:  # noqa: BLE001
                    log.warning(
                        "Загрузка медиа в Telegram не прошла (%s, %s): %s — откат на превью",
                        fixed.platform,
                        kind,
                        e,
                    )

            # Контент закрыт владельцем: честно сообщаем (с автором ссылки),
            # оригинал при этом удаляется как и при обычной замене
            if not sent and restricted:
                try:
                    locked = (
                        "🔒 Владелец закрыл это видео — платформа показывает его "
                        "только авторизованным пользователям, бот бессилен. "
                        "Открыть можно по кнопке."
                    )
                    if sender:
                        locked += f"\n👤 от {sender}"
                    await message.answer(
                        locked,
                        reply_markup=_keyboard(fixed),
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                        disable_notification=_silent_now(),
                    )
                    sent = True
                except Exception:  # noqa: BLE001
                    log.exception("Не удалось отправить сообщение об ограничении")

            # Fallback: видео добыть не вышло (CDN/фиксеры не ответили) —
            # говорим об этом честно, оригинал оставляем в чате
            if not sent:
                all_video = False
                if fixed.platform == "youtube" and not is_private:
                    # в группе у YouTube и так есть родное превью Telegram —
                    # не шумим, просто оставляем ссылку как есть
                    log.info("chat=%s: YouTube не добыт, оставляю ссылку как есть", message.chat.id)
                    continue
                try:
                    fail = (
                        "⚠️ Видео добыть не удалось — источник не отвечает. "
                        "Попробуйте прислать ссылку позже."
                    )
                    await message.answer(
                        f"{fail}\n{text}" if text else fail,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                        reply_markup=_keyboard(fixed),
                        disable_notification=_silent_now(),
                    )
                    sent = True
                except Exception:  # noqa: BLE001
                    sent_all = False
                    log.exception("Не удалось отправить сообщение о неудаче")

    # Удаляем оригинал только если каждое видео реально доставлено файлом.
    # Если пришлось откатиться на превью — оригинал не трогаем (честнее).
    if sent_all and all_video:
        try:
            await message.delete()
        except Exception:  # noqa: BLE001
            log.warning(
                "Нет прав на удаление в чате %s — оригинал остаётся",
                message.chat.id,
            )


@router.my_chat_member()
async def on_my_chat_member(event: ChatMemberUpdated) -> None:
    """Бота добавили/удалили/повысили в чате — пишем в лог с правами."""
    new = event.new_chat_member
    can_delete = getattr(new, "can_delete_messages", None)
    log.info(
        "Бот в чате %s (%s, «%s»): %s → %s, удаление сообщений: %s",
        event.chat.id,
        event.chat.type,
        event.chat.title or "",
        event.old_chat_member.status,
        new.status,
        "да" if can_delete else "нет",
    )


@router.callback_query(F.data.startswith("aud:"))
async def on_audio_button(cb: CallbackQuery, bot: Bot) -> None:
    """Кнопка «🎵 Звук»: достаём аудиодорожку и шлём ответом на видео."""
    url = _AUDIO_CACHE.get((cb.data or "")[4:])
    if not url or cb.message is None:
        await cb.answer("Кнопка устарела — киньте ссылку ещё раз", show_alert=True)
        return
    await cb.answer("Достаю звук…")
    log.info("chat=%s: извлекаю аудио из %s", cb.message.chat.id, url)
    # та же очередь, что и у видео; индикатор «отправляет файл…» на всё время
    async with _chat_action(bot, cb.message.chat.id, "upload_document"), _WORK_LOCK:
        data = await _ytdlp_audio(url)
    if data:
        try:
            await cb.message.reply_audio(
                audio=BufferedInputFile(data, filename="audio.mp3"),
                disable_notification=_silent_now(),
                request_timeout=300,
            )
            return
        except Exception:  # noqa: BLE001
            log.exception("Не удалось отправить аудио")
    try:
        await cb.message.reply(
            "🎵 Не смог достать звук из этого видео, увы",
            disable_notification=_silent_now(),
        )
    except Exception:  # noqa: BLE001
        pass


async def main() -> None:
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise SystemExit("BOT_TOKEN не задан (см. .env.example)")

    # Большой таймаут: загрузка крупных видео не влезает в дефолтные 60 с
    session_kwargs: dict = {"timeout": 900 if BOT_API_URL else 300}
    if PROXY_URL:
        session_kwargs["proxy"] = PROXY_URL
        log.info("Работаю через прокси: %s", PROXY_URL)
    if BOT_API_URL:
        # Локальный Bot API сервер: лимит загрузки 2 ГБ вместо 50 МБ
        session_kwargs["api"] = TelegramAPIServer.from_base(BOT_API_URL, is_local=True)
        log.info("Работаю через локальный Bot API: %s", BOT_API_URL)
    session = AiohttpSession(**session_kwargs)

    bot = Bot(
        token=token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)

    global _http, _http_media
    _http = aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(resolver=DoHFallbackResolver())
    )
    if MEDIA_PROXY_URL:
        from aiohttp_socks import ProxyConnector

        # rdns: имена резолвит сам прокси (домашний DNS режет часть фиксеров)
        _http_media = aiohttp.ClientSession(
            connector=ProxyConnector.from_url(
                MEDIA_PROXY_URL.replace("socks5h://", "socks5://", 1), rdns=True
            )
        )
        log.info("Медиа с CDN — через прокси %s (откат — напрямую)", MEDIA_PROXY_URL)
    try:
        me = await bot.get_me()
        log.info("Запущен как @%s (id=%s)", me.username, me.id)
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot, allowed_updates=["message", "callback_query", "my_chat_member"])
    finally:
        await _http.close()
        if _http_media is not None:
            await _http_media.close()


if __name__ == "__main__":
    asyncio.run(main())
