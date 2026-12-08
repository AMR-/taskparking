"""Root conftest: lets the async tests run even when pytest-asyncio isn't installed
(e.g. a bare environment). With pytest-asyncio present (uv sync installs it) this does nothing."""

import asyncio
import inspect

import pytest

try:
    import pytest_asyncio  # noqa: F401

    _HAVE_PLUGIN = True
except ImportError:
    _HAVE_PLUGIN = False


if not _HAVE_PLUGIN:

    @pytest.hookimpl(tryfirst=True)
    def pytest_pyfunc_call(pyfuncitem):
        if inspect.iscoroutinefunction(pyfuncitem.obj):
            sig = inspect.signature(pyfuncitem.obj)
            kwargs = {k: pyfuncitem.funcargs[k] for k in sig.parameters if k in pyfuncitem.funcargs}
            asyncio.run(pyfuncitem.obj(**kwargs))
            return True
        return None
