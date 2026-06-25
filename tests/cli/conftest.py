"""cli-specific test fixtures.

Cross-test isolation for the tests/cli/ suite.  Keeps additions
additive and defensive so this file can never break the broader
conftest.py contract.
"""
from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _reset_prompt_toolkit_app_session_output():
    """Reset the prompt_toolkit AppSession's cached output between tests.

    ``_cprint`` (cli.py) calls ``print_formatted_text`` which reads the
    current ``AppSession.output``.  The ``AppSession`` lazily creates its
    ``_output`` object by calling ``create_output(sys.stdout)`` the first
    time it is needed, then **caches** it.  In a pytest run, capsys patches
    ``sys.stdout`` per-test with a fresh capture buffer; but the cached
    ``_output`` still holds a ``PlainTextOutput`` wrapping the *previous*
    test's capsys buffer.  Subsequent ``_cprint`` calls write to the stale
    buffer, so ``capsys.readouterr()`` returns an empty ``out`` even though
    the text was emitted (it shows up in pytest's own captured-stdout
    section for the earlier test).

    An additional source of pollution is ``test_cli_extension_hooks.py``
    which does ``importlib.reload(cli)`` inside a
    ``patch.dict(sys.modules, {prompt_toolkit: MagicMock()})`` context.
    After the context exits the real ``sys.modules["prompt_toolkit"]`` is
    restored, but the reloaded ``cli`` module still holds module-level
    names (``_pt_print``, ``_PT_ANSI``) bound to the mock.  Any subsequent
    ``_cprint`` call then invokes the mock and produces no output.

    Fix:
    1. Clear ``_output`` on the default AppSession before every test so
       ``print_formatted_text`` creates a fresh output targeting the
       current ``sys.stdout``.
    2. After every test, if the cli module's ``_pt_print`` is not the real
       ``prompt_toolkit.print_formatted_text``, restore it (together with
       ``_PT_ANSI``) from the real module so the next test sees working
       output.

    This is additive and defensive — if any import or attribute lookup
    fails for any reason the fixture is a no-op.
    """
    # --- pre-test: clear stale AppSession output cache ---
    try:
        from prompt_toolkit.application.current import _current_app_session
        session = _current_app_session.get()
        session._output = None
    except Exception:
        pass

    yield

    # --- post-test: clear AppSession output cache again ---
    try:
        from prompt_toolkit.application.current import _current_app_session
        session = _current_app_session.get()
        session._output = None
    except Exception:
        pass

    # --- post-test: restore cli._pt_print / _PT_ANSI if mocked ---
    # test_cli_extension_hooks does importlib.reload(cli) inside a
    # patch.dict that replaces 'prompt_toolkit' with a MagicMock.
    # After the context exits the real PT module is back in sys.modules,
    # but the reloaded cli module has _pt_print bound to the mock.
    # We detect this by comparing the callable's module, and repair it.
    try:
        cli_mod = sys.modules.get("cli")
        if cli_mod is not None:
            import prompt_toolkit as _real_pt
            from prompt_toolkit.formatted_text import ANSI as _real_ANSI
            real_pt_print = _real_pt.print_formatted_text
            current = getattr(cli_mod, "_pt_print", None)
            # If the module attr is not the real function, restore both.
            if current is not None and current is not real_pt_print:
                cli_mod._pt_print = real_pt_print
                cli_mod._PT_ANSI = _real_ANSI
    except Exception:
        pass
