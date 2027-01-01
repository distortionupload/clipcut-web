"""ClipCut Web: веб-страница для скачивания видео и аудио (yt-dlp + ffmpeg) в домашней сети."""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import quote

from aiohttp import web

import downloader as dl
import sponsor
import translate
from utils import find_url, fmt_time, parse_time, safe_name, short_error, url_start

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("clipcut")

PORT = int(os.getenv("APP_PORT", "8080"))
DATA_DIR = os.getenv("DATA_DIR", "/data")
DL_DIR = os.path.join(DATA_DIR, "downloads")
MAX_PARALLEL = max(1, int(os.getenv("MAX_PARALLEL", "2")))
KEEP_HOURS = float(os.getenv("KEEP_HOURS", "24"))
PASSWORD = os.getenv("APP_PASSWORD", "")
AUTO_UPDATE = os.getenv("AUTO_UPDATE", "1") == "1"
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

SEM = asyncio.Semaphore(MAX_PARALLEL)
ACTIVE = ("queued", "running")


@dataclass
class Job:
    id: str
    url: str
    title: str
    mode: str
    height: int | None
    start: float | None
    end: float | None
    name: str
    thumbnail: str | None = None
    no_ads: bool = False            # вырезать рекламу по SponsorBlock
    translated: str = ""            # русская озвучка поверх оригинала: usual | live (живые голоса)
    note: str = ""                  # что получилось с переводом и рекламой
    status: str = "queued"          # queued | running | done | error | cancelled
    error: str = ""
    file: str = ""
    size: int = 0
    created: float = field(default_factory=time.time)
    finished: float = 0
    progress: dict = field(default_factory=dict)
    cancel: threading.Event = field(default_factory=threading.Event)

    @property
    def dir(self) -> str:
        return os.path.join(DL_DIR, self.id)

    def public(self) -> dict:
        p = self.progress
        pct = None
        if p.get("total"):
            pct = min(100.0, 100.0 * (p.get("done") or 0) / p["total"])
        return {
            "id": self.id, "url": self.url, "title": self.title, "mode": self.mode,
            "height": self.height, "start": self.start, "end": self.end, "name": self.name,
            "thumbnail": self.thumbnail, "status": self.status, "error": self.error,
            "note": self.note,
            "filename": os.path.basename(self.file) if self.file else "", "size": self.size,
            "created": self.created, "finished": self.finished,
            "phase": p.get("phase"), "percent": pct, "speed": p.get("speed"), "eta": p.get("eta"),
        }

    def save(self) -> None:
        d = {k: v for k, v in self.public().items()}
        d["file"] = self.file
        with open(os.path.join(self.dir, "job.json"), "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)


JOBS: dict[str, Job] = {}


def load_saved_jobs() -> None:
    """После перезапуска показываем уже готовые файлы; недокачанное удаляем."""
    os.makedirs(DL_DIR, exist_ok=True)
    for jid in os.listdir(DL_DIR):
        d = os.path.join(DL_DIR, jid)
        meta = os.path.join(d, "job.json")
        try:
            m = json.load(open(meta, encoding="utf-8"))
            if m.get("status") != "done" or not os.path.isfile(m.get("file", "")):
                raise ValueError
            j = Job(id=jid, url=m["url"], title=m["title"], mode=m["mode"], height=m.get("height"),
                    start=m.get("start"), end=m.get("end"), name=m["name"], thumbnail=m.get("thumbnail"),
                    note=m.get("note", ""),
                    status="done", file=m["file"], size=m.get("size", 0),
                    created=m.get("created", time.time()), finished=m.get("finished", time.time()))
            JOBS[jid] = j
        except Exception:  # noqa: BLE001
            shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- jobs

def remove_ads(job: Job, path: str, section: tuple | None) -> str:
    """Вырезает рекламу из готового файла. Возвращает пояснение; при сбое файл остаётся целым."""
    try:
        info = dl.get_info(job.url)
        if not info.get("is_youtube"):
            return ""
        segs = sponsor.segments(info)
        if segs is None:
            return "SponsorBlock не ответил, реклама не вырезана"
        ads = sponsor.within(segs, section)
        if not ads:
            return "реклама в SponsorBlock не отмечена"
        job.progress.update(phase="ads")
        cut = sponsor.cut(path, ads, section)
    except Exception:  # noqa: BLE001
        if not job.cancel.is_set():
            log.exception("sponsor cut failed: job %s", job.id)
        return "не удалось вырезать рекламу"
    if cut < 1:
        return "весь отрезок отмечен как реклама, оставлен как есть"
    return f"вырезана реклама: {fmt_time(cut)}"


def get_voice(job: Job) -> tuple[str, bool]:
    info = dl.get_info(job.url)
    return translate.voice(info, os.path.join(job.dir, ".tmp", "ru"), job.cancel, dl.COOKIES,
                           job.translated == "live" and info["can_live"])


async def add_voice(job: Job, voice: asyncio.Task, path: str, section: tuple | None) -> str:
    """Дожидается озвучки и накладывает её. Возвращает пояснение; при сбое файл остаётся с оригиналом."""
    job.progress.update(phase="translate")
    try:
        voice_path, live = await voice
        job.progress.update(phase="mix")
        await asyncio.to_thread(translate.mix, path, voice_path, section)
    except Exception as e:  # noqa: BLE001
        if not job.cancel.is_set():
            log.exception("translate failed: job %s", job.id)
        return "без перевода" + ("" if "ffmpeg" in str(e) else f" ({short_error(e)})")
    kind = "живые голоса" if live else "обычные голоса (живые для ролика недоступны)" if job.translated == "live" else ""
    return "русская озвучка: Яндекс" + (f", {kind}" if kind else "")


async def stop_on_cancel(job: Job) -> None:
    """Пока задача выполняется, после отмены останавливает её ffmpeg: скачивание, перевод, вырезание рекламы."""
    while True:
        await asyncio.sleep(1)
        if job.cancel.is_set():
            await asyncio.to_thread(dl.kill_ffmpeg, job.dir)


async def run_job(job: Job) -> None:
    async with SEM:
        if job.cancel.is_set():
            job.status = "cancelled"
            return
        job.status = "running"
        section = (job.start, job.end) if job.start is not None and job.end is not None else None
        # озвучка готовится, пока скачивается видео
        voice = asyncio.create_task(asyncio.to_thread(get_voice, job)) if job.translated else None
        stopper = asyncio.create_task(stop_on_cancel(job))
        try:
            path = await asyncio.to_thread(dl.download, job.url, job.dir, job.mode, job.height,
                                           section, job.name, job.progress, job.cancel)
            notes = [await add_voice(job, voice, path, section)] if voice else []
            if job.no_ads and not job.cancel.is_set():
                notes.append(await asyncio.to_thread(remove_ads, job, path, section))
            if job.cancel.is_set():
                raise dl.Cancelled()
            job.note = " · ".join(filter(None, notes))
            job.file, job.size = path, os.path.getsize(path)
            job.status = "done"
            job.save()
            log.info("done %s: %s (%d bytes)", job.id, os.path.basename(path), job.size)
        except dl.Cancelled:
            job.status = "cancelled"
        except Exception as e:  # noqa: BLE001
            if job.cancel.is_set():
                job.status = "cancelled"
            else:
                job.status, job.error = "error", short_error(e)
                log.warning("job %s failed: %s", job.id, e)
        finally:
            stopper.cancel()
            job.finished = time.time()
            if voice:
                job.cancel.set()  # скачивание могло сорваться раньше, чем готова озвучка
                await asyncio.wait([voice])
                voice.exception()  # уже показана в пояснении
            shutil.rmtree(os.path.join(job.dir, ".tmp") if job.status == "done" else job.dir, ignore_errors=True)


async def cleanup_loop() -> None:
    while True:
        await asyncio.sleep(600)
        cutoff = time.time() - KEEP_HOURS * 3600
        for jid, j in list(JOBS.items()):
            if j.status not in ACTIVE and (j.finished or j.created) < cutoff:
                shutil.rmtree(j.dir, ignore_errors=True)
                JOBS.pop(jid, None)


def _ytdlp_version() -> str:
    r = subprocess.run([sys.executable, "-m", "yt_dlp", "--version"], capture_output=True, text=True)
    return r.stdout.strip()


async def update_loop() -> None:
    """Раз в сутки обновляет yt-dlp; если вышла новая версия и ничего не качается — перезапуск
    (Docker сам поднимет контейнер, готовые файлы сохранятся)."""
    while True:
        await asyncio.sleep(24 * 3600)
        if any(j.status in ACTIVE for j in JOBS.values()):
            continue
        old = await asyncio.to_thread(_ytdlp_version)
        await asyncio.to_thread(subprocess.run, [sys.executable, "-m", "pip", "install", "-q", "-U",
                                                 "yt-dlp[default]"], capture_output=True)
        new = await asyncio.to_thread(_ytdlp_version)
        if new and new != old and not any(j.status in ACTIVE for j in JOBS.values()):
            log.info("yt-dlp %s -> %s, restarting", old, new)
            os._exit(0)


# ---------------------------------------------------------------- http

@web.middleware
async def auth_mw(request: web.Request, handler):
    if PASSWORD:
        h = request.headers.get("Authorization", "")
        ok = False
        if h.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(h[6:]).decode().partition(":")
                ok = hmac.compare_digest(pw, PASSWORD)
            except Exception:  # noqa: BLE001
                ok = False
        if not ok:
            return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="ClipCut"'})
    return await handler(request)


def jerr(msg: str, status: int = 400) -> web.Response:
    return web.json_response({"error": msg}, status=status)


async def index(_: web.Request) -> web.FileResponse:
    return web.FileResponse(os.path.join(STATIC, "index.html"), headers={"Cache-Control": "no-cache"})


async def api_info(request: web.Request) -> web.Response:
    body = await request.json()
    url = find_url(body.get("url", ""))
    if not url:
        return jerr("Вставьте ссылку, начинающуюся с http:// или https://")
    try:
        # время в ссылке относится к клипу, тогда его и берём
        info = await asyncio.to_thread(dl.get_info if url_start(url) else dl.get_info_track, url)
    except Exception as e:  # noqa: BLE001
        log.info("info failed for %s: %s", url, e)
        return jerr(short_error(e), 422)
    info = dict(info)
    info["link_start"] = url_start(url)
    return web.json_response(info)


async def api_create(request: web.Request) -> web.Response:
    b = await request.json()
    url = find_url(b.get("url", ""))
    if not url:
        return jerr("Нет ссылки")
    mode = "audio" if b.get("mode") == "audio" else "video"
    height = int(b["height"]) if str(b.get("height") or "").isdigit() else None
    start, end = parse_time(b.get("start")), parse_time(b.get("end"))
    title = (b.get("title") or "video")[:200]
    dur = b.get("duration")
    if start is not None or end is not None:
        start = start or 0.0
        if end is None:
            if not dur:
                return jerr("Укажите конец отрезка: длительность видео неизвестна")
            end = float(dur)
        if end <= start:
            return jerr("Конец отрезка должен быть позже начала")
        if dur and start >= float(dur):
            return jerr("Начало отрезка дальше конца видео")
        if start <= 0.5 and dur and end >= float(dur) - 0.5:
            start = end = None  # это всё видео целиком
    name = title
    if start is not None:
        name = f"{title} [{fmt_time(start)}-{fmt_time(end)}]".replace(":", ".")
    if mode == "video" and height:
        name += f" {height}p"
    job = Job(id=uuid.uuid4().hex[:12], url=url, title=title, mode=mode, height=height,
              start=start, end=end, name=safe_name(name), thumbnail=b.get("thumbnail"),
              no_ads=b.get("no_ads") is True, translated={"live": "live", "usual": "usual", True: "usual"}.get(b.get("translate"), ""))
    JOBS[job.id] = job
    asyncio.create_task(run_job(job))
    return web.json_response(job.public())


async def api_list(_: web.Request) -> web.Response:
    jobs = sorted(JOBS.values(), key=lambda j: j.created, reverse=True)
    return web.json_response({"jobs": [j.public() for j in jobs], "keep_hours": KEEP_HOURS})


def _job(request: web.Request) -> Job:
    j = JOBS.get(request.match_info["id"])
    if not j:
        raise web.HTTPNotFound()
    return j


async def api_cancel(request: web.Request) -> web.Response:
    j = _job(request)
    if j.status in ACTIVE:
        j.cancel.set()
        if j.status == "queued":
            j.status = "cancelled"
    return web.json_response(j.public())


async def api_delete(request: web.Request) -> web.Response:
    j = _job(request)
    j.cancel.set()
    if j.status not in ACTIVE:
        shutil.rmtree(j.dir, ignore_errors=True)
        JOBS.pop(j.id, None)
    return web.json_response({"ok": True})


async def api_file(request: web.Request) -> web.StreamResponse:
    j = _job(request)
    if j.status != "done" or not os.path.isfile(j.file):
        raise web.HTTPNotFound()
    fn = os.path.basename(j.file)
    ascii_fn = fn.encode("ascii", "replace").decode().replace("?", "_").replace('"', "_")
    disp = "inline" if request.query.get("inline") else "attachment"
    return web.FileResponse(j.file, headers={
        "Content-Disposition": f"{disp}; filename=\"{ascii_fn}\"; filename*=UTF-8''{quote(fn)}"})


async def on_startup(app: web.Application) -> None:
    load_saved_jobs()
    app["bg"] = [asyncio.create_task(cleanup_loop())]
    if AUTO_UPDATE:
        app["bg"].append(asyncio.create_task(update_loop()))
    log.info("ClipCut Web on :%d, yt-dlp %s, parallel %d, keep %sh, password %s",
             PORT, _ytdlp_version(), MAX_PARALLEL, KEEP_HOURS, "on" if PASSWORD else "off")


def main() -> None:
    app = web.Application(middlewares=[auth_mw], client_max_size=1024 * 1024)
    app.router.add_get("/", index)
    app.router.add_post("/api/info", api_info)
    app.router.add_post("/api/jobs", api_create)
    app.router.add_get("/api/jobs", api_list)
    app.router.add_post("/api/jobs/{id}/cancel", api_cancel)
    app.router.add_delete("/api/jobs/{id}", api_delete)
    app.router.add_get("/api/jobs/{id}/file", api_file)
    app.router.add_static("/static/", STATIC)
    app.on_startup.append(on_startup)
    web.run_app(app, host="0.0.0.0", port=PORT, access_log=None, print=None)


if __name__ == "__main__":
    main()
