"""YouTube отдаёт сплошной запрос на ~4 Мбит/с, а куски по 10 МБ на полной скорости.
ffmpeg (вырезка отрезков) кусками не умеет, поэтому читает через этот локальный посредник."""
import logging
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from yt_dlp.downloader.external import FFmpegFD
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import HTTPError

log = logging.getLogger("clipcut.feed")
CHUNK = 10 * 1024 * 1024
# к посреднику ffmpeg должен идти мимо системного прокси (http_proxy)
os.environ["no_proxy"] = ",".join(filter(None, [os.getenv("no_proxy") or os.getenv("NO_PROXY"), "127.0.0.1"]))


def _wanted(f: dict) -> bool:
    return (f.get("protocol") == "https"
            and (urlsplit(f.get("url") or "").hostname or "").endswith(".googlevideo.com"))


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        try:
            fmt = self.server.formats[int(self.path[1:])]
        except (ValueError, IndexError):
            return self.send_error(404)
        m = re.match(r"bytes=(\d+)-(\d*)$", self.headers.get("Range") or "")
        pos = int(m[1]) if m else 0
        end = int(m[2]) if m and m[2] else None  # включительно
        started, fails = False, 0
        while end is None or pos <= end:
            last = pos + CHUNK - 1 if end is None else min(pos + CHUNK - 1, end)
            try:
                with self.server.ydl.urlopen(Request(fmt["url"], headers={
                        **(fmt.get("http_headers") or {}), "Range": f"bytes={pos}-{last}"})) as r:
                    if not started:
                        size = int(r.headers["Content-Range"].rsplit("/", 1)[1])
                        end = size - 1 if end is None else min(end, size - 1)
                        self.send_response(206 if m else 200)
                        self.send_header("Accept-Ranges", "bytes")
                        if m:
                            self.send_header("Content-Range", f"bytes {pos}-{end}/{size}")
                        self.send_header("Content-Length", str(end - pos + 1))
                        self.end_headers()
                        started = True
                    while data := r.read(65536):
                        try:
                            self.wfile.write(data)
                        except OSError:  # ffmpeg перемотал или закончил
                            return
                        pos += len(data)
                        fails = 0
            except Exception as e:  # noqa: BLE001
                fails += 1
                log.warning("chunk at %s failed (%s): %s", pos, fails, type(e).__name__)
                if fails >= 3:
                    if not started:
                        self.send_error(e.status if isinstance(e, HTTPError) else 502)
                    return


_orig = FFmpegFD._call_downloader


def _call_downloader(self, tmpfilename, info):
    formats = info.get("requested_formats") or [info]
    if not all(map(_wanted, formats)):
        return _orig(self, tmpfilename, info)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    srv.formats, srv.ydl = formats, self.ydl
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    local = [{**f, "url": f"http://127.0.0.1:{srv.server_port}/{i}", "http_headers": {}}
             for i, f in enumerate(formats)]
    params, self.params = self.params, {**self.params, "proxy": None}
    try:
        return _orig(self, tmpfilename, {**info, "requested_formats": local} if info.get("requested_formats")
                     else {**info, **local[0]})
    finally:
        self.params = params
        srv.shutdown()
        srv.server_close()


FFmpegFD._call_downloader = _call_downloader
