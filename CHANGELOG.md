# Changelog

All notable changes are recorded here. From `1.0.0` the project follows Semantic Versioning.

---

## [1.3.6] - 2027-01-01

Консолидация исправлений живого brownfield-прогона, UX-01/BRF-01 и гигиены конфигурации.

### Live brownfield run fixes (LIR-01..09, `0bf1eb4`)
- **LIR-01:** brownfield shrinkage guard подключён к stage/worktree promotion; деструктивное сокращение существующих файлов блокируется.
- **LIR-02:** `exit 127` и симлинки в `bwrap` диагностируются отдельно и не засчитываются как `PASS`.
- **LIR-03:** каталог `~/.config/systemd/user` маскируется tmpfs вместо `/dev/null`.
- **LIR-04:** `~/.hermes/installs` монтируется rw автоматически.
- **LIR-05:** регрессионный тест инварианта `restore_drill_passed` (инвариант сохранялся после записи в журнал).
- **LIR-06:** fallback `reasoning_effort` для `deepseek/deepseek-v4.1-flash-1214`.
- **LIR-07:** статус необязательного `operator.yaml` в выводе `factory doctor`.
- **LIR-08:** предупреждение `--tests-dir` при `factory init`.
- **LIR-09:** документация по тяжёлым хост-тулчейнам.

### PR #56 (`6968aaa`)
- **FACTORY_ROOT / sandbox:** проброс `FACTORY_ROOT` в `sandbox_env` и read-only bind resolved project root внутри `bwrap`.
- **DEFERRED_TO_HOST:** отложенные проверки хостовых тулчейнов в task-отчётах; host replay их пропускает, stage-отчёт defer не использует.
- **host_verify:** brownfield replay выполняется из корня проекта (`_replay_cwd`).
- **restore-drill:** восстановление выполняется во временном каталоге `mktemp -d` (tmpfs), вне staging и лимита promote 64 МиБ.

### PR #57 (UX-01, BRF-01)
- **UX-01:** шаблон человекочитаемой сводки для всех человеческих гейтов greenfield и brownfield (`gate_s_in`, `gate_s00`, `gate_s0`, `gate_s1`, `gate_s7`, `gate_s9`) в `00-orchestrator.md`, `PLAYBOOK.md`, `README.md`.
- **BRF-01:** синхронизация `BROWNFIELD_PROTOCOL.md`: `mktemp -d` в restore drill и предупреждение про Unity `-runTests`/`-quit`.

### Гигиена конфигурации
- Удалён проектный `scripts/validate_gamedata.py` из дефолтного `verify_commands` в `factory/budget.yaml` (проектные валидаторы — в `operator.yaml`).
- Игровые примеры в `host_verify.py`, `sandbox.py`, `README_TECH.md` и тестовых фикстурах заменены нейтральными.

---

## [1.3.4] — 2026-12-28

Закрытие полного code review `autonomous-sw-factory` v1.3.3 (батчи 1–5, 48 находок), выполнено волнами 1–5; регрессионные тесты — `tests/test_audit_v133.py` (волна 1) и `tests/test_audit_wave2.py` … `tests/test_audit_wave5.py`.

### Волна 1 — безопасность, sandbox, привилегии и карантин
- `ISO-01`: `root_helper` сверяет все четыре поля `Uid:` в `/proc/<pid>/status`, сбрасывает euid/egid перед `killpg`, перепроверяет pid из pidfd перед `SIGTERM`.
- `SBX-01`: `runtime/agent/out` заменяется tmpfs с `remount-ro`; удалён мёртвый `staged_map.values()`.
- `SBX-02`: маскируются `HERMES_HOME`, `HERMES_CONFIG_PATH` (и соседний `.env`), `OPENCODE_CONFIG`, `FACTORY_POLICIES_FILE`, `FACTORY_PLUGINS_DIR`; переопределённые пути внутри `SYSTEM_ROOTS`; симлинки `SECRET_HOME_DIRS` маскируются вместе с resolved-целью.
- `GRD-01`: `guard.py` фиксирует симлинки в защищённых каталогах и `rglob`-выдаче; `constraints.md` добавлен в `PROTECTED_FILES`, `backups/` защищён вне `s_in`.
- `QRN-01`: `parse_report`/`decide` отклоняют `NaN`/`Infinity`, проверяют типы, `is_complete is True`, `math.isfinite(coverage_percent)`, allowlist статусов анализаторов; `human:`-аппрув на `AUTO_ALLOW` без HMAC запрещён; `load_lock()` отклоняет симлинк; `..` проверяется до `abspath`, цепочка симлинков — от `lock_root`.
- `PRX-01`: `allow_http_loopback` больше не обходит allowlist.
- `PRX-02`: `Expect: 100-continue` получает 417; IPv6 `Host` в скобках; убран навязанный `/v1` в opencode-конфиге; повторный `start()` запрещён; `UnicodeDecodeError` при чтении `.env`/конфигов.
- `ISO-02`: симлинки целевых каталогов отклоняются, `setfacl -P`, `verification/` не получает `rwX` до отзыва, ACL прогона отзываются в `finally`, `helper_installed()` проверяет `lstat`, uid и права.
- `ISO-03`: `ensure-user` под `PKEXEC_UID` ограничен; унаследованные FD закрываются перед `execvpe`; pid-файл удаляется при ошибке до exec; сверяются все uid/gid.

### Волна 2 — инварианты движка, верификация, состояние и персистентность
- `VER-01`: `producer_seq` инвалидируется на `ARTIFACT_RERECORD`, `VETO`, `STAGE_RESET`, `TASK_RESET`, `REWORK`, отклоняющем `GATE_DECISION` и `rework_scope`; `_latest_judgement()` согласован с `verification_policy_errors()`; `verdicts` сбрасываются на `ARTIFACT_SUBMIT`/`ARTIFACT_RERECORD`; пустой `decision_event["artifacts"]` при проверенных артефактах отклоняется.
- `STA-01`: `claim_task()` принимает только `pending`; stage-status проверяется в claim/submit/accept/reject и `import_plan()`; `VERIFIER` не может владеть задачей; `validate_artifact_paths()` — allowlist продуктовых артефактов.
- `ART-01`: полные цепочки симлинков от якоря в `resolve_recorded_path()`/`artifact_path()`; `sha256_dir()` fail-closed на симлинках; пересчёт хэша каталога при rerecord файла внутри него и `_prepare_plan()` для `plan.md`.
- `JRN-01`: пустой store чекпоинтов — ошибка; `verify_chain()` проверяет симлинки, `INIT`-событие, `run_id` и семантику `RISK_ACCEPTANCE`; JTI тратится до записи VERIFY; state сохраняется в accept/reject.
- `POL-01`: отсутствующий `FACTORY_POLICIES_FILE`, `FACTORY_OPERATOR_CONFIG` или явный `path` — `ConfigError`.
- `PLG-01`: роли плагинов ограничены `stage_roles`; пустые `modes` с непустыми `stages` отклоняются; `plugins_fingerprint()` включает путь, симлинки и `(size, mtime_ns, dev, ino)`.
- `TRC-01`: ссылки на тесты только внутри `_code_roots` без симлинков; control-plane и `artifacts/*` отклоняются.
- `GAT-01`: `_binding_errors()` для со-аппруверов; `human_spec_approved`/`restore_drill_passed` сбрасываются в rework; `veto()` согласован с `gate_reject()`; `artifact_integrity_errors()` очищает `approved`/`task_done`.
- `BKP-01`: `TarError`/`EOFError`/`zlib.error`/`UnicodeDecodeError` → `RunError`; фактический лимит распакованных байт; валидация `state.schema.json` и `run_id`; symlink-проверки под `.init-lock`; `O_NOFOLLOW` и `st_nlink == 1`.
- `ART-02`: fenced-блоки маскируются перед разбором заголовков и вердиктов; `api_contract` читается из registry; общий `_trace_link_errors()`; `(OSError, UnicodeDecodeError)` в ошибках валидации.
- `PTH-01`: `..` отклоняется до `abspath` в `write_bytes_nofollow()`; Windows-ветка `is_symlink()`/`fsync()`; проверка `run_copy.is_symlink()`; устойчивость `checkpoint.py` к не-UTF-8; укреплён `HELPER_PATH` и разбор `getfacl` в `verify/core.py`.
- `CFG-01`/`CFG-02`: канонизация путей перед проверкой коллизий; ключи `credential_proxy.keys`/`auth_headers` в нижнем регистре; `UnicodeDecodeError` в YAML/JSON; проверка `state_file.is_symlink()`.
- `MCP-01`: `..` в `_runs_root()`; строгий UTF-8 → JSON-RPC `-32700`; off-by-one в лимите строки.
- `TRC-02`: пустой символ после `::` отклоняется; без regex-фолбэка при `SyntaxError`; пустая таблица `acceptance.md` — fail; Rust lifetimes в `_strip_c_comments()`.

### Волна 3 — рантайм, staging, worktree, replay и адаптеры
- `STG-01`: лимиты `MAX_PROMOTE_FILES`/`MAX_PROMOTE_BYTES` внутри `_tree_files()`; `prepare()` требует `S_ISREG` и `st_nlink == 1`; `promote()` читает `previous` через `_read_regular()`.
- `RPL-01`: `deleted` проходит `_refuse_protected()`; `runtime`-пути отклоняются; ключ кэша `_snapshot()` включает `(mtime_ns, size, dev, ino)`.
- `LOOP-01`: `backups/` доступен на запись и в `pending_paths` на `s_in` только для не-верификационных ордеров.
- `WT-01`: `merge_checks()` не считает `(worktree / entry).is_dir()`; `apply_merge()` читает через `_read_regular()` и откатывается через `rollback()` при ошибке.
- `HV-01`: no-op флаги pytest/go/cargo/jest/vitest; разбор коротких бандлов не путает значения опций с запрещёнными `-c`/`-h`/`-o`.
- `HV-02`: `_product_has_files()` проверяет цепочку симлинков; вывод процесса читается потоково с лимитом `OUTPUT_LIMIT`.
- `ADP-01`: удаление устаревшего `usage-*.json`; лимит размера, `parse_constant`, `isinstance(dict)`, `isfinite`; pid-файл удаляется только после выхода или успешной остановки.
- `LOOP-02`: `budget_violation()` до `prepare_staging()`; `allowed_paths` в `before_parallel.drift()`; ошибки движка оборачиваются, `loop_span` закрывается в `finally`.
- `WT-02`: `SKIP_ANYWHERE` синхронизирован со `staging.IGNORED_DIR_NAMES`, `backups` в `SKIP_TOP_LEVEL`; `cleanup()`; `git status -z`; usage при исключении; параллельные задачи отключены под `ReplayExecutor`.
- `STG-02`: chmod-aware удаление после `reject_symlink_chain()`; симлинк-подкаталоги отклоняются; дедуп вложенных путей в `build_plan()`.

### Волна 4 — веб-UI, GitHub-импорт, eval, надёжность и RAG
- `UI-01`: разводка кнопок по видам (`#btn-compare` на runs, `#c-pause`/`#c-back` на compare), `#btn-chain` восстанавливается в `finally`, переключение `#ts-bucket` перезапрашивает timeseries.
- `UI-02`: журнал читается через `O_NOFOLLOW`; `_tests_stamp()` пропускает симлинки и игнорируемые каталоги и входит в `revision()`; ASCII-проверка в CSV; защита от не-dict и `UnicodeDecodeError`; лимиты перед `difflib`.
- `GHI-01`: требуется `restore_drill_passed is True`, валидные stage/status, `VERIFIER` исключён; regex для `repo`; `TimeoutExpired` → `RunError`; `validate_task_id()`, symlink-проверка `meta.json`, `UnicodeDecodeError`.
- `EVL-01`: слияние `baseline.json` при `--case` + `--update-baseline`; отказ от `..`/абсолютных путей/симлинков в seed; лимит распакованных байт; без устаревшего `human_gate`; `safe_write_text()` для `constraints.md`.
- `REL-01`: `artifact_integrity_errors`, `verify_checkpoint`, проверки `s15_quarantine`/`s2_architecture`; валидация существующих файлов при отсутствии других; `exit_code == 0`; `FAIL` при `spent > cap`.
- `UI-03`: `rejected` убран из `blocked`; `_tail_lines()`; `httpd.stopping` на `KeyboardInterrupt`; security-заголовки SSE; `_cell()`; `compareSelected`, `drawerReqId`, полярность `deltaBadge()`.
- `RAG-01`: отпечаток `lessons-learned.md` в `.meta.json`; маскировка fenced-блоков, симлинки и `UnicodeDecodeError` в `knowledge.py`; пропуск симлинков и точные диапазоны строк в `_chunk_text()`.
- `OPS-01`: `factory-checkpoints:ro` и healthcheck у `factory-ui`; `read_only` и ключи журнала/бэкапа у `factory`; `node --check` в CI; GitHub Actions запинены по commit SHA.

### Волна 5 — низкий уровень и гигиена кода
- `PLG-02`: `resolve_role_card()` не глотает `ConfigError` битого плагина.
- `POL-02`: `required_sections` на артефакте с `directory: true` — ошибка конфигурации.
- `PIN-01`/`ART-03`/`EVL-02`: фильтр `__pycache__` переведён на `relative_to(root).parts` (pinning, plugins, trace, artifacts, eval, quarantine; тот же дефект — compare, reliability, runtime/fake, runtime/replay, runtime/submit); `eval.load_case()` ловит не-UTF-8 `idea.md`.
- `HV-03`: assert разделителя `--` в `_sandboxed()`.
- `QRN-02`: special files в `hash_skill_dir()`; дубли name/path в `verify_lock()`; `purge_quarantined_skill()` снимает read-only и возвращает фактический результат.
- `SBX-03`: `reject_symlink_chain()` для `read_only` и `staged` путей.
- `ISO-04`: удаление временного каталога при устаревшем helper; ACL `u:<user>:r-x` на `/run/factory-executor` вместо chown на группу.
- `PRM-01`/`BRG-01`/`LOOP-03`: `UnicodeDecodeError` в `prompt.py`; `safe_write_text()` в replay; пять `c_long` в `prctl` и проверка `getppid()`; удалён мёртвый `add_spec()`; `--model` в opencode prompt-режиме.
- `SUB-02`: `task_for_path()` предпочитает активную задачу владельца-роли.
- `ST-02`: `_allowed_paths()` не расширяет файловую запись с суффиксом до каталога.
- `COR-01`: `_import_plan_state()` валидирует `task_id`.
- `JRN-02`: `..` отклоняется до `abspath`; не-UTF-8 и `NaN`/`Infinity` в `read_events()`.
- `UI-04`: `recovery_success_rate` в сравнении метрик; пауза закрывает SSE; без `revokeObjectURL` для HTTP-ссылок.
- `RAG-02`: `retrieve()` возвращает `[]` при отсутствии `index.json`.

### Проверено

- `ruff check factory/ tests/ scripts/`, `mypy`, `node --check factory/ui/static/app.js`, `scripts/check_text_hygiene.py`, `scripts/sync_nano_fixture.py --check` — чисто.
- Полный локальный `pytest` — 1317 passed, 4 skipped (1321 collected), exit 0; CI на `main` (волны 1–5) — зелёный, 13/13 job'ов.

---

## [1.3.3] — 2026-12-28

Пост-аудит исправления поверх v1.3.2 (`POST-01`..`POST-04`); регрессионные тесты — `tests/test_audit_v131.py` (36 тестов).

- `POST-01`: `host_verify._forbidden_execution_flag()` — `-help` добавлен к no-op флагам; разворачивание коротких бандлов (`pytest -qc`) применяется только к POSIX short-flag раннерам (`pytest`, `unittest`, `rspec`), поэтому `go test -race -count=1 -cover -short -timeout=30s -json` больше не отклоняется ложно как `-c`/`-h`.
- `POST-02`: `verification_is_stale()` — stage-level `VETO`/`STAGE_RESET`/отклоняющий `GATE_DECISION` на собственной стадии задачи (`s4_build`) инвалидирует task-вердикты этой стадии.
- `POST-03`: `mcp_server._reject_symlinks_between()` — компоненты проверяются от якоря вниз, поэтому симлинк, ведущий обратно к `allowed_root` (`loop -> allowed_root`), отклоняется.
- `POST-04`: адаптеры `hermes`/`opencode` монтируют prompt-файл read-only по resolved-пути; `--gate` в `approval-token` упоминает `artifact-rerecord`.

### Проверено

- `ruff check factory/ tests/ scripts/`, `mypy`, `node --check factory/ui/static/app.js`, `compileall`, `scripts/check_text_hygiene.py`, `scripts/sync_nano_fixture.py --check`, `factory doctor` — чисто.
- `tests/test_audit_v131.py` — 36 passed; полный локальный `pytest` — 1189 passed, 4 skipped (1193 collected), exit 0; CI на PR — зелёный.

---

## [1.3.2] — 2026-12-28

Закрытие повторного независимого code review `autonomous-sw-factory` v1.3.0 (39 находок, волны 1–4 — 31 пункт `RUN2/SEC2/ENG2/STA2/OPS2`); регрессионные тесты — `tests/test_audit_v131.py` (34 теста).

### Волна 1 — критические исправления данных и целостности верификации
- `RUN2-01`: `staging.promote()` не трогает `node_modules/.venv/target` и симлинк-каталоги; удаление файлов перенесено в rollback-блок.
- `RUN2-02`: `RecordingExecutor` передаёт `stage_id` и кэш в after-snapshot — `backups/` на `s_in` и неизменённые файлы не искажают кассету.
- `ENG2-08`/`ENG2-01..03`: `rework_scope()` в `factory/pipeline.py`; `verification_policy_errors()`, `verification_is_stale()` и `artifact_integrity_errors()` очищают вердикты, judgements и submissions всей цепочки `rework_to`, включая задачи переоткрытых стадий, при reject и VETO.

### Волна 2 — безопасность и границы доверия
- `SEC2-01`: в `SECRET_HOME_DIRS` добавлены `~/.config/factory` и `~/.local/state/factory`; маскируются кастомные `FACTORY_CHECKPOINT_DIR` и `FACTORY_OPERATOR_CONFIG` внутри `$HOME`.
- `SEC2-02`: `host_verify._forbidden_execution_flag()` сканирует флаги после `--`, запрещает `-list`, `--listTests` и связанные короткие флаги (`-qc`, `-qh`, `-qV`).
- `SEC2-03`: `quarantine` отклоняет симлинк-каталог/промежуточные симлинки и тратит JTI только после валидации lock-документа перед записью.
- `ENG2-04`: `artifact_rerecord` требует human-аппрувера из слота гейта и проверяет approver до токена; `matches` предпочитает владельца `role`.
- `ENG2-05`/`ENG2-07`: предполётные проверки гейта (включая свободный слот) вынесены в `_precheck_gate_approval()` до записи VERIFY.

### Волна 3 — рантайм, персистентность и hosted UI
- `RUN2-03`/`RUN2-04`: worktree-транскрипты и usage пишутся в `runtime/` контрольного прогона; `submit_work()` получает только существующие после merge пути. `staging.promote()` запоминает снимок скопированных файлов и применяет только реальные изменения staging: удаления и правки в staging переносятся (в rollback), прямые записи исполнителя не затираются.
- `STA2-01`: `backup` отклоняет симлинк `--output`, `restore_bundle()` работает под `.init-lock` с UUID-архивом, tar-имена нормализуются `posixpath.normpath`.
- `STA2-02`: `journal._normalise_artifacts()` отклоняет симлинки в строковых путях, pre-hashed записи проверяются лексически.
- `STA2-03`: `checkpoint` перехватывает битый UTF-8 `checkpoint.json`, сверяет подписанный checkpoint по `head_hash` и `event_count`.
- `OPS2-01`: Dockerfile создаёт `/data/checkpoints`.
- `OPS2-02`: UI SSE отдаёт приоритет `Last-Event-ID`, отклоняет симлинк журнала, ждёт `stopping.wait()`.
- `OPS2-03`: `app.js` — делегированные клики стадий/задач/журнала, проверка `seq`, ошибка в drawer вместо вечного «загружаю…».

