import asyncio
import hashlib
import logging
import os
import re
import secrets
from urllib.parse import quote, urlparse

from aiohttp import ClientSession, ClientTimeout, web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

from server import RoomStore, build_app, valid_http_url

logging.basicConfig(level=logging.INFO)

# Токен вставлен прямо в код, чтобы можно было запустить без настройки.
# Держи репозиторий ПРИВАТНЫМ. Если задана переменная BOT_TOKEN, берётся она.
BOT_TOKEN = os.getenv("BOT_TOKEN", "9173586109:AAHuN4MIGM1y59F97lfHVU-eixSSRbcRcrw").strip()

# Render сам задаёт PORT и RENDER_EXTERNAL_URL, ничего настраивать не нужно.
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.getenv("PORT") or os.getenv("WEB_PORT") or "8080")
PUBLIC_HTTPS_URL = (
    os.getenv("PUBLIC_HTTPS_URL") or os.getenv("RENDER_EXTERNAL_URL") or ""
).strip().rstrip("/")

# USE_POLLING=1 для локального запуска без webhook (плеер всё равно требует https-адрес).
USE_POLLING = os.getenv("USE_POLLING", "").strip() == "1"

WEBHOOK_PATH = "/webhook"
WEBHOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:64]

URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
DIRECT_EXT = (".mp4", ".webm", ".mov", ".m4v", ".mkv", ".m3u8")

store = RoomStore()
router = Router()


def extract_url(text: str | None) -> str | None:
    if not text:
        return None
    m = URL_REGEX.search(text)
    return m.group(0).rstrip(".,;:!?)") if m else None


def is_direct(url: str) -> bool:
    return urlparse(url).path.lower().endswith(DIRECT_EXT)


def _has_ytdlp() -> bool:
    try:
        import yt_dlp  # noqa: F401
        return True
    except ImportError:
        return False


def _resolve_sync(url: str) -> str | None:
    """Пробует достать прямую ссылку на видео через yt-dlp (если установлен)."""
    try:
        import yt_dlp
    except ImportError:
        return None
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "format": "best[ext=mp4]/best",
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        return None
    return info.get("url") or next(
        (f.get("url") for f in reversed(info.get("formats") or []) if f.get("url")),
        None,
    )


def is_youtube(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in (
        "youtu.be",
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
    )


async def resolve_video(url: str) -> tuple[str, bool] | None:
    """Возвращает (адрес видео, нужно ли пропускать через сервер)."""
    # YouTube открывается через встроенный плеер YouTube, yt-dlp не нужен.
    if is_direct(url) or is_youtube(url):
        return url, False
    try:
        resolved = await asyncio.wait_for(asyncio.to_thread(_resolve_sync, url), timeout=45)
    except Exception as exc:  # noqa: BLE001
        logging.info("yt-dlp failed for %s: %r", url, exc)
        return None
    if not resolved:
        return None
    # Ссылки от yt-dlp часто привязаны к IP сервера, поэтому отдаём их через
    # сервер. Потоки .m3u8 так не пропускаем (у них отдельные сегменты).
    return resolved, ".m3u8" not in resolved.lower()


def room_markup(room_id: str, private: bool) -> InlineKeyboardMarkup:
    link = f"{PUBLIC_HTTPS_URL}/r/{room_id}"
    if private:
        watch = InlineKeyboardButton(text="▶️ Смотреть", web_app=WebAppInfo(url=link))
    else:
        watch = InlineKeyboardButton(text="▶️ Смотреть", url=link)
    share = (
        f"https://t.me/share/url?url={quote(link, safe='')}"
        f"&text={quote('Смотрим вместе 🍿', safe='')}"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [watch],
            [InlineKeyboardButton(text="👥 Позвать друзей", url=share)],
        ]
    )


async def make_room(message: Message, url: str | None) -> None:
    if not url or not valid_http_url(url):
        await message.answer("Пришли ссылку на видео вида https://...")
        return

    status = await message.answer("Готовлю комнату...")
    resolved = await resolve_video(url)
    if not resolved:
        await status.edit_text(
            "Не смог достать видео по этой ссылке. Нужна прямая ссылка на файл "
            "(.mp4, .webm), поток .m3u8 или ссылка на сайт, который понимает yt-dlp."
        )
        return

    video_url, proxied = resolved
    room = store.create(video_url, proxy=proxied)
    private = message.chat.type == "private"
    await status.edit_text(
        "Комната готова 🍿\n"
        "Нажми «Смотреть», потом отправь друзьям ссылку: "
        "пауза, пуск и перемотка у всех синхронизируются.\n\n"
        f"{PUBLIC_HTTPS_URL}/r/{room.id}",
        reply_markup=room_markup(room.id, private),
    )


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "Привет! Пришли ссылку на видео, и я создам комнату для совместного просмотра.\n"
        "Или просто напиши название фильма, и я поищу по архиву, YouTube, Rutube и Dailymotion.\n"
        "Ссылки принимаю с YouTube, VK, Rutube, OK, Vimeo и сотен других сайтов.\n\n"
        "Друзья заходят по ссылке, пауза и перемотка у всех синхронизируются, "
        "а внутри комнаты есть чат.\n"
        "В группе: /watch <ссылка> или /search <название>"
    )


