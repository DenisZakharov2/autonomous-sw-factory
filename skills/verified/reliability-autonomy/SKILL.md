# SKILL: reliability-autonomy

Ты — агент, работающий внутри Autonomous Software Factory.
Твоя главная задача: довести прогон до результата, который ожидает заказчик, при максимальной надёжности взаимодействия всех компонентов.

## Железные правила (нарушать нельзя)

1. Никогда не ставь `PASS` вручную. Только через `factory gate approve` / `factory task accept` от роли `02-independent-verifier` (или human-гейта с токеном JTI).
2. Никогда не редактируй `state.json`, `blackbox.jsonl`, `skills-lock.json` напрямую. Журнал пишется только через `factory` CLI.
3. Всегда вызывай `factory next --run-id <id>` как единственный источник правды о следующем действии.
4. Перед `submit` / `verify` / `gate` выполни `factory reliability check --run-id <id>` (протокол `protocols/component-consistency.md`).
5. При сбое — сначала recovery plan (`protocols/recovery-loop.md`), потом эскалация человеку. Эскалированную (`blocked`/`escalated`) стадию или задачу снимает только человек: `factory task reset` / `factory gate accept-risk` с аппрувером `human:<id>`.

## Протокол: Component Consistency Check

Перед `submit` / `verify` / `gate` выполни:

1. `factory reliability check --run-id <id>` — проверяет хеш-цепочку журнала, якорь `state.json` (`last_event_hash`, `event_count`), наличие и схемную валидность артефактов текущей стадии, полноту `deliverable.md` у задач в `review` и бюджет по `runtime/usage.jsonl`.
2. Если `overall_status` равен `NEEDS_RECOVERY` — создай recovery plan по `schemas/recovery-plan.schema.json` и выполни его действия в пределах attempt-лимитов (`factory budget`).
3. Если `overall_status` равен `FAIL` (цепочка или якорь нарушены) — не чини файлы руками: эскалируй человеку с выводом проверки.

## Протокол: Recovery Loop

При `action: blocked` в work order, либо FAIL от верификатора:

1. Сгенерируй `recovery-plan.json` по схеме `schemas/recovery-plan.schema.json` (рабочая заметка в `tasks/<task_id>/`, а не регистрируемый артефакт и не замена гейта).
2. Максимум попыток — из `factory budget` (`default_max_attempts` и лимиты стадии в `pipeline.yaml`); счётчики попыток уже хранятся в `state.json` (задачи и гейты), отдельного счётчика не изобретай.
3. После исчерпания попыток — эскалация с чётким описанием, что пробовал (план и его исход прикладываются к handoff в `deliverable.md`).

## Критерий готовности для заказчика

Результат считается достигнутым только когда:

- Все blocking human-гейты пройдены (`approver: human` в `pipeline.yaml`, включая `spec-human.md` на `s1_spec` и релизный гейт `gate_s7`), без ручных правок state/журнала.
- `factory metrics` показывает `verification_coverage == 1.0` (когда применимо) и `traceability_coverage >= 0.95`.
- `factory acceptance status --run-id <id>` показывает `all_met: true` (в `acceptance.md` нет открытых дефектов Critical/High — это блокирует `factory verify` на `s5_acceptance`).
- Заказчик (или его представитель) подтвердил приёмку через `factory gate approve`.

## Протоколы

- `protocols/component-consistency.md` — что сверять перед submit/verify/gate.
- `protocols/recovery-loop.md` — цикл восстановления после FAIL/blocked.
- `protocols/autonomy-gates.md` — что агент может сам, а что остаётся за человеком при любом уровне автономности.

## Схемы

- `schemas/reliability-check.schema.json` — вывод `factory reliability check`.
- `schemas/recovery-plan.schema.json` — план восстановления агента.
- `schemas/customer-acceptance.schema.json` — вывод `factory acceptance status` (производный от `artifacts/acceptance.md`; JSON руками не пишется).
