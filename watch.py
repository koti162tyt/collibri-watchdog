"""
Ядро collibri-watchdog: опрос соседей через link.peers() и /health,
история переходов состояния, аптайм, алерты с нарастающей паузой.

Только стандартная библиотека. Сеть не нужна: в тестах шина — заглушка.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

DEFAULT_INTERVAL = 30.0
DEFAULT_TIMEOUT = 5.0
DEFAULT_REPEAT_BASE = 300.0
DEFAULT_REPEAT_MAX = 3600.0
DEFAULT_FAILS_TO_ALERT = 2
DEFAULT_RECOVER_CONFIRM = 2
HISTORY_LIMIT = 1000
KNOWN_STATES = ("running", "starting", "restarting", "failed", "stopped", "waiting")
DEFAULT_SETTINGS = {
    "interval": DEFAULT_INTERVAL,
    "timeout": DEFAULT_TIMEOUT,
    "repeat_base": DEFAULT_REPEAT_BASE,
    "repeat_max": DEFAULT_REPEAT_MAX,
    "fails_to_alert": DEFAULT_FAILS_TO_ALERT,
    "recover_confirm": DEFAULT_RECOVER_CONFIRM,
    "notify_route": "",
    "notify_level": "warn",
    "watch": [],          # пусто — следить за всеми соседями, кроме себя
    "self_key": "collibri-watchdog",
    "health_path": "/health",
}


def _now_text(ts: float) -> str:
    try:
        from datetime import datetime, timezone, timedelta
        tz = timezone(timedelta(hours=3))
        return datetime.fromtimestamp(ts, tz).isoformat(timespec="seconds")
    except Exception:  # noqa: BLE001
        return str(ts)


def _error_text(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"[:200]


def _check_number(value, field: str, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field}: нужно число") from None
    if not (low <= number <= high):
        raise ValueError(f"{field}: значение вне диапазона {low}–{high}")
    return number


def normalize_settings(patch: dict, current: dict | None = None) -> dict:
    merged = json.loads(json.dumps(current or DEFAULT_SETTINGS))
    if not isinstance(patch, dict):
        raise ValueError("settings должен быть JSON-объектом")
    if "interval" in patch:
        merged["interval"] = _check_number(patch["interval"], "interval", 1.0, 86400.0)
    if "timeout" in patch:
        merged["timeout"] = _check_number(patch["timeout"], "timeout", 0.2, 120.0)
    if "repeat_base" in patch:
        merged["repeat_base"] = _check_number(patch["repeat_base"], "repeat_base", 1.0, 86400.0)
    if "repeat_max" in patch:
        merged["repeat_max"] = _check_number(patch["repeat_max"], "repeat_max", 1.0, 604800.0)
    for field in ("fails_to_alert", "recover_confirm"):
        if field in patch:
            try:
                number = int(patch[field])
            except (TypeError, ValueError):
                raise ValueError(f"{field}: целое число") from None
            if not (1 <= number <= 100):
                raise ValueError(f"{field}: 1–100")
            merged[field] = number
    if "notify_route" in patch:
        merged["notify_route"] = str(patch["notify_route"] or "").strip()
    if "notify_level" in patch:
        level = str(patch["notify_level"] or "warn").lower()
        if level not in ("info", "warn", "error", "critical"):
            raise ValueError("notify_level: info | warn | error | critical")
        merged["notify_level"] = level
    if "watch" in patch:
        keys = patch["watch"]
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise ValueError("watch: список ключей модулей")
        merged["watch"] = [k.strip() for k in keys if k.strip()]
    if "health_path" in patch:
        path = str(patch["health_path"] or "/health").strip() or "/health"
        if not path.startswith("/"):
            path = "/" + path
        merged["health_path"] = path
    return merged


class PeersProbe:
    """Опрос соседей: список (peers_fn) и /health через call_fn."""

    def __init__(self, call, peers_fn, log=None) -> None:
        self._call = call
        self._peers_fn = peers_fn
        self._log = log or (lambda message: None)

    def peers(self) -> list[dict]:
        try:
            raw = self._peers_fn()
        except Exception as error:  # noqa: BLE001
            self._log(f"не удалось получить список соседей: {_error_text(error)}")
            return []
        if not isinstance(raw, list):
            payload = raw if isinstance(raw, dict) else {}
            raw = payload.get("peers") or []
        return [peer for peer in (raw or []) if isinstance(peer, dict) and peer.get("key")]

    def health(self, key: str, path: str, timeout: float) -> tuple[bool, str | None]:
        """Проверяет /health соседа. Возвращает (ok, ошибка)."""
        try:
            response = self._call(key, path, "GET", None, timeout)
        except Exception as error:  # noqa: BLE001
            return False, _error_text(error)
        if not hasattr(response, "ok") or not response.ok():
            status = getattr(response, "status", None)
            text = ""
            try:
                text = response.text()[:120]
            except Exception:  # noqa: BLE001
                pass
            return False, f"код {status}: {text}".strip()
        return True, None


class Watchdog:
    """Наблюдение за соседями: состояния, алерты, история."""

    def __init__(self, data_dir, probe: PeersProbe, publish_alert, log=None,
                 now=time.time, settings: dict | None = None) -> None:
        self._dir = Path(data_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._path = self._dir / "watchdog.json"
        self._probe = probe
        self._publish_alert = publish_alert
        self._log = log or (lambda message: None)
        self._now = now
        self._lock = threading.RLock()
        self._settings = normalize_settings(settings or {}, DEFAULT_SETTINGS)
        self._modules: dict[str, dict] = {}
        self._history: list[dict] = []
        self._stats = {"polls": 0, "checks": 0, "alerts": 0, "recoveries": 0,
                       "errors": 0, "last_poll": None, "last_error": None}
        self._pending_alerts: list[dict] = []
        self._load()

    # ---------- хранение ----------

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            broken = self._path.with_name(self._path.name + ".broken")
            try:
                os.replace(self._path, broken)
            except OSError:
                pass
            self._log(f"файл наблюдений повреждён ({error}); сохранён как {broken.name}")
            return
        modules = raw.get("modules")
        if isinstance(modules, dict):
            self._modules = {str(k): v for k, v in modules.items() if isinstance(v, dict)}
        history = raw.get("history")
        if isinstance(history, list):
            self._history = history[-HISTORY_LIMIT:]
        if isinstance(raw.get("settings"), dict):
            try:
                self._settings = normalize_settings(raw["settings"], DEFAULT_SETTINGS)
            except ValueError as error:
                self._log(f"настройки наблюдения не прочитаны ({error}); беру умолчания")

    def _save_locked(self) -> None:
        payload = {
            "version": 1, "saved_at": self._now(),
            "settings": self._settings,
            "modules": self._modules,
            "history": self._history[-HISTORY_LIMIT:],
        }
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as error:
            self._log(f"не удалось сохранить watchdog.json: {error}")

    # ---------- настройки ----------

    def get_settings(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self._settings))

    def patch_settings(self, patch: dict) -> dict:
        with self._lock:
            self._settings = normalize_settings(patch, self._settings)
            self._save_locked()
            settings = json.loads(json.dumps(self._settings))
        self._log("настройки наблюдения обновлены")
        return settings

    # ---------- наблюдение ----------

    def _record_locked(self, module: dict | None, kind: str, detail: str | None = None) -> None:
        self._history.append({
            "at": self._now(), "at_iso": _now_text(self._now()),
            "module": module.get("key") if module else None,
            "kind": kind, "state": module.get("state") if module else None,
            "detail": detail,
        })
        if len(self._history) > HISTORY_LIMIT:
            self._history = self._history[-HISTORY_LIMIT:]

    def _alert_text(self, key: str, name: str, state: str, detail: str | None,
                    repeat: int) -> str:
        label = name or key
        if state in ("down", "failed", "stopped", "waiting", "restarting"):
            text = f"⚠ Модуль {label} ({key}): {state}"
            if detail:
                text += f" — {detail}"
            if repeat > 0:
                text += f" (повтор №{repeat}, всё ещё недоступен)"
        else:
            text = f"✅ Модуль {label} ({key}) вернулся в работу: {state}"
            if detail:
                text += f" — {detail}"
        return text

    def _send_alert(self, module: dict, state: str, detail: str | None, repeat: int) -> None:
        """Ставит алерт в очередь. Сама отправка — в flush_alerts() вне блокировки."""
        settings = self._settings
        payload: dict = {
            "text": self._alert_text(module["key"], module.get("name") or "", state,
                                     detail, repeat),
            "level": settings.get("notify_level", "warn"),
            "topic": "watchdog",
            "source": "collibri-watchdog",
        }
        route = (settings.get("notify_route") or "").strip()
        if route:
            payload["route"] = route
        with self._lock:
            self._pending_alerts.append({"key": module["key"], "payload": payload})

    def flush_alerts(self) -> int:
        """Отправляет накопленные алерты (сеть — вне блокировки состояния)."""
        with self._lock:
            pending, self._pending_alerts = self._pending_alerts, []
        sent = 0
        for item in pending:
            try:
                self._publish_alert(item["payload"])
                with self._lock:
                    self._stats["alerts"] += 1
                sent += 1
            except Exception as error:  # noqa: BLE001 — алерт не должен ронять наблюдение
                with self._lock:
                    self._stats["errors"] += 1
                    self._stats["last_error"] = f"алерт {item['key']}: {_error_text(error)}"
                self._log(f"алерт по {item['key']} не ушёл: {_error_text(error)}")
        return sent

    def poll(self) -> dict:
        """Один проход: список соседей, /health каждого, переходы, алерты."""
        with self._lock:
            settings = json.loads(json.dumps(self._settings))
            self._stats["polls"] += 1
            self._stats["last_poll"] = self._now()
        peers = self._probe.peers()
        self_key = settings.get("self_key") or "collibri-watchdog"
        watch = set(settings.get("watch") or [])
        seen_keys = set()
        transitions = 0
        for peer in peers:
            key = str(peer.get("key") or "")
            if not key or key == self_key:
                continue
            if watch and key not in watch:
                continue
            seen_keys.add(key)
            name = str(peer.get("name") or key)
            bus_state = str(peer.get("state") or "unknown")
            web = bool(peer.get("web"))
            health_ok, health_error = (False, "модуль без web: true")
            if web:
                health_ok, health_error = self._probe.health(
                    key, settings.get("health_path", "/health"),
                    float(settings.get("timeout", DEFAULT_TIMEOUT)))
            now = self._now()
            with self._lock:
                module = self._modules.get(key)
                if module is None:
                    module = {
                        "key": key, "name": name, "state": "new", "bus_state": None,
                        "web": web, "since": now, "last_ok": None,
                        "fails": 0, "oks": 0, "consecutive_failures": 0,
                        "alerts": 0, "repeat": 0, "next_alert_at": None,
                        "uptime_total": 0.0, "restarts_detected": 0,
                        "last_error": None, "history": [],
                    }
                    self._modules[key] = module
                    self._record_locked(module, "discovered", bus_state)
                module["name"] = name
                module["web"] = web
                module["bus_state"] = bus_state
                was = module.get("state")
                previous_since = float(module.get("since") or now)
                healthy = health_ok and bus_state == "running"
                if healthy:
                    module["consecutive_failures"] = 0
                    module["consecutive_successes"] = int(module.get("consecutive_successes", 0)) + 1
                    module["oks"] = int(module.get("oks", 0)) + 1
                    module["last_ok"] = now
                    if was in ("new", None):
                        # Впервые увиденный и сразу здоровый модуль: без алерта.
                        module["state"] = "healthy"
                        module["since"] = now
                        self._record_locked(module, "discovered", "здоров")
                    elif was in ("down", "failed", "stopped", "waiting", "restarting",
                                 "missing", "unknown"):
                        if module["consecutive_successes"] >= int(settings.get("recover_confirm", 2)):
                            module["state"] = "healthy"
                            module["since"] = now
                            module["repeat"] = 0
                            module["next_alert_at"] = None
                            module["last_error"] = None
                            if module.get("last_down_at") is not None:
                                module["uptime_total"] = float(module.get("uptime_total") or 0) + \
                                    max(0.0, now - float(module["last_down_at"]))
                            transitions += 1
                            self._record_locked(module, "recovered",
                                                f"после {module.get('last_error')}")
                            self._stats["recoveries"] += 1
                            self._send_alert(module, "recovered", None, 0)
                        else:
                            self._record_locked(module, "check_ok", "подтверждение возврата")
                else:
                    module["consecutive_successes"] = 0
                    module["consecutive_failures"] = int(module.get("consecutive_failures", 0)) + 1
                    fails = module["consecutive_failures"]
                    module["last_error"] = health_error or (
                        f"шина: состояние {bus_state!r}" if bus_state != "running" else None)
                    detail = health_error or (f"шина: состояние {bus_state!r}"
                                              if bus_state != "running" else None)
                    if fails >= int(settings.get("fails_to_alert", DEFAULT_FAILS_TO_ALERT)):
                        new_state = "down" if bus_state == "running" else (
                            bus_state if bus_state in KNOWN_STATES else "down")
                        changed = new_state != was
                        if changed:
                            module["state"] = new_state
                            module["since"] = now
                            module["last_down_at"] = now
                            module["repeat"] = 0
                            module["next_alert_at"] = now + float(settings["repeat_base"])
                            transitions += 1
                            self._record_locked(module, "state", f"{was} → {new_state}; {detail}")
                            self._send_alert(module, new_state, detail, 0)
                            module["alerts"] = int(module.get("alerts", 0)) + 1
                        else:
                            next_at = module.get("next_alert_at")
                            if next_at is None:
                                module["next_alert_at"] = now + float(settings["repeat_base"])
                            elif now >= float(next_at):
                                module["repeat"] = int(module.get("repeat", 0)) + 1
                                delay = min(float(settings["repeat_base"]) * (2 ** (module["repeat"] - 1)),
                                            float(settings["repeat_max"]))
                                module["next_alert_at"] = now + delay
                                self._record_locked(module, "repeat", detail)
                                self._send_alert(module, new_state, detail, module["repeat"])
                                module["alerts"] = int(module.get("alerts", 0)) + 1
                    else:
                        self._record_locked(module, "check_fail", detail)
                module["history"] = (module.get("history") or [])[-20:] + [{
                    "at": now, "ok": healthy, "state": module["state"],
                    "bus_state": bus_state, "error": module.get("last_error"),
                }]
                module["history"] = module["history"][-200:]
                self._stats["checks"] += 1

        # пропавшие из списка соседей — отмечаем недоступными
        with self._lock:
            for key, module in self._modules.items():
                if key in seen_keys or key == self_key:
                    continue
                if module.get("state") not in ("missing", "down", "failed", "stopped", "waiting"):
                    was = module.get("state")
                    module["state"] = "missing"
                    module["since"] = self._now()
                    module["last_down_at"] = self._now()
                    module["last_error"] = "модуль пропал из списка соседей"
                    transitions += 1
                    self._record_locked(module, "state",
                                        f"{was} → missing: нет в списке соседей")
                    if int(module.get("consecutive_failures", 0)) >= int(settings["fails_to_alert"]):
                        self._send_alert(module, "down", "модуль пропал из списка соседей", 0)
            self._save_locked()
        # алерты отправляем вне блокировки: сеть не должна задерживать /status
        self.flush_alerts()
        return {"checked": len(seen_keys), "transitions": transitions}

    # ---------- сводки ----------

    def status(self) -> dict:
        now = self._now()
        with self._lock:
            modules = []
            for module in self._modules.values():
                item = json.loads(json.dumps(module, ensure_ascii=False))
                state = item.get("state")
                since = float(item.get("since") or now)
                item["uptime"] = round(max(0.0, now - since), 1) if state == "healthy" else 0.0
                item["uptime_total"] = round(float(item.get("uptime_total") or 0), 1)
                item.setdefault("consecutive_failures", 0)
                modules.append(item)
            return {"modules": modules, "stats": dict(self._stats),
                    "last_poll_iso": _now_text(self._stats["last_poll"])
                    if self._stats.get("last_poll") else None}

    def history(self, limit: int = 100) -> list[dict]:
        with self._lock:
            return list(self._history[-max(1, min(int(limit), HISTORY_LIMIT)):])

    def module_detail(self, key: str) -> dict | None:
        with self._lock:
            module = self._modules.get(key)
            return json.loads(json.dumps(module, ensure_ascii=False)) if module else None
