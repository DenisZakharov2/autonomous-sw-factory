# Продукт: компактный Python-модуль лимитов

Исходники уже лежат в `product/` (`product/src/limits.py`, `product/tests/test_limits.py`).

# Что нужно изменить

Добавь в `LimitsConfig` переопределения `outbounds: dict[str, dict]` и метод
`effective_for(name)`: переопределение outbound'а накладывается на глобальные
`rate_limit` и `max_connections`, незаданное поле наследует глобальное,
`rate_limit: 0` значит «без ограничения», неизвестное имя возвращает глобальные значения.
Добавь тесты в `product/tests/test_limits.py`; существующие тесты должны остаться зелёными.
