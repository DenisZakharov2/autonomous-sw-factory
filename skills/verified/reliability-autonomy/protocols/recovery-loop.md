# Recovery Loop Protocol

1. Получить work order с `action: blocked`, либо вердикт FAIL от верификатора (`factory verify`, `factory task reject`, `factory gate reject`).
2. Сгенерировать `recovery-plan.json` по `schemas/recovery-plan.schema.json`:
   - для задачи — рабочая заметка `tasks/<task_id>/recovery-plan.json`;
   - для стадии — рабочая заметка рядом с deliverable стадии.
   План — не регистрируемый артефакт фабрики: он не заменяет `deliverable.md`, не ставит PASS и не открывает гейт.
3. Выполнить действия по порядку (шаги `actions[].step`), только в своих `Allowed Files` / `own_artifacts`.
4. Запустить `factory verify` (или повторно `factory task submit`), затем `factory reliability check`.
5. Если успех — продолжить по `factory next`. Если нет — увеличить счётчик попыток: он уже ведётся движком (`state.json`: `tasks[].attempts`, `gate_status[].attempts`), лимит — `factory budget`.
6. После исчерпания попыток или при статусе `escalated`/`blocked` — эскалация человеку с полным описанием: что пробовал (приложить план и его исход), какой `exit_code` видела последняя проверка, что нужно от человека (`factory task reset` или `factory gate accept-risk` с аппрувером `human:<id>`).

## Границы автономного восстановления

- Агент вправе сам: перегенерировать свои артефакты, исправить `deliverable.md`, перезапустить свою проверку и повторный `submit` — в пределах attempt-лимитов.
- Агент не вправе сам: снимать эскалацию, делать `stage reset`, `task reset` или `accept-risk`. Эти операции требуют human-аппрувера (в т.ч. JTI-токен, когда ключ задан).
- Счётчики попыток нельзя обходить: `stage reset` сохраняет `attempts` (см. `factory/engine/gates.py`), ручная правка `state.json` запрещена.
