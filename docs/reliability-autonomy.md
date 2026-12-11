# Reliability & autonomy — реализация предложений независимого аудита (v1.0.35, дополнено в v1.0.41)

Источник предложений: внешний аудит `SW-Factory-Code-Review-and-Reliability-Skill.md`
и пак `proposals/01–05` (в репозиторий не входит). Ниже — что реализовано,
что уже было в движке, и где предложения отклонены с обоснованием.
Инварианты Фабрики при этом не ослаблены: `blocked` не превращается в
автономный recover, PASS по-прежнему ставит только верификатор/human-гейт,
`state.json` и журнал руками не правятся.

## Реализовано

| Предложение аудитора | Реализация |
|---|---|
| `factory reliability check` (отчёт §3.5, патч 2) | `factory/reliability.py` + `factory/schemas/reliability-check.schema.json` (16-я схема) + CLI `factory reliability check --run-id ID` (exit 0 только при `overall_status: PASS`). Проверки: `hash_chain` (`verify_chain`), `state_anchor`, `artifacts_present`, `schema_valid`, `deliverable_complete` (exit_code в deliverable задач в `review`), `budget_ok`. Read-only. |
| Reliability hints в work order (отчёт §3.5, патч 1) | `factory next` добавляет в каждый work order блоки `budget` и `reliability` (аддитивные поля `work-order.schema.json`), а при `action: blocked` — блок `recovery` с попытками из существующих счётчиков задач/гейтов. `action` не переписывается. |
| Smart budget (proposal 03) | Блок `budget` в work order: `tokens/usd/minutes spent/cap`, `remaining_pct` (минимум по измеренным размерностям), `alert: "budget_low"` при `< 15%`. Тот же блок — в `factory budget --run-id` как `spend`. |
| Customer acceptance (proposal 02) | `factory acceptance status --run-id ID`: критерии/блокеры производятся из `artifacts/acceptance.md` (единственный источник правды) функцией `acceptance_status()` в `factory/artifacts.py`. |
| Скилл `reliability-autonomy` (отчёт §3, proposal 05 частично) | `skills/verified/reliability-autonomy/`: SKILL.md + протоколы (component-consistency, recovery-loop, autonomy-gates) + схемы + пример. Установлен настоящим карантинным сканом: `SAFE/LOW`, complete, coverage 100 (`--no-llm`: в окружении нет LLM-ключа SkillSpector; статические анализаторы отработали полностью), запись в `skills-lock.json`, `factory quarantine verify-lock` — OK. Правка файлов скилла после скана инвалидирует sha256 в локе — нужен повторный скан. |
| VERIFIED-скилл как референс (отчёт §2.2 #2) | Тот же скилл выше; `skills/verified/` больше не пуст. |

## Отклонено / уже было — с обоснованием

| Предложение | Вердикт и причина |
|---|---|
| **01 Autonomy level как в патче**: `next` возвращает `action: "recover"` вместо эскалации при `autonomy != strict`, счётчик попыток инкрементируется в `next` | **Отклонено как записано.** (1) `escalated/blocked` означает исчерпание attempt-лимитов или отказ человека; авто-sброс обошёл бы `task reset`/`accept-risk` с human-аппрувером и JTI (dual control, железные законы 5/6/8). (2) Инкремент счётчика в геттере `next` наказуем за polling: два вызова — две «попытки». (3) Числа у аудитора противоречат сами себе: proposal 01 — 3 попытки для balanced и aggressive, отчёт §4 — balanced до 2 retry, aggressive только nano. Звуковое ядро (структурированные recovery-подсказки вместо голого «Human decision required») реализовано блоком `recovery` в blocked work order для всех уровней; attempt-счётчики движка (`tasks[].attempts`, `gate_status[].attempts`) уже существуют. Полноценный autonomy-тумблер (множитель attempt-лимитов в `reject_task`/`gate_reject`) — отдельная задача дизайна после сверки чисел; в `state.json` поле не добавлялось, чтобы не хранить мёртвую конфигурацию. **Исправленная форма реализована в v1.0.41** — см. дополнение в конце документа (задача 2.7 HANDOFF). |
| **02 Новый артефакт `customer-acceptance.json`** | **Отклонено (дубль источника правды).** `acceptance.md` уже первоклассный артефакт `s5_acceptance` с матрицей, замороженной на `s1_spec`, и `validate_acceptance()` (только PASS-строки, блокеры Critical/High). Второй JSON с флагом `all_met` неизбежно разойдётся с матрицей. CLI-часть предложения (`acceptance status`) реализована производно, UI уже показывает `acceptance.md`. |
| **03 `projected_cost_to_complete_usd`** | **Отклонено (нет валидированного оценщика).** В репозитории нет модели «цена оставшихся стадий»; выдуманный прогноз противоречит честностному принципу usage (`unknown = null`, см. `factory/usage_report.py`). Даётся измеренный остаток бюджета; прогноз — отдельная задача с бэктестом по прошлым прогонам. Команда `factory budget status` не добавлялась: существующий `factory budget --run-id` уже показывает лимиты и теперь `spend`; новый подкомандный уровень сломал бы привычный вызов. |
| **04 `parallel_group`** | **Уже реализовано иначе.** Рантайм запускает параллельные задачи `s4_build` (`factory run --parallel-tasks N`, worktree-изоляция), готовность определяется графом `deps` в state — это и есть источник правды о независимости. Второй маркер `parallel_group` в плане мог бы противоречить `deps`. Внешний агент в kit-режиме работает одной сессией на роль (AGENTS.md §6), поэтому work-order с батчем ему не нужен. |
| **05 Skills marketplace** (`skills search/install`, удалённый реестр) | **Отклонено в описанном виде.** Установка скиллов в Фабрике идёт только через карантин (`factory quarantine scan`, `--fail-on-incomplete`, coverage ≥ 95, lock) — прямой install обходил бы закон 6. Реестра/индекса паков в репозитории нет, проектировать его — задача Phase 3.1 (plugin system, HANDOFF). Локальный путь уже работает: `quarantine scan` ставит записанный в лок скилл в `skills/verified/` (так установлен reliability-autonomy). |
| Отчёт §2.1.1: `decide()` карантина не проверяет severity LOW для SAFE | **Уже исправлено в коде** (аудитор смотрел не ту ревизию): `factory/quarantine.py::decide` возвращает `AUTO_ALLOW` только при `severity == "LOW"`; SAFE+MEDIUM уходит в `REJECT_AND_PURGE`. Менять нечего. |
| Отчёт §2.1.2 / патч 3: pattern для `approved_by` в схеме лока | **Реализовано в v1.0.41** (см. дополнение ниже): схема требует `human:<id>` или `auto:skillspector`, `validate_approved_by` в карантине отказывает раньше скана. Ранее откладывалось из-за риска сломать исторические локи с иными форматами — такие локи теперь не валидируются и требуют переписать аппрувера в одну из двух форм. Семантика `verify_lock` (CAUTION — только `human:*`, severity LOW/MEDIUM, coverage ≥ 95) сохранена. |
| Отчёт §2.3: «усилить акцент на автономность до результата» в README | Уже сделано в v1.0.34 (коммит 30424ad); дополнительно формулировки не правим, чтобы не обещать авто-recover, которого движок не делает. |

## Проверка

```bash
factory init --run-id demo --mode nano --autonomy-level balanced   # strict по умолчанию
factory reliability check --run-id nano-todo --runs-root examples --pretty
factory acceptance status --run-id nano-todo --runs-root examples
factory budget --run-id nano-todo --runs-root examples   # поле spend
factory next --run-id nano-todo --runs-root examples     # блоки budget/reliability
factory quarantine verify-lock --lock "$PWD/skills-lock.json" --skills-root "$PWD"
pytest -q   # tests/test_reliability.py
```

## Дополнение: пакет future-patches (v1.0.36)

Следующий пакет аудитора содержал три патча поверх v1.0.35; все проверены
`git apply --check` и по фактическому коду:

- `--pretty` для reliability check — **отклонён в v1.0.35** (`_print_json` уже
  печатает `indent=2`, флаг был бы пустым дублем); **в v1.0.41 принят** как
  явный совместимый флаг: вывод байт-в-байт тот же, но команда из инструкции
  аудитора (`factory reliability check … --pretty`) больше не падает на
  неизвестном аргументе.
- UI-панель (только бэкенд) — **отложена в задачу 2.3 и выполнена в v1.0.37
  в исправленном виде**: патч был повреждён (неприменим `git apply`), импорт
  нарушал сортировку ruff, а вызов `reliability_check` без кеша пересчитывал
  хеш-цепочку на каждый запрос (в `factory/ui/data.py` дорогие секции
  кешируются); сентинел `ERROR` не входит в enum схемы. Панель p10
  «Надёжность» читает `reliability`/`budget_summary` из payload через
  `_cached` (сигнатура state+журнал+usage), ошибка пробы — `null` +
  `reliability_error`.
- Метрика `recovery_success_rate` — **реализована исправленно**: исходный
  патч отбирал несуществующие `event_type` `TASK_REJECTED`/`TASK_ACCEPTED`
  (реальные: `REWORK` и `TASK_DONE`), патч схемы был повреждён. В v1.0.36
  метрика считается из уже загруженных событий в `compute_metrics`
  (задачи с REWORK, дошедшие до TASK_DONE; `null`, если reject'ов не было),
  схема `metrics.schema.json` дополнена полем `recovery_success_rate`;
  тесты — `tests/test_metrics_recovery.py` на живом reject→accept флоу.

## Дополнение: autonomy level и закрытие отложенного (v1.0.41)

Оставшиеся отложенные пункты аудита закрыты в исправленной форме —
возражения против исходных формулировок (§ «Отклонено» выше) при этом
сохраняют силу там, где они были:

- **Autonomy level (proposal 01, задача 2.7).** Уровни как множитель
  attempt-лимитов, а не как авто-recover: `strict` ×1 (по умолчанию —
  прежнее поведение байт-в-байт), `balanced` ×2, `aggressive` ×3 только в
  режиме `nano`. Числа аудитора («3 попытки» в proposal 01 против «balanced
  до 2 retry, aggressive только nano» в отчёте §4) сведены так: retry-кратность
  умножает заданную в конвейере базу, а nano-only ограничение для
  aggressive взято из отчёта. Уровень задаётся один раз в
  `factory init --run-id ID --mode MODE --autonomy-level LEVEL`, хранится в
  `state.json` (`autonomy_level`, опционально в схеме: прогоны без поля —
  включая эталон `examples/nano-todo` — читаются как `strict`) и пишется в
  INIT-событие журнала. Применяют его оба энфорсера: `reject_task`
  (задачи) и `gate_reject` (поверх `min(стадия, max_veto_retries)`).
  Невалидная комбинация (`aggressive` вне nano, неизвестный уровень)
  отклоняется до создания каталогов прогона. Гейты, аппруверы, JTI и
  `action: blocked` не меняются: work order при `blocked` по-прежнему
  требует человека, но его `recovery.max_attempts` цитирует эффективное
  значение вместе с `recovery.autonomy_level`; `factory budget --run-id`
  показывает `autonomy_level`/`autonomy_multiplier`. Метрика
  `autonomy_score` из proposal 01 не добавлялась: «доля стадий без human
  gate» не имеет валидного определения в конвейере, где гейт объявляет
  аппруверов на стадию, а не на прогон.
- **`approved_by` pattern (отчёт §2.1.2).** `skills-lock.schema.json` теперь
  требует `^(human:[a-zA-Z0-9_-]+|auto:skillspector)$`, а
  `factory/quarantine.py::validate_approved_by` отказывает раньше скана —
  плохой аппрувер не тратит скан и не доходит до лока. Локи с иными
  историческими форматами (например, голое имя maintainer) перестанут
  валидироваться: их нужно переписать в `human:<id>` или
  `auto:skillspector`.
- **`--pretty` (future-patch 01).** Принят как совместимый явный флаг
  (см. выше); без него вывод тот же.
- **Скилл `reliability-autonomy` обновлён и пересканирован:** протокол
  `autonomy-gates.md` больше не утверждает, что переключателя нет; повторный
  скан `--no-llm` — `SAFE/LOW`, complete, coverage 100, лок и `verify-lock`
  обновлены штатным путём.

Остальные вердикты без изменений: авто-recover из `blocked` (обход dual
control), отдельный `customer-acceptance.json` (дубль `acceptance.md`),
`projected_cost_to_complete_usd` (нет валидированного оценщика),
`parallel_group` (уже есть граф `deps` + `--parallel-tasks`) и marketplace
install в обход карантина.
