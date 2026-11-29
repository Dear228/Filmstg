"""Веб-сервер: комнаты совместного просмотра + синхронизация через WebSocket."""
import asyncio
import ipaddress
import json
import logging
import secrets
import time
from urllib.parse import urlparse

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

log = logging.getLogger("server")

MAX_ROOMS = 500
MAX_VIEWERS = 50


def valid_http_url(url: str) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.netloc) and len(url) < 4000


class Room:
    def __init__(self, room_id: str, url: str, proxy: bool = False) -> None:
        self.id = room_id
        # upstream: реальный адрес видео. url: то, что получают зрители.
        # При proxy=True зрители берут видео через наш сервер (/p/<room>),
        # потому что ссылки некоторых сайтов привязаны к IP сервера.
        self.upstream = url
        self.proxy = proxy
        self.url = f"/p/{room_id}" if proxy else url
        self.playing = False
        self.pos = 0.0
        self.ts = time.monotonic()
        self.clients: set = set()
        self.chat: list[dict] = []
        self.created = time.monotonic()

    def position(self) -> float:
        """Текущая позиция с учётом того, что видео может идти."""
        if self.playing:
            return self.pos + (time.monotonic() - self.ts)
        return self.pos

    def set_state(self, playing: bool, pos: float) -> None:
        self.playing = playing
        self.pos = max(0.0, float(pos))
        self.ts = time.monotonic()

    def load(self, url: str) -> None:
        self.upstream = url
        self.proxy = False
        self.url = url
        self.set_state(False, 0.0)

    def snapshot(self) -> dict:
        return {
            "type": "init",
            "url": self.url,
            "playing": self.playing,
            "t": self.position(),
            "viewers": len(self.clients),
            "chat": self.chat[-50:],
        }


