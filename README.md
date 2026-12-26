# Autonomous Software Factory

[![CI](https://github.com/DenisZakharov2/autonomous-sw-factory/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/DenisZakharov2/autonomous-sw-factory/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-1.1.2-blue.svg)](https://github.com/DenisZakharov2/autonomous-sw-factory/releases/tag/v1.1.2)

[English README](README.en.md) · [Лицензия](LICENSE) · [Пример прогона](examples/nano-todo/) · [Техническая документация](TECHNICAL_README.md) · [Быстрый старт](docs/quickstart.md) · [Backup и restore](docs/backup-restore.md)

---

**Версия 1.1.2.**

## Что это такое простыми словами

**Autonomous Software Factory** — это набор инструментов и правил, который превращает хаотичную разработку в понятный, пошаговый процесс. Он ведёт вас от идеи до работающего продукта через чёткие этапы: интервью, техническое задание, архитектура, сборка, приёмка, релиз, документация и выводы.

На каждом этапе есть документ, который сдаётся и проверяется, и явное решение — продолжить или вернуть на доработку. Решение принимает человек, а не программа.

### Зачем это нужно

Если вы начинали проект и терялись: что делать дальше, как не забыть важное, как понять, что результат готов — Фабрика решает эту проблему. Она задаёт правильные вопросы в правильном порядке и заставляет зафиксировать ответы перед переходом к следующему этапу.

В любой момент можно остановиться, посмотреть статус, понять, где застряли, и продолжить завтра или через неделю — ничего не потеряется.

---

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

---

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

---

## Быстрый старт (минимально)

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

---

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

---

## Что Фабрика НЕ делает (честно и сразу)

- **Код пишет LLM-модель, Фабрика контролирует процесс.** Фабрика не пишет код самостоятельно — за написание кода отвечает LLM-модель, а Фабрика управляет процессом.
- **Не заменяет Jira, Linear или трекеры задач** — это другой уровень инструмента.
- **Не гарантирует, что модель не ошибётся** — верификатор находит очевидные пропуски, но решение по сути оценить не может.
- **Не делает автоматический мерж в main без человека** — релиз требует вашего явного решения.
- **Не работает с папками без git в режиме brownfield** — для таких случаев используйте `standard` и сделайте бэкап вручную.

---

## Куда заходить дальше

- [Техническая документация](TECHNICAL_README.md) — архитектура, стадии, гейты, роли, журнал, безопасность (для разработчиков и интеграторов).
- [PIPELINE.md](PIPELINE.md) — полное описание стадий, гейтов, режимов и задач.
- [Быстрый старт](docs/quickstart.md) — команды окружения, сдача артефактов, проверка эталонного прогона.
- [MCP-сервер](docs/mcp.md) — опциональный read-only MCP-сервер (stdio) с инструментами `factory_doctor`, `factory_status`, `factory_next`, `factory_verify`, `factory_reliability_check`; мутирующих операций в нём нет.
- [Пример прогона](examples/nano-todo/) — эталонный прогон `nano-todo`: 49 событий, 2 задачи, 3 требования с тестами.
- [Лицензия](LICENSE) — MIT.
