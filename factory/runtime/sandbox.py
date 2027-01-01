"""Run one command inside a bubblewrap sandbox with a read-only root.

The original plan used `systemd-run --user` with `ProtectHome=read-only` and
`ProtectSystem=strict`.  Those properties are not available to user scopes:
`systemd-run --user --scope -p ProtectHome=read-only` answers
"Unknown assignment".  System scopes would run the agent as root, which is a
worse trade.  `bwrap` gives the same guarantees at user level, so it is the
default backend.

The trust boundary is the point of this module.  The whole filesystem is
mounted read-only, then the run root is mounted read-only *on top of itself*
so the boundary does not depend on how `/` was mounted next time.  A declared
artifact is replaced by its private copy under `runtime/agent/out`, and the
executor writes the familiar path while the bytes stay in staging.  A path the
work order did not declare is `EROFS`, and replacing a control-plane file with
a rename is `EBUSY` because that file is a mount point.

Read-only is not private when the executor runs as the operator.  Secret home
directories are therefore replaced by an empty tmpfs, credential files by
`/dev/null`, and `~/.hermes` keeps only the adapter's runtime directories and
the CLI code on top of that mask.

`runtime/agent` itself stays writable: the CLI writes its usage counter and the
transcript there.  The staging copies live under it, so they are visible to the
host after the process exits and go through `factory.runtime.staging` before a
byte reaches the product.

Network stays available: a model call needs it, and this sandbox is about the
control plane, not exfiltration.
"""
from __future__ import annotations

import functools
import os
import shutil
import subprocess
import warnings
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .base import RuntimeFailure
from .staging import reject_symlink_chain

BACKEND = "bwrap"


def select_backend(network: bool = True) -> str:
    """Выбрать бэкенд песочницы.

    Возвращает ``"bwrap"``, только если песочница реально работает в нужном
    сетевом режиме (capability probe), иначе ``"none"`` с ``RuntimeWarning`` —
    без песочницы граница исполнителя держится только на tripwire
    ``guard.py``, а не на изоляции файловой системы.  Установленный, но
    неработающий ``bwrap`` (например, ``--unshare-net`` падает в VM с
    ограниченными user namespace) — не песочница, и предупреждение называет
    причину из пробы.
    """
    usable, detail = sandbox_capability(network=network)
    if usable:
        return BACKEND
    if sandbox_available(BACKEND):
        warnings.warn(
            "bubblewrap (bwrap) установлен, но песочница не работает: "
            f"{detail}. Песочница — основная граница исполнителя, и без неё "
            "агент выполняется с правами оператора.",
            RuntimeWarning,
            stacklevel=2,
        )
    else:
        warnings.warn(
            "bubblewrap (bwrap) не установлен: песочница — основная граница "
            "исполнителя, и без неё агент выполняется с правами оператора. "
            "Установите пакет bubblewrap.",
            RuntimeWarning,
            stacklevel=2,
        )
    return "none"

