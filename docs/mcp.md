# MCP-сервер (read-only, stdio)

`factory/mcp_server.py` — опциональный минимальный MCP-сервер без демона,
сети и внешних зависимостей (только стандартная библиотека). Он работает
поверх stdio и отдаёт агенту (`Claude Code`, `Hermes`, `OpenCode`, `Cursor`
и любой другой MCP-клиент с stdio-транспортом) те же диагностические данные,
что и CLI, не заставляя парсить человекочитаемый вывод.

## Запуск

```bash
python -m factory.mcp_server
python -m factory.mcp_server --runs-root /path/to/runs
```

Без `--runs-root` инструменты используют `FACTORY_RUNS_ROOT` или `./runs`,
как и CLI. Сервер читает построчные JSON-RPC 2.0 сообщения из stdin и пишет
ответы в stdout; посторонние сообщения в stdout не выводятся.

Если сервер запущен с `--runs-root`, аргумент `runs_root` инструмента может
указывать только на этот каталог или его подкаталог; симлинки и выход за
границу отклоняются. Строка JSON-RPC длиннее 1 MiB отклоняется с ошибкой
`-32700`, сервер продолжает обслуживать следующие запросы.

## Подключение клиента

Любой клиент с stdio-транспортом запускает сервер как обычный процесс:

```json
{
  "mcpServers": {
    "autonomous-sw-factory": {
      "command": "python3",
      "args": ["-m", "factory.mcp_server"],
      "env": {
        "FACTORY_RUNS_ROOT": "/path/to/runs"
      }
    }
  }
}
```

Если пакет установлен в виртуальное окружение, укажите его интерпретатор
(`/path/to/.venv/bin/python`) или добавьте venv в `PATH`. MCP-клиенты,
которые принимают команду и аргументы флагами (например,
`claude mcp add`), получают те же `python3 -m factory.mcp_server`.

## Инструменты

Только чтение — ни один инструмент не пишет в прогон, журнал, state или lock:

| Инструмент | Аргументы | Что возвращает |
| :--- | :--- | :--- |
| `factory_doctor` | — | проверка конфигурации, ролей, схем, шаблонов и конвейера |
| `factory_status` | `run_id`, `runs_root?` | стадия, гейты, задачи, статистика журнала |
| `factory_next` | `run_id`, `runs_root?` | следующее work order (как `factory next`) |
| `factory_verify` | `run_id`, `stage?`, `require_gate?`, `runs_root?` | результат детерминированной проверки и checkpoint |
| `factory_reliability_check` | `run_id`, `runs_root?` | согласованность журнала, артефактов и бюджета |

Мутирующие операции (`gate_approve`, `accept_risk`, `stage_reset`,
`task_reset`, `quarantine scan --approved-by human:*` и любые другие) через
MCP не выставляются: вызов неизвестного инструмента возвращает JSON-RPC
ошибку `-32602`. Решения по гейтам остаются в CLI, где проверяются
HMAC-токены и `human:<id>`.

Каждый результат инструмента — JSON-текст в конверте:

```json
{"ok": true, "errors": [], "warnings": [], "details": {}}
```

Тот же конверт печатают `factory doctor --json`, `factory quarantine scan
--json`, `factory quarantine verify-lock --json` и `factory lock check --json`.
Ошибка инструмента (неизвестный `run_id`, неверный аргумент) возвращает
`ok: false` и `isError: true`, но сервер продолжает обслуживать следующие
запросы.
