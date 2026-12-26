"""Закадровый перевод на русский: vot-cli (https://github.com/FOSWLY/vot-cli) берёт озвучку у Яндекса."""
from __future__ import annotations

import glob
import json
import logging
import os
import signal
import subprocess
import threading
import time

import sponsor

log = logging.getLogger("clipcut.vot")

VOT = os.getenv("VOT_CLI", "vot-cli")
TIMEOUT = float(os.getenv("TRANSLATE_TIMEOUT_SEC", "1200"))
MAX_DURATION = 4 * 3600  # ограничение Яндекса
LANGS = {"en", "zh", "ko", "ar", "fr", "it", "es", "de", "ja"}
TOKEN = os.getenv("YANDEX_TOKEN", "").strip()  # OAuth-токен Яндекса, нужен только для живых голосов
ORIGINAL_VOLUME = 0.2  # громкость оригинала под переводом


def _lang(info: dict) -> str:
    return (info.get("language") or "").split("-")[0].lower()


def available(info: dict) -> bool:
    return not info.get("is_live") and _lang(info) != "ru" and 0 < (info.get("duration") or 0) <= MAX_DURATION


def live_available(info: dict) -> bool:
    """Живые голоса Яндекс даёт только с авторизацией и только с английского.
    YouTube часто не указывает язык ролика — тогда предлагаем и считаем его английским."""
    return bool(TOKEN) and _lang(info) in ("en", "") and available(info)


def voice(info: dict, out_dir: str, cancel: threading.Event, cookies: str = "", live: bool = False) -> tuple[str, bool]:
    """Скачивает русскую озвучку всего ролика: (путь к mp3, живые ли голоса). Нет живых — берёт обычные."""
    deadline = time.time() + TIMEOUT
    if live:
        try:
            return _fetch(info, os.path.join(out_dir, "live"), cancel, cookies, deadline, True), True
        except RuntimeError:
            if cancel.is_set() or time.time() > deadline:
                raise
    return _fetch(info, out_dir, cancel, cookies, deadline, False), False


def _fetch(info: dict, out_dir: str, cancel: threading.Event, cookies: str, deadline: float, live: bool) -> str:
    """Ждёт, пока Яндекс подготовит озвучку, и скачивает её."""
    os.makedirs(out_dir, exist_ok=True)
    lang = "en" if live else _lang(info)
    # если Яндекс просит звук ролика, vot-cli сам качает его через yt-dlp — cookies нужны и там
    extra = [f"--cookies={cookies}"] if os.path.exists(cookies) else []
    if live:
        extra += ["--lively-voice", f"--api-token={TOKEN}"]
    log_path = os.path.join(out_dir, "vot.json")
    with open(log_path, "w", encoding="utf-8") as out:
        p = subprocess.Popen([VOT, "--json", "--no-title", f"--outdir={out_dir}",
                              f"--lang={lang if lang in LANGS else 'auto'}", "--reslang=ru", *extra, info["url"]],
                             stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            while p.poll() is None:
                if cancel.wait(0.5):
                    raise RuntimeError("отменено")
                if time.time() > deadline:
                    raise RuntimeError("Яндекс не успел подготовить перевод")
        finally:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)  # вместе с запущенным им yt-dlp
                p.wait()
    files = glob.glob(os.path.join(glob.escape(out_dir), "*.mp3"))
    if p.returncode != 0 or not files:
        with open(log_path, encoding="utf-8") as f:
            raw = f.read()
        try:
            why = json.loads(raw)["results"][0]["error"]
        except (ValueError, KeyError, IndexError):
            why = raw[-300:]
        log.warning("vot-cli %s%s: %s", info["url"], " (живые голоса)" if live else "", why)
        raise RuntimeError("Яндекс не смог перевести этот ролик")
    return files[0]


def mix(path: str, voice_path: str, rng: tuple | None = None) -> None:
    """Накладывает озвучку поверх приглушённого оригинала, на месте; картинка не перекодируется."""
    dur, _ = sponsor.probe(path)
    start = max(0.0, rng[0] - sponsor.lead(dur, rng)) if rng else 0.0
    base, ext = os.path.splitext(path)
    tmp = base + ".ru" + ext
    codec = ["-c:a", "libmp3lame", "-b:a", "192k"] if ext.lower() == ".mp3" else ["-c:a", "aac", "-b:a", "192k"]
    if ext.lower() in (".mp4", ".m4a", ".mov"):
        codec += ["-movflags", "+faststart"]
    graph = (f"[0:a:0]aresample=48000:async=1:first_pts=0,volume={ORIGINAL_VOLUME}[o];"
             "[1:a:0]aresample=48000[v];[o][v]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]")
    try:
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", path, "-ss", f"{start:.3f}", "-i", voice_path,
                            "-filter_complex", graph, "-map", "0:v?", "-map", "[a]", "-c:v", "copy", *codec, tmp],
                           capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            raise RuntimeError("ffmpeg: " + (r.stderr or "").strip()[-300:])
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
