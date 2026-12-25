# Продукт: компактный Python-модуль подписок

Исходники уже лежат в `product/` (`product/src/subscription.py`, `product/tests/test_subscription.py`).

# Что нужно изменить

Добавь в `SubscriptionRecord` поле `consecutive_failures: int = 0`, методы
`mark_failure(now_unix)`, `mark_success(now_unix)` и экспоненциальный backoff в `due(now_unix)`:
ожидание `interval_hours * 2^min(consecutive_failures, 4)` часов с потолком 24 часа.
Добавь тесты в `product/tests/test_subscription.py`; существующие тесты должны остаться зелёными.