class RoomStore:
    def __init__(self) -> None:
        self.rooms: dict[str, Room] = {}

    def create(self, url: str, proxy: bool = False) -> Room:
        if len(self.rooms) >= MAX_ROOMS:
            # выкидываем самые старые пустые комнаты
            empty = sorted(
                (r for r in self.rooms.values() if not r.clients),
                key=lambda r: r.created,
            )
            for r in empty[: max(1, MAX_ROOMS // 10)]:
                self.rooms.pop(r.id, None)
        room = Room(secrets.token_urlsafe(8), url, proxy)
        self.rooms[room.id] = room
        return room

    def get(self, room_id: str) -> Room | None:
        return self.rooms.get(room_id)


PLAYER_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="referrer" content="strict-origin-when-cross-origin" />
  <title>Смотрим вместе</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/hls.js@1.5.17/dist/hls.min.js"></script>
  <script src="https://www.youtube.com/iframe_api"></script>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0; background: #0b0b0c; color: #fff;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      display: flex; flex-direction: column; align-items: center;
      min-height: 100vh; padding: 10px; gap: 10px;
    }
    video { width: 100%; max-width: 960px; max-height: 70vh; border-radius: 10px; background: #000; }
    #ytwrap {
      display: none; width: 100%; max-width: 960px; aspect-ratio: 16 / 9;
      border-radius: 10px; overflow: hidden; background: #000;
    }
    #ytwrap iframe { width: 100%; height: 100%; border: 0; }
    .bar { width: 100%; max-width: 960px; display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
    .bar input {
      flex: 1; min-width: 160px; padding: 10px; border-radius: 8px;
      border: 1px solid #333; background: #17171a; color: #fff; font-size: 14px;
    }
    button {
      padding: 10px 14px; border-radius: 8px; border: 0;
      background: #2a7cff; color: #fff; font-size: 14px;
    }
    button.sec { background: #26262b; }
    .status { font-size: 13px; color: #b5b5be; max-width: 960px; text-align: center; word-break: break-all; }
    .error { color: #ff8a8a; }
    .chat { width: 100%; max-width: 960px; display: flex; flex-direction: column; gap: 8px; }
    #chatlog {
      height: 28vh; min-height: 120px; overflow-y: auto; background: #131316;
      border-radius: 10px; padding: 8px 10px; font-size: 14px;
    }
    #chatlog .m { margin: 3px 0; word-break: break-word; }
    #chatlog .n { color: #6aa8ff; font-weight: 600; }
  </style>
</head>
<body>
  <video id="video" controls playsinline></video>
  <div id="ytwrap"><div id="yt"></div></div>
  <div class="status" id="status">Подключаюсь...</div>
  <div class="bar">
    <input id="newUrl" placeholder="Вставь другую ссылку на видео или YouTube" />
    <button id="loadBtn">Загрузить</button>
  </div>
  <div class="bar">
    <button class="sec" id="syncBtn">⟳ Синхронизировать</button>
    <button class="sec" id="copyBtn">🔗 Копировать ссылку</button>
  </div>
  <div class="chat">
    <div id="chatlog"></div>
    <div class="bar">
      <input id="chatInput" maxlength="500" placeholder="Сообщение..." autocomplete="off" />
      <button id="chatBtn">Отправить</button>
    </div>
  </div>
  <script>
    if (window.Telegram && window.Telegram.WebApp) {
      window.Telegram.WebApp.ready();
      window.Telegram.WebApp.expand();
    }

    const roomId = location.pathname.split("/").filter(Boolean).pop();
    const video = document.getElementById("video");
    const statusEl = document.getElementById("status");
    const ytWrap = document.getElementById("ytwrap");
    let hls = null;
    let ws = null;
    let applying = false;   // true, пока применяем чужое событие
    let viewers = 1;
    let currentUrl = "";

    let mode = "video";     // "video" или "yt"
    let yt = null;
    let ytReady = false;
    let pendingYtId = null;
    let pendingState = null;
    let lastT = 0;
    let lastTick = performance.now();
    let lastPlaying = false;

    function setStatus(text, isError) {
      statusEl.textContent = text;
      statusEl.className = "status" + (isError ? " error" : "");
    }
    function updateStatus() { setStatus("Зрителей в комнате: " + viewers); }

    function quiet(fn) {
      applying = true;
      try { fn(); } finally { setTimeout(() => { applying = false; }, 700); }
    }

    function ytId(u) {
      try {
        const x = new URL(u);
        const h = x.hostname.replace(/^www[.]/, "").replace(/^m[.]/, "");
        if (h === "youtu.be") return x.pathname.split("/").filter(Boolean)[0] || null;
        if (h === "youtube.com" || h === "music.youtube.com") {
          if (x.pathname === "/watch") return x.searchParams.get("v");
          const parts = x.pathname.split("/").filter(Boolean);
          if (["embed", "shorts", "live"].includes(parts[0]) && parts[1]) return parts[1];
        }
      } catch (e) {}
      return null;
    }

    // ---------- обычное видео ----------
    function useVideo(url) {
      mode = "video";
      ytWrap.style.display = "none";
      video.style.display = "";
      if (yt && ytReady) { try { yt.pauseVideo(); } catch (e) {} }
      if (hls) { hls.destroy(); hls = null; }
      const isHls = url.toLowerCase().includes(".m3u8");
      if (isHls && window.Hls && window.Hls.isSupported()) {
        hls = new window.Hls();
        hls.loadSource(url);
        hls.attachMedia(video);
        hls.on(window.Hls.Events.ERROR, (_e, d) => {
          if (d && d.fatal) setStatus("Ошибка потока (CORS или защита сайта).", true);
        });
      } else {
        video.src = url;
      }
    }

    // ---------- YouTube ----------
    function createYt(id) {
      if (!(window.YT && window.YT.Player)) { pendingYtId = id; return; }
      yt = new window.YT.Player("yt", {
        videoId: id,
        playerVars: { playsinline: 1, rel: 0, origin: location.origin },
        events: { onReady: onYtReady, onStateChange: onYtState, onError: onYtError },
      });
    }
    window.onYouTubeIframeAPIReady = function () {
      if (pendingYtId && !yt) { const id = pendingYtId; pendingYtId = null; createYt(id); }
    };
    function onYtReady() {
      ytReady = true;
      if (pendingYtId) { yt.cueVideoById(pendingYtId); pendingYtId = null; }
      if (pendingState) { const s = pendingState; pendingState = null; applyState(s); }
    }
    function onYtState(e) {
      if (applying || mode !== "yt") return;
      if (e.data === 1) send({ type: "play", t: yt.getCurrentTime() });
      else if (e.data === 2) send({ type: "pause", t: yt.getCurrentTime() });
    }
    function onYtError(e) {
      const msgs = {
        2: "Неверная ссылка на видео YouTube.",
        5: "Ошибка плеера YouTube.",
        100: "Видео не найдено или удалено.",
        101: "Автор запретил встраивание этого видео.",
        150: "Автор запретил встраивание этого видео.",
        153: "YouTube не принял запрос плеера. Попробуй другое видео.",
      };
      setStatus(msgs[e.data] || ("Ошибка YouTube: " + e.data), true);
    }
    function useYt(id) {
      mode = "yt";
      if (hls) { hls.destroy(); hls = null; }
      video.pause();
      video.removeAttribute("src");
      video.load();
      video.style.display = "none";
      ytWrap.style.display = "block";
      if (yt && ytReady) yt.cueVideoById(id);
      else if (yt) pendingYtId = id;
      else createYt(id);
    }

    setInterval(() => {
      if (mode !== "yt" || !ytReady) return;
      const cur = yt.getCurrentTime();
      const now = performance.now();
      const expected = lastPlaying ? lastT + (now - lastTick) / 1000 : lastT;
      if (!applying && Math.abs(cur - expected) > 1.5) send({ type: "seek", t: cur });
      lastT = cur;
      lastTick = now;
      lastPlaying = yt.getPlayerState() === 1;
    }, 1000);

    // ---------- общее ----------
    function setSource(url) {
      currentUrl = url;
      const id = ytId(url);
      if (id) useYt(id); else useVideo(url);
    }

    function isPlaying() {
      if (mode === "yt") return ytReady && yt.getPlayerState() === 1;
      return !video.paused;
    }

    function tryPlay() {
      const p = video.play();
      if (p && p.catch) p.catch(() => setStatus("Нажми ▶ на плеере, чтобы начать (браузер блокирует автозапуск).", true));
    }

    function applyState(m) {
      quiet(() => {
        if (m.url && m.url !== currentUrl) setSource(m.url);
        if (mode === "yt") {
          if (!ytReady) { pendingState = m; return; }
          if (Math.abs(yt.getCurrentTime() - m.t) > 0.7) yt.seekTo(m.t, true);
          if (m.playing) yt.playVideo(); else yt.pauseVideo();
          return;
        }
        const seek = () => {
          if (Math.abs(video.currentTime - m.t) > 0.7) video.currentTime = m.t;
          if (m.playing) tryPlay(); else video.pause();
        };
        if (video.readyState >= 1) seek();
        else video.addEventListener("loadedmetadata", seek, { once: true });
      });
    }

    // ---------- чат ----------
    const chatLog = document.getElementById("chatlog");
    const chatInput = document.getElementById("chatInput");
    let myName = "Гость " + Math.floor(Math.random() * 900 + 100);
    try {
      const tg = window.Telegram && window.Telegram.WebApp;
      const u = tg && tg.initDataUnsafe && tg.initDataUnsafe.user;
      if (u && u.first_name) myName = u.first_name;
    } catch (e) {}

    function addChat(m) {
      const row = document.createElement("div");
      row.className = "m";
      const n = document.createElement("span");
      n.className = "n";
      n.textContent = m.name + ": ";
      const t = document.createElement("span");
      t.textContent = m.text;
      row.appendChild(n);
      row.appendChild(t);
      chatLog.appendChild(row);
      while (chatLog.childNodes.length > 200) chatLog.removeChild(chatLog.firstChild);
      chatLog.scrollTop = chatLog.scrollHeight;
    }
    function sendChat() {
      const text = chatInput.value.trim();
      if (!text) return;
      send({ type: "chat", name: myName, text: text });
      chatInput.value = "";
    }
    document.getElementById("chatBtn").onclick = sendChat;
    chatInput.addEventListener("keydown", (e) => { if (e.key === "Enter") sendChat(); });

    function send(obj) {
      if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj));
    }

    function connect() {
      const proto = location.protocol === "https:" ? "wss" : "ws";
      ws = new WebSocket(proto + "://" + location.host + "/ws/" + roomId);
      ws.onopen = () => setStatus("Подключено");
      ws.onclose = () => { setStatus("Соединение потеряно, переподключаюсь...", true); setTimeout(connect, 2000); };
      ws.onmessage = (ev) => {
        let m; try { m = JSON.parse(ev.data); } catch (e) { return; }
        if (m.type === "init") {
          viewers = m.viewers; applyState(m); updateStatus();
          chatLog.textContent = "";
          (m.chat || []).forEach(addChat);
        }
        else if (m.type === "chat") { addChat(m); }
        else if (m.type === "viewers") { viewers = m.n; updateStatus(); }
        else if (m.type === "play") { applyState({ playing: true, t: m.t }); }
        else if (m.type === "pause") { applyState({ playing: false, t: m.t }); }
        else if (m.type === "seek") { applyState({ playing: isPlaying(), t: m.t }); }
        else if (m.type === "load") { applyState({ url: m.url, playing: false, t: 0 }); }
        else if (m.type === "error") { setStatus(m.message, true); }
      };
    }

    video.addEventListener("play",   () => { if (!applying && mode === "video") send({ type: "play",  t: video.currentTime }); });
    video.addEventListener("pause",  () => { if (!applying && mode === "video") send({ type: "pause", t: video.currentTime }); });
    video.addEventListener("seeked", () => { if (!applying && mode === "video") send({ type: "seek",  t: video.currentTime }); });
    video.addEventListener("error", () => {
      if (mode !== "video") return;
      const codes = {1: "загрузка прервана", 2: "сетевая ошибка", 3: "ошибка декодирования", 4: "формат не поддерживается или доступ запрещён сайтом"};
      const c = video.error ? video.error.code : 0;
      setStatus("Видео не открылось: " + (codes[c] || "неизвестная ошибка") + ". Источник: " + currentUrl.slice(0, 80), true);
    });

    document.getElementById("loadBtn").onclick = () => {
      const u = document.getElementById("newUrl").value.trim();
      if (!u) return;
      send({ type: "load", url: u });
      applyState({ url: u, playing: false, t: 0 });
    };
    document.getElementById("syncBtn").onclick = () => send({ type: "sync" });
    document.getElementById("copyBtn").onclick = () => {
      const link = location.origin + "/r/" + roomId;
      if (navigator.clipboard) navigator.clipboard.writeText(link).then(() => setStatus("Ссылка скопирована"));
      else prompt("Ссылка на комнату:", link);
    };

    connect();
  </script>
</body>
</html>
"""


async def room_page(request: web.Request) -> web.Response:
    store: RoomStore = request.app["store"]
    if store.get(request.match_info["room_id"]) is None:
        return web.Response(status=404, text="Комната не найдена или устарела. Создай новую через бота.")
    return web.Response(text=PLAYER_HTML, content_type="text/html")


async def ws_handler(request: web.Request) -> web.StreamResponse:
    store: RoomStore = request.app["store"]
    room = store.get(request.match_info["room_id"])
    if room is None:
        return web.Response(status=404, text="no such room")
    if len(room.clients) >= MAX_VIEWERS:
        return web.Response(status=429, text="room is full")

    ws = web.WebSocketResponse(heartbeat=25, max_msg_size=16 * 1024)
    await ws.prepare(request)
    room.clients.add(ws)
    await ws.send_json(room.snapshot())
    await broadcast(room, {"type": "viewers", "n": len(room.clients)}, skip=ws)

    last_chat = 0.0
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                m = json.loads(msg.data)
                kind = m.get("type")
                if kind == "chat":
                    now = time.monotonic()
                    if now - last_chat < 0.5:
                        continue
                    last_chat = now
                    text = str(m.get("text", "")).strip()[:500]
                    name = str(m.get("name", "")).strip()[:30] or "Гость"
                    if not text:
                        continue
                    entry = {"type": "chat", "name": name, "text": text}
                    room.chat.append(entry)
                    del room.chat[:-50]
                    await broadcast(room, entry)
                elif kind == "play":
                    room.set_state(True, float(m["t"]))
                    await broadcast(room, {"type": "play", "t": room.pos}, skip=ws)
                elif kind == "pause":
                    room.set_state(False, float(m["t"]))
                    await broadcast(room, {"type": "pause", "t": room.pos}, skip=ws)
                elif kind == "seek":
                    room.set_state(room.playing, float(m["t"]))
                    await broadcast(room, {"type": "seek", "t": room.pos}, skip=ws)
                elif kind == "load":
                    url = str(m.get("url", "")).strip()
                    if not valid_http_url(url):
                        await ws.send_json({"type": "error", "message": "Нужна ссылка http(s)://..."})
                        continue
                    room.load(url)
                    await broadcast(room, {"type": "load", "url": url}, skip=ws)
                elif kind == "sync":
                    await ws.send_json(room.snapshot())
            except (ValueError, KeyError, TypeError):
                continue
    finally:
        room.clients.discard(ws)
        await broadcast(room, {"type": "viewers", "n": len(room.clients)})
    return ws


async def broadcast(room: Room, payload: dict, skip=None) -> None:
    for client in list(room.clients):
        if client is skip or client.closed:
            continue
        try:
            await client.send_json(payload)
        except ConnectionError:
            room.clients.discard(client)


async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def host_is_public(url: str) -> bool:
    """Защита от SSRF: не ходим на внутренние адреса."""
    host = urlparse(url).hostname
    if not host:
        return False
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        try:
            if not ipaddress.ip_address(info[4][0]).is_global:
                return False
        except ValueError:
            return False
    return True


PROXY_HEADERS = (
    "Content-Type",
    "Content-Length",
    "Content-Range",
    "Accept-Ranges",
    "Last-Modified",
    "ETag",
)


async def proxy_handler(request: web.Request) -> web.StreamResponse:
    """Отдаёт видео комнаты через сервер (с поддержкой Range для перемотки)."""
    store: RoomStore = request.app["store"]
    room = store.get(request.match_info["room_id"])
    if room is None or not room.proxy:
        return web.Response(status=404, text="not found")
    if not await host_is_public(room.upstream):
        return web.Response(status=403, text="forbidden")

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        )
    }
    if "Range" in request.headers:
        headers["Range"] = request.headers["Range"]

    session: ClientSession = request.app["http"]
    try:
        async with session.get(
            room.upstream,
            headers=headers,
            timeout=ClientTimeout(total=None, sock_connect=15, sock_read=60),
        ) as up:
            resp = web.StreamResponse(status=up.status)
            for name in PROXY_HEADERS:
                if name in up.headers:
                    resp.headers[name] = up.headers[name]
            await resp.prepare(request)
            async for chunk in up.content.iter_chunked(64 * 1024):
                await resp.write(chunk)
            await resp.write_eof()
            return resp
    except (ConnectionResetError, asyncio.CancelledError):
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("proxy failed for room %s: %r", room.id, exc)
        return web.Response(status=502, text="upstream error")


async def http_session_ctx(app: web.Application):
    app["http"] = ClientSession()
    yield
    await app["http"].close()


def build_app(store: RoomStore) -> web.Application:
    app = web.Application()
    app["store"] = store
    app.cleanup_ctx.append(http_session_ctx)
    app.router.add_get("/r/{room_id}", room_page)
    app.router.add_get("/ws/{room_id}", ws_handler)
    app.router.add_get("/p/{room_id}", proxy_handler)
    app.router.add_get("/health", health)
    return app
