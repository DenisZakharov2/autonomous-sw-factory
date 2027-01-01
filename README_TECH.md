# Autonomous Software Factory — техническая документация (README_TECH)

[![CI](https://github.com/DenisZakharov2/autonomous-sw-factory/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/DenisZakharov2/autonomous-sw-factory/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-1.3.5-blue.svg)](https://github.com/DenisZakharov2/autonomous-sw-factory/releases/tag/v1.3.5)

[Обзор для пользователей: README.md](README.md) · [English README](README.en.md) · [Лицензия](LICENSE) · [Пример прогона](examples/nano-todo/) · [Архитектурный обзор (EN)](TECHNICAL_README.md) · [Быстрый старт](docs/quickstart.md) · [Backup и restore](docs/backup-restore.md)

**Версия 1.3.5.**

Этот файл содержит полную техническую версию основного `README.md` для разработчиков, инженеров по безопасности, интеграторов и пользователей CLI/Docker. Простой гайд для не-программистов вынесен в [README.md](README.md).

## Что это такое (техническая суть)

**Autonomous Software Factory** — набор инструментов, схем, ролевых карточек и правил, который превращает разработку с участием LLM-агентов в проверяемый пошаговый процесс: интервью, техническое задание, архитектура, сборка, приёмка, безопасность, релиз, документация и выводы.

На каждом этапе есть документ, который сдаётся и проверяется детерминированным верификатором (`factory verify`), и явное решение (`factory gate approve`) — продолжить или вернуть на доработку. **Код пишет LLM-модель, Фабрика контролирует процесс.**

## Как это работает — обычное начало

Если у вас есть идея, но ещё нет готового кода, начинайте с режима **nano** — самого простого способа понять, как всё работает, на живом примере.

Схема обычного прогона:

```mermaid
graph LR
    A[1. Цель проекта<br/><br/><b>Человек</b>]
    B[2. Интервью<br/><br/><b>Фабрика</b>]
    C[3. Видение продукта<br/><b>Фабрика</b>]
    D[4. Требования и приёмка<br/><b>Фабрика</b>]
    E[5. Проверка инструментов<br/><b>Фабрика</b>]
    F[6. Архитектура<br/><br/><b>Фабрика</b>]
    G[7. План задач<br/><br/><b>Фабрика</b>]
    H[8. Написание кода<br/><b>Фабрика</b>]
    I[9. Приёмка работы<br/><b>Человек</b>]
    J[10. Проверка безопасности<br/><b>Фабрика</b>]
    K[11. Релиз<br/><br/><b>Фабрика</b>]
    L[12. Документация<br/><b>Фабрика</b>]
    M[13. Итоги и уроки<br/><b>Фабрика</b>]

    A --> B --> C --> D --> E --> F --> G --> H --> I --> J --> K --> L --> M

    classDef human fill:#fff3e0,stroke:#e65100,stroke-width:2px,color:#7a3b00;
    classDef factory fill:#e1f5fe,stroke:#01579b,stroke-width:2px,color:#000000;
    linkStyle default stroke:#546e7a,stroke-width:2px;

    class A,I human;
    class B,C,D,E,F,G,H,J,K,L,M factory;
```

На каждом этапе Фабрика выдаёт задание: какие документы заполнить, кто проверяет и какой командой этап закрывается. Человек или исполнитель заполняют шаблоны, сдают их, независимый верификатор выносит вердикт PASS или FAIL.

## Если проект уже существует — режим brownfield

Если у вас есть уже работающий код, который нужно доработать, используйте режим **brownfield**. Фабрика не перезаписывает существующий код с нуля — она делает бэкап, проверяет, что из бэкапа можно восстановить проект, аудитирует существующий код, и только потом вносит точечные изменения.

Схема работы в режиме brownfield:

```mermaid
graph LR
    A[1. Резервная копия<br/><b>Фабрика</b>]
    B[2. Проверка восстановления<br/><b>Фабрика</b>]
    C[3. Человек принимает копию<br/><b>Человек</b>]
    D[4. Проверка кода<br/><br/><b>Фабрика</b>]
    E[5. Задачи из GitHub<br/><br/><b>Фабрика</b>]
    F[6. Обычные этапы<br/><br/><b>Фабрика</b>]

    A --> B --> C --> D --> E --> F

    classDef human fill:#fff3e0,stroke:#e65100,stroke-width:2px,color:#7a3b00;
    classDef factory fill:#e1f5fe,stroke:#01579b,stroke-width:2px,color:#000000;
    linkStyle default stroke:#546e7a,stroke-width:2px;

    class C human;
    class A,B,D,E,F factory;
```

Требования к brownfield:
- Папка должна быть git-репозиторием.
- Перед любыми изменениями делается подписанный бэкап и проверяется, что из него можно восстановить проект.

## Установка и быстрый старт (минимально)

```bash
# 1. Поставить и проверить окружение
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
factory doctor

# 2. Создать прогон и получить первое задание
factory init --run-id demo-01 --mode nano --idea "CLI todo без зависимостей"
factory next --run-id demo-01

# 3. Взять шаблоны, заполнить документы и сдать их
cp factory/templates/interview-brief.tmpl runs/demo-01/artifacts/interview-brief.md
cp factory/templates/GLOSSARY.tmpl runs/demo-01/artifacts/GLOSSARY.md
factory submit --run-id demo-01 --stage s00_intake \
  --role 01-smart-interviewer \
  --artifact artifacts/interview-brief.md \
  --artifact artifacts/GLOSSARY.md
factory verify --run-id demo-01 --stage s00_intake

# 4. Принять решение по этапу
factory gate approve --run-id demo-01 --gate gate_s00 \
  --approver human:your-name --evidence "brief accepted"

# 5. Пройти остальные этапы: руками или исполнителем
factory run --run-id demo-01 --executor fake --max-steps 60
```

Проверить эталонный прогон без модели:

```bash
FACTORY_ROOT="$PWD/examples/nano-todo" \
FACTORY_RUNS_ROOT="$PWD/examples" \
factory verify --run-id nano-todo --stage s9_learn --require-gate
```

Локальный дашборд прогона (read-only, только `GET`, только `127.0.0.1`):

```bash
pip install "autonomous-sw-factory[xlsx]"
factory ui --runs-dir examples --open
```

## Главные команды (шпаргалка)

| Команда | Назначение |
|---|---|
| `factory doctor` | Проверить конфиг, роли, схемы, шаблоны, версию и лицензию |
| `factory init --run-id ID --mode MODE` | Создать изолированный прогон |
| `factory status --run-id ID` | Показать стадию, решения по этапам, задачи, журнал |
| `factory next --run-id ID` | Выдать следующее задание |
| `factory run --run-id ID --executor fake\|hermes\|opencode` | Исполнить цикл |
| `factory submit --run-id ID --stage S --role R --artifact P` | Сдать артефакты продюсера |
| `factory verify --run-id ID [--stage S]` | Детерминированная проверка |
| `factory sign --run-id ID --key-file KEY` | Подписать голову журнала чекпоинтом вне `runs/` |
| `factory backup --run-id ID --output DIR` | Подписанный бандл прогона |
| `factory restore --bundle DIR [--force]` | Проверить подпись и восстановить прогон |
| `factory gate approve\|reject\|accept-risk --gate G --approver human:ID` | Решение по этапу |
| `factory task list, claim, submit, accept, reject` | Управление задачами сборки |
| `factory quarantine scan ./skills/my-skill` | Проверить сторонний навык перед установкой |
| `factory ui` | Локальный дашборд прогона |

Полный список — `factory --help`.

## Архитектура и ключевые модули

- `factory/cli/` — подкоманды CLI (`doctor`, `init`, `run`, `gate`, `verify`, `task`, `backup`, `restore`, `quarantine`, `ui` и др.).
- `factory/engine/` — ядро конечного автомата стадий, задач и гейтов.
- `factory/journal.py` — журнал `blackbox.jsonl` с SHA-256 цепочкой, `fcntl.flock` и привязкой к `state.json`.
- `factory/verify/` — детерминированная проверка схем, ролей, артефактов, трассируемости и политики.
- `factory/runtime/` — цикл `factory run`, адаптеры (`fake`, `hermes`, `opencode`), `sandbox.py`, `isolation.py`, `root_helper.py`, `worktree.py`.
- `factory/ui/` — read-only веб-дашборд и экспорт CSV / `.xlsx`.
- `factory/roles/` — 22 карточки ролей, `factory/schemas/` — 19 JSON-схем, `factory/templates/` — 39 шаблонов.

Детальное описание контракта work order, стадий, гейтов, задач и модели угроз см. в [TECHNICAL_README.md](TECHNICAL_README.md) и [PIPELINE.md](PIPELINE.md).

## Песочница, изоляция и `root-helper`

- На **Linux** реальные исполнители (`hermes`, `opencode`) по умолчанию запускаются в песочнице `bwrap` (`factory/runtime/sandbox.py`): корневая ФС и управляющая плоскость (`state.json`, журнал, lock, usage, evidence) смонтированы read-only, сеть изолирована (`--unshare-net`), домашние секреты маскируются.
- Для разделения привилегий используется отдельный пользователь-исполнитель (`factory/runtime/isolation.py`) и привилегированный помощник `factory/runtime/root_helper.py` (покрывается тестами `tests/test_root_helper.py` и `tests/test_isolation.py`).
- На **macOS** и **Windows** `bwrap` не поддерживается (`none`), о чём рантайм предупреждает через `RuntimeWarning`. Подробная таблица гарантий: [docs/sandbox-matrix.md](docs/sandbox-matrix.md).
- **Тяжёлые тулчейны (Unity 6, Xcode и аналоги):** `host verify` запускает команды из `verify_commands` внутри `bwrap` с read-only ФС и без сети. В `verify_commands` держите быстрые офлайн-валидаторы (например, `python3 scripts/validate_gamedata.py`, линтеры, headless-тесты), а сборки и тесты, требующие записываемых каталогов (`Library/`, `Logs/`, `-testResults`, `DerivedData`), запускайте отдельно на хосте вне `bwrap` и прикладывайте как evidence.

## Hosted runtime (Docker)

Для развёртывания UI и CLI-команд движка в контейнере доступен контур `docker-compose.yml` (`Dockerfile`, `.dockerignore`):

```bash
docker compose up -d --build
docker compose --profile cli run --rm factory doctor
docker compose logs -f factory-ui
docker compose down
```

Важно: контейнер заменяет развёртывание UI и CLI без локального Python, но песочница `bwrap` для живых исполнителей внутри контейнера не предлагается — подробности в [docs/hosted-runtime.md](docs/hosted-runtime.md).

## Проверки CI и гигиена документации

```bash
python scripts/check_text_hygiene.py
pytest -q tests/test_docs.py tests/test_text_hygiene.py
pytest -q
```

Ключевые автоматические проверки репозитория:
- `tests/test_docs.py` — единый источник версии (`VERSION`), отсутствие битых ссылок, существование задокументированных команд `factory <subcommand>`, наличие честной формулировки в `README.md`.
- `scripts/check_text_hygiene.py` — отсутствие лишних письменностей и смешанных кириллица/латиница гомоглифов, битые относительные ссылки, согласованность версии по `VERSION_DECLARATIONS`.
- Отдельный job в `.github/workflows/ci.yml` проверяет границу исполнителя на реальном Linux с `bwrap`, POSIX ACL и отдельным uid.

## Что Фабрика НЕ делает (честно и сразу)

- **Код пишет LLM-модель, Фабрика контролирует процесс.** Фабрика не пишет код самостоятельно — за написание кода отвечает LLM-модель, а Фабрика управляет процессом.
- **Не заменяет Jira, Linear или трекеры задач** — это другой уровень инструмента.
- **Не гарантирует, что модель не ошибётся** — верификатор находит очевидные пропуски, но решение по сути оценить не может.
- **Не делает автоматический мерж в main без человека** — релиз требует вашего явного решения.
- **Не работает с папками без git в режиме brownfield** — для таких случаев используйте `standard` и сделайте бэкап вручную.

## Полный указатель документации

Основные файлы в корне:
- [PIPELINE.md](PIPELINE.md) — полное описание стадий, гейтов, режимов и задач.
- [TECHNICAL_README.md](TECHNICAL_README.md) — архитектура, work order contract, роли, вето, угрозы.
- [AGENTS.md](AGENTS.md) — инструкции для ИИ-агентов.
- [SECURITY.md](SECURITY.md) — политика безопасности.
- [DESIGN.md](DESIGN.md) — концепция и проектные решения.
- [CHANGELOG.md](CHANGELOG.md) — история релизов.
- [examples/nano-todo/](examples/nano-todo/) — эталонный прогон `nano-todo` (49 событий, 2 задачи, 3 требования с тестами).
- [LICENSE](LICENSE) — MIT.

Руководства в `docs/`:
- [docs/quickstart.md](docs/quickstart.md) — от клона до первого артефакта.
- [docs/runtime.md](docs/runtime.md) — контракт исполнителя, цикл `factory run`, бюджет и песочница.
- [docs/sandbox-matrix.md](docs/sandbox-matrix.md) — матрица гарантий песочницы по ОС.
- [docs/threat-model.md](docs/threat-model.md) — модель угроз.
- [docs/hosted-runtime.md](docs/hosted-runtime.md) — Docker Compose контур.
- [docs/backup-restore.md](docs/backup-restore.md) — резервные копии и восстановление.
- [docs/brownfield-importer.md](docs/brownfield-importer.md) — импорт существующих проектов.
- [docs/checkpoints.md](docs/checkpoints.md) — подписанные чекпоинты журнала.
- [docs/mcp.md](docs/mcp.md) — опциональный read-only MCP-сервер (stdio).
- [docs/metrics.md](docs/metrics.md) — восемь метрик здоровья прогона.
- [docs/observability.md](docs/observability.md) — наблюдаемость и трассировка.
- [docs/eval.md](docs/eval.md) и [docs/eval-plan.md](docs/eval-plan.md) — набор кейсов `factory eval`.
- [docs/pinning.md](docs/pinning.md) — фиксация версий и зависимостей.
- [docs/plugins.md](docs/plugins.md) — расширение плагинами.
- [docs/knowledge-base.md](docs/knowledge-base.md) — база знаний.
- [docs/reliability-autonomy.md](docs/reliability-autonomy.md) — проверки надёжности и автономности.
- [docs/replay.md](docs/replay.md) — детерминированный replay.
- [docs/sbom.md](docs/sbom.md) — генерация и проверка CycloneDX SBOM.

Адаптеры исполнителей (`docs/adapters/`):
- [docs/adapters/hermes.md](docs/adapters/hermes.md) — Hermes Agent.
- [docs/adapters/opencode.md](docs/adapters/opencode.md) — OpenCode.
- [docs/adapters/claude-code.md](docs/adapters/claude-code.md) — Claude Code.
- [docs/adapters/cursor.md](docs/adapters/cursor.md) — Cursor.