### Волна 4 — укрепление среднего/низкого уровня, гигиена
- `SEC2-04`/`SEC2-05`: MCP — симлинк-якорь с учётом OS-симлинков, байтовый лимит stdin-буфера.
- `SEC2-06`: `root_helper` — allowlist окружения и `_read_limited()`.
- `SEC2-07`: `credential_proxy` проверяет percent-encoded и двойной unquote токена.
- `SEC2-08`/`RUN2-07`: `sandbox_capability()` повторяет реальные флаги `sandbox_command()`; `home_mask_args()` не создаёт каталоги в `~/.hermes` на хосте.
- `ENG2-06`: `gate_reject` тратит JTI после всех предполётных проверок.
- `RUN2-05`/`RUN2-06`: очистка staging и учёт usage при tamper-drift; убраны посторонние символы и опечатки.
- `STA2-04`: `paths` проверяет temp-dir раньше generic `runs`, ошибки `os.open` → `JournalError`.
- `STA2-05`: `acceptance_status()` использует `_status_is_pass()`.
- `STA2-06`: `policies` валидирует статические/шаблонные пути артефактов и запрещённые флаги в обоих путях.
- `STA2-07`: `plugins` проверяет промежуточные симлинки карточек.
- `STA2-08`: `reliability`/`trace` — один `load_pipeline()`, исключение `__pycache__`/симлинков, защита чтения `deliverable.md`, глубина скобок Rust-атрибутов.
- `OPS2-04`: UI ETag включает `limit` и штампы `spec.md`/`acceptance.md`/`traceability.json`.
- `OPS2-05`: eval отклоняет любые ссылки в seed, поддерживает multi-approver и named-human гейты в `_drive_run()`.
- `OPS2-06`: CLI валидирует `--timeout > 0`, положительные `--budget-*`, `0 <= --min-coverage <= 100`, автосборку индекса и симлинк/UTF-8 в `log audit`.
- `OPS2-07`: `check_text_hygiene.py` покрывает `.py/.js/.html/.yaml/.yml` в `factory/` и `scripts/`.
- `OPS2-08`: `[tool.mypy] files` расширены на `mcp_server`, `host_verify`, `quarantine`, `checkpoint`, `backup`, `policies`, `factory/engine/`; исправлены 13 ошибок типизации.

### Проверено

- `ruff check factory/ tests/ scripts/`, `mypy`, `node --check factory/ui/static/app.js`, `compileall`, `scripts/check_text_hygiene.py`, `scripts/sync_nano_fixture.py --check`, `factory doctor` — чисто.
- `tests/test_audit_v131.py` — 34 passed; полный локальный `pytest` — 1187 passed, 4 skipped (1191 collected), exit 0; CI на PR — зелёный.

---

## [1.3.1] — 2026-12-28

Остаточные пункты независимого code review батчей 1–5, выявленные повторной сверкой 78 находок по коду: `ENG-03`, `ENG-08`, `RUN-01`, `RUN-05`, `RUN-06`, `RUN-09`, `RUN-12`.

### Движок и верификация

- `ENG-03`: `verification_is_stale()` учитывает откат/вето на стадиях, которые переоткрывают субъект через всю цепочку `rework_to` (включая промежуточные стадии и task-level вердикты переоткрытого `s4_build`); `verification_policy_errors()` очищает вердикты и judgements всей цепочки, включая задачи. Freshness task-отчёта по-прежнему считается по полному набору хэшей текущих артефактов: отдельного verifier-handover события у задачи нет, поэтому неизменённая повторная сдача сохраняет вердикт.
- `ENG-08`: `artifact_integrity_errors()` очищает `submitted` и `task_submitted` для всей цепочки `rework_to` при `VETO` и отклоняющем `GATE_DECISION`, а также task-записи переоткрытых стадий.

### Рантайм и адаптеры

- `RUN-01`: task-ордера открывают на запись строго `deliverable.md` и `Allowed Files` (без файловых артефактов этапа), stage-ордера фильтруют и корневые артефакты по владельцу.
- `RUN-05`: параллельные worktree пишут prompt/usage/transcript в `runtime/` контрольного прогона, а не в worktree; prompt монтируется в `bwrap` read-only; `RunContext.step_token` включает `task_id` и используется в pid/usage/seq; outcomes прикрепляются к ошибке drift воркеров, чтобы usage не терялся.
- `RUN-06`: after-snapshot в `RecordingExecutor` получает `stage_id` и общий кэш, поэтому `backups/` на `s_in` и неизменённые файлы не искажают кассету.
- `RUN-09`: `TimeoutExpired` декодируется с `errors="replace"` в обоих адаптерах; bool-значения отбрасываются во всех token/cost полях Hermes.
- `RUN-12`: frontmatter карточки роли снимается построчно с нормализацией CRLF.

### Проверено

- `ruff check factory/ tests/ scripts/`, `mypy`, `node --check factory/ui/static/app.js`, `compileall`, `scripts/check_text_hygiene.py`, `scripts/sync_nano_fixture.py --check` — чисто.
- Полный локальный `pytest` — 1153 passed, 4 skipped (1157 collected), exit 0; регрессионные тесты добавлены в `tests/test_phase2_engine.py`, `tests/test_batch3_runtime_adapters.py`, `tests/test_runtime_adapters.py`, `tests/test_runtime_worktrees.py`.

---

## [1.3.0] — 2026-12-27

Закрытие независимого code review пяти батчей (`Audit/code_review_report_batch_1..5`, 78 находок).

### Безопасность (SEC-01..SEC-13)
- Закрыты обходы sandbox и `host_verify`, path traversal в плагинах и MCP, симлинк- и path-проверки в `quarantine`, строгая валидация аргументов `mcp_server`, `sha256`-контроль `root_helper`.
- `credential_proxy`: фильтрация кастомного `auth_header`, IPv6 в `sandbox_base_url`, права сокета без `os.umask`, лимит соединений и таймауты в `proxy_bridge`/`_Server`, очистка временного каталога при ошибке старта, корректный `Content-Length` для запросов и обрыва upstream.
- `root_helper`: stdlib `os.pidfd_open`/`signal.pidfd_send_signal` с fallback, типизированные `ctypes`-вызовы, завершение всей группы процессов при `_stop`.

### Движок и верификация (ENG-01..ENG-16)
- Запрет `veto()` на `escalated`/`blocked`, read-only `factory next`, синхронизация свежести вердиктов и `RISK_ACCEPTANCE`, кворум смешанных multi-approver гейтов, усиленный `artifact_rerecord`, сохранение JTI при ошибках, валидация графа задач и `pipeline.yaml`, `HelperError`/`sandbox_capability` в `doctor`, устранение гонки `init_run(force=True)`, проверки состояния и ролей, строгие HMAC-токены, `INV-06`.

### Рантайм, цикл и адаптеры (RUN-01..RUN-16)
- Закрыты обходы `Allowed Files` и прав ролей, drift-проверка до `promote_staging()` с rollback, исправлена сборка промптов и инструкций верификатора, `terminal` в toolset Hermes, параллельные worktree, защита путей в `ReplayExecutor`, multi-approver reject, staging, кодировки и учёт бюджета, `no_progress`, tripwire `guard.py`, `FakeExecutor`, блокировка и валидация `usage`/`evidence`/`submit`.

### Состояние, политики и интеграции (STA-01..STA-18)
- Укреплены `paths`, `journal`, `artifacts`, `config`, `state`; `backup`/`restore` под `run_lock` с сохранением прав; `policies` с отдельным `run_root`; валидация плагинов; read-only `checkpoint_state`; `gh_import`; Markdown-валидаторы; бюджет `usage_report`/`reliability`; симлинк-проверки `pinning`; `reject_task` и `check_allowed_files`; `metrics`/`compare`; атомарные `retrieval`/`knowledge`; блокировка `observability`; роли плагинов и многострочные Rust-атрибуты.

### Eval, UI, CLI и CI (OPS-01..OPS-15)
- `eval`: sandbox для `_run_checks()`, валидация seed-архивов, подсчёт тестов, `write_baseline()` без симлинков.
- UI: CSP без inline-стилей, бинарный SSE-reader с остановкой, кэш/ETag/экспорт/фильтры/deep-link, экранирование.
- CLI: ранняя валидация `--run-id`, `--max-steps`, `--timeout`, обязательные `--role`, `quarantine-approve` в `approval-token`.
- Проверки: `check_text_hygiene.py`, `sync_nano_fixture.py --fix`; CI: ruff по `scripts/`, проверка boundary-скипов, sdist-проверки; Docker healthcheck и persistent volume чекпоинтов.

### Проверено
- `ruff check factory/ tests/ scripts/`, `mypy`, `node --check factory/ui/static/app.js`, `compileall`, `scripts/check_text_hygiene.py`, `scripts/sync_nano_fixture.py --check` — чисто.
- Полный локальный `pytest` — 1141 passed, 4 skipped (1145 collected), exit 0; CI PR #48 — 13/13 проверок зелёные.

---

## [1.2.1] — 2026-12-26

Fix-kit пост-фикс аудита v1.2.0 (`Audit/post-fix-audit-v1-2-0.md`): укрепление read-only MCP-сервера и проверка относительных ссылок в Markdown.

### Безопасность
- `factory/mcp_server.py`: `arguments.runs_root` больше не может выйти за `--runs-root`, заданный при запуске сервера, и не может быть симлинком.
- `factory/mcp_server.py`: неожиданные исключения санитизируются (`internal error (<Type>)`), чтобы не раскрывать пути и детали хоста.
- `factory/mcp_server.py`: строка JSON-RPC длиннее 1 MiB отклоняется с ошибкой `-32700` с дренированием остатка строки; сервер продолжает обслуживать следующие запросы.

### Исправлено
- `factory/mcp_server.py`: `arguments` неверного типа (`[]`, `false`, `0`, `""`) возвращает JSON-RPC `-32602` вместо молчаливой коэрции в `{}`.
- `scripts/check_text_hygiene.py`: проверяет битые относительные Markdown-ссылки вне fenced-блоков (внешние схемы игнорируются).
- JSON-схемы инструментов MCP получили `additionalProperties: false`; `docs/mcp.md` описывает ограничения `runs_root` и лимит строки.

### Проверено
- `ruff check factory/ tests/ scripts/check_text_hygiene.py`, `mypy`, `python scripts/check_text_hygiene.py` — чисто; полный локальный `pytest` — 972 passed, 2 skipped, 0 failed (974 collected); CI PR #43 зелёный.

---

## [1.2.0] — 2026-12-26

Эргономика для ИИ-агентов по разделу 6 отчёта v1.1.1 (`Audit/specs/agent-ergonomics-mcp.md`): read-only MCP-сервер, единый `--json` конверт диагностических команд и CI-проверка текстовой/версионной гигиены.

### Добавлено
- `factory/mcp_server.py` — опциональный read-only MCP-сервер поверх stdio (JSON-RPC 2.0, только стандартная библиотека, без демона и сети). Инструменты: `factory_doctor`, `factory_status`, `factory_next`, `factory_verify`, `factory_reliability_check`. Мутирующие операции (`gate_approve`, `accept_risk`, `stage_reset`, `task_reset`, `quarantine scan --approved-by human:*` и др.) не выставляются: неизвестный инструмент возвращает `-32602`; ошибки инструментов не роняют сервер. Запуск: `python -m factory.mcp_server [--runs-root PATH]`. Документация подключения — `docs/mcp.md`.
- Единый `--json` конверт `{ok, errors, warnings, details}` для `factory doctor`, `factory quarantine scan`, `factory quarantine verify-lock` и `factory lock check`; человекочитаемый вывод и коды возврата сохранены. `factory doctor --json` теперь отдаёт конверт, прежние плоские поля перенесены в `details` (включая `strict`).
- `scripts/check_text_hygiene.py` + шаг `Text hygiene` в CI job `lint`: запрет stray CJK/Devanagari/Arabic, поиск смешанных кириллическо-латинских токенов (гомоглифов), проверка совпадения версии в `VERSION`, `README.md`, `README.en.md`, `PROJECT_STATUS.md`, `HANDOFF.md`. Скрипт печатает `файл:строка` и возвращает 1 при нарушениях; принудительно включает UTF-8 на Windows-консолях.
- Тесты: `tests/test_diagnostics_json.py`, `tests/test_mcp_server.py`, `tests/test_text_hygiene.py`; обновлены `tests/test_cli.py`, `tests/test_invariants.py`, снимок `tests/snapshots/cli_surface.json` (`quarantine --json`).

### Исправлено
- Два смешанных кириллическо-латинских токена в цитатах `CHANGELOG.md` переформулированы, чтобы текущее дерево проходило новую проверку.
- `MANIFEST.in` включает `PROJECT_STATUS.md` и `HANDOFF.md` — sdist проходит `check_text_hygiene.py` и тесты в чистом окружении.

### Проверено
- `ruff check factory/ tests/`, `mypy`, `python -m compileall -q factory/ tests/`, `python scripts/sync_nano_fixture.py --check`, `python scripts/check_text_hygiene.py` — чисто.
- Полный локальный `pytest` — 963 passed, 2 skipped, 0 failed (965 collected); CI PR #42 зелёный на Linux/Windows/macOS, включая lint, eval, integration и build.

---

## [1.1.2] — 2026-12-26

Fix-kit пост-ревью v1.1.1 (`Audit/`): закрыты подтверждённые находки Batch A (безопасность), Batch B (надёжность) и Batch C (документация/Unicode).

### Безопасность
- `gate_approve()`/`gate_reject()` больше не пропускают голую строку `approver="human"` без HMAC-токена `FACTORY_APPROVAL_KEY`; проверка идёт через `is_human_approver()` на всех 6 человеческих гейтах.
- `quarantine_skill()` для `CAUTION`-скилла с `approved_by="human:<id>"` требует JTI-токен действия `quarantine-approve`; CLI `factory quarantine scan` получил `--approval-token`.
- `factory/ui/data.py:_read_artifact()` отклоняет симлинки и выход за пределы каталога прогона.

### Надёжность и диагностика
- `checkpoint.py:sign_run()` берёт эксклюзивный lock на append в checkpoint store; store защищён от симлинков.
- `credential_proxy.load_settings()` при пустом upstream выдаёт `not configured` вместо ложной ошибки про `https`.
- `external_webhook` валидируется только как `https://`; `external_webhook`/`approval_ttl_seconds` помечены reserved в схемах и docstring.
- `policies.py` сообщает ошибку для шаблонных путей артефактов вместо молчаливой подстановки; Unix-сокет proxy создаётся под ограничивающей umask; `Dockerfile` копирует `scripts/`.

### Документация и тесты
- Исправлены 5 Unicode/текстовых дефектов в `CHANGELOG.md`; синхронизированы версии в `HANDOFF.md`, `PROJECT_STATUS.md`, `AGENTS.md`.
- Добавлены регрессионные наборы `tests/test_v111_security_fixes.py`, `tests/test_v111_reliability_fixes.py`; обновлён снимок CLI-поверхности.

### Проверено
- `ruff check factory/ tests/`, `mypy`, `scripts/sync_nano_fixture.py --check` — чисто; полный локальный `pytest -q` — 946 passed, 2 skipped, 0 failed (948 collected); CI PR #41 и `main` — зелёные.

---

## [1.1.1] — 2026-12-25

Batch 6: закрыты остатки независимого аудита v1.0.49 (`P0-06`, `P0-07`, `P1-12`, `P1-13`, `P1-15`, `P1-18`, `P1-20`, `P1-24`, `P2-03`, `P2-05`, `P2-08`), новые находки `NEW-01`–`NEW-12` и 8 пробелов тестового покрытия; сборка sdist теперь включает `scripts/`.

### Ядро и гейты
- Декларативный `require_code_replay` в `pipeline.yaml`/схеме для `s4_build` и `s5_acceptance`; семантические валидаторы в `artifact_rerecord` (`traceability`, `plan`, `acceptance`, `api_contract`, `skills_lock`); нормализация `./` в графе плана и приоритет задачи по `allowed_files`/`artifacts` при re-record; единый матчинг директорий `Allowed Files`; `task_id` в именах логов; смешанные гейты `[верификатор, human:<id>]` сначала закрывают ролевого аппрувера, затем останавливаются на человеке; `human:<id>` в `validate_pipeline()`.

### Безопасность рантайма
- `Fingerprint.drift()` разрешает только собственный отчёт верификатора в `--no-sandbox`; lock JTI открывается с `O_NOFOLLOW`; `policies.yaml` и `checkpoint.json` защищены от симлинков; `quarantine_skill()` отклоняет симлинк-каталог; `XDG_CONFIG_HOME`/`XDG_DATA_HOME` маскируются и проверяются в `_secret_home_collision()`; `credential_proxy` допускает loopback без ключа, шлёт `Host: host:port` и не переиспользует старый ключ/`api_mode` при `FACTORY_PROXY_UPSTREAM`; неизвестные ключи `credential_proxy` в `operator.yaml` отвергаются.

### Интеграции и UI
- `_trace_link_errors()` не требует новых тестов в brownfield до `s4_build` и ловит симлинки; `backup` включает корневые манифесты сборки; `trace.py` сохраняет URL в JS/TS-строках и игнорирует закомментированные Rust-тесты; плагинные роли валидируются по `role_id` и входят в `validate_roles()`; CLI `quarantine scan --approved-by human:<id>` для `CAUTION` возвращает `0` и честный `why`; `fake` берёт команду проверки из `plan.md` (включая не-Python); `quickstart --yes` включает sandbox по умолчанию; `ui/data.py` считает `timeseries(event)` за один проход и санитизирует абсолютные пути в ошибках.

### Документация и тесты
- Исправлены устаревшие бюджеты, опечатки и комментарии; добавлен `tests/test_batch6_hardening.py` (35 регрессионных тестов, включая 8 ранее непокрытых пунктов аудита); обновлены `tests/test_runtime_trust_boundary.py` и `tests/test_ui.py`.

### Проверено
- `ruff check factory/ tests/`, `mypy`, `python -m compileall -q factory/ tests/`, `python scripts/sync_nano_fixture.py --check` — чисто.
- Полный локальный `pytest -q` — зелёный (2 skipped, 0 failed); CI на PR #40 и на `main` — зелёный.

---

## [1.1.0] — 2026-12-25

Закрытие независимого аудита v1.0.49 (батчи 1–5): целостность гейтов и верификации, универсальный brownfield без привязки к Tauri/Rust, внешний операторский конфиг, усиление границ доверия рантайма, починка плагинов, `human:<id>`, карантина, `doctor` и UI, очистка eval/CI/ролей/документации.

### Безопасность и целостность ядра
- **Гейты (`engine/gates.py`, `engine/submit.py`):** `stage_reset` проверяет HMAC-токен по `stage_id` (паритет с CLI `approval-token --action reset`); повторная сдача продюсером сбрасывает частичные апрувы на multi-approver гейте; `artifact_rerecord` запрещает перезапись `report: verification` и валидирует изменённый артефакт; `evaluate_policies()` вызывается до записи `VERIFY PASS`; JTI-store защищён от симлинков и очищает протухшие записи.
- **Верификация (`engine/verification.py`, `verify/core.py`):** `s5_acceptance` требует исполнимый host-replay; `_verdict_is_fresh()` учитывает root-артефакты; `verify_run()` проверяет целостность всех принятых стадий, а не только запрошенной.
- **Конфигурация (`config.py`, `artifacts.py`, `pipeline.py`):** `_normalize_gate()` сохраняет `external_webhook`/`approval_ttl_seconds`; ключ кэша артефактов учитывает `pipeline.yaml` и плагины; исправлен сплит `<br>` в таблицах плана; `resolve_path()` проверяет containment; `validate_pipeline()` знает роли плагинов.

