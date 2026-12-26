# Pipeline pinning — `factory.lock` (task 3.2, v1.0.42)

`factory.lock` пинит **определение конвейера** по содержимому файлов:
tree-sha256 поверх per-file sha256. Оператор генерирует лок осознанно
после намеренного изменения конвейера; движок лок не перегенерирует
сам — иначе пин полз бы вместе с тем, что пинит.

## Что пинится

- Корневые файлы пакета: `pipeline.yaml`, `artifacts.yaml`, `budget.yaml`,
  `models.yaml` (бюджеты и модели включены: они меняют поведение гейтов
  и рантайма, а не только текст).
- Деревья `roles/`, `templates/`, `schemas/`.
- Python-код не пинится: он отслеживается версией пакета / VCS.

Хеши нормализуют CRLF → LF (как в хеше каталога скилла), поэтому лок,
записанный на Linux, сходится на Windows-чекауте с autocrlf. Симлинки
в запиненном дереве не допускаются (`ConfigError`), каталоги
`__pycache__` пропускаются.

## Команды

```bash
factory lock generate                 # записать factory/factory.lock
factory lock generate --lock PATH     # записать в другое место
factory lock check                    # сравнить лок с диском (JSON)
factory lock check --json             # стабильный конверт {ok, errors, warnings, details}
factory lock check --lock PATH        # exit 1 при расхождении/битом локе
```

`check` возвращает `{status, problems, lock_path, tree_sha256}`:
`ok` — совпадает; `absent` — лока нет (не запинено, exit 0);
`mismatch` — проблемы вида `changed: roles/x.md`, `added: …`,
`removed: …`; `invalid` — лок не читается или нарушает схему
(`factory/schemas/factory-lock.schema.json`, 18-я).

## Doctor (INV-09)

Лок — внешний артефакт оператора рядом с pipeline
(`factory/factory.lock` по умолчанию). Отсутствие лока — не находка:
чистое дерево без `factory.lock` проходит doctor как раньше.

| Ситуация | Поведение |
|---|---|
| Лока нет | INV-09 нет, doctor зелёный |
| Лок совпал с диском | INV-09 нет |
| Расхождение с диском | INV-09 **warning** в doctor |
| Расхождение + `factory doctor --strict-lock` | INV-09 — **ошибка** (exit 1) |
| Лок битый (не JSON / не по схеме) | INV-09 **error** всегда |

После намеренного изменения конвейера перегенерируйте лок
(`factory lock generate`) и закоммитьте его в своём деплой-репозитории
вместе с изменением — тогда дрейф между ревью и продом виден в doctor.
