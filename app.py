"""
Точка входа collibri-watchdog.

Под панелью:  python app.py
Автономно:    python app.py --once        — один проход проверки и штатный выход
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from pathlib import Path

MODULE_ROOT = Path(__file__).resolve().parent
if str(MODULE_ROOT) not in sys.path:
    sys.path.insert(0, str(MODULE_ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

import watch  # noqa: E402

EXIT_OK = 0
EXIT_FAILED = 1


class Api:
    """Мост между наблюдением и шиной."""

    def __init__(self) -> None:
        self._link = None
        self.alerts_published = 0
        try:
            from link import Link, LinkUnavailable  # noqa: F401
            self._link = Link(timeout=10.0)
            self._LinkUnavailable = LinkUnavailable
        except Exception:  # noqa: BLE001
            self._LinkUnavailable = Exception

    @property
    def link_ready(self) -> bool:
        return self._link is not None and bool(self._link.available)

    def log(self, message: str) -> None:
        print(f"[collibri-watchdog] {message}", flush=True)

    def peers(self) -> list[dict]:
        if not self.link_ready:
            raise RuntimeError("шина недоступна: нет PANEL_URL или PANEL_INTERNAL_TOKEN")
        return self._link.peers()

    def call(self, key: str, path: str, method: str = "GET", body=None, timeout: float | None = None):
        if not self.link_ready:
            raise RuntimeError("шина недоступна: нет PANEL_URL или PANEL_INTERNAL_TOKEN")
        return self._link.call(key, path, method=method, body=body,
                               timeout=timeout or 10.0)

    def publish_alert(self, payload: dict) -> None:
        if not self.link_ready:
            raise RuntimeError("шина недоступна: нет PANEL_URL или PANEL_INTERNAL_TOKEN")
        self._link.publish("notification.send", payload)
        self.alerts_published += 1


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    once = "--once" in argv
    api = Api()
    api.log(f"старт; шина {'доступна' if api.link_ready else 'недоступна (работаю автономно)'}")

    data_dir = Path(os.getenv("WATCHDOG_DATA_DIR") or (MODULE_ROOT / "data"))
    probe = watch.PeersProbe(api.call, api.peers, log=api.log)
    notify_module = (os.getenv("WATCHDOG_NOTIFY_MODULE") or "collibri-notify").strip() or "collibri-notify"

    def publish_alert(payload: dict) -> None:
        # Алёрт идёт через collibri-notify: сначала прямой HTTP-вызов /send
        # (не зависит от опроса шины у notify), затем — событие
        # notification.send в шину. Если оба пути недоступны — ошибка.
        if not api.link_ready:
            raise RuntimeError("шина недоступна: нет PANEL_URL или PANEL_INTERNAL_TOKEN")
        last_error = None
        try:
            response = api._link.call(notify_module, "/send", method="POST",
                                      body=payload, timeout=15.0)
            if hasattr(response, "ok") and response.ok():
                return
            last_error = f"collibri-notify /send: код {getattr(response, 'status', '?')}"
        except Exception as error:  # noqa: BLE001
            last_error = f"collibri-notify /send: {type(error).__name__}: {error}"
        try:
            api._link.publish("notification.send", payload)
            return
        except Exception as error:  # noqa: BLE001
            raise RuntimeError(f"{last_error}; notification.send: {type(error).__name__}: {error}")

    try:
        watchdog = watch.Watchdog(data_dir, probe, publish_alert, log=api.log)
    except Exception as error:  # noqa: BLE001
        api.log(f"не удалось загрузить состояние наблюдения: {type(error).__name__}: {error}")
        return EXIT_FAILED

    settings = watchdog.get_settings()
    try:
        interval = float(os.getenv("WATCHDOG_INTERVAL") or settings.get("interval") or 30.0)
    except ValueError:
        interval = 30.0
    interval = min(86400.0, max(1.0, interval))

    if once:
        if not api.link_ready:
            api.log("режим --once: шина недоступна, наблюдать не за кем; штатный выход")
            return EXIT_OK
        try:
            result = watchdog.poll()
            api.log(f"режим --once: проверено {result['checked']}, переходов {result['transitions']}; штатный выход")
        except Exception as error:  # noqa: BLE001
            api.log(f"режим --once: проверка не удалась ({type(error).__name__}: {error}); штатный выход")
        return EXIT_OK

    import web  # noqa: E402
    config = web.web_config()
    server = web.serve(api, watchdog, config)
    if server is not None:
        api.log(f"HTTP на http://{config['host']}:{config['port']}")

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda signum, frame: (api.log(f"сигнал {signum} — останавливаюсь"),
                                                       stop.set()))
        except (ValueError, OSError):
            pass

    def poller() -> None:
        while not stop.is_set():
            if api.link_ready:
                try:
                    result = watchdog.poll()
                    if result["transitions"]:
                        api.log(f"переходов состояний: {result['transitions']}")
                except Exception as error:  # noqa: BLE001 — наблюдение не должно ронять модуль
                    api.log(f"проход наблюдения не удался: {type(error).__name__}: {error}")
            else:
                api.log("шина недоступна — пропускаю проход")
            stop.wait(interval)

    thread = threading.Thread(target=poller, name="watchdog-poller", daemon=True)
    thread.start()
    try:
        while not stop.is_set():
            stop.wait(0.5)
    finally:
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:  # noqa: BLE001
                pass

    api.log("остановлен штатно")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
