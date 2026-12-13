"""Standalone pytest plugin copied into each suite, independent of Ortus imports."""

import os

import pytest


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_cmdline_main(config):
    # Run before xdist expands -n into a list of execution gateways. Its
    # maxprocesses cap also applies to repository-defined auto-sizing hooks.
    options = config.option
    slots = int(os.environ["ORTUS_SUITE_SLOTS"])
    if os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS") != str(slots):
        raise pytest.UsageError("cannot override the suite worker budget")
    if getattr(options, "tx", None) or getattr(options, "px", None):
        raise pytest.UsageError("explicit gateways bypass the suite worker budget")
    maximum = getattr(options, "maxprocesses", None)
    workers = getattr(options, "numprocesses", None)
    if (maximum is not None and maximum <= 0) or (
        isinstance(workers, int) and workers < 0
    ):
        raise pytest.UsageError("invalid suite worker limit")
    options.maxprocesses = min(maximum or slots, slots)
    if isinstance(workers, int):
        options.numprocesses = min(workers, slots)
    return (yield)