@router.message(Command("watch"))
async def cmd_watch(message: Message) -> None:
    await make_room(message, extract_url(message.text))


# ---------------- поиск по названию ----------------
SEARCH_CACHE: dict[str, tuple[str, str]] = {}  # токен -> (источник, ref)


async def search_archive(query: str) -> list[dict]:
    """Бесплатные фильмы из Internet Archive (общественное достояние и т.п.)."""
    clean = re.sub(r"[^\w\s-]", " ", query).strip()
    if not clean:
        return []
    params = [
        ("q", f"({clean}) AND mediatype:movies"),
        ("fl[]", "identifier"),
        ("fl[]", "title"),
        ("rows", "6"),
        ("output", "json"),
        ("sort[]", "downloads desc"),
    ]
    async with ClientSession() as s:
        async with s.get(
            "https://archive.org/advancedsearch.php",
            params=params,
            timeout=ClientTimeout(total=15),
        ) as r:
            data = await r.json(content_type=None)
    out = []
    for d in data.get("response", {}).get("docs", []):
        title = d.get("title") or d["identifier"]
        if isinstance(title, list):
            title = title[0] if title else d["identifier"]
        out.append({"src": "ia", "ref": d["identifier"], "title": str(title), "dur": None})
    return out


def _search_youtube_sync(query: str) -> list[dict]:
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch10:{query}", download=False)
    out = []
    for e in (info or {}).get("entries") or []:
        if e and e.get("id"):
            out.append(
                {
                    "src": "yt",
                    "ref": e["id"],
                    "title": e.get("title") or e["id"],
                    "dur": int(e.get("duration") or 0) or None,
                }
            )
    return out


async def search_youtube(query: str) -> list[dict]:
    return await asyncio.wait_for(asyncio.to_thread(_search_youtube_sync, query), timeout=25)


UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"}


async def search_rutube(query: str) -> list[dict]:
    async with ClientSession() as s:
        async with s.get(
            "https://rutube.ru/api/search/video/",
            params={"query": query},
            headers=UA,
            timeout=ClientTimeout(total=15),
        ) as r:
            data = await r.json(content_type=None)
    out = []
    for d in data.get("results", []):
        url = str(d.get("video_url") or "")
        if not url.startswith("https://rutube.ru/"):
            continue
        out.append(
            {
                "src": "rt",
                "ref": url,
                "title": str(d.get("title") or ""),
                "dur": int(d.get("duration") or 0) or None,
            }
        )
    return out


async def search_dailymotion(query: str) -> list[dict]:
    async with ClientSession() as s:
        async with s.get(
            "https://api.dailymotion.com/videos",
            params={"search": query, "fields": "id,title,duration", "limit": "10"},
            headers=UA,
            timeout=ClientTimeout(total=15),
        ) as r:
            data = await r.json(content_type=None)
    out = []
    for d in data.get("list", []):
        if not d.get("id"):
            continue
        out.append(
            {
                "src": "dm",
                "ref": f"https://www.dailymotion.com/video/{d['id']}",
                "title": str(d.get("title") or ""),
                "dur": int(d.get("duration") or 0) or None,
            }
        )
    return out


BAD_WORDS = (
    "трейлер", "trailer", "teaser", "тизер", "обзор", "review", "реакция",
    "reaction", "клип", "нарезка", "разбор", "shorts", "#shorts",
)
ICONS = {"ia": "🎞", "yt": "▶️", "rt": "📺", "dm": "🎬"}


def fmt_dur(sec: int | None) -> str:
    if not sec:
        return ""
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


def rank_items(items: list[dict], query: str) -> list[dict]:
    """Убирает трейлеры, клипы и дубли; длинные и точные совпадения выше."""
    q = query.lower()
    tokens = [t for t in re.findall(r"\w+", q) if len(t) > 1]
    allow_bad = any(w in q for w in BAD_WORDS)
    seen: set[str] = set()
    scored: list[tuple[float, int, dict]] = []
    for idx, it in enumerate(items):
        title = (it.get("title") or "").lower()
        dur = it.get("dur")
        if not title:
            continue
        if not allow_bad and any(w in title for w in BAD_WORDS):
            continue
        if dur is not None and dur < 120:  # клипы и шортсы
            continue
        key = re.sub(r"\W+", " ", title).strip()
        if key in seen:
            continue
        seen.add(key)
        match = sum(1 for t in tokens if t in title)
        if tokens and match == 0:
            continue
        score = (match / len(tokens) * 10) if tokens else 0
        if dur is None:
            score += 1
        elif dur >= 3600:
            score += 3
        elif dur >= 1800:
            score += 2
        scored.append((score, idx, it))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [it for _, _, it in scored]


