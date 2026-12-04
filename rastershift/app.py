"""Desktop UI: a local web page served from 127.0.0.1.

Opens in a pywebview window if pywebview is installed, otherwise in the
default browser. File and folder pickers are native Windows dialogs (tkinter).
"""

import json
import math
import os
import sys
import threading
import time
import webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

from . import __version__, APP_NAME
from .engine import ShiftRequest, plan_shift, run_batch, DEFAULT_SUFFIX
from .inspect import inspect_raster, SUPPORTED_EXT
from .units import UNITS, DEFAULT_UNIT

WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
MIME = {".html": "text/html; charset=utf-8", ".css": "text/css", ".js": "application/javascript",
        ".svg": "image/svg+xml", ".ico": "image/x-icon", ".woff": "font/woff", ".woff2": "font/woff2", ".png": "image/png"}

_dialog_lock = threading.Lock()
_job = {"running": False, "file_index": 0, "file_count": 0, "fraction": 0.0,
        "message": "", "results": None, "log": None, "error": None}
_last_ping = [time.time()]


def _clean(o):
    """Make values JSON-safe (NaN/inf -> strings, tuples -> lists)."""
    if isinstance(o, float):
        if math.isnan(o):
            return "NaN"
        if math.isinf(o):
            return "Inf" if o > 0 else "-Inf"
        return o
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


def _dialog(kind, initial=None):
    with _dialog_lock:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            if kind == "files":
                types = [("Rasters", " ".join("*" + e for e in SUPPORTED_EXT)), ("All files", "*.*")]
                res = filedialog.askopenfilenames(parent=root, title="Add rasters",
                                                  filetypes=types, initialdir=initial)
                return [os.path.normpath(p) for p in res]
            res = filedialog.askdirectory(parent=root, title="Choose folder", initialdir=initial)
            return os.path.normpath(res) if res else None
        finally:
            root.destroy()


def _folder_rasters(folder):
    return [os.path.join(folder, f) for f in sorted(os.listdir(folder))
            if f.lower().endswith(SUPPORTED_EXT) and "_shifted" not in f.lower()]


def _req(body):
    def num(k):
        v = body.get(k, 0)
        return float(v) if v not in (None, "") else 0.0
    return ShiftRequest(num("dx"), num("dy"), body.get("unit") or DEFAULT_UNIT, num("dz"))


def _run_job(body):
    req = _req(body)

    def prog(i, n, f, msg):
        _job.update(file_index=i, file_count=n, fraction=f, message=msg)

    try:
        results, log = run_batch(body["paths"], req, body.get("out_dir") or None,
                                 body.get("suffix") or DEFAULT_SUFFIX, bool(body.get("overwrite")), prog)
        _job.update(results=results, log=log)
    except Exception as e:
        _job.update(error=str(e))
    finally:
        _job["running"] = False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, payload, ctype="application/json"):
        data = payload if isinstance(payload, bytes) else json.dumps(_clean(payload)).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        _last_ping[0] = time.time()
        path = self.path.split("?")[0]
        if path == "/api/meta":
            return self._send(200, {"version": __version__, "name": APP_NAME,
                                    "units": [{"id": k, "label": v[0]} for k, v in UNITS.items()],
                                    "default_unit": DEFAULT_UNIT, "suffix": DEFAULT_SUFFIX})
        if path == "/api/status":
            return self._send(200, _job)
        if path == "/api/ping":
            return self._send(200, {"ok": True})
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        full = os.path.normpath(os.path.join(WEB, rel))
        if not full.startswith(WEB) or not os.path.isfile(full):
            return self._send(404, {"error": "not found"})
        with open(full, "rb") as f:
            self._send(200, f.read(), MIME.get(os.path.splitext(full)[1], "application/octet-stream"))

    def do_POST(self):
        _last_ping[0] = time.time()
        if self.headers.get("Origin") not in (None, f"http://{self.headers.get('Host')}"):
            return self._send(403, {"error": "forbidden"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad json"})
        try:
            return self._send(200, self._route(self.path, body))
        except Exception as e:
            return self._send(200, {"error": str(e)})

    def _route(self, path, body):
        if path == "/api/browse_files":
            return {"paths": _dialog("files", body.get("initial"))}
        if path == "/api/browse_folder":
            folder = _dialog("folder", body.get("initial"))
            if folder and body.get("scan"):
                return {"folder": folder, "paths": _folder_rasters(folder)}
            return {"folder": folder}
        if path == "/api/inspect":
            out = []
            for p in body.get("paths", []):
                try:
                    out.append({"ok": True, "info": inspect_raster(p)})
                except Exception as e:
                    out.append({"ok": False, "path": p, "error": str(e)})
            return {"items": out}
        if path == "/api/plan":
            req = _req(body)
            req.validate()
            plans = []
            for p in body.get("paths", []):
                try:
                    plans.append(plan_shift(p, req, body.get("out_dir") or None,
                                            body.get("suffix") or DEFAULT_SUFFIX, bool(body.get("overwrite"))))
                except Exception as e:
                    plans.append({"ok": False, "input": {"path": p, "name": os.path.basename(p)},
                                  "errors": [str(e)], "warnings": []})
            return {"plans": plans}
        if path == "/api/run":
            if _job["running"]:
                return {"error": "A job is already running."}
            _req(body).validate()
            _job.update(running=True, file_index=0, file_count=len(body["paths"]), fraction=0.0,
                        message="Starting", results=None, log=None, error=None)
            threading.Thread(target=_run_job, args=(body,), daemon=True).start()
            return {"started": True}
        if path == "/api/open_folder":
            target = body.get("path")
            if target and os.path.isfile(target):
                target = os.path.dirname(target)
            if target and os.path.isdir(target) and sys.platform == "win32":
                os.startfile(target)  # noqa: S606 - user's own output folder
            return {"ok": True}
        raise ValueError("unknown endpoint")


def _serve():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/"


def main():
    srv, url = _serve()
    try:
        import webview
    except ImportError:
        webview = None
    if webview is not None:
        webview.create_window(APP_NAME, url, width=1240, height=820, min_size=(980, 640))
        webview.start()
        srv.shutdown()
        return
    webbrowser.open(url)
    # Browser mode: stop when the page has been closed for a while and nothing runs.
    while True:
        time.sleep(5)
        if not _job["running"] and time.time() - _last_ping[0] > 45:
            break
    srv.shutdown()


if __name__ == "__main__":
    main()