### Универсальный brownfield и операторская конфигурация
- **Per-run `artifact_paths`:** убраны `app/src-tauri/*` из `pipeline.yaml` (`brownfield` больше не привязан к Tauri/Rust, бюджет 120 мин); пути исходников/тестов задаются `factory init/run --src-dir/--tests-dir` или `artifact_paths` в `case.json`, хранятся в `state.json`; `init_run` не создаёт `product/*` в brownfield; все потребители ядра, верификатора, рантайма, backup, trace, host replay, prompt и UI используют `load_run_artifacts()`.
- **Внешний операторский конфиг:** `api.tokenlab.amd.com`/`AMD_API_KEY` удалены из `budget.yaml`; добавлены `FACTORY_OPERATOR_CONFIG`/`~/.config/factory/operator.yaml` (вне `factory.lock`) для провайдеров, портов, auth-заголовков и `verify_commands`; `credential_proxy.py` развязан от `~/.hermes`: для `hermes` читает `~/.hermes/config.yaml`/`.env`, для `opencode` — `opencode.json(c)` и `auth.json` (переменная `{env:NAME}` поддерживается), поддерживает `http` loopback/кастомные порты по явному разрешению и корректный auth-заголовок по транспорту; расширен allowlist тест-раннеров.
- **Полиглотная traceability:** `trace.py` и `artifacts._trace_link_errors()` поддерживают Rust inline/макросы, Go, JS/TS и очистку комментариев.

### Границы доверия рантайма, плагины, UI
- **Изоляция и worktree/replay/guard:** ACL отзываются с `artifacts/verification` и `tasks/*/verification`, `EXECUTOR_WRITE_DIRS` вычисляются из `artifact_paths`; `root_helper.py` использует `_write_all()`; `guard.py`/`replay.py`/`worktree.py` защищают `checkpoint.json`, `AUDIT_TRAIL.md`, `checks/` и witness-каталоги; rollback пишет через `write_bytes_nofollow`; параллельный merge проверяется `Fingerprint`; уникальные `usage-<task>-<seq>.json`; промпт исполнителя передаётся read-only файлом (`--query-file` / `--file`), а не через argv (обрезка 100 КБ снята); Hermes-маски вынесены за пределы общего sandbox, `XDG_CONFIG_HOME` маскируется; системные корни песочницы включают `/nix`, `/var`, `/srv`, алиасы сокетов (`/var/run` → `/run`) дедуплицируются; флаги адаптеров объявляются в самих адаптерах, Hermes-поля `doctor` вынесены в `executor_masks.hermes`.
- **Политики, чекпоинты, карантин:** `policies.py` проверяет симлинки и `root`; `checkpoint.py` обнаруживает `missing_store`, создаёт файл сразу с `0o600` (fchmod до rename) и читает журнал под `run_lock`; `quarantine.py` поддерживает `CAUTION + human:<id>`, лок на `skills-lock.json`, проверку симлинков в `verify_lock()`, имя сканера в lock и параметр `--min-coverage` вместо жёсткого `95.0`.
- **Плагины и `human:<id>`:** единый резолвер карточек ролей (builtin + plugins) и валидация карточек плагинов; именованные люди `human:<id>` распознаются как человеческие гейты; `doctor` считает шаблоны/схемы из `PACKAGE_ROOT`, не запускает `sudo -n`/`systemd-run` и не создаёт Hermes-каталоги вне Hermes.
- **UI:** санитизация HTTP 500, проверка Host на write-методах и `Host: None`, `gate_approver` из `approvers`, ETag time-series с учётом `metrics`, версионированные URL статики и content-ETag/no-cache, кэшированный `_pipeline()`, лимит 16 одновременных SSE-соединений (503 при превышении).

### Eval, роли, документация и чистка
- **Eval/CI:** fake-eval в CI использует `eval/baseline.json`; `baseline-hermes.json` очищен от фейковых записей; env для `_product_tests()`/`_run_checks()` санитизирован (`sandbox_env`), `_product_tests()` исполняется в `bwrap` (`--unshare-net`, fail-closed на Linux без песочницы), fake-исполнитель берёт путь тестов из реестра и команду из `plan.md`; `PINNED_COMMIT` убран из проверки кейса; парсер тестов поддерживает pytest/unittest/cargo/Go/JS-TS/ctest; `_artifact_errors()` проверяет произвольный per-task артефакт; `sync_nano_fixture.py` не привязан к `TASK-001/002`; `--executor-user` помечен EXPERIMENTAL в CLI и `docs/runtime.md`.
- **Тяжёлые seed-кейсы:** `brownfield-proxy-mini`, `nano-product-mini`, `product-mini` заменены компактными универсальными синтетическими seed'ами (<50 КБ, Python) без 10 МБ чужого Tauri/Rust-репозитория; обновлены `expected.json`, `constraints.md`, `idea.md` и проверки.
- **Роли и документация:** карточки ролей переведены на brownfield-нейтральные формулировки, убран `factory.cli` и жёсткий пин `SkillSpector 2.12.0`; `TECHNICAL.md` удалён (канонический `TECHNICAL_README.md`); исправлены битые ссылки, дубль `## 5.` в `PIPELINE.md`, бюджеты, `ИНВ-09` → `INV-09`, опечатки и личные имена в тестах/примерах; эталон `examples/nano-todo` пересобран с относительными путями в журнале.

### Тесты
- Добавлены регрессионные наборы `tests/test_batch1_core_gates.py`, `tests/test_batch2_universal_brownfield_operator.py`, `tests/test_batch3_security_plugins_ui.py`, `tests/test_batch4_eval_roles_docs.py`; обновлены существующие тесты под новые контракты.

### Проверено
- `python3 -m compileall -q factory/`, `node --check factory/ui/static/app.js`, `ruff check factory/ tests/`, `mypy` — чисто.
- Полный локальный `pytest -q` — **903 passed, 2 skipped, 0 failed** (собрано 905), 2026-12-25.

---

## [1.0.49] — 2026-12-18

Два edge case, закрытых после релиза v1.0.48.

### Исправлено

- **Верификация (`factory/verify/core.py`):** `judgements` очищается при `STAGE_RESET` и `VETO`, поэтому `RISK_ACCEPTANCE` больше не может сослаться на вердикт, отменённый сбросом стадии или вето. При отклоняющем `GATE_DECISION` история сохраняется: эскалация по-прежнему может назвать переопределённый вердикт.
- **Root-helper (`factory/runtime/root_helper.py`):** проверка `PKEXEC_UID` использует `os.path.lexists`, поэтому битый (dangling) симлинк на polkit-правило больше не обходит защиту от перезаписи. Поведение остаётся fail-closed.

### Тесты

- Добавлены регрессии для `RISK_ACCEPTANCE` после `STAGE_RESET` и `VETO`, а также для битого симлинка в `_install_policy`.

### Проверено

- `python3 -m compileall -q factory/`, `node --check factory/ui/static/app.js`, `ruff check factory/ tests/`, `mypy` — чисто.
- Полный локальный `pytest -q --timeout=180` — **849 passed, 1 skipped, 0 failed** (собрано 850; скип — probe-зависимый тест границы в окружении без рабочего `--unshare-net`), 2026-12-18.

---

## [1.0.48] — 2026-12-18

Исправления по независимому аудиту v1.0.47 (8 атомарных патчей `autonomous-sw-factory-v1.0.47-security-patches`): критические баги ядра, уязвимости безопасности/изоляции, дефекты рантайма и ошибки CI/документации.

### Исправлено

- **Файловые пути (`factory/paths.py`):** закрытие directory FD при ошибках, потокобезопасные имена временных файлов, `unlink` при ошибке записи, отказ от раннего `.resolve()` до `O_NOFOLLOW`.
- **Движок (`engine/gates.py`, `engine/core.py`):** устранена десинхронизация `blackbox.jsonl`/`state.json`, очистка частичных апрувов при `veto()` и `gate_reject()`, валидация пустого `reason` в `task_reset()`, переоткрытие задач промежуточных стадий в `_reset_rework_chain()`, исправлен сплит `<br>`.
- **Верификация (`verify/core.py`, `verify/artifacts.py`, `engine/verification.py`):** смешанные гейты `["02-independent-verifier", "human"]`, полная привязка артефактов в `_binding_errors()` (решение обязано покрывать каждый принятый путь), сброс устаревших вердиктов после reset/veto/rework/reject, парсер 4-польных `default:` ACL в `getfacl`, хронологический порядок `ARTIFACT_RERECORD`; risk acceptance после эскалации по-прежнему называет переопределённый вердикт.
- **Безопасность (`runtime/worktree.py`, `quarantine.py`, `backup.py`, `journal.py`):** валидация `task_id`, сохранение `/` у директорий и проверка симлинков до `.resolve()` при merge; запрет `__pycache__`, защита `.quarantine` и fail-closed дефолты; лимиты decompression bomb и потоковая распаковка бандлов; path-traversal проверка dict-артефактов и фикс пустого `{}` `state.json`.
- **Изоляция (`runtime/root_helper.py`, `runtime/sandbox.py`, `runtime/isolation.py`, `credential_proxy.py`):** запрет перезаписи polkit-правила через беспарольный `pkexec` (повторная установка идентичного правила идемпотентна); разрешение пути до проверки `COMMAND_PREFIXES`; поддержка `aarch64` (`SYS_capset = 91`); `_write_all`; `--tmpfs` для `~/.hermes/{cache,logs,installs}` и проверка симлинков `HERMES_HOME_READ_ONLY`; проверка `host == upstream_host` и `settimeout`; удаление деструктивного `-m m::--x` из `setfacl` и таймаут `subprocess.run`.
- **UI (`ui/server.py`, `ui/static/app.js`):** удалён `index.html` из `STATIC_FILES` (закрыт обход CSP/nonce через `/static/index.html` → 404), экранирование `esc()` в `innerHTML`-интерполяциях, санитизация HTTP 500, обработка `OSError` в SSE.
- **Рантайм и CLI:** краш `TypeError` в `retrieval.py`; поддержка русского `Код возврата` в `reliability.py`; сабмит `per_pattern`-артефактов в `runtime/submit.py`; проверка симлинков до `.resolve()` в `replay.py`; `run_id` вместо `case["id"]` в `eval.py`; `run_lock` и обратный поиск в `checkpoint.py`; fail-closed `host_verify.py`; `KeyError` в `pipeline.py`; удаление жёстко заданного `"anony"` в `setup_executor.py`; чистка `warnings` в `doctor.py --strict-lock`.
- **CI и документация:** убран дублирующий прогон `pytest` и неиспользуемый Rust из `.github/workflows/ci.yml`, добавлены `timeout-minutes`, `mktemp`, `integration` в `build.needs`; `LICENSE` добавлен в `Dockerfile`; удалён сторонний upstream `a6api666.top` из `factory/budget.yaml`; исправлены ссылка на `factory verify` в карточке верификатора, незакрытый code fence в `PIPELINE.md`, опечатки смешанных алфавитов и перевёрнутый порядок `verify`/`submit` в гайдах адаптеров.

### Тесты

- Обновлены тесты под новые безопасные контракты: `/static/index.html` → 404; `--tmpfs` для `~/.hermes/{cache,logs,installs}` (эфемерность, без persist на хосте); строгая валидация пути команды root-helper (`..`, несуществующий путь, префикс `/usr`/`/opt`); `doctor` для чужого проекта изолирован от состояния установленного root-helper.

### Проверено

- `python3 -m compileall -q factory/`, `node --check factory/ui/static/app.js`, `ruff check factory/ tests/`, `mypy` — чисто.
- Полный локальный `pytest -q --timeout=180` — **846 passed, 1 skipped, 0 failed** (собрано 847; скип — probe-зависимый тест границы в окружении без рабочего `--unshare-net`), 2026-12-18.
- `factory doctor` в CI/на чистой машине — `DOCTOR OK`; на машине с ранее установленным root-helper требуется переустановка helper'а (`factory setup-executor` с `sudo install`), чтобы снять hash mismatch.

---

## [1.0.47] — 2026-12-17

Исправления поверх v1.0.46 после проверки в целевой среде: sandbox bwrap больше не ломается на маске сокетов (`--ro-bind / /` заменён на отдельные ro-bind системных директорий), credential proxy allowlist дополнен `a6api666.top`, тест `test_sandbox_wraps_with_a_narrow_view` обновлён под новый формат маунтов. Дополнительно установлен `factory-root-helper` в `/usr/local/libexec` (polkit) — `factory doctor` → DOCTOR OK.

-- 

## [1.0.46] — 2026-12-17

Исправления по глубокому code review v1.0.45: одна Critical-уязвимость, две неработающие заявленные функции и High-дыры в границе доверия. Все находки воспроизведены исполняемым кодом до исправления и закрыты регрессионными тестами.

### Исправлено

