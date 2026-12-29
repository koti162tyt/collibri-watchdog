"""
Фейковая панель Collibri для офлайн-проверок модуля.

Реализует минимум шины, который нужен модулю:
  GET  /link/peers                         — список соседей (задаётся в peers)
  POST /link/events                        — принять событие
  GET  /link/events?since=&topics=&limit=  — отдать события по курсору
  ANY  /link/call/<key>/<path>             — вызвать обработчик соседа из calls
  GET/PUT/DELETE /link/state/<ns>[/<key>]  — общее состояние
  GET  /link/summary                       — сводка

Проверки работают без сети: сервер поднимается на 127.0.0.1 со случайным портом.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

TOKEN = "fake-internal-token"


class FakePanel:
    """Панель-заглушка. calls — {"ключ": {"путь": обработчик(метод, тело) -> (код, json)}}."""

    def __init__(self, peers: list[dict] | None = None, calls: dict | None = None) -> None:
        self.peers = list(peers or [])
        self.calls: dict = calls if calls is not None else {}
        self.events: list[dict] = []
        self.published: list[dict] = []
        self.state: dict[str, dict] = {}
        self.call_log: list[dict] = []
        self._lock = threading.Lock()
        self._next_id = 1
        self.server: ThreadingHTTPServer | None = None
        self.port: int = 0

    # ---------- запуск ----------

    def start(self) -> "FakePanel":
        panel = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def _send(self, status: int, payload) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self) -> dict:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                try:
                    return json.loads(self.rfile.read(length).decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    return {}

            def _authorized(self) -> bool:
                return self.headers.get("X-Panel-Token") == TOKEN

            def _handle(self, method: str) -> None:
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                query = parse_qs(parsed.query)
                if not self._authorized():
                    return self._send(401, {"error": "нет токена шины"})
                if path == "/link/peers":
                    return self._send(200, {"peers": panel.peers, "count": len(panel.peers)})
                if path == "/link/events" and method == "GET":
                    with panel._lock:
                        since = int(query.get("since", ["0"])[0])
                        topics = [t for t in (query.get("topics", [""])[0] or "").split(",") if t]
                        limit = int(query.get("limit", ["100"])[0])
                        selected = [dict(e) for e in panel.events
                                    if e["id"] > since and (not topics or e["topic"] in topics)]
                        result = selected[:limit]
                        cursor = result[-1]["id"] if result else panel._next_id - 1
                        return self._send(200, {"events": result, "cursor": cursor,
                                                "newest": panel._next_id - 1, "dropped": False})
                if path == "/link/events" and method == "POST":
                    body = self._body()
                    topic = str(body.get("topic") or "").strip()
                    if not topic:
                        return self._send(400, {"error": "нужен topic"})
                    with panel._lock:
                        event = {"id": panel._next_id, "topic": topic,
                                 "payload": body.get("payload"), "source": body.get("source")}
                        panel._next_id += 1
                        panel.events.append(event)
                        panel.published.append(event)
                    return self._send(200, {"published": event})
                if path.startswith("/link/state/"):
                    rest = path[len("/link/state/"):]
                    parts = rest.split("/", 1)
                    ns = parts[0]
                    key = parts[1] if len(parts) > 1 else None
                    with panel._lock:
                        bucket = panel.state.setdefault(ns, {})
                        if method == "GET":
                            if key is None:
                                return self._send(200, {"value": dict(bucket)})
                            if key not in bucket:
                                return self._send(404, {"error": "нет ключа"})
                            return self._send(200, {"value": bucket[key]})
                        if method == "PUT":
                            value = self._body().get("value")
                            bucket[key or "value"] = value
                            return self._send(200, {"ok": True})
                        if method == "DELETE":
                            if key is not None:
                                bucket.pop(key, None)
                            else:
                                panel.state.pop(ns, None)
                            return self._send(200, {"ok": True})
                    return self._send(405, {"error": "метод не поддержан"})
                if path == "/link/summary":
                    return self._send(200, {"events": len(panel.events), "state": list(panel.state)})
                if path.startswith("/link/call/"):
                    rest = path[len("/link/call/"):]
                    key, _, sub = rest.partition("/")
                    sub_path = "/" + sub
                    body = self._body() if method not in ("GET", "HEAD") else None
                    with panel._lock:
                        panel.call_log.append({"key": key, "path": sub_path,
                                               "method": method, "body": body,
                                               "module": self.headers.get("X-Panel-Module")})
                    routes = panel.calls.get(key)
                    if routes is None:
                        return self._send(404, {"error": f"модуль {key!r} не найден"})
                    handler = routes.get(sub_path)
                    if handler is None:
                        return self._send(404, {"error": f"нет пути {sub_path!r}"})
                    try:
                        status, payload = handler(method, body)
                    except Exception as error:  # noqa: BLE001
                        return self._send(502, {"error": f"обработчик упал: {error}"})
                    return self._send(status, payload)
                return self._send(404, {"error": "нет такого пути"})

            def do_GET(self) -> None:  # noqa: N802
                self._handle("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._handle("POST")

            def do_PUT(self) -> None:  # noqa: N802
                self._handle("PUT")

            def do_PATCH(self) -> None:  # noqa: N802
                self._handle("PATCH")

            def do_DELETE(self) -> None:  # noqa: N802
                self._handle("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def topic_count(self, topic: str) -> int:
        with self._lock:
            return sum(1 for e in self.published if e["topic"] == topic)

    def events_for(self, topic: str) -> list[dict]:
        with self._lock:
            return [e for e in self.published if e["topic"] == topic]

    def stop(self) -> None:
        if self.server is not None:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:  # noqa: BLE001
                pass
            self.server = None
