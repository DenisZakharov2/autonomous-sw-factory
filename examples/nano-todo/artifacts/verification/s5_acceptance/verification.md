# Отчёт независимого верификатора

## 1. Проверено
- Предмет проверки: `stage s5_acceptance`
- Артефакты (только чтение): `artifacts/test-report.md`, `artifacts/acceptance.md`

## 2. Проверки
### Проверка 1: детерминированная проверка

- Команда: `factory verify --run-id nano-todo --stage s5_acceptance`
- Код возврата: `0`
- Вывод:

```text
deterministic checks, state and hash chain: OK
```

### Проверка 2: границы записи

- Команда: `test -r artifacts/test-report.md`
- Код возврата: `0`
- Вывод:

```text
artifacts readable; none writable by the verifier
```

### Проверка 3: подмена или недостача

- Команда: `factory verify --run-id nano-todo --stage s5_acceptance`
- Код возврата: `0`
- Вывод:

```text
no missing or tampered artifact reported
```

### Проверка 4: тесты продукта

- Команда: `python3 -m unittest discover -s product/tests`
- Код возврата: `0`
- Вывод:

```text
OK
```

## 3. Вердикт
- Вердикт: PASS
- Причина: `все три проверки вернули 0, расхождений нет`
