"""
HTTP-API collibri-watchdog (только стандартная библиотека).

Маршруты (панель проксирует /m/collibri-watchdog/...):
  GET    /health                    — жив ли модуль
  GET    /status                    — состояние всех наблюдаемых модулей + статистика
  GET    /modules/<key>             — подробности по одному модулю
  GET    /history?limit=100         — журнал переходов состояний
  GET    /config                    — настройки наблюдения
  POST   /config                    — изменить настройки (интервал, порог, маршрут алертов)
  POST   /poll                      — выполнить проверку прямо сейчас

Слушает только 127.0.0.1 на PANEL_MODULE_PORT (или WATCHDOG_WEB_PORT автономно).
"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

MAX_BODY = 256 * 1024


def web_config(env=None) -> dict:
    env = os.environ if env is None else env
    host = (env.get("PANEL_MODULE_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    port_text = (env.get("PANEL_MODULE_PORT") or "").strip() or (env.get("WATCHDOG_WEB_PORT") or "8096").strip() or "8096"
    try:
        port = int(port_text)
    except ValueError:
        port = 8096
    return {"host": host, "port": port}


def serve(api, watchdog, config: dict) -> ThreadingHTTPServer | None:
    """Поднимает HTTP-сервер. Возвращает сервер или None, если порт занят."""

    def log(message: str) -> None:
        api.log(message)

    class Handler(BaseHTTPRequestHandler):
        server_version = "collibri-watchdog/1.0"

        def log_message(self, *args) -> None:
            pass

        def _json(self, status: int, payload) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > MAX_BODY:
                raise ValueError("тело запроса больше 256 КБ")
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise ValueError("тело запроса — не JSON")
            if not isinstance(body, dict):
                raise ValueError("тело запроса должно быть JSON-объектом")
            return body

        def _route(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)

            if method == "GET" and path == "/health":
                return self._json(200, {"status": "ok", "module": "collibri-watchdog"})
            if method == "GET" and path == "/status":
                return self._json(200, watchdog.status())
            if method == "GET" and path == "/config":
                return self._json(200, {"config": watchdog.get_settings()})
            if method == "POST" and path == "/config":
                return self._json(200, {"config": watchdog.patch_settings(self._read_body())})
            if method == "POST" and path == "/poll":
                try:
                    result = watchdog.poll()
                except Exception as error:  # noqa: BLE001
                    return self._json(502, {"error": f"проверка не выполнена: {type(error).__name__}"})
                return self._json(200, result)
            if method == "GET" and path == "/history":
                try:
                    limit = int(query.get("limit", ["100"])[0])
                except ValueError:
                    limit = 100
                return self._json(200, {"history": watchdog.history(limit)})
            if path.startswith("/modules/"):
                key = path[len("/modules/"):].strip("/")
                if method == "GET" and key and "/" not in key:
                    detail = watchdog.module_detail(key)
                    if detail is None:
                        return self._json(404, {"error": f"модуль {key!r} не наблюдался"})
                    return self._json(200, {"module": detail})
            return self._json(404, {"error": "нет такого пути"})

        def _handle(self, method: str) -> None:
            try:
                self._route(method)
            except ValueError as error:
                self._json(400, {"error": str(error)})
            except Exception as error:  # noqa: BLE001
                log(f"ошибка обработки {method} {self.path}: {type(error).__name__}: {error}")
                self._json(500, {"error": f"внутренняя ошибка: {type(error).__name__}"})

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

    try:
        httpd = ThreadingHTTPServer((config["host"], config["port"]), Handler)
    except OSError as error:
        log(f"не удалось занять порт {config['port']}: {error}")
        return None
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="watchdog-web", daemon=True).start()
    return httpd
