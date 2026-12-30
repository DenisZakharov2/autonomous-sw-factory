"""Фиксированный root-helper для границы исполнителя.

`pkexec` может запустить только эту программу и больше ничего. Она не
принимает shell-команду и не поднимает транзиентные systemd-юниты. Каждая
подкоманда либо создаёт непривилегированный аккаунт исполнителя, либо пишет
один env-файл в `/run/factory-executor`, либо сбрасывает uid и делает `exec`.
Работает helper только с аккаунтом, помеченным при создании gecos-маркером
`EXECUTOR_GECOS` и nologin-шеллом: чужие системные аккаунты не адоптируются.

Процесс, который вызывает `pkexec`, — оператор. После установки polkit-правила
это происходит без пароля, поэтому подкоманда, способная скопировать
произвольный файл в произвольный путь или выполнить что-то от root, была бы
той же дырой, что и прежнее правило на `systemd-run --system`. Пути и имена
проверяются здесь.

Модуль **самодостаточен**: он импортирует только стандартную библиотеку.
Установленная копия — это текст этого файла, а не импорт пакета `factory`:
иначе root исполнил бы код, который оператор может переписать
(`factory/runtime/isolation.py::render_helper_script`).
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import os
import platform
import re
import signal
import stat
import sys
import time
from pathlib import Path, PurePosixPath

ENV_ROOT = Path("/run/factory-executor")
ENV_ROOT_POSIX = PurePosixPath("/run/factory-executor")
POLKIT_RULE_PATH = Path("/etc/polkit-1/rules.d/49-factory-root-helper.rules")
LEGACY_POLKIT_RULE = Path("/etc/polkit-1/rules.d/50-factory-transient-units.rules")
HELPER_PATH = Path("/usr/local/libexec/factory-root-helper")
MAX_ENV_BYTES = 1024 * 1024
USER_NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
OPERATOR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]{0,63}$")
ENV_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}\.env$")
PID_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}\.pid$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_UNESCAPE_MAP = {"n": "\n", "r": "\r", '"': '"', "\\": "\\"}
_UNESCAPE_RE = re.compile(r'\\([nr"\\])')
IDENTITY_ENV = {"PATH", "USER", "LOGNAME", "SHELL"}
# Allowlist mirroring sandbox.ENV_ALLOWED (duplicated because this module is
# rendered standalone and imports only the standard library), plus the
# credential-proxy variables the host sets explicitly.
CHILD_ENV_ALLOWED = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "LANGUAGE",
        "TERM",
        "COLORTERM",
        "TZ",
        "TMPDIR",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_EXTRA_CA_CERTS",
        "HTTP_PROXY",
        "http_proxy",
        "NO_PROXY",
        "no_proxy",
        "OPENCODE_CONFIG",
    }
)
CHILD_ENV_PREFIXES = ("LC_",)
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# Маркер выделенного аккаунта исполнителя. Helper работает только с
# пользователем, которого сам создал через `ensure-user`: запись в passwd
# обязана нести этот gecos и nologin-шелл. Системные аккаунты (postgres,
# www-data) маркера не имеют, поэтому passwordless polkit не даёт боковой
# эскалации на них.
EXECUTOR_GECOS = "autonomous-sw-factory executor"
DEFAULT_EXECUTOR_USER = "factory-executor"
NOLOGIN_SHELLS = {"/usr/sbin/nologin", "/sbin/nologin", "/bin/false", "/usr/bin/false"}

# run-as запускает только системные бинарники: /usr и /opt принадлежат root
# и не пишутся оператором. Бинарник из домашнего каталога оператора
# (например ~/.local/bin/hermes) отклоняется и root-owned проверкой ниже.
COMMAND_PREFIXES = {("/", "usr"), ("/", "opt")}

# Интерпретаторы, которым можно запускать установленный helper. Ни один из
# них не лежит в каталоге пользователя: root не должен исполнять то, что
# оператор может переписать.
PYTHON_CANDIDATES = (
    "/usr/bin/python3",
    "/usr/bin/python3.13",
    "/usr/bin/python3.12",
    "/usr/bin/python3.11",
    "/usr/bin/python3.10",
)

POLKIT_RULE_TEMPLATE = """// autonomous-sw-factory: root без пароля на произвольные команды не выдаётся.
// Разрешён только фиксированный helper, который сам проверяет аргументы.
polkit.addRule(function(action, subject) {
    if (subject.user !== "%s") {
        return;
    }
    if (action.id !== "org.freedesktop.policykit.exec") {
        return;
    }
    var program = action.lookup("program") || "";
    if (program === "/usr/local/libexec/factory-root-helper") {
        return polkit.Result.YES;
    }
});
"""


class HelperError(Exception):
    """Helper отказал в команде. Код возврата — 1."""


def _validate_user(user: str) -> str:
    if not USER_NAME_RE.fullmatch(user) or user == "root":
        raise HelperError(f"refusing username {user!r}")
    return user


def validate_operator(operator: str) -> str:
    """Имя оператора подставляется в polkit-правило как строка JS.

    Набор символов строгий: кавычка или обратный слэш в имени сломали бы
    правило и дали бы оператору произвольный JavaScript от root.
    """
    if not OPERATOR_NAME_RE.fullmatch(operator):
        raise HelperError(f"refusing operator name {operator!r}")
    return operator


def _env_path(value: str, pattern: re.Pattern[str]) -> Path:
    """Путь внутри `/run/factory-executor`.

    Сравнение — POSIX: helper работает только на Linux, но проверка обязана
    вести себя одинаково на любой платформе, иначе тесты врали бы на Windows
    (`Path('/run/...').is_absolute()` там ложно, а `parent` — другой объект).
    """
    path = PurePosixPath(value)
    if not path.is_absolute() or path.parent != ENV_ROOT_POSIX:
        raise HelperError(f"refusing path outside {ENV_ROOT}: {value}")
    if not pattern.fullmatch(path.name) or ".." in path.name:
        raise HelperError(f"refusing env path name {path.name!r}")
    return Path(value)


def _root_owned(path: Path) -> bool:
    """Файл принадлежит root и не доступен на запись группе или остальным."""
    try:
        info = path.stat()
    except OSError:
        return False
    return info.st_uid == 0 and not info.st_mode & 0o022


def _root_owned_chain(path: Path) -> bool:
    """Каждый каталог на пути к файлу принадлежит root и не пишется посторонним."""
    current = path
    while True:
        if not _root_owned(current):
            return False
        if current.parent == current:
            return True
        current = current.parent


def system_python() -> str:
    """Путь к системному интерпретатору, принадлежащему root.

    `sys.executable` оператора использовать нельзя: root исполнил бы
    интерпретатор из каталога пользователя, и правка этого файла дала бы
    root без пароля.
    """
    for candidate in PYTHON_CANDIDATES:
        path = Path(candidate)
        if not path.exists():
            continue
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            continue
        if not _root_owned(resolved) or not _root_owned_chain(resolved.parent):
            continue
        return str(resolved)
    raise HelperError(
        "no root-owned system python found "
        f"(tried: {', '.join(PYTHON_CANDIDATES)}); "
        "the helper must not run under the operator's interpreter"
    )


def render_helper_script() -> str:
    """Текст устанавливаемой программы `/usr/local/libexec/factory-root-helper`.

    Это копия этого модуля с shebang на системном интерпретаторе: установленная
    программа не импортирует пакет `factory` и не зависит от окружения
    оператора.
    """
    source = Path(__file__).resolve()
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise HelperError(f"cannot read the helper source {source}: {exc}") from exc
    if re.search(r"^\s*(?:import|from)\s+factory\b", text, re.M):
        raise HelperError("the helper must not import the factory package")
    return f"#!{system_python()}\n{text}"


def prepare(argv: list[str]) -> tuple[str, list[str]]:  # noqa: C901
    """Проверить argv и вернуть `(команда, аргументы)`. Систему не трогает.

    Аргументы `run-as`: `(user, env_file, pid_file, command...)`.
    """
    if not argv:
        raise HelperError("missing helper command")
    command, rest = argv[0], argv[1:]
    if command == "ping":
        if rest:
            raise HelperError("ping takes no arguments")
        return command, []
    if command == "install-policy":
        if len(rest) != 1:
            raise HelperError("install-policy OPERATOR")
        return command, [validate_operator(rest[0])]
    if command == "retire-legacy-polkit":
        if rest:
            raise HelperError("retire-legacy-polkit takes no arguments")
        return command, []
    if command == "ensure-user":
        if len(rest) != 1:
            raise HelperError("ensure-user USER")
        return command, [_validate_user(rest[0])]
    if command == "ensure-env-root":
        if len(rest) != 1:
            raise HelperError("ensure-env-root USER")
        return command, [_validate_user(rest[0])]
    if command == "install-env":
        if len(rest) != 2:
            raise HelperError("install-env USER DEST")
        user, dest = rest
        _validate_user(user)
        _env_path(dest, ENV_NAME_RE)
        return command, [user, dest]
    if command == "remove-env":
        if len(rest) != 1:
            raise HelperError("remove-env DEST")
        _env_path(rest[0], ENV_NAME_RE)
        return command, rest
    if command == "remove-pid":
        if len(rest) != 1:
            raise HelperError("remove-pid PIDFILE")
        _env_path(rest[0], PID_NAME_RE)
        return command, rest
    if command == "stop":
        if len(rest) != 2:
            raise HelperError("stop USER PIDFILE")
        _validate_user(rest[0])
        _env_path(rest[1], PID_NAME_RE)
        return command, rest
    if command == "run-as":
        if "--" not in rest:
            raise HelperError("run-as USER --env-file PATH --pid-file PATH -- CMD")
        flags, cmd = rest[: rest.index("--")], rest[rest.index("--") + 1 :]
        if len(flags) != 5 or flags[1] != "--env-file" or flags[3] != "--pid-file":
            raise HelperError("run-as USER --env-file PATH --pid-file PATH -- CMD")
        if not cmd or not cmd[0]:
            raise HelperError("run-as is missing a command")
        user = _validate_user(flags[0])
        _env_path(flags[2], ENV_NAME_RE)
        _env_path(flags[4], PID_NAME_RE)
        return command, [user, flags[2], flags[4], *cmd]
    raise HelperError(f"unknown helper command {command!r}")


def _open_nofollow(path: Path, flags: int, mode: int = 0o644) -> int:
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    elif path.is_symlink():
        raise HelperError(f"refusing to follow a symlink: {path}")
    return os.open(path, flags, mode)


def _validate_executor_user(user: str) -> tuple[int, int]:
    """Проверить, что аккаунт — выделенный исполнитель фабрики.

    Имя по regex недостаточно: при passwordless polkit любой процесс
    оператора мог бы попросить helper выполнить команду от postgres или
    www-data. Аккаунт принимается только с маркером `EXECUTOR_GECOS`,
    nologin-шеллом и ненулевым uid.
    """
    import pwd

    try:
        record = pwd.getpwnam(user)
    except KeyError as exc:
        raise HelperError(f"user {user!r} does not exist") from exc
    if record.pw_uid == 0:
        raise HelperError(f"refusing to use uid 0 ({user})")
    if record.pw_shell not in NOLOGIN_SHELLS:
        raise HelperError(
            f"refusing user {user!r}: shell {record.pw_shell!r} is a login shell; "
            "the executor account must have a nologin shell"
        )
    if record.pw_gecos != EXECUTOR_GECOS:
        raise HelperError(
            f"refusing user {user!r}: account is not marked as a factory executor "
            f"(gecos {record.pw_gecos!r} != {EXECUTOR_GECOS!r})"
        )
    return record.pw_uid, record.pw_gid


def _user_ids(user: str) -> tuple[int, int]:
    return _validate_executor_user(user)


def _read_limited(fd: int, limit: int) -> bytes:
    """Read at most limit+1 bytes (one call may return a short read)."""
    chunks: list[bytes] = []
    total = 0
    while total <= limit:
        chunk = os.read(fd, min(65536, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _parse_env_file(path: Path) -> dict[str, str]:
    fd = _open_nofollow(path, os.O_RDONLY)
    try:
        raw = _read_limited(fd, MAX_ENV_BYTES)
    finally:
        os.close(fd)
    if len(raw) > MAX_ENV_BYTES:
        raise HelperError(f"env file is larger than {MAX_ENV_BYTES} bytes")
    env: dict[str, str] = {}
    for line in raw.decode("utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not ENV_KEY_RE.fullmatch(key):
            raise HelperError(f"refusing env line {key!r}")
        if len(value) >= 2 and value[0] == value[-1] == '"':
            # Single pass: chained .replace() turns an escaped literal `\n`
            # into a backslash plus a newline instead of keeping `\n`.
            value = _UNESCAPE_RE.sub(
                lambda match: _UNESCAPE_MAP[match.group(1)],
                value[1:-1],
            )
        env[key] = value
    return env


def _child_env(parsed: dict[str, str], user: str) -> dict[str, str]:
    """Окружение исполнителя.

    `PATH` — системный. `USER`/`LOGNAME`/`SHELL` — исполнителя: оператор не
    должен выдавать себя за исполнителя в логах и в проверках прав. `HOME`
    остаётся домашним каталогом оператора — там лежит `~/.hermes`, куда CLI
    агента пишет (гранты на этот каталог выдаёт `factory setup-executor`).
    """
    env = {"PATH": SAFE_PATH, "LANG": parsed.get("LANG", "C.UTF-8")}
    for key, value in parsed.items():
        if key in IDENTITY_ENV:
            continue
        if key not in CHILD_ENV_ALLOWED and not key.startswith(CHILD_ENV_PREFIXES):
            continue
        env[key] = value
    env["USER"] = user
    env["LOGNAME"] = user
    env["SHELL"] = "/usr/sbin/nologin"
    return env


def _ensure_user(user: str) -> None:
    import pwd

    if os.environ.get("PKEXEC_UID", "").strip() and user != DEFAULT_EXECUTOR_USER:
        raise HelperError(
            f"refusing to create non-default executor account {user!r} via passwordless "
            f"pkexec; run `sudo {HELPER_PATH} ensure-user {user}`"
        )
    try:
        pwd.getpwnam(user)
    except KeyError:
        pass
    else:
        # Существующий аккаунт принимается только с маркером исполнителя:
        # адопция чужого системного аккаунта (postgres, www-data) дала бы
        # фабрике его uid и все его права.
        try:
            _validate_executor_user(user)
        except HelperError as exc:
            raise HelperError(
                f"refusing to adopt existing user {user!r}: {exc}. "
                "Delete the account or choose another executor user name."
            ) from exc
        return
    import subprocess

    completed = subprocess.run(
        [
            "/usr/sbin/useradd",
            "--system",
            "--no-create-home",
            "--shell",
            "/usr/sbin/nologin",
            "--comment",
            EXECUTOR_GECOS,
            user,
        ],
        check=False,
        timeout=60,
    )
    if completed.returncode != 0:
        raise HelperError(f"useradd {user} failed with status {completed.returncode}")
    _validate_executor_user(user)


def _grant_env_root_access(user: str) -> None:
    """ACL `u:<user>:r-x` на общий каталог: доступ не отбирается у других.

    Прежний chown на группу исполнителя делал каталог личным для последнего
    пользователя: второй исполнитель менял группу и закрывал доступ первому.
    """
    import shutil
    import subprocess

    binary = shutil.which("setfacl")
    if binary is None:
        raise HelperError(
            f"setfacl не найден: без него нельзя выдать {user} доступ к {ENV_ROOT}"
        )
    resolved = Path(binary).resolve()
    if not _root_owned(resolved) or not _root_owned_chain(resolved.parent):
        raise HelperError(f"refusing setfacl at {resolved}: not root-owned")
    completed = subprocess.run(
        [str(resolved), "-m", f"u:{user}:r-x", str(ENV_ROOT)],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise HelperError(f"setfacl u:{user}:r-x {ENV_ROOT} failed: {detail}")


def _ensure_env_root(user: str) -> None:
    _user_ids(user)
    if ENV_ROOT.is_symlink():
        raise HelperError(f"refusing a symlinked {ENV_ROOT}")
    ENV_ROOT.mkdir(parents=True, exist_ok=True)
    os.chown(ENV_ROOT, 0, 0)
    os.chmod(ENV_ROOT, 0o750)  # noqa: S103
    _grant_env_root_access(user)


def _install_env(user: str, dest: str) -> None:
    _uid, gid = _user_ids(user)
    target = _env_path(dest, ENV_NAME_RE)
    # The payload comes from stdin: a staging path left a window between the
    # ownership check and the read, and the content cannot be swapped after
    # the helper has started. Read one byte past the limit to detect overflow
    # without buffering an unbounded stream.
    if sys.stdin is None:
        raise HelperError("install-env needs the environment file on stdin")
    data = sys.stdin.buffer.read(MAX_ENV_BYTES + 1)
    if len(data) > MAX_ENV_BYTES:
        raise HelperError(f"env file is larger than {MAX_ENV_BYTES} bytes")
    _ensure_env_root(user)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = _open_nofollow(target, flags, 0o640)
    try:
        os.fchown(fd, 0, gid)
        os.fchmod(fd, 0o640)
        _write_all(fd, data)
    finally:
        os.close(fd)


def _remove_env(dest: str) -> None:
    target = _env_path(dest, ENV_NAME_RE)
    if target.is_symlink():
        target.unlink()
        return
    if target.exists():
        target.unlink()


def _remove_pid(pid_file: str) -> None:
    target = _env_path(pid_file, PID_NAME_RE)
    if target.is_symlink():
        target.unlink()
        return
    if target.exists():
        target.unlink()


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise HelperError("short write while writing helper file")
        view = view[written:]


def _install_policy(operator: str) -> None:
    """Поставить polkit-правило: без пароля запускается только этот helper."""
    payload = (POLKIT_RULE_TEMPLATE % operator).encode("utf-8")
    if os.environ.get("PKEXEC_UID") and os.path.lexists(POLKIT_RULE_PATH):
        # `factory setup-executor` and the documented sudo bootstrap both run
        # install-policy.  Re-running over the very same safe rule is a no-op;
        # any other pre-existing file must never be replaced through
        # passwordless pkexec.
        if POLKIT_RULE_PATH.is_symlink():
            raise HelperError(
                "refusing to overwrite an existing polkit policy via passwordless "
                "pkexec; run install-policy with sudo instead"
            )
        fd = _open_nofollow(POLKIT_RULE_PATH, os.O_RDONLY)
        try:
            existing = _read_limited(fd, len(payload))
        finally:
            os.close(fd)
        if existing == payload:
            return
        raise HelperError(
            "refusing to overwrite an existing polkit policy via passwordless pkexec; "
            "run install-policy with sudo instead"
        )
    directory = POLKIT_RULE_PATH.parent
    if directory.is_symlink():
        raise HelperError(f"refusing a symlinked {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    staging = POLKIT_RULE_PATH.with_name(f".{POLKIT_RULE_PATH.name}.tmp")
    fd = _open_nofollow(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        _write_all(fd, payload)
        os.fchown(fd, 0, 0)
        os.fchmod(fd, 0o644)
    finally:
        os.close(fd)
    os.replace(staging, POLKIT_RULE_PATH)


def _retire_legacy() -> None:
    path = LEGACY_POLKIT_RULE
    if path.is_symlink():
        path.unlink()
        return
    if not path.exists():
        return
    fd = _open_nofollow(path, os.O_RDONLY)
    try:
        raw = _read_limited(fd, 65536)
    finally:
        os.close(fd)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HelperError(f"refusing to remove an unreadable polkit rule: {path}: {exc}") from exc
    if "org.freedesktop.systemd1.manage-units" not in text and 'indexOf("run-")' not in text:
        raise HelperError("refusing to remove a polkit rule that is not the factory transient-unit rule")
    path.unlink()


# Linux syscall numbers for pidfd operations (x86_64 and aarch64 agree):
# pidfd_open: 434, pidfd_send_signal: 424. (436 is close_range — the previous
# constant made every stop fail with EINVAL.) The stdlib wrappers are used when
# present; the raw syscall is the fallback for older Python builds.
_PIDFD_OPEN_NR = 434
_PIDFD_SEND_SIGNAL_NR = 424
_STOP_GRACE_SECONDS = 5.0
_STOP_POLL_SECONDS = 0.05


def _pidfd_open(pid: int, flags: int = 0) -> int:
    """Open a pidfd for the given PID. Raises OSError with errno set."""
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid, flags)
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    fd = libc.syscall(
        ctypes.c_long(_PIDFD_OPEN_NR), ctypes.c_long(pid), ctypes.c_long(flags)
    )
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return fd


def _pidfd_send_signal(pidfd: int, sig: int, info: int = 0, flags: int = 0) -> None:
    """Send a signal via pidfd. Raises OSError with errno set (ESRCH = dead)."""
    if not info and hasattr(signal, "pidfd_send_signal"):
        signal.pidfd_send_signal(pidfd, sig, None, flags)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    result = libc.syscall(
        ctypes.c_long(_PIDFD_SEND_SIGNAL_NR),
        ctypes.c_long(pidfd),
        ctypes.c_long(sig),
        ctypes.c_void_p(info or None),
        ctypes.c_long(flags),
    )
    if result < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _pid_from_pidfd(pidfd: int) -> int:
    """PID процесса, на который указывает pidfd, из /proc/self/fdinfo/<fd>."""
    try:
        text = Path(f"/proc/self/fdinfo/{pidfd}").read_text(encoding="utf-8")
    except OSError as exc:
        raise HelperError(f"cannot read fdinfo for pidfd {pidfd}: {exc}") from exc
    for line in text.splitlines():
        if line.startswith("Pid:"):
            try:
                return int(line.split(":", 1)[1].strip())
            except ValueError:
                break
    raise HelperError(f"Pid not found in fdinfo for pidfd {pidfd}")


def _uid_of_pid(pid: int) -> int:
    """Реальный uid процесса из /proc/<pid>/status (все четыре Uid)."""
    try:
        text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    except OSError as exc:
        raise HelperError(f"cannot read /proc/{pid}/status: {exc}") from exc
    for line in text.splitlines():
        if line.startswith("Uid:"):
            parts = line.split()
            if len(parts) >= 5:
                try:
                    values = [int(part) for part in parts[1:5]]
                except ValueError as exc:
                    raise HelperError(f"invalid Uid line in /proc/{pid}/status") from exc
                if len(set(values)) != 1:
                    raise HelperError(f"pid {pid} has inconsistent Uid fields: {values}")
                return values[0]
    raise HelperError(f"Uid not found in /proc/{pid}/status")


def _pidfd_dead(pidfd: int, pid: int) -> bool:
    """Процесс завершён: ESRCH на сигнал 0 или зомби, ждущий reap родителя."""
    try:
        _pidfd_send_signal(pidfd, 0)
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return True
        raise HelperError(f"pidfd_send_signal failed: {exc}") from exc
    try:
        text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    except OSError:
        return True
    for line in text.splitlines():
        if line.startswith("State:"):
            return line.split(":", 1)[1].strip().startswith("Z")
    return False


def _signal_pidfd(pidfd: int, sig: int) -> bool:
    """Доставить сигнал; False — процесс уже завершён (ESRCH)."""
    try:
        _pidfd_send_signal(pidfd, sig)
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        raise HelperError(f"pidfd_send_signal failed: {exc}") from exc
    return True


def _own_process_group(pidfd: int, pid: int) -> int | None:
    """PGID, когда процесс за pidfd — лидер собственной группы (`setsid`)."""
    if _pid_from_pidfd(pidfd) != pid:
        return None
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return None
    return pgid if pgid == pid else None


def _signal_group(pgid: int, sig: int) -> bool:
    """Доставить сигнал всей группе; False — группы уже нет (ESRCH)."""
    try:
        os.killpg(pgid, sig)
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        raise HelperError(f"killpg({pgid}, {sig}) failed: {exc}") from exc
    return True


def _wait_pidfd_dead(pidfd: int, pid: int) -> bool:
    deadline = time.monotonic() + _STOP_GRACE_SECONDS
    while time.monotonic() < deadline:
        if _pidfd_dead(pidfd, pid):
            return True
        time.sleep(_STOP_POLL_SECONDS)
    return _pidfd_dead(pidfd, pid)


def _read_pid_file(path: Path) -> int:
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except ValueError as exc:
        raise HelperError(f"pid file is not an integer: {path}") from exc
    if pid <= 1:
        raise HelperError(f"refusing to signal pid {pid}")
    return pid


@contextlib.contextmanager
def _effective_ids(uid: int, gid: int):
    """Опустить effective uid/gid на время killpg, затем вернуть root.

    Пока euid равен uid исполнителя, ядро откажет в сигнале чужой группе,
    даже если PGID успел переиспользоваться другим пользователем.

    Использует setresuid/setresgid (не seteuid/setegid), чтобы реальный UID
    тоже перешёл на uid. В Linux kill_ok_by_cred() проверяет cred->uid
    (real UID), а не только cred->euid: при ruid=0 остаётся возможность
    сигналить root-процессы, чей pgid переиспользовался.
    """
    old_ruid, old_euid, old_suid = os.getresuid()
    old_rgid, old_egid, old_sgid = os.getresgid()
    change_egid = old_egid != gid
    change_euid = old_euid != uid
    if change_egid:
        os.setresgid(gid, gid, old_sgid)
    if change_euid:
        os.setresuid(uid, uid, old_suid)
    try:
        yield
    finally:
        if change_euid:
            os.setresuid(old_ruid, old_euid, old_suid)
        if change_egid:
            os.setresgid(old_rgid, old_egid, old_sgid)


def _terminate(pidfd: int, pid: int, uid: int, gid: int, user: str) -> bool:  # noqa: C901
    """SIGTERM, грейс, SIGKILL. True — процесс завершён (или уже был)."""
    if _pidfd_dead(pidfd, pid):
        return True
    target_pid = _pid_from_pidfd(pidfd)
    try:
        target_uid = _uid_of_pid(target_pid)
    except HelperError:
        # Процесс мог завершиться между пробой и чтением /proc.
        if _pidfd_dead(pidfd, target_pid):
            return True
        raise
    if target_uid != uid:
        raise HelperError(f"pid {target_pid} is not owned by {user}")
    pgid = _own_process_group(pidfd, target_pid)
    if pgid is not None and _pid_from_pidfd(pidfd) != target_pid:
        pgid = None
    if pgid is not None:
        with _effective_ids(uid, gid):
            if not _signal_group(pgid, signal.SIGTERM):
                return True
        if _wait_pidfd_dead(pidfd, target_pid):
            with _effective_ids(uid, gid):
                _signal_group(pgid, signal.SIGKILL)  # добить оставшихся в группе
            return True
        with _effective_ids(uid, gid):
            if not _signal_group(pgid, signal.SIGKILL):
                return True
        return _wait_pidfd_dead(pidfd, target_pid)
    if not _signal_pidfd(pidfd, signal.SIGTERM):
        return True
    if _wait_pidfd_dead(pidfd, target_pid):
        return True
    if not _signal_pidfd(pidfd, signal.SIGKILL):
        return True
    return _wait_pidfd_dead(pidfd, target_pid)


def _stop(user: str, pid_file: str) -> None:
    uid, gid = _user_ids(user)
    path = _env_path(pid_file, PID_NAME_RE)
    if not path.is_file() or path.is_symlink():
        return
    pid = _read_pid_file(path)

    # pidfd фиксирует конкретный процесс: pid не может быть переиспользован
    # между проверкой владельца и сигналом.
    try:
        pidfd = _pidfd_open(pid)
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            path.unlink(missing_ok=True)
            return
        if exc.errno == errno.ENOSYS:
            raise HelperError("pidfd_open not available: kernel too old (< 5.1)") from exc
        raise HelperError(f"pidfd_open({pid}) failed: {exc}") from exc
    try:
        if _terminate(pidfd, pid, uid, gid, user):
            path.unlink(missing_ok=True)
            return
        raise HelperError(f"pid {pid} did not die after SIGKILL")
    finally:
        os.close(pidfd)


def _validate_command(command: list[str]) -> Path:
    """Команда run-as: абсолютный root-owned бинарник под /usr или /opt."""
    raw_path = Path(command[0])
    if not raw_path.is_absolute():
        raise HelperError(f"command must be an absolute path: {command[0]}")
    if ".." in raw_path.parts:
        raise HelperError(f"command path must not contain '..': {command[0]}")
    try:
        cmd_path = raw_path.resolve(strict=True)
    except OSError as exc:
        raise HelperError(f"command does not exist: {command[0]}") from exc
    cmd_stat = cmd_path.stat()
    if not stat.S_ISREG(cmd_stat.st_mode):
        raise HelperError(f"command {command[0]} is not a regular file")
    if not cmd_stat.st_mode & 0o111:
        raise HelperError(f"command {command[0]} is not executable")
    if not _root_owned(cmd_path) or not _root_owned_chain(cmd_path.parent):
        raise HelperError(f"command {command[0]} is not root-owned or parent is writable by others")
    if cmd_path.parts[:2] not in COMMAND_PREFIXES:
        raise HelperError(f"command {command[0]} must live under /usr/ or /opt/")
    return cmd_path


_PR_SET_NO_NEW_PRIVS = 38
_PR_CAPBSET_DROP = 24
_CAPSET_NR_BY_ARCH = {
    "x86_64": 126,
    "amd64": 126,
    "aarch64": 91,
    "arm64": 91,
}
_LINUX_CAPABILITY_VERSION_3 = 0x20080522


def _drop_privileges() -> None:
    """NO_NEW_PRIVS и пустой bounding set. Вызывать до смены uid.

    capset сюда не входит намеренно: обнулённый effective set лишает root
    CAP_SETUID/CAP_SETGID, и последующий setuid падает с EPERM (проверено
    исполнением). Capset выполняется после смены uid в
    `_clear_capabilities`. Прежний код ставил NO_NEW_PRIVS только при
    `hasattr(os, "prctl")` (у CPython такого атрибута нет — блок был мёртв),
    а `capsh --drop=all` в дочернем процессе родителя не трогал.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(
        ctypes.c_long(_PR_SET_NO_NEW_PRIVS),
        ctypes.c_long(1),
        ctypes.c_long(0),
        ctypes.c_long(0),
        ctypes.c_long(0),
    ) != 0:
        err = ctypes.get_errno()
        raise HelperError(f"prctl(PR_SET_NO_NEW_PRIVS) failed: {os.strerror(err)}")
    for cap in range(64):
        if libc.prctl(
            ctypes.c_long(_PR_CAPBSET_DROP),
            ctypes.c_long(cap),
            ctypes.c_long(0),
            ctypes.c_long(0),
            ctypes.c_long(0),
        ) != 0:
            err = ctypes.get_errno()
            if err != errno.EINVAL:  # EINVAL — capability выше CAP_LAST_CAP ядра
                raise HelperError(f"prctl(PR_CAPBSET_DROP, {cap}) failed: {os.strerror(err)}")


