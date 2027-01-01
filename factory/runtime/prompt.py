"""Assemble the prompt an executor receives for one work order.

The prompt is deliberately boring: role card, stage, the exact artifacts that
are still missing, the templates, what is already accepted, the paths that may
be written, and the rules.  No journal dump: a model that receives the whole
history starts arguing with it instead of working.
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any

from ..artifacts import plan_rows, validate_stage
from ..config import PACKAGE_ROOT, load_pipeline, project_root
from ..logging import get_logger
from ..pipeline import effective_roles
from ..state import find_stage, load_state
from .base import RuntimeFailure
from .staging import reject_symlink_chain

ROLE_CARD_LIMIT = 4500
TEMPLATE_LIMIT = 2200
ACCEPTED_LIMIT = 12
SUMMARY_LIMIT = 160
CONSTRAINTS_LIMIT = 4000
CONSTRAINTS_FILE = "constraints.md"

log = get_logger("factory.runtime.prompt")


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n… (обрезано)"


def _demote_headings(text: str) -> str:
    """Keep the section title the only H1: case files bring their own headings."""
    out: list[str] = []
    fenced = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        out.append(f"#{line}" if not fenced and line.startswith("#") else line)
    return "\n".join(out)


def _first_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped[:SUMMARY_LIMIT]
    return ""


def _read_run_file(base: Path, candidate: Path) -> str | None:
    """Read a host file under `base`, refusing symlinks and escapes.

    `build_prompt` runs in the host process, outside the sandbox: a
    symlinked idea or accepted artifact must not pull a host secret into
    the prompt.  Returns None when the path is refused, missing or not a
    regular file.
    """
    try:
        base_abs = Path(os.path.abspath(base))
        candidate_abs = Path(os.path.abspath(candidate))
        reject_symlink_chain(base_abs, candidate_abs)
        if candidate.is_symlink() or not candidate.is_file():
            return None
        if not candidate.resolve().is_relative_to(base.resolve()):
            return None
        return candidate.read_text(encoding="utf-8")
    except (RuntimeFailure, OSError, UnicodeDecodeError):
        return None


def _fenced_block(text: str, language: str = "") -> str:
    """A Markdown fence longer than any backtick run in `text`."""
    longest = run = 0
    for char in text:
        if char == "`":
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text}\n{fence}"


def _role_card(role: str) -> tuple[str, str]:
    from ..plugins import resolve_role_card

    path = resolve_role_card(role)
    if path is None or not path.is_file():
        return role, ""
    try:
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, UnicodeDecodeError):
        return role, ""
    lines = text.split("\n")
    if lines and lines[0].strip() == "---":
        for index in range(1, len(lines)):
            if lines[index].strip() == "---":
                text = "\n".join(lines[index + 1 :])
                break
    return role, _clip(text, ROLE_CARD_LIMIT)


def _task_row(run_dir: Path, task_id: str) -> list[str]:
    for row in plan_rows(run_dir):
        if row[0] == task_id:
            return row
    return []


def _accepted_context(run_dir: Path, order: dict[str, Any], registry: dict[str, Any]) -> list[str]:
    state = load_state(run_dir)
    pipeline = load_pipeline()
    lines: list[str] = []
    # Последние принятые стадии первыми: на поздних стадиях architecture.md,
    # plan.md и security-review не вытесняются первыми двенадцатью из начала
    # пайплайна (RUN-12).
    for stage in reversed(pipeline["stages"]):
        if state["stage_status"].get(stage["id"]) != "accepted":
            continue
        if stage["id"] == order.get("stage"):
            continue
        for artifact_id in stage["artifacts"]:
            spec = registry["artifacts"][artifact_id]
            base = project_root() if spec.get("root") else run_dir
            text = _read_run_file(base, base / str(spec["path"]))
            if text is None:
                continue
            summary = _first_line(text)
            lines.append(f"- `{spec['path']}` — {summary or 'без заголовка'}")
            if len(lines) >= ACCEPTED_LIMIT:
                return lines
    return lines


def build_prompt(  # noqa: C901
    order: dict[str, Any],
    *,
    run_dir: Path,
    role: str | None = None,
    evidence: list[str] | None = None,
    workspace: Path | None = None,
    staging: Path | None = None,
) -> str:
    from ..config import load_pipeline as _pipeline
    from ..config import load_run_artifacts

    workspace = Path(workspace) if workspace is not None else run_dir
    staging = Path(staging) if staging is not None else None

    pipeline = _pipeline()
    state = load_state(run_dir)
    registry = load_run_artifacts(run_dir, state)
    role = str(role or order.get("next_role") or (order.get("roles") or [""])[0] or "")
    stage_id = order.get("stage")
    stage = find_stage(pipeline, stage_id) if stage_id else None

    lines: list[str] = []
    title, card = _role_card(role)
    lines.append(f"# Роль: `{title}`")
    if card:
        lines.append(card)
    else:
        lines.append("Карточка роли не найдена; работай по описанию задания ниже.")
    lines.append("")

    if stage is not None:
        lines.append(f"# Стадия `{stage['id']}`: {stage['title']}")
        lines.append(f"Режим: `{state['mode']}`. Статус стадии: `{state['stage_status'].get(stage['id'])}`.")
        lines.append("Критерии выхода:")
        lines.extend(f"- {item}" for item in stage["exit"])
        lines.append("")
        if stage["id"] == "s3_plan":
            lines.append("# Правила плана")
            lines.append(
                "- Каждый `REQ` из `spec.md` покрыт хотя бы одной задачей. Задачи, которые меняют "
                "один и тот же файл, обязаны быть связаны `depends_on` — иначе импорт плана "
                "отклоняется движком."
            )
            lines.append(
                "- `artifacts/traceability.json` принят на `s1_spec` и после гейта заморожен: не "
                "переписывай его. Распределение `REQ` по задачам в плане должно следовать матрице "
                "(её поле `tasks`), а не наоборот; колонку `REQ` плана и раздел «Покрытие REQ» "
                "построй по ней. Ссылки матрицы обязаны указывать на существующие `TASK-00N` — "
                "это проверяется на гейте `s3_plan`."
            )
            lines.append("")
        if stage["id"] == "s5_acceptance":
            lines.append("# Правила матрицы приёмки")
            lines.append(
                "- В колонке `Статус` каждой строки таблицы `## 1. Матрица приёмки` "
                "(`artifacts/acceptance.md`) пиши дословно `PASS`. Любая другая формулировка — "
                "«пройдено тестом», `OK`, `DONE`, `PENDING` — отклоняется валидатором: строка без "
                "`PASS` значит, что `REQ` не принят, и стадия уходит в rework."
            )
            lines.append(
                "- Шаблон оставляет `PENDING` намеренно: статус заполняется только по факту проверки, "
                "но заполняется словом `PASS`. Предзаполнять `PASS` до проверки запрещено."
            )
            lines.append("")

    idea_path = run_dir / "idea.md"
    idea_raw = _read_run_file(run_dir, idea_path)
    if idea_raw:
        idea_text = _clip(idea_raw, 2000)
        if idea_text:
            lines.append("# Идея продукта (вход от человека)")
            lines.append(idea_text)
            lines.append("")
            lines.append(
                "Это единственный источник истины о продукте: не подменяй его своей памятью, "
                "привычками или другими проектами на этой машине."
            )
            lines.append("")

    # Eval runs carry the case frame in `constraints.md` (copied by the eval
    # harness).  It is absent for a normal run, so no empty heading appears.
    constraints_path = run_dir / CONSTRAINTS_FILE
    constraints = (_read_run_file(run_dir, constraints_path) or "").strip()
    if constraints:
        lines.append("# Ограничения кейса")
        lines.append(_clip(_demote_headings(constraints), CONSTRAINTS_LIMIT))
        lines.append("")
        lines.append(
            "Это рамки кейса, а не режима: число `REQ`, состав задач и роли "
            "стадии проверяются, поэтому следуй им буквально."
        )
        lines.append("")

    accepted = _accepted_context(run_dir, order, registry)
    if accepted:
        lines.append("# Что уже принято (кратко)")
        lines.extend(accepted)
        lines.append("")

    lines.append("# Задание")
    instructions = str(order.get("instructions") or "")
    action = str(order.get("action") or "")
    if action != "verify" and (
        "then submit" in instructions.lower() or "factory submit" in instructions.lower()
    ):
        # Движок пишет инструкции для человека ("… и затем сдай их").
        # Исполнитель не должен сдавать сам — это привело бы к повторной
        # сдаче того же набора артефактов на каждом шаге. Проверка — по
        # точному маркеру, а не по подстроке "submit": иначе слово
        # "submitted" в инструкциях верификатора стирало бы его задание
        # целиком (RUN-03).
        instructions = (
            "Создай или обнови объявленные артефакты. Сдачу, проверку и гейты "
            "выполняет рантайм: тебе не нужно ничего сдавать."
        )
    lines.append(instructions)
    if order.get("task_id"):
        task = state["tasks"].get(str(order["task_id"]), {})
        row = _task_row(run_dir, str(order["task_id"]))
        lines.append("")
        lines.append(f"## Задача `{task.get('task_id')}` (владелец `{task.get('owner')}`)")
        lines.append(f"- REQ: {', '.join(task.get('reqs') or []) or '—'}")
        lines.append(
            "- Разрешённые файлы: "
            + (", ".join(f"`{item}`" for item in task.get("allowed_files") or []) or "—")
        )
        lines.append(f"- Отчёт: `tasks/{task.get('task_id')}/deliverable.md` (шаблон `templates/deliverable.tmpl`)")
        if len(row) >= 6 and row[5]:
            lines.append(f"- Команда проверки: `{row[5]}`")
        lines.append("- Не меняй файлы других задач и не выходи за разрешённые файлы.")
    lines.append("")

    declared = [str(item) for item in order.get("declared_tests") or []]
    if declared and order.get("action") == "produce":
        lines.append("# Тесты, объявленные в `traceability.json`")
        lines.append(
            "Матрица требований заморожена: объяви в тестах ровно эти имена. "
            "Переименованный тест разрывает покрытие `REQ`, и ни одна проверка "
            "стадии этого не покажет."
        )
        lines.extend(f"- `{item}`" for item in declared)
        lines.append("")

    stage_errors: list[str] = []
    if stage is not None:
        stage_errors = validate_stage(
            run_dir,
            stage,
            registry,
            state["tasks"],
            verification_policy=str(state.get("verification_policy") or "") or None,
        )
    if stage_errors:
        lines.append("# Детерминированная проверка стадии не проходит")
        lines.extend(f"- {error}" for error in stage_errors[:8])
        lines.append("")
        if stage is not None and stage["id"] == "s1_spec":
            lines.append(
                "Каждый `REQ`, перечисленный в `spec.md`, обязан дословно присутствовать "
                "в `spec-human.md` и быть ключом в `traceability.json`."
            )
            lines.append("")
        if stage is not None and stage["id"] == "s3_plan":
            build_roles = effective_roles(
                pipeline, state["mode"], find_stage(pipeline, "s4_build")
            )
            # The verifier never owns a plan task: `_validate_plan_graph`
            # rejects it at the gate, so offering it as an owner role only
            # produces a plan the gate refuses.
            owner_roles = [role for role in build_roles if role != "02-independent-verifier"]
            lines.append(
                "Колонка роли в таблице `plan.md` должна содержать только роли, "
                f"активные на `s4_build` в режиме `{state['mode']}`: "
                + ", ".join(f"`{role}`" for role in owner_roles)
                + ". Роль `02-independent-verifier` не может владеть задачей плана. "
                "Роль, которая писала план, не обязана исполнять задачи. "
                "Пути в колонке `Allowed Files` — относительно каталога прогона, "
                "без префикса `runs/<run_id>/`."
            )
            lines.append("")
        if stage is not None and stage["id"] == "s15_quarantine":
            lines.append(
                "Область сканирования — только каталог `skills/` внутри корня проекта. "
                "Не сканируй `~/.hermes`, `~/.claude`, `~/.codex` и другие библиотеки "
                "хост-агента: фабрика отвечает только за скиллы, которые ставит сама. "
                "Если в `skills/` нет скиллов, лок — `{\"schema_version\": \"1.0.0\", "
                "\"skills\": []}`. Пути в локе указываются относительно корня проекта и "
                "обязаны существовать. Отсутствие каталога `skills/` — штатный случай: "
                "достаточно одного поиска, чтобы это установить. Не перебирай дерево "
                "прогона, не читай `/proc`, `mountinfo` и не диагностируй песочницу — "
                "это работа рантайма; о неудачной записи достаточно одной строки в отчёте."
            )
            lines.append("")

    pending = list(order.get("pending_artifacts") or [])
    own = [item for item in pending if str(item.get("owner") or "") in {"", role}]
    foreign = [item for item in pending if item not in own]
    if own:
        lines.append("# Чего не хватает у тебя")
        specs = {str(spec.get("id")): spec for spec in order.get("artifacts") or []}
        for item in own:
            spec = specs.get(str(item.get("id")), {})
            lines.append(f"## `{item.get('path')}` (id `{item.get('id')}`, владелец `{item.get('owner')}`)")
            errors = item.get("errors") or []
            if errors:
                lines.append("Текущие ошибки валидации:")
                lines.extend(f"- {error}" for error in errors)
            required = spec.get("required_sections") or []
            if required:
                lines.append("Обязательные секции (заголовки должны совпадать дословно):")
                lines.extend(f"- `{section}`" for section in required)
            template = spec.get("template")
            if template:
                template_path = PACKAGE_ROOT / str(template)
                if template_path.is_file():
                    try:
                        template_text = _clip(
                            template_path.read_text(encoding="utf-8"), TEMPLATE_LIMIT
                        )
                    except (OSError, UnicodeDecodeError):
                        template_text = ""
                    if template_text:
                        lines.append(f"Шаблон `factory/{template}`:")
                        lines.append(_fenced_block(template_text, "markdown"))
            lines.append("")
    else:
        lines.append("# Чего не хватает у тебя")
        if foreign:
            lines.append("Твои артефакты на месте; стадия ждёт другие роли:")
        elif order.get("feedback"):
            lines.append(
                "Артефакты на месте, но проверка вернула FAIL: исправь замечания ниже, "
                "перезаписав соответствующие файлы."
            )
        elif stage_errors:
            lines.append(
                "Артефакты на месте, но стадия не проходит проверку: исправь ошибки выше, "
                "перезаписав соответствующие файлы."
            )
        else:
            lines.append("Все объявленные артефакты стадии на месте; проверь их валидность и заверши стадию.")
        lines.append("")
    if foreign:
        lines.append("# Ждут другие роли (не пиши их файлы)")
        lines.extend(
            f"- `{item.get('path')}` — `{item.get('owner')}`" for item in foreign
        )
        lines.append("")

    if evidence or order.get("feedback"):
        # The verifier's last FAIL is the order's `feedback`; `evidence` is the
        # loop's per-step note.  Same heading, never the same line twice.
        notes = list(dict.fromkeys([*(order.get("feedback") or []), *(evidence or [])]))
        lines.append("# Замечания предыдущей проверки")
        lines.extend(f"- {item}" for item in notes)
        lines.append("")

    # RAG: релевантные фрагменты из репозитория фабрики для контекста роли.
    # Индекс вспомогательный — если не собран, промпт собирается без него.
    try:
        from ..retrieval import retrieve as _retrieve
        rag_query = " ".join(
            str(part)
            for part in (
                order.get("instructions") or "",
                role,
                str(order.get("stage") or ""),
            )
            if str(part).strip()
        )
        if rag_query:
            rag_results = _retrieve(rag_query, k=3)
            if rag_results:
                lines.append("# Контекст из репозитория")
                lines.append(
                    "Релевантные фрагменты кода и документации репозитория фабрики:"
                )
                for r in rag_results:
                    lines.append(
                        f"- {r['path']}:{r['start_line']}-{r['end_line']} "
                        f"(score={r['score']:.2f})"
                    )
                    lines.append(_fenced_block(r["text"].strip()[:500]))
                lines.append("")
    except Exception:  # noqa: S110 - RAG уточняющий: без него промпт собирается без репозиторного контекста
        log.warning("RAG context unavailable for prompt", exc_info=True)

    lines.append("# Разрешённые пути")
    lines.append(f"Работай только внутри `{workspace}`. Разрешено писать:")
    pending_paths = [str(item.get("path")) for item in own]
    if not pending_paths and (stage_errors or evidence or order.get("feedback")):
        # A gate can reject a stage whose artifacts already exist (for example
        # a plan whose tasks share a file without a dependency).  The rework
        # step then has nothing pending, and an empty "allowed" list told the
        # agent it could rewrite nothing.
        pending_paths: list[str] = []
        for spec in order.get("artifacts") or []:
            if spec.get("root"):
                # Корневой артефакт адресуется путём реестра (`skills-lock.json`),
                # чтобы lookup в specs_by_path нашёл его и подставил staging.
                path = str(spec.get("path") or "")
            else:
                path = str(spec.get("resolved_path") or spec.get("path") or "")
            if not path or spec.get("per_task"):
                continue
            if str(spec.get("owner") or "") not in {"", role}:
                # Артефакт другой роли — на этом шаге его править нельзя.
                continue
            candidate = Path(path)
            if not spec.get("root") and candidate.is_absolute():
                with contextlib.suppress(ValueError):
                    path = candidate.relative_to(run_dir.resolve()).as_posix()
            pending_paths.append(path)
    verification_order = bool(order.get("artifacts")) and all(
        spec.get("report") == "verification" for spec in order.get("artifacts") or []
    )
    if order.get("task_id") and not verification_order:
        task = state["tasks"].get(str(order["task_id"]), {})
        pending_paths.extend(str(item) for item in task.get("allowed_files") or [])
        pending_paths.append(f"tasks/{order['task_id']}/deliverable.md")
    if stage is not None and stage["id"] == "s_in" and not verification_order:
        # The drill writes a git bundle, a worktree archive and a restore
        # clone.  They are not registry artifacts, but they are evidence the
        # case checks and must be inside the run.
        pending_paths.append("backups/")
    specs_by_path = {
        str(spec.get("path")): spec for spec in order.get("artifacts") or []
    }
    for path in dict.fromkeys(pending_paths):
        writable = path
        spec = specs_by_path.get(path)
        if staging is not None and spec is not None and spec.get("root"):
            try:
                staging_rel = staging.relative_to(workspace)
            except ValueError:
                staging_rel = staging
            writable = (staging_rel / "_root" / str(path)).as_posix()
            lines.append(
                f"- `{writable}` (корневой артефакт проекта; путь `{path}` в прогоне read-only)"
            )
            continue
        lines.append(f"- `{path}`")
    lines.append("")

    if staging is not None:
        try:
            staging_rel = staging.relative_to(workspace)
        except ValueError:
            staging_rel = staging
        lines.append("# Staging")
        lines.append(f"Корень прогона не смонтирован целиком на запись. Объявленные артефакты "
                     f"пишутся через `{staging_rel}`: хост проверит этот каталог и перенесёт "
                     "изменения в прогон после твоего хода. Пути выше уже указывают на нужное "
                     "место — не добавляй префикс повторно.")
        lines.append(
            "Не пытайся обойти staging: абсолютные пути, `..`, символические и жёсткие ссылки "
            "за его пределами отклоняются, и вся пачка не переносится."
        )
        lines.append("")

    lines.append("# Правила")
    lines.append("- Запрещено менять `state.json`, `blackbox.jsonl`, `blackbox.lock`, `.git` и код движка `factory/`.")
    lines.append(
        "- Не читай исходники движка (`factory/**`, `factory/artifacts.yaml`, `factory/artifacts.py`): "
        "шаблоны уже вложены в этот промпт, а правила проверки изложены ниже. Чтение движка не "
        "улучшает артефакт, но оплачивается на каждом следующем вызове."
    )
    lines.append("- Запрещено писать вне каталога прогона и создавать символические ссылки.")
    lines.append("- Не оставляй незаполненные `{{...}}` и пустые секции: валидатор движка их отклонит.")
    lines.append(
        "- Как проверяются Markdown-артефакты (это весь набор правил, другого не требуется): "
        "каждый обязательный заголовок — отдельная строка, совпадающая дословно, вне ```-блоков; "
        "под заголовком минимум одно слово; строки вида `{{имя}}` запрещены. "
        "Валидацию выполняет рантайм после сдачи — перечитывать свои файлы для самопроверки не нужно."
    )
    lines.append(
        "- Работай минимальным числом шагов: прочитай только то, чего нет в этом промпте, "
        "запиши файлы и заверши ход. Каждый лишний инструментальный вызов удорожает шаг."
    )
    lines.append("- Пиши артефакты на русском языке, в стиле шаблонов.")
    tests_dir = str((registry.get("artifacts") or {}).get("product_tests", {}).get("path") or "product/tests/")
    lines.append(f"- После `s5_acceptance` тесты продукта заморожены: не меняй `{tests_dir}`.")
    if state.get("mode") == "brownfield":
        lines.append(
            "- Режим `brownfield`: вноси только точечные аддитивные правки. "
            "Запрещено переписывать существующие файлы с нуля, сокращать их "
            "структуру или удалять публичные классы, методы и функции без явного "
            "требования задачи."
        )
    lines.append("- Не запускай сетевые установки и не подключай новые зависимости без разрешения.")
    lines.append(
        "- Не запускай команды `factory ...` (submit, verify, gate, task): это делает рантайм. "
        "Твоя работа заканчивается на файлах в разрешённых путях."
    )
    if stage is not None and stage["id"] == "s_in":
        lines.append(
            "- На `s_in` разрешено и требуется выполнять `git` и `tar`: "
            "бэкап-бандл, архив worktree и манифест кладутся в `backups/`. "
            "Восстановление проверяется во временном каталоге `mktemp -d` в tmpfs песочницы "
            "(`/tmp`) — это единственное исключение из запрета писать вне прогона: клон из "
            "архива не попадает в staging и не упирается в лимит promote. "
            "Читать `.git` нужно, менять — нет."
        )
    lines.append("")
    lines.append("# Формат ответа")
    lines.append("1. Что сделано (2–5 строк).")
    lines.append("2. Созданные или изменённые файлы (точные пути).")
    lines.append("3. Чем проверено — только если в твоём наборе инструментов есть терминал; иначе одной строкой: «проверку выполняет рантайм».")
    return "\n".join(lines)
