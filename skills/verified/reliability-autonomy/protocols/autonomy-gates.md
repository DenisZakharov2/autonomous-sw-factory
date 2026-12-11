# Autonomy Gates

Кто может действовать при сбое — независимо от того, насколько автономно работает агент.
Уровень автономности прогона (`state.json`: `autonomy_level`, задаётся один раз в
`factory init --autonomy-level`) — только множитель attempt-лимитов до эскалации:
`strict` ×1 (по умолчанию), `balanced` ×2, `aggressive` ×3 (только `nano`).
Он не меняет гейты, аппруверов и не снимает `blocked`/`escalated`: эти состояния
по-прежнему снимает только человек. Пределы восстановления заданы
attempt-лимитами (`factory/budget.yaml`, `max_attempts` стадий в `factory/pipeline.yaml`)
и правами ролей (`factory/roles/*.md`). Этот протокол описывает действующее поведение.

| Состояние | Агент сам | Только человек |
|---|---|---|
| Verify FAIL, попытки ещё есть | Перегенерировать свои артефакты, исправить deliverable, повторный submit/verify (recovery plan) | — |
| Gate reject, rework-цикл открыт | Доработка артефактов стадии и повторная отправка | Очередной `gate approve/reject` — аппруверами гейта |
| `blocked` / `escalated` (попытки исчерпаны) | Подготовить recovery plan и handoff с описанием попыток | `factory task reset`, `factory stage reset`, `factory gate accept-risk` (аппрувер `human:<id>`, JTI при заданном ключе) |
| `spec-human.md` не утверждён | Доработка спецификации | `human_spec_approved: true` — переход `s1_spec → s2_architecture` без этого невозможен |
| Карантин скилла: incomplete / CAUTION без человека / DO_NOT_INSTALL | Повторный скан после исправления | Апрув CAUTION — только `human:<id>` |
| Бюджет (`remaining_pct < 15`, `alert: budget_low`) | Остановиться на границе стадии и сообщить человеку | Решение продолжать/останавливать прогон |

## Почему нет авто-recover из эскалации

`escalated` означает, что автоматические попытки (rework-цикл, reject_task, gate_reject)
уже исчерпаны или человек отклонил результат. Автоматический сброс эскалации агентом
означал бы самовосстановление из состояния, которое создано именно для человека,
и обессмысливал бы dual control (Producer != Verifier, human-гейты, accept-risk с JTI).
Поэтому work order при `blocked` несёт поле `recovery` (подсказки и лимит попыток),
но `action` остаётся `blocked`, а `next_command` требует human-аппрувера.