class _CapHeader(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int32)]


class _CapData(ctypes.Structure):
    _fields_ = [
        ("effective", ctypes.c_uint32),
        ("permitted", ctypes.c_uint32),
        ("inheritable", ctypes.c_uint32),
    ]


def _clear_capabilities() -> None:
    """Обнулить effective/permitted/inheritable через capset. После смены uid."""
    arch = platform.machine().lower()
    capset_nr = _CAPSET_NR_BY_ARCH.get(arch)
    if capset_nr is None:
        raise HelperError(f"unsupported architecture for capset: {arch}")
    libc = ctypes.CDLL(None, use_errno=True)
    header = _CapHeader(_LINUX_CAPABILITY_VERSION_3, 0)
    data = (_CapData * 2)()
    if libc.syscall(ctypes.c_long(capset_nr), ctypes.byref(header), ctypes.byref(data)) != 0:
        err = ctypes.get_errno()
        raise HelperError(f"capset failed: {os.strerror(err)}")


def _close_inherited_fds() -> None:
    """Close every descriptor except stdin/stdout/stderr before exec."""
    try:
        names = os.listdir("/proc/self/fd")
    except OSError:
        try:
            limit = int(os.sysconf("SC_OPEN_MAX"))
        except (OSError, ValueError):
            limit = 1024
        fds: list[int] | range = range(3, min(limit, 65536))
    else:
        fds = [int(name) for name in names if name.isdigit() and int(name) >= 3]
    for fd in fds:
        with contextlib.suppress(OSError):
            os.close(fd)


