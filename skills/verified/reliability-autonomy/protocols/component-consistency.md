# Component Consistency Check

Перед `submit` / `verify` / `gate` агент сверяет согласованность компонентов прогона.
Машиночитаемая форма проверки — `factory reliability check --run-id <id>`
(выход валидируется схемой `schemas/reliability-check.schema.json`).

## Что проверяется

| Проверка | Источник правды | Что значит FAIL |
|---|---|---|
| `hash_chain` | `factory/journal.py::verify_chain` по `blackbox.jsonl` | Журнал подменён или повреждён; агент не исправляет руками — эскалация человеку |
| `state_anchor` | `state.json`: `last_event_hash`, `event_count` против хвоста журнала | Якорь разошёлся с журналом; ручная правка `state.json` запрещена — эскалация |
| `artifacts_present` | Реестр артефактов (`factory/artifacts.yaml`) и артефакты текущей стадии из `pipeline.yaml` | WARN, пока стадия не отправлена: отсутствующие артефакты — это pending-работа, а не поломка |
| `schema_valid` | Схемы `factory/schemas/*.json` и `required_sections` шаблонов | Существующий артефакт не проходит свою схему/секции — регенерация артефакта его владельцем |
| `deliverable_complete` | `tasks/<task_id>/deliverable.md` у задач в статусе `review` | Нет файла или нет фактического `exit_code` — задача не готова к `factory task accept` |
| `budget_ok` | `runtime/usage.jsonl` против `budget` режима в `pipeline.yaml` | WARN при `remaining_pct < 15` (`alert: budget_low`): неизвестный расход остаётся `null`, а не нулём |

## Реакция агента

- `overall_status: PASS` (возможны WARN) — продолжай по `factory next`.
- `overall_status: NEEDS_RECOVERY` — recovery plan по `protocols/recovery-loop.md`.
- `overall_status: FAIL` — нарушение цепочки/якоря: не редактируй state и журнал, эскалируй человеку с выводом проверки.

## Ручная сверка (если команда недоступна)

1. `factory status --run-id <id>` — `last_event_hash` и `event_count` в state.
2. Сверь их с хвостом журнала (`factory log show --run-id <id>`).
3. Проверь, что все обязательные артефакты текущей стадии существуют и проходят schema validation (`factory verify --stage <stage>` делает это строго).
4. Если есть задачи — проверь, что `deliverable.md` содержит фактический `exit_code` и команду проверки.
