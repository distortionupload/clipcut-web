"""Вырезание вшитой в ролик рекламы YouTube по разметке SponsorBlock (https://sponsor.ajay.app)."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("clipcut.sb")

API = os.getenv("SPONSORBLOCK_API", "https://sponsor.ajay.app").rstrip("/")
# sponsor — оплаченная реклама; можно добавить selfpromo, interaction, intro, outro…
CATEGORIES = [c.strip() for c in os.getenv("SPONSORBLOCK_CATEGORIES", "sponsor").split(",") if c.strip()]
MIN_PIECE = 0.5  # куски короче не оставляем

_cache: dict[str, tuple[float, list]] = {}


def segments(info: dict, ttl: float = 900) -> list | None:
    """[[start, end], …] рекламы; [] — реклама не размечена; None — сервис не ответил."""
    vid = info.get("id")
    if not info.get("is_youtube") or not vid:
        return []
    hit = _cache.get(vid)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    # отправляем только первые 4 символа хеша, а не ID ролика — так задумано в API
    prefix = hashlib.sha256(vid.encode()).hexdigest()[:4]
    q = urllib.parse.urlencode({"service": "YouTube", "categories": json.dumps(CATEGORIES),
                                "actionTypes": '["skip"]'})
    req = urllib.request.Request(f"{API}/api/skipSegments/{prefix}?{q}", headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=6) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code != 404:  # 404 — для этого префикса ничего не размечено
            log.warning("sponsorblock: %s", e)
            return None
        data = []
    except (OSError, ValueError) as e:
        log.warning("sponsorblock: %s", e)
        return None
    dur = info.get("duration")
    raw = []
    for v in data:
        if v.get("videoID") != vid:
            continue
        for s in v.get("segments") or []:
            a, b = (float(x) for x in s["segment"])
            vd = s.get("videoDuration")
            if dur and vd and abs(dur - vd) > 2:
                continue  # разметка для другой версии ролика
            if b - a >= 1:
                raw.append([a, b])
    out: list = []
    for a, b in sorted(raw):
        if out and a <= out[-1][1] + MIN_PIECE:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    if len(_cache) > 500:
        _cache.clear()
    _cache[vid] = (time.time(), out)
    return out


def within(segs: list, rng: tuple | None) -> list:
    """Реклама внутри отрезка, время — от начала отрезка."""
    if not rng:
        return [list(s) for s in segs]
    s0, e0 = rng
    return [[max(a, s0) - s0, min(b, e0) - s0] for a, b in segs if min(b, e0) - max(a, s0) >= 1]


def probe(path: str) -> tuple[float, bool]:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
                          "-of", "json", path], capture_output=True, text=True, timeout=60).stdout
    d = json.loads(out or "{}")
    return (float((d.get("format") or {}).get("duration") or 0),
            any(s.get("codec_type") == "video" for s in d.get("streams") or []))


def _keyframe(path: str, t: float) -> float:
    """Ближайший к t ключевой кадр: без перекодирования продолжить можно только с него."""
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "packet=pts_time,flags", "-of", "csv=p=0", "-read_intervals",
                          f"{max(0.0, t - 12):.3f}%{t + 12:.3f}", path],
                         capture_output=True, text=True, timeout=120).stdout
    keys = []
    for line in out.splitlines():
        p = line.split(",")
        if len(p) >= 2 and "K" in p[1]:
            try:
                keys.append(float(p[0]))
            except ValueError:
                pass
    return min(keys, key=lambda k: abs(k - t), default=t)


def lead(dur: float, rng: tuple | None) -> float:
    """Отрезок без перекодирования начинается чуть раньше, с ключевого кадра. На сколько секунд раньше."""
    d = dur - (rng[1] - rng[0]) if rng else 0.0
    return d if 0 < d < 15 else 0.0


def cut(path: str, ads: list, rng: tuple | None = None) -> float:
    """Вырезает рекламу из файла на месте, без перекодирования. Возвращает, сколько секунд убрано."""
    if not ads:
        return 0.0
    dur, video = probe(path)
    if not dur:
        raise RuntimeError("Не удалось определить длительность файла")
    shift = lead(dur, rng)
    keep, pos = [], 0.0
    for a, b in ads:
        a, b = a + shift, b + shift
        if a - pos >= MIN_PIECE:
            keep.append((pos, a))
        pos = _keyframe(path, b) if video and dur - b >= MIN_PIECE else b
    if dur - pos >= MIN_PIECE:
        keep.append((pos, None))
    if not keep:
        return 0.0  # весь отрезок — реклама, оставляем как есть

    base, ext = os.path.splitext(path)
    lst, tmp = base + ".ffconcat", base + ".noads" + ext
    quoted = os.path.abspath(path).replace("'", "'\\''")
    with open(lst, "w", encoding="utf-8") as f:
        f.write("ffconcat version 1.0\n")
        for a, b in keep:
            f.write(f"file '{quoted}'\n")
            if a > 0:
                f.write(f"inpoint {a + 0.001:.3f}\n")
            if b is not None:
                f.write(f"outpoint {b:.3f}\n")
    try:
        cmd = ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst,
               "-map", "0:v?", "-map", "0:a?", "-c", "copy"]
        if ext.lower() in (".mp4", ".m4a", ".mov"):
            cmd += ["-movflags", "+faststart"]
        r = subprocess.run(cmd + [tmp], capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            raise RuntimeError("ffmpeg: " + (r.stderr or "").strip()[-300:])
        new, _ = probe(tmp)
        want = sum((b if b is not None else dur) - a for a, b in keep)
        if abs(new - want) > 5 + 2 * len(keep):
            raise RuntimeError(f"неожиданная длительность после вырезания: {new:.0f} вместо {want:.0f} с")
        os.replace(tmp, path)
        return max(0.0, dur - new)
    finally:
        for p in (lst, tmp):
            if os.path.exists(p):
                os.remove(p)
