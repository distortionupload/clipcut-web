"""YouTube Music: вместо клипа — сам трек с обложкой (на сайте это переключатель «Песня / Видео»).

Пару к клипу YouTube без входа не отдаёт, поэтому трек ищется среди песен и берётся, только если
совпали название, исполнитель и примерно длина. Любая ошибка — остаёмся на исходной ссылке."""
from __future__ import annotations

import json
import logging
import re
import unicodedata
import urllib.request
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("ytcut.music")
API = "https://music.youtube.com/youtubei/v1/"
SONGS = "EgWKAQIIAWoMEA4QChADEAQQCRAF"  # фильтр поиска «Песни»
# другая запись той же песни: если пометка есть только у одного из двух, это не пара
VERSION = {"live", "remix", "cover", "acoustic", "instrumental", "karaoke", "unplugged", "demo", "nightcore", "slowed", "sped",
           "концерт", "концерте", "ремикс", "кавер", "акустика", "акустический", "караоке", "минус", "инструментал"}


def video_id(url: str) -> str | None:
    u = urlparse(url or "")
    v = parse_qs(u.query).get("v", [""])[0]
    return v if (u.hostname or "").lower() == "music.youtube.com" and re.fullmatch(r"[\w-]{11}", v) else None


def words(s: str) -> list[str]:
    s = unicodedata.normalize("NFKD", (s or "").lower().replace("ё", "е").replace("й", "и"))
    return re.findall(r"\w+", "".join(c for c in s if not unicodedata.combining(c)).replace("'", "").replace("’", ""))


def inside(part: list[str], whole: list[str]) -> bool:
    return bool(part) and any(whole[i:i + len(part)] == part for i in range(len(whole) - len(part) + 1))


def secs(s: str | None) -> int:
    return sum(int(x) * 60 ** i for i, x in enumerate(reversed(s.split(":")))) if s and re.fullmatch(r"[\d:]*\d", s) else 0


def _text(x: dict | None) -> str:
    return "".join(r.get("text", "") for r in (x or {}).get("runs", []))


def _find(x, key: str):
    if isinstance(x, dict):
        if key in x:
            yield x[key]
            return
        x = list(x.values())
    for v in x if isinstance(x, list) else ():
        yield from _find(v, key)


def matches(clip: dict, song: dict) -> bool:
    ct, st = words(clip["title"]), words(song["title"])
    if not any(inside(words(a), words(clip["title"] + " " + clip["by"])) for a in song["artists"]):
        return False
    if VERSION & set(ct) != VERSION & set(st):
        return False
    gap = abs(clip["len"] - song["len"])
    return bool(clip["len"] and song["len"]) and (ct == st and gap <= 90 or inside(st, ct) and gap <= 20)


def _post(path: str, body: dict, proxy: str | None) -> dict:
    body |= {"context": {"client": {"clientName": "WEB_REMIX", "clientVersion": "1.20261214.01.00", "hl": "ru"}}}
    req = urllib.request.Request(API + path + "?prettyPrint=false", json.dumps(body).encode(), {
        "Content-Type": "application/json", "Origin": "https://music.youtube.com", "User-Agent": "Mozilla/5.0"})
    opener = urllib.request.build_opener(*([urllib.request.ProxyHandler({"https": proxy})] if proxy else []))
    return json.load(opener.open(req, timeout=8))


def parse_clip(r: dict) -> dict | None:
    p = next(_find(r, "playlistPanelVideoRenderer"), None)
    if not p:
        return None
    return {"title": _text(p.get("title")), "by": _text(p.get("longBylineText")).split("•")[0], "len": secs(_text(p.get("lengthText"))),
            "track": next(_find(p, "musicVideoType"), "") == "MUSIC_VIDEO_TYPE_ATV"}


def parse_songs(r: dict) -> list[dict]:
    out = []
    for i in _find(r, "musicResponsiveListItemRenderer"):
        cols = [_text(next(_find(c, "text"), None)) for c in i.get("flexColumns", [])]
        vid = (i.get("playlistItemData") or {}).get("videoId")
        if vid and len(cols) > 1:
            by = [x.strip() for x in cols[1].split("•")]
            out.append({"id": vid, "title": cols[0], "artists": re.split(r",\s*|\s+и\s+|\s*&\s*", by[0]) + [by[0]], "len": secs(by[-1]),
                        "album": by[1] if len(by) > 2 else ""})
    return out


