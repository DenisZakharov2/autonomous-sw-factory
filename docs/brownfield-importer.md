# Brownfield importer — GitHub Issues → задачи (задача 2.5)

Импорт задач из GitHub Issues в brownfield-прогон: issue №N становится
задачей `TASK-GH-<N>` стадии `s4_build` через тот же движковый путь, что и
импорт плана (`_import_plan_state` под `run_lock`, события `TASK_ADD` в
журнале). Ручных правок `state.json` нет.

## Команды

```bash
# Из локального экспорта gh (офлайн, детерминированно)
gh issue list --repo owner/repo --json number,title,body,labels,url,state > issues.json
factory task import-issues --run-id <id> --from-file issues.json

# Или напрямую через gh CLI (сеть — только по этой явной команде)
factory task import-issues --run-id <id> --repo owner/repo

# Опции: --role <default-owner> (по умолчанию 12-fullstack-developer),
#        --allowed-file <path> (можно несколько; добавляются всем задачам)
```

Вывод — JSON-отчёт `{created, updated, skipped[{number, reason}], tasks}`;
exit-код 1, если были пропуски. Работает только в режиме `brownfield`
(ошибка иначе): импорт — часть работы с существующим деревом после
backup/restore-drill (железный закон 4 не затрагивается: импорт не пишет
в продуктовое дерево, он создаёт задачи прогона).

## Маппинг issue → задача

| Поле задачи | Источник |
|---|---|
| `TASK-GH-<number>` | номер issue (детерминированно) |
| `owner` | лейбл `role:<role-id>` или `--role`/дефолт; роль должна входить в эффективные роли `s4_build` режима, иначе issue пропускается с причиной |
| `reqs` | `REQ-###` из заголовка и тела |
| `allowed_files` | лейблы `path:<prefix>` + `--allowed-file` |
| `deps` | пустые (граф из плана/вручную) |

На каждую задачу: `tasks/TASK-GH-NNN/meta.json` (снимок issue: номер,
заголовок, тело, URL, состояние, лейблы; перезаписывается при реимпорте),
`deliverable.md`-скелет (создаётся один раз и никогда не перезаписывается
импортом — начатая работа производителя не теряется) и каталог
`verification/` (как при импорте плана).

## Идемпотентность

Повторный импорт тех же issues: `created` пуст, задачи в `updated`
(pending-задачам `_import_plan_state` обновляет owner/reqs/allowed_files),
дубли внутри одного входа и битые записи (нет номера/заголовка, чужая роль)
уходят в `skipped` с причиной, не прерывая батч.
