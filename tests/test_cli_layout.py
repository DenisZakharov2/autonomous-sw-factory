"""The CLI is a package: one module per subcommand, one stable surface.

The split moves code, not the command line: `factory --help` lists the same
27 commands in the same order, every command still owns its arguments and its
handler, and `factory.cli` keeps the imports its callers and tests use.
"""
from __future__ import annotations

import argparse
import json
import pkgutil
from pathlib import Path

import pytest

import factory.cli.commands as command_package
from factory.cli import COMMANDS, build_parser

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT = ROOT / "tests" / "snapshots" / "cli_surface.json"


def command_name(module) -> str:
    """`setup_executor` owns `setup-executor`; the rest map one to one."""
    return module.__name__.rsplit(".", 1)[-1].replace("_", "-")


def top_level_action() -> argparse._SubParsersAction:
    parser = build_parser()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    raise AssertionError("the CLI parser exposes no subcommands")


def top_level_choices() -> dict[str, argparse.ArgumentParser]:
    return dict(top_level_action().choices)


def surface() -> dict:
    """The public CLI surface, independent of argparse's help formatting.

    `--help` text wraps differently across Python versions; the contract we
    want to pin is which commands exist, what each accepts and which handler
    each one runs.
    """
    action = top_level_action()
    help_text = {choice.dest: choice.help for choice in action._choices_actions}
    commands = []
    for name, parser in action.choices.items():
        options: list[str] = []
        positionals = []
        for sub_action in parser._actions:
            options.extend(sub_action.option_strings)
            if sub_action.option_strings:
                continue
            positionals.append(
                {
                    "name": sub_action.dest,
                    "nargs": sub_action.nargs,
                    "choices": list(sub_action.choices) if sub_action.choices else None,
                }
            )
        commands.append(
            {
                "name": name,
                "help": help_text.get(name),
                "options": sorted(options),
                "positionals": positionals,
                "handler": parser.get_default("func").__name__,
            }
        )
    return {"commands": commands}


def test_every_module_owns_exactly_one_subcommand():
    choices = top_level_choices()
    for module in COMMANDS:
        name = command_name(module)
        assert name in choices, f"{module.__name__} registers no `{name}` command"
        handler = choices[name].get_default("func")
        assert handler is not None, f"`{name}` has no handler"
        assert handler.__module__ == module.__name__, (
            f"`{name}` is handled by {handler.__module__}, not {module.__name__}"
        )


def test_the_registered_modules_are_the_ones_on_disk():
    discovered = {
        f"{command_package.__name__}.{info.name}"
        for info in pkgutil.iter_modules(command_package.__path__)
        if info.name != "__init__"
    }
    assert discovered == {module.__name__ for module in COMMANDS}


def test_the_command_order_is_the_documented_help_order():
    assert [command_name(module) for module in COMMANDS] == [
        "doctor",
        "setup-executor",
        "quickstart",
        "init",
        "status",
        "next",
        "run",
        "eval",
        "compare",
        "usage",
        "submit",
        "artifact",
        "task",
        "gate",
        "approval-token",
        "stage",
        "veto",
        "verify",
        "sign",
        "backup",
        "restore",
        "log",
        "quarantine",
        "trace",
        "metrics",
        "artifacts",
        "models",
        "index",
        "budget",
        "ui",
        "reliability",
        "acceptance",
        "knowledge",
        "lock",
    ]


def test_cli_surface_matches_the_snapshot():
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert surface() == expected


def test_help_lists_every_subcommand(capsys):
    with pytest.raises(SystemExit) as excinfo:
        build_parser().parse_args(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    for module in COMMANDS:
        assert command_name(module) in out


def test_the_old_import_surface_still_works():
    import factory.cli as cli

    for name in (
        "APPROVAL_SUBJECT",
        "_build_executor",
        "_print_json",
        "_runs_root",
        "add_executor_arguments",
        "build_parser",
        "cmd_doctor",
        "cmd_ui",
        "main",
    ):
        assert hasattr(cli, name), name


def test_every_command_handler_is_reexported():
    import factory.cli as cli

    for module in COMMANDS:
        handler = f"cmd_{module.__name__.rsplit('.', 1)[-1]}"
        assert handler in cli.__all__, handler
        assert getattr(cli, handler) is getattr(module, handler)


def test_quickstart_non_interactive_creates_run(tmp_path, monkeypatch, capsys):
    from factory.cli.commands.quickstart import cmd_quickstart

    runs_root = tmp_path / "runs"
    args = argparse.Namespace(
        mode="nano",
        run_id="qs-demo",
        yes=True,
        sandbox=None,
        runs_root=str(runs_root),
        json=False,
    )
    exit_code = cmd_quickstart(args)
    assert exit_code == 0
    assert (runs_root / "qs-demo" / "state.json").is_file()
    out = capsys.readouterr().out
    assert "QUICKSTART_OK" in out
    assert "factory next --run-id qs-demo" in out


def test_quickstart_non_interactive_requires_run_id(tmp_path, monkeypatch, capsys):
    from factory.cli.commands.quickstart import cmd_quickstart

    args = argparse.Namespace(
        mode="nano",
        run_id=None,
        yes=True,
        sandbox=None,
        runs_root=None,
        json=False,
    )
    exit_code = cmd_quickstart(args)
    assert exit_code == 1
    err = capsys.readouterr().err
    assert "--run-id is required" in err


def test_quickstart_invalid_run_id_rejected(tmp_path, monkeypatch, capsys):
    from factory.cli.commands.quickstart import cmd_quickstart

    args = argparse.Namespace(
        mode="nano",
        run_id="Bad Id!",
        yes=True,
        sandbox=None,
        runs_root=None,
        json=False,
    )
    exit_code = cmd_quickstart(args)
    assert exit_code == 1
    err = capsys.readouterr().err
    assert "Invalid run id" in err or "run_id must match" in err
