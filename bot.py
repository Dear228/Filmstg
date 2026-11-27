import asyncio
import hashlib
import logging
import os
import re
from urllib.parse import quote, urlparse

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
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
        "Привет! Пришли ссылку на видео, и я создам комнату для совместного просмотра.\n\n"
        "Друзья заходят по ссылке, пауза и перемотка у всех синхронизируются.\n"
        "В группе используй: /watch <ссылка>"
    )


@router.message(Command("watch"))
async def cmd_watch(message: Message) -> None:
    await make_room(message, extract_url(message.text))


@router.message(F.chat.type == "private")
async def handle_private(message: Message) -> None:
    await make_room(message, extract_url(message.text or message.caption))


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN.")
    if not PUBLIC_HTTPS_URL.startswith("https://"):
        raise RuntimeError(
            "Не найден публичный https-адрес. На Render он берётся автоматически; "
            "в другом месте задай PUBLIC_HTTPS_URL."
        )

    bot = Bot(token=BOT_TOKEN)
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