def find_track(url: str, proxies: list) -> tuple[str, bool, dict | None]:
    """(ссылка, это трек, найденная песня). Ссылка меняется, только если вместо клипа нашёлся трек.
    У песни same_sound — длина почти как у клипа, звук можно взять и из него."""
    vid = video_id(url)
    if not vid:
        return url, False, None
    clip = None
    for proxy in proxies:  # каталог зависит от страны: чего нет через один выход, может быть через другой
        try:
            clip = clip or parse_clip(_post("next", {"videoId": vid}, proxy))
            if not clip or clip["track"]:
                return url, bool(clip), None
            songs = parse_songs(_post("search", {"query": f"{clip['by']} {clip['title']}"[:200], "params": SONGS}, proxy))
            hit = next((s for s in songs[:8] if matches(clip, s)), None)
            log.info("clip %s via %s -> track %s", vid, proxy, hit and hit["id"])
            if hit:
                return (f"https://music.youtube.com/watch?v={hit['id']}", True,
                        hit | {"artist": hit["artists"][-1], "same_sound": abs(hit["len"] - clip["len"]) <= 5})
        except Exception as e:  # noqa: BLE001
            log.info("track for %s via %s: %s", vid, proxy, str(e)[:80])
    return url, False, None


if __name__ == "__main__":  # проверка правил без сети
    def c(t, by, n): return {"title": t, "by": by, "len": secs(n)}
    def s(t, by, n): return {"title": t, "artists": [by], "len": secs(n)}
    long = c('Petlia Pristrastiya "Cvetok" / Петля Пристрастия "Цветок" (Official video)', "Петля Пристрастия", "5:27")
    assert matches(long, s("Цветок", "Петля Пристрастия", "5:26")) and not matches(long, s("Сатурн", "Петля Пристрастия", "5:26"))
    assert not matches(long, s("Цветок", "Петля Пристрастия", "3:10")) and not matches(long, s("Цветок", "Другая группа", "5:26"))
    assert matches(c("Shape of You", "Ed Sheeran", "4:24"), s("Shape of You", "Ed Sheeran", "3:54"))
    assert not matches(c("Shape of You (Live)", "Ed Sheeran", "3:54"), s("Shape of You", "Ed Sheeran", "3:54"))
    assert not matches(c("Shape of You", "Ed Sheeran", "3:54"), s("Shape of You (Remix)", "Ed Sheeran", "3:54"))
    assert video_id("https://music.youtube.com/watch?v=oXVQgHww8Q4&si=1") == "oXVQgHww8Q4" and not video_id("https://www.youtube.com/watch?v=oXVQgHww8Q4")
    global_post, asked = _post, []
    def _post(path, body, proxy):
        asked.append((path, proxy))
        row = lambda *c: [{"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": x}]}}} for x in c]
        if path == "next":
            return {"playlistPanelVideoRenderer": {"title": {"runs": [{"text": "Lights Out"}]}, "longBylineText": {"runs": [{"text": "Roller Derby • 1"}]},
                                                   "lengthText": {"runs": [{"text": "2:51"}]}}}
        return {"musicResponsiveListItemRenderer": {"playlistItemData": {"videoId": "uTvJNZH6XNM"}, "flexColumns": row("Lights Out", "Roller Derby • Album • 2:52")}} if proxy is None else {}
    got = find_track("https://music.youtube.com/watch?v=RZeyYk_sdrY", ["ru", None])
    assert got[:2] == ("https://music.youtube.com/watch?v=uTvJNZH6XNM", True) and got[2]["album"] == "Album" and got[2]["same_sound"]
    assert asked == [("next", "ru"), ("search", "ru"), ("search", None)]
    _post = global_post
    assert secs("1:02:03") == 3723 and secs("") == 0 and secs(None) == 0 and not inside([], ["a"])
    print("ok")