def _run_as(user: str, env_file: str, pid_file: str, command: list[str]) -> None:
    uid, gid = _user_ids(user)
    env_path = _env_path(env_file, ENV_NAME_RE)
    pid_path = _env_path(pid_file, PID_NAME_RE)
    parsed = _parse_env_file(env_path)
    resolved_cmd = _validate_command(command)

    # SEC-1A-09: reject unsupported architecture BEFORE creating pid_path
    # and BEFORE setuid, so no .pid file is left behind on this error.
    arch = platform.machine().lower()
    if arch not in _CAPSET_NR_BY_ARCH:
        raise HelperError(f"unsupported architecture for capset: {arch}")

    pid_written = False
    privileges_dropped = False
    try:
        fd = _open_nofollow(pid_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.fchown(fd, 0, gid)
            os.fchmod(fd, 0o644)
            _write_all(fd, str(os.getpid()).encode("ascii"))
            pid_written = True
        finally:
            os.close(fd)

        # EPERM — уже лидер группы процессов: сессия и так отдельная.
        with contextlib.suppress(OSError):
            os.setsid()
        _drop_privileges()
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
        privileges_dropped = True
        if (
            os.getuid() != uid
            or os.geteuid() != uid
            or os.getgid() != gid
            or os.getegid() != gid
        ):
            raise HelperError("privilege drop failed")
        _clear_capabilities()
        _close_inherited_fds()
        try:
            os.execvpe(  # noqa: S606
                str(resolved_cmd), [str(resolved_cmd), *command[1:]], _child_env(parsed, user)
            )
        except OSError as exc:
            # After setuid we are uid and cannot unlink a root-owned file in
            # /run/factory-executor (0750 root:root).  The ineffective unlink
            # after setuid is removed; isolation.remove_pid_file() handles
            # post-setuid cleanup from the root side.
            print(f"factory-root-helper: cannot exec {command[0]}: {exc}", file=sys.stderr)
            os._exit(127)
    except BaseException:
        # Clean up pid_path only while still root (before setuid).  After
        # setuid we are uid and the unlink would fail with EACCES; the
        # caller (isolation.remove_pid_file) is responsible for post-setuid
        # cleanup.
        if pid_written and not privileges_dropped:
            with contextlib.suppress(OSError):
                pid_path.unlink(missing_ok=True)
        raise


def execute(command: str, args: list[str]) -> None:
    if command == "ping":
        return
    if command == "install-policy":
        _install_policy(args[0])
        return
    if command == "retire-legacy-polkit":
        _retire_legacy()
        return
    if command == "ensure-user":
        _ensure_user(args[0])
        return
    if command == "ensure-env-root":
        _ensure_env_root(args[0])
        return
    if command == "install-env":
        _install_env(args[0], args[1])
        return
    if command == "remove-env":
        _remove_env(args[0])
        return
    if command == "remove-pid":
        _remove_pid(args[0])
        return
    if command == "stop":
        _stop(args[0], args[1])
        return
    if command == "run-as":
        _run_as(args[0], args[1], args[2], args[3:])
        return
    raise HelperError(f"unknown helper command {command!r}")


def main(argv: list[str] | None = None) -> int:
    try:
        command, args = prepare(list(sys.argv[1:] if argv is None else argv))
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            raise HelperError("factory-root-helper must run as root (pkexec)")
        execute(command, args)
    except HelperError as exc:
        print(f"factory-root-helper: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        # Ошибка файловой системы или разбор env-файла: сообщаем коротко,
        # без трассировки от root.
        print(f"factory-root-helper: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