# Paths inside a run that must never be mounted writable.  `runtime/agent` is
# the one exception under `runtime/`: the Hermes adapter writes its usage file
# there, and its bind is applied after the read-only one, so it wins.
FORBIDDEN_WRITABLE = ("runtime/evidence", "checks")
FORBIDDEN_FILES = ("state.json", "blackbox.jsonl", "blackbox.lock", "idea.md", "runtime/usage.jsonl", "constraints.md")
# Re-mounted read-only on top of the writable run root.  `checks/` is here
# because the eval harness copies its product checks into the run: an executor
# that could rewrite them would be grading its own product.
CONTROL_PLANE_FILES = (
    "state.json",
    "blackbox.jsonl",
    "blackbox.lock",
    "idea.md",
    "AUDIT_TRAIL.md",
    "checkpoint.json",
    "runtime/usage.jsonl",
    "constraints.md",
)
CONTROL_PLANE_DIRS = ("runtime/evidence", "checks")
# The directories that hold the verifier's reports.  A producer may write next
# to them, never into them: the report is the witness, and a witness the
# producer wrote is not a witness.
VERIFICATION_DIRS = ("artifacts/verification",)
# What the executor may keep from the operator's environment: an allowlist,
# not a denylist.  A credential is a credential whatever the provider calls
# it — `DATABASE_URL`, `PRIVATE_KEY`, `PASSWORD` and `APIKEY` carry secrets
# without matching any denied suffix, so enumerating bad names always loses.
# Only variables a model client needs to start and to print text survive;
# everything else (`FACTORY_*`, provider keys, `PYTHONPATH`, socket paths,
# arbitrary operator variables) is dropped.  The sandboxed model call goes
# through the credential proxy, which adds its own variables explicitly.
ENV_ALLOWED = frozenset(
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
    }
)
ENV_ALLOWED_PREFIXES = ("LC_",)
# Windows needs a few operating-system variables just to start a child
# process: before Python 3.11 the interpreter aborts at startup without
# `SYSTEMROOT` (`_Py_HashRandomization_Init`), side-by-side assemblies
# require it too, and `USERPROFILE`/`TEMP` locate the user's home and temp
# directories.  They name OS facilities, not operator secrets, so they are
# allowed on Windows only.
ENV_ALLOWED_WINDOWS = frozenset(
    {
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
    }
)
# The operator's secret home paths.  In the default mode the whole
# filesystem is mounted read-only, and read-only is not private: the
# executor runs as the operator and can read everything the operator can.
# Directories are replaced by an empty tmpfs; credential *files* by
# `/dev/null`, which also swallows a write.  `~/.hermes` is the adapter's own
# home, so the three runtime directories it writes are bound back over the
# mask (see `HERMES_HOME_PASSTHROUGH`); `config.yaml`, `auth.json` and `.env`
# stay invisible.
SECRET_HOME_DIRS = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
    ".config/gh",
    ".hermes",
    ".claude",
    ".cursor",
    ".codex",
    ".openai",
    ".anthropic",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    ".local/share/keyrings",
    ".config/keyrings",
    ".config/opencode",
    ".local/share/opencode",
    ".config/gcloud",
    ".azure",
    ".terraform.d",
    ".vault-token",
    ".password-store",
    ".factory",
    ".config/factory",
    ".local/state/factory",
    ".mozilla",
    ".config/google-chrome",
    ".config/chromium",
)
HERMES_HOME_DIR = ".hermes"
HERMES_HOME_PASSTHROUGH = ("cache", "logs", "installs")
# The Hermes CLI is installed into its own home by default: the checkout in
# `hermes-agent/` and the interpreters it manages in `tools/`.  Masking those
# with the rest of `~/.hermes` does not protect a secret — it makes
# `hermes` itself (and every Python the executor runs) unresolvable.  They are
# bound back read-only: code, not operator credentials.
HERMES_HOME_READ_ONLY = ("hermes-agent", "tools")
# Systemd user sockets are masked inside bwrap; hide the gateway unit so
# Hermes does not invoke `systemctl --user` and fail with
# `service_manager_unavailable`. Hermes tests unit existence with lstat(), so
# a /dev/null bind over the file still counts as installed: mask the whole
# unit directory with a tmpfs instead. Host files are never moved or modified.
HERMES_SYSTEMD_UNIT_MASKS = (".config/systemd/user/hermes-gateway.service",)

# The `factory/` package itself; binding its repository root would let an
# executor rewrite the code that judges it.
PACKAGE_DIR = Path(__file__).resolve().parents[1]

# Host system trees mounted read-only in the sandbox so compilers, interpreters
# and service data stay resolvable.  `/run` is not one of them: socket masks
# overlay it and a read-only bind there blocks those mounts.  `/nix`, `/var`
# and `/srv` belong here too — a short list made Nix toolchains and service
# paths unreachable.
SYSTEM_ROOTS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/opt", "/nix", "/var", "/srv")


def sandbox_available(backend: str = BACKEND) -> bool:
    """Is the bwrap binary installed?  Presence is not usability — see
    `sandbox_capability`."""
    if backend != "bwrap":
        return False
    return shutil.which("bwrap") is not None


