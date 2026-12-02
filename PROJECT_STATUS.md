# PROJECT_STATUS — снимок состояния проекта

**Дата снимка:** 2026-12-02  
**Версия:** 1.0.29 (незакоммиченные изменения: задача 1.6 + синхронизация фикстур)  
**Коммит `main`:** `17df16f` (`feat: policy-as-code for gate approval (v1.0.28) (#8)`)  
**Последний релиз:** [v1.0.28 — Policy-as-code for gate approval](https://github.com/DenisZakharov2/autonomous-sw-factory/releases/tag/v1.0.28)  
**Состояние репозитория:** незакоммиченные изменения в рабочем дереве (задача 1.6 + sync script); PR и релиз v1.0.29 — после пуша.

> Это снимок «как есть» на указанную дату. Плановый документ — `HANDOFF.md`, история изменений — `CHANGELOG.md`.

---

## 1. Краткий итог

- **CLI split завершён:** монолитный `factory/cli.py` (1202 строки) разложен на пакет `factory/cli/` — `__init__.py` собирает парсер, `common.py` держит общие helper’ы, `commands/` содержит по модулю на каждый из 28 subcommand’ов (добавлен `quickstart`).
- **Поверхность CLI не изменилась:** те же 28 команд, флаги и обработчики; `python -m factory.cli` и entry point `factory.cli:main` работают как раньше.
- **Тесты:** 604/604 зелёные локально (включая задачу 1.6 + sync); CI — после пуша.
- **Последний релиз:** `v1.0.28`; тег запушен, GitHub Release опубликован. v1.0.29 — после пуша.
- **Что сделать дальше по плану:** задача 1.7 — UI CSP (вынос JS/CSS, nonce, удаление `unsafe-inline`).

---

## 2. Что сделано

### 2.1. CLI split (завершён)

| Модуль | Строк | Содержимое |
|---|---:|---|
| `factory/cli/__init__.py` | 116 | Сборка парсера из `COMMANDS`, `main()`, обработка ошибок, ре-экспорты старого API |
| `factory/cli/__main__.py` | 9 | `python -m factory.cli` |
| `factory/cli/common.py` | 127 | `_print_json`, `_runs_root`, `add_executor_arguments`, `_build_executor` |
| `factory/cli/commands/` | ~1300 | 28 модулей: `doctor`, `setup-executor`, `init`, `status`, `next`, `run`, `eval`, `compare`, `usage`, `submit`, `artifact`, `task`, `gate`, `approval-token`, `stage`, `veto`, `verify`, `sign`, `log`, `quarantine`, `trace`, `metrics`, `artifacts`, `models`, `index`, `budget`, `ui`, `quickstart` |

Что проверено:

- каждый модуль экспортирует `register(sub)` и `cmd_<name>`; список `COMMANDS` задаёт порядок `factory --help`;
- снимок CLI-поверхности (`tests/snapshots/cli_surface.json`) фиксирует команды, флаги, позиционные аргументы и обработчики;
- `factory --help` и `factory <cmd> --help` проходят для всех 27 команд;
- `python -m factory.cli --version` → `factory 1.0.26`;
- собранный wheel содержит `factory/cli/` и не содержит старого `factory/cli.py`;
- sdist включает `tests/snapshots/*.json` (исправление `MANIFEST.in`).

### 2.2. Последние версии (по CHANGELOG)

| Версия | Что вошло |
|---|---|
| **1.0.26** | CLI split: `factory/cli/` + 28 модулей команд (включая `quickstart`); снимок CLI-поверхности; `MANIFEST.in` для sdist |
| **1.0.25** | `status.py`; `__init__.py` стал чистой витриной; CI macOS переведён на `macos-15-intel` |
| **1.0.24** | `tasks.py`; `next.py` переведён на прямой импорт `.tasks` |
| **1.0.23** | Исправление `reject_task`: `max_attempts=0` больше не считается «не задано» |
| **1.0.22** | `submit.py`; ре-экспорты публичного API; тесты layout |
| **1.0.21** | `next.py`; исправлен вызов пропатченного `_next_action` через namespace пакета |
| **1.0.20** | `work_order.py` |

### 2.3. Базовые возможности проекта

- **Процесс:** 13 стадий от `s_in`/`s00_intake` до `s9_learn`, 22 ролевые карты, 4 режима (`nano`, `standard`, `enterprise`, `brownfield`), 39 шаблонов и 14 схем.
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
| Локальный pytest | **604/604 passed**, 2026-12-02 |
| Pytest из распакованного sdist | **604/604 passed** (после сборки v1.0.29) |
| Ruff | `ruff check factory/ tests/` — чисто |
| Doctor | `factory doctor` → `DOCTOR OK` |
| CI на PR #6 | run [46522517669](https://github.com/DenisZakharov2/autonomous-sw-factory/actions/runs/46522517669) — success, 13/13 |
| CI на `main` | run [46524013765](https://github.com/DenisZakharov2/autonomous-sw-factory/actions/runs/46524013765) — success, 13/13 |
| Открытые PR | 0 |
| Рабочее дерево | незакоммиченные изменения (задача 1.6 + sync script); `main` синхронизирован с `origin/main` |

---

## 3. Что осталось сделать

### 3.1. Фаза 1 — DX и базовое доверие

Цель: новый пользователь делает первый успешный `nano`-прогон менее чем за 15 минут; `doctor` зелёный; политики реально блокируют approve; UI без `unsafe-inline`.

| # | Задача | Статус | Критерий готовности |
|---|---|---|---|
| 1.1 | Engine split: `lifecycle.py`, `work_order.py`, `next.py`, `submit.py`, `tasks.py`, `status.py` | ✅ **Готово** (1.0.19–1.0.25) | `__init__.py` 127 строк, только ре-экспорты; публичный API сохранён |
| 1.2 | Разбить `factory/cli.py` на `factory/cli/commands/` | ✅ **Готово** (1.0.26) | 27 модулей; снимок CLI-поверхности и тест `--help` |
| 1.3 | Doctor INV-01..08 + проверка консистентности docs ↔ code + `--strict` | ✅ **Готово** (1.0.27) | `factory/invariants.py` с INV-01..08 и DOC-01/DOC-02; `--strict` повышает warnings до ошибок; `factory doctor --strict` → `DOCTOR OK`; 570 тестов зелёны |
| 1.4 | `factory quickstart` — интерактивный и `--mode --run-id --yes` | ✅ **Готово** (1.0.27) | `factory/cli/commands/quickstart.py` (28-я команда); интерактивный flow + `--mode --run-id --yes`; 3 теста в `tests/test_cli_layout.py` |
| 1.5 | Policy-as-code — реальная интеграция в `gate_approve` | ✅ **Готово** (1.0.28) | `factory/policies.py` + схема + пример; sandbox/allowlist; 10 тестов; required блокирует approve |
| 1.6 | SBOM на стадии `s6_security` | ✅ **Готово** (1.0.29, незакоммичено) | Артефакт + схема + `validate_sbom()`; 2 способа в `docs/sbom.md`; 7 тестов |
| 1.7 | UI CSP — вынос JS/CSS, nonce, удаление `unsafe-inline` | ⏳ Не начато | Тест наличия nonce; `unsafe-inline` отсутствует в CSP |

### 3.2. Фаза 2 — расширение ценности

Цель: бэкап/восстановление прогонов, несколько аппрувов на гейт, дашборд всех прогонов, база знаний, импорт из GitHub Issues.

| # | Задача | Статус | Критерий готовности |
|---|---|---|---|
| 2.1 | Multi-approver gates — сверка `gates.py`, `required_approvals`, JTI, сброс после reject | ⏳ Не начато | 1 из 2 → pending; 2 из 2 → approved; повторный approve → error |
| 2.2 | Backup/Restore — подписанные бандлы | ⏳ Не начато | `factory backup`, `factory restore`; проверка HMAC и `run_id` |
| 2.3 | Portfolio dashboard — `/api/portfolio` | ⏳ Не начато | Все прогоны; кэширование по mtime |
| 2.4 | Knowledge base — `index.jsonl`, поиск по lessons-learned | ⏳ Не начато | Поиск возвращает релевантные записи прошлых прогонов |
| 2.5 | Brownfield importer — GitHub Issues → `tasks/TASK-GH-NNN/` | ⏳ Не начато | Issue → task с `meta.json` и `deliverable.md` |

### 3.3. Фаза 3 — платформа

Цель: плагины, пининг конвейера, детерминированный replay, наблюдаемость, hosted runtime через docker-compose.

| # | Задача | Статус | Критерий готовности |
|---|---|---|---|
| 3.1 | Plugin system — загрузка из `~/.factory/plugins/` | ⏳ Не начато | Валидный плагин подхватывается; роли мержатся в pipeline |
| 3.2 | Pipeline pinning — `factory.lock` с tree-sha256 | ⏳ Не начато | Расхождение → warning; `--strict-lock` → error |
| 3.3 | Deterministic replay — `ReplayExecutor` | ⏳ Не начато | Реплей с фиксированными ответами модели |
| 3.4 | Observability — спаны, structured logging, `/health` | ⏳ Не начато | OpenTelemetry-совместимые атрибуты; `/health` отвечает |
| 3.5 | Hosted runtime — docker-compose | ⏳ Не начато | Запуск без bwrap/Linux; локальный engine остаётся source of truth |

### 3.4. Известный технический долг

- `factory/engine/gates.py` (662 строки) требует сверки со стейт-машиной мульти-аппрувера — задача 2.1.
- `factory/verify.py` и `factory/engine/verification.py` дублируют логику; source of truth не зафиксирован — нужна отдельная задача.
- `factory/ui/static/index.html` содержит 2636 строк inline JS/CSS и CSP с `unsafe-inline` — задача 1.7.
- `TECHNICAL.md` и `TECHNICAL_README.md` — дубликаты с разными датами; стоит решить, какой из них канонический.
- macOS arm64-пул GitHub Actions периодически не выдаёт runner и отменяет job через 15 минут. Текущий workaround — `macos-15-intel`; при изменении политики CI стоит пересмотреть.
- Защита `main` требует 1 approving review, но PR мержатся владельцем через `--admin`; формально ревью-гейт не выполняется.

---

## 4. Ближайший рекомендуемый шаг

**Задача 1.7 — UI CSP: вынос JS/CSS, nonce, удаление `unsafe-inline`.**

Задачи 1.1–1.6 завершены (1.6 — в незакоммиченном дереве, версия 1.0.29). Это последняя задача Фазы 1.

Порядок работы:

1. Создать ветку `feat/ui-csp`.
2. Вынести весь inline JS из `factory/ui/static/index.html` в `app.js`, CSS — в `styles.css`; отдать их через `/static/`.
3. Сервер генерирует nonce на каждый ответ `/` и подставляет его в `<script nonce="...">` и в `Content-Security-Policy: script-src 'nonce-...'`; удалить `unsafe-inline` из `script-src`.
4. Тесты: ответ `/` содержит nonce, CSP не содержит `unsafe-inline`, статические файлы отдаются, все панели работают (ручной чеклист).
5. Прогнать `pytest`, `ruff check factory/ tests/`, `factory doctor`.
6. Обновить `CHANGELOG.md`, `HANDOFF.md`, `PROJECT_STATUS.md`, поднять версию до `1.0.30`.
7. Отдельный PR → зелёный CI → squash-merge → тег и GitHub Release.

После 1.7 Фаза 1 закрыта; дальше — Фаза 2 (multi-approver, backup/restore, portfolio).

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

- рабочее дерево чистое (кроме `PROJECT_STATUS.md`, пока он не закоммичен);
- открытых PR нет;
- 570 тестов проходят;
- `ruff` чист;
- `DOCTOR OK`;
- последний CI-run на `main` — success.

---

## 6. Ссылки

- План работ: `HANDOFF.md`
- История изменений: `CHANGELOG.md`
- Пользовательская документация: `README.md`
- Техническая документация: `TECHNICAL_README.md`
- Быстрый старт: `docs/quickstart.md`
- Последний релиз: https://github.com/DenisZakharov2/autonomous-sw-factory/releases/tag/v1.0.28
- Исходный план Audit4: внешняя папка `Audit4/` (не входит в репозиторий)
