"""Обёртка над yt-dlp: информация о видео и скачивание (целиком или отрезок)."""
from __future__ import annotations

import glob
import logging
import os
import signal
import threading
import time

import yt_dlp
from yt_dlp.postprocessor import MetadataParserPP
from yt_dlp.utils import download_range_func

import chunkfeed  # noqa: F401  (подменяет чтение ffmpeg с YouTube)
import sponsor
import translate
import ytmusic
from utils import safe_name

log = logging.getLogger("clipcut.dl")

DATA_DIR = os.getenv("DATA_DIR", "/data")
COOKIES = os.path.join(DATA_DIR, "cookies.txt")
# Точная (покадровая) обрезка требует перекодирования видео. Для длинных отрезков режем
# без перекодирования: быстро, но начало выравнивается по ключевому кадру (±1–3 с).
PRECISE_CUT_MAX = float(os.getenv("PRECISE_CUT_MAX_SEC", "120"))
PRECISE_PRESET = os.getenv("PRECISE_CUT_PRESET", "veryfast")
AUDIO_BITRATE = int(os.getenv("AUDIO_BITRATE", "192"))
STD_HEIGHTS = [144, 240, 360, 480, 720, 1080, 1440, 2160]


class Cancelled(Exception):
    pass


def _base_opts() -> dict:
    o = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 5,
        "fragment_retries": 10,
        "concurrent_fragment_downloads": 4,
        "noprogress": True,
    }
    if os.path.exists(COOKIES):
        o["cookiefile"] = COOKIES
    return o


# ---------------------------------------------------------------- info

_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()


def _fsize(f: dict | None, dur: float | None) -> float | None:
    if not f:
        return None
    s = f.get("filesize") or f.get("filesize_approx")
    if s:
        return float(s)
    if f.get("tbr") and dur:
        return f["tbr"] * 1000 / 8 * dur
    return None


def _summarize(info: dict, url: str) -> dict:
    dur = info.get("duration")
    formats = info.get("formats") or []
    videos = [f for f in formats if f.get("vcodec") not in (None, "none") and f.get("height")]
    audios = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    best_audio = max(audios, key=lambda f: (f.get("ext") == "m4a", f.get("abr") or f.get("tbr") or 0),
                     default=None)
    a_size = _fsize(best_audio, dur) or 0

    heights = sorted({int(f["height"]) for f in videos if f["height"] <= 4320})
    if len(heights) > 8:
        heights = [h for h in heights if h in STD_HEIGHTS] or heights[-8:]
    sizes: dict[str, float | None] = {}
    for h in heights:
        cand = [f for f in videos if f["height"] <= h]
        avc = [f for f in cand if str(f.get("vcodec", "")).startswith("avc1")]
        v = max(avc or cand, key=lambda f: (f["height"], f.get("tbr") or 0))
        vs = _fsize(v, dur)
        has_audio = v.get("acodec") not in (None, "none")
        sizes[str(h)] = (vs + (0 if has_audio else a_size)) if vs else None

    chapters = [
        {"start": float(c.get("start_time") or 0), "end": float(c.get("end_time") or 0),
         "title": (c.get("title") or f"Глава {i + 1}").strip()}
        for i, c in enumerate(info.get("chapters") or [])
    ]
    extractor = info.get("extractor_key") or info.get("extractor") or ""
    thumb = info.get("thumbnail")
    if extractor.lower().startswith("youtube") and info.get("id"):
        thumb = f"https://i.ytimg.com/vi/{info['id']}/hqdefault.jpg"
    return {
        "id": info.get("id"),
        "url": info.get("webpage_url") or info.get("original_url") or url,
        "title": info.get("title") or "video",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": float(dur) if dur else None,
        "thumbnail": thumb,
        "site": info.get("extractor_key") or info.get("extractor") or "",
        "is_youtube": extractor.lower().startswith("youtube"),
        "language": info.get("language"),
        "is_live": bool(info.get("is_live")),
        "chapters": chapters,
        "heights": heights,
        "sizes": sizes,
        "audio_size": (AUDIO_BITRATE * 1000 / 8 * dur) if dur else None,
        "has_video": bool(videos) or not formats,
        # у песен YouTube Music есть альбом, у клипов нет
        "is_song": extractor.lower().startswith("youtube") and bool(info.get("track") and info.get("album")),
    }