def _probe_tail(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return " | ".join(lines[-3:])[:400]


@functools.lru_cache(maxsize=2)
def sandbox_capability(network: bool = True) -> tuple[bool, str]:
    """Can bwrap actually build the sandbox in this network mode?

    `(usable, detail)`.  A binary on PATH proves nothing: containers and VMs
    with restricted user namespaces install bwrap and then fail
    `--unshare-net` with `loopback: Failed RTM_NEWADDR`, and treating that
    exit code as the sandboxed command's own verdict accuses the wrong
    process.  The probe runs the smallest real sandbox — read-only root,
    tmpfs `/tmp`, the network mode in question — and reports the tail of
    bwrap's own stderr when it cannot.  Cached per network flag: namespaces
    do not heal mid-process.
    """
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return False, "bubblewrap is not installed"
    true = shutil.which("true") or "/bin/true"
    argv = [
        bwrap,
        "--die-with-parent",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",  # noqa: S108
    ]
    if not network:
        argv.append("--unshare-net")
    argv.extend([true])
    try:
        completed = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "bubblewrap probe did not finish within 10s"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"bubblewrap probe could not run: {exc}"
    if completed.returncode == 0:
        return True, ""
    stderr_text = (completed.stderr or b"").decode("utf-8", "replace")
    stdout_text = (completed.stdout or b"").decode("utf-8", "replace")
    detail = _probe_tail(stderr_text) or _probe_tail(stdout_text)
    return False, detail or f"bubblewrap exited {completed.returncode}"


def sandbox_usable(network: bool = True) -> bool:
    """The sandbox works in this network mode (capability probe, cached)."""
    return sandbox_capability(network=network)[0]


def sandbox_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for a sandboxed executor: allowlist only.

    The executor inherits no control variables and no credentials.  The
    agent needs none of them: it is a model client, and the model call goes
    through the credential proxy, not through a key copied into an untrusted
    process.  A denylist cannot enumerate the names secrets hide under
    (`DATABASE_URL`, `PRIVATE_KEY`, `APIKEY`, arbitrary operator variables),
    so only the variables in `ENV_ALLOWED` (plus the `LC_` locale prefix)
    survive — everything that belongs to the *operator* rather than to the
    model call is dropped.  `FACTORY_*` would also make an accidental
    `factory ...` call from inside the sandbox point at the factory root,
    and `PYTHONPATH` would shadow a module; both are simply not allowlisted.
    Callers that must add variables (the credential proxy, the host replay
    caches) set them explicitly after this filter.
    """
    env = os.environ if base is None else base
    allowed = ENV_ALLOWED | (ENV_ALLOWED_WINDOWS if os.name == "nt" else frozenset())
    result = {
        key: value
        for key, value in env.items()
        if key in allowed or key.startswith(ENV_ALLOWED_PREFIXES)
    }
    # The verifier runs `factory verify` inside the sandbox and project-root
    # artifacts (skills-lock.json) resolve against FACTORY_ROOT, so that one
    # path is passed through.  The other FACTORY_* control variables stay out.
    if env.get("FACTORY_ROOT"):
        result["FACTORY_ROOT"] = env["FACTORY_ROOT"]
    return result


def _mask_scope_roots(home: Path) -> tuple[Path, ...]:
    """Roots whose overridden paths the sandbox has to mask."""
    roots: list[Path] = [Path(os.path.realpath(home))]
    for item in SYSTEM_ROOTS:
        try:
            roots.append(Path(os.path.realpath(item)))
        except OSError:
            continue
    return tuple(roots)


def _in_mask_scope(path: Path, home: Path) -> bool:
    absolute = Path(os.path.abspath(path))
    resolved = Path(os.path.realpath(absolute))
    for root in _mask_scope_roots(home):
        if absolute.is_relative_to(root) or resolved.is_relative_to(root):
            return True
    return False


def _xdg_extra_masks(home: Path) -> list[Path]:  # noqa: C901
    """Custom XDG roots and factory control-plane overrides under masked roots.

    The config variables can point outside `$HOME` (for example into a
    mounted `/etc` or `/opt`), so a candidate is accepted when it lies under
    `$HOME` or any mounted system root.  `HERMES_CONFIG_PATH` also masks the
    sibling `.env` file: both carry provider credentials.
    """
    extras: list[Path] = []

    def add(candidate: Path) -> None:
        absolute = Path(os.path.abspath(candidate))
        if not _in_mask_scope(absolute, home):
            return
        if absolute not in extras:
            extras.append(absolute)

    def add_unscoped(candidate: Path) -> None:
        absolute = Path(os.path.abspath(candidate))
        if absolute not in extras:
            extras.append(absolute)

    for variable, default_rel in (
        ("XDG_CONFIG_HOME", ".config"),
        ("XDG_DATA_HOME", ".local/share"),
    ):
        raw = os.environ.get(variable, "").strip()
        if not raw:
            continue
        candidate = Path(raw).expanduser()
        try:
            if candidate.resolve() == (home / default_rel).resolve():
                continue
        except OSError:
            pass
        add_unscoped(candidate)
    for variable in (
        "FACTORY_CHECKPOINT_DIR",
        "FACTORY_OPERATOR_CONFIG",
        "FACTORY_POLICIES_FILE",
        "FACTORY_PLUGINS_DIR",
        "HERMES_HOME",
        "HERMES_CONFIG_PATH",
        "OPENCODE_CONFIG",
    ):
        raw = os.environ.get(variable, "").strip()
        if not raw:
            continue
        candidate = Path(raw).expanduser()
        add(candidate)
        if variable == "HERMES_CONFIG_PATH":
            add(candidate.parent / ".env")
    return extras



def _system_override_mask_args(_home: Path) -> list[str]:
    """bwrap options masking operator-overridden paths that fall under SYSTEM_ROOTS.

    If FACTORY_POLICIES_FILE, FACTORY_CHECKPOINT_DIR, etc. point into /etc, /opt,
    /var, /srv (SYSTEM_ROOTS) with world-readable permissions, the executor_user
    branch already mounts those roots read-only -- but an override inside them
    would still be visible through the ro-bind.  Mask each existing override path
    with --ro-bind /dev/null so the executor cannot read the real file.
    """
    args: list[str] = []
    seen: set[str] = set()
    for variable in (
        "FACTORY_CHECKPOINT_DIR",
        "FACTORY_OPERATOR_CONFIG",
        "FACTORY_POLICIES_FILE",
        "FACTORY_PLUGINS_DIR",
        "HERMES_HOME",
        "HERMES_CONFIG_PATH",
        "OPENCODE_CONFIG",
    ):
        raw = os.environ.get(variable, "").strip()
        if not raw:
            continue
        candidate = Path(raw).expanduser()
        absolute = Path(os.path.abspath(candidate))
        # Only mask paths under SYSTEM_ROOTS (others are already covered by
        # home_mask_args or are not control-plane secrets).
        under_system = any(
            absolute.is_relative_to(Path(root)) for root in SYSTEM_ROOTS
        )
        if not under_system:
            continue
        canonical = str(absolute)
        if canonical in seen:
            continue
        seen.add(canonical)
        if os.path.lexists(absolute):
            args.extend(["--ro-bind", "/dev/null", canonical])
    return args


def home_mask_args(  # noqa: C901
    home: Path | None = None, *, include_hermes: bool = False
) -> list[str]:
    """bwrap options that make the operator's secrets invisible inside.

    A directory is replaced by an empty tmpfs, a credential file by
    `/dev/null` (reads as empty, writes are discarded).  `~/.hermes` carries
    both the operator's keys (`config.yaml`, `auth.json`, `.env`) and the
    adapter's own runtime state: only the Hermes adapter asks for its three
    writable directories to be overlaid by their own tmpfs inside the masked
    `~/.hermes` (`include_hermes`); other adapters and host replay never add
    them.  bwrap creates these mount points inside the fresh tmpfs, so the
    operator's home is not mutated.  A symlink in one of those three is
    refused: it would carry its target through the mask.
    """
    home = Path.home() if home is None else home
    args: list[str] = []
    seen: set[str] = set()

    def append_mask(path: Path) -> None:
        raw = str(path)
        if raw in seen:
            return
        if path.is_symlink():
            # bwrap cannot mount over a symlink destination; masking the
            # resolved target removes the bytes the link points at.  A target
            # outside the mounted roots is invisible inside the namespace.
            target = Path(os.path.realpath(path))
            if target != path and _in_mask_scope(target, home):
                append_mask(target)
            return
        if path.is_dir():
            seen.add(raw)
            args.extend(["--tmpfs", raw])
        elif path.is_file():
            seen.add(raw)
            args.extend(["--ro-bind", "/dev/null", raw])

    for relative in SECRET_HOME_DIRS:
        append_mask(home / relative)
    for xdg_extra in _xdg_extra_masks(home):
        append_mask(xdg_extra)

    if include_hermes:
        hermes = home / HERMES_HOME_DIR
        if hermes.is_dir():
            for name in HERMES_HOME_PASSTHROUGH:
                shared = hermes / name
                if shared.is_symlink():
                    raise RuntimeFailure(
                        f"refusing to pass a symlinked Hermes adapter directory through: {shared}"
                    )
                # `~/.hermes/installs` holds the committed dependency
                # environment; bind it writable when it exists on the host so
                # Hermes does not fail with `no dependency environment is committed`.
                if name == "installs" and shared.is_dir():
                    args.extend(["--bind", str(shared), str(shared)])
                else:
                    # bwrap creates the mount point inside the already-masked
                    # `~/.hermes` tmpfs; touching the host home is unnecessary and
                    # fails on a read-only home.
                    args.extend(["--tmpfs", str(shared)])
        for unit_rel in HERMES_SYSTEMD_UNIT_MASKS:
            unit_path = home / unit_rel
            if unit_path.exists() or unit_path.is_symlink():
                append_mask(unit_path.parent)
    # Code, not credentials: the Hermes checkout and the interpreters it
    # manages stay resolvable even when the rest of `~/.hermes` is masked —
    # otherwise every Python that lives there fails execvp inside the sandbox.
    hermes = home / HERMES_HOME_DIR
    if hermes.is_dir():
        for name in HERMES_HOME_READ_ONLY:
            install = hermes / name
            if install.is_symlink():
                raise RuntimeFailure(
                    f"refusing to pass a symlinked Hermes read-only directory through: {install}"
                )
            if install.is_dir():
                args.extend(["--ro-bind", str(install), str(install)])
    return args


def _runtime_dir() -> Path:
    raw = os.environ.get("XDG_RUNTIME_DIR")
    if raw:
        return Path(raw)
    return Path(f"/run/user/{os.getuid()}")


def _mask_paths(paths: Iterable[Path]) -> list[str]:
    """Existing paths as canonical, deduplicated mount destinations.

    `/var/run` is a symlink to `/run`: masking both would create the second
    mount point through a symlink and fail once `/var` is bound read-only.
    """
    seen: set[str] = set()
    masked: list[str] = []
    for path in paths:
        if not os.path.lexists(path):
            continue
        canonical = os.path.realpath(path)
        if canonical in seen:
            continue
        seen.add(canonical)
        masked.append(canonical)
    return masked


def socket_mask_args() -> list[str]:
    """bwrap options that hide the operator's control sockets inside.

    Read-only is not private, and a socket is not a file: the Docker and
    Podman sockets are root on the host for anyone in the `docker` group,
    the session bus and the systemd private socket speak for the operator,
    and the gpg-agent directory signs as the operator.  Masking the home
    directories does not touch any of them.  Socket paths that exist are
    covered by `/dev/null` (connecting fails); agent directories by an
    empty tmpfs.  Only existing paths are masked — a bind destination that
    does not exist would fail the whole sandbox setup.
    """
    runtime = _runtime_dir()
    sockets = [
        Path("/run/docker.sock"),
        Path("/var/run/docker.sock"),
        Path("/run/podman/podman.sock"),
        Path("/var/run/podman/podman.sock"),
        Path("/run/dbus/system_bus_socket"),
        Path("/run/systemd/private"),
        Path("/run/systemd/journal/socket"),
        runtime / "docker.sock",
        runtime / "podman" / "podman.sock",
        runtime / "bus",
        runtime / "systemd" / "private",
        runtime / "ssh-agent.socket",
    ]
    args: list[str] = []
    for socket in _mask_paths(sockets):
        args.extend(["--ro-bind", "/dev/null", socket])
    for directory in (runtime / "gnupg", runtime / "keyring"):
        if directory.is_dir():
            args.extend(["--tmpfs", str(directory)])
    return args


def _forbidden(run: Path, path: Path) -> bool:
    resolved_run = run.resolve()
    resolved_path = path.resolve()
    if resolved_path == resolved_run or resolved_path in resolved_run.parents:
        return True
    package = PACKAGE_DIR.resolve()
    if resolved_path == package or resolved_path in package.parents or package in resolved_path.parents:
        return True
    for name in (*FORBIDDEN_FILES, *CONTROL_PLANE_FILES):
        target = (resolved_run / name).resolve()
        if resolved_path == target or target in resolved_path.parents:
            return True
    for relative in (*FORBIDDEN_WRITABLE, *CONTROL_PLANE_DIRS):
        protected = (resolved_run / relative).resolve()
        if resolved_path == protected or protected in resolved_path.parents or resolved_path in protected.parents:
            return True
    return False


def _secret_home_collision(home: Path, path: Path) -> str | None:
    """The masked secret path that a writable mount would expose, if any.

    Mounting a secret itself makes it writable again; mounting its ancestor
    (`$HOME`, `~/.config`) re-exposes it under the mask; mounting its
    descendant walks into it.  The Hermes adapter directories are the one
    exception: they are passed back through on purpose, so a path inside them
    is allowed.
    """
    hermes = (home / HERMES_HOME_DIR).resolve()
    allowed = tuple((hermes / name).resolve() for name in HERMES_HOME_PASSTHROUGH)
    secrets = [(home / relative).resolve() for relative in SECRET_HOME_DIRS]
    for extra in _xdg_extra_masks(home):
        try:
            secrets.append(extra.resolve())
        except OSError:
            continue
    for secret in secrets:
        inside = path == secret or secret in path.parents
        above = path in secret.parents
        if not (inside or above):
            continue
        if inside and any(path == item or item in path.parents for item in allowed):
            continue
        return str(secret)
    return None


def verification_candidates(run: Path) -> list[Path]:
    """Every report directory this run could carry, existing or not.

    The stage reports (`artifacts/verification`) and one per existing task
    directory (`tasks/<task>/verification`).  A candidate that does not
    exist yet still needs protection when a staged tree covers it: without
    a mount point there, the producer creates `verification/` inside its
    staging copy and writes the witness itself.
    """
    candidates: list[Path] = [(run / relative).resolve() for relative in VERIFICATION_DIRS]
    tasks = run / "tasks"
    if tasks.is_dir():
        for task in sorted(tasks.iterdir()):
            if task.is_dir():
                candidates.append((task / "verification").resolve())
    return candidates


def verification_dirs(run: Path) -> list[Path]:
    """The report directories of this run that already exist on the host.

    They are protected by mounting them read-only on top of the writable run
    root — but only for an executor that was not given a path inside them.
    The verifier is given exactly that path, and must be able to write.
    """
    return [candidate for candidate in verification_candidates(run) if candidate.is_dir()]


def sandbox_command(  # noqa: C901
    command: list[str],
    run_dir: Path,
    *,
    read_write: tuple[str, ...] = (),
    read_only: Iterable[str] = (),
    staged: Iterable[tuple[str, str]] = (),
    enabled: bool = True,
    backend: str = BACKEND,
    executor_user: str | None = None,
    run_id: str = "run",
    seq: int | str = 0,
    network: bool = True,
    credential_proxy: Any | None = None,
    include_hermes: bool = False,
    cwd: Path | None = None,
) -> list[str]:
    """Команда в песочнице; при `executor_user` — ещё и под чужим uid.

    В обычном режиме корень `/` монтируется read-only.  В режиме отдельного
    пользователя профиль сужен до явных привязок (системные каталоги ro,
    каталог прогона rw): `/home` внутри пространства не существует, поэтому
    мирочитаемые файлы домашней директории недоступны даже при traverse-гранте
    на пути к прогону (см. `runtime/isolation.py`).

    `network=False` additionally unshares the network namespace.  The executor
    sandbox keeps the network because a model call needs it; the host replay of
    the verifier's checks does not, and a test that tries to reach a provider
    fails there instead of leaking a key to it.

    `read_only` mounts extra files read-only at the same path (used for a
    parallel worker's prompt file, which lives in the control run's `runtime/`
    rather than inside its worktree).

    `credential_proxy` (PR-C2) is a started `factory.credential_proxy.CredentialProxy`.
    Its directory is bound read-only at `CREDENTIAL_PROXY_MOUNT`; for Hermes
    its generated config replaces `~/.hermes/config.yaml`, for OpenCode the
    config stays inside the bound directory.  The command is wrapped
    by the bridge.  The caller must pass `network=False`: the bridge is then the
    only address the executor can reach, and the provider key stays on the host.
    The separate-user mode is refused until the socket ACL and env-file wiring
    are designed; failing closed beats a live run that silently has no key.
    """
    if not enabled:
        if executor_user:
            from . import isolation

            return isolation.executor_command(
                list(command), user=executor_user, run_id=run_id, seq=seq
            )
        return list(command)
    if backend == BACKEND:
        backend = select_backend(network=network)
    if backend != "bwrap":
        if backend == "none":
            _usable, detail = sandbox_capability(network=network)
            raise RuntimeFailure(
                f"sandbox requested but the bubblewrap sandbox is unavailable: {detail}"
            )
        raise RuntimeFailure(
            f"unknown sandbox backend {backend!r}; only 'bwrap' is supported "
            "(systemd user scopes cannot apply ProtectHome/ProtectSystem)"
        )
    bwrap = shutil.which("bwrap")
    if bwrap is None:  # the probe just passed; a vanished binary is not a sandbox
        raise RuntimeFailure("sandbox requested but bubblewrap (bwrap) is not installed")
    if credential_proxy is not None:
        if executor_user:
            raise RuntimeFailure(
                "credential proxy is not wired for --executor-user yet: the Unix "
                "socket and env file need an executable-user ACL design. Run the "
                "live executor without --executor-user."
            )
        if network:
            raise RuntimeFailure(
                "credential proxy requires network=False: otherwise the executor "
                "can bypass the bridge and reach a provider directly"
            )
        if (
            getattr(credential_proxy, "directory", None) is None
            or getattr(credential_proxy, "config_path", None) is None
        ):
            raise RuntimeFailure("credential proxy has not been started")

    run = run_dir.resolve()
    work = (cwd.resolve() if cwd is not None else run)
    from ..config import project_root

    project = project_root().resolve()
    # A brownfield replay runs the report's command from the project root: the
    # repository is what its checks describe (`python3 scripts/validate_gamedata.py`,
    # the project's own tests), not `runs/<run_id>` two levels below it.  The
    # root is mounted read-only below, so it is a legal working directory.
    from_project_root = work == project and project.is_dir()
    if work != run and run not in work.parents and not from_project_root:
        raise RuntimeFailure(f"working directory escapes the run: {work}")
    home = Path.home()
    # argv[0] is the absolute bwrap path: under --executor-user this argv is
    # handed to the root-helper, which refuses relative command paths.
    args = [
        bwrap,
        "--die-with-parent",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--new-session",
        "--cap-drop",
        "ALL",
    ]
    if not network:
        args.append("--unshare-net")
    if executor_user:
        for system_dir in SYSTEM_ROOTS:
            if os.path.isdir(system_dir):
                args.extend(["--ro-bind", system_dir, system_dir])
        # SEC-1A-07: mask operator-overridden paths that fall under SYSTEM_ROOTS
        # (e.g. FACTORY_POLICIES_FILE=/opt/...) so executor_user cannot read them.
        args.extend(_system_override_mask_args(home))
    else:
        # Read-only root (`--ro-bind / /`) cannot accept overlay mounts such as
        # `--ro-bind /dev/null /var/run/docker.sock` in socket_mask_args:
        # bwrap fails to create the mount point on a read-only filesystem.
        # Mount each system directory read-only instead, leaving the rest of
        # the tree writable so socket masks and secret-path overrides apply.
        # `/run` is excluded: it is where bwrap creates the socket mount points
        # itself, and making it read-only blocks overlay-mounting `/dev/null`
        # over sockets inside it (docker.sock, dbus, etc.).
        for system_dir in SYSTEM_ROOTS:
            if os.path.isdir(system_dir):
                args.extend(["--ro-bind", system_dir, system_dir])
        # The operator's home holds the venv (pytest, factory CLI, etc.) that
        # the verifier replay needs inside the sandbox. Mount it read-only;
        # home_mask_args below still masks secret paths on top.
        if home.is_dir():
            args.extend(["--ro-bind", str(home), str(home)])
        # Read-only is not private: the executor runs as the operator.  The
        # operator's secret paths are masked, and the mask has to come before
        # `--ro-bind run run` below: with TMPDIR under `~/.hermes/cache`, the
        # run root itself lies inside a pass-through directory, and mounting
        # that directory writable later would unmask `state.json`.
        args.extend(home_mask_args(home, include_hermes=include_hermes))
        # The operator's control sockets (Docker/Podman, session bus,
        # systemd private, gpg-agent) are not under the home mask and a
        # read-only root does not make them private.
        args.extend(socket_mask_args())
    args.extend(
        [
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",  # noqa: S108
        ]
    )
    # The run root is a read-only mount.  The previous scheme made the whole
    # directory writable so an editor could rename a temporary file over its
    # target; that also opened every sibling path (`.git`, `backups/`,
    # `constraints.md`) to the executor.  A declared path is now replaced by a
    # staging copy instead, so a rename stays inside the directory it was
    # given and the run root keeps its mode.
    # The target repository must stay readable inside the sandbox even when it
    # lives outside $HOME behind a symlink: brownfield executors read the
    # existing sources and the verifier reads project-root artifacts
    # (skills-lock.json).  A repo under $HOME is already covered by the home
    # read-only bind; mount the resolved real path so a symlinked location
    # (FACTORY_ROOT -> /run/media/...) is visible where the link points.
    # (project root already resolved above)
    home_resolved = home.resolve()
    if (
        project.is_dir()
        and project != run
        and project != home_resolved
        and project not in home_resolved.parents
    ):
        args.extend(["--ro-bind", str(project), str(project)])
    args.extend(["--ro-bind", str(run), str(run)])
    for item in read_only:
        readonly = Path(item).expanduser()
        if not readonly.is_absolute():
            raise RuntimeFailure(f"read-only sandbox path must be absolute: {item}")
        if not readonly.exists():
            raise RuntimeFailure(f"read-only sandbox path does not exist: {readonly}")
        # A symlinked component above the path would bind its target, not the
        # path named by the caller; check the whole chain, not only the leaf.
        reject_symlink_chain(Path(readonly.anchor), readonly)
        args.extend(["--ro-bind", str(readonly), str(readonly)])
    if credential_proxy is not None:
        from ..credential_proxy import BRIDGE_MOUNT

        # The bridge script and the host proxy's Unix socket travel together;
        # the directory is read-only, so the executor cannot replace either.
        args.extend(
            ["--ro-bind", str(credential_proxy.directory), BRIDGE_MOUNT]
        )
        if getattr(credential_proxy, "config_kind", "hermes") == "hermes":
            hermes_dir = home / HERMES_HOME_DIR
            if not hermes_dir.is_dir():
                raise RuntimeFailure(
                    f"credential proxy needs the operator Hermes home at {hermes_dir}"
                )
            args.extend(
                [
                    "--ro-bind",
                    str(credential_proxy.config_path),
                    str(hermes_dir / "config.yaml"),
                ]
            )
        # For opencode the generated config travels inside the bound proxy
        # directory and is found through OPENCODE_CONFIG; nothing is bound
        # over the operator's home.

    staged_map: dict[Path, Path] = {}
    for destination, source in staged:
        dest_raw = Path(destination).expanduser()
        source_raw = Path(source).expanduser()
        if dest_raw.is_symlink() or not dest_raw.is_dir():
            raise RuntimeFailure(f"staged destination is not a real directory: {dest_raw}")
        if source_raw.is_symlink() or not source_raw.is_dir():
            raise RuntimeFailure(f"staged source is not a real directory: {source_raw}")
        dest = dest_raw.resolve()
        source_resolved = source_raw.resolve()
        if dest == run or run not in dest.parents:
            raise RuntimeFailure(f"staged destination escapes the run: {dest}")
        if _forbidden(run, dest):
            raise RuntimeFailure(f"refusing to stage the factory control plane: {dest}")
        if source_resolved == run or run not in source_resolved.parents:
            raise RuntimeFailure(f"staged source escapes the run: {source_resolved}")
        if _forbidden(run, source_resolved):
            raise RuntimeFailure(
                f"refusing to stage the factory control plane as a source: {source_resolved}"
            )
        previous = staged_map.get(dest)
        if previous is not None and previous != source_resolved:
            raise RuntimeFailure(f"two staging sources for one destination: {dest}")
        reject_symlink_chain(run, dest_raw)
        reject_symlink_chain(run, source_raw)
        staged_map[dest] = source_resolved

    staged_dirs: list[Path] = []
    for dest in sorted(staged_map, key=lambda item: len(item.parts)):
        # An outer staging bind already carries its nested directories; a
        # second bind over a child would only add a mount with no new bytes.
        if any(parent == dest or parent in dest.parents for parent in staged_dirs):
            continue
        staged_dirs.append(dest)
        args.extend(["--bind", str(staged_map[dest]), str(dest)])

    for name in CONTROL_PLANE_FILES:
        protected_file = run / name
        if protected_file.is_file():
            args.extend(["--ro-bind", str(protected_file), str(protected_file)])
    for name in CONTROL_PLANE_DIRS:
        protected_dir = run / name
        if protected_dir.is_dir():
            args.extend(["--ro-bind", str(protected_dir), str(protected_dir)])
    args.extend(["--chdir", str(work)])
    seen: set[str] = set()
    bound: list[Path] = []
    bound_dirs: list[Path] = []
    for item in read_write:
        path = Path(item).expanduser()
        # SEC-1A-05: check the symlink chain BEFORE resolve(), not just the leaf.
        raw = Path(os.path.abspath(path))
        try:
            if raw.is_relative_to(run):
                reject_symlink_chain(run, raw)
            elif raw.is_relative_to(home):
                reject_symlink_chain(home, raw)
            else:
                reject_symlink_chain(Path(raw.anchor), raw)
        except ValueError:
            # Python < 3.9 doesn't have is_relative_to; fall back to parents check.
            if run in raw.parents or raw == run:
                reject_symlink_chain(run, raw)
            elif home in raw.parents or raw == home:
                reject_symlink_chain(home, raw)
            else:
                reject_symlink_chain(Path(raw.anchor), raw)
        if path.is_symlink():
            raise RuntimeFailure(f"refusing to expose a symlink to the executor: {path}")
        if not path.exists():
            raise RuntimeFailure(f"sandbox read-write path does not exist: {path}")
        path = path.resolve()
        if _forbidden(run, path):
            raise RuntimeFailure(f"refusing to mount the factory control plane writable: {path}")
        exposed = _secret_home_collision(home, path)
        if exposed is not None:
            raise RuntimeFailure(
                f"refusing to mount {path} writable: it would expose the masked secret path {exposed}"
            )
        for staged_dest in staged_map:
            if (
                path == staged_dest
                or path in staged_dest.parents
                or staged_dest in path.parents
            ):
                raise RuntimeFailure(
                    f"refusing to mount {path} writable over the staged path {staged_dest}"
                )
        if str(path) in seen:
            continue
        if path.is_file() and any(parent in bound_dirs for parent in path.parents):
            # A file bound on itself becomes a mount point, and an atomic
            # writer that creates `<target>.tmp` and renames it over the target
            # gets EBUSY from rename(2).  The parent directory is already
            # writable, so the file needs no separate bind.
            continue
        seen.add(str(path))
        bound.append(path)
        args.extend(["--bind", str(path), str(path)])
        if path.is_dir():
            bound_dirs.append(path)
    # The staging copies live under `runtime/agent/out`; `runtime/agent`
    # itself is writable for the CLI's usage and transcript.  Leaving `out`
    # writable would let an executor edit a staged copy directly and bypass
    # the read-only verification mounts over the staged destinations.  The
    # binds above still resolve to the staging tree; the executor just
    # cannot reach that tree by its own path anymore.
    staging = run / "runtime" / "agent" / "out"
    if staging.exists() and (
        staging in bound or any(parent in bound_dirs for parent in staging.parents)
    ):
        if staging.is_symlink() or not staging.is_dir():
            raise RuntimeFailure(f"refusing a non-directory staging backend: {staging}")
        args.extend(["--tmpfs", str(staging)])
        # Project-root artifacts have no bind destination: the executor is
        # told to write them under `_root/` in staging.  Keep that one
        # directory writable while the rest of the staging tree is read-only.
        root_staging = staging / "_root"
        if root_staging.is_dir() and not root_staging.is_symlink():
            args.extend(["--bind", str(root_staging), str(root_staging)])
        args.extend(["--remount-ro", str(staging)])
    # The verifier's reports are mounted read-only on top of the writable run
    # root: later mounts win.  An executor that was given a path inside one
    # of them is the verifier itself and keeps its write access.  A report
    # directory that does not exist yet gets a read-only tmpfs mount point
    # when a staged or writable tree covers it — otherwise the producer
    # creates `verification/` inside its staging copy and writes the
    # witness itself.  With no writable ancestor the read-only run root
    # already refuses the creation, and no mount point is needed.
    protected_binds = [*bound, *staged_dirs]
    protected_candidates = verification_candidates(run)
    # A task directory created by this very step is not on disk yet, so the
    # host-side scan above cannot see its `verification/` child.  Any staged
    # or writable path under `tasks/<task>/` names that task: protect its
    # witness directory too.
    for path in (*staged_map, *bound):
        try:
            relative = path.relative_to(run)
        except ValueError:
            continue
        parts = relative.parts
        if len(parts) >= 2 and parts[0] == "tasks":
            candidate = (run / "tasks" / parts[1] / "verification").resolve()
            if candidate not in protected_candidates:
                protected_candidates.append(candidate)
    for protected in protected_candidates:
        if any(protected == path or protected in path.parents for path in protected_binds):
            continue
        if protected.is_dir():
            args.extend(["--ro-bind", str(protected), str(protected)])
        elif any(path in protected.parents for path in protected_binds):
            args.extend(["--tmpfs", str(protected), "--remount-ro", str(protected)])
    args.append("--")
    if credential_proxy is not None:
        args.extend(credential_proxy.wrapper(command))
    else:
        args.extend(command)
    if executor_user:
        from . import isolation

        return isolation.executor_command(args, user=executor_user, run_id=run_id, seq=seq)
    return args
