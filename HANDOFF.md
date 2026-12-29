# Handoff — план работ и развития Autonomous Software Factory

**Версия репозитория:** 1.3.4
**Статус:** актуальный план разработки (Фаза 1 завершена: задачи 1.1–1.7; Фаза 2: задачи 2.1–2.7; Фаза 3: задачи 3.1–3.5; все три фазы закрыты)  
**Авторы:** пользователь + Hermes Agent (совместно, без подрядчиков)  
**Режим:** не торопимся, но системно и постоянно

---

## 1. Что этот документ

Единственный источник правды о том, что мы делаем дальше с репозиторием
`autonomous-sw-factory`. Заменяет все внутренние промты, сессионные заметки и
временные handoff-файлы, которые удалены из репозитория.

В репозитории на GitHub должно оставаться только:
- `README.md` — пользовательская документация (что это, как установить, быстрый старт)
- `TECHNICAL_README.md` — техническая документация (архитектура, внутренности, API)
- `HANDOFF.md` (этот файл) — наш план работ и развития
- Остальной продуктовый код и документация

Все внутренние промты, сессионные логи и промежуточные handoff-файлы удалены.

---

## 2. Позиционирование (ответ на «а зачем еще одна фабрика?»)

Мы не соревнуемся с Claude Code, Cursor, Copilot и им подобными. Мы создаём
**слой для работы в этих программах**, который напоминает реальный отдел
разработки софта:

- у каждого «сотрудника» (роли) свои карточки, шаблоны артефактов, зоны ответственности;
- есть гейты, на которых человек принимает решение (dual control);
- каждый артефакт имеет версию, владельца и прослеживаемость;
- журнал событий хеш-цепью, состояние заякорено в `state.json`;
- песочница, изоляция секретов, проверка подлинности через HMAC/JTI.

Корневое обещание не меняется: **человек принимает решения, система обеспечивает проверяемость и границы**.

---

## 3. Текущее состояние (v1.3.4)

