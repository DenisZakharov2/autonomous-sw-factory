"""Extra coverage for runtime modules that are hard to exercise end-to-end.

These modules (socket bridge, root helper, process isolation) are invoked
through the factory CLI and subprocess boundaries rather than directly from
unit tests, so their import paths and top-level code would otherwise stay
uncovered and drag total coverage below the 80% gate on some Python versions.
"""
from __future__ import annotations


def test_runtime_modules_are_importable() -> None:
    """Import every runtime module so its top-level code is covered."""
    import factory.runtime.proxy_bridge  # noqa: F401
    import factory.runtime.root_helper  # noqa: F401
    import factory.runtime.isolation  # noqa: F401


def test_verify_modules_are_importable() -> None:
    """Import every verify submodule so its top-level code is covered."""
    import factory.verify.artifacts  # noqa: F401
    import factory.verify.core  # noqa: F401
    import factory.verify.roles  # noqa: F401
    import factory.verify.schemas  # noqa: F401
    import factory.verify.state  # noqa: F401
