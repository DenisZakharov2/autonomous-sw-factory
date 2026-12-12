# Autonomous Software Factory

[![CI](https://github.com/DenisZakharov2/autonomous-sw-factory/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/DenisZakharov2/autonomous-sw-factory/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-1.0.45-blue.svg)](https://github.com/DenisZakharov2/autonomous-sw-factory/releases/tag/v1.0.45)

[English README](README.en.md) · [Лицензия](LICENSE) · [Пример прогона](examples/nano-todo/) · [Техническая документация](TECHNICAL_README.md) · [Быстрый старт](docs/quickstart.md) · [Backup и restore](docs/backup-restore.md)

---

**Версия 1.0.45.**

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
    A[1. Идея<br/>что делаем и зачем]
    B[2. Интервью<br/>ответы и глоссарий]
    C[3. Видение<br/>цель, бэклог, конкуренты]
    D[4. Спецификация<br/>требования и приёмка]
    E[5. Карантин скиллов<br/>проверка сторонних навыков]
    F[6. Архитектура<br/>схема, API, данные]
    G[7. План<br/>задачи и зависимости]
    H[8. Сборка<br/>код и тесты]
    I[9. Приёмка<br/>верификатор проверяет]
    J[10. Безопасность<br/>SBOM, уязвимости]
    K[11. Релиз<br/>инструкции, заметки]
    L[12. Документация<br/>README, руководство]
    M[13. Уроки<br/>метрики, патчи, выводы]

    A --> B --> C --> D --> E --> F --> G --> H --> I --> J --> K --> L --> M

    classDef default fill:#e1f5fe,stroke:#01579b,stroke-width:2px,color:#000000;
    classDef gate fill:#fff3e0,stroke:#e65100,stroke-width:2px,color:#000000;
    linkStyle default stroke:#546e7a,stroke-width:2px;

    subgraph Гейты
        g1[👤 Человек разрешает переход]:::gate
        g2[✅ Верификатор проверяет артефакты]:::gate
    end

    subgraph Роли
        r[22 ролевые карты<br/>вето и эскалация]
    end
```

На каждом этапе Фабрика выдаёт задание: какие документы заполнить, кто проверяет и какой командой этап закрывается. Человек или исполнитель заполняют шаблоны, сдают их, независимый верификатор выносит вердикт PASS или FAIL.

---

## Если проект уже существует — режим brownfield

Если у вас есть уже работающий код, которого нужно доработать, используйте режим **brownfield**. Фабрика не перезаписывает существующий код с нуля — она делает бэкап, проверяет, что из бэкапа можно восстановить проект, аудитирует существующий код, и только потом вносит точечные изменения.

Схема работы в режиме brownfield:

```mermaid
graph LR
    A[1. Бэкап<br/>гит-бандл и архив кода]
    B[2. Проверка восстановления<br/>восстановить из архива, сверить хеши]
    C{gate_s_in<br/>человек принимает}
    D[3. Аудит кода<br/>только чтение, без изменений]
    E[4. Импорт задач<br/>из GitHub Issues в план]
    F[5. Обычные стадии<br/>спецификация → план → сборка → приёмка → …]
    G[6. Ограничение<br/>только git-репозитории]

    A --> B --> C --> D --> E --> F --> G

    classDef default fill:#e1f5fe,stroke:#01579b,stroke-width:2px,color:#000000;
    classDef gate fill:#fff3e0,stroke:#e65100,stroke-width:2px,color:#000000;
    linkStyle default stroke:#546e7a,stroke-width:2px;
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
- [Пример прогона](examples/nano-todo/) — эталонный прогон `nano-todo`: 49 событий, 2 задачи, 3 требования с тестами.
- [Лицензия](LICENSE) — MIT.
