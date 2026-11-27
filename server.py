"""Веб-сервер: комнаты совместного просмотра + синхронизация через WebSocket."""
import json
import logging
import secrets
import time
from urllib.parse import urlparse

from aiohttp import WSMsgType, web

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
    def __init__(self, room_id: str, url: str) -> None:
        self.id = room_id
        self.url = url
        self.playing = False
        self.pos = 0.0
        self.ts = time.monotonic()
        self.clients: set = set()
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
        self.url = url
        self.set_state(False, 0.0)

    def snapshot(self) -> dict:
        return {
            "type": "init",
            "url": self.url,
            "playing": self.playing,
            "t": self.position(),
            "viewers": len(self.clients),
        }


class RoomStore:
    def __init__(self) -> None:
        self.rooms: dict[str, Room] = {}

    def create(self, url: str) -> Room:
        if len(self.rooms) >= MAX_ROOMS:
            # выкидываем самые старые пустые комнаты
            empty = sorted(
                (r for r in self.rooms.values() if not r.clients),
                key=lambda r: r.created,
            )
            for r in empty[: max(1, MAX_ROOMS // 10)]:
                self.rooms.pop(r.id, None)
        room = Room(secrets.token_urlsafe(8), url)
        self.rooms[room.id] = room
        return room

    def get(self, room_id: str) -> Room | None:
        return self.rooms.get(room_id)


PLAYER_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Смотрим вместе</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/hls.js@1.5.17/dist/hls.min.js"></script>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0; background: #0b0b0c; color: #fff;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      display: flex; flex-direction: column; align-items: center;
      min-height: 100vh; padding: 10px; gap: 10px;
    }
    video { width: 100%; max-width: 960px; max-height: 70vh; border-radius: 10px; background: #000; }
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
    .status { font-size: 13px; color: #b5b5be; max-width: 960px; text-align: center; }
    .error { color: #ff8a8a; }
  </style>
</head>
<body>
  <video id="video" controls playsinline></video>
  <div class="status" id="status">Подключаюсь...</div>
  <div class="bar">
    <input id="newUrl" placeholder="Вставь другую ссылку на видео" />
    <button id="loadBtn">Загрузить</button>
  </div>
  <div class="bar">
    <button class="sec" id="syncBtn">⟳ Синхронизировать</button>
    <button class="sec" id="copyBtn">🔗 Копировать ссылку</button>
  </div>
  <script>
    if (window.Telegram && window.Telegram.WebApp) {
      window.Telegram.WebApp.ready();
      window.Telegram.WebApp.expand();
    }

    const roomId = location.pathname.split("/").filter(Boolean).pop();
    const video = document.getElementById("video");
    const statusEl = document.getElementById("status");
    let hls = null;
    let ws = null;
    let applying = false;   // true, пока применяем чужое событие
    let viewers = 1;
    let currentUrl = "";

    function setStatus(text, isError) {
      statusEl.textContent = text;
      statusEl.className = "status" + (isError ? " error" : "");
    }
    function updateStatus() { setStatus("Зрителей в комнате: " + viewers); }

    function quiet(fn) {
      applying = true;
      try { fn(); } finally { setTimeout(() => { applying = false; }, 500); }
    }

    function setSource(url) {
      currentUrl = url;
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

    function tryPlay() {
      const p = video.play();
      if (p && p.catch) p.catch(() => setStatus("Нажми ▶ на плеере, чтобы начать (браузер блокирует автозапуск).", true));
    }

    function applyState(m) {
      quiet(() => {
        if (m.url && m.url !== currentUrl) setSource(m.url);
        const seek = () => {
          if (Math.abs(video.currentTime - m.t) > 0.7) video.currentTime = m.t;
          if (m.playing) tryPlay(); else video.pause();
        };
        if (video.readyState >= 1) seek();
        else video.addEventListener("loadedmetadata", seek, { once: true });
      });
    }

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
        if (m.type === "init") { viewers = m.viewers; applyState(m); updateStatus(); }
        else if (m.type === "viewers") { viewers = m.n; updateStatus(); }
        else if (m.type === "play") { applyState({ playing: true, t: m.t }); }
        else if (m.type === "pause") { applyState({ playing: false, t: m.t }); }
        else if (m.type === "seek") { applyState({ playing: !video.paused, t: m.t }); }
        else if (m.type === "load") { applyState({ url: m.url, playing: false, t: 0 }); }
        else if (m.type === "error") { setStatus(m.message, true); }
      };
    }

    video.addEventListener("play",   () => { if (!applying) send({ type: "play",  t: video.currentTime }); });
    video.addEventListener("pause",  () => { if (!applying) send({ type: "pause", t: video.currentTime }); });
    video.addEventListener("seeked", () => { if (!applying) send({ type: "seek",  t: video.currentTime }); });

    document.getElementById("loadBtn").onclick = () => {
      const u = document.getElementById("newUrl").value.trim();
      if (u) send({ type: "load", url: u });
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

    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                m = json.loads(msg.data)
                kind = m.get("type")
                if kind == "play":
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


def build_app(store: RoomStore) -> web.Application:
    app = web.Application()
    app["store"] = store
    app.router.add_get("/r/{room_id}", room_page)
    app.router.add_get("/ws/{room_id}", ws_handler)
    app.router.add_get("/health", health)
    return app
