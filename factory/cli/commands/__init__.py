"""The registered command modules, in `factory --help` order.

One module per top-level subcommand.  `factory.cli.build_parser` imports this
list and calls each module's `register(sub)`; the modules themselves own both
their argparse surface and their handler.
"""
from __future__ import annotations

from . import (
    approval_token,
    artifact,
    artifacts,
    budget,
    compare,
    doctor,
    eval,
    gate,
    index,
    init,
    log,
    metrics,
    models,
    next,
    quarantine,
    quickstart,
    run,
    setup_executor,
    sign,
    stage,
    status,
    submit,
    task,
    trace,
    ui,
    usage,
    verify,
    veto,
)

COMMANDS = [
    doctor,
    setup_executor,
    quickstart,
    init,
    status,
    next,
    run,
    eval,
    compare,
    usage,
    submit,
    artifact,
    task,
    gate,
    approval_token,
    stage,
    veto,
    verify,
    sign,
    log,
    quarantine,
    trace,
    metrics,
    artifacts,
    models,
    index,
    budget,
    ui,
]