def get_info(url: str, ttl: float = 900) -> dict:
    now = time.time()
    with _cache_lock:
        hit = _cache.get(url)
        if hit and now - hit[0] < ttl:
            return hit[1]
    opts = _base_opts() | {"skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        # страница со встроенным видео или плейлист — берём первое видео
        if info.get("_type") in ("playlist", "multi_video") or info.get("entries") is not None:
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                raise yt_dlp.utils.DownloadError("На странице не нашлось видео")
            info = entries[0]
            if not info.get("formats") and info.get("url"):
                info = ydl.extract_info(info["url"], download=False)
    summary = _summarize(info, url)
    summary["ads"] = sponsor.segments(summary)  # None — SponsorBlock не ответил
    summary["can_translate"] = translate.available(summary)
    summary["can_live"] = translate.live_available(summary)
    with _cache_lock:
        if len(_cache) > 200:
            _cache.clear()
        _cache[url] = (now, summary)
        _cache[summary["url"]] = (now, summary)
    return summary


def get_info_track(url: str) -> dict:
    """Как get_info, но для ссылки YouTube Music вместо клипа по возможности берёт трек с обложкой."""
    track, is_track, _ = ytmusic.find_track(url, [None])
    try:
        info = get_info(track)
    except yt_dlp.utils.DownloadError:
        if track == url:
            raise
        return get_info(url)
    return info | {"is_track": True, "was_clip": track != url} if is_track else info


# ---------------------------------------------------------------- download

def kill_ffmpeg(out_dir: str) -> None:
    """Останавливает ffmpeg, который работает в папке этой задачи (сам он при отмене не прерывается)."""
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(p, "rb") as f:
                args = f.read().split(b"\0")
            if os.path.basename(args[0]) == b"ffmpeg" and any(os.fsencode(out_dir + os.sep) in a for a in args):
                os.kill(int(p.split("/")[2]), signal.SIGKILL)
        except OSError:  # процесс уже завершился
            pass


def download(url: str, out_dir: str, mode: str, height: int | None,
             section: tuple[float, float] | None, name: str,
             progress: dict, cancel: threading.Event) -> str:
    os.makedirs(out_dir, exist_ok=True)
    opts = _base_opts()
    opts["outtmpl"] = os.path.join(out_dir, safe_name(name).replace("%", "%%") + ".%(ext)s")
    opts["paths"] = {"temp": os.path.join(out_dir, ".tmp")}

    def hook(d: dict):
        if cancel.is_set():
            raise Cancelled()
        if d.get("status") == "downloading":
            progress.update(phase="download",
                            done=d.get("downloaded_bytes") or 0,
                            total=d.get("total_bytes") or d.get("total_bytes_estimate"),
                            speed=d.get("speed"), eta=d.get("eta"))
        elif d.get("status") == "finished":
            progress.update(phase="processing")

    def pp_hook(d: dict):
        if cancel.is_set():
            raise Cancelled()
        if d.get("status") == "started":
            progress.update(phase="processing")

    opts["progress_hooks"] = [hook]
    opts["postprocessor_hooks"] = [pp_hook]

    if mode == "audio":
        # Нет отдельной аудиодорожки (Rutube, VK…) — берём самое лёгкое видео со звуком:
        # точная обрезка перекодирует видео, и из 1080p вырезать звук было бы долго.
        opts["format"] = "ba[ext=m4a]/ba/wa*[vcodec!=none][height>=240]/w"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                                   "preferredquality": str(AUDIO_BITRATE)}]
        if get_info(url).get("is_song"):  # обложка альбома — квадрат в центре картинки 16:9
            opts["writethumbnail"] = True
            # в исполнители попадают и авторы текста с музыкой, оставляем первого — главного
            first = (MetadataParserPP.Actions.INTERPRET, "%(artists.0)s", "%(meta_artist)s")
            opts["postprocessors"] += [{"key": "MetadataParser", "when": "pre_process", "actions": [first]}, {"key": "FFmpegMetadata"},
                                       {"key": "FFmpegThumbnailsConvertor", "format": "jpg"}, {"key": "EmbedThumbnail"}]
            opts["postprocessor_args"] = {"thumbnailsconvertor+ffmpeg_o": ["-vf", "crop=min(iw\\,ih):min(iw\\,ih)", "-q:v", "2"]}
    else:
        h = f"[height<={height}]" if height else ""
        opts["format"] = (f"bv*{h}[vcodec^=avc1]+ba[ext=m4a]/bv*{h}+ba/b{h}[ext=mp4]/b{h}"
                          f"/bv*+ba/b[ext=mp4]/b")
        opts["merge_output_format"] = "mp4"

    if section:
        start, end = section
        opts["download_ranges"] = download_range_func(None, [(start, end)])
        precise = (end - start) <= PRECISE_CUT_MAX
        opts["force_keyframes_at_cuts"] = precise
        if precise and mode != "audio":
            opts["external_downloader_args"] = {"ffmpeg_o": ["-preset", PRECISE_PRESET, "-crf", "22"]}

    progress.update(phase="start")
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    if cancel.is_set():
        raise Cancelled()

    files = [p for p in glob.glob(os.path.join(glob.escape(out_dir), "*"))
             if os.path.isfile(p) and not p.endswith((".part", ".ytdl", ".temp", ".json"))]
    if not files:
        raise RuntimeError("Файл не скачался")
    return max(files, key=os.path.getsize)
