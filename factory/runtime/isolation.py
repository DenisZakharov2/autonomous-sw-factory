"""Запуск исполнителя под отдельным Unix-пользователем (граница после bwrap).

`bwrap` изолирует файловую систему, но агент остаётся под тем же uid, что и
фабрика: ему доступны секреты пользователя с правами 0644 в читаемых каталогах
и всё, что видит этот uid.  Следующая граница — отдельный аккаунт.

Root здесь не выдаётся пакетом.  Раньше polkit разрешал оператору любой
транзиентный юнит `run-*` / `factory-*`, а `systemd-run --system` без
`--unit` называется именно `run-*`: это был root без пароля для оператора и
для любого его процесса, включая агента вне песочницы.

Теперь единственная привилегированная программа — `/usr/local/libexec/
factory-root-helper`: создать системного пользователя без шелла, поставить
polkit-правило на себя, записать один env-файл в `/run` и сбросить uid перед
`exec`.  Произвольную команду от root она не принимает: список подкоманд
фиксирован, каждый путь проверяется.

Два независимых слоя защиты:

1. **DAC (uid).**  Процесс исполнителя работает под чужим uid: файлы
   пользователя с правами 0600/0700 (`~/.ssh`, `~/.gnupg`, приватные конфиги)
   для него закрыты ядром.  Доступ открывается точечно через POSIX ACL:
   traverse (`--x`) на цепочке каталогов и `rwX` + default-ACL на рабочие
   каталоги прогона и на `~/.hermes/{cache,logs,installs}` — единственные
   каталоги, которые CLI реально нужны на запись.  Корень прогона в грант
   не входит: права на каталог — это права удалить и заменить его
   содержимое, а в корне лежит control plane.
2. **bwrap (прочитанное пространство).**  В режиме отдельного пользователя
   профиль песочницы уже не монтирует `/` read-only, а собирает пространство
   из явных привязок: системные каталоги ro, каталог прогона rw, control
   plane ro поверх, `runtime/agent` rw.  `/home` внутри пространства не
   существует, кроме пути к каталогу прогона и явных `--sandbox-rw`.

Окружение исполнителя передаётся не через командную строку (она видна в
`ps`), а через файл `/run/factory-executor/<run-id>.env` (root:executor
`0640`).  Его пишет только helper, и только если исходный файл принадлежит
вызывающему `pkexec`.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .base import RuntimeFailure
from .root_helper import (
    ENV_ROOT,
    LEGACY_POLKIT_RULE,
    POLKIT_RULE_PATH,
    POLKIT_RULE_TEMPLATE,
    HelperError,
    prepare,
    render_helper_script,
    validate_operator,
)
from .staging import reject_symlink_chain

EXECUTOR_USER_DEFAULT = "factory-executor"
HELPER_PATH = Path("/usr/local/libexec/factory-root-helper")
# Имя правила живёт в root_helper: установленная копия helper'а ставит ровно то
# же правило, что и этот модуль.
POLKIT_RULE = POLKIT_RULE_TEMPLATE

_HOME_GRANTS = ("cache", "logs", "installs")
# Каталоги прогона, в которые исполнитель пишет.  Корень прогона сюда не
# входит намеренно: в корне лежит control plane, а права на каталог — это
# права удалить и заменить его содержимое.
EXECUTOR_WRITE_DIRS = ("artifacts", "tasks", "product", "runtime/agent")
_UNIT_SAFE_RE = re.compile(r"[^a-z0-9-]+")
_STEM_MAX = 80
USER_NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


class ExecutorUserError(RuntimeFailure):
    """Отдельный пользователь недоступен или настройка не завершена."""


def _run(
    argv: list[str], *, input_text: str | None = None, timeout: float = 60.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        input=input_text,
        check=False,
        timeout=timeout,
    )


def privileged(args: list[str], input: bytes | None = None) -> None:
    """Запустить root-helper через pkexec. Произвольный argv в root не уходит.

    `input` уходит helper'у в stdin. Env-файл передаётся именно так: путь к
    временному файлу оставлял окно между проверкой владельца и чтением, а
    содержимое, прочитанное из stdin уже после сброса uid, подменить нельзя.
    """
    try:
        prepare(args)
    except HelperError as exc:
        raise ExecutorUserError(str(exc)) from exc
    if not helper_installed():
        raise ExecutorUserError(
            f"root-helper не установлен: {HELPER_PATH}. "
            "Выполните `factory setup-executor`."
        )
    try:
        completed = subprocess.run(
            ["pkexec", "--disable-internal-agent", str(HELPER_PATH), *args],  # noqa: S607
            capture_output=True,
            input=input,
            check=False,
            timeout=300,
        )
    except subprocess.TimeoutExpired as exc:
        raise ExecutorUserError(f"root-helper {' '.join(args)} timed out") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or b"").decode("utf-8", "replace").strip()
        raise ExecutorUserError(
            f"root-helper {' '.join(args)} не удался: "
            f"{detail or 'код ' + str(completed.returncode)}"
        )


def executor_user_uid(user: str) -> int | None:
    try:
        import pwd  # отложенный импорт: модуля pwd нет на Windows
    except ImportError:
        return None
    try:
        return pwd.getpwnam(user).pw_uid
    except KeyError:
        return None


def _validate_unix_user(user: str) -> str:
    """Validate Unix username: lowercase, starts with letter/underscore, max 32 chars."""
    if not USER_NAME_RE.fullmatch(user) or user == "root":
        raise ExecutorUserError(f"invalid unix username: {user!r}")
    return user


def _helper_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise ExecutorUserError(f"не читается {path}: {exc}") from exc


def helper_installed() -> bool:
    try:
        info = HELPER_PATH.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return False
    return info.st_uid == 0 and not (info.st_mode & 0o022)


def polkit_allows_helper() -> bool:
    """Дешёвая проба: pkexec не должен открывать диалог."""
    if not helper_installed() or shutil.which("pkexec") is None:
        return False
    completed = _run(["pkexec", "--disable-internal-agent", str(HELPER_PATH), "ping"])
    return completed.returncode == 0


def _step_token(seq: int | str) -> str:
    """Токен шага для имени файла: только `[0-9a-f]`.

    Имя стадии (`s00_intake`) в имя файла не годится: helper принимает только
    `[0-9a-z-]`, иначе шаг не запустится.
    """
    if isinstance(seq, int) and not isinstance(seq, bool):
        return str(seq)
    return hashlib.sha256(str(seq).encode("utf-8")).hexdigest()[:12]


def _unit_stem(raw: str) -> str:
    """Sanitize a file stem to the helper's `^[a-z0-9][a-z0-9-]{0,80}$` shape.

    The helper validates env/pid names strictly; lowercase, non-`[a-z0-9-]`
    separators and an over-long run id used to drift from that pattern and
    fail only at exec time.  A hash suffix keeps truncated stems unique.
    """
    stem = _UNIT_SAFE_RE.sub("-", raw.lower()).strip("-") or "step"
    if len(stem) > _STEM_MAX:
        digest = hashlib.sha256(stem.encode("utf-8")).hexdigest()[:8]
        stem = f"{stem[: _STEM_MAX - 9]}-{digest}"
    return stem


def pid_file_path(run_id: str, seq: int | str) -> Path:
    return ENV_ROOT / f"{_unit_stem(f'{run_id}-{_step_token(seq)}')}.pid"


def env_file_path(run_id: str) -> Path:
    return ENV_ROOT / f"{_unit_stem(run_id)}.env"


def _setfacl(args: list[str]) -> None:
    completed = _run(["setfacl", "-P", *args])
    if completed.returncode != 0:
        raise ExecutorUserError(f"setfacl {' '.join(args)}: {(completed.stderr or '').strip()}")


def _setfacl_quiet(args: list[str]) -> None:
    """`setfacl` без паники: «нет такой записи» / «нет такого файла» /
    «Operation not permitted» — нормальные состояния при отзыве."""
    completed = _run(["setfacl", "-P", *args])
    if completed.returncode == 0:
        return
    detail = (completed.stderr or "").strip()
    acceptable = ("No such entry", "No such file", "Operation not supported", "Operation not permitted")
    if any(phrase in detail for phrase in acceptable):
        return
    # Line-by-line: some lines may be acceptable while others are real errors.
    remaining = [
        line for line in (completed.stderr or "").splitlines()
        if not any(phrase in line for phrase in acceptable)
    ]
    if remaining:
        raise ExecutorUserError(f"setfacl {' '.join(args)}: {'; '.join(remaining[:3])}")


def _grant_traverse(user: str, path: Path) -> None:
    """`--x` на каталоге, если мир его не видит: исполнитель проходит, но не читает."""
    if path.stat().st_mode & 0o001:
        return
    _setfacl(["-m", f"u:{user}:--x", str(path)])


def ensure_traverse(user: str, path: Path) -> None:
    """Открыть исполнителю проход по цепочке предков пути (не выше $HOME)."""
    home = Path.home().resolve()
    resolved = path.resolve()
    current = resolved if resolved.is_dir() else resolved.parent
    chain: list[Path] = []
    for ancestor in (current, *current.parents):
        chain.append(ancestor)
        if ancestor == home:
            break
    for directory in reversed(chain):
        _grant_traverse(user, directory)


def _setfacl_rwx(user: str, target: Path, *, recursive: bool) -> None:
    args = ["-R"] if recursive else []
    completed = _run(
        ["setfacl", "-P", *args, "-m", f"u:{user}:rwX", "-m", "m::rwX", str(target)]
    )
    if completed.returncode != 0:
        lines = [
            line
            for line in (completed.stderr or "").splitlines()
            if "Operation not permitted" not in line
        ]
        if lines:
            raise ExecutorUserError(
                f"не удалось выдать грант на {target}: {'; '.join(lines[:3])}"
            )


def _grant_writable_tree(user: str, target: Path, relative: str) -> None:
    """Give the executor rwX without touching verifier witness directories."""
    if target.is_symlink():
        raise ExecutorUserError(f"refusing a symlinked executor target: {target}")
    if relative not in _STICKY_ROOTS:
        _setfacl_rwx(user, target, recursive=True)
        _setfacl(["-d", "-m", f"u:{user}:rwX", "-d", "-m", "m::rwX", str(target)])
        return
    _setfacl_rwx(user, target, recursive=False)
    for child in sorted(target.iterdir()):
        if child.name == "verification" or child.is_symlink():
            continue
        if relative == "tasks" and child.is_dir():
            _setfacl_rwx(user, child, recursive=False)
            for grandchild in sorted(child.iterdir()):
                if grandchild.name == "verification" or grandchild.is_symlink():
                    continue
                _setfacl_rwx(user, grandchild, recursive=grandchild.is_dir())
        else:
            _setfacl_rwx(user, child, recursive=child.is_dir())


def grant_run_tree(user: str, run_dir: Path) -> None:
    """Грант исполнителю на рабочие каталоги прогона.

    Ключевое отличие от прежней схемы: **корень прогона исполнителю не
    отдаётся**. Права на каталог — это права на удаление и замену его
    содержимого, а в корне лежит control plane (`state.json`, журнал,
    `checkpoint.json`). Отзыв доступа по самим файлам тут не помогает:
    `unlink` и `rename` смотрят на права каталога, а не файла.

    Грант идёт по рабочим каталогам, и default-ACL ставится на них, а не на
    корень. Иначе атомарная запись движка (новый inode `state.json` или
    журнала) наследует права исполнителя, и отзыв перестаёт работать ровно
    тогда, когда он нужен.

    Тонкая граница `ro`-биндов внутри песочницы остаётся основной
    (см. docs/runtime.md §6).
    """
    ensure_traverse(user, run_dir)
    resolved_run = run_dir.resolve()
    for relative in _executor_write_dirs(run_dir):
        target = run_dir / relative
        # SEC-1A-06: reject intermediate symlinks in the path chain.
        try:
            reject_symlink_chain(run_dir, target)
        except RuntimeFailure as exc:
            raise ExecutorUserError(f"refusing a symlinked executor target: {target}") from exc
        if target.is_symlink():
            raise ExecutorUserError(f"refusing a symlinked executor target: {target}")
        if not target.is_dir():
            continue
        resolved_target = target.resolve()
        # SEC-1A-06: containment — target must be strictly inside run_dir.
        if resolved_target == resolved_run or resolved_run not in resolved_target.parents:
            raise ExecutorUserError(
                f"executor target {target} escapes run directory {run_dir}"
            )
        # SEC-1A-06: ensure traverse on intermediate directories for multi-level paths.
        ensure_traverse(user, target)
        _grant_writable_tree(user, target, relative)
        # The witness directories live inside `artifacts/` and `tasks/`.  A
        # default ACL on those roots would hand every new `verification/`
        # directory rwX to the executor the moment the host creates it, so
        # the default grant is limited to trees that never carry witnesses.
        # The sticky bit on the container and each task directory makes the
        # host-owned `verification` child un-renameable/un-unlinkable even
        # though the executor has rwX on its parent.
        for directory in _sticky_container_dirs(target, relative):
            _make_sticky(directory)
    _revoke_control_plane(user, run_dir)


# Roots whose children include verifier witnesses: no default ACL.
_STICKY_ROOTS = frozenset({"artifacts", "tasks"})


def _sticky_container_dirs(target: Path, relative: str) -> tuple[Path, ...]:
    """Directories whose host-owned children must resist executor rename/unlink.

    `artifacts/verification` is a child of `artifacts`; every
    `tasks/<task>/verification` is a child of its task directory, so both the
    container root and each task directory carry the sticky bit.  Brownfield
    code roots never hold witnesses.
    """
    if relative == "artifacts":
        return (target,)
    if relative == "tasks":
        return (target, *(child for child in target.iterdir() if child.is_dir() and not child.is_symlink()))
    return ()


def _make_sticky(directory: Path) -> None:
    mode = directory.stat().st_mode
    os.chmod(directory, stat.S_IMODE(mode) | stat.S_ISVTX)


def _executor_write_dirs(run_dir: Path) -> tuple[str, ...]:
    """Writable run subtrees for the executor, honoring per-run brownfield roots."""
    from ..config import load_run_artifacts

    dirs: list[str] = ["artifacts", "tasks", "runtime/agent"]
    artifacts = load_run_artifacts(run_dir).get("artifacts") or {}
    added_code = False
    for key in ("product_src", "product_tests"):
        spec = artifacts.get(key) or {}
        if spec.get("root"):
            continue
        raw = str(spec.get("path") or "").strip().rstrip("/")
        if not raw or "{" in raw:
            continue
        top = raw.split("/", 1)[0]
        candidate = "product" if top == "product" else raw
        if candidate not in dirs:
            dirs.append(candidate)
        added_code = True
    if not added_code and "product" not in dirs:
        dirs.append("product")
    return tuple(dirs)


def _revoke_control_plane(user: str, run_dir: Path) -> None:
    """Убрать доступ исполнителя к control plane и каталогам свидетелей верификатора.

    Те же файлы и каталоги, что `bwrap` монтирует read-only: `state.json`,
    журнал, `checkpoint.json`, `runtime/usage.jsonl`, `runtime/evidence`,
    `checks`, а также `artifacts/verification` и `tasks/*/verification`.
    Чтение остаётся (файлы 0644), запись — нет.
    """
    from .sandbox import CONTROL_PLANE_DIRS, CONTROL_PLANE_FILES, verification_candidates

    for name in CONTROL_PLANE_FILES:
        target = run_dir / name
        if target.exists():
            _setfacl_quiet(["-x", f"u:{user}", str(target)])
    for name in CONTROL_PLANE_DIRS:
        target = run_dir / name
        if target.is_dir():
            _setfacl_quiet(["-R", "-x", f"u:{user}", str(target)])
            _setfacl_quiet(["-R", "-k", str(target)])
    for witness_dir in verification_candidates(run_dir):
        if witness_dir.is_dir():
            _setfacl_quiet(["-R", "-x", f"u:{user}", str(witness_dir)])
            _setfacl_quiet(["-R", "-k", str(witness_dir)])
    # A default ACL on the containers would re-grant every verification/
    # directory the host creates later; make sure no stale default remains.
    for relative in _STICKY_ROOTS:
        target = run_dir / relative
        if target.is_dir():
            _setfacl_quiet(["-k", str(target)])


def revoke_run_tree(user: str, run_dir: Path) -> None:
    """Убрать все ACL исполнителя с дерева прогона после завершения шага.

    Обе команды (-R -x и -R -k) выполняются независимо: если первая
    падает с "Operation not permitted" на чужом файле, вторая всё равно
    снимет default-ACL. Ошибки собираются и поднимаются в конце.
    """
    if run_dir.is_symlink():
        raise ExecutorUserError(f"refusing a symlinked run directory: {run_dir}")
    errors: list[str] = []
    try:
        _setfacl_quiet(["-R", "-x", f"u:{user}", str(run_dir)])
    except ExecutorUserError as exc:
        errors.append(str(exc))
    try:
        _setfacl_quiet(["-R", "-k", str(run_dir)])
    except ExecutorUserError as exc:
        errors.append(str(exc))
    if errors:
        raise ExecutorUserError("; ".join(errors))


def _env_escape(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_@%+=:,./-]*", value):
        return value
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _render_env_file(env: dict[str, str]) -> str:
    return "".join(f"{key}={_env_escape(value)}\n" for key, value in sorted(env.items()))


def install_env_file(user: str, run_id: str, env: dict[str, str], workdir: Path) -> Path:
    """Установить env-файл прогона: root:<executor> 0640, только внутри `/run`.

    Права — 0640 группы исполнителя: посторонние не читают окружение, а сам
    процесс его получает от helper'а уже после сброса uid. Файл живёт в tmpfs
    `/run` и удаляется по завершении прогона (`executor_user_scope`).
    """
    del workdir
    _validate_unix_user(user)
    ensure_env_root(user)
    target = env_file_path(run_id)
    env_content = _render_env_file(env).encode("utf-8")
    privileged(["install-env", user, str(target)], input=env_content)
    return target


def remove_env_file(run_id: str) -> None:
    target = env_file_path(run_id)
    try:  # noqa: SIM105
        privileged(["remove-env", str(target)])
    except ExecutorUserError:
        pass  # tmpfs очистится при перезагрузке; не маскируем исходную ошибку прогона


def remove_pid_file(run_id: str, seq: int | str) -> None:
    """Убрать pid-файл шага (best-effort): он иначе остаётся в tmpfs навсегда."""
    with contextlib.suppress(ExecutorUserError):
        privileged(["remove-pid", str(pid_file_path(run_id, seq))])


def ensure_env_root(user: str) -> None:
    """`/run/factory-executor` — tmpfs, поэтому каталог пересоздаётся при необходимости."""
    _validate_unix_user(user)
    privileged(["ensure-env-root", user])


def ensure_ready(user: str) -> None:
    """Проверить инфраструктуру отдельного пользователя."""
    _validate_unix_user(user)
    if executor_user_uid(user) is None:
        raise ExecutorUserError(
            f"пользователь {user!r} не существует; создайте его: `factory setup-executor`"
        )
    if shutil.which("setfacl") is None:
        raise ExecutorUserError("setfacl не найден: нужен пакет acl для грантов исполнителю")
    if not helper_installed() or not polkit_allows_helper():
        raise ExecutorUserError(
            "root-helper не отвечает без пароля. Установите его: `factory setup-executor`"
        )
    ensure_env_root(user)


def executor_command(
    command: list[str],
    *,
    user: str,
    run_id: str,
    seq: int | str,
) -> list[str]:
    """Команда исполнителя: pkexec helper сбрасывает uid и делает exec."""
    _validate_unix_user(user)
    return [
        "pkexec",
        "--disable-internal-agent",
        str(HELPER_PATH),
        "run-as",
        user,
        "--env-file",
        str(env_file_path(run_id)),
        "--pid-file",
        str(pid_file_path(run_id, seq)),
        "--",
        *command,
    ]


def stop_unit(run_id: str, seq: int | str, user: str) -> None:
    """Остановить процесс шага после таймаута клиента.

    Ненулевой код helper'а — ошибка, а не молчаливый best-effort: процесс
    исполнителя может продолжать работу и писать в прогон, и вызывающий
    обязан узнать об этом.
    """
    _validate_unix_user(user)
    completed = _run(
        [
            "pkexec",
            "--disable-internal-agent",
            str(HELPER_PATH),
            "stop",
            user,
            str(pid_file_path(run_id, seq)),
        ]
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        tail = detail[-500:] if detail else f"код {completed.returncode}"
        raise RuntimeFailure(f"root-helper stop не удался: {tail}")


@contextlib.contextmanager
def executor_user_scope(
    user: str, run_id: str, run_dir: Path, env: dict[str, str]
) -> Iterator[None]:
    """Грант на дерево прогона + env-файл на время одного прогона."""
    ensure_ready(user)
    grant_run_tree(user, run_dir)
    install_env_file(user, run_id, env, run_dir)
    try:
        yield
    finally:
        remove_env_file(run_id)
        revoke_run_tree(user, run_dir)


def _home_dir_grants(user: str) -> list[str]:
    """Точечные гранты на `~/.hermes/{cache,logs,installs}` — единственные
    каталоги агента, которые CLI пишет (см. docs/runtime.md §6)."""
    home = Path.home()
    actions: list[str] = []
    hermes = home / ".hermes"
    for directory in (home, hermes):
        if not directory.exists():
            continue
        before = directory.stat().st_mode & 0o001
        _grant_traverse(user, directory)
        if not before:
            actions.append(f"traverse: {directory}")
    for name in _HOME_GRANTS:
        target = hermes / name
        if target.is_symlink():
            raise ExecutorUserError(f"refusing a symlinked home grant: {target}")
        if not target.is_dir():
            continue
        _setfacl(["-R", "-m", f"u:{user}:rwX", "-m", "m::rwX", str(target)])
        _setfacl(["-d", "-m", f"u:{user}:rwX", "-d", "-m", "m::rwX", str(target)])
        actions.append(f"rwX: {target}")
    return actions


def _manual_install(helper: Path) -> str:
    return (
        "root-helper не установлен. Это единственная команда, которой нужен sudo:\n"
        f"  sudo install -D -m 0755 -o root -g root {helper} {HELPER_PATH}\n"
        "(`-D` создаёт `/usr/local/libexec`, если его ещё нет.)\n"
        "После неё выполните `factory setup-executor` ещё раз: helper сам поставит "
        "polkit-правило и снимет старое правило `50-factory-transient-units.rules`.\n"
        "Пока helper не установлен, старое правило (если оно уже стоит) продолжает "
        "разрешать root без пароля — удалите его сейчас:\n"
        f"  sudo rm -f {LEGACY_POLKIT_RULE}\n"
    )


def setup_executor_user(user: str, operator: str) -> dict[str, Any]:
    """Идемпотентная настройка: helper, polkit на этот helper, пользователь, /run, гранты."""
    _validate_unix_user(user)
    try:
        validate_operator(operator)
    except HelperError as exc:
        raise ExecutorUserError(str(exc)) from exc
    actions: list[str] = []
    staging = Path(tempfile.mkdtemp(prefix="factory-setup-"))
    helper = staging / "factory-root-helper"
    rendered = render_helper_script()
    helper.write_text(rendered, encoding="utf-8")
    helper.chmod(0o755)
    if not helper_installed():
        # Каталог 0700: подменить helper между сборкой и `sudo install` нельзя.
        raise ExecutorUserError(_manual_install(helper))
    expected_hash = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    if _helper_sha256(HELPER_PATH) != expected_hash:
        # An old helper survives a package upgrade otherwise: setup was only
        # checking `is_file()`, leaving security fixes unapplied at root.
        # Keep the staging copy intact: the operator installs it from the
        # 0700 factory-setup-* directory below (no /tmp predictable path).
        raise ExecutorUserError(
            f"установленный root-helper устарел: {HELPER_PATH} не совпадает с версией пакета.\n"
            "Обновите helper из безопасного staging-каталога и повторите настройку:\n"
            f"  sudo install -D -m 0755 -o root -g root {shlex.quote(str(helper))} {HELPER_PATH}\n"
            "  factory setup-executor\n"
        )
    try:
        privileged(["install-policy", operator])
        actions.append(f"polkit-правило установлено: {POLKIT_RULE_PATH}")
        privileged(["retire-legacy-polkit"])
        actions.append(f"устаревшее polkit-правило снято, если было: {LEGACY_POLKIT_RULE}")
        privileged(["ensure-user", user])
        actions.append(f"пользователь {user} готов (uid {executor_user_uid(user)})")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    ensure_env_root(user)
    actions.append(f"каталог окружения: {ENV_ROOT} (root:{user} 0750)")
    actions.extend(_home_dir_grants(user))
    return {"user": user, "uid": executor_user_uid(user), "actions": actions}
