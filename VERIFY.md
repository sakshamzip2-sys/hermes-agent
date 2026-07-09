# WS-1 Verify

## Notes
`uv` is installed at `/Users/saksham/.hermes/bin/uv`, not on the default shell
PATH. A first plain `uv run pytest ...` attempt selected Python 3.13 and hit a
worktree environment bootstrap error around FastAPI/pydantic-core before tests
ran. I rebuilt the worktree venv with `uv run --python 3.11`, matching the
project's supported Python range, installed the dev pytest runner into that
venv, and ran the acceptance commands below.

## Acceptance Output

```text
$ PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/hermes_cli/test_moa_config.py -q
..........................                                               [100%]
26 passed in 0.80s
```

```text
$ PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/run_agent/test_moa_loop_mode.py -q
...........................                                              [100%]
27 passed in 2.70s
```

## Checklist
- Defaults preserve existing automatic fanout behavior: PASS.
- New schema keys normalize and flatten for callers: PASS.
- Invalid fanout/native max token values degrade with logs, not exceptions: PASS.
- Existing MoA runtime behavior suite remains green: PASS.
