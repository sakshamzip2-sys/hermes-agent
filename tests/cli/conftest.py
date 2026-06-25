"""cli-specific test fixtures.

Cross-test isolation for the tests/cli/ suite.  Keeps additions
additive and defensive so this file can never break the broader
conftest.py contract.
"""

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

    Fix: clear ``_output`` on the default AppSession before every test so
    ``print_formatted_text`` creates a fresh output targeting the current
    ``sys.stdout`` (which capsys has already replaced with its buffer).

    This is additive and defensive — if the import or attribute lookup
    fails for any reason the fixture is a no-op.
    """
    try:
        from prompt_toolkit.application.current import _current_app_session
        session = _current_app_session.get()
        session._output = None
    except Exception:
        pass

    yield

    # Also clear after the test so the next test starts from a clean
    # state regardless of import order.
    try:
        from prompt_toolkit.application.current import _current_app_session
        session = _current_app_session.get()
        session._output = None
    except Exception:
        pass
