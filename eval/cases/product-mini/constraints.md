## Рамки кейса

- Ровно три требования: `REQ-001` — поле `consecutive_failures` и совместимость;
  `REQ-002` — `due()` с экспоненциальным backoff и потолком 24 часа;
  `REQ-003` — `mark_failure`/`mark_success` обновляют счётчик и метки времени.
- План `s4_build` состоит из двух задач: `TASK-001` — поле, методы и тесты;
  `TASK-002` — backoff в `due`, потолок и тесты. Владелец — `12-fullstack-developer`;
  `TASK-002` зависит от `TASK-001`.
- `s1_spec` сдают две роли раздельно: `05-business-analyst` — `spec.md`, `spec-human.md`,
  `traceability.json`; `06-system-analyst` — `domain-model.md`, `access-matrix.md`.
- Матрица `traceability.json` ссылается только на `TASK-001` и `TASK-002`.

## Продукт

- Исходники лежат в `product/` (`product/src/subscription.py`, `product/tests/test_subscription.py`).
- Тесты: `python3 -m pytest product/tests`, минимум 3 passed.
