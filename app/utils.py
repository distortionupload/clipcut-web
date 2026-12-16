"""Время, размеры, имена файлов, понятные тексты ошибок."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_HMS_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s?)?$", re.IGNORECASE)


def find_url(text: str) -> str | None:
    m = URL_RE.search(text or "")
    return m.group(0).rstrip(").,;!?»") if m else None


def parse_time(s) -> float | None:
    """'83', '1:23', '1:02:03', '1:23.5', '1h2m3s', '2m30s', '90s' -> секунды."""
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).strip().lower().replace(",", ".")
    if not s:
        return None
    if ":" in s:
        parts = s.split(":")
        if len(parts) > 3:
            return None
        try:
            total = 0.0
            for p in parts:
                total = total * 60 + float(p or 0)
            return total
        except ValueError:
            return None
    try:
        return float(s)
    except ValueError:
        pass
    m = _HMS_RE.match(s)
    if m and any(m.groups()):
        h, mi, se = m.groups()
        return int(h or 0) * 3600 + int(mi or 0) * 60 + float(se or 0)
    return None


def fmt_time(sec: float | None) -> str:
    if sec is None:
        return "?"
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def url_start(url: str) -> float | None:
    """Достаёт t=/start= из ссылки (YouTube и др.)."""
    try:
        q = parse_qs(urlparse(url).query)
    except ValueError:
        return None
    for key in ("t", "start"):
        if key in q:
            return parse_time(q[key][0])
    return None


def safe_name(name: str, limit: int = 120) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name or "video").strip(" .")
    name = re.sub(r"\s+", " ", name)
    return name[:limit].rstrip(" .") or "video"


def short_error(e: BaseException) -> str:
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).strip()
    low = msg.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return ("YouTube просит подтвердить, что это не бот. Обычно помогает подождать или "
                "положить cookies.txt в папку data (см. README).")
    if "private video" in low:
        return "Видео приватное."
    if "video unavailable" in low:
        return "Видео недоступно (удалено или закрыто в вашей стране)."
    if "unsupported url" in low:
        return "На этой странице не нашлось видео, или сайт не поддерживается."
    if "requested format is not available" in low:
        return "Такого качества нет — выберите другое."
    if "http error 403" in low:
        return "Сайт отказал в доступе (403). Возможно, нужен cookies.txt."
    if "is not a valid url" in low:
        return "Это не похоже на ссылку."
    return msg.replace("ERROR: ", "")[:400] or e.__class__.__name__
