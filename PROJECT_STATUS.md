# PROJECT_STATUS — снимок состояния проекта

**Дата снимка:** 2026-12-29  \
**Версия:** 1.3.4 (ветка `main`, закрыты 49 Medium-находок аудита волнами 1–3: PR1–3)  \
**Коммит `main`:** `d1bbb97` (PR3 #54; волны 1–3 аудита Medium)  \
**Последний релиз:** [v1.3.4](https://github.com/DenisZakharov2/autonomous-sw-factory/releases/tag/v1.3.4)  \
**Состояние репозитория:** v1.3.4 — 49 Medium-находок аудита закрыты волнами 1–3 (PR #52, #53, #54); регрессии в `tests/test_audit_batches_wave1.py` … `tests/test_audit_batches_wave3.py`.

> Это снимок «как есть» на указанную дату. Плановый документ — `HANDOFF.md`, история изменений — `CHANGELOG.md`.

---

## 1. Краткий итог

- **CLI split завершён:** монолитный `factory/cli.py` (1202 строки) разложен на пакет `factory/cli/` — `__init__.py` собирает парсер, `common.py` держит общие helper’ы, `commands/` содержит по модулю на каждый subcommand (было 28, стало 34: добавлены `backup`, `restore`, `reliability`, `acceptance` (v1.0.35), `knowledge`, `lock`).
- **Поверхность CLI расширена:** 34 команды; прежние флаги и обработчики сохранены; `python -m factory.cli` и entry point `factory.cli:main` работают как раньше.
- **UI CSP завершён (v1.0.30):** inline JS/CSS вынесены в `app.js`/`styles.css`, nonce в CSP, `unsafe-inline` удалён из `script-src`.
- **Multi-approver gates завершён (v1.0.31):** `approvers[]`, `required_approvals`, частичные аппрувы, JTI, reset с сохранением attempts.
- **Rework-цикл исправлен (v1.0.32):** повторные reject'ы при доработке снова считаются, fresh PASS открывает новый цикл аппрува, старые аппрувы не переносятся; 4 упавших теста 1.0.31 починены без ослабления инвариантов.
- **Backup/Restore завершён (v1.0.33):** подписанные бандлы, `factory backup`/`factory restore`, 11 тестов, `docs/backup-restore.md`.
- **Текущая версия репозитория:** `v1.3.4` (закрыты 48 находок полного code review v1.3.3 — волны 1–5; ранее v1.3.3 — пост-аудит исправления POST-01..POST-04; v1.3.2 — закрыты 31 пункт независимого code review v1.3.0 — волны 1–4; v1.3.1 — остаточные пункты ENG-03, ENG-08, RUN-01, RUN-05, RUN-06, RUN-09, RUN-12; v1.3.0 — закрытие 78 находок). После релиза v1.3.4 в `main` влиты PR #52–#54 (волны 1–3 аудита Medium: 49 находок закрыты; регрессии `tests/test_audit_batches_wave1.py` … `wave3.py`). Подробности — в `CHANGELOG.md`.
- **Эргономика для ИИ-агентов (v1.2.0):** опциональный read-only MCP-сервер `factory/mcp_server.py` (stdio, только stdlib) с инструментами `factory_doctor`, `factory_status`, `factory_next`, `factory_verify`, `factory_reliability_check` и без мутирующих операций; единый конверт `{ok, errors, warnings, details}` для `doctor`, `quarantine scan`, `quarantine verify-lock`, `lock check`; CI-проверка текстовой и версионной гигиены.
- **Пост-фикс аудит v1.2.0 (v1.2.1):** `runs_root` в MCP ограничен `--runs-root` сервера и не принимает симлинки; невалидный тип `arguments` возвращает `-32602`; неожиданные исключения санитизируются; строка stdin ограничена 1 MiB; в схемах `additionalProperties: false`; `check_text_hygiene` ловит битые относительные Markdown-ссылки.
- **Независимый code review батчей 1–5 (v1.3.0):** закрыты 78 находок (SEC-01..SEC-13, ENG-01..ENG-16, RUN-01..RUN-16, STA-01..STA-18, OPS-01..OPS-15); повторная сверка по коду в v1.3.1 закрыла остаточные пункты ENG-03, ENG-08, RUN-01, RUN-05, RUN-06, RUN-09, RUN-12; регрессионные тесты — `tests/test_audit_phase1.py`, `tests/test_audit_batch4.py`, `tests/test_audit_batch5.py`. Повторный независимый code review v1.3.0 (39 находок, волны 1–4) закрыт в v1.3.2 — 31 пункт, 34 регрессионных теста в `tests/test_audit_v131.py`.
- **Фазы 1–3 плана:** закрыты полностью (включая задачу 3.5 — Hosted runtime docker-compose, v1.0.45); рекомендации раздела 6 отчёта v1.1.1 (read-only MCP, `--json`, `check_text_hygiene`) реализованы в v1.2.0, находки пост-фикс аудита закрыты в v1.2.1, независимый code review батчей 1–5 закрыт в v1.3.0; дальнейшие работы — технический долг.

---

## 2. Что сделано

### 2.1. CLI split (завершён)

| Модуль | Строк | Содержимое |
|---|---:|---|
| `factory/cli/__init__.py` | 116 | Сборка парсера из `COMMANDS`, `main()`, обработка ошибок, ре-экспорты старого API |
| `factory/cli/__main__.py` | 9 | `python -m factory.cli` |
| `factory/cli/common.py` | 127 | `_print_json`, `_runs_root`, `add_executor_arguments`, `_build_executor` |
| `factory/cli/commands/` | ~1350 | 34 модуля: `doctor`, `setup-executor`, `init`, `status`, `next`, `run`, `eval`, `compare`, `usage`, `submit`, `artifact`, `task`, `gate`, `approval-token`, `stage`, `veto`, `verify`, `sign`, `backup`, `restore`, `log`, `quarantine`, `trace`, `metrics`, `artifacts`, `models`, `index`, `budget`, `ui`, `quickstart`, `reliability`, `acceptance`, `knowledge`, `lock` |

Что проверено:

- каждый модуль экспортирует `register(sub)` и `cmd_<name>`; список `COMMANDS` задаёт порядок `factory --help`;
- снимок CLI-поверхности (`tests/snapshots/cli_surface.json`) фиксирует команды, флаги, позиционные аргументы и обработчики;
- `factory --help` и `factory <cmd> --help` проходят для всех 34 команд;
- `python -m factory.cli --version` → `factory 1.0.26`;
- собранный wheel содержит `factory/cli/` и не содержит старого `factory/cli.py`;
- sdist включает `tests/snapshots/*.json` (исправление `MANIFEST.in`).

### 2.2. Последние версии (по CHANGELOG)

| Версия | Что вошло |
|---|---|
| **1.3.4** | Полный code review v1.3.3 (48 находок), волны 1–5: безопасность и sandbox (`ISO-01..04`, `SBX-01..03`, `GRD-01`, `QRN-01..02`, `PRX-01..02`), инварианты движка и верификации (`VER-01`, `STA-01`, `ART-01..03`, `JRN-01..02`, `POL-01..02`, `PLG-01..02`, `TRC-01..02`, `GAT-01`, `BKP-01`, `PTH-01`, `CFG-01..02`, `MCP-01`), рантайм и адаптеры (`STG-01..02`, `RPL-01`, `LOOP-01..03`, `WT-01..02`, `HV-01..03`, `ADP-01`, `PRM-01`, `BRG-01`, `SUB-02`, `COR-01`), UI/GitHub/eval/надёжность/RAG (`UI-01..04`, `GHI-01`, `EVL-01..02`, `REL-01`, `RAG-01..02`, `OPS-01`, `PIN-01`); регрессии в `tests/test_audit_v133.py`, `tests/test_audit_wave2.py` … `tests/test_audit_wave5.py` |
| **1.3.3** | Пост-аудит исправления `POST-01`..`POST-04`: `host_verify` не ложно отклоняет go-флаги (`-race`, `-count=1`, `-cover`, `-short`) и ловит `-help`; stage-level `VETO`/`STAGE_RESET`/отклоняющий `GATE_DECISION` инвалидирует task-вердикты стадии; MCP отклоняет симлинк, ведущий обратно к `allowed_root`; prompt-файл адаптеров монтируется read-only по resolved-пути, help `--gate` упоминает `artifact-rerecord`; `tests/test_audit_v131.py` (36 тестов) |
| **1.3.2** | Повторный независимый code review v1.3.0 (39 находок), волны 1–4 — 31 пункт: staging deletion/rollback и snapshot-дельта без затирания прямых записей, `rework_scope` в верификации, sandbox-маски и capability-флаги, `host_verify` list-флаги, quarantine/rerecord/gates precheck, worktree merge, backup/journal/checkpoint, Docker/UI SSE/`app.js`, MCP/root_helper/credential_proxy, eval/CLI/plugins/policies/reliability/trace, mypy scope; `tests/test_audit_v131.py` (34 теста) |
| **1.3.1** | Остаточные пункты code review батчей 1–5: цепочка `rework_to` в свежести вердиктов и целостности, строгий scope задач и владельцев root-артефактов, runtime/step-token в параллельных worktree, snapshot replay, кодировки и bool-токены адаптеров, CRLF frontmatter ролей |
| **1.3.0** | Независимый code review батчей 1–5: закрыты 78 находок — безопасность (sandbox, credential proxy, quarantine, root helper pidfd), движок и верификация, рантайм/цикл/адаптеры, состояние/политики/интеграции, eval/UI/CLI/CI |
| **1.2.1** | Fix-kit пост-фикс аудита v1.2.0: MCP `runs_root` в границах `--runs-root` и без симлинков, строгая валидация `arguments`, санитизация исключений, лимит строки 1 MiB, `additionalProperties: false`; проверка битых относительных Markdown-ссылок в `check_text_hygiene` |
| **1.2.0** | Read-only MCP-сервер (stdio, 5 read-only инструментов), единый `--json` конверт `{ok, errors, warnings, details}` для `doctor`/`quarantine scan`/`quarantine verify-lock`/`lock check`, `scripts/check_text_hygiene.py` в CI lint |
| **1.1.2** | Fix-kit пост-ревью v1.1.1: HMAC для `human`-гейтов и карантина, симлинк-защита UI, lock checkpoint, https-only webhook, явные ошибки политик, umask сокета, документация/Unicode |
| **1.1.1** | Batch 6: остатки аудита, `require_code_replay`, семантический re-record, смешанные гейты, симлинк-защиты, UI-оптимизация, `tests/test_batch6_hardening.py` |
| **1.1.0** | Закрытие независимого аудита v1.0.49 (батчи 1–5): гейты, brownfield, операторский конфиг, границы доверия, плагины, UI, документация |
| **1.0.49** | Edge cases после v1.0.48: очистка `judgements` при `STAGE_RESET`/`VETO`; `_install_policy` отклоняет dangling-симлинк; 3 регрессионных теста |
| **1.0.48** | 8 атомарных патчей аудита v1.0.47: пути/движок/верификация/изоляция/UI/рантайм/CI/доки; удалён сторонний `a6api666.top`; тесты обновлены под безопасные контракты |
| **1.0.47** | Исправления поверх v1.0.46: sandbox bwrap (ro-bind системных директорий вместо read-only корня), credential proxy allowlist `a6api666.top`, `factory-root-helper` установлен (polkit), тест маунтов обновлён |
| **1.0.46** | Исправления code review: UI traversal+Host, multi-approver/PARTIAL, veto, JTI, root-helper, credential proxy + OpenCode, witness-граница, capability probe и fail-closed replay |
| **1.0.45** | Hosted runtime: `Dockerfile` + `docker-compose.yml` (UI loopback-only, CLI за профилем `cli`), `docs/hosted-runtime.md`, 7 тестов |
| **1.0.44** | Observability: спаны opt-in, structured logging extras, UI `GET /health` |
| **1.0.33** | Backup/Restore: подписанные бандлы, CLI `backup`/`restore`, 11 тестов, документация |
| **1.0.32** | Исправление rework-цикла гейтов: повторные reject'ы, новый цикл аппрува после fresh PASS, очистка старых аппрувов при reset/rework |
| **1.0.31** | Multi-approver gates: `approvers[]`, `required_approvals`, `approvals[]`, `rejections[]`, `PARTIAL` вердикт, JTI, reset с сохранением attempts |
| **1.0.30** | UI CSP: inline JS/CSS вынесены в `app.js`/`styles.css`, nonce в CSP, удалён `unsafe-inline` |
| **1.0.29** | SBOM на `s6_security`: CycloneDX схема, `validate_sbom()`, `docs/sbom.md`, fixture sync script |
| **1.0.28** | Policy-as-code для гейтов: `policies.py`, схема, пример, sandbox, блокировка approve |
| **1.0.27** | Doctor INV-01..08 + DOC-01/DOC-02 + `--strict`; `factory quickstart` |
| **1.0.26** | CLI split: `factory/cli/` + 28 модулей команд; снимок CLI-поверхности; `MANIFEST.in` |
| **1.0.25** | `status.py`; `__init__.py` витрина; CI macOS → `macos-15-intel` |
| **1.0.24** | `tasks.py`; `next.py` → прямой импорт `.tasks` |
| **1.0.23** | `reject_task`: `max_attempts=0` ≠ "не задано" |
| **1.0.22** | `submit.py`; ре-экспорты API; тесты layout |
| **1.0.21** | `next.py`; fix пропатченного `_next_action` |
| **1.0.20** | `work_order.py` |

### 2.3. Базовые возможности проекта

- **Процесс:** 13 стадий от `s_in`/`s00_intake` до `s9_learn`, 22 ролевые карты, 4 режима (`nano`, `standard`, `enterprise`, `brownfield`), 39 шаблонов и 19 схем.
- **Движок:** `factory init`, `next`, `submit`, `gate`, `verify`, `task`, `quarantine`, `trace`, `metrics`, `usage`, `doctor`.
- **Рантайм:** `factory run` с исполнителями `fake`, `hermes`, `opencode`; реальные CLI работают в песочнице `bwrap`.
- **Безопасность:** JTI-токены для человеческих гейтов, `FACTORY_APPROVAL_KEY`, spent-JTI store; credential proxy с allowlist и одноразовым токеном; хост повторяет проверки верификатора в отдельном `bwrap`.
- **Аудит:** журнал с хеш-цепочкой, подписанные чекпоинты `factory sign`, `AUDIT_TRAIL.md`, трассировка требований.
- **Eval:** `factory eval` на 6 эталонных кейсах, сравнение с baseline, `factory compare`.
- **UI:** локальный read-only дашборд `factory ui`, экспорт CSV/.xlsx.
- **CI:** 13 джобов — тесты на Linux/Windows (Python 3.10–3.13), macOS (3.13, Intel), lint, eval, integration, build.

### 2.4. Текущее качество

| Проверка | Результат |
|---|---|
| Локальный pytest | **1403 passed, 4 skipped, 0 failed** (собрано 1407), 2026-12-29 |
| Pytest из распакованного sdist | не перепроверялся после v1.0.33 |
| Ruff | `ruff check factory/ tests/ scripts/` — чисто |
| Mypy | `mypy` — чисто |
| Doctor | в CI — `DOCTOR OK`; локально — только `root-helper hash mismatch` (установлен helper прошлой версии, требуется переустановка `factory setup-executor` с `sudo`) |
| CI на `main` | run [52566613600](https://github.com/DenisZakharov2/autonomous-sw-factory/actions/runs/52566613600) (PR #54, `d1bbb97`) — success |
| Открытые PR | 0 |
| Рабочее дерево | чистое; `main` синхронизирован с `origin/main` (`d1bbb97`) |

---

## 3. Что осталось сделать

### 3.1. Фаза 1 — DX и базовое доверие

Цель: новый пользователь делает первый успешный `nano`-прогон менее чем за 15 минут; `doctor` зелёный; политики реально блокируют approve; UI без `unsafe-inline`.

| # | Задача | Статус | Критерий готовности |
|---|---|---|---|
| 1.1 | Engine split: `lifecycle.py`, `work_order.py`, `next.py`, `submit.py`, `tasks.py`, `status.py` | ✅ **Готово** (1.0.19–1.0.25) | `__init__.py` 127 строк, только ре-экспорты; публичный API сохранён |
| 1.2 | Разбить `factory/cli.py` на `factory/cli/commands/` | ✅ **Готово** (1.0.26) | 30 модулей; снимок CLI-поверхности и тест `--help` |
| 1.3 | Doctor INV-01..08 + проверка консистентности docs ↔ code + `--strict` | ✅ **Готово** (1.0.27) | `factory/invariants.py` с INV-01..08 и DOC-01/DOC-02; `--strict` повышает warnings до ошибок; `factory doctor --strict` → `DOCTOR OK`; 570 тестов зелёны |
| 1.4 | `factory quickstart` — интерактивный и `--mode --run-id --yes` | ✅ **Готово** (1.0.27) | `factory/cli/commands/quickstart.py` (28-я команда); интерактивный flow + `--mode --run-id --yes`; 3 теста в `tests/test_cli_layout.py` |
| 1.5 | Policy-as-code — реальная интеграция в `gate_approve` | ✅ **Готово** (1.0.28) | `factory/policies.py` + схема + пример; sandbox/allowlist; 10 тестов; required блокирует approve |
| 1.6 | SBOM на стадии `s6_security` | ✅ **Готово** (1.0.29) | Артефакт + схема + `validate_sbom()`; 2 способа в `docs/sbom.md`; 7 тестов |
| 1.7 | UI CSP — вынос JS/CSS, nonce, удаление `unsafe-inline` | ✅ **Готово** (1.0.30) | `app.js`, `styles.css` вынесены; nonce в CSP; `unsafe-inline` удалён из `script-src` |

### 3.2. Фаза 2 — расширение ценности

Цель: бэкап/восстановление прогонов, несколько аппрувов на гейт, дашборд всех прогонов, база знаний, импорт из GitHub Issues.

| # | Задача | Статус | Критерий готовности |
|---|---|---|---|
| 2.1 | Multi-approver gates — сверка `gates.py`, `required_approvals`, JTI, сброс после reject | ✅ **Готово** (1.0.31) | `approvers[]`, `required_approvals`, `approvals[]`, `rejections[]`, `PARTIAL` вердикт, режект перекрывает аппрувы, reset сохраняет attempts |
| 2.2 | Backup/Restore — подписанные бандлы | ✅ **Готово** (1.0.33) | `factory backup`, `factory restore`; проверка HMAC, `run_id`, цепочки; 11 тестов |
| 2.3 | Portfolio dashboard — `/api/portfolio` | ✅ **Готово** (v1.0.37) | Все прогоны; кэширование по mtime (TTL 10 с); фронтенд-сводка + панель надёжности p10 |
| 2.4 | Knowledge base — `index.jsonl`, поиск по lessons-learned | ✅ **Готово** (v1.0.38) | Поиск возвращает релевантные записи прошлых прогонов (`factory knowledge`) |
| 2.5 | Brownfield importer — GitHub Issues → `tasks/TASK-GH-NNN/` | ✅ **Готово** (v1.0.39) | Issue → task с `meta.json` и `deliverable.md`, идемпотентный реимпорт |

### 3.3. Фаза 3 — платформа

Цель: плагины, пининг конвейера, детерминированный replay, наблюдаемость, hosted runtime через docker-compose.

| # | Задача | Статус | Критерий готовности |
|---|---|---|---|
| 3.1 | Plugin system — загрузка из `~/.factory/plugins/` | ✅ **Готово** (v1.0.40) | Валидный плагин подхватывается; роли мержатся в pipeline; битый — fail-closed |
| 3.2 | Pipeline pinning — `factory.lock` с tree-sha256 | ✅ **Готово** (v1.0.42) | `factory lock generate|check`; doctor INV-09 (нет лока — чисто, дрейф — warning, `--strict-lock` — error, битый лок — error); CRLF-нормализация хешей |
| 3.3 | Deterministic replay — `ReplayExecutor` | ✅ **Готово** (v1.0.43) | Кассета шагов + `RecordingExecutor`/`ReplayExecutor` fail-closed; `--executor replay`, `--record-replay` |
| 3.4 | Observability — спаны, structured logging, `/health` | ✅ **Готово** (v1.0.44) | OTEL-совместимые спаны opt-in (`FACTORY_SPANS_PATH`/`--spans-path`); JSON-логгер со всеми `extra`-полями; `/health` без данных прогонов |
| 3.5 | Hosted runtime — docker-compose | ✅ **Готово** (v1.0.45) | Образ из пакета, UI публикуется только на 127.0.0.1, CLI-контур за профилем `cli`; bwrap-граница исполнителя остаётся на хосте (`docs/hosted-runtime.md`) |

### 3.4. Известный технический долг

- `factory/engine/gates.py` (662 строки) — мульти-аппрувер реализован (v1.0.31).
- `factory/verify/` (пакет, read-only аудит) и `factory/engine/verification.py` (запись VERIFY, live freshness-guards) целиком не дублируют друг друга — probe 2026-12-12: общих имён функций нет, импортов друг в друга нет, поведенческих расхождений не найдено. Дублируются только предикаты (выбор новейшего вердикта по субъекту, привязка по хэшам, вывод approvers гейта); консолидация отложена до следующей функциональной правки этой зоны, предполагаемый владелец общего предиката — `journal.in_verdict_scope`.
- `factory/ui/static/index.html` — inline JS/CSS вынесены в v1.0.30.
- `TECHNICAL.md` удалён; канонический документ — `TECHNICAL_README.md`.
- macOS arm64-пул GitHub Actions периодически не выдаёт runner и отменяет job через 15 минут. Текущий workaround — `macos-15-intel`; при изменении политики CI стоит пересмотреть.
- Защита `main` требует 1 approving review, но PR мержатся владельцем через `--admin`; формально ревью-гейт не выполняется.

---

## 4. Ближайший рекомендуемый шаг

**Все фазы плана (1–3, задачи 3.1–3.5) закрыты.** Задачи 3.1 (v1.0.40, плагины), 2.7 (v1.0.41, autonomy level), 3.2 (v1.0.42, pipeline pinning), 3.3 (v1.0.43, deterministic replay), 3.4 (v1.0.44, observability) и 3.5 (v1.0.45, hosted runtime docker-compose) завершены; локальный engine остаётся source of truth, hosted — только опция развёртывания (не SaaS).

Следующих задач в `HANDOFF.md` нет. Кандидаты вне плана — технический долг из §3.4: `TECHNICAL.md` удалён в пользу `TECHNICAL_README.md`. Запись про verify-дубль переформулирована по итогам probe (2026-12-12): консолидация предикатов отложена до следующей функциональной правки verification-зоны (см. §3.4).

---

## 5. Как проверить статус самостоятельно

```bash
cd autonomous-sw-factory

git status
git log --oneline -3
gh pr list --state open

pytest -q --timeout=180
ruff check factory/ tests/
factory doctor

gh run list --branch main --limit 1
```

Ожидаемо:

- рабочее дерево чистое;
- открытых PR нет;
- 1403 теста проходят, 4 скипаются (собрано 1407);
- `ruff` чист;
- `DOCTOR OK` (в CI; локально возможен только `root-helper hash mismatch`);
- последний CI-run на `main` — success (`52566613600`).

---

## 6. Ссылки

- План работ: `HANDOFF.md`
- История изменений: `CHANGELOG.md`
- Пользовательская документация: `README.md`
- Техническая документация: `TECHNICAL_README.md`
- Быстрый старт: `docs/quickstart.md`
- Последний релиз: https://github.com/DenisZakharov2/autonomous-sw-factory/releases/tag/v1.0.33
- Исходный план Audit4: внешняя папка `Audit4/` (не входит в репозиторий)
