# Observability — спаны, structured logging, `/health` (task 3.4, v1.0.44)

Три независимых, аддитивных механизма. Ни один не меняет поведение прогона
при выключенной наблюдаемости: без настроек спаны не пишутся, логи остаются
текстовыми, а `/health` — просто ещё один read-only маршрут UI.

## Спаны (`factory/observability.py`)

Спан — запись, а не зависимость: пакет OpenTelemetry не импортируется.
Атрибуты плоские (скаляры, ключи вида `factory.stage`, `run.id`), идентификаторы
— hex как в OTEL (`trace_id` 32 символа, `span_id` 16), поэтому внешний
экспортёр может смапить записи без слоя перевода. `None`-значения атрибутов
отбрасываются: неизмеренное не сериализуется.

Записываются две операции рантайма (`factory/runtime/loop.py`):

| Спан | Когда закрывается | Атрибуты |
|---|---|---|
| `factory.run_loop` | в `finish()` — на **всех** выходах цикла (complete, human gate, blocked, budget, crash…) | `run.id`, `factory.mode`, `factory.max_steps`, `factory.status`, `factory.code`, `factory.steps`, `factory.stage` |
| `factory.executor.execute` | после каждого вызова исполнителя; при исключении — со статусом `error`, исключение летит дальше в существующий обработчик loop | `run.id`, `factory.stage`, `factory.task_id`, `factory.role`, `factory.action`, `factory.step`, `factory.executor`, `factory.exit_code`, `factory.tokens_total` (если исполнитель сообщил) |

Исполнительные спаны — дочерние спана цикла (`parent_span_id`, общий `trace_id`).

Включение — только явно, путь задаёт оператор:

```bash
factory run --run-id demo --executor fake --spans-path /var/log/factory/spans.jsonl
FACTORY_SPANS_PATH=/var/log/factory/spans.jsonl factory run --run-id demo
FACTORY_SPANS_PATH=/var/log/factory/spans.jsonl factory eval --cases eval/cases
```

Формат файла — JSON Lines, одна запись на завершённый спан:

```json
{"name": "factory.executor.execute", "trace_id": "…32 hex…", "span_id": "…16 hex…", "parent_span_id": "…", "start_time": "2026-12-12T…Z", "end_time": "…", "duration_ms": 12.3, "status": "ok", "attributes": {"run.id": "demo", "factory.stage": "s1_spec", "factory.exit_code": 0}}
```

Границы:

- Спаны — хост-телеметрия рядом с прогоном, не события журнала: в
  `blackbox.jsonl` они не попадают и хеш-цепочку не трогают.
- Путь-симлинк отклоняется (`FactoryError`); запись идёт append-only через
  тот же `write_bytes_nofollow`, что и у `runtime/usage.jsonl`.
- Задачи `--parallel-tasks` исполнителя вызывают напрямую, минуя loop, —
  их вызовы спанами сейчас не покрыты (запись при этом сериализована локом
  и не портится).

## Structured logging (`factory/logging.py`)

По умолчанию — прежний текстовый формат в stderr. С
`FACTORY_LOG_FORMAT=json` каждая запись — один JSON-объект:
`ts`, `level`, `logger`, `msg` плюс **все** поля из `extra=` вызова
(`run_id`, `stage`, `mode`, `step`, … — список не фиксирован) и `exc` при
исключении.

## `GET /health` (UI)

```bash
curl http://127.0.0.1:8420/health
# {"status": "ok", "version": "1.0.44"}
```

Liveness-проба: процесс жив и пакет импортируется. Данные прогонов не
читаются (отвечает и при отсутствующем runs-root), маршрут read-only —
POST получает общий для UI отказ 405.
