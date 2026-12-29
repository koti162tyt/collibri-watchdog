# collibri-watchdog — мониторинг модулей Collibri

Модуль следит за соседями через шину панели: раз в `interval` секунд берёт
`link.peers()`, для каждого включённого модуля с `web: true` дёргает
`GET /health` через `link.call`, ведёт историю переходов состояния и
аптайм, а при смене состояния шлёт алерт в `collibri-notify` (HTTP `POST
/send`) с резервным путём — событием `notification.send` в шину.

## Состояния

| Состояние | Когда |
|---|---|
| `healthy` | `/health` вернул 2xx **и** `state` в шине `running` |
| `starting`, `restarting`, `waiting`, `stopped`, `failed` | берётся из `state` в шине соседа |
| `down` | шина говорит `running`, но `/health` не отвечает `fails_to_alert` раз подряд |
| `missing` | модуль пропал из `link.peers()` |
| `new` | только что обнаружен, ещё до первого вердикта |

Впервые увиденный и сразу здоровый модуль становится `healthy` **без**
алерта. Переход в `healthy` из любого плохого состояния требует
`recover_confirm` успешных проверок подряд (по умолчанию 2).

## Алерты и антиспам

- Алерт — только при **смене** состояния или на `recover_confirm`-м успехе
  после плохого состояния.
- Плохое состояние повторяется с нарастающей паузой:
  `repeat_base`, затем `repeat_base * 2`, `* 4` … до `repeat_max`.
  В тексте видно `повтор №N`.
- Алерт уходит в `collibri-notify`: сначала `link.call(notify, "/send",
  method="POST", body=...)`, если не вышло — `link.publish("notification.send", payload)`.
  Шина недоступна → алерт не уходит, ошибка пишется в `stats.errors` и лог,
  наблюдение продолжается.
- В payload алерта: `text`, `level` (`notify_level`, по умолчанию `warn`),
  `topic: "watchdog"`, `source: "collibri-watchdog"`, опционально `route`
  (`notify_route` из настроек).

## HTTP-API

Через панель: `/m/collibri-watchdog/...` (web_path — `watchdog`).

| Метод | Путь | Что делает |
|---|---|---|
| `GET` | `/health` | `{"status": "ok"}` |
| `GET` | `/status` | модули со своим состоянием, `uptime`, `uptime_total`, `history` проверок; `stats` |
| `GET` | `/modules/<key>` | подробности одного модуля; `404`, если не наблюдался |
| `GET` | `/history?limit=100` | журнал переходов: `discovered`, `state`, `repeat`, `recovered`, `check_fail`, `check_ok` |
| `GET` | `/config` | настройки наблюдения |
| `POST` | `/config` | изменить настройки (поля мержатся), ответ `{"config": ...}` |
| `POST` | `/poll` | проверить соседей сейчас (то же, что тикер) |

### Настройки (`/config`)

| Поле | По умолчанию | Что значит |
|---|---|---|
| `interval` | `30` | период опроса, секунды (1–86400) |
| `timeout` | `5` | таймаут одной проверки `/health`, секунды (0.2–120) |
| `fails_to_alert` | `2` | сколько провалов подряд до перехода в `down` и алерта |
| `recover_confirm` | `2` | сколько успехов подряд для подтверждения возврата |
| `repeat_base` | `300` | пауза до первого повтора алерта, секунды |
| `repeat_max` | `3600` | максимум паузы повтора, секунды |
| `notify_route` | `""` | маршрут collibri-notify для алертов (пусто — default-маршруты) |
| `notify_level` | `warn` | уровень алерта в notify |
| `watch` | `[]` | список ключей для наблюдения; пусто — все соседи, кроме себя |
| `health_path` | `/health` | путь проверки у соседей |

`WATCHDOG_INTERVAL` (env) перекрывает `interval` при старте.

## Окружение

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `WATCHDOG_INTERVAL` | `30` | период опроса, секунды |
| `WATCHDOG_DATA_DIR` | `data/` внутри модуля | каталог `watchdog.json` |
| `WATCHDOG_WEB_PORT` | `8096` | локальный порт автономного запуска |
| `WATCHDOG_NOTIFY_MODULE` | `collibri-notify` | ключ модуля уведомлений |

`PANEL_MODULE_PORT`, `PANEL_URL`, `PANEL_INTERNAL_TOKEN` выдаёт панель.

## Зависимости от соседей

`recommends: [collibri-notify]` — без уведомлений модуль следит и ведёт
историю, но алерты будут оседать в `stats.errors`. `requires` не ставлю:
наблюдать за модулями имеет смысл и когда кого-то из них нет.

## Проверка

```bash
python -m py_compile app.py watch.py web.py ci_check.py link.py fake_panel.py
python ci_check.py
```

`ci_check.py` офлайн: панель-заглушка (`fake_panel.py`) на `127.0.0.1`,
соседи отвечают на `/health` обработчиками. Проверяется: первый проход
без алертов, порог `fails_to_alert`, алерт при смене состояния, повтор
с нарастающей паузой, подтверждение возврата, `missing` для пропавшего
соседа, фильтр `watch`, аптайм, журнал переходов, алерт в
`collibri-notify /send` с payload, сохранение состояния и истории после
перезапуска, `--once` с кодом 0 без панели.

## Подключение

```yaml
modules:
  - repo: https://github.com/koti162tyt/collibri-watchdog
```
