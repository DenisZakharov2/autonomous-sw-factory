# SBOM на стадии `s6_security`

Фабрика требует на стадии `s6_security` артефакт `artifacts/sbom.cdx.json` —
инвентарь зависимостей в формате [CycloneDX](https://cyclonedx.org/) JSON
(specVersion 1.4, 1.5 или 1.6). Артефакт сдаёт владелец стадии: в `standard`
и `brownfield` — `16-security-engineer`, в `nano` — `12-fullstack-developer`.

SBOM **не заполняется вручную и не делается из шаблона**: ручной список
зависимостей почти всегда неполон. Его генерируют из установленного окружения
или из исходного дерева.

## Способ 1 — из окружения (`cyclonedx-py`)

```bash
# из каталога прогона: runs/<run_id>/
pip install cyclonedx-bom
cyclonedx-py environment -o artifacts/sbom.cdx.json
```

Инвентаризирует установленные пакеты окружения. Подходит, когда продукт
устанавливает зависимости в виртуальное окружение внутри прогона.

## Способ 2 — из каталога (`syft`)

```bash
# из каталога прогона: runs/<run_id>/
syft dir:product -o cyclonedx-json=artifacts/sbom.cdx.json
```

Инвентаризирует артефакты и манифесты в дереве продукта без установки пакетов.
Для brownfield укажите корень сидированного дерева (`app/src-tauri` и т.д.).

## Минимальный корректный пример

```json
{
  "bomFormat": "CycloneDX",
  "specVersion": "1.5",
  "version": 1,
  "metadata": {
    "component": {"type": "application", "name": "todo", "version": "0.1.0"}
  },
  "components": [
    {"type": "library", "name": "click", "version": "8.1.7", "purl": "pkg:pypi/click@8.1.7"}
  ]
}
```

Пустой массив `components` допустим: у продукта без объявленных зависимостей
инвентарь всё равно является честным.

## Что проверяет верификатор

`factory verify --stage s6_security` проверяет:

1. файл существует и является валидным JSON;
2. JSON соответствует `factory/schemas/sbom.schema.json`;
3. `bomFormat == "CycloneDX"`, `specVersion` — один из поддерживаемых;
4. `components` — массив; у каждого элемента есть непустые `type` и `name`.

Хеш файла попадает в журнал при `factory submit` и перепроверяется при
`factory verify` и закрытии гейта — подмена SBOM после сдачи ловится так же,
как и подмена любого другого артефакта.

## Ограничение

Фабрика проверяет **структуру**, а не полноту инвентаря: она не знает, какие
зависимости должны присутствовать в конкретном продукте. Полнота — ответственность
инженера безопасности и генератора, который запускал он сам.
