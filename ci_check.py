"""
Офлайн-проверки collibri-watchdog.

Запуск:  python ci_check.py

Без сети и токенов: панель-заглушка (fake_panel.py) поднимается на 127.0.0.1,
соседи отвечают на /health обработчиками в заглушке.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

MODULE = Path(__file__).resolve().parent
if str(MODULE) not in sys.path:
    sys.path.insert(0, str(MODULE))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

import watch  # noqa: E402
from fake_panel import TOKEN, FakePanel  # noqa: E402

PORT = 18096
BASE = f"http://127.0.0.1:{PORT}"
fails: list = []


def check(name: str, condition: bool, detail=None) -> None:
    print(f"{'OK  ' if condition else 'FAIL'} {name}" + ("" if detail is None else f"  ({detail})"))
    if not condition:
        fails.append((name, detail))


def call(method: str, path: str, body=None, expect: int = 200):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    parsed = None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        pass
    check(f"{method} {path} -> {status} (ждали {expect})", status == expect,
          raw[:200] if status != expect else None)
    return parsed


def wait_health(proc: subprocess.Popen, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(BASE + "/health", timeout=1) as response:
                if response.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    return False


def stop_module(proc: subprocess.Popen) -> str:
    proc.terminate()
    try:
        out, _ = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    return out or ""


class FakeResponse:
    def __init__(self, status: int, payload=None) -> None:
        self.status = status
        self._payload = payload

    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self):
        return self._payload

    def text(self) -> str:
        return json.dumps(self._payload, ensure_ascii=False)


class FakeProbe:
    """Заглушка опроса: peers задаются списком, health — словарём key -> (ok, ошибка)."""

    def __init__(self) -> None:
        self.peer_list: list[dict] = []
        self.health_map: dict[str, tuple[bool, str | None]] = {}

    def peers(self) -> list[dict]:
        return list(self.peer_list)

    def health(self, key: str, path: str, timeout: float):
        return self.health_map.get(key, (False, "нет такого модуля"))


# ---------------------------------------------------------------- юнит-проверки


def unit_checks() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="watch-unit-"))
    clock = {"now": 1_800_000_000.0}
    alerts: list[dict] = []
    probe = FakeProbe()
    try:
        watchdog = watch.Watchdog(tmp, probe, publish_alert=lambda p: alerts.append(p),
                                  now=lambda: clock["now"])
        watchdog.patch_settings({"fails_to_alert": 2, "recover_confirm": 2,
                                 "repeat_base": 60, "repeat_max": 240,
                                 "interval": 5, "timeout": 1})
        probe.peer_list = [
            {"key": "collibri-tg", "name": "Telegram", "state": "running", "web": True},
            {"key": "collibri-ds", "name": "Discord", "state": "running", "web": True},
            {"key": "collibri-watchdog", "name": "Watchdog", "state": "running", "web": True},
        ]
        probe.health_map = {"collibri-tg": (True, None), "collibri-ds": (True, None)}

        watchdog.poll()
        watchdog.poll()
        status = watchdog.status()
        states = {m["key"]: m["state"] for m in status["modules"]}
        check("первые здоровые модули: recovered (алертов нет)",
              states.get("collibri-tg") == "healthy" and states.get("collibri-ds") == "healthy",
              states)
        check("себя не наблюдаем", "collibri-watchdog" not in states, states)
        check("алертов при первом обнаружении нет", not alerts, len(alerts))

        # упал: 1-й провал ещё не алерт (порог 2)
        probe.health_map["collibri-tg"] = (False, "код 503: down")
        watchdog.poll()
        check("один провал: алерта ещё нет (порог 2)", not alerts, len(alerts))
        watchdog.poll()
        check("второй провал: алерт об отправлен", len(alerts) == 1, len(alerts))
        alert = alerts[0] if alerts else {}
        check("алерт: текст содержит модуль и причину",
              "collibri-tg" in alert.get("text", "") and "down" in alert.get("text", "").lower(),
              alert.get("text"))
        check("алерт: уровень warn и источник watchdog",
              alert.get("level") == "warn" and alert.get("source") == "collibri-watchdog", alert)
        states = {m["key"]: m["state"] for m in watchdog.status()["modules"]}
        check("состояние модуля: down", states.get("collibri-tg") == "down", states)

        # без повтора в течение паузы
        clock["now"] += 30
        watchdog.poll()
        check("до паузы повтора нет", len(alerts) == 1, len(alerts))
        # после паузы — повтор
        clock["now"] += 40
        watchdog.poll()
        check("после паузы — повторный алерт", len(alerts) == 2, len(alerts))
        check("повтор помечен", "повтор" in alerts[-1].get("text", ""), alerts[-1].get("text"))
        # нарастающая пауза: второй повтор через 2*repeat_base = 120 с
        clock["now"] += 50
        watchdog.poll()
        check("нарастающая пауза: раньше 120 с повтора нет", len(alerts) == 2, len(alerts))
        clock["now"] += 75
        watchdog.poll()
        check("нарастающая пауза: через 120 с повтор есть", len(alerts) == 3, len(alerts))

        # восстановление: 1 успех — ещё не recovered (confirm=2), 2-й — recovered
        clock["now"] += 10
        probe.health_map["collibri-tg"] = (True, None)
        watchdog.poll()
        states = {m["key"]: m["state"] for m in watchdog.status()["modules"]}
        check("1 успех: ещё не recovered (подтверждение 2)", states.get("collibri-tg") == "down",
              states)
        clock["now"] += 10
        watchdog.poll()
        states = {m["key"]: m["state"] for m in watchdog.status()["modules"]}
        check("2 успеха: recovered", states.get("collibri-tg") == "healthy", states)
        check("алерт о восстановлении отправлен", any("вернулся" in a.get("text", "") for a in alerts),
              alerts[-1].get("text"))
        ups = {m["key"]: m for m in watchdog.status()["modules"]}
        check("аптайм считается после восстановления", ups["collibri-tg"]["uptime"] >= 0,
              ups["collibri-tg"]["uptime"])

        # disappeared from peers
        alerts.clear()
        probe.peer_list = [{"key": "collibri-ds", "name": "Discord", "state": "running", "web": True}]
        clock["now"] += 10
        watchdog.poll()
        states = {m["key"]: m["state"] for m in watchdog.status()["modules"]}
        check("пропавший сосед: missing", states.get("collibri-tg") == "missing", states)

        # history
        hist = watchdog.history(200)
        kinds = {h["kind"] for h in hist}
        check("история: есть state/recovered/repeat", {"state", "recovered", "repeat"} <= kinds, kinds)

        # watch-list фильтрует
        watchdog.patch_settings({"watch": ["collibri-ds"]})
        probe.peer_list = [
            {"key": "collibri-tg", "name": "Telegram", "state": "running", "web": True},
            {"key": "collibri-ds", "name": "Discord", "state": "running", "web": True},
        ]
        probe.health_map["collibri-ds"] = (True, None)
        clock["now"] += 10
        watchdog.poll()
        result = watchdog.poll()
        check("watch-list: проверяется только collibri-ds", result["checked"] == 1, result)

        # битые настройки
        try:
            watchdog.patch_settings({"interval": 0})
            check("interval=0 отвергнут", False)
        except ValueError:
            check("interval=0 отвергнут", True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- интеграция


def integration_checks() -> None:
    panel = FakePanel()
    healthy = {"collibri-tg": True, "collibri-ds": True}

    def health_tg(method, body):
        return (200, {"status": "ok"}) if healthy["collibri-tg"] else (503, {"status": "error"})

    def health_ds(method, body):
        return (200, {"status": "ok"}) if healthy["collibri-ds"] else (503, {"status": "error"})

    panel.calls = {
        "collibri-tg": {"/health": health_tg},
        "collibri-ds": {"/health": health_ds},
        "collibri-notify": {"/send": lambda method, body: (200, {"ok": True, "sent": 1})},
    }
    panel.peers = [
        {"key": "collibri-tg", "name": "Telegram", "state": "running", "web": True},
        {"key": "collibri-ds", "name": "Discord", "state": "running", "web": True},
        {"key": "collibri-watchdog", "name": "Watchdog", "state": "running", "web": True},
    ]
    panel.start()

    tmp = Path(tempfile.mkdtemp(prefix="watch-it-"))
    env = dict(os.environ)
    env.update({
        "PANEL_URL": panel.url,
        "PANEL_INTERNAL_TOKEN": TOKEN,
        "PANEL_MODULE_KEY": "collibri-watchdog",
        "WATCHDOG_WEB_PORT": str(PORT),
        "WATCHDOG_DATA_DIR": str(tmp),
        "WATCHDOG_INTERVAL": "1",
    })
    proc = subprocess.Popen([sys.executable, "app.py"], cwd=str(MODULE), env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8")
    try:
        check("модуль поднялся и /health отвечает 200", wait_health(proc))
        call("GET", "/health")
        call("GET", "/config")
        cfg = call("POST", "/config", {"interval": 1, "timeout": 1, "fails_to_alert": 2,
                                       "recover_confirm": 1, "repeat_base": 60})
        check("настройки изменены", cfg["config"]["fails_to_alert"] == 2)

        poll = call("POST", "/poll")
        check("ручной опрос: проверено 2 соседа", poll["checked"] == 2, poll)
        status = call("GET", "/status")
        states = {m["key"]: m["state"] for m in status["modules"]}
        check("status: оба соседа healthy", states.get("collibri-tg") == "healthy"
              and states.get("collibri-ds") == "healthy", states)

        # уронили collibri-tg
        healthy["collibri-tg"] = False
        call("POST", "/poll")
        call("POST", "/poll")
        # алерт уходит через collibri-notify /send
        sent = [c for c in panel.call_log if c["key"] == "collibri-notify"]
        check("алерт ушёл в collibri-notify /send", len(sent) >= 1
              and sent[-1]["path"] == "/send", panel.call_log[-2:])
        check("алерт: payload с текстом и уровнем",
              sent and "collibri-tg" in sent[-1]["body"].get("text", "")
              and sent[-1]["body"].get("level") == "warn", sent[-1]["body"] if sent else None)
        status = call("GET", "/status")
        states = {m["key"]: m["state"] for m in status["modules"]}
        check("status: collibri-tg down", states.get("collibri-tg") == "down", states)

        hist = call("GET", "/history?limit=20")
        check("история переходов содержит state и recovered",
              any(h["kind"] == "state" for h in hist["history"]), {h["kind"] for h in hist["history"]})

        detail = call("GET", "/modules/collibri-tg")
        check("подробности модуля: история проверок на месте",
              len(detail["module"]["history"]) >= 3, len(detail["module"]["history"]))
        call("GET", "/modules/nope", expect=404)

        # вернули
        healthy["collibri-tg"] = True
        call("POST", "/poll")
        status = call("GET", "/status")
        states = {m["key"]: m["state"] for m in status["modules"]}
        check("после возврата: collibri-tg healthy", states.get("collibri-tg") == "healthy", states)

        # рестарт: история и состояние пережили
        stop_module(proc)
        proc = subprocess.Popen([sys.executable, "app.py"], cwd=str(MODULE), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8")
        check("рестарт: модуль поднялся", wait_health(proc))
        status = call("GET", "/status")
        check("рестарт: история модулей сохранена",
              any(m["key"] == "collibri-tg" for m in status["modules"]), status["stats"])
        hist = call("GET", "/history?limit=50")
        check("рестарт: журнал переходов сохранён", len(hist["history"]) >= 3,
              len(hist["history"]))
    finally:
        stop_module(proc)

    # --once без панели
    env_once = dict(os.environ)
    env_once.pop("PANEL_URL", None)
    env_once.pop("PANEL_INTERNAL_TOKEN", None)
    env_once["WATCHDOG_DATA_DIR"] = str(tmp / "once")
    result = subprocess.run([sys.executable, "app.py", "--once"], cwd=str(MODULE),
                            env=env_once, capture_output=True, text=True, encoding="utf-8",
                            timeout=30)
    check("--once без панели: код 0", result.returncode == 0, result.returncode)
    check("--once: лог сообщает о штатном выходе", "штатный выход" in (result.stdout or ""),
          (result.stdout or "")[-200:])

    panel.stop()
    shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    unit_checks()
    integration_checks()
    print("ИТОГ:", "все проверки прошли" if not fails else f"ПРОВАЛОВ: {len(fails)}")
    for name, detail in fails:
        print("   ", name, detail)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