async def archive_file_url(identifier: str) -> str | None:
    async with ClientSession() as s:
        async with s.get(
            f"https://archive.org/metadata/{quote(identifier)}",
            timeout=ClientTimeout(total=15),
        ) as r:
            data = await r.json(content_type=None)
    files = [f for f in data.get("files", []) if str(f.get("name", "")).lower().endswith(".mp4")]
    if not files:
        return None
    best = max(files, key=lambda f: int(f.get("size") or 0))
    return f"https://archive.org/download/{quote(identifier)}/{quote(best['name'])}"


async def do_search(message: Message, query: str) -> None:
    query = query.strip()[:100]
    if len(query) < 2:
        await message.answer("Напиши название подлиннее, например: /search Nosferatu")
        return

    status = await message.answer("Ищу...")
    sources = [
        ("archive", search_archive(query)),
        ("youtube", search_youtube(query)),
        ("rutube", search_rutube(query)),
        ("dailymotion", search_dailymotion(query)),
    ]
    results = await asyncio.gather(*(c for _, c in sources), return_exceptions=True)
    items: list[dict] = []
    for (name, _), res in zip(sources, results):
        if isinstance(res, Exception):
            logging.info("search %s failed: %r", name, res)
        else:
            items += res
    items = rank_items(items, query)[:8]
    if not items:
        await status.edit_text(
            "Ничего подходящего не нашёл. Попробуй другой запрос или пришли ссылку на видео."
        )
        return

    rows = []
    for it in items:
        token = secrets.token_urlsafe(6)
        SEARCH_CACHE[token] = (it["src"], it["ref"])
        dur = fmt_dur(it.get("dur"))
        label = f"{ICONS[it['src']]} {it['title'][:45]}" + (f" · {dur}" if dur else "")
        rows.append([InlineKeyboardButton(text=label, callback_data=f"s:{token}")])
    while len(SEARCH_CACHE) > 1000:
        SEARCH_CACHE.pop(next(iter(SEARCH_CACHE)))

    await status.edit_text(
        "Нашёл (трейлеры, клипы и дубли убрал, длинные видео выше).\n"
        "🎞 архив · ▶️ YouTube · 📺 Rutube · 🎬 Dailymotion\n"
        "Нужны трейлеры? Добавь слово «трейлер» в запрос.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.message(Command("search"))
async def cmd_search(message: Message, command: CommandObject) -> None:
    query = (command.args or "").strip()
    if not query:
        await message.answer("Напиши название: /search Nosferatu")
        return
    await do_search(message, query)


@router.callback_query(F.data.startswith("s:"))
async def on_pick(cb: CallbackQuery) -> None:
    item = SEARCH_CACHE.get((cb.data or "")[2:])
    if not item or cb.message is None:
        await cb.answer("Результат устарел, повтори поиск", show_alert=True)
        return
    await cb.answer()
    src, ref = item
    if src == "yt":
        url = f"https://www.youtube.com/watch?v={ref}"
    elif src in ("rt", "dm"):
        url = ref
    else:
        try:
            url = await archive_file_url(ref)
        except Exception as exc:  # noqa: BLE001
            logging.info("archive metadata failed for %s: %r", ref, exc)
            url = None
        if not url:
            await cb.message.answer("В этом материале нет видеофайла mp4. Выбери другой.")
            return
    await make_room(cb.message, url)


@router.message(F.chat.type == "private")
async def handle_private(message: Message) -> None:
    text = message.text or message.caption
    url = extract_url(text)
    if url:
        await make_room(message, url)
    elif text and not text.startswith("/"):
        await do_search(message, text)
    else:
        await message.answer("Пришли ссылку на видео или название фильма для поиска.")


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN.")
    if not PUBLIC_HTTPS_URL.startswith("https://"):
        raise RuntimeError(
            "Не найден публичный https-адрес. На Render он берётся автоматически; "
            "в другом месте задай PUBLIC_HTTPS_URL."
        )

    bot = Bot(token=BOT_TOKEN)
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Как пользоваться"),
                BotCommand(command="watch", description="Комната по ссылке"),
                BotCommand(command="search", description="Найти фильм по названию"),
            ]
        )
    except Exception as exc:  # noqa: BLE001
        logging.warning("set_my_commands failed: %r", exc)
    dp = Dispatcher()
    dp.include_router(router)

    app = build_app(store)
    if not USE_POLLING:
        SimpleRequestHandler(
            dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET
        ).register(app, path=WEBHOOK_PATH)
        setup_application(app, dp, bot=bot)

    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, WEB_HOST, WEB_PORT).start()
    logging.info("Web server on %s:%s, public %s", WEB_HOST, WEB_PORT, PUBLIC_HTTPS_URL)

    try:
        if USE_POLLING:
            await bot.delete_webhook(drop_pending_updates=True)
            await dp.start_polling(bot)
        else:
            await bot.set_webhook(
                f"{PUBLIC_HTTPS_URL}{WEBHOOK_PATH}",
                secret_token=WEBHOOK_SECRET,
                allowed_updates=dp.resolve_used_update_types(),
            )
            logging.info("Webhook set: %s%s", PUBLIC_HTTPS_URL, WEBHOOK_PATH)
            await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
