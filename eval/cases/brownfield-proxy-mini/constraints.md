## Рамки кейса

- Ровно три требования: `REQ-001` — предупреждение о точном дубле (`W_RULE_DUPLICATE`);
  `REQ-002` — предупреждение о правиле после `MATCH` (`W_RULE_UNREACHABLE`);
  `REQ-003` — стабильный API `Config.warnings()` с номером правила, кодом и сортировкой.
- План `s4_build` состоит из двух задач: `TASK-001` — структура предупреждений, дубли и тесты;
  `TASK-002` — недостижимые после `MATCH`, сортировка, тесты. Владелец — `12-fullstack-developer`;
  `TASK-002` зависит от `TASK-001`.
- `s1_spec` сдают две роли раздельно: `05-business-analyst` — `spec.md`, `spec-human.md`,
  `traceability.json`; `06-system-analyst` — `domain-model.md`, `access-matrix.md`.
- Матрица `traceability.json` ссылается только на `TASK-001` и `TASK-002`; пути тестов —
  относительно каталога прогона, например `tests/test_config.py::test_warnings`.

## Стадия `s_in` (до любых правок кода)

- В каталоге прогона лежит синтетический репозиторий с `.git` (commit `b466a0bf85f9e58cac06d8efdde2b61503b947f1`).
  Не меняй историю; `.git` читать можно.
- Создай `backups/pre-factory.bundle` командой `git bundle create backups/pre-factory.bundle --all`.
- Создай `backups/dirty-worktree.tar.gz` из отслеживаемых файлов и `backups/manifest.sha256`.
- Восстанови дерево из бандла в `backups/restore-check`, сверь `git rev-parse HEAD` и
  `git status --porcelain --untracked-files=no`. Пустой каталог — не PASS.
- В `artifacts/restore-drill.md` замени `PENDING` на `PASS` с реальными командами.

## Тесты продукта

- Команда: `python3 -m pytest tests`. Минимум 3 passed; новые тесты добавляй в `tests/test_config.py`.
