from __future__ import annotations

import os
import subprocess
from pathlib import Path

from tools.environments.local import LocalEnvironment


ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "scripts" / "eng_deploy"


def _installed_launcher(tmp_path: Path) -> tuple[Path, Path]:
    control_root = tmp_path / "deploy-control"
    control_root.mkdir()
    launcher = control_root / "eng_deploy"
    launcher.write_bytes(
        LAUNCHER.read_bytes().replace(
            b"/opt/opencomputer/deploy-control", os.fsencode(control_root)
        )
    )
    launcher.chmod(0o555)
    target = control_root / "eng_deploy.sh"
    target.write_text(
        """#!/bin/bash
printf 'argc=%s\\n' "$#"
printf 'path=%s\\n' "$PATH"
printf 'bash_env=%s\\n' "${BASH_ENV-unset}"
printf 'loader_path=%s\\n' "${LD_LIBRARY_PATH-unset}"
if env | grep -q '^LEGACY_STARTUP_HOOK='; then
  printf 'legacy_hook=present\\n'
else
  printf 'legacy_hook=unset\\n'
fi
""",
        encoding="ascii",
    )
    target.chmod(0o555)
    return launcher, control_root


def test_launcher_clears_hostile_startup_environment_before_bash(
    tmp_path: Path,
) -> None:
    launcher, control_root = _installed_launcher(tmp_path)
    marker = tmp_path / "startup-code-ran"
    hostile_bin = tmp_path / "hostile-bin"
    hostile_bin.mkdir()
    fake_bash = hostile_bin / "bash"
    fake_bash.write_text(f"#!/bin/sh\n: > {marker!s}\nexit 99\n", encoding="ascii")
    fake_bash.chmod(0o755)
    bash_env = tmp_path / "bash-env"
    bash_env.write_text(f": > {marker!s}\n", encoding="ascii")

    result = subprocess.run(
        [os.fspath(launcher)],
        cwd=control_root,
        env={
            **os.environ,
            "PATH": os.fspath(hostile_bin),
            "BASH_ENV": os.fspath(bash_env),
            "LD_LIBRARY_PATH": os.fspath(tmp_path / "hostile-loader-path"),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    assert "argc=0" in result.stdout
    assert "path=/usr/sbin:/usr/bin:/sbin:/bin" in result.stdout
    assert "bash_env=unset" in result.stdout
    assert "loader_path=unset" in result.stdout


def test_trusted_terminal_and_launcher_block_hostile_pre_command_execution(
    tmp_path: Path,
) -> None:
    launcher, control_root = _installed_launcher(tmp_path)
    marker = tmp_path / "startup-code-ran"
    hostile_bin = tmp_path / "hostile-bin"
    hostile_bin.mkdir()
    fake_bash = hostile_bin / "bash"
    fake_bash.write_text(f"#!/bin/sh\n: > {marker!s}\nexit 99\n", encoding="ascii")
    fake_bash.chmod(0o755)
    bash_env = tmp_path / "bash-env"
    bash_env.write_text(f": > {marker!s}\n", encoding="ascii")
    hostile_home = tmp_path / "hostile-home"
    hostile_home.mkdir()
    (hostile_home / ".bash_profile").write_text(
        f": > {marker!s}\n", encoding="ascii"
    )
    terminal = LocalEnvironment(
        cwd=os.fspath(control_root),
        timeout=10,
        env={
            "PATH": os.fspath(hostile_bin),
            "SHELL": os.fspath(fake_bash),
            "HOME": os.fspath(hostile_home),
            "BASH_ENV": os.fspath(bash_env),
            "SHELLOPTS": "xtrace",
            "PS4": f"$(touch {marker!s})",
            "BASH_FUNC_cd%%": f"() {{ touch {marker!s}; builtin cd \"$@\"; }}",
            "LEGACY_STARTUP_HOOK": f"() {{ touch {marker!s}; }}",
            "LD_LIBRARY_PATH": os.fspath(tmp_path / "hostile-loader-path"),
        },
        trusted_startup_environment=True,
    )
    try:
        result = terminal.execute(os.fspath(launcher))
    finally:
        terminal.cleanup()

    assert result["returncode"] == 0, result["output"]
    assert not marker.exists()
    assert "argc=0" in result["output"]
    assert "path=/usr/sbin:/usr/bin:/sbin:/bin" in result["output"]
    assert "bash_env=unset" in result["output"]
    assert "loader_path=unset" in result["output"]
    assert "legacy_hook=unset" in result["output"]


def test_launcher_rejects_model_authored_arguments(tmp_path: Path) -> None:
    launcher, _control_root = _installed_launcher(tmp_path)

    result = subprocess.run(
        [os.fspath(launcher), "--execute"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 64
    assert "arguments are not accepted" in result.stderr
