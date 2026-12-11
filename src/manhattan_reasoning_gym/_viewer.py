"""The local live viewer behind ``App.show()`` and ``mrg run --view``.

A small web server on 127.0.0.1 and a page in your browser. The page paints
the frames that ``App.frames()`` reads over the App's own board connection
(the one your script's ``read``/``write`` calls use: a second connection
would be refused as "board busy"), and sends the keys you press on it to the
design's virtual keyboard register.

Only this machine can reach the server, and every request must carry the
random token in the page's URL and name the server's own address as its
Host, so other web pages open in your browser can't read the frames or type
on your design.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from . import _vga

if TYPE_CHECKING:
    from ._app import App

#: How long the page's request for the next frame waits before trying again.
_LONG_POLL_SECONDS = 5.0


class Viewer:
    """A live view of a design's framebuffer, open in your browser.

    Made by ``App.show()``; see there. ``url`` is the page's address.
    ``close()`` stops it (so does leaving a ``with viewer:`` block, or
    releasing the App's session); ``wait()`` blocks until it stops or you
    press Ctrl-C. ``latest()`` is the newest frame, ``fps`` the recent frame
    rate, and ``error`` why it stopped, if it failed.
    """

    def __init__(
        self,
        app: App,
        layout: _vga.VgaLayout | None = None,
        *,
        mode: str = "dirty",
        depth: int | None = None,
        port: int = 0,
        open_browser: bool | None = None,
        scale: int = 4,
        title: str | None = None,
    ) -> None:
        self._app = app
        app._ensure_programmed()
        self.layout = layout or _vga.VgaLayout.detect(app)
        self.mode = mode
        self.depth = depth
        self.scale = scale
        self.title = title or app.name
        self.error: str | None = None
        self.frames_received = 0
        self.keys_sent = 0
        self._token = secrets.token_urlsafe(16)
        self._frame: _vga.Frame | None = None
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._times: list[float] = []

        self._server = _Server(("127.0.0.1", port), _Handler)
        self._server.viewer = self
        host, bound = self._server.server_address[:2]
        self._host = f"{host}:{bound}"
        self.url = f"http://{self._host}/?t={self._token}"
        self._serve_thread = threading.Thread(
            target=self._server.serve_forever, name="mrg-viewer-http", daemon=True
        )
        self._pump_thread = threading.Thread(
            target=self._pump, name="mrg-viewer-frames", daemon=True
        )
        self._serve_thread.start()
        self._pump_thread.start()
        app._viewers.append(self)
        if open_browser is None:
            open_browser = os.environ.get("MRG_NO_BROWSER", "") in ("", "0")
        if open_browser:
            try:
                webbrowser.open(self.url)
            except Exception:  # no browser here: the URL is printed anyway
                pass

    # -- public ---------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._pump_thread.is_alive() and not self._stop.is_set()

    @property
    def fps(self) -> float:
        """Frames per second over the last couple of seconds."""
        with self._cond:
            times = list(self._times)
        if len(times) < 2:
            return 0.0
        return (len(times) - 1) / max(times[-1] - times[0], 1e-9)

    def latest(self) -> _vga.Frame | None:
        """The newest frame read, or None before the first."""
        with self._cond:
            return self._frame

    def wait_for_frame(self, after: int = -1, timeout: float | None = None):
        """Block until a frame newer than ``after`` (a ``seq``) arrives;
        returns it, or None on timeout or when the viewer stopped."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while True:
                if self._frame is not None and self._frame.seq > after:
                    return self._frame
                if not self.running:
                    return None
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    return None
                self._cond.wait(left if left is not None else 1.0)

    def send_key(self, key: str | int, down: bool = True) -> None:
        """Press (or release) a key on the design's virtual keyboard."""
        if self.layout.key_reg is None:
            raise RuntimeError("this framebuffer has no key register")
        value = _vga.key_code(key) | (0x100 if down else 0)
        self._app.write(self.layout.key_reg, value)
        self.keys_sent += 1

    def release_keys(self) -> None:
        """Release every key on the design's virtual keyboard."""
        if self.layout.key_reg is not None:
            self._app.write(self.layout.key_reg, _vga.KEY_RELEASE_ALL)

    def wait(self) -> None:
        """Block until the viewer stops (it fails, or ``close()``), or until
        Ctrl-C, which closes it."""
        try:
            while self.running:
                self._pump_thread.join(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            self.close()

    def close(self) -> None:
        """Stop reading frames and shut the page's server down."""
        if self._stop.is_set():
            return
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        if threading.current_thread() is not self._pump_thread:
            self._pump_thread.join(10)
        self._server.shutdown()
        self._server.server_close()
        if self in self._app._viewers:
            self._app._viewers.remove(self)

    def __enter__(self) -> Viewer:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # -- internals -------------------------------------------------------------

    def _pump(self) -> None:
        frames = self._app.frames(self.layout, mode=self.mode, depth=self.depth)
        try:
            for frame in frames:
                now = time.monotonic()
                with self._cond:
                    self.frames_received += 1
                    self._times = [t for t in self._times if now - t < 2.0] + [now]
                    if frame.changed or self._frame is None:
                        self._frame = frame
                    else:  # nothing changed: same picture, newer stamp
                        self._frame = _vga.Frame(
                            frame.seq, frame.width, frame.height,
                            self._frame.pixels, (),
                        )
                    self._cond.notify_all()
                if self._stop.is_set():
                    break
        except Exception as exc:  # shown on the page and in .error
            if not self._stop.is_set():
                self.error = str(exc) or type(exc).__name__
        finally:
            frames.close()
            with self._cond:
                self._cond.notify_all()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    viewer: Viewer

    def handle_error(self, request, client_address) -> None:
        # A page closed mid-response is routine; anything else is printed.
        import sys

        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, *_args) -> None:  # quiet
        pass

    def _send(self, status: int, body: bytes = b"", ctype: str = "text/plain",
              headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _authorized(self, query: dict) -> bool:
        v = self.server.viewer
        token = (query.get("t") or [""])[0]
        return self.headers.get("Host") == v._host and secrets.compare_digest(
            token, v._token
        )

    def do_GET(self) -> None:  # noqa: N802 (http.server's naming)
        v = self.server.viewer
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if not self._authorized(query):
            self._send(HTTPStatus.FORBIDDEN, b"forbidden\n")
            return
        if url.path == "/":
            self._send(HTTPStatus.OK, _page(v).encode(), "text/html; charset=utf-8")
        elif url.path == "/frame":
            try:
                after = int((query.get("after") or ["-1"])[0])
            except ValueError:
                after = -1
            frame = v.wait_for_frame(after, _LONG_POLL_SECONDS)
            if frame is None:
                if v.running:
                    self._send(HTTPStatus.NO_CONTENT)
                else:
                    self._send(HTTPStatus.GONE, json.dumps(
                        {"error": v.error or "the viewer stopped"}).encode(),
                        "application/json")
                return
            self._send(HTTPStatus.OK, frame.pixels, "application/octet-stream", {
                "X-Seq": str(frame.seq), "X-Width": str(frame.width),
                "X-Height": str(frame.height), "X-Fps": f"{v.fps:.1f}",
                "X-Changed": str(len(frame.changed)),
            })
        elif url.path == "/status":
            self._send(HTTPStatus.OK, json.dumps({
                "running": v.running, "error": v.error, "fps": round(v.fps, 2),
                "frames": v.frames_received, "keys": v.keys_sent, "mode": v.mode,
            }).encode(), "application/json")
        else:
            self._send(HTTPStatus.NOT_FOUND, b"not found\n")

    def do_POST(self) -> None:  # noqa: N802
        v = self.server.viewer
        url = urlsplit(self.path)
        if url.path != "/key" or not self._authorized(parse_qs(url.query)):
            self._send(HTTPStatus.FORBIDDEN, b"forbidden\n")
            return
        try:
            length = min(int(self.headers.get("Content-Length", "0")), 1024)
            event = json.loads(self.rfile.read(length) or b"{}")
            if event.get("release_all"):
                v.release_keys()
            else:
                v.send_key(int(event["code"]), bool(event.get("down", True)))
        except (ValueError, KeyError, TypeError) as exc:
            self._send(HTTPStatus.BAD_REQUEST, str(exc).encode())
            return
        except Exception as exc:  # the board call failed
            self._send(HTTPStatus.BAD_GATEWAY, str(exc).encode())
            return
        self._send(HTTPStatus.NO_CONTENT)


def _page(v: Viewer) -> str:
    keys = json.dumps(_vga.KEY_CODES)
    w, h, scale = v.layout.width, v.layout.height, v.scale
    title = (v.title.replace("&", "&amp;").replace("<", "&lt;")
             .replace(">", "&gt;").replace('"', "&quot;"))
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} - live view</title>
<style>
  body {{ margin: 0; background: #111; color: #ccc;
         font: 14px/1.4 system-ui, sans-serif; display: flex;
         flex-direction: column; align-items: center; padding: 16px; }}
  h1 {{ font-size: 15px; font-weight: 600; margin: 0 0 10px; color: #eee; }}
  canvas {{ width: {w * scale}px; max-width: 96vw; image-rendering: pixelated;
           background: #000; outline: 1px solid #333; }}
  canvas:focus {{ outline: 2px solid #4a8; }}
  #status {{ margin-top: 8px; font-variant-numeric: tabular-nums; }}
  #err {{ color: #f77; margin-top: 6px; }}
  .hint {{ color: #888; font-size: 12px; margin-top: 4px; }}
</style></head>
<body>
<h1>{title}</h1>
<canvas id="fb" width="{w}" height="{h}" tabindex="0"></canvas>
<div id="status">connecting...</div>
<div id="err"></div>
<div class="hint">Click the picture, then type: keys go to the design's virtual
keyboard.</div>
<script>
const T = {json.dumps(v._token)};
const KEYS = {keys};
const cv = document.getElementById("fb"), ctx = cv.getContext("2d");
const st = document.getElementById("status"), er = document.getElementById("err");
const lut = new Uint32Array(256);
for (let c = 0; c < 256; c++) {{
  const r = Math.round(((c >> 5) & 7) * 255 / 7);
  const g = Math.round(((c >> 2) & 7) * 255 / 7);
  const b = Math.round((c & 3) * 255 / 3);
  lut[c] = (255 << 24) | (b << 16) | (g << 8) | r;
}}
let img = null, keys = 0, frames = 0;
async function loop() {{
  let seq = -1;
  for (;;) {{
    let r;
    try {{ r = await fetch(`/frame?after=${{seq}}&t=${{T}}`, {{cache: "no-store"}}); }}
    catch (e) {{ er.textContent = "viewer server stopped"; return; }}
    if (r.status === 204) continue;
    if (r.status !== 200) {{
      let msg = "stopped";
      try {{ msg = (await r.json()).error; }} catch (e) {{}}
      er.textContent = msg; return;
    }}
    seq = +r.headers.get("X-Seq");
    const w = +r.headers.get("X-Width"), h = +r.headers.get("X-Height");
    const px = new Uint8Array(await r.arrayBuffer());
    if (!img || img.width !== w || img.height !== h) {{
      cv.width = w; cv.height = h; img = ctx.createImageData(w, h);
    }}
    const out = new Uint32Array(img.data.buffer);
    for (let i = 0; i < px.length; i++) out[i] = lut[px[i]];
    ctx.putImageData(img, 0, 0);
    frames++;
    const fps = r.headers.get("X-Fps");
    st.textContent =
      `${{w}}x${{h}} | frame ${{seq}} | ${{fps}} fps | keys sent ${{keys}}`;
  }}
}}
function code(e) {{
  if (e.key in KEYS) return KEYS[e.key];
  if (e.key.length === 1) {{
    const c = e.key.toLowerCase().charCodeAt(0);
    if (c >= 0x20 && c < 0x7f) return c;
  }}
  return null;
}}
function send(body) {{
  keys++;
  fetch(`/key?t=${{T}}`, {{method: "POST", body: JSON.stringify(body)}})
    .catch(() => {{}});
}}
const held = new Set();
for (const [type, down] of [["keydown", true], ["keyup", false]]) {{
  window.addEventListener(type, (e) => {{
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const c = code(e);
    if (c === null) return;
    e.preventDefault();
    if (down && held.has(c)) return;  // auto-repeat
    down ? held.add(c) : held.delete(c);
    send({{code: c, down}});
  }});
}}
window.addEventListener("blur", () => {{
  if (held.size) {{ held.clear(); send({{release_all: true}}); }}
}});
cv.focus();
loop();
</script>
</body></html>
"""
