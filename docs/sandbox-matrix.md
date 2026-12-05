# Матрица гарантий песочницы по ОС

Таблица ниже описывает, какую изоляцию даёт `factory run` на каждой операционной
системе и как ведёт себя бэкенд `bwrap` (путём чтения `select_backend()` в
`factory/runtime/sandbox.py`).

| ОС | Бэкенд по умолчанию | Изоляция ФС | Секреты в `~` | Сеть | Network namespace | Что происходит без `bwrap` |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Linux | `bwrap` | read-only корень, только объявленные артефекты и `runtime/agent` writable | tmpfs/`/dev/null` маска `.ssh`, `.aws`, `.gnupg` и др. | доступна (модель) | `--unshare-net` для хост-прогона верификатора | `select_backend()` возвращает `"none"` + `RuntimeWarning`; выполнение без песочницы, граница только tripwire `guard.py` |
| macOS | `none` (bwrap не поддерживается) | нет (без bwrap) | нет | доступна | нет | `RuntimeWarning` при каждом запуске; граница исполнителя — только tripwire |
| Windows | `none` (bwrap не поддерживается) | нет (без bwrap) | нет | доступна | нет | `RuntimeWarning` при каждом запуске; граница исполнителя — только tripwire |

## Поведение `select_backend()`

- Если `bubblewrap` установлен — возвращает `"bwrap"`, песочница работает как описано в `docs/runtime.md` §песочница.
- Если `bubblewrap` не установлен — возвращает `"none"` и emitting `RuntimeWarning` при каждом вызове `factory run`/`factory gate approve` с песочницей. Исполнитель запускается с правами оператора; контроль записи в управляющую плоскость (`state.json`, журнал, evidence) сохраняется через tripwire `guard.py`, но не через изоляцию бэкенда.

## Связь с угрозами

См. `docs/threat-model.md` §3.0: слой `bwrap` закрывает запись в control plane и чтение всего диска в режиме отдельного uid. Без `bwrap` эти гарантии не даются, и boundary исполнителя держится на одном tripwire.
