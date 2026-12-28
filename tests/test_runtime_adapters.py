import json
import os
import shutil
import stat
from pathlib import Path

import pytest

from factory.engine import init_run, next_action
from factory.runtime.base import RunContext
from factory.runtime.fake import FakeExecutor
from factory.runtime.hermes import HermesExecutor
from factory.runtime.opencode import OpenCodeExecutor
from factory.runtime.prompt import build_prompt
from factory.runtime.sandbox import sandbox_command, sandbox_usable

POSIX_SHELL = pytest.mark.skipif(
    os.name == "nt", reason="the stub is a POSIX /bin/sh script"
)


def _stub(bin_dir: Path, name: str, body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    path = bin_dir / name
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


@pytest.fixture()
def context(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    init_run("run-01", "nano", root=runs)
    run_dir = runs / "run-01"
    order = next_action("run-01", root=runs)
    prompt = build_prompt(order, run_dir=run_dir)
    return RunContext(
        run_id="run-01",
        run_dir=run_dir,
        step=1,
        order=order,
        mode="nano",
        prompt=prompt,
        runtime_dir=run_dir / "runtime",
    )


def test_prompt_carries_role_stage_and_paths(context):
    assert "01-smart-interviewer" in context.prompt
    assert "s00_intake" in context.prompt
    assert "## 1. Цель (JTBD)" in context.prompt
    assert "state.json" in context.prompt
    assert len(context.prompt) < 26000


@POSIX_SHELL
def test_opencode_run_command_and_usage(tmp_path, monkeypatch, context):
    bin_dir = tmp_path / "bin"
    args_file = tmp_path / "args.txt"
    # The stub embeds its paths: the executor environment is an allowlist,
    # so a test variable would not reach the stub process.
    _stub(
        bin_dir,
        "opencode",
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{args_file}"\n'
        'echo \'{"type":"text","part":{"type":"text","text":"done",'
        '"usage":{"input":10,"output":5},"cost":0.02}}\'\n',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    executor = OpenCodeExecutor(timeout=30)
    result = executor.execute(context.order, context)
    assert result.exit_code == 0, result.stderr
    assert result.usage["tokens_total"] == 15
    assert result.usage["usd"] == pytest.approx(0.02)
    argv = args_file.read_text(encoding="utf-8").splitlines()
    assert argv[0] == "run"
    assert "--auto" in argv and "--standalone" in argv
    assert "--format" in argv
    assert Path(result.transcript_path).is_file()


@POSIX_SHELL
def test_opencode_reports_error_events(tmp_path, monkeypatch, context):
    bin_dir = tmp_path / "bin"
    _stub(
        bin_dir,
        "opencode",
        "#!/bin/sh\n"
        'echo \'{"type":"error","error":{"type":"unknown","message":"no provider"}}\'\n',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    result = OpenCodeExecutor(timeout=30).execute(context.order, context)
    assert result.exit_code == 1
    assert "no provider" in result.summary


@POSIX_SHELL
def test_opencode_timeout_is_bounded(tmp_path, monkeypatch, context):
    bin_dir = tmp_path / "bin"
    _stub(bin_dir, "opencode", "#!/bin/sh\nsleep 5\n")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    result = OpenCodeExecutor(timeout=0.3).execute(context.order, context)
    assert result.exit_code == 124
    assert "timed out" in result.stderr


def test_missing_binary_is_explicit(context):
    result = OpenCodeExecutor(binary="opencode-not-installed").execute(context.order, context)
    assert result.exit_code == 127
    assert "not found" in result.stderr


E2BIG_MAX_ARG_BYTES = 131072  # Linux MAX_ARG_STRLEN: the limit of one argv string


def test_a_large_prompt_travels_as_a_file_not_argv(tmp_path, context):
    """`execve` refuses one argument over MAX_ARG_STRLEN with E2BIG.

    A 200 KiB prompt used to reach the kernel and be cut at 100 KiB before
    that. The adapters now write the prompt to a runtime file and pass only
    its path on the command line, so the full text arrives unchanged.
    """
    prompt = "x" * 200_000
    opencode = OpenCodeExecutor(binary="opencode").command(prompt, context.run_dir, seq=7)
    assert len("".join(opencode).encode("utf-8")) < E2BIG_MAX_ARG_BYTES
    opencode_file = Path(opencode[opencode.index("--file") + 1])
    assert opencode_file.read_text(encoding="utf-8") == prompt
    assert all(prompt not in part for part in opencode)

    hermes = HermesExecutor(binary="hermes").command(
        prompt, context.run_dir, tmp_path / "usage.json", seq=7
    )
    assert len("".join(hermes).encode("utf-8")) < E2BIG_MAX_ARG_BYTES
    hermes_file = Path(hermes[hermes.index("--query-file") + 1])
    assert hermes_file.read_text(encoding="utf-8") == prompt
    assert all(prompt not in part for part in hermes)


def test_a_short_prompt_reaches_the_executor_unchanged(tmp_path, context):
    prompt = "short prompt"
    opencode = OpenCodeExecutor(binary="opencode").command(prompt, context.run_dir)
    assert prompt not in " ".join(opencode)
    assert Path(opencode[opencode.index("--file") + 1]).read_text(encoding="utf-8") == prompt
    hermes = HermesExecutor(binary="hermes").command(
        prompt, context.run_dir, tmp_path / "usage.json"
    )
    assert prompt not in " ".join(hermes)
    assert Path(hermes[hermes.index("--query-file") + 1]).read_text(encoding="utf-8") == prompt


@POSIX_SHELL
def test_hermes_command_reads_usage_file(tmp_path, monkeypatch, context):
    bin_dir = tmp_path / "bin"
    args_file = tmp_path / "args.txt"
    usage = json.dumps(
        {
            "failed": False,
            "completed": True,
            "total_tokens": 42,
            "input_tokens": 40,
            "output_tokens": 2,
            "estimated_cost_usd": 0.0,
            "model": "test-model",
        }
    )
    # Paths and payload are embedded: the executor env is an allowlist.
    _stub(
        bin_dir,
        "hermes",
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{args_file}"\n'
        'prev=""\n'
        'for a in "$@"; do\n'
        f'  if [ "$prev" = "--usage-file" ]; then printf "%s" \'{usage}\' > "$a"; fi\n'
        '  prev="$a"\n'
        "done\n"
        'echo "READY"\n',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    result = HermesExecutor(timeout=30).execute(context.order, context)
    assert result.exit_code == 0, result.stderr
    assert result.usage["tokens_total"] == 42
    argv = args_file.read_text(encoding="utf-8").splitlines()
    assert argv[0] == "--usage-file"
    assert "chat" in argv
    assert "--query-file" in argv
    assert "--oneshot" in argv
    assert "--in" in argv
    assert "--reasoning" in argv
    assert argv[argv.index("-t") + 1] == "file"  # s00_intake writes Markdown only


@POSIX_SHELL
def test_hermes_bool_usage_fields_are_not_token_counts(tmp_path, monkeypatch, context):
    bin_dir = tmp_path / "bin"
    usage = json.dumps(
        {
            "completed": True,
            "total_tokens": 7,
            "input_tokens": True,
            "output_tokens": 7,
            "cache_read_tokens": False,
            "api_calls": True,
            "estimated_cost_usd": True,
            "model": "test-model",
        }
    )
    _stub(
        bin_dir,
        "hermes",
        "#!/bin/sh\n"
        'prev=""\n'
        'for a in "$@"; do\n'
        f'  if [ "$prev" = "--usage-file" ]; then printf "%s" \'{usage}\' > "$a"; fi\n'
        '  prev="$a"\n'
        "done\n"
        'echo "READY"\n',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    result = HermesExecutor(timeout=30).execute(context.order, context)
    assert result.exit_code == 0, result.stderr
    assert result.usage["tokens_total"] == 7
    assert result.usage["tokens_in"] is None
    assert result.usage["tokens_out"] == 7
    assert result.usage["cache_read"] is None
    assert result.usage["api_calls"] is None
    assert result.usage["usd"] is None


@POSIX_SHELL
def test_hermes_failed_turn_is_not_success(tmp_path, monkeypatch, context):
    bin_dir = tmp_path / "bin"
    usage = json.dumps({"failed": True, "completed": False})
    _stub(
        bin_dir,
        "hermes",
        "#!/bin/sh\n"
        'prev=""\n'
        'for a in "$@"; do\n'
        f'  if [ "$prev" = "--usage-file" ]; then printf "%s" \'{usage}\' > "$a"; fi\n'
        '  prev="$a"\n'
        "done\n"
        'echo "Provider said: HTTP 400"\n',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    result = HermesExecutor(timeout=30).execute(context.order, context)
    assert result.exit_code == 1


def test_hermes_toolset_follows_the_stage():
    assert HermesExecutor().toolset_for("s00_intake") == "file"
    assert HermesExecutor().toolset_for("s1_spec") == "file"
    assert HermesExecutor().toolset_for("s4_build") == "file,terminal"
    assert HermesExecutor().toolset_for("s_in") == "file,terminal"
    assert HermesExecutor(toolset="all").toolset_for("s00_intake") is None
    assert HermesExecutor(toolset=None).toolset_for("s4_build") is None
    # Верификатор на любой стадии получает терминал для своих проверок.
    assert HermesExecutor().toolset_for("s2_architecture", action="verify") == "file,terminal"
    assert HermesExecutor().toolset_for("s5_acceptance", action="produce") == "file,terminal"


@pytest.mark.skipif(not sandbox_usable(network=True), reason="bubblewrap sandbox is not usable in this environment")
def test_sandbox_wraps_with_a_narrow_view(tmp_path):
    cmd = sandbox_command(["true"], tmp_path, enabled=True)
    assert cmd[0] == shutil.which("bwrap")
    assert "--ro-bind" in cmd
    # No full read-only root (`--ro-bind / /`) — system dirs are mounted
    # read-only individually so socket masks (`--ro-bind /dev/null ...`) can
    # overlay existing files (e.g. /var/run/docker.sock).
    ro_targets = [
        cmd[index + 2]
        for index, item in enumerate(cmd)
        if item == "--ro-bind"
    ]
    assert ["/", "/"] not in [ro_targets[i : i + 2] for i in range(0, len(ro_targets), 2)]
    assert "/usr" in ro_targets
    assert "/bin" in ro_targets
    assert "/etc" in ro_targets
    assert "--unshare-pid" in cmd
    assert "--new-session" in cmd
    run = str(tmp_path.resolve())
    binds = [
        (cmd[index + 1], cmd[index + 2])
        for index, item in enumerate(cmd)
        if item == "--bind"
    ]
    # The run root is read-only; a declared path is replaced by a staging copy.
    assert (run, run) not in binds
    ro_targets = [
        cmd[index + 2]
        for index, item in enumerate(cmd)
        if item == "--ro-bind"
    ]
    assert run in ro_targets
    (tmp_path / "state.json").write_text("{}", encoding="utf-8")
    cmd = sandbox_command(["true"], tmp_path, enabled=True)
    assert f"{run}/state.json" in [
        cmd[index + 2] for index, item in enumerate(cmd) if item == "--ro-bind"
    ]
    assert cmd[cmd.index("--chdir") + 1] == run
    assert cmd[-2:] == ["--", "true"]
    assert sandbox_command(["true"], tmp_path, enabled=False) == ["true"]
    with pytest.raises(Exception):  # noqa: B017
        sandbox_command(["true"], tmp_path, backend="systemd")
    with pytest.raises(Exception):  # noqa: B017
        sandbox_command(["true"], tmp_path, read_write=(str(tmp_path),))


@pytest.mark.skipif(not sandbox_usable(network=True), reason="bubblewrap sandbox is not usable in this environment")
def test_sandbox_binds_context_read_write_paths(tmp_path, context):
    usage = tmp_path / "usage.json"
    extra = tmp_path / "agent-state"
    extra.mkdir()
    cmd = HermesExecutor(sandbox=True).command(
        "prompt", context.run_dir, usage, extra_read_write=(str(extra),)
    )
    assert cmd[0] == shutil.which("bwrap")
    assert str(extra.resolve()) in cmd
    binds = [cmd[index + 2] for index, item in enumerate(cmd) if item == "--bind"]
    # Only extra paths are mounted writable; the run root stays read-only.
    assert str(extra.resolve()) in binds
    assert str(context.run_dir.resolve()) not in binds


@pytest.mark.skipif(not sandbox_usable(network=True), reason="bubblewrap sandbox is not usable in this environment")
def test_sandbox_binds_prompt_file_read_only(tmp_path, context):
    """RUN-05: a parallel worker's prompt lives outside its worktree."""
    control_runtime = tmp_path / "control" / "runtime"
    control_runtime.mkdir(parents=True)
    prompt_file = control_runtime / "prompt.md"
    prompt_file.write_text("prompt", encoding="utf-8")
    cmd = HermesExecutor(sandbox=True).command(
        "prompt",
        context.run_dir,
        tmp_path / "usage.json",
        prompt_file=prompt_file,
    )
    ro_pairs = [
        (cmd[index + 1], cmd[index + 2])
        for index, item in enumerate(cmd)
        if item == "--ro-bind"
    ]
    assert (str(prompt_file.resolve()), str(prompt_file.resolve())) in ro_pairs


class _FakeCredentialProxy:
    """A started opencode-kind proxy stand-in for command/execute tests."""

    config_kind = "opencode"

    def __init__(self, tmp_path):
        from types import SimpleNamespace

        self.settings = SimpleNamespace(model="e2e-model", port=8899)
        self.directory = tmp_path / "proxy"
        self.directory.mkdir(exist_ok=True)
        self.config_path = self.directory / "opencode.json"
        self.config_path.write_text("{}", encoding="utf-8")
        self.started = False
        self.stopped = False

    def start(self, kind=None):  # noqa: ARG002
        self.started = True

    def stop(self):
        self.stopped = True

    def environment(self):
        return {"OPENCODE_CONFIG": "/tmp/factory-proxy/opencode.json"}  # noqa: S108

    def wrapper(self, command):
        return [
            "python3",
            "/tmp/factory-proxy/bridge.py",  # noqa: S108
            "--unix",
            "/tmp/factory-proxy/proxy.sock",  # noqa: S108
            "--port",
            "8899",
            "--",
            *command,
        ]


@pytest.mark.skipif(not sandbox_usable(network=False), reason="host replay sandbox is not usable in this environment")
def test_opencode_command_with_proxy_unshares_net_and_overrides_model(tmp_path, context):
    """H-2: a sandboxed OpenCode run must go through the credential proxy:
    no network namespace sharing, model pinned to the proxy provider, and
    no config bound over the operator's ~/.hermes."""
    proxy = _FakeCredentialProxy(tmp_path)
    executor = OpenCodeExecutor(sandbox=True, model="operator-model")
    cmd = executor.command("prompt", context.run_dir, credential_proxy=proxy)
    assert cmd[0] == shutil.which("bwrap")
    assert "--unshare-net" in cmd
    assert cmd[cmd.index("--model") + 1] == "factory-proxy/e2e-model"
    assert "operator-model" not in cmd
    assert "/tmp/factory-proxy" in cmd  # noqa: S108
    assert "/tmp/factory-proxy/bridge.py" in cmd  # noqa: S108
    hermes_config = str(Path.home() / ".hermes" / "config.yaml")
    assert hermes_config not in cmd


@pytest.mark.skipif(not sandbox_usable(network=False), reason="host replay sandbox is not usable in this environment")
def test_opencode_execute_starts_proxy_and_passes_its_env(tmp_path, monkeypatch, context):
    import subprocess as subprocess_module

    import factory.runtime.opencode as opencode_module

    proxy = _FakeCredentialProxy(tmp_path)
    seen = {}

    def fake_start(model=None, kind="hermes"):
        seen["model"] = model
        seen["kind"] = kind
        return proxy

    def fake_run(cmd, cwd=None, env=None, capture_output=None, text=None, timeout=None, check=None, **kwargs):  # noqa: ARG001
        seen["cmd"] = cmd
        seen["env"] = env
        return subprocess_module.CompletedProcess(
            cmd,
            0,
            stdout='{"type":"text","part":{"type":"text","text":"done"}}',
            stderr="",
        )

    monkeypatch.setattr(opencode_module, "start_credential_proxy", fake_start)
    monkeypatch.setattr(opencode_module.subprocess, "run", fake_run)
    executor = OpenCodeExecutor(sandbox=True, model="operator-model", timeout=30)
    result = executor.execute(context.order, context)
    assert result.exit_code == 0, result.stderr
    assert seen["kind"] == "opencode"
    assert proxy.started and proxy.stopped
    assert seen["env"]["OPENCODE_CONFIG"] == "/tmp/factory-proxy/opencode.json"  # noqa: S108
    assert "--unshare-net" in seen["cmd"]
    assert seen["cmd"][seen["cmd"].index("--model") + 1] == "factory-proxy/e2e-model"


def test_opencode_sandbox_under_executor_user_fails_closed(context):
    """Mirroring Hermes: no credential path exists under --executor-user."""
    from factory.runtime.base import RuntimeFailure

    executor = OpenCodeExecutor(sandbox=True, executor_user="factory-exec")
    with pytest.raises(RuntimeFailure, match="executor-user"):
        executor.execute(context.order, context)


def test_fake_uses_the_canonical_fixture_for_a_remapped_directory(tmp_path):
    # Brownfield remaps product_src/product_tests в засеянное дерево, а фик
    # пишет каноническую greenfield-фикстуру. Путь целевой директории
    # считается как prefix / source.relative_to(fixture_dir) (RUN-13).
    written = FakeExecutor()._write_spec(
        {"id": "product_src", "path": "src", "directory": True},
        {},
        tmp_path,
        {},
    )
    assert "src/todo.py" in written
    assert (tmp_path / "src" / "todo.py").is_file()
