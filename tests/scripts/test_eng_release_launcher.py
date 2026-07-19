from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = ROOT / "scripts" / "eng_release_manifest.py"
LAUNCHER_PATH = ROOT / "scripts" / "release" / "launch-hermes-release.sh"

SPEC = importlib.util.spec_from_file_location("eng_release_manifest", MANIFEST_PATH)
assert SPEC is not None and SPEC.loader is not None
manifest = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manifest)


def test_launcher_scrubs_runtime_injection_environment() -> None:
    text = LAUNCHER_PATH.read_text(encoding="utf-8")
    assert "PATH=/usr/sbin:/usr/bin:/sbin:/bin" in text
    for name in (
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "OPENSSL_CONF",
        "OPENSSL_MODULES",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
    ):
        assert name in text


def test_launcher_verifies_before_exec_and_refuses_tampered_runtime(tmp_path: Path) -> None:
    release_root = tmp_path / "releases"
    release = release_root / "release-test"
    (release / "bin").mkdir(parents=True)
    marker = tmp_path / "executed"
    runtime = release / "bin" / "python"
    runtime.write_text(
        f"""#!{sys.executable}
import os
import sys
from pathlib import Path

sys.path.insert(0, {str(ROOT)!r})
from tools import lazy_deps

target = Path(os.environ["HERMES_LAZY_INSTALL_TARGET"])
assert os.environ["HERMES_DISABLE_LAZY_INSTALLS"] == "1"
target.mkdir(parents=True)
(target / ".python-abi").write_text(lazy_deps._python_abi_tag(), encoding="utf-8")
package = target / "synthetic_optional_backend"
package.mkdir()
(package / "__init__.py").write_text("INSTALLED = True\\n", encoding="utf-8")
import hermes_bootstrap

assert str(target) in sys.path
assert lazy_deps._allow_lazy_installs()
Path({str(marker)!r}).write_text(str(target), encoding="utf-8")
""",
        encoding="utf-8",
    )
    runtime.chmod(0o755)
    artifact_dir = release / "artifact"
    artifact_dir.mkdir()
    artifact = artifact_dir / "candidate.whl"
    artifact.write_bytes(b"wheel")
    config = tmp_path / "config.yaml"
    config.write_text("model: pinned\n", encoding="utf-8")

    current = tmp_path / "current"
    current.symlink_to(release)
    lazy_root = tmp_path / "lazy-packages"
    trusted_uv = tmp_path / "trusted-uv"
    trusted_uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    trusted_uv.chmod(0o700)
    control_root = tmp_path / "control"
    control_root.mkdir()
    launcher = control_root / "launch-hermes-release.sh"
    verifier = control_root / "eng_release_manifest.py"
    unit = tmp_path / "systemd" / "release.conf"
    public_key = tmp_path / "public.pem"
    unit.parent.mkdir()
    unit.write_text("[Service]\nExecStart=/test-launcher\n", encoding="utf-8")
    openssl = tmp_path / "openssl"
    openssl.write_text(
        f"""#!{sys.executable}
import sys
from pathlib import Path
from cryptography.hazmat.primitives.serialization import load_pem_public_key

arguments = sys.argv[1:]
key = load_pem_public_key(Path(arguments[arguments.index("-inkey") + 1]).read_bytes())
message = Path(arguments[arguments.index("-in") + 1]).read_bytes()
signature = Path(arguments[arguments.index("-sigfile") + 1]).read_bytes()
try:
    key.verify(signature, message)
except Exception:
    raise SystemExit(1)
""",
        encoding="utf-8",
    )
    openssl.chmod(0o755)
    verifier.write_text(
        MANIFEST_PATH.read_text(encoding="utf-8").replace(
            'OPENSSL = Path("/usr/bin/openssl")',
            f"OPENSSL = Path({str(openssl)!r})",
        ),
        encoding="utf-8",
    )
    launcher_text = LAUNCHER_PATH.read_text(encoding="utf-8")
    replacements = {
        "/opt/opencomputer/hermes-releases": str(release_root),
        "/opt/opencomputer/hermes-current": str(current),
        "/opt/opencomputer/bin/eng_release_manifest.py": str(verifier),
        "/opt/opencomputer/bin/launch-hermes-release.sh": str(launcher),
        "/etc/systemd/system/hermes-gateway.service.d/50-opencomputer-release.conf": str(unit),
        "/root/.hermes/release-manifest/public-key.pem": str(public_key),
        "/var/lib/opencomputer/hermes-lazy-packages": str(lazy_root),
        "/root/.local/uv-runner/bin/uv": str(trusted_uv),
    }
    for original, replacement in replacements.items():
        launcher_text = launcher_text.replace(original, replacement)
    launcher.write_text(launcher_text, encoding="utf-8")
    launcher.chmod(0o755)
    verifier.chmod(0o444)
    unit.chmod(0o444)

    release_control = release / "control"
    release_control.mkdir()
    (release_control / launcher.name).write_bytes(launcher.read_bytes())
    (release_control / verifier.name).write_bytes(verifier.read_bytes())
    (release_control / "hermes-gateway-release.conf").write_bytes(unit.read_bytes())
    release_uv = release_control / "uv"
    release_uv.write_bytes(trusted_uv.read_bytes())
    release_uv.chmod(0o555)
    key = Ed25519PrivateKey.generate()
    private_key = tmp_path / "private.pem"
    private_key.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    public_key.write_bytes(
        key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    profile_trees: dict[str, Path] = {}
    for relative in manifest.PROFILE_TREE_KEYS:
        path = release / "profile-control" / relative
        if relative in manifest.PROFILE_RUNTIME_FILE_KEYS:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{relative}\n", encoding="utf-8")
        else:
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text(f"{relative}\n", encoding="utf-8")
        profile_trees[relative] = path
    for path in release.rglob("*"):
        if path.is_file() and not path.is_symlink():
            path.chmod(0o555 if path.stat().st_mode & 0o111 else 0o444)
    payload = manifest.create_manifest(
        release=release,
        release_tag=release.name,
        git_commit="d" * 40,
        artifact=artifact,
        launcher=launcher,
        verifier=verifier,
        unit=unit,
        runtime_configs=[config],
        profile_trees=profile_trees,
        python_version="3.11.15",
        rollback_safe=True,
        rollback_reason="launcher test",
        db_backup_ref="backup-test",
        created_at="2026-07-13T00:00:00Z",
    )
    manifest_path = release / manifest.MANIFEST_NAME
    signature_path = release / manifest.SIGNATURE_NAME
    manifest.write_manifest(manifest_path, payload)
    manifest.sign_manifest(manifest_path, signature_path, private_key)
    for path in release.rglob("*"):
        if path.is_dir():
            path.chmod(0o555)
    release.chmod(0o555)

    healthy = subprocess.run([str(launcher)], capture_output=True, text=True)
    assert healthy.returncode == 0, healthy.stderr
    expected_lazy_target = lazy_root / release.name
    assert marker.read_text(encoding="utf-8") == str(expected_lazy_target)
    assert (
        expected_lazy_target / "synthetic_optional_backend" / "__init__.py"
    ).read_text(encoding="utf-8") == "INSTALLED = True\n"
    assert not (release / "optional-package").exists()
    assert 'HERMES_LAZY_INSTALL_UV="$release/control/uv"' in launcher.read_text(
        encoding="utf-8"
    )
    assert "release-manifest: VERIFIED" in healthy.stdout

    marker.unlink()
    runtime.chmod(0o755)
    runtime.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    runtime.chmod(0o755)
    tampered = subprocess.run([str(launcher)], capture_output=True, text=True)
    assert tampered.returncode == 77
    assert "release tree digest mismatch" in tampered.stderr
    assert not marker.exists()
