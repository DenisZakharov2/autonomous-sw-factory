"""Root-helper: фиксированный список команд, без shell."""
from __future__ import annotations

import errno
import os
import re
import signal
import subprocess
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from factory.runtime.root_helper import (
    OPERATOR_NAME_RE,
    POLKIT_RULE_TEMPLATE,
    HelperError,
    prepare,
    render_helper_script,
    system_python,
)


def test_polkit_rule_does_not_grant_transient_units():
    assert "manage-units" not in POLKIT_RULE_TEMPLATE
    assert "run-" not in POLKIT_RULE_TEMPLATE
    assert "org.freedesktop.policykit.exec" in POLKIT_RULE_TEMPLATE
    assert "/usr/local/libexec/factory-root-helper" in POLKIT_RULE_TEMPLATE


def test_helper_rejects_unknown_commands_and_root():
    with pytest.raises(HelperError, match="unknown"):
        prepare(["bash", "-c", "id"])
    with pytest.raises(HelperError, match="username"):
        prepare(["run-as", "root", "--env-file", "/run/factory-executor/demo.env",
                 "--pid-file", "/run/factory-executor/demo.pid", "--", "/bin/true"])


def test_helper_rejects_paths_outside_the_env_root():
    with pytest.raises(HelperError, match="outside"):
        prepare(["install-env", "factory-executor", "/tmp/evil.env"])  # noqa: S108
    with pytest.raises(HelperError, match="outside"):
        prepare(["remove-env", "/run/factory-executor/../shadow"])


def test_run_as_keeps_the_command_as_argv():
    command, args = prepare([
        "run-as", "factory-executor",
        "--env-file", "/run/factory-executor/demo.env",
        "--pid-file", "/run/factory-executor/demo.pid",
        "--", "bwrap", "--", "hermes",
    ])
    assert command == "run-as"
    assert args[:3] == [
        "factory-executor",
        "/run/factory-executor/demo.env",
        "/run/factory-executor/demo.pid",
    ]
    assert args[3:] == ["bwrap", "--", "hermes"]


def test_operator_name_cannot_break_the_polkit_rule():
    """Имя оператора попадает в JS-строку правила: кавычка дала бы root."""
    with pytest.raises(HelperError, match="operator"):
        prepare(["install-policy", 'x"; polkit.addRule(function(){return 1;}); //'])
    assert not OPERATOR_NAME_RE.fullmatch('a"b')
    assert OPERATOR_NAME_RE.fullmatch("operator")
    assert OPERATOR_NAME_RE.fullmatch("first.last")


def test_pid_file_name_passes_the_helper_name_check():
    """Имя pid-файла обязано пройти собственную проверку helper'а."""
    from factory.runtime.isolation import pid_file_path
    from factory.runtime.root_helper import PID_NAME_RE

    for seq in (5, 0, "s00_intake", "TASK-API-01"):
        name = pid_file_path("run-01", seq).name
        assert PID_NAME_RE.fullmatch(name), name


def test_child_env_names_the_executor_not_the_operator():
    from factory.runtime.root_helper import _child_env

    parsed = {
        "PATH": "/home/operator/bin",
        "USER": "operator",
        "LOGNAME": "operator",
        "SHELL": "/bin/bash",
        "HOME": "/home/operator",
        "LD_PRELOAD": "/tmp/evil.so",  # noqa: S108
        "PYTHONSTARTUP": "/tmp/hook.py",  # noqa: S108
        "NODE_OPTIONS": "--require=/tmp/evil.js",  # noqa: S108
        "FACTORY_ROOT": "/home/operator/factory",
        "ANTHROPIC_API_KEY": "secret",
        "HTTP_PROXY": "http://127.0.0.1:9",
    }
    env = _child_env(parsed, "factory-executor")
    assert env["PATH"] == "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    assert env["USER"] == "factory-executor"
    assert env["LOGNAME"] == "factory-executor"
    assert env["SHELL"] == "/usr/sbin/nologin"
    assert env["HOME"] == "/home/operator"
    assert "LD_PRELOAD" not in env
    assert "PYTHONSTARTUP" not in env
    assert "NODE_OPTIONS" not in env
    assert "FACTORY_ROOT" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert env["HTTP_PROXY"] == "http://127.0.0.1:9"