| Компонент | Состояние | Замечание |
|-----------|-----------|-----------|
| `factory/engine/__init__.py` | Был 1244 строки монолит, теперь 127 | `init_run` → `lifecycle.py` (v1.0.19); work_order-функции → `work_order.py` (v1.0.20); next-функции → `next.py` (v1.0.21); submit-функции → `submit.py` (v1.0.22); task-функции → `tasks.py` (v1.0.24); status-функции → `status.py` (v1.0.25) | Engine split завершён |
| `factory/engine/lifecycle.py` | Новый файл (v1.0.19) | `_archive_existing`, `init_run` | Есть |
| `factory/engine/work_order.py` | Новый файл (v1.0.20) | `_check_stage_artifact_owners`, `_task_entries`, `_pending_artifacts`, `_next_role`, `_task_work_order`, `_stage_work_order` | Есть |
| `factory/engine/next.py` | Новый файл (v1.0.21) | `_blocked_reason`, `_blocked_work_order`, `_next_action`, `next_action` | Есть |
| `factory/engine/submit.py` | Новый файл (v1.0.22) | `submit_work`, `_declared_for_path`, `artifact_rerecord` | Есть |
| `factory/engine/tasks.py` | Новый файл (v1.0.24) | `import_plan`, `task_claim`, `task_submit`, `task_accept`, `task_reject` | Есть |
| `factory/engine/status.py` | Новый файл (v1.0.25) | `status_summary`, `model_for` | Есть |
| `factory/cli/` | Пакет: `__init__.py` + `common.py` + 28 модулей в `commands/` | Задача 1.2 выполнена в v1.0.26; `quickstart.py` добавлен в v1.0.27; `factory/cli.py` удалён, `python -m factory.cli` сохранён | Готово |
| `factory/invariants.py` | Новый файл (v1.0.27) | INV-01..08 + DOC-01/DOC-02 + `check_invariants()`/`docs_consistency_errors()` | Готово |
| `factory/policies.py` | Новый файл (v1.0.28) | Загрузка/валидация политик, `command` через host_verify sandbox, `required_sections` через `check_sections` | Готово |
| `factory/schemas/sbom.schema.json` | Новый файл (v1.0.29) | CycloneDX 1.4/1.5/1.6, обязательные `bomFormat`/`specVersion`/`components` | Готово |
| `scripts/sync_nano_fixture.py` | Новый файл (v1.0.29) | Синхронизация `examples/nano-todo` ↔ `factory/runtime/fixtures/nano`, `--check`/`--fix` | Готово |
| `factory/ui/static/index.html` | 2636 строк inline JS + CSS | CSP содержит `unsafe-inline` | Готово (v1.0.30) |
| `factory/engine/gates.py` | Есть | Мульти-аппрувер + rework-цикл без обхода эскалации | **Готово (v1.0.32)** |
| `factory/verify/` (пакет) vs `factory/engine/verification.py` | Предикатное дублирование (probe 2026-12-12) | Целиком не дублируют: пакет — read-only аудит, verification.py — запись VERIFY и live freshness-guards; общих имён функций нет, импортов друг в друга нет, поведенческих расхождений probe не нашёл. Дублируются предикаты: выбор новейшего VERIFY по (stage, task) — 4 реализации при общем `journal.in_verdict_scope`; привязка по хэшам артефактов — 5 вариаций; вывод approvers гейта — 2 копии (`gates.py`, `verify/core.py`) | Отложено осознанно: консолидировать при следующей функциональной правке verification-зоны; предполагаемый владелец общего предиката — `journal.py` |
| `factory/mcp_server.py` | Новый файл (v1.2.0), укреплён в v1.2.1 | Read-only MCP-сервер (stdio, JSON-RPC 2.0, stdlib): `factory_doctor`, `factory_status`, `factory_next`, `factory_verify`, `factory_reliability_check`; мутирующие операции не выставляются; в v1.2.1 — `runs_root` в границах `--runs-root`, строгий `arguments`, санитизация ошибок, лимит строки 1 MiB; `docs/mcp.md`, `tests/test_mcp_server.py`, `tests/test_v121_mcp_hardening.py` | Готово |
| `scripts/check_text_hygiene.py` | Новый файл (v1.2.0), расширен в v1.2.1 | Проверка stray CJK/Devanagari/Arabic, смешанных кириллическо-латинских токенов, битых относительных Markdown-ссылок и версии в VERSION/README/README.en/PROJECT_STATUS/HANDOFF; шаг в CI lint; `tests/test_text_hygiene.py` | Готово |
| Тесты | 1403 passed, 4 skipped (1407 collected, v1.3.4) | Полный локальный прогон 2026-12-29; CI на `main` (run `52566613600`) — зелёный | Актуально |
| Аудит v1.3.4 (Medium, 49 находок) | Закрыт волнами 1–3 (PR #52, #53, #54) | 49 Medium: Wave 1 — `d6905a3` (PR1), Wave 2 — `363a3c4` (PR2), Wave 3 — `d1bbb97` (PR3); регрессии `tests/test_audit_batches_wave1.py` … `wave3.py`; остаток Low/Nit — cleanup-волна | Готово |
| Независимый code review батчей 1–5 | Закрыт (78 находок, v1.3.0) | SEC-01..13, ENG-01..16, RUN-01..16, STA-01..18, OPS-01..15; `tests/test_audit_phase1.py`, `tests/test_audit_batch4.py`, `tests/test_audit_batch5.py` | Готово |
| Повторный code review v1.3.0 (39 находок) | Закрыт волнами 1–4 (v1.3.2) | 31 пункт `RUN2/SEC2/ENG2/STA2/OPS2`; `tests/test_audit_v131.py` (34 теста); staging promote применяет только реальные изменения staging (snapshot-дельта) и переносит удаления в rollback | Готово |
| Пост-аудит исправления v1.3.2 | Закрыты (v1.3.3) | `POST-01`..`POST-04`: go-флаги в `host_verify`, stage-level VETO/reset для task-вердиктов, MCP symlink-loop, resolved prompt read-only и help `--gate`; `tests/test_audit_v131.py` (36 тестов) | Готово |
| Полный code review v1.3.3 (48 находок) | Закрыт волнами 1–5 (v1.3.4) | `ISO/SBX/GRD/QRN/PRX/VER/STA/ART/JRN/POL/PLG/TRC/GAT/BKP/PTH/CFG/MCP/STG/RPL/LOOP/WT/HV/ADP/UI/GHI/EVL/REL/RAG/OPS/PIN/PRM/BRG/SUB/COR` — 48 пунктов; регрессии в `tests/test_audit_v133.py`, `tests/test_audit_wave2.py` — `tests/test_audit_wave5.py` | Готово |
| JTI-токены для гейтов | Внедрены | `FACTORY_APPROVAL_KEY` required, spent JTI store | Есть |
| Credential proxy | Есть | E2E интеграционные тесты созданы | Есть |

---

## 4. План работ (три фазы)

### Фаза 1 — DX и базовое доверие (месяцы 1–2)

Цель: новый пользователь делает первый успешный прогон `nano` менее чем за 15 минут; `doctor` зелёный; политики реально блокируют approve; UI без `unsafe-inline`.

| # | Задача | Источник | Критерии готовности |
|---|--------|----------|---------------------|
| 1.1 | Разбить `factory/engine/__init__.py` на `lifecycle.py`, `work_order.py`, `next.py`, `submit.py`, `tasks.py`, `status.py` | Аудит раздел 1, `03_engine_split_patch_plan.md` | **Готово.** `lifecycle.py` (v1.0.19) + `work_order.py` (v1.0.20) + `next.py` (v1.0.21) + `submit.py` (v1.0.22) + `tasks.py` (v1.0.24) + `status.py` (v1.0.25) созданы; `__init__.py` 127 строк, содержит только ре-экспорты, публичный API сохранён. |
| 1.2 | Разбить `factory/cli.py` на `factory/cli/commands/` | Аудит раздел 2, CODE_REVIEW P1 | **Готово (v1.0.26).** `factory/cli.py` (1202 строки) → пакет `factory/cli/` с `common.py` и 27 модулями в `commands/`; каждый subcommand владеет парсером и обработчиком; `python -m factory.cli` и entry point сохранены; снимок CLI-поверхности и тест `--help` добавлены. |
| 1.3 | Doctor INV-01..08 + проверка консистентности docs ↔ code + `--strict` | Аудит раздел 3, CODE_REVIEW P1, стратегия фаза 1 | **Готово (v1.0.27).** `factory/invariants.py` с INV-01..08 и DOC-01/DOC-02; `factory doctor --strict` повышает warnings до ошибок; ID инварианта в сообщениях; `tests/test_invariants.py` (включая удаление роли); чистое дерево → `DOCTOR OK`. |
| 1.4 | `factory quickstart` — интерактивный + `--mode --run-id --yes` | DEVELOPMENT_BACKLOG P0-04, стратегия направление A | **Готово (v1.0.27).** `factory/cli/commands/quickstart.py` (28-я команда); интерактивный flow (mode/run_id/sandbox) и non-interactive `--mode --run-id --yes`; валидация run_id с повтором; 3 теста в `tests/test_cli_layout.py`; снимок CLI обновлён. |
| 1.5 | Policy-as-code — реальная интеграция в `gate_approve` | Аудит раздел 9, `04_policy_as_code.md`, стратегия направление B | **Готово (v1.0.28).** `factory/policies.py` + `policies.schema.json` + `policies.example.yaml`; required-политика блокирует approve, optional — в evidence; переиспользован sandbox и allowlist `verify_commands`; `tests/test_policies.py` (10 тестов); doctor validates конфиг. |
| 1.6 | SBOM на стадии `s6_security` | Аудит раздел 10, стратегия направление B | **Готово (v1.0.29).** `sbom` в реестре и в `s6_security`; CycloneDX-схема (15-я) + `validate_sbom()`; `docs/sbom.md` с `cyclonedx-py` и `syft`; `tests/test_sbom.py` (7 тестов). Синхронизация фикстур `examples/nano-todo` ↔ `factory/runtime/fixtures/nano`: скрипт `scripts/sync_nano_fixture.py` с `--check`/`--fix`, CI-job; `sbom.cdx.json` добавлен в обе фикстуры. |
| 1.7 | UI CSP — вынос JS/CSS, nonce, удаление `unsafe-inline` | Аудит раздел 4, `06_remaining_sections_details.md` | **Готово (v1.0.30).** `app.js`, `styles.css` вынесены; nonce в CSP; `unsafe-inline` удалён из `script-src`. |

### Фаза 2 — Расширение ценности (месяцы 3–4)

Цель: можно бэкапить/восстанавливать запуски, несколько аппрувов на гейт, дашборд всех прогонов, база знаний, импорт из GitHub Issues.

| # | Задача | Источник | Критерии готовности |
|---|--------|----------|---------------------|
| 2.1 | Multi-approver gates — сверка с `gates.py`, `required_approvals`, JTI, сброс после reject | Аудит раздел 15, `02_multi_approver_state_machine.md`, стратегия фаза 2 | **Готово (v1.0.31).** `approvers[]`, `required_approvals`, `approvals[]`, `rejections[]`, `PARTIAL` вердикт, режект перекрывает аппрувы, reset сохраняет attempts. Rework-цикл исправлен в v1.0.32. |
| 2.2 | Backup/Restore — подписанные бандлы по спецификации | Аудит раздел 14, `05_backup_restore.md`, стратегия направление D | **Готово (v1.0.33).** `factory backup`/`factory restore`, `manifest.json` + `signature` + `payload.tar.gz`, HMAC по манифесту и sha256 payload, проверка `run_id` и цепочки, исключение секретов и symlinks, `--force` архивирует прежний прогон; `docs/backup-restore.md`, 11 тестов. |
| 2.3 | Portfolio dashboard — эндпоинт `/api/portfolio` | Аудит раздел 11, стратегия направление C | **Готово (v1.0.37).** Бэкенд (`portfolio_summary`: строки прогонов со статусом active/complete/blocked, токены/USD, summary; кеш TTL 10 с + сигнатура по mtime, ETag; тесты пустого/многопрогонного root) существовал; в v1.0.37 добавлены фронтенд-сводка портфеля и blocked-бейдж в списке прогонов, а также панель p10 «Надёжность» (reliability+budget в run payload через `_cached`) из пакета future-patches. |
| 2.4 | Knowledge base — индекс `index.jsonl`, поиск по прошлым lessons-learned | Аудит раздел 12, стратегия направление C | **Готово (v1.0.38).** `factory/knowledge.py`: буллеты `lessons-learned.md` всех прогонов (`worked`/`improve`) → `index.jsonl` в кэше (`~/.cache/factory/knowledge/`), BM25-поиск переиспользует `factory/retrieval.py`; CLI `factory knowledge build|search [--json]` (автосборка индекса при отсутствии); `docs/knowledge-base.md`; подача в промпт ролей — отдельная задача поверх индекса. |
| 2.5 | Brownfield importer — импорт из GitHub Issues в `tasks/TASK-GH-NNN/` | Аудит раздел 13, стратегия направление C | **Готово (v1.0.39).** `factory/gh_import.py` + `factory task import-issues` (`--from-file`|`--repo` взаимоисключающе): issue → `TASK-GH-NNN` через `_import_plan_state`, `meta.json` + deliverable-скелет, идемпотентный реимпорт, пропуски с причинами; только brownfield; `docs/brownfield-importer.md`. |
| 2.6 | Reliability & budget в work order — `factory reliability check`, блоки `budget`/`reliability`/`recovery` в `factory next`, `factory acceptance status`, скилл `reliability-autonomy` в `skills/verified/` | Независимый аудит 2026-12-09 (`SW-Factory-Code-Review-and-Reliability-Skill.md`, proposals 01–05) | **Готово (v1.0.35).** Read-only проверка цепочки/якоря/артефактов/deliverable/бюджета (16-я схема `reliability-check.schema.json`); `remaining_pct` минимумом по измеренным размерностям, `budget_low` < 15%, неизмеренное — `null`; acceptance-статус производный от `acceptance.md`. Отклонения аудитора (авто-recover в обход human reset, счётчик в `next`, прогноз стоимости, `parallel_group`, marketplace) — с обоснованием в `docs/reliability-autonomy.md`. |
| 2.7 | Autonomy level (design) — attempt-множитель `strict/balanced/aggressive` в `reject_task`/`gate_reject` | Независимый аудит 2026-12-09, proposal 01 | **Готово (v1.0.41).** Противоречивые числа аудитора сведены в множитель от заданной базы: `strict` ×1 (по умолчанию, прежнее поведение), `balanced` ×2, `aggressive` ×3 только в `nano`. Уровень замораживается в `state.json` при `factory init --autonomy-level` (поле опционально в схеме — старые прогоны читаются как `strict`) и применяется в обоих энфорсерах attempt-лимитов (`reject_task`, `gate_reject` поверх min(stage, veto-cap)); гейты, аппруверы и `blocked` не меняются — авто-recover из эскалации по-прежнему отклонён. `factory budget --run-id` показывает уровень и множитель, blocked work order цитирует эффективное значение в `recovery.max_attempts`. |

### Фаза 3 — Платформа (месяцы 5–6+)

Цель: плагины, пининг конвейера, детерминистичный реплей, наблюдаемость, hosted runtime (docker-compose, не SaaS).

| # | Задача | Источник | Критерии готовности |
|---|--------|----------|---------------------|
| 3.1 | Plugin system — загрузка из `~/.factory/plugins/` | Аудит раздел 6, `01_plugin_loader.md`, стратегия фаза 3 | **Готово (v1.0.40).** `factory/plugins.py`: `plugin.yaml` (схема `plugin.schema.json`, 17-я) + карточки ролей мержатся в `load_pipeline` (режимы, `*`-разворот enterprise, stage_roles overrides); fail-closed на схеме/дублях/путях вне каталога; fingerprint в кеше; doctor INV-05 знает плагинные роли; `docs/plugins.md`. Плагины — данные, код не исполняется. |
| 3.2 | Pipeline pinning — `factory.lock` с tree-sha256 | Аудит раздел 16, стратегия направление D | **Готово (v1.0.42).** `factory/pinning.py`: per-file sha256 (CRLF→LF, симлинки запрещены) по `pipeline.yaml`, `artifacts.yaml`, `budget.yaml`, `models.yaml`, `roles/`, `templates/`, `schemas/` + tree-sha256; схема `factory-lock.schema.json` (18-я). CLI `factory lock generate|check [--lock PATH]`; doctor INV-09: нет лока — чисто, расхождение — warning, битый лок — error, `factory doctor --strict-lock` повышает расхождение до ошибки. Лок не коммитится в этот репозиторий (артефакт оператора); `docs/pinning.md`. |
| 3.3 | Deterministic replay — `ReplayExecutor` | Аудит раздел 18, стратегия направление D | **Готово (v1.0.43).** `factory/runtime/replay.py`: кассета шагов (идентичность work order + результат + дельта файлов staging/run областей по содержимому, схема 19-я); `RecordingExecutor` пишет кассету после каждого шага, `ReplayExecutor` проигрывает её fail-closed (mismatch/битый хеш/защищённый путь/исчерпание — `RuntimeFailure`). CLI: `--executor replay --replay-from`, `--record-replay` для любого живого исполнителя. Граница: тот же run-id, последовательные прогоны; `docs/replay.md`. |
| 3.4 | Observability — спаны на ключевые операции, structured logging, health endpoint | Аудит раздел 17, стратегия направление D | **Готово (v1.0.44).** `factory/observability.py`: OTEL-совместимые спаны (`factory.run_loop` на всех выходах цикла + `factory.executor.execute` на вызов, parent-связь, плоские атрибуты, JSONL через `write_bytes_nofollow`, симлинк отклоняется); включён opt-in — `FACTORY_SPANS_PATH`/`--spans-path`, без него прогон не меняется; спаны — не события журнала. `JsonFormatter` несёт все `extra`-поля (`FACTORY_LOG_FORMAT=json`); UI `GET /health` без данных прогонов. Граница: worktree-вызовы `--parallel-tasks` не покрыты; `docs/observability.md`. |
| 3.5 | Hosted runtime option — docker-compose | Стратегия направление A | **Готово (v1.0.45).** `Dockerfile` (образ из пакета, non-root `factory`, healthcheck `/health`) + `docker-compose.yml`: UI публикуется только на `127.0.0.1` хоста, тома runs/spans/cassettes, CLI-контур за профилем `cli`, секреты только env-пробросом. Граница: контейнер заменяет развёртывание, не bwrap-граница исполнителя — живые исполнители и credential proxy остаются на хосте; `docs/hosted-runtime.md`, 7 тестов. Запуск без bwrap/Linux; локальный engine остаётся source of truth |

---

## 5. Метрики успеха (из DEVELOPMENT_STRATEGY.md)

| Метрика | Цель |
|---------|------|
| Time to first successful `nano` run | < 15 минут для нового пользователя |
| % прогонов, дошедших до s9 | Рост |
| Количество внешних contributors / custom roles | Рост |
| Security incidents / bypass reports | 0 |
| Жалобы «слишком сложно» | Снижение |

---

## 6. Риски и митигации

1. **Размытие фокуса.** Много фич убьют простоту `nano`.  
   *Митигация:* `nano` остаётся sacred, новые фичи — optional / advanced.
2. **Сложность hosted runtime.**  
   *Митигация:* начинать с docker-compose, не с full SaaS.
3. **Конкуренция с Claude/Cursor.**  
   *Митигация:* мы не конкурируем — мы слой *над* любым AI coding tool, похожий на реальный отдел разработки с теми же артефактами у каждого сотрудника.

---

## 7. Правила работы в репозитории

- Каждая задача — отдельный PR с обновлением раздела `IMPLEMENTATION_GUIDE.md` (статус Done/Partial).
- `factory doctor` должен быть зелёным на каждом шаге.
- Нет коммитов в `main` без гейта `gate_s7`.
- Внутренние промты и сессионные заметки не хранятся в репозитории. Только этот HANDOFF.md.
- Техническая документация отделена от пользовательского `README.md` — см. `TECHNICAL_README.md`.

---

## 8. Что удалено из репозитория

- `NEXT_SESSION_PROMPT.md` — внутренний сессионный промт
- `docs/audit/` — все исторические handoff- и фикс-планы предыдущих циклов
- Любые другие промежуточные промты и заметки

Остался только этот `HANDOFF.md` как единственный план работ.
