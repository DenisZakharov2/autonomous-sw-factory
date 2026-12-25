## Рамки кейса

- Ровно три требования: `REQ-001` — `effective_for(name)` сливает глобальные лимиты
  с переопределением; `REQ-002` — незаданное поле наследует глобальное, `rate_limit: 0`
  значит «без ограничения»; `REQ-003` — неизвестное имя получает глобальные значения.
- План `s4_build` состоит из двух задач: `TASK-001` — `product/src/limits.py` и тесты;
  `TASK-002` — проверка переопределений и тесты. Владелец — `12-fullstack-developer`;
  `TASK-002` зависит от `TASK-001`.
- В `nano` `s1_spec` сдаёт одна роль — `01-smart-interviewer` (`spec.md`, `spec-human.md`,
  `traceability.json`); `domain-model.md` и `access-matrix.md` не создаются.
- Матрица `traceability.json` ссылается только на `TASK-001` и `TASK-002`.

## Продукт

- Исходники лежат в `product/` (`product/src/limits.py`, `product/tests/test_limits.py`).
- Тесты: `python3 -m pytest product/tests`, минимум 3 passed.