def test_remove_pid_is_a_known_command():
    command, args = prepare(["remove-pid", "/run/factory-executor/run-01-5.pid"])
    assert command == "remove-pid"
    assert args == ["/run/factory-executor/run-01-5.pid"]
    with pytest.raises(HelperError, match="outside"):
        prepare(["remove-pid", "/tmp/run-01-5.pid"])  # noqa: S108


def test_helper_refuses_malformed_arguments():
    """Каждая подкоманда принимает только свой список аргументов."""
    with pytest.raises(HelperError, match="missing helper command"):
        prepare([])
    with pytest.raises(HelperError, match="run-as"):
        prepare(["run-as", "factory-executor", "--env-file", "/run/factory-executor/a.env"])
    with pytest.raises(HelperError, match="missing a command"):
        prepare(["run-as", "factory-executor", "--env-file", "/run/factory-executor/a.env",
                 "--pid-file", "/run/factory-executor/a.pid", "--", ""])
    with pytest.raises(HelperError, match="run-as"):
        prepare(["run-as", "factory-executor", "--pid-file", "/run/factory-executor/a.pid",
                 "--env-file", "/run/factory-executor/a.env", "--", "/bin/true"])
    with pytest.raises(HelperError, match="install-env"):
        prepare(["install-env", "factory-executor"])  # missing DEST
    with pytest.raises(HelperError, match="username"):
        prepare(["ensure-user", "root"])
    with pytest.raises(HelperError, match="ensure-user"):
        prepare(["ensure-user"])
    with pytest.raises(HelperError, match="ping"):
        prepare(["ping", "extra"])
    with pytest.raises(HelperError, match="retire-legacy-polkit"):
        prepare(["retire-legacy-polkit", "extra"])


def test_helper_source_does_not_import_the_factory_package():
    """Root не должен исполнять код, который оператор может переписать."""
    source = Path("factory/runtime/root_helper.py").read_text(encoding="utf-8")
    assert not re.search(r"^\s*(?:import|from)\s+factory\b", source, re.M)


def test_installed_helper_uses_a_root_owned_interpreter():
    try:
        interpreter = system_python()
    except HelperError as exc:
        pytest.skip(f"no root-owned system python on this host: {exc}")
    path = Path(interpreter)
    assert path.is_absolute()
    assert path.stat().st_uid == 0
    assert not path.stat().st_mode & 0o022
    assert str(path.parent).startswith("/usr")
    assert str(path) != sys.executable or not sys.executable.startswith(str(Path.home()))


def test_rendered_helper_is_self_contained():
    try:
        script = render_helper_script()
    except HelperError as exc:
        pytest.skip(f"no root-owned system python on this host: {exc}")
    assert script.startswith("#!/usr/")
    assert "import factory" not in script
    assert "from factory" not in script
    assert script.rstrip().endswith("raise SystemExit(main())")


def test_install_env_takes_the_payload_from_stdin_not_a_path():
    """Путь к временному файлу — это окно между проверкой и чтением.

    Helper больше не принимает SRC: содержимое приходит в stdin, и после
    старта helper'а подменить его нечем. Лишний аргумент — ошибка, а не
    молча проигнорированный путь.
    """
    with pytest.raises(HelperError, match="install-env"):
        prepare(["install-env", "factory-executor", "/run/factory-executor/a.env", "/tmp/staging"])  # noqa: S108


def test_install_env_file_sends_the_rendered_payload_on_stdin(monkeypatch):
    from factory.runtime import isolation

    calls: list[tuple[list[str], bytes | None]] = []
    monkeypatch.setattr(isolation, "ensure_env_root", lambda user: None)  # noqa: ARG005
    monkeypatch.setattr(
        isolation,
        "privileged",
        lambda args, input=None: calls.append((list(args), input)),
    )
    target = isolation.install_env_file(
        "factory-executor", "run-01", {"B": "two words", "A": "one"}, Path("/tmp")  # noqa: S108
    )
    assert calls == [
        (["install-env", "factory-executor", str(target)], b'A=one\nB="two words"\n')
    ]


def test_rendered_helper_runs_without_the_factory_package(tmp_path):
    """Скрипт, установленный в /usr/local/libexec, не должен зависеть от пакета."""
    try:
        script = render_helper_script()
    except HelperError as exc:
        pytest.skip(f"no root-owned system python on this host: {exc}")
    target = tmp_path / "factory-root-helper"
    target.write_text(script, encoding="utf-8")
    target.chmod(0o755)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "PYTHONPATH": "",
    }
    completed = subprocess.run(
        [str(target), "ping"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
        timeout=60,
    )
    assert "Traceback" not in completed.stderr
    assert "ModuleNotFoundError" not in completed.stderr
    if os.geteuid() == 0:
        assert completed.returncode == 0
    else:
        assert completed.returncode == 1
        assert "must run as root" in completed.stderr


def _pwd_record(name="factory-executor", uid=991, gid=991, pw_shell="/usr/sbin/nologin", gecos=None):
    from factory.runtime.root_helper import EXECUTOR_GECOS

    return SimpleNamespace(
        pw_name=name,
        pw_uid=uid,
        pw_gid=gid,
        pw_shell=pw_shell,
        pw_gecos=EXECUTOR_GECOS if gecos is None else gecos,
        pw_dir="/nonexistent",
        pw_passwd="x",  # noqa: S106 - заглушка записи passwd, не пароль
    )


def _patch_pwd(monkeypatch, record_or_exc):
    pwd = pytest.importorskip("pwd")

    def fake_getpwnam(name):
        if isinstance(record_or_exc, BaseException):
            raise record_or_exc
        return record_or_exc

    monkeypatch.setattr(pwd, "getpwnam", fake_getpwnam)
    return pwd


def test_executor_user_marker_accepts_the_marked_account(monkeypatch):
    from factory.runtime.root_helper import _user_ids, _validate_executor_user

    _patch_pwd(monkeypatch, _pwd_record())
    assert _validate_executor_user("factory-executor") == (991, 991)
    assert _user_ids("factory-executor") == (991, 991)


def test_executor_user_rejects_a_login_shell_account(monkeypatch):
    """postgres: passwordless polkit не должен давать его uid фабрике."""
    from factory.runtime.root_helper import _validate_executor_user

    _patch_pwd(
        monkeypatch,
        _pwd_record(
            name="postgres", uid=105, gid=109, pw_shell="/bin/bash", gecos="PostgreSQL administrator"
        ),
    )
    with pytest.raises(HelperError, match="login shell"):
        _validate_executor_user("postgres")


def test_executor_user_rejects_an_unmarked_nologin_account(monkeypatch):
    """www-data: nologin есть, маркера фабрики нет — всё равно отказ."""
    from factory.runtime.root_helper import _validate_executor_user

    _patch_pwd(monkeypatch, _pwd_record(name="www-data", uid=33, gid=33, gecos="www-data"))
    with pytest.raises(HelperError, match="not marked"):
        _validate_executor_user("www-data")


def test_executor_user_rejects_uid_zero_and_missing_accounts(monkeypatch):
    from factory.runtime.root_helper import _validate_executor_user

    _patch_pwd(monkeypatch, _pwd_record(name="root", uid=0, gid=0))
    with pytest.raises(HelperError, match="uid 0"):
        _validate_executor_user("root")
    _patch_pwd(monkeypatch, KeyError("ghost"))
    with pytest.raises(HelperError, match="does not exist"):
        _validate_executor_user("ghost")


def test_ensure_user_refuses_to_adopt_an_unmarked_account(monkeypatch):
    from factory.runtime.root_helper import _ensure_user

    _patch_pwd(monkeypatch, _pwd_record(name="www-data", uid=33, gid=33, gecos="www-data"))
    with pytest.raises(HelperError, match="refusing to adopt") as excinfo:
        _ensure_user("www-data")
    assert "Delete the account or choose another executor user name" in str(excinfo.value)


def test_ensure_user_accepts_an_existing_marked_account(monkeypatch):
    from factory.runtime.root_helper import _ensure_user

    _patch_pwd(monkeypatch, _pwd_record())

    def forbidden_run(argv, check=False):  # noqa: ARG001
        raise AssertionError("useradd must not run for a marked account")

    monkeypatch.setattr(subprocess, "run", forbidden_run)
    _ensure_user("factory-executor")


def test_ensure_user_creates_a_marked_account(monkeypatch):
    from factory.runtime import root_helper

    pwd = pytest.importorskip("pwd")
    calls: list[list[str]] = []
    state = {"exists": False}

    def fake_getpwnam(name):
        if not state["exists"]:
            raise KeyError(name)
        return _pwd_record()

    def fake_run(argv, check=False, **_kwargs):  # noqa: ARG001
        calls.append(list(argv))
        state["exists"] = True
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(pwd, "getpwnam", fake_getpwnam)
    monkeypatch.setattr(subprocess, "run", fake_run)
    root_helper._ensure_user("factory-executor")
    assert len(calls) == 1
    assert calls[0][0] == "/usr/sbin/useradd"
    assert calls[0][calls[0].index("--comment") + 1] == root_helper.EXECUTOR_GECOS
    assert calls[0][calls[0].index("--shell") + 1] == "/usr/sbin/nologin"


def test_ensure_user_reports_a_useradd_failure(monkeypatch):
    from factory.runtime.root_helper import _ensure_user

    _patch_pwd(monkeypatch, KeyError("factory-executor"))
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, check=False, **_kwargs: subprocess.CompletedProcess(argv, 9),  # noqa: ARG005
    )
    with pytest.raises(HelperError, match="useradd"):
        _ensure_user("factory-executor")