- **UI (Critical):** `/static/` отдавал произвольные файлы оператора (`/static/../server.py`, `/static//etc/passwd` → 200), в том числе исполнителю из песочницы через loopback. Статика теперь — закрытый allowlist из трёх файлов с resolve/containment-проверкой; запросы с чужим `Host` (DNS rebinding) получают 403 до маршрутизации, SSE включён.
- **Multi-approver гейты (P0):** частичное одобрение писало вердикт `PARTIAL`, которого не было в журнале, схеме и типах, — первый же аппрув при `required_approvals ≥ 2` падал и сжигал токен. `PARTIAL` — первоклассный вердикт (только `GATE_DECISION` с evidence), импорт плана s3 — только при полном одобрении, частичное одобрение не делает PASS верификатора устаревшим. На стадиях с верификацией со-аппрувер может контрассигновать только уже записанный свежий PASS верификатора; смешанные списки аппруверов (`verifier + human`) поддерживаются.
- **`factory veto` (P0):** падал с `TypeError` после коммита в журнал (`veto()` возвращала `None`); повтор команды дважды инкрементировал счётчик. Возвращает событие журнала.
- **JTI replay-защита:** токен верифицируется до run lock и тратится внутри него после всех предусловий (отклонённое решение токен не сжигает); хранилище потраченных JTI fail-closed при порче и защищено файловым локом с fsync-атомарной заменой — конкурентная двойная трата и тихое отключение защиты закрыты.
- **Root-helper:** `run-as`/`install-env`/`stop` принимают только выделенный аккаунт исполнителя (gecos-маркер + nologin-шелл); чужие системные аккаунты не адоптируются, команды — только root-owned бинарники под `/usr`/`/opt`. `_stop` переписан на рабочий pidfd-путь (syscall 424 вместо 436, pid из fdinfo, SIGTERM с грейсом → SIGKILL); сброс привилегий реален (NO_NEW_PRIVS + пустой bounding set до смены uid, capset после).
- **Credential proxy:** проверка префикса пути — по нормализованному пути (`/v1/../admin` и кодированные варианты отклоняются); токен принимается только точным совпадением в заголовке, подстановка ключа в query удалена. OpenCode подключён через прокси (сеть песочницы закрыта, сгенерированный `opencode.json` несёт только одноразовый токен; поддерживаются openai-compatible upstream'ы).
- **Witness-граница:** producer больше не может подделать отчёт верификатора — `unsafe_producer_path` запрещает witness/control-plane пути в плане, импорте (включая GitHub-метки) и writable-записях; staging судит защиту по полному пути и читает файлы через один `O_NOFOLLOW` fd (TOCTOU).
- **Песочница и host replay:** capability probe вместо проверки наличия bwrap (бинарник без рабочего `--unshare-net` больше не обвиняет верификатора); replay fail-closed — на Linux недоступная песочница и пустой `verify_commands` блокируют PASS, ошибки несовпадения несут хвост вывода хоста. Окружение исполнителя — allowlist; маски секретов расширены (OpenCode, gcloud, azure, terraform, vault, браузерные профили); маскируются сокеты Docker/Podman, session bus, systemd private и gpg-agent; несуществующие verification-каталоги получают read-only mount point под staged-деревьями; bwrap вызывается по абсолютному пути (executor-user режим).

### Тесты

- Новые: `tests/test_multi_approver.py` (9 тестов: partial→PASS, цикл после reject, replay, s3 без импорта, CLI veto, битый JTI store, конкурентная трата), traversal/Host-тесты UI, маркер/pidfd-тесты root-helper, нормализация и origin-form прокси, матрица witness-путей и promotion, probe/fail-closed тесты host replay, маски сокетов и verification mount point. Тест единого источника истины связывает enum'ы схемы, журнала и типов.
- Replay-зависимые тесты скипаются по capability probe в окружениях, где bwrap не может `--unshare-net`, вместо ложных падений.

### Проверено

- Полный локальный pytest: **806 passed, 29 skipped, 0 failed** (собрано 835; скипы — probe-зависимые в VM без рабочего `--unshare-net`); `ruff check factory/ tests/` и mypy (скоуп конфига) чисты; `factory doctor` → DOCTOR OK с честным отчётом пробы песочницы.
- Живые воспроизведения исходных эксплойтов после исправлений: traversal → 404, чужой Host → 403, veto возвращает событие и считает один раз.

---

## [1.0.45] — 2026-12-12

Задача 3.5: Hosted runtime — docker-compose контур (образ движка + read-only UI) как опция развёртывания поверх локальной установки. Фаза 3 плана (HANDOFF) закрыта.

### Новое

- **`Dockerfile`:** образ из пакета (`python:3.12-slim`, `pip install ".[xlsx]"`), явный список копируемых файлов вместо `COPY . .`, непривилегированный пользователь `factory` (uid 10001), `HEALTHCHECK` на `GET /health` (v1.0.44), `ENTRYPOINT ["factory"]`, по умолчанию — UI на `/data/runs`.
- **`docker-compose.yml`:** сервис `factory-ui` публикует порт только на `127.0.0.1` хоста (`${FACTORY_UI_PORT:-8420}`), тома прогонов/спанов смонтированы read-only, rootfs read-only + tmpfs `/tmp`, `cap_drop: ALL`, `no-new-privileges`. CLI-контур — сервис `factory` за профилем `cli`: те же тома на запись плюс кассеты replay; `FACTORY_SPANS_PATH` по умолчанию пишет в том спанов, `FACTORY_APPROVAL_KEY` пробрасывается из окружения хоста с пустым дефолтом (fail-closed без ключа, как на хосте) и UI-сервису не выдаётся вовсе.
- **`.dockerignore` / `.env.example`:** `.env`, `.git`, `runs/` и кэши исключены из контекста сборки; шаблон окружения без значений секретов. `Dockerfile`, `docker-compose.yml`, `.env.example` и `.dockerignore` включены в sdist (`MANIFEST.in`).
- **`docs/hosted-runtime.md`:** быстрый старт, тома, секреты и граница безопасности: контейнер заменяет развёртывание, а не доверенную границу исполнителя — живые `hermes`/`opencode` с bwrap и credential proxy остаются на хосте, запуск агента в контейнере с `--no-sandbox` документацией не поддерживается; допустимы `fake`/`replay` и read-only команды движка.

### Тесты

- **`tests/test_hosted_runtime.py`** (новый, 7 тестов): non-root `USER` и healthcheck в Dockerfile; отсутствие широких `COPY` и секретных `ENV`; loopback-only публикация, read-only rootfs, `cap_drop: ALL` у UI и отсутствие у него ключа аппрува; CLI-сервис за профилем, проброс ключа пустым дефолтом; `.dockerignore` и пустой секрет в `.env.example`; `docker compose config -q` при доступном демоне. Живой `/health` из контейнера проверяется приёмочным прогоном (`docker compose up` + curl), не юнит-тестом.

### Проверено

- Полный локальный pytest: **729 passed, 0 failed**; `ruff check factory/ tests/` и mypy (скоуп конфига) чисты; `factory doctor` → DOCTOR OK.
- Docker: `docker compose config -q` валиден; образ собран (201 MB), `GET /health` из контейнера → `{"status":"ok","version":"1.0.45"}`; в CLI-контуре проверены `doctor` (DOCTOR OK, честные WARNING про отсутствующий в образе bwrap), `init` и `status` на томе прогонов. sdist содержит `Dockerfile`, `docker-compose.yml`, `.env.example`, `docs/hosted-runtime.md` и новый тест.

---

## [1.0.44] — 2026-12-12

Задача 3.4: Observability — спаны ключевых операций с OpenTelemetry-совместимыми атрибутами, structured logging, health endpoint UI.

### Новое

- **`factory/observability.py`:** `Span`/`SpanRecorder`/`record_span` без зависимости от otel-пакета. Атрибуты плоские скалярные (`factory.stage`, `run.id`, …), `trace_id`/`span_id` — hex; `None`-значения отбрасываются. Завершённые спаны пишутся JSONL-append'ом через `write_bytes_nofollow` (путь-симлинк отклоняется). Наблюдаемость opt-in: `FACTORY_SPANS_PATH` или `--spans-path` у `factory run`/`factory eval`; без них прогон ничего не записывает и не меняется.
- **Интеграция в `factory/runtime/loop.py`:** спан `factory.run_loop` закрывается в `finish()` на всех выходах цикла; спан `factory.executor.execute` — на каждый вызов исполнителя (дочерний, общий `trace_id`), при исключении — со статусом `error`. Спаны — хост-телеметрия рядом с прогоном, не события журнала. Вызовы исполнителей в `--parallel-tasks` (worktree) спанами не покрыты — граница задокументирована.
- **Structured logging:** `JsonFormatter` в `factory/logging.py` теперь несёт все поля из `extra=` вызова, а не фиксированный список (`mode`, `step`, `status`… больше не теряются); формат включается прежним `FACTORY_LOG_FORMAT=json`.
- **`GET /health` в UI:** liveness (`{"status": "ok", "version": …}`) без чтения данных прогонов; POST — общий read-only отказ 405.
- **`docs/observability.md`:** формат спанов, включение, границы.

### Тесты

- **`tests/test_observability.py`** (новый, 12 тестов): спан ok/error (ошибка при исключении, исключение пробрасывается); JSONL-запись; симлинк-путь отклоняется; `from_env` только при конфигурации; loop пишет executor+loop спаны с parent-связью и атрибутами; crash исполнителя закрывает оба спана в `error`; без recorder'а loop ничего не записывает; JSON-форматтер несёт произвольные `extra`-поля и `exc`; `/health` отвечает без прогонов и отказывает на POST. Дубли `run_case`/`_drive_run` в `tests/test_eval.py` обновлены под новый kwarg `span_recorder`.

### Проверено

- Полный локальный pytest: **722 passed, 0 failed**.
- `ruff check factory/ tests/` и `mypy` (строгий скоуп конфига) чисты; `factory doctor` → DOCTOR OK.

---

## [1.0.43] — 2026-12-12

Задача 3.3: Deterministic replay — `ReplayExecutor` проигрывает записанный прогон с фиксированными ответами исполнителя, без модели и сети.

### Новое

- **`factory/runtime/replay.py`:** кассета шагов — идентичность work order (run, action, stage, task, role), результат шага (exit code, stdout/stderr, summary, usage) и дельта файлов по содержимому (base64 + sha256) в двух областях: staging-дерево (откуда loop промоутит файлы настоящих исполнителей) и рабочее дерево прогона (куда fake пишет напрямую), за вычетом контрольных файлов движка. Схема кассеты — `replay-cassette.schema.json` (19-я), `EXPECTED_SCHEMAS` 18 → 19.
- **`RecordingExecutor`** оборачивает любой живой исполнитель и переписывает кассету после каждого шага (упавший прогон сохраняет завершённые шаги; параллельные шаги сериализуются локом в порядке завершения).
- **`ReplayExecutor`** fail-closed: несовпадение идентичности work order, битый sha256 содержимого, защищённый путь (`state.json` и т.п. — из `guard.PROTECTED_FILES`), путь вне прогона/симлинк наружу, отсутствующая/исчерпанная кассета → `RuntimeFailure`. Все проверки движка на пути (артефакты, верификатор, гейты, бюджет, drift) работают как в живом прогоне.
- **CLI:** `--executor replay --replay-from <cassette>` и `--record-replay <cassette>` для любого живого исполнителя в `factory run`/`factory eval` (общие executor-аргументы); replay нельзя одновременно записывать.
- **`docs/replay.md`:** формат, команды, границы (тот же run-id, последовательные прогоны; replay доказывает детерминированность движка, не модели).

### Тесты

- **`tests/test_replay.py`** (новый, 12 тестов): полный nano-прогон — запись fake-исполнителем в кассету → replay в свежем прогоне с тем же run-id: деревья артефактов байт-в-байт совпадают (кроме производных от журнала), кассета исчерпана, `verify --require-gate` зелён; кассета переписывается после каждого шага; запись по областям staging/run; запись и replay удалённых файлов; битый sha256 и несхемная кассета отклоняются при загрузке; отсутствующая кассета; mismatch идентичности (run_id); исчерпание; кассета с `state.json` отклоняется; traversal-путь не пишет наружу; CLI-builder (требует `--replay-from`, запрещает record-replay на replay).

### Проверено

- Полный локальный pytest: **710 passed, 0 failed**.
- `ruff check factory/ tests/` и `mypy` (строгий скоуп конфига) чисты; `factory doctor` → DOCTOR OK; эталон `examples/nano-todo` проходит `verify --stage s9_learn --require-gate`.

---

## [1.0.42] — 2026-12-11

Задача 3.2: Pipeline pinning — `factory.lock` с tree-sha256 по файлам определения конвейера.

### Новое

- **`factory/pinning.py`:** per-file sha256 (CRLF → LF нормализация, как в хеше каталога скилла; симлинки в запиненном дереве запрещены) по `pipeline.yaml`, `artifacts.yaml`, `budget.yaml`, `models.yaml` и деревьям `roles/`, `templates/`, `schemas/`; tree-sha256 поверх отсортированных `path\0hash` записей. Python-код не пинится (его трекают версия пакета/VCS).
- **CLI `factory lock generate|check [--lock PATH]`** (34-я команда): generate пишет лок (по умолчанию `factory/factory.lock`) и печатает `{status, lock_path, tree_sha256, files}`; check возвращает `{status: ok|absent|mismatch|invalid, problems, …}` с построчными `changed:`/`added:`/`removed:` и exit 1 при mismatch/invalid. Схема лока — `factory-lock.schema.json` (18-я), `EXPECTED_SCHEMAS` 17 → 18.
- **Doctor INV-09:** лока нет — находки нет (чистое дерево без `factory.lock` зелёно, как раньше); расхождение с диском — warning; битый/несхемный лок — error. `factory doctor --strict-lock` повышает расхождение до ошибки без полного `--strict`.
- **`docs/pinning.md`:** что пинится, команды, таблица поведения doctor, граница (лок — артефакт оператора, движок не перегенерирует его сам).

### Тесты

- **`tests/test_pinning.py`** (новый, 10 тестов): покрытие ровно запиненного дерева и детерминированность; write→check ok; отсутствие лока не проблема; changed/added/removed + INV-09 warning; CRLF-чекаут сходится; битый лок — INV-09 error; симлинк запрещён; `doctor --strict-lock` промоутит INV-09; CLI generate/check roundtrip на настоящем дереве и absent-check.

### Проверено

- Полный локальный pytest: **698 passed, 0 failed**.
- `ruff check factory/ tests/` и `mypy` (строгий скоуп конфига) чисты; `factory doctor` и `factory doctor --strict-lock` на чистом дереве без лока → DOCTOR OK (exit 0).

---

## [1.0.41] — 2026-12-11

Задача 2.7 и оставшиеся отложенные пункты независимого аудита 2026-12-09: autonomy level (множитель attempt-лимитов), паттерн `approved_by` в локе скиллов, `--pretty` у reliability check. Разбор всех вердиктов — `docs/reliability-autonomy.md` (дополнение v1.0.41).

### Новое

- **Autonomy level:** `factory init --autonomy-level strict|balanced|aggressive` (по умолчанию `strict` ×1 — прежнее поведение). `balanced` ×2, `aggressive` ×3 только в `nano`; противоречие чисел аудитора сведено в множитель от заданной базы. Уровень замораживается в `state.json` (опциональное поле схемы — старые прогоны без него читаются как `strict`), применяется в `reject_task` и `gate_reject` (поверх min(stage, veto-cap)), пишется в INIT-событие. Невалидные комбинации отклоняются до создания прогона. Гейты, аппруверы, JTI и `action: blocked` не меняются — авто-recover из эскалации по-прежнему отклонён; blocked work order цитирует эффективное значение (`recovery.max_attempts` + `recovery.autonomy_level` в схеме work order), `factory budget --run-id` показывает уровень и множитель.
- **`approved_by`:** схема лока скиллов требует `human:<id>` или `auto:skillspector`; `validate_approved_by` в карантине отказывает до скана. Локи с иными историческими форматами аппрувера перестанут валидироваться (переписать в одну из двух форм) — это ужесточение против отчёта §2.1.2.
- **`factory reliability check --pretty`:** принят как явный совместимый флаг (future-patch 01); вывод и так печатался с `indent=2`, байт-в-байт тот же.
- **Скилл `reliability-autonomy`:** протокол `autonomy-gates.md` обновлён под autonomy level и пересканирован штатным карантином (`SAFE/LOW`, complete, coverage 100, `--no-llm`); `skills-lock.json` и `verify-lock` обновлены.

### Тесты

- **`tests/test_autonomy_level.py`** (новый, 10 тестов): strict по умолчанию и запись в INIT; balanced ×2 на задачах (6-й reject) и на гейте (6 попыток при базе 3); aggressive ×3 и nano-only с отказом до создания каталогов; неизвестный уровень; прогон без поля = strict; blocked work order с эффективным лимитом и `action: blocked`; CLI init/budget; `--pretty` = обычный вывод.
- **`tests/test_quarantine.py`** (+3): `validate_approved_by` принимает/отклоняет формы, плохой аппрувер не запускает скан, схема лока отклоняет неконформный `approved_by`.

### Проверено

- Полный локальный pytest: **688 passed, 0 failed**.
- `ruff check factory/ tests/` и `mypy` (строгий скоуп конфига) чисты; `factory doctor` → DOCTOR OK; `factory quarantine verify-lock` — OK после перескана скилла.
- Эталон `examples/nano-todo` (state без `autonomy_level`) проходит прежние проверки без перегенерации.

---

## [1.0.40] — 2026-12-10

Задача 3.1: Plugin system — роли из `~/.factory/plugins/` мержатся в pipeline.

### Новое

- **`factory/plugins.py`:** discovery плагинов (`$FACTORY_PLUGINS_DIR` или `~/.factory/plugins/`), валидация `plugin.yaml` новой схемой `plugin.schema.json` (17-я), проверка карточек (существование + внутри каталога плагина). Плагины — данные, код плагинов движком не исполняется.
- **Мердж в `load_pipeline`** (в fingerprint кеша добавлен fingerprint дерева плагинов): роли → `modes[*].roles` объявленных режимов (`"*"` у enterprise разворачивается), назначения `stages:` → роли стадии и per-mode `stage_roles` overrides. Без каталога pipeline байт-в-байт встроенный. Fail-closed: схема, дубль builtin-роли, карточка вне каталога/отсутствует, чужая роль в назначениях, неизвестные стадия/режим → `ConfigError` при загрузке.
- **Doctor:** INV-05 не ругается на плагинные роли (карточки валидирует загрузчик плагинов); встроенный реестр `factory/roles/` не меняется. `EXPECTED_SCHEMAS` 16 → 17, счётчики в docs обновлены.
- **`docs/plugins.md`:** формат, мердж, граница (только роли/назначения; новые стадии/артефакты плагинами не объявляются). Тесты изолированы от окружения: `FACTORY_PLUGINS_DIR` добавлен в скрываемые conftest'ом переменные.

### Тесты

- **`tests/test_plugins.py`** (новый, 9 тестов): мердж в режимы/стадии/overrides, `effective_roles`, ограничение по режимам, отсутствие каталога = builtin pipeline, дубль роли, выход карточки за каталог, отсутствующая карточка, неизвестная стадия, нарушение схемы, doctor без INV-05 на плагинные роли.

### Проверено

- Полный локальный pytest: **675 passed, 0 failed**, coverage 81% (`--cov-fail-under=80`).
- `ruff`/`mypy` чисты; `factory doctor` → DOCTOR OK (exit 0).

---

## [1.0.39] — 2026-12-10

Задача 2.5: Brownfield importer — GitHub Issues → задачи прогона.

### Новое

- **`factory/gh_import.py` + `factory task import-issues`** (`--from-file` JSON-экспорт `gh issue list --json` или `--repo owner/name` через gh CLI по явной команде; взаимоисключающе): issue №N → задача `TASK-GH-<N>` стадии `s4_build` через `_import_plan_state` (тот же путь, что импорт плана: `run_lock`, `TASK_ADD`-события, каталоги `verification/`). Только режим `brownfield`. Маппинг: owner — лейбл `role:` или `--role` (валидируется по эффективным ролям s4_build), `reqs` из заголовка/тела, `allowed_files` — лейблы `path:` + `--allowed-file`.
- **Артефакты импорта на задачу:** `tasks/TASK-GH-NNN/meta.json` (снимок issue, перезаписывается при реимпорте) и `deliverable.md`-скелет (создаётся один раз, реимпорт начатую работу не затирает; `exit_code: —` без цифры — пропуск не фабрикует результат).
- **Идемпотентность:** повторный импорт → `updated` без дублей; битые записи (нет номера/заголовка), дубли внутри входа и чужие роли — `skipped` с причинами, батч не прерывается; exit 1 при пропусках.
- **`docs/brownfield-importer.md`:** команды, маппинг, идемпотентность.

### Тесты

- **`tests/test_gh_import.py`** (новый, 8 тестов): создание задач/meta/скелета, реимпорт без затирания deliverable, пропуски с причинами, отказ в не-brownfield, маппинг номеров, формы JSON-файла, fake-runner для gh (успех/падение/нет CLI), CLI из файла и обязательность источника.

### Проверено

- Полный локальный pytest: **666 passed, 0 failed**, coverage 81% (`--cov-fail-under=80`).
- `ruff`/`mypy` чисты; `factory doctor` → DOCTOR OK (exit 0).

---

## [1.0.38] — 2026-12-10

Задача 2.4: Knowledge base — поиск по lessons-learned прошлых прогонов.

### Новое

- **`factory/knowledge.py`:** парсинг буллетов `artifacts/lessons-learned.md` (секции `## 1.` → `worked`, `## 2.` → `improve`) по прогонам runs-root, запись JSONL-индекса (`index.jsonl`, по умолчанию `~/.cache/factory/knowledge/`, как репозиторный RAG вне репозитория), BM25-поиск переиспользует ранжирование `factory/retrieval.py` (`_tokenize`/`_bm25_scores`) — один механизм на два корпуса. Нечитаемые файлы и буллеты вне секций пропускаются; порванная строка индекса поиск не ломает. Сканирование read-only относительно прогонов.
- **CLI `factory knowledge build|search`** (33-я команда): build печатает `{runs, entries, index_path}`; search — top-k `{run_id, section, heading, text, path, score}`, `--json` для машинного чтения; индекс автособирается при отсутствии. Снимок CLI и тест порядка обновлены.
- **`docs/knowledge-base.md`:** команды, формат записи, граница (подача в промпт ролей — отдельная задача поверх индекса; сегодня runtime подмешивает только репозиторный RAG).

### Тесты

- **`tests/test_knowledge.py`** (новый, 6 тестов): релевантность по двум прогонам (worked/improve), автосборка индекса, пустой/чужой root и битый lessons-файл, порванная строка индекса, CLI build/search, поиск по эталону `examples/nano-todo`.

### Проверено

- Полный локальный pytest: **658 passed, 0 failed**, coverage 81% (`--cov-fail-under=80`).
- `ruff`/`mypy` чисты; `factory doctor` → DOCTOR OK (exit 0).

---

## [1.0.37] — 2026-12-10

Задача 2.3 (Portfolio dashboard) завершена на фронтенде; следом — панель надёжности из пакета future-patches (исправленная версия патча 02).

### Новое

- **Portfolio-сводка в списке прогонов UI**: `loadRuns` параллельно читает `GET /api/portfolio` (свой ETag/304, ошибка нефатальна) и рисует полосу итогов — всего / активных / заблокированных / завершённых / токены / стоимость. Статус `blocked` из портфеля имеет приоритет бейджа в таблице прогонов. Сам эндпоинт (строки прогонов, кеш TTL 10 с + сигнатура по mtime state/usage, ETag, тесты на пустом и нескольких прогонах) существовал в бэкенде ранее — не хватало только отображения.
- **Панель p10 «Надёжность»** в прогоне (пресет «Аудит», каталог панелей): общий статус, таблица шести проверок `factory reliability check`, блок бюджета (`remaining_pct`-бар, `budget_low`), tokens/usd/minutes spent vs caps. В `run_payload` добавлены `reliability` / `budget_summary` / `reliability_error` через кеш `_cached` с сигнатурой (state + журнал + usage) — в отличие от исходного патча аудитора, проба не пересчитывает хеш-цепочку на каждый поллинг, а ошибка деградирует в `null` + явное поле ошибки, без выдуманного статуса вне enum схемы.
- Панель «Метрики»: ячейка «восстановление задач» (`recovery_success_rate`, v1.0.36), бейдж 9 → 10.

### Тесты

- `tests/test_ui.py`: payload прогона содержит reliability (6 проверок) и budget_summary; падение пробы → `null` + `reliability_error`; подмена якоря state видна после смены сигнатуры; статика содержит portfolio-summary и панель p10; обновлены пины `PANEL_IDS`/аудит-пресета под p10.

### Проверено

- Полный локальный pytest: **652 passed, 0 failed**, coverage 81% (`--cov-fail-under=80`); `node --check` для `app.js` — OK.
- `ruff`/`mypy` чисты; `factory doctor` → DOCTOR OK (exit 0).
- Бэкенд portfolio не тронут: его тесты (пустой root, несколько прогонов, blocked, кеш, ETag 304) проходят как раньше.

---

## [1.0.36] — 2026-12-09

Метрика восстановления задач из пакета `future-patches` независимого аудита — в исправленном виде (исходный патч отбирал несуществующие типы событий; разбор пакета — в конце `docs/reliability-autonomy.md`).

### Новое

- **`recovery_success_rate` в `factory metrics`** (`factory/metrics.py`, схема `metrics.schema.json`): доля задач с хотя бы одним reject (`REWORK`-события), дошедших позже до accepted (`TASK_DONE`). Считается из уже загруженных событий журнала; `null`, если rejected задач не было. Только задачи: гейт-реджекты — стадийный rework, не восстановление задачи. Поле в схеме опционально: обязательность сломала бы `verify` на прошлых прогонах с сохранённым `metrics.json` без него (вычисление всегда пишет поле).

### Отклонено из того же пакета

- `--pretty` для `factory reliability check` — `_print_json` уже печатает с `indent=2`.
- UI-панель reliability/budget (бэкенд-патч) — в задачу 2.3: патч неприменим, без кеша `_cached` и без фронтенда; делать целиком там.

### Тесты

- **`tests/test_metrics_recovery.py`** (новый, 3 теста): нет reject'ов → `null`; одна восстановлена из двух rejected → `0.5`; единственная recovered → `1.0`. Флоу — настоящий reject→accept движка с верификационным отчётом.

### Проверено

- Полный локальный pytest: **648 passed, 0 failed**, coverage 81% (`--cov-fail-under=80`).
- `ruff check factory/ tests/` и `mypy` чисты; `factory doctor` → DOCTOR OK.
- Эталонный прогон `examples/nano-todo` проходит `verify` без перегенерации его `metrics.json` (поле опционально в схеме).

---

## [1.0.35] — 2026-12-09

Надёжность и автономность по предложениям независимого аудита: read-only проверка согласованности, бюджет в work order, производный acceptance-статус и первый репозиторный verified-скилл. Детали и обоснованные отклонения — `docs/reliability-autonomy.md`.

### Новое

- **`factory reliability check --run-id ID`** (`factory/reliability.py`, схема `reliability-check.schema.json` — 16-я): хеш-цепочка журнала, якорь `state.json`, наличие/схемная валидность артефактов текущей стадии, полнота `deliverable.md` (exit_code) у задач в `review`, бюджет по `runtime/usage.jsonl`. Exit 0 только при `overall_status: PASS`; нарушение цепочки/якоря — `FAIL` с эскалацией, остальное — `NEEDS_RECOVERY`. Ничего не пишет.
- **Work order расширен аддитивно** (`work-order.schema.json`): блок `budget` (spent/caps по tokens/usd/minutes, `remaining_pct` минимумом по измеренным размерностям, `alert: budget_low` при < 15%; неизмеренное — `null`, пустой ledger — не 100%), блок `reliability` (рекомендуемые проверки + ссылка на `acceptance.md`), при `action: blocked` — блок `recovery` (попытки из существующих счётчиков, `human_action_required: true`). `action` не переписывается: авто-recover из эскалации не вводится.
- **`factory acceptance status --run-id ID`:** критерии и блокеры производятся из `acceptance.md` (`acceptance_status()` в `factory/artifacts.py`); JSON-артефакт `customer-acceptance.json` не заводится — матрица приёмки остаётся единственным источником правды.
- **`factory budget --run-id`:** добавлено поле `spend` (тот же бюджетный блок).
- **Скилл `skills/verified/reliability-autonomy/`** (SKILL.md, протоколы component-consistency/recovery-loop/autonomy-gates, схемы, пример): установлен настоящим карантинным сканом SkillSpector (`--no-llm`, вердикт `SAFE/LOW`, complete, coverage 100), запись в `skills-lock.json`, `factory quarantine verify-lock` — OK. `.gitignore` получил точечное исключение только для этого скилла; правка его файлов требует повторного скана (sha256 в локе).
- CLI: 32 команды (`reliability`, `acceptance`); снимок поверхности и тест порядка обновлены. INV-03: 15 → 16 схем.

### Отклонено и почему

- `action: "recover"` в `factory next` вместо эскалации и счётчик попыток в геттере — обход human reset/accept-risk и polling-штраф (см. `docs/reliability-autonomy.md`).
- Прогноз `projected_cost_to_complete_usd` — нет валидированного оценщика; неизмеренное остаётся `null`.
- `parallel_group` — параллельность уже есть в рантайме по графу `deps`.
- Skills marketplace с удалённой установкой — только через карантин; реестр паков — Phase 3.1.

### Тесты

- **`tests/test_reliability.py`** (новый, 19 тестов): свежий прогон PASS с WARN, сломанный якорь → FAIL, deliverable без exit_code → NEEDS_RECOVERY, бюджет без ledger — `null`, spent>85% — `budget_low`, блоки в work order, blocked остаётся blocked с recovery-подсказками, acceptance-статус (производный), целостность shipped-скилла и лока.

### Проверено

- `ruff check factory/ tests/` чист, `mypy` чист, `factory doctor` → DOCTOR OK (16 схем).
- Полный локальный pytest: **645 passed, 0 failed**.
- `factory verify` на `examples/nano-todo` (s9_learn, `--require-gate`) → VERIFY OK; `factory quarantine verify-lock` → LOCK OK.

---

## [1.0.34] — 2026-12-05

Запись восстановлена по GitHub Release v1.0.34 (в этом CHANGELOG секция отсутствовала).

### Новое

- **TASK-STATIC-01:** расширены ruff/mypy, добавлен `factory.types`, CI coverage step с `--cov-fail-under=80`.
- **TASK-DECOMP-01:** `factory/verify.py` (932 строки) разбит на пакет `factory/verify/`, внешний API сохранён.
- **TASK-OBS-01:** structured logging с correlation id (`FACTORY_LOG_FORMAT=json`) в `journal.py` и `runtime/loop.py`.
- **TASK-GATES-01:** гейты усилены полями `external_webhook` и `approval_ttl_seconds` (валидация в `engine/gates.py`, `PIPELINE.md` обновлён).
- **TASK-SANDBOX-01:** `select_backend()` в `runtime/sandbox.py`, матрица платформ в `docs/sandbox-matrix.md`, ссылка из `SECURITY.md`.
- **README:** раздел About сокращён, перефразировано утверждение про автономность (код пишет LLM-модель, Фабрика контролирует процесс).

---

## [1.0.33] — 2026-12-04

Фаза 2: Backup/Restore — подписанные бандлы прогонов (задача 2.2).

### Новое

- **`factory/backup.py`:** создание/проверка/восстановление бандла `manifest.json` + `signature` + `payload.tar.gz`. Подпись HMAC-SHA256 покрывает канонический манифест и sha256 payload; ключ берётся из `--key-file`, `FACTORY_BACKUP_KEY` или `FACTORY_JOURNAL_KEY`.
- **Бэкап не лаундерит сломанную цепочку:** до записи проверяется `verify_chain`. Секреты (`.env`, `*.pem`, `*.key`, `id_*`), `runtime/agent/**` и символические ссылки в payload не попадают.
- **`factory backup --run-id ID --output DIR`** и **`factory restore --bundle DIR [--force] [--run-id ID]`** — два новых subcommand'а (`factory/cli/commands/backup.py`, `restore.py`), зарегистрированы в снимке CLI-поверхности.
- **Restore:** проверяет подпись, хэш payload, `run_id`, безопасность имён tar и цепочку после распаковки; при конфликте `--force` архивирует прежний прогон в `runs/.archive/`, при неудаче откатывает распаковку.
- **`docs/backup-restore.md`** — формат, ключи, команды, ограничения.
- **`factory/checkpoint.py`:** `load_key()` получил параметр `env` (по умолчанию `FACTORY_JOURNAL_KEY`), чтобы бэкап мог использовать выделенный `FACTORY_BACKUP_KEY` без дублирования валидации ключа.

### Тесты

- **`tests/test_backup_restore.py`:** 11 тестов — roundtrip, подмена payload/манифеста, неверный ключ, исключение секретов и символических ссылок, отказ бэкапить сломанный журнал, ключ внутри прогона, конфликт `run_id` и `--force`, CLI roundtrip.

### Проверено

- `ruff check factory/ tests/` чист, `factory doctor` → DOCTOR OK.

---

## [1.0.32] — 2026-12-04

Исправление rework-цикла гейтов, сломанного в 1.0.31.

### Исправлено

- **`factory/engine/gates.py`:** повторный `gate_reject` больше не запрещён, пока стадия открыта на доработку: каждый reject фиксируется и увеличивает `attempts` до эскалации. Fresh `VERIFY PASS` после доработки начинает новый цикл аппрува — старые частичные аппрувы не переносятся.
- **`factory/engine/core.py`:** `_reset_rework_chain()` очищает `approvals`/`rejections` у переоткрытых гейтов, чтобы прошлый аппрувер мог решить заново; счётчик attempts сохраняется.
- **`stage_reset`:** очищает `approvals`/`rejections` при human reset, сохраняя `attempts` (обход эскалации через reset невозможен).
- **`tests/test_v012_regressions.py`:** тест reset использует правильный subject токена (`gate_s00`, а не `s00_intake`) и проверяет сохранение attempts.

### Проверено

- Исходно на чистом 1.0.31 падали 4 теста (rework-сходимость, два теста эскалации, accept-risk).
- После исправления: точечные наборы и полный suite зелёные, `ruff check` чист, `DOCTOR OK`.

---

## [1.0.31] — 2026-12-02

Фаза 2: Multi-approver gates (задача 2.1).

### Новое

- **Multi-approver gates:** гейты теперь поддерживают несколько аппруверов с настраиваемым количеством требуемых аппрувов.
  - Новый формат в `pipeline.yaml`: `approvers: [...]`, `required_approvals: N`.
  - Частичные аппрувы (`PARTIAL` вердикт) до набора требуемого количества.
  - Режект сразу перекрывает частичные аппрувы.
  - `stage reset` сохраняет счётчик попыток для отслеживания эскалации.
- **`factory/schemas/state.schema.json` и `factory/schemas/gate.schema.json` обновлены** под новую структуру гейта с `approvers`, `required_approvals`, `approvals[]`, `rejections[]`.
- **`factory/schemas/pipeline.schema.json`** расширен для поддержки нового формата гейтов.
- **`factory/config.py`:** `_normalize_gate()` нормализует старый и новый форматы гейтов к единой структуре.
- **`factory/state.py`:** `stage_gate` инициализирует новую структуру с `approvers`, `required_approvals`, `approvals[]`, `rejections[]`.
- **`factory/engine/gates.py`:** полная реализация мульти-аппрувер логики в `gate_approve` / `gate_reject` / `stage_reset`.
- **`factory/engine/work_order.py`, `factory/runtime/loop.py`:** поддержка массива `approvers` в work order.
- **`factory/pipeline.py`, `factory/verify.py`:** валидация и проверка политик для нового формата.
- **`factory/schemas/gate.schema.json`, `factory/schemas/state.schema.json`:** синхронизированы с новой структурой `$defs.gate`.
- **`factory/pipeline.yaml`:** пример мульти-аппрувер гейта `gate_s7` с `required_approvals: 2`.
- **`factory/schemas/pipeline.schema.json`:** схема обновлена для `approvers[]`, `required_approvals`.

### Тесты

- **`tests/test_engine.py`:** тесты мульти-аппрувер (`test_gate_reject_and_reset_cycle` с циклом reject/reset/reject).
- **`tests/test_pipeline.py`:** проверка загрузки мульти-аппрувер гейтов.
- **`tests/test_cli.py`:** `test_next_exits_one_when_the_stage_is_escalated` с полным циклом reject/reset/reject для эскалации.
- **`tests/test_pipeline.py`:** обновлен тест `test_pipeline_has_three_human_gates` под новый формат.
- **`tests/test_rerecord.py`:** схема гейта синхронизирована для `doctor`.
- **INV-03:** ожидаемое число схем 15 → 16 (добавлен `gate.schema.json`).
- **Полный прогон:** 604/604 (core), `ruff check` чист, `factory doctor` → DOCTOR OK.

## [1.0.30] — 2026-12-02

Фаза 1: UI CSP — remove `unsafe-inline`, add nonce (задача 1.7).

### Новое

- **`factory/ui/static/app.js` (новый).** Весь inline JavaScript вынесен из `index.html`.
- **`factory/ui/static/styles.css` (новый).** Весь inline CSS вынесен из `index.html`.
- **`factory/ui/server.py`:** endpoint `/static/` для отдачи статики; генерация per-request nonce для `<script nonce="...">` и CSP `script-src 'nonce-...'`; удалён `unsafe-inline` из `script-src`.
- **`tests/test_ui.py`:** `page_text()` обновлён для включения внешних JS/CSS в проверки.

### Тесты

- Все 604 теста проходят.
- `ruff check` чист.
- `factory doctor` → DOCTOR OK.

## [1.0.29] — 2026-12-02

Фаза 1: SBOM на стадии `s6_security` (задача 1.6) + синхронизация фикстур (P1-04).

### Новое

- **Артефакт `sbom` в реестре.** `artifacts/sbom.cdx.json`, CycloneDX JSON, владелец `16-security-engineer`; в `nano` владелец переопределён на `12-fullstack-developer`. Добавлен в стадию `s6_security`, обязателен для гейта `gate_s6`.
- **`factory/schemas/sbom.schema.json` (15-я схема).** Проверяет `bomFormat`, `specVersion` 1.4/1.5/1.6, массив `components` с непустыми `type`/`name`.
- **`artifacts.validate_sbom()`.** Детерминированная проверка структуры с внятными сообщениями; вызывается из `validate_stage` для `s6_security`. Хеш SBOM попадает в журнал и перепроверяется при `verify`.
- **`docs/sbom.md` (новый).** Два способа генерации — `cyclonedx-py environment` и `syft dir:product`, минимальный корректный пример и граница ответственности (проверяется структура, не полнота инвентаря).
- **`scripts/sync_nano_fixture.py` (новый).** Скрипт синхронизации `examples/nano-todo` ↔ `factory/runtime/fixtures/nano` с режимами `--check` (CI) и `--fix` (локально). Игнорирует сгенерированные артефакты (`verification/*`, `metrics.json`, `blackbox.jsonl`, `state.json` и др.). Добавлен в `MANIFEST.in`.

### Тесты

- **`tests/test_sbom.py` (новый, 7 тестов):** объявление артефакта и владельцы по режимам, схема (валид/битые формы), `validate_sbom` (pass и 6 негативных кейсов), `validate_artifact` со схемой, оба способа генерации в документации.
- **INV-03:** ожидаемое число схем 14 → 15.
- **Полный прогон:** 604/604, `ruff check` чист, `factory doctor` → DOCTOR OK.

## [1.0.28] — 2026-12-01

Фаза 1: Policy-as-code для гейтов (задача 1.5).

### Новое

- **`factory/policies.py` (новый).** Загрузка и валидация `factory/policies.yaml` (или `FACTORY_POLICIES_FILE`) по `factory/schemas/policies.schema.json` (14-я схема). Два типа политик: `required_sections` (проверка заголовков артефакта через `artifacts.check_sections`) и `command` (argv перезапускается в песочнице `host_verify` с тем же allowlist `budget.yaml verify_commands`). Файл лежит вне прогона — исполнитель не может его переписать.
- **`gate_approve` теперь оценивает политики.** Required-политика с нарушением блокирует гейт через `VerificationError` до записи решения; optional (`required: false`) — попадает только в evidence гейта. Без файла политик поведение не меняется.
- **`factory/policies.example.yaml` (новый).** Готовый пример с обоими типами политик; проходит валидацию по схеме.
- **`factory doctor` проверяет политики.** Битой конфиг — ошибка, а не тихое игнорирование.
- **`host_verify.is_allowlisted()` / `run_command()` (новые публичные хелперы).** Политики переиспользуют ту же границу, что и replay отчёта верификатора.

### Тесты

- **`tests/test_policies.py` (новый, 10 тестов).** Валидация примера и невалидной схемы, отсутствующий файл, pass/fail/missing артефакт, optional-предупреждение, отказ не-allowlisted argv, pass/fail/отсутствие bwrap для команд, реальная интеграция с `gate_approve` (блокировка и evidence в журнале).
- **`tests/test_invariants.py`.** Ожидаемое число схем 13 → 14.
- **Полный прогон:** 597/597, `ruff check` чист, `factory doctor` → DOCTOR OK.

## [1.0.27] — 2026-12-01

Фаза 1: doctor инварианты и quickstart (задачи 1.3, 1.4).

### Новое

- **`factory quickstart` (новая команда, задача 1.4).** Интерактивный мастер первого прогона: спрашивает mode, run_id (с валидацией и повтором) и sandbox; поддерживает non-interactive `--mode --run-id --yes` для CI и скриптов. Выводит следующий шаг (`factory next --run-id <id>`).
- **`factory doctor --strict` (задача 1.3).** Инварианты INV-01..08 и проверка консистентности docs ↔ code (DOC-01/DOC-02) теперь включены в отчёт doctor; флаг `--strict` повышает warnings до ошибок (код возврата ненулевой). ID инварианта включается в сообщение (`INV-05: ...`).

### Рефакторинг

- **`factory/cli/commands/quickstart.py` (новый).** 28-я команда CLI, зарегистрирована в `COMMANDS` между `setup-executor` и `init`.
- **`factory/verify.py`.** `doctor_report()` прикрепляет ID инварианта к каждому сообщении Findings (`{id}: {message}`).

### Тесты

- **`tests/test_invariants.py`.** Все инварианты INV-01..08 + DOC-01/DOC-02, включая сценарий удаления роли (`test_deleting_a_role_card_fails_doctor`) и strict JSON (`test_strict_json_reports_ok_false`).
- **`tests/test_cli_layout.py`.** 3 новых теста для `quickstart`: non-interactive создаёт run, `--yes` требует `--run-id`, некорректный run_id отвергается. Snapshot CLI-поверхности обновлён (28 команд, порядок зафиксирован).

### Исправлено

- `tests/snapshots/cli_surface.json` — снимок не обновлялся после добавления `--strict` в `doctor` (теперь актуален).
- `factory/verify.py` — ID инварианта не попадал в сообщения ошибок doctor; тест с удалением роли падал, так как искал `INV-05` в тексте.

## [1.0.26] — 2026-11-30

Завершение разделения `factory/cli.py` (CLI split, задача 1.2).

### Рефакторинг

- **`factory/cli/` (новый пакет).** Монолитный `factory/cli.py` (1202 строки) разложен на пакет: `__init__.py` собирает парсер и обрабатывает ошибки, `common.py` хранит общие helper’ы (`_print_json`, `_runs_root`, `add_executor_arguments`, `_build_executor`), `commands/` — по одному модулю на каждый из 27 subcommand’ов.
- **Каждый subcommand владеет своим парсером и обработчиком.** Модуль `factory/cli/commands/<name>.py` экспортирует `register(sub)` и `cmd_<name>`; список `COMMANDS` задаёт порядок `factory --help`.
- **`python -m factory.cli` сохранён** через `factory/cli/__main__.py`; entry point `factory = "factory.cli:main"` не изменился.
- **Публичная поверхность CLI не изменилась.** Те же 27 команд, те же флаги и обработчики; `factory.cli` по-прежнему ре-экспортирует `build_parser`, `main`, `cmd_*`, `_build_executor` и `_print_json`.
- **Документация.** `TECHNICAL.md` и `TECHNICAL_README.md` показывают новую структуру `factory/cli/`.

### Тесты

- **`tests/test_cli_layout.py` (новый).** Каждый модуль владеет ровно одной командой; список модулей на диске совпадает с `COMMANDS`; порядок команд зафиксирован; снимок CLI-поверхности (`tests/snapshots/cli_surface.json`); `--help` перечисляет все команды; старые импорты из `factory.cli` продолжают работать.
- **`MANIFEST.in`.** `tests/snapshots/*.json` включён в sdist, иначе снимок не доезжает до сборки и тест падает в чистом окружении.
- **Полный прогон:** 570/570, в том числе из распакованного sdist.

## [1.0.25] — 2026-11-30

Завершение разделения `factory/engine/__init__.py` (engine split шаг 6).

### Рефакторинг

- **`factory/engine/status.py` (новый).** `status_summary` и `model_for` перенесены из `__init__.py` без изменения логики.
- **`factory/engine/__init__.py`.** Теперь содержит только ре-экспорты и `__all__`, без определений функций. Размер снижен с 165 до 127 строк; все 49 имён `__all__` сохранены.
- **Публичный API не изменился.** `factory.engine` по-прежнему отдаёт все публичные и приватные имена, которые импортируют CLI, рантайм, UI и тесты.
- **Тесты.** Добавлен `test_the_status_cluster_is_its_own_module`. Полный прогон: 564/564.
- **CI.** macOS-джоб переведён с `macos-latest` (arm64 macOS 26) на `macos-15-intel`: при нехватке ёмкости GitHub отменял job в arm64-пуле после 15 минут ожидания.

## [1.0.24] — 2026-11-30

Продолжение разделения `factory/engine/__init__.py` (engine split шаг 5).

### Рефакторинг

- **`factory/engine/tasks.py` (новый).** `import_plan`, `task_claim`, `task_submit`, `task_accept`, `task_reject` перенесены из `__init__.py` без изменения логики. `__init__.py` ре-экспортирует эти имена из `.tasks`.
- **`factory/engine/__init__.py`.** Удалены локальные определения task-функций и ставшие ненужными импорты. Размер снижен с 341 до 165 строк.
- **`factory/engine/next.py`.** Ленивый импорт `import_plan` переведён с пакета на `.tasks`, чтобы не создавать цикл через `__init__.py`.
- **Публичный API не изменился.** Все импорты из `factory.engine` работают как раньше.
- **Тесты.** Добавлен `test_the_tasks_cluster_is_its_own_module`. Полный прогон: 563/563.

## [1.0.23] — 2026-11-29

Исправление `reject_task`: `max_attempts=0` больше не трактуется как «не задано».

### Исправления

- **`factory/state.py`.** Вместо `max_attempts or default` используется явная проверка `max_attempts is None`. Нулевой лимит теперь означает «эскалировать после первого отказа», а не «взять `default_max_attempts` из бюджета».
- **Тесты.** Добавлен `test_task_zero_attempt_limit_escalates_immediately`. Полный прогон: 562/562.

## [1.0.22] — 2026-11-29

Продолжение разделения `factory/engine/__init__.py` (engine split шаг 4).

### Рефакторинг

- **`factory/engine/submit.py` (новый).** `submit_work`, `_declared_for_path`, `artifact_rerecord` перенесены из `__init__.py`. `__init__.py` ре-экспортирует публичные имена из `.submit`.
- **`factory/engine/__init__.py`.** Удалены локальные определения submit-функций и ставшие ненужными импорты. Размер снижен с 594 до 341 строки.
- **Публичный API не изменился.** Все импорты из `factory.engine` работают как раньше.
- **Тесты.** Добавлены `test_public_api_imports` и проверка, что submit-кластер живёт в `factory.engine.submit`. Полный прогон: 561/561.

## [1.0.21] — 2026-11-27

Продолжение разделения `factory/engine/__init__.py` (engine split шаг 3).

### Рефакторинг

- **`factory/engine/next.py` (новый).** `_blocked_reason`, `_blocked_work_order`, `_next_action`, `next_action` перенесены из `__init__.py`. `__init__.py` ре-экспортирует их из `.next`.
- **`factory/engine/__init__.py`.** Удалены локальные определения next-функций, оставлены только ре-экспорты. Размер снижен с 720 до ~590 строк.
- **Публичный API не изменился.** Все импорты из `factory.engine` работают как раньше.
- **Тесты.** Все 554 зелёных теста продолжают проходить; 2 pre-existing провала (baseline mismatch, root-helper) без изменений.

## [1.0.20] — 2026-11-27

Продолжение разделения `factory/engine/__init__.py` (теперь 720 строк, было 1244).

### Рефакторинг

- **`factory/engine/work_order.py` (новый).** `_check_stage_artifact_owners`, `_task_entries`, `_pending_artifacts`, `_next_role`, `_task_work_order`, `_stage_work_order` перенесены из `__init__.py`. `_declared_artifact_base`, `_root_paths`, `_collect_paths` ре-экспортируются из `.core`.
- **`factory/engine/__init__.py`.** Удалены локальные определения work_order-функций, оставлены только ре-экспорты.
- **Публичный API не изменился.** Все импорты из `factory.engine` работают как раньше.
- **Тесты.** Все зелёные тесты продолжают проходить.

## [1.0.19] — 2026-11-27

Разделение монолитного `factory/engine/__init__.py` (1243 строки) по области ответственности без изменения публичного API.

### Рефакторинг

- **`factory/engine/lifecycle.py` (новый).** `_archive_existing` и `init_run` перенесены из `__init__.py`. `__init__.py` ре-экспортирует их из `.lifecycle`.
- **Очистка импортов.** Убраны `shutil`, `datetime`, `timezone`, `new_state` — больше не используются в `__init__.py`.
- **Публичный API не изменился.** `from factory.engine import init_run` и все остальные имена работают как раньше.
- **Тесты.** Все 554 зелёных теста продолжают проходить; 2 pre-existing провала (baseline mismatch, root-helper) без изменений.

## [1.0.18] — 2026-11-22

Закрывает остаток P0-3 (часть 3) и PR-C2/PR-F после релиза `1.0.17`: credential proxy получен сквозной E2E-покрытие, eval-харнес авто-апрувит гейты JTI-токеном, человеческие гейты требуют токены подтверждения.

### Инструменты

- **Credential proxy E2E-тесты.** `tests/test_credential_proxy_integration.py` — 17 тестов: генерация конфига с одноразовым токеном (не реальный ключ), валидация allowlist/пуска/токена, сквозная цепочка хост → `proxy_bridge` → Unix-сокет → `CredentialProxy` → фейковый HTTPS-апстрим с самоподписанным сертификатом. Проверяется, что апстрим получает `Authorization: Bearer <real-key>`, а не sandbox-токен; чужой хост — 403, путь вне префикса — 403, отсутствие токена — 401.
- **PR-F: человеческие гейты требуют токен подтверждения.** 4 файла тестов обновлены на `FACTORY_APPROVAL_KEY` + `make_approval_token(...)` + `gate_approve(..., approval_token=token)`: `tests/test_v012_regressions.py` (8 тестов), `tests/test_verdict_freshness.py` (2), `tests/test_quarantine.py` (1), `tests/test_runtime_standard.py` (1). Паттерн уже зафиксирован в `tests/test_runtime_loop.py`.
- **Eval harness.** Гейты авто-апрувятся JTI-токеном, фейк-исполнитель пробежал 7 раннов, все гейты `gate_s00/gate_s0/gate_s1/gate_s7/gate_s9` одобрены через approval token, финал `complete`, exit 0, `factory doctor` → `DOCTOR OK`, артефакты в `runs/hermes-int-1/`.

### Исправлено

- **Root-helper для `factory doctor`.** `factory setup-executor` ставит `/usr/local/libexec/factory-root-helper` (сгенерированный через `render_helper_script()` с shebang системного интерпретатора), polkit-правило `49-factory-root-helper.rules`, пользователя `factory-executor` (uid 997), каталог окружения `/run/factory-executor`. Устаревшее правило `50-factory-transient-units.rules` снято. `factory doctor` → `DOCTOR OK`.

## [1.0.17] — 2026-11-21

Закрывает P0-3 (часть 2) из аудита `docs/audit/handoff-2026-11-20.md`: ключи провайдеров модели теперь не попадают в песочницу исполнителя. `factory run --executor hermes` работает через credential proxy — хост-прокси на loopback в netns исполнителя, allowlist хостов, одноразовый токен, подмена на реальный ключ только на хосте.

### Безопасность

- **Credential proxy (PR-C2).** Исполнитель в песочнице с `--unshare-net` видит только `HTTP_PROXY=http://127.0.0.1:8899` и сгенерированный `config.yaml` с одноразовым токеном (`factory-proxy-key-...`). Реальные `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` и др. читаются на хосте из `~/.hermes/.env`, переменных окружения или `config.yaml` и никогда не записываются в run, prompt, evidence или env песочницы.
- **Allowlist хостов.** `budget.yaml → credential_proxy.allowlist` (5 хостов: `api.openai.com`, `api.anthropic.com`, `api.mistral.ai`, `generativelanguage.googleapis.com`, `api.tokenlab.amd.com`). Запрос на другой хост — 403 до отправки байт.
- **TCP→Unix мост (`factory/runtime/proxy_bridge.py`).** Байтовый мост внутри netns исполнителя; `PR_SET_PDEATHSIG` убивает ребёнка при смерти моста. Никакой разборки HTTP, никаких ключей.
- **SSE стриминг.** Ответы от провайдеров (включая потоковые) прозрачно пробрасываются обратно исполнителю.

### Инструменты

- **`factory doctor` показывает credential proxy.** Порт, allowlist, резолв upstream из текущего `config.yaml`, модель, режим API, транспорт. На Windows (нет Unix sockets) — внятная ошибка «supported platform is Ubuntu» вместо `AttributeError` при импорте.
- **Тесты.** `tests/test_credential_proxy.py` — 9 тестов: настройки, рендер конфига, start/stop прокси, негативные кейсы (нет секции в budget, хост не в allowlist, нет ключа).

### Несовместимости

- **Windows** — credential proxy не запускается (нет `socketserver.ThreadingUnixStreamServer`). `factory doctor` импортируется и работает; попытка запуска прокси — `RuntimeFailure`. Поддерживаемая платформа — Ubuntu.

## [1.0.16] — 2026-11-20

Закрывает третий P0 аудита `docs/audit/handoff-2026-11-20.md`: верификатор был театром. `validate_verification_report` проверял форму отчёта, но команды, которые в нём написаны, никто не исполнял — отчёт с выдуманным `PASS` и падающим тестом проходил гейт.

### Безопасность

- **Хост повторяет проверки верификатора (P0-2, PR-D).** При записи `VERIFY PASS` (`gate_approve` для стадии, `task_accept` для задачи) движок разбирает блоки `### Проверка N`, берёт `- Команда:` и запускает те команды, чей argv начинается с записи из allowlist `factory/budget.yaml` `verify_commands`. Реальный код возврата сравнивается с `- Код возврата:`; каждая непустая строка `- Вывод:` обязана найтись в реальном объединённом stdout/stderr в том же порядке. Отчёт вправе опускать строки и заменять пропуск строкой `...`, но не вправе выдумать строку. Тайминги, hex-адреса, ISO-время и временные пути нормализуются с обеих сторон — иначе честный pytest отчёт падал бы на каждом прогоне. Прогон идёт в **отдельном** `bwrap`: `/` read-only, `--unshare-net`, те же маски секретных каталогов и файлов `$HOME`, что у исполнителя, tmpfs `/tmp`; кеши инструментов уводятся в `/tmp`. Лимиты: `verify_timeout_s` (600 с) на команду и `verify_max_commands` (10) различных команд в отчёте; повтор одной команды исполняется один раз. Итог пишется в evidence события `VERIFY`.
- **`PASS` может опираться только на успешную команду.** Честно записанный `FAIL` — не доказательство `PASS`; для разрешённых проверок вердикт `PASS` требует код возврата 0. Это закрывает случай «в отчёте написано `Код возврата: 1`, а вердикт всё равно `PASS`».
- **Стадия, принимающая код, требует исполнимой проверки.** Для гейта `s4_build` (артефакты `product_src`/`product_tests`) `PASS` при непустом дереве продукта обязан содержать хотя бы один блок из allowlist; отчёт из одного `factory verify` и `test -r` больше не закрывает гейт. Отчёт задачи проверяется так же, если команда названа, но не обязан её называть: на этой стадии продукт ещё собирается, и тест следующей задачи может законно падать — точка, где весь продукт обязан пройти исполняемую проверку, это стадийный гейт.
- **Allowlist — argv-префиксы, не строки.** `python3 -m pytest -q product` разрешён, `python3 -m pytesthtml` — нет. Команда разбирается `shlex.split` и передаётся в `execve` списком: `;`, `|`, `$()` и кавычки остаются аргументами, оболочки нет. `bash`, `sh`, `env`, `sudo`, `xargs` запрещены валидатором `load_budget` даже в самом списке: они вернули бы разбор строки, ради отсутствия которого список существует.
- **`factory doctor` показывает политику прогона.** В тексте и в `--json.host_verify`: список команд, таймаут, лимит, режим сравнения вывода и доступность `bwrap`. Пустой `verify_commands` — предупреждение «`PASS` — текст»; отсутствие `bubblewrap` — предупреждение «прогон не выполнен».
- **Документация.** `docs/runtime.md` §5.11 описывает механизм и его границы; `docs/threat-model.md` отвечает на вопрос, что именно он закрывает и что остаётся суждением модели.

### Исправлено

- **`- Вывод:` возвращал язык fenced-блока.** `_field_value` искал поле по `\s*` после двоеточия, а `\s` включает перевод строки: при пустом inline-значении группа захватывала следующую строку и `- Вывод:` + ```` ```text ```` давали `text` вместо вывода. Формальный валидатор этого не замечал (ему хватало непустоты), а хост-прогон сравнил бы с отчётом слово «text». Теперь после двоеточия допускаются только пробелы и табы.
- **Фейковый исполнитель и фикстуры называют проверку, которую хост может повторить.** `FakeExecutor` добавляет в стадийный отчёт четвёртый блок `python3 -m pytest -q product`, если у продукта есть тесты, и пишет туда настоящий код возврата и последнюю строку вывода. `write_stage_verification` делает то же для гейтовых тестов; `write_task_verification` не меняется.

### Несовместимости

- **Стадийный `PASS` с продуктом обязан назвать команду из allowlist.** Прогон, который закрывал `s4_build` отчётом из `factory verify` и `test -r`, после обновления получит отказ на гейте: это текст, а не проверка. Исторические уже принятые гейты не пересматриваются.
- **Вывод в отчёте должен быть дословным.** Сокращение, пересказ или строка «все тесты прошли» не найдутся в реальном выводе; отчёт вправе опускать строки и ставить `...`.
- **Машина без bubblewrap.** Прогон пропускается, в evidence пишется `host replay skipped`, `doctor` предупреждает; без песочницы хост отчёты не исполняет. Поддерживаемая платформа — Ubuntu.

### Документация

- **`docs/runtime.md` §5.11** — что сравнивается, чего прогон не доказывает, почему `factory verify` остаётся чтением.
- **`docs/threat-model.md`** — строка P0-2 и граница «прогон против суждения».

## [1.0.15] — 2026-11-20

Закрывает два P0 из аудита `docs/audit/handoff-2026-11-20.md`: запись хоста через симлинк исполнителя (P0-1) и доступность секретов оператора (P0-3). Плюс остаток `fix-plan-1.0.14.md`: пределы исполнения (окно модели, env-файл, аргументы `execve`), точность `doctor` и `trace`, гигиена тестов. Публичные интерфейсы не менялись; поведение песочницы изменилось — см. «Несовместимости».

### Безопасность
- **Запись хоста не следует по симлинку (P0-1).** `write_bytes_nofollow` открывает корень прогона с `O_DIRECTORY|O_NOFOLLOW`, идёт по компонентам через `os.open(..., dir_fd=...)`, лист создаёт временным файлом с `O_CREAT|O_EXCL` и `fsync`, затем `os.rename` в том же каталоге. Симлинк в любом компоненте — `JournalError`, цель не меняется и не удаляется. Через хелпер переведены `save_state`, `_save_state_file`, `write_audit_trail`, `append_audit_row`, `UsageLedger.append`, `_write_atomic`, `write_lock`, `safe_write_text` и запись evidence. `init_run` создаёт `runtime/usage.jsonl` обычным файлом, чтобы `ro-bind` срабатывал с первого шага.
- **Исполнитель пишет только в staging (PR-B).** Корень прогона монтируется read-only; объявленный артефакт заменяется приватной копией под `runtime/agent/out`, хост проверяет её и переносит в корень. Права на запись — только на `artifacts/`, `tasks/`, `product/`, `runtime/agent/`; `checks/` и каталоги отчётов верификатора — read-only. Root-артефакт идёт через `_root/` и атомарный `promote`. Соседние `.git`, `backups/`, `constraints.md` из песочницы не видны.
- **Секреты оператора закрыты маской (P0-3, PR-C1).** 18 путей домашней директории (`.ssh`, `.aws`, `.gnupg`, `.kube`, `.docker`, `.config/gh`, `.hermes`, `.claude`, `.cursor`, `.codex`, `.openai`, `.anthropic`, `.netrc`, `.npmrc`, `.pypirc`, `.git-credentials`, `.local/share/keyrings`, `.config/keyrings`) заменяются пустым tmpfs (каталоги) или `/dev/null` (файлы). В `~/.hermes` видны только `cache/`, `logs/`, `installs/` на запись и `hermes-agent/`, `tools/` на чтение; `config.yaml`, `auth.json`, `.env`, `sessions/`, `SOUL.md` скрыты.
- **Окружение исполнителя без ключей (P0-3).** `sandbox_env()` выбрасывает переменные с суффиксами `*_API_KEY`, `*_ACCESS_KEY`, `*_SECRET_KEY` вместе с `*_TOKEN`, `*_PASSWORD`, `*_SECRET`, `*_CREDENTIALS` и облачными префиксами. Маска монтируется до корня прогона, а широкий `--sandbox-rw` на закрытый путь (`~`, `~/.ssh`, `~/.hermes`, `~/.config`) отклоняется, а не отменяет её молча.
- **`doctor` показывает маски.** `factory doctor` печатает полные списки секретных путей, префиксов и суффиксов env; `--json` отдаёт их в `executor_masks`.

### Несовместимости
- **Реальный исполнитель без ключа провайдера.** До credential proxy (PR-C2) `factory run --executor hermes` не получает `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` и не сможет обратиться к модели. `--executor fake` работает как раньше.
- **`--sandbox-rw ~/.hermes` — ошибка.** Каталоги `cache/`, `logs/`, `installs/` пробрасываются автоматически; отдельный флаг на весь home агента больше не нужен и отклоняется как открывающий `config.yaml`/`.env`.
- **Windows.** Песочница и отказ от записи через симлинк — свойство POSIX. `write_bytes_nofollow` на Windows остаётся best-effort, симлинк-тесты там пропускаются; `factory doctor` пока не выдаёт по этому поводу ошибку (поддерживается Ubuntu).

### Исправлено
- **Контекстный лимит действует и в параллельной ветке.** Последовательный путь отказывал до вызова исполнителя, если промпт не влезал в окно модели, а параллельный отправлял промпт любого размера, и провайдер отвечал ошибкой контекста уже после вызова. Теперь задача останавливается до `executor.execute()`, с тем же сообщением и сохранённым промптом, и остаётся `pending`.
- **Env-файл исполнителя больше не ходит через временный файл.** Helper получал путь к staging-файлу, и между проверкой владельца и чтением содержимое можно было подменить. Теперь `install-env` принимает только `USER DEST`, а содержимое читает из stdin, ограниченного `MAX_ENV_BYTES + 1`; байты идут до конца без перекодирования в локаль вызывающего.
- **Длинный промпт не роняет шаг с `E2BIG`.** Linux ограничивает один аргумент `execve` примерно 128 КиБ, и промпт сверх этого падал с `argument list too long`. Адаптеры Hermes и OpenCode обрезают его на 100 КБ и оставляют в промпте пометку, где лежит полный текст — в каталоге `runtime/` прогона.
- **Символы в traceability разбирает `ast`, а не регулярка.** Многострочная строка с примером `def` считалась объявлением функции, и выдуманный тест закрывал требование. `ast.parse` видит только настоящие `def`/`class`; если файл не парсится, остаётся прежняя регулярка.
- **Кэш дашборда вытесняет старые прогоны.** `_cache` рос без предела: процесс, который открывает много прогонов, копил их до перезапуска. Теперь это `OrderedDict` на 128 записей — при переполнении уходит самая старая, а обращение к записи делает её свежей. Вместе с этим дашборд снова импортируется на Python 3.10 и 3.11: правка кэша принесла f-string, который принимает только 3.12+.
- **`doctor` проверяет лимиты карточек и шаблонов.** Карточка роли ≤ 4500 и шаблон ≤ 2200 символов: превышение называет файл и размер, а не ждёт, пока промпт станет нечитаемым.
- **`doctor` больше не сверяет чужой проект со своей версией.** `VERSION`, `pyproject.toml` и `LICENSE` проверяются только когда `FACTORY_ROOT` указывает на репозиторий самого пакета; у чужого проекта эти файлы не имеют отношения к делу.
- **Песочница закрывает системную шину и systemd.** К сессионным сокетам добавились `/run/dbus/system_bus_socket`, `/run/systemd/private` и `/run/systemd/journal/socket`: они маскируются, если существуют.
- **Тесты не зависят от `FACTORY_ROOT` оператора.** `autouse`-фикстура убирает `FACTORY_ROOT` и `FACTORY_RUNS_ROOT` на время каждого теста и возвращает их после; тест на сам механизм проверяет обе половины.
- **Опечатки.** «дробирования» → «дробления» в `loop.py`, слово с латиницей внутри кириллицы заменено на «тихого» в регрессионном тесте.

### Документация
- **`TECHNICAL.md` показывает всё дерево.** В дереве не было `config.py`, `paths.py`, `state.py`, `checkpoint.py`, `verify.py`, `retrieval.py`, `trace.py`, `metrics.py`, `usage_report.py`, `compare.py`, `eval.py`, `ui/export.py`, `runtime/isolation.py` и `runtime/worktree.py` — модули, которые несут основную логику.

### Инструменты
- **`ruff` и `mypy` проверяют код в CI.** `ruff` с набором `E4/E7/E9/F` нашёл мёртвые импорты и переменные; `mypy` в строгом режиме стартует с четырёх чистых модулей (`paths.py`, `errors.py`, `state.py`, `config.py`) и расширяется по мере расчистки остальных. Джоб `lint` стоит перед сборкой колеса: колесо не собирается из исходников, которые не проходят статические проверки.

### Поддерживаемость
- **`engine.py` разложен на пакет.** 2405 строк в одном файле — это цена, которую платит каждый, кто ищет, где живёт проверка вердикта. Первый срез вынес кластер проверки в `factory/engine/verification.py` (501 строка): отчёты, их устаревание, свежесть вердикта и суждения. Общие константы и `_model_for` переехали в `factory/engine/common.py`. Публичный API `factory.engine` сохранён реэкспортом — `cli.py`, `eval.py`, `loop.py`, `worktree.py` и тесты импортируют те же имена; `tests/test_engine_layout.py` это фиксирует. Следующие срезы — `gates.py` и `verify/doctor.py`.

## [1.0.14] — 2026-11-16

Цикл без находки: 1.0.13 закрыл дыру, которую нашёл независимый аудит, и в этом цикле нечего закрывать в том же смысле. Здесь другое — скорость и правда в текстах.

Полный прогон тестов занимал 10 минут 40 секунд, и задержка была не в работе, а в том, что конфигурация разбиралась заново на каждом шаге: 4 минуты 58 секунд теперь. Тот же цикл переписал README — он описывал то, чего читатель разобрать не мог, — обновил описание репозитория и пересобрал эталонный прогон: витрина показывала старую модель доверия, а новую нельзя было увидеть нигде.

План цикла — `docs/audit/fix-plan-1.0.14.md`, состояние на момент передачи — `docs/audit/handoff-1.0.13.md`.

### Исправлено
- **Конфигурация не перечитывается на каждом шаге.** `load_pipeline()` разбирал `pipeline.yaml` и проверял его по схеме при каждом вызове, а роутер просит конфигурацию на каждый заказ: за полный прогон это сотни разборов YAML. Теперь YAML и JSON кэшируются по идентичности файла (путь, mtime, размер), а проверенный pipeline и реестр артефактов — по файлу и режиму. Изменившийся файл читается заново. Полный прогон тестов: **10 мин 40 с → 4 мин 58 с**.
- **Проба привилегий не ждёт полминуты.** `factory doctor` спрашивает polkit, может ли транзиентный systemd-юнит запуститься без пароля. На машине, где systemd не отвечает, проба стоит 25–30 секунд на каждый вызов — и `doctor` звали десятки раз. Таймаут уменьшен до 10 секунд: `factory doctor` на такой машине отвечает за 11 секунд вместо 26.
- **Зависший тест теперь виден.** `pytest-timeout` в dev-экстра и `--timeout=180` в CI: тест, который завис, падает со своим трейсбеком, а не тянет за собой job на 15 минут. Отменённый по таймауту job не отдаёт логи вовсе — поэтому упасть внутри теста полезнее, чем исчезнуть.
- **Эталонный прогон показывал старую модель доверия.** `examples/nano-todo` — первое, что открывает аудитор, — был собран движком до 1.0.13: события `VERIFY` несли только отчёт, а не байты, которые верификатор смотрел. Витрина показывала старое, а новое нельзя было увидеть нигде. Прогон пересобран текущим движком: `VERIFY` несёт отчёт и артефакты, которые судил, с их хешами. Прогон по-прежнему верифицируется (`factory verify --stage s9_learn --require-gate` → `VERIFY OK`).
- **Джоб `integration` падал на пакетах, которых больше нет.** `apt-get install policykit-1` не проходит на текущем образе раннера: пакет переименован в `polkitd`, а старый стал транзиционным без кандидата; после разделения polkit `pkexec` — отдельный пакет. Джоб ставит `polkitd` с откатом на `policykit-1` и `pkexec` отдельно. Образ раннера меняется без предупреждения, и упавший джоб — это не про код.

### Документация
- **README говорит человеческим языком.** «Результат не придётся перепроверять за двумя», «ума за модель не отвечает», «релиз всегда за человеческим воротом» — метафоры, которые читатель не может разобрать: «за двумя» — это кто второй, «ворот» у человека не бывает. Теперь сказано, что происходит на самом деле: решения принимаете вы, проверки встроены в процесс, верификатор — тоже модель, релиз требует явного `factory gate approve`. Заодно убрана метафора «ворота» из описания этапов и обновлены числа (464 теста вместо 398).
- **Описание репозитория переписано и актуализировано.** Было «5 эталонных кейсов» при шести на самом деле, и не было сказано ни про журнал с хеш-цепочкой, ни про независимого верификатора.

## [1.0.13] — 2026-11-12

Закрывает находку независимого аудита от 12 ноября 2026: гейт и `task accept` принимали вердикт, выданный **до** последней правки продюсера. Формально `PASS` писал верификатор, отчёт был валиден, цепочка хешей цела — но судя он был по коду, который продюсер потом переписал. Дыра не требовала никакой неверной конфигурации: она работала при полностью включённой песочнице.

Отчёт разбирал песочницу, ACL и эксплуатацию; двигатель он не смотрел — а именно там лежало самое тяжёлое. Отчёт приложен в `docs/audit/`, план цикла и что из него получилось — в `docs/audit/fix-plan-1.0.13.md`.

### Исправлено
- **Вердикт должен быть про текущие байты.** События `VERIFY` и `REWORK` теперь записывают не только отчёт верификатора, но и хеши артефактов, которые он смотрел. `task accept` и `gate approve` отказывают, когда эти артефакты изменились после записи вердикта, а отчёт на диске — тот же самый: `the verifier's report ... predates the last submission`. Ответ берётся из журнала, а не из времени модификации файла (время файла принадлежит исполнителю и подделывается тривиально). Отчёт, написанный верификатором после изменения, — новый вердикт про новые байты и принимается; повторная сдача тех же байтов изменением не считается.
- **Отчёт стадии должен быть сдан.** Раньше гейт закрывался по файлу, который никто не сдавал: `factory next` предлагал гейт только для текущего (сданного) отчёта, а `gate approve` проверял только наличие файла. Теперь гейт требует того же, что и роутер: отчёт сдан верификатором и сдан после последней сдачи продюсером.
- **Отказ и сброс задачи записывают, на что смотрели.** `task reject` и `task reset` — это тоже решения по байтам, и теперь они их фиксируют. Это и есть путь, которым продюсер возвращает задачу себе: оба шага теперь оставляют след в журнале.
- **`factory verify` видит решение, которое лежит на старых байтах.** Проверка порядка в `verification_policy_errors` помнила только «был ли где-то вердикт `PASS`»: липкая запись не инвалидировалась, и прогон, закрытый по устаревшему вердикту, выглядел чистым. Теперь она сверяет хеши, которые верификатор смотрел, с хешами, которые приняло решение. Прогон, сделанный уязвимой версией фабрики, остаётся аудируемым: `factory verify` говорит, на каких байтах вердикт простарел.
- **Риск-приёмка больше не подменяет вердикт молча.** Стадия в статусе `review` ждёт вердикта, а не несёт риск: `gate accept-risk` на ней отказывает. Приёмка риска на ролевом гейте теперь обязана называть вердикт, который она перекрывает (`parent_event_id` — событие `VERIFY`), и `factory verify` сообщает, если перекрывать нечего. Человек может закрыть эскалированную стадию — но в журнале видно, чей вердикт он перекрыл и почему.
- **Отчёт верификатора защищён от продюсера.** Каталоги отчётов (`artifacts/verification/`, `tasks/*/verification/`) монтируются в песочницу только для чтения — поверх записываемого корня прогона. Раньше продюсер получал в запись родительский каталог своего артефакта, а вместе с ним и каталог отчёта: отчёт, написанный продюсером, ничем не отличался от отчёта верификатора. Роль, которой отчёт писать положено, своё право на запись сохраняет. Каталоги отчётов создаются заранее (`factory init`, импорт плана): защищать то, чего ещё нет, нельзя. Отчёт верификатора исключён из write-scope продюсера **всегда**, а не только когда отчёт валиден.
- **Запись движка больше не следует по symlink.** `runtime/evidence/` создавался лениво, поэтому на первом шаге его не было — и защищать его было нечем: исполнитель успевал создать каталог и подложить в него ссылку с именем, которое движок предсказуемо выберет следующим. Движок писал через неё — от имени оператора, в любой файл. Теперь `runtime/`, `runtime/agent/` и `runtime/evidence/` создаются на `factory init`, а записи движка в зоне, доступной исполнителю (evidence, метрики, отчёт задачи), идут через `safe_write_text`: ссылка удаляется, файл пишется заново, цель за пределами прогона не страдает.
- **Грант исполнителю больше не покрывает корень прогона.** Права на каталог — это права удалить и заменить его содержимое, а в корне лежит control plane. Прежний грант давал исполнителю `rwX` на всё дерево прогона и ставил default-ACL на корень: атомарная запись движка создавала новый inode `state.json`, который наследовал права исполнителя, — и отзыв доступа переставал работать ровно тогда, когда был нужен. Теперь грант идёт по рабочим каталогам (`artifacts/`, `tasks/`, `product/`, `runtime/agent/`), default-ACL ставится на них, а не на корне, и корень остаётся недоступен исполнителю на запись. `factory doctor` предупреждает, если на корне прогона всё же есть чужие права на запись или default-ACL.
- **Граница доверия проверяется на живой машине.** Новый CI-job `integration` ставит `bubblewrap`, `acl` и `polkit`, устанавливает root-helper и заводит исполнителя — и только потом запускает проверки границы. Юнит-тесты могут показать, что код просит правильное; настоящая граница — свойство машины. В сводку job'а попадает список проверок, которые не выполнились, — пропуски больше не молчаливые.
- **Версия установленного пакета сверяется с `VERSION`.** Имя wheel'а проверялось, а то, что пакет внутри отвечает той же версией, — нет. Теперь проверяется и то, и другое.
- **Исполнитель не наследует секреты оператора.** Окружение считалось «всё, кроме `FACTORY_*` и `PYTHONPATH`» — значит, `GITHUB_TOKEN`, `AWS_*`, `NPM_TOKEN`, `SSH_AUTH_SOCK` и `GPG_AGENT_INFO` попадали к агенту целиком. Теперь выбрасываются: ключи провайдера модели (`*_API_KEY`) остаются — без них агент не позвонит в модель, — а всё, что принадлежит оператору, уходит.
- **Read-only не значит приватно.** В режиме по умолчанию песочница монтирует `/` только для чтения, но исполнитель работает под uid оператора и читает всё, что читает оператор: `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.kube`, `~/.docker`, `~/.config/gh`. Теперь эти каталоги закрыты пустым tmpfs, а сокеты сессии (keyring, D-Bus, ssh-agent) замаскированы — к сокету можно подключиться и через bind только для чтения.
- **Проверка `state.current_stage` снова работает.** `current_stage()` отвечала на вопрос и заодно писала ответ в `state` — а `factory verify` сравнивал поле с тем, что только что записал. Проверка не могла сработать никогда. Теперь функция чистая, а поле двигает `set_current_stage`; проверка сравнивает снимок с тем, что говорит pipeline, и ловит расхождение.
- **Импорт плана больше не теряет правки.** Переимпорт плана меняет владельца, требования и разрешённые файлы уже существующей `pending`-задачи, но состояние сохранялось только когда задачи добавлялись. Правки терялись молча, и продюсер работал по плану, с которым никто не соглашался.
- **Отклонённую задачу нельзя отклонить ещё раз.** `task reject` не проверял статус: принятую задачу можно было вернуть в `pending` и снова прогнать.
- **Evidence больше не теряет собственные записи.** Порядковый номер брался из состояния, а при ошибке возвращался ноль — все файлы evidence сливались под одним именем. Запасной источник — журнал.
- **Якорь журнала в evidence больше не `None`.** Поле называлось `event_hash`, а в журнале оно `hash` (и схема запрещает лишние поля) — строка «head None» была бессмысленной ровно там, где проверяющий сверяет сводку с журналом.
- **`assert` не использовался как проверка.** Под `python -O` проверка исчезала, и вердикт без состояния доходил до журнала.
- **Журнал не теряет commit из-за зеркала.** `AUDIT_TRAIL.md` — производное представление, но его сбой (нет места, права) стоял между записью события и сохранением `state.json`: событие было в журнале, а якорь — нет, и `factory verify` это видел. Теперь сбой зеркала не прерывает транзакцию: событие зафиксировано, якорь сдвинут, а в `state.json` появляется `mirror_error`. Зеркало перестраивается из журнала: `factory log audit --run-id <id> [--rebuild]`.
- **Запись строки журнала не может быть частичной.** `write(2)` вправе записать меньше, чем дали; прежний одиночный `os.write` оставлял в журнале обрывок строки, и всякое чтение журнала потом падало на невалидном JSON. Теперь запись идёт циклом до конца, а «записали ноль байтов» — ошибка.
- **Зеркало журнала дописывается, а не перерисовывается.** Перерисовка всего журнала на каждом событии — квадратичная по длине прогона: на тысяче событий это миллион разборов JSON. Теперь зеркало получает одну строку за событие.
- **Якорь состояния стал таким же долговечным, как журнал.** `state.json` переписывается атомарно, но без `fsync`; журнал свой `fsync` делает. Теперь fsync есть и у файла, и у каталога.
- **`--no-sandbox` вместе с `--executor-user` требует явного флага.** Без песочницы отдельный пользователь — единственная граница, и она не защищает control plane: исполнитель может писать журнал и закрывать свои гейты. Предупреждение в stderr легко потерять в логе, поэтому такая комбинация теперь отказывает, пока оператор не скажет `--allow-unsafe-no-sandbox`. `factory doctor` называет случай, когда песочница не работает вовсе (нет `bubblewrap` или запрещён user namespace): тогда граница исполнителя держится на одном tripwire. `docs/threat-model.md` §3.0 — таблица «слой → что закрывает → что не закрывает»: слои не взаимозаменяемы.

### Документация
- `PIPELINE.md` §4 и §5 — правило свежести вердикта и требование сдать отчёт стадии; `docs/runtime.md` §5.10 — почему ответ берётся из хешей, а не из времени файла.

---

## [1.0.12] — 2026-11-11

Закрывает находки независимого аудита от 10 ноября 2026 (ревизия `d40148d`): polkit-правило давало оператору root без пароля, чужой чекпоинт проходил как подписанный, токен человеческого гейта был бессрочным и годился и на приёмку, и на отказ.

### Исправлено
- **Root без пароля через polkit убран.** Правило `50-factory-transient-units.rules` разрешало оператору любой транзиентный юнит `run-*` / `factory-*`, а `systemd-run --system` без `--unit` называется именно `run-*` — любой процесс оператора, включая агента вне песочницы, получал root без пароля. Теперь единственная привилегированная программа — `/usr/local/libexec/factory-root-helper`: фиксированный список подкоманд (`ping`, `install-policy`, `retire-legacy-polkit`, `ensure-user`, `ensure-env-root`, `install-env`, `remove-env`, `remove-pid`, `stop`, `run-as`), никакого shell, никакого произвольного argv. Helper устанавливается один раз (`factory setup-executor` печатает одну команду `sudo install`) и ставит polkit-правило только на себя. `factory doctor` сообщает, если старое правило ещё лежит на диске.
- **Helper не исполняет код оператора.** Установленная программа — самодостаточная копия модуля без `import factory`, с shebang на системном интерпретаторе, принадлежащем root. Прежняя схема (shebang на `sys.executable` оператора и импорт пакета) давала правку файла в домашнем каталоге — то есть root без пароля.
- **Чужой чекпоинт больше не выглядит подписанным.** `verify` отклоняет store, чей `run_id` не совпадает с каталогом прогона (статус `foreign`), и подписывает поля записи, а не обёртку документа.
- **Токен человеческого гейта привязан к решению и к сроку.** `FACTORY_APPROVAL_KEY` — не менее 32 байт; токен `exp.HMAC(key, run|subject|approver|action|exp)` живёт не дольше 24 часов и годится ровно для одного действия (`approve`, `reject`, `accept-risk`, `reset`, `task-reset`). Минтит `factory approval-token`.
- **Журнал не следует по symlink.** Добавка в `blackbox.jsonl` открывается с `O_NOFOLLOW`.
- **Сиды на Python без `filter="data"`.** На 3.10.0–3.10.11 и 3.11.0–3.11.3 (до бэкпорта CVE-2007-4559) распаковка больше не идёт «как есть»: ссылки и спецфайлы отклоняются, биты режима, включая setuid, снимаются.
- **Фильтр стадий в дашборде** заполняется стадиями, а не типами событий.
- **Control plane вне reach исполнителя.** ACL-грант исполнителю больше не покрывает `state.json`, журнал, `checkpoint.json`, `runtime/usage.jsonl`, `runtime/evidence` и `checks`.
- **Тесты границы доверия проверяют тот механизм, который в продукте.** Раньше они вызывали `systemd-run` напрямую и пропускали себя, когда он есть; теперь идут через `pkexec` + helper.
- **Идентичность исполнителя.** `USER`, `LOGNAME` и `SHELL` в окружении исполнителя — его, а не оператора; pid-файлы шагов убираются.
- **Собранный пакет версионирован правильно.** `pyproject.toml` объявлял статическую версию `0.0.0` рядом с `[tool.setuptools.dynamic]`, и setuptools брал именно её: wheel и sdist выходили как `autonomous_sw_factory-0.0.0`, хотя пакет внутри отвечал `factory 1.0.12`. Теперь версия объявлена динамической и берётся из файла `VERSION`; CI проверяет имя собранного wheel'а.
- **Проверка старой границы не падает у непривилегированного пользователя.** Каталог правил polkit — `0750 root:polkitd`, и `Path.is_file()` на `PermissionError` поднимает исключение, а не возвращает `False`: `factory doctor` падал на любом Linux без root. Проверка спрашивает polkit напрямую (транзиентный юнит запускается без пароля — значит root доступен) и сообщает об этом **предупреждением**: на CI-раннере root без пароля выдан через `sudo` осознанно, и это не наша дыра. Предупреждение срабатывает, только если `sudo -n` не проходит, а юнит запускается.
- **Пути helper'а проверяются как POSIX.** На Windows `Path("/run/...").is_absolute()` ложно, и валидация отвергала любой путь; теперь сравнение идёт через `PurePosixPath` — так helper работает на единственной платформе, где он живёт.

### Документация
- `docs/runtime.md` §6.1 описывает новую границу и единственную команду с `sudo`; `docs/threat-model.md` §3.1 — что граница исполнителя закрывает и что нет (сеть остаётся открытой: агенту нужен API модели); `SECURITY.md` — новая привилегированная граница.
- `README.md` больше не обещает «полную автономность» — `tests/test_docs.py::test_readme_does_not_claim_full_autonomy` снова зелёный после рерайта README в 1.0.11.

---

## [1.0.11] — 2026-11-08

Запись пропущена при выпуске; собрана здесь по коммитам между `28b8fd0` и `d40148d`.

### Исправлено
- **Пакет собирался без ресурсов.** `roles/*`, `memory/*`, `ui/static/*`, `templates/**/*`, `runtime/fixtures/**/*` не попадали в `.whl` — после `pip install` фабрика ломалась. Версия пакета теперь берётся из файла `VERSION`, а не дублируется в `pyproject.toml`.
- **Симлинки в worktree-merge.** Ссылка в дереве могла увести `merge()` за пределы разрешённых путей и подставить содержимое приватного файла в прогон.
- **Изоляция исполнителя.** Shell-инъекция в `ensure_env_root`, TOCTOU на staging-файле env и подмена оператора через `LOGNAME` — устранены.
- **Песочница.** Исправлена перевёрнутая проверка родительских путей; `CONTROL_PLANE_FILES`/`CONTROL_PLANE_DIRS` добавлены в запрет на монтирование.
- **Чекпоинты.** Исправлены статусы `stale`/`diverged` и `KeyError: 'index'`.
- **Токены и бюджет.** Вес кириллицы в оценке контекста, `context_window` вместо ручной константы, `None` в бюджете больше не обнуляет счётчик.
- **Карантин.** `verify_lock` допускает `MEDIUM` при человеческом одобрении; порядок веток в `decide()` исправлен.
- **RAG.** Исправлены токенизатор, индексация строк и кэш между проектами.
- **Дашборд.** Formula Injection в экспорте CSV, графики usage, ETag и срез хвоста списка.
- **Бюджет enterprise** приведён к 15M токенов в `PIPELINE.md`.

### Инфраструктура
- **CI** гоняет рабочие кейсы eval с fake-исполнителем, ставит Rust для продуктовых тестов, добавляет `--baseline` и проверяет собранный wheel в чистом окружении.
- **README переписан** для неспециалистов: честные ограничения вверху, технические детали вынесены в `TECHNICAL.md`.

---

## [1.0.10] — 2026-11-06

### Исправлено
- **`fixes.patch` убран из корня** — сырой дифф аудита 1.0.9, продублированный внутри коммита 53b3e21; не является продуктом.
- **Ссылки на архивный handoff.md починили** — `DESIGN.md`, `TECHNICAL.md`, `docs/runtime.md`, `factory/trace.py` теперь указывают на `docs/audit/handoff-1.0.9.md`; `docs/audit/README.md` описывает архив по конвенции каталога. `CHANGELOG.md` не тронут — историческая запись.
- **Flaky-тест `test_doctor_ignores_a_foreign_project_version` теперь стабильно зелёный** — падал только при полном прогоне из-за загрязнения CWD другими тестами; в чистом окружении и при полном прогоне 409/409 passed.

---

## [1.0.9] — 2026-11-04

### Что стало лучше
- **Контекст не обрезается втихую** — перед `executor.execute()` рантайм считает размер промпта (собственные артефакты + RAG-фрагменты) и сравнивает с окном модели из `factory/models.yaml` (`max_tokens × 4 символа × 0.75`). При превышении прогон останавливается с `context_exceeded`, а не подаёт обрезанное вслепую сообщение. Роль никогда не получает обрезанный контекст: задача требует дробить на подзадачи.
- **Документация** — раздел в `README.md`, принцип №8 в `DESIGN.md`, техническое описание §5.3.1 в `docs/runtime.md` с лимитами по тирам (tier-1: 24 576, tier-2: 98 304, tier-3: 393 216 символов).
- **Регрессионный тест** — `gate_reject` при `rework_to == stage_id` возвращает продюсеру `produce` с `feedback` верификатора вместо эскалации (`tests/test_v012_regressions.py`).

---

## [1.0.8] — 2026-11-03

### Что стало лучше
- **Тема оформления: тёмная, светлая или как в системе** — кнопка в шапке дашборда, выбор запоминается, при загрузке страница не мигает чужой темой.
- **Управление с клавиатуры** — `j`/`k` листают события журнала и строки прогонов, `Enter` открывает выбранное, `/` — поиск, `?` — справка по всем клавишам, `g g`/`G` — в начало и конец журнала, `r` — обновить данные.
- **Журнал не тормозит на длинных прогонах** — события догружаются по SSE, а рисуется только видимое окно: 10 000 событий открываются так же быстро, как сто. Текстовый фильтр журнала ищет по всему журналу, а не по последним 50 строкам.

### Исправлено
- Фильтры журнала и переключатель бакета в time-series падали: вызывали несуществующий `loadRun()`.
- README честно говорит: фабрика не полностью автономная — решение на каждом гейте принимает человек.
- `TECHNICAL.md` попал в sdist (ссылка из README.en.md больше не бьётся), версия пакета в `pyproject.toml` догнала реальную.

---

## [1.0.7] — 2026-11-02

**M4: Artifact diff viewer + drawer fix**

### What's better for you
- **Compare artifacts side by side** — open `?compare=<a>,<b>&artifact=spec` to see a line-by-line diff of `spec.md`, `acceptance.md`, or `plan.md` between two runs. Three tabs, color-coded (red for removed, green for added), honest "not created" message when an artifact doesn't exist. State survives reload.
- **Drawer actually closes** — the ✕ button and clicking the backdrop now work reliably. Esc key still works too.

### Technical details
- New endpoint `GET /api/compare/artifact` with `difflib`-based diff, ETag caching, full validation
- Panel cp6 "Артефакты (A vs B)" on compare page with three-tab selector
- Fixed drawer close wiring (moved into `DOMContentLoaded` so elements exist)

### Quality
- Page size: 113 KB (well under 250 KB limit)
- `factory doctor` — OK
- 398 tests pass (390 baseline + 8 new)
- CI: 14/14 jobs green on ubuntu/macos/windows × Python 3.10–3.13

---

## [1.0.6] — 2026-11-02

**M3: Time-series metrics on the dashboard**

### What's better for you
- **See spend over time** — new "Time-series" panel (P9) with four charts: Tokens, Seconds, USD, API calls. No external libraries, pure canvas/SVG. Switch metrics via tabs, choose bucket (stage / event / minute), state saved in URL.
- **Compare runs visually** — time-series data available for comparison view too.

### Technical details
- New endpoint `GET /api/runs/<id>/timeseries` with metrics, bucket params, ETag by journal stamp + bucket
- 9 new tests in `tests/test_ui.py`: endpoint validation, ETag/304, panel presence, URL params, error cases
- Page size ≤ 250 KB (actually ~101 KB), zero external URLs
- "Audit" preset now includes Time-series panel

### Fixed
- 400/404 errors return JSON with `error` field and allowed values list

---

## [1.0.5] — 2026-11-02

**The dashboard finally feels complete**

### What was wrong
The journal on screen was just "last 50 events" with no filters, no counter. Run list couldn't search or sort. Clicking a stage/task/event gave no details. CSV export ignored screen filters. Version 1.0.4 added the metrics panel but left these gaps.

### What's better for you
- **Journal filters that actually work** — filter by verdict, stage, event_type, limit (10–200). State lives in URL (`?verdict=&stage=&event_type=&limit=`), survives reload, passes to polling. Honest counter: "shown / total / filtered". Reset button returns defaults.
- **Find runs fast** — client-side search (`q`) and sort by column headers (`?q=&sort=&dir=`) without page reload.
- **See details instantly** — click any stage, task, or event to open a 420px right-side drawer with full details. Deep link `?event=<seq>` restores it. Esc, ✕, backdrop click close and return focus.
- **Export what you see** — `journal.csv` export now respects the same filters. Format: UTF-8 BOM, `;`, CRLF so Excel in Russian locale opens Cyrillic correctly.
- **Event API** — `GET /api/runs/<id>/events/<seq>` returns full event (validation, 404 if missing), cached by journal stamp.
- **Richer payload** — stages now include `gate_evidence`, `gate_decided_by`, `gate_decided_at`, `gate_approver`; tasks include `artifacts`.

### Technical details
- 41 tests in `tests/test_ui.py`, including `test_journal_filter_hides_fail_outside_the_tail` (117 events, FAIL outside the 50-event tail)
- ETag now includes filter hash (`_filters_hash`)
- Cache key: `(blackbox.jsonl stamp, filters, limit)`

---

## [1.0.4] — 2026-11-01

**Metrics panel + run list that doesn't break the page**

### What was wrong
Run metrics were computed on every cold request but only visible as a snippet in the traceability footer. Both READMEs claimed otherwise. Meanwhile the run list table was 1384px wide on a 1280px viewport, forcing horizontal scroll on the entire page.

### What's better for you
- **Dedicated Metrics panel (P8)** — nine values from `compute_metrics`: first pass rate, rework rate, escaped defects, cycle time p50/p90, artifact cost, top reject reasons (up to 3 "code × N" pairs), verification coverage, traceability coverage. Percentages without decimals, minutes with one decimal, USD with two; `null` = "not measured", calc error = warnbox. Visible in "Audit" preset, in "Operator" and "FinOps" — in catalog but hidden; default size 6×3.
- **"See a run" block in README** — install, `factory ui --runs-dir runs --open`, address `http://127.0.0.1:8420`, one line explaining the dashboard is read-only. Repo description updated, added `dashboard` topic.

### Fixed
- **Run list no longer stretches the page** — table lives in `overflow-x:auto` container; `body` doesn't demand more width than viewport. At 1280px no page-level horizontal scroll, columns don't hide or truncate.
- **`factory ui --runs-dir` actually works** — `cmd_ui` was passing `_runs_root(args)` but `ui` command has no such field; flag was silently ignored and server opened `./runs`.
- **Old layout doesn't auto-open new panel** — `sanitizeLayout` appends missing IDs to end and marks them `hidden`; layout reset returns preset.
- **READMEs no longer claim `compute_metrics` isn't called** — it runs in every cold payload, cached by `state.json`, journal, spec, acceptance, traceability, tests; panel shows all nine values. Panel count — eight including header.

### Measurements

| What | Before | After |
|---|---|---|
| `documentElement.scrollWidth` at 1280 | 1408 | 1270 = `clientWidth`; with hidden scrollbars 1280/1280 |
| Table / container width | 1384 / 1232 | 1384 / 1222, scrolls inside |
| `compute_metrics`, 117 events | 338–359 ms | 315–346 ms (code unchanged) |
| Cold payload | 685–807 ms | 680–748 ms |
| `index.html` size | 62,838 B | 65,414 B, zero external URLs |

- `pytest` — 357 passed
- `factory doctor` — OK
- `factory verify`, `trace`, `metrics`, `log verify` on `examples/nano-todo` — OK

---

## [1.0.3] — 2026-11-01

**Run screen + data export**

### What's new
- **`factory ui` — local read-only dashboard** — `ThreadingHTTPServer` from stdlib, `GET` only: `POST`/`PUT`/`DELETE` get `405`. Run list reads `state.json` and `idea.md` without bundle; run screen builds seven panels (header, 13 stages with real gate IDs, "now", tasks, spend, `REQ` traceability, journal last 50 events) from core read functions. Single file in package: 12-column grid, drag by header, resize handle, panel catalog, presets "Operator / FinOps / Audit / Custom", layout in `localStorage`. Polling every 2s on visible tab, `revision` and `304`; `verify_chain` only by button with cache by `(mtime, size)`. Listens on `127.0.0.1`, not exposed to network, doesn't read `FACTORY_APPROVAL_KEY`, writes zero bytes to `runs/`.

- **Export M1: CSV and `.xlsx`** — "Export ▾" menu in header serves `journal.csv` (full journal, not 50-event screen tail), `tasks.csv`, `usage.csv?by=stage|role|task`, `trace.csv`, book `<run_id>-<date>.xlsx` with six sheets ("Run", "Stages", "Tasks", "Journal", "Spend", "Traceability") and `runs.csv` for all runs. Rows built by same read functions as panels, so file can't diverge from screen. URLs: `/api/export/runs.csv`, `/api/runs/<id>/export/{journal,tasks,usage,trace}.csv`, `/api/runs/<id>/export.xlsx`.

- **CSV format for Russian Excel** — UTF-8 with BOM, `;` delimiter, CRLF. Without BOM and CRLF Excel shows Cyrillic as mojibake; `null` = empty cell, `0` stays `0`. RFC 4180 with comma rejected deliberately.

- **`openpyxl` as extra only** — `pip install autonomous-sw-factory[xlsx]`; lazy import, without it book endpoint returns `501` with hint, doesn't crash. Runtime dependencies unchanged.

### Fixed
- **Stage rejection reopens its tasks** — `gate_reject` at `rework_to == stage_id` returns `s4_build` tasks from `accepted`, `review`, `in_progress` to `pending` and clears lease; `rework_to != stage_id` branch (`s5_acceptance`, `s6_security` → `s4_build`) unchanged.
- **Stage doesn't go to gate with stale verdict** — in `review` next step is verifier if report written before last producer submit (`_report_is_current`).
- **`FAIL` reason reaches producer** — `_feedback` reads last `VERIFY FAIL` by task and stage from journal, order carries `feedback`, `build_prompt` prints it in "Previous review notes" section.
- **Test names from `traceability.json` reach build** (`declared_tests`), and `s3_plan` rejects plan where declared test not in `Allowed Files` of any task.

### Measurements (1 Nov 2026, `runs/nano-todo-verify-role-real`, 117 events)

| What | Size | Time (warm server) |
|---|---|---|
| `journal.csv`, 117 rows | 29,288 B | 11–12 ms |
| `tasks.csv`, 2 rows | 449 B | 11 ms |
| `usage.csv`, 8 stages | 629 B | 9 ms |
| `trace.csv`, 3 REQ | 431 B | 4 ms |
| `runs.csv`, 87 runs | 15,263 B | 36 ms |
| `<run_id>.xlsx`, 6 sheets | 22,386 B | 105–130 ms |

100,000 events (synthetic 45 MB journal): table 3.18s, CSV 3.33s / 25.7 MiB, book 52.6s / 4.1 MiB, peak RSS 595 MiB — book on hundred-thousand rows is expensive due to openpyxl, CSV remains cheap path.

Header at 1280px stays single line: 1260px used, `scrollWidth == clientWidth`, no wrap (measured in headless Chromium, not by eye).

### Update
```bash
pip install -U autonomous-sw-factory            # dashboard without .xlsx
pip install -U "autonomous-sw-factory[xlsx]"   # plus .xlsx book
```

`VERSION` 1.0.3, tag `v1.0.3`. Tests: 353 (was 341): 12 new in `tests/test_ui.py`, no existing test weakened. CI — 14/14 on Ubuntu/macOS/Windows × Python 3.10–3.13, including sdist build and install in clean env without `openpyxl`.

---

## [1.0.2] — 2026-11-01

**Independent verifier becomes a real runtime step, requirements become code**

### What's new
- **Independent verifier — real step, not a signature** — role `02-independent-verifier` now executes before each of seven role-gates (`s15_quarantine`, `s2_architecture`, `s3_plan`, `s4_build`, `s5_acceptance`, `s6_security`, `s8_docs`) and before every `TASK_DONE`. Report `artifacts/verification/<stage>/verification.md` (or `tasks/<task_id>/verification/verification.md`) must contain three adversarial checks with command and actual output, and one `PASS`/`FAIL` verdict; template choice `PASS | FAIL` counts as invalid. `VERIFY` event written only by `02`, `VERIFY` enters `ARTIFACT_RECORDS`, and `factory verify` requires last `VERIFY PASS` before `GATE_DECISION` and `TASK_DONE`. `FAIL` verdict returns stage or task to rework.

- **`verification_policy: "role"` in `state.json`** — new runs enable the check; schema field optional. Historical runs including `examples/nano-todo` not rewritten and pass `factory verify` as before. For them verification report artifact doesn't exist (`requires_policy`).

- **`--fake-scenario verification-fail`** — first report per item gets `FAIL`, then `PASS`: rework cycle test without model.

- **`--fake-scenario verification-invalid`** — first report per item leaves template choice `PASS | FAIL`, then `PASS`: step repeats, run converges, `runtime/evidence/` gets `report_invalid` record.

- **Evidence `report_invalid` for invalid report** — `_complete_verification` returns validation errors, runtime writes step `{"status": "report_invalid", "errors": [...], "report": "<path>"}` via same mechanism as other steps. Before, retry after invalid report was only visible in executor transcript, not in audit. Valid report still writes nothing extra.

- **`factory usage --run-id ID [--by stage|task|role] [--json]`** — read-only report from `runs/<id>/runtime/usage.jsonl`. Fields: `steps`, `api_calls`, `prompt_chars`, `tokens_in`, `cache_read`, `tokens_out`, `tokens`, `tokens_billable`, `seconds`, `usd`. Stages in `pipeline.yaml` order, `--by task` puts taskless rows in `-`, `--by role` sorts roles. `null` doesn't become zero: if record lacks field, field total is `null`. Broken JSONL line skipped; empty or missing ledger gives zeros and stderr warning; unknown `run_id` → exit `1`. `usd` at `0.0`/`null` labeled "usd not measured", not presented as price. Docs — `docs/runtime.md` §5.8 and `docs/metrics.md`.

### Changed
- **"Deterministic check" in stage report becomes code rule** — `validate_verification_report(require_deterministic_check=True)` requires at least one `### Check N` block with `- Command:` containing `verify`, i.e. report relies on `factory verify --run-id <id> --stage <stage>`; otherwise report invalid and step repeats. Before this was only a prompt paragraph. For task report rule doesn't apply (`require_deterministic_check=False`): `factory verify` has no task scope, deterministic proof there is check command from `plan.md`. Measured on nine real reports `runs/nano-todo-verify-role-clean`: `factory verify` present in 7/9 (7/7 stage, 0/2 task), after change valid 9/9; stage report without such check invalid, test exists.

- **`s5_acceptance` prompt requires literal `PASS`** — both real runs got rework on `s5_acceptance`: producer wrote "passed by test", `validate_acceptance` rejected stage. Now stage prompt has "Acceptance matrix rules" block: in `Status` column — literal `PASS`, template intentionally leaves `PENDING`, pre-filling `PASS` before verification forbidden.

- **Verifier prompt requires single word in verdict** — two of eleven steps in green run were retries after invalid report: model left template choice `PASS | FAIL`. Verifier assignment (stage and task) now says: in `- Verdict:` line — exactly one word, `PASS` or `FAIL`; leftover choice invalid and step repeats. `verification_verdict` unchanged — it already rejected ambiguity.

- **Task verifier assignment no longer promises `factory verify`** — command has no task scope, so "one check is `factory verify` for stage" replaced with "task check command from `plan.md`": nine real reports showed verifier worked exactly that way.

- **`task_accept` no longer writes stub `verification.md` in new runs** — without valid report with `PASS` it fails (`VerificationError`), and CLI `factory task accept` too. Legacy stub remains only for runs without `verification_policy`.

- **`gate_approve` from role-approver checks report and writes `VERIFY` before `GATE_DECISION`; `FAIL` → reject, gate doesn't close.**

- **Fake reference regenerated:** `nano-todo` 13/33 → 22/48, `standard-mini` 15/35 → 24/50 (steps/events). `eval/baseline.json` updated after green fake run; `eval/baseline-hermes.json` untouched.

- **Budgets `nano`, `standard`, `brownfield` remeasured after verifier** — rule: worst green real measurement × 1.25, round up. `nano`: 5.2M → **7.8M** (6.2M, `nano-product-mini`, 22 steps); `standard`: 2.9M → **9.5M** (7.6M, `product-mini`, 28 steps); `brownfield`: 4.5M → **9.1M** tokens and 30 → **60** min (7.3M, 28 steps, 44.2 min). `minutes` for `nano` and `standard` unchanged: calculated 50 and 75 min below active 120. `enterprise` not measured (no case) and unchanged — now 6M below measured `standard` need. `usd` nowhere changed: provider doesn't return price (`usd` = 0.0, "not measured").

- **`eval/baseline-hermes.json` not rewritten: real run of five cases gave 2 green of 5.** `brownfield-proxy-mini` (28 steps / 53 events / 7.3M) and `product-mini` (28 / 50 / 7.6M) green; `nano-todo` and `nano-product-mini` failed `REQ` coverage in `traceability.json` (references tests not in declared files), `standard-mini` escalated on `s4_build`: verifier found tests don't run with case's canonical command without `PYTHONPATH`, and `gate_reject` at `rework_to == stage_id` doesn't reopen tasks — three checks of same files and escalation. `write_baseline` refuses to write baseline from failing cases, so file stayed same.

- **Brownfield `fake2` → `real2` delta recorded.** `factory compare`: steps 17/17, events 38/38, artifacts 173 same / 44 changed / 1 only left / 175 only right. Cost breakdown by stages and tasks, top-5 drivers, three cost-reduction candidates — in `handoff.md`, "Brownfield cost" section. Prompts in this session unchanged: cheapening effect without real run not proven.

### Verified
- CI run `41282195622` on `d9f75e5` — 14/14 jobs (ubuntu/macOS/Windows × Python 3.10–3.13, eval, build). CI on release commit — also 14/14; run number in `v1.0.2` release description.
- Locally: 311 tests, `factory doctor` — OK, `tests/test_docs.py` — 9 passed, fake eval `nano-todo` 22/48 and `standard-mini` 24/50 — `match`, `examples/nano-todo`: `VERIFY OK`, `trace` 3/3, `log verify` CHAIN OK, product tests 3 OK.
- Real run of five eval cases on Hermes: 2 of 5 green (`brownfield-proxy-mini`, `product-mini`); `nano-todo` and `nano-product-mini` red by `REQ` coverage in `traceability.json`, `standard-mini` escalated on `s4_build`. `eval/baseline-hermes.json` therefore not rewritten — recorded, not covered up.

---

## [1.0.1] — 2026-10-31

- `traceability` checks test function name, not just file
- Legal `re-record` of accepted artifact (`ARTIFACT_RERECORD`, §5.7 `docs/runtime.md`)
- New human-readable factory description in `README.md`/`README.en.md`
- CI run `41221412801` (14/14)

---

## [1.0.0] — 2026-10-31

First stable release. Full `nano`, `standard`, `brownfield` on real product (`nano-product-mini`, `product-mini`, `brownfield-proxy-mini`), five records in `eval/baseline-hermes.json`, mode ceilings from measurements, green CI on ubuntu/macOS/Windows (run `41215608643`, 14/14).

---

## Older Versions

- `0.3.0` — Signed checkpoints, eval set, run comparison
- `0.2.1` — CI fix: sandbox tests on runners
- `0.2.0` — Executable runtime: work orders in, verified artifacts out
- `0.1.2` — Audit fixes: transactional core and artifact integrity
- `0.1.1` — Audit fixes
- `0.1.0-preview` — Initial preview