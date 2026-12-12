# Hosted runtime — docker-compose контур (задача 3.5, v1.0.45)

Опция развёртывания поверх пакета: тот же движок и тот же read-only UI,
запущенные в контейнере. Локальная установка на хосте остаётся источником
правды и рекомендуемым путём для живых прогонов; это не SaaS, внешней
многопользовательской поверхности не добавляется.

## Быстрый старт

```bash
docker compose up -d --build
curl http://127.0.0.1:8420/health
# {"status": "ok", "version": "1.0.45"}
docker compose logs -f factory-ui
docker compose down
```

UI — http://127.0.0.1:8420 (порт настраивается `FACTORY_UI_PORT` в `.env`,
шаблон — `.env.example`). Порт публикуется только на `127.0.0.1` хоста:
дашборд без аутентификации, он рассчитан на одного локального оператора.
Публикация на `0.0.0.0` запрещена этой конфигурацией
и здравым смыслом;
bind `0.0.0.0` внутри контейнера нужен только механике Docker port
publishing и не открывает доступ снаружи хоста.

## CLI-контур

Команды движка — через профиль `cli` (сервис `factory`), тот же том
прогонов, что читает UI:

```bash
docker compose --profile cli run --rm factory doctor
docker compose --profile cli run --rm factory status --run-id nano-todo --runs-root /data/runs
docker compose --profile cli run --rm factory next --run-id nano-todo --runs-root /data/runs
```

Чтобы прогоны с хоста были видны в контейнере, вместо именованных томов
можно примонтировать каталог хоста — тогда права на файлы должны позволять
запись пользователю контейнера (`factory`, uid 10001):

```yaml
volumes:
  - ./runs:/data/runs
```

## Тома

| Том | Куда монтируется | Что внутри |
|-----|------------------|------------|
| `factory-runs` | `/data/runs` | Прогоны: `state.json`, журнал, артефакты. UI читает его read-only, CLI — на запись |
| `factory-spans` | `/data/spans` | Спаны наблюдаемости (`FACTORY_SPANS_PATH=/data/spans/spans.jsonl` у CLI-сервиса, задача 3.4) |
| `factory-cassettes` | `/data/cassettes` | Кассеты детерминированного replay (задача 3.3), если пишете их в контейнере |

## Секреты

- В образ секреты не попадают: нет `ENV` с ключами, `.env` исключён
  `.dockerignore` и `.gitignore`, в образ копируются только `pyproject.toml`,
  `VERSION`, `README.md` и пакет `factory/` (не `COPY . .`).
- `FACTORY_APPROVAL_KEY` пробрасывается только в CLI-сервис из окружения
  хоста или локального `.env` в момент `docker compose ... run`. Без ключа
  человеческие гейты остаются fail-closed — ровно как на хосте; ключ
  ничего не «включает» сам по себе.
- UI-сервис ключ не получает вовсе: ему он не нужен.

## Граница безопасности (важно, без рекламных обещаний)

| Слой | Хост (как раньше) | Контейнер (этот контур) |
|------|-------------------|-------------------------|
| Песочница исполнителя (bwrap) | Полная: маски секретов, `--unshare-net`, credential proxy на AF_UNIX-сокете | **Не предлагается.** Живые исполнители `hermes`/`opencode` запускайте на хосте. Внутри контейнера нет bwrap-контура и сокета proxy, и притворяться, что изоляция контейнера их заменяет, нельзя |
| Изоляция движка/UI | Процесс оператора | Непривилегированный пользователь `factory` (uid 10001), `cap_drop: ALL`, `no-new-privileges`, у UI — read-only rootfs + tmpfs `/tmp` |
| Credential proxy | Host-side, ключ оператора не входит в прогон | Не задействован: провайдерские ключи в контейнер не пробрасываются |
| Человеческие гейты, JTI, журнал | Без изменений | Без изменений: те же проверки, тот же fail-closed без `FACTORY_APPROVAL_KEY` |
| Исполнитель `fake` / `replay` | Демо и тесты | Допустимы в CLI-контуре: модели и сети не требуют, секретов не несут |

Итого: контейнер заменяет **развёртывание** (нет локального Python/bwrap для
UI и read-only команд движка), а не **доверенную границу исполнителя**.
Запуск живого агента внутри контейнера с `--no-sandbox` был бы понижением
безопасности относительно хоста, и документация этого не рекомендует и не
поддерживает как «hosted mode».

## Обновление и бэкап

```bash
git pull
docker compose build        # образ собирается из пакета заново
docker compose up -d
```

Бэкап прогонов — либо тома (`docker compose down` + копирование volume),
либо штатный `factory backup` на хосте по примонтированному каталогу
прогонов (`docs/backup-restore.md`).

## Проверка

```bash
docker compose config -q
docker compose up -d --build && curl -f http://127.0.0.1:8420/health
docker compose --profile cli run --rm factory doctor
docker compose down
pytest tests/test_hosted_runtime.py -q
```