@pytest.mark.skipif(sys.platform != "linux", reason="/usr/bin/bwrap and root-owned checks are Linux-only")
def test_run_as_command_must_live_under_usr_or_opt(monkeypatch):
    from factory.runtime import root_helper

    monkeypatch.setattr(root_helper, "_root_owned", lambda path: True)  # noqa: ARG005
    monkeypatch.setattr(root_helper, "_root_owned_chain", lambda path: True)  # noqa: ARG005
    assert root_helper._validate_command(["/usr/bin/bwrap", "--version"]) == Path("/usr/bin/bwrap")
    # SEC-1A-09: commands must be regular executable files, not directories.
    with pytest.raises(HelperError, match="not a regular file"):
        root_helper._validate_command(["/opt"])
    with pytest.raises(HelperError, match="must not contain"):
        root_helper._validate_command(["/usr/../etc/passwd"])
    with pytest.raises(HelperError, match="does not exist"):
        root_helper._validate_command(["/opt/factory/bin/tool"])
    with pytest.raises(HelperError, match="not executable"):
        root_helper._validate_command(["/etc/passwd"])
    with pytest.raises(HelperError, match="does not exist"):
        root_helper._validate_command(["/home/operator/.local/bin/hermes"])
    with pytest.raises(HelperError, match="absolute"):
        root_helper._validate_command(["bwrap"])


@pytest.mark.skipif(sys.platform != "linux", reason="pidfd is Linux-only")
def test_pidfd_helpers_identify_and_kill():
    from factory.runtime.root_helper import (
        _pid_from_pidfd,
        _pidfd_open,
        _pidfd_send_signal,
        _uid_of_pid,
    )

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        fd = _pidfd_open(child.pid)
        try:
            assert _pid_from_pidfd(fd) == child.pid
            assert _uid_of_pid(child.pid) == os.getuid()
            _pidfd_send_signal(fd, signal.SIGTERM)
            assert child.wait(timeout=10) == -signal.SIGTERM
            with pytest.raises(OSError) as excinfo:
                _pidfd_send_signal(fd, 0)
            assert excinfo.value.errno == errno.ESRCH
        finally:
            os.close(fd)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def _stop_fixture(monkeypatch, tmp_path):
    """ENV_ROOT в tmp и uid текущего пользователя: механика _stop без root."""
    from factory.runtime import root_helper

    monkeypatch.setattr(root_helper, "ENV_ROOT", tmp_path)
    monkeypatch.setattr(root_helper, "ENV_ROOT_POSIX", PurePosixPath(str(tmp_path)))
    monkeypatch.setattr(
        root_helper, "_user_ids", lambda user: (os.getuid(), os.getgid())  # noqa: ARG005
    )
    return root_helper


@pytest.mark.skipif(sys.platform != "linux", reason="pidfd is Linux-only")
def test_stop_kills_the_executor_process_and_removes_the_pid_file(monkeypatch, tmp_path):
    root_helper = _stop_fixture(monkeypatch, tmp_path)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        pid_path = tmp_path / "run-01-5.pid"
        pid_path.write_text(str(child.pid), encoding="ascii")
        root_helper._stop("factory-executor", str(pid_path))
        assert child.wait(timeout=10) == -signal.SIGTERM
        assert not pid_path.exists()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


@pytest.mark.skipif(sys.platform != "linux", reason="pidfd is Linux-only")
def test_stop_refuses_a_foreign_pid(monkeypatch, tmp_path):
    root_helper = _stop_fixture(monkeypatch, tmp_path)
    monkeypatch.setattr(
        root_helper, "_user_ids", lambda user: (os.getuid() + 4242, os.getgid())  # noqa: ARG005
    )
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        pid_path = tmp_path / "run-01-5.pid"
        pid_path.write_text(str(child.pid), encoding="ascii")
        with pytest.raises(HelperError, match="not owned"):
            root_helper._stop("factory-executor", str(pid_path))
        assert child.poll() is None
        assert pid_path.exists()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


@pytest.mark.skipif(sys.platform != "linux", reason="pidfd is Linux-only")
def test_stop_treats_a_dead_pid_as_stopped(monkeypatch, tmp_path):
    root_helper = _stop_fixture(monkeypatch, tmp_path)
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=10)
    pid_path = tmp_path / "run-01-5.pid"
    pid_path.write_text(str(child.pid), encoding="ascii")
    root_helper._stop("factory-executor", str(pid_path))
    assert not pid_path.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="prctl/capset are Linux-only")
def test_drop_privileges_clears_no_new_privs_and_capabilities():
    import shutil

    script = (
        "from factory.runtime.root_helper import _clear_capabilities, _drop_privileges\n"
        "_drop_privileges()\n"
        "_clear_capabilities()\n"
        "status = {}\n"
        "for line in open('/proc/self/status'):\n"
        "    if ':' in line:\n"
        "        key, value = line.split(':', 1)\n"
        "        status[key] = value.strip()\n"
        "print(status['NoNewPrivs'], status['CapBnd'], status['CapEff'],"
        " status['CapPrm'], status['CapInh'])\n"
    )
    cmd = [sys.executable, "-c", script]
    if os.geteuid() != 0:
        # PR_CAPBSET_DROP требует CAP_SETPCAP: fake root в user namespace.
        unshare = shutil.which("unshare")
        if unshare is None:
            pytest.skip("needs root or unshare for CAP_SETPCAP")
        probe = subprocess.run(
            [unshare, "--user", "--map-root-user", "true"], capture_output=True, check=False
        )
        if probe.returncode != 0:
            pytest.skip("user namespaces unavailable")
        cmd = [unshare, "--user", "--map-root-user", *cmd]
    completed = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    assert completed.returncode == 0, completed.stderr
    no_new_privs, cap_bnd, cap_eff, cap_prm, cap_inh = completed.stdout.split()
    assert no_new_privs == "1"
    assert int(cap_bnd, 16) == 0
    assert int(cap_eff, 16) == 0
    assert int(cap_prm, 16) == 0
    assert int(cap_inh, 16) == 0
