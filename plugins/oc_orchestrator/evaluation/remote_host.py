"""Scoped platform lease plus SSH execution for exact-candidate evaluations."""

from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .core import (
    AcquisitionRejected,
    CandidateIdentity,
    CleanupReceipt,
    EvaluationRequest,
    HostExecution,
    HostLease,
    redact_evaluation_text,
)


_REMOTE_SUITES = {"opencomputer.release", "opencomputer.engineering", "opencomputer.evaluator"}
_DEFAULT_OPERATOR_ROOT = Path(__file__).resolve().parents[3]
_SSH_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,30}$")
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_OUTPUT_BYTES = 2 * 1024 * 1024
_SSH_HOST_KEY_RE = re.compile(r"^ssh-ed25519 [A-Za-z0-9+/]+={0,2}(?: [^\r\n]+)?$")
_IDENTITY_RE = re.compile(
    r"(?m)^OC_EVAL_IDENTITY ([a-f0-9]{40}) ([a-f0-9]{40}) ([a-f0-9]{64})$"
)
_OPERATOR_SHA_RE = re.compile(r"(?m)^OC_OPERATOR_HARNESS_SHA256 ([a-f0-9]{64})$")
_TRUSTED_GIT_OPTIONS = (
    "--no-replace-objects",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Keep scoped platform bearer credentials on their original request."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


class _NoProxyHandler(urllib.request.ProxyHandler):
    """Explicit direct-connection handler retained in the opener chain."""

    def __init__(self) -> None:
        super().__init__({})

    def http_open(self, request):  # noqa: ANN001
        return None

    def https_open(self, request):  # noqa: ANN001
        return None


_PLATFORM_OPENER = urllib.request.build_opener(
    _NoProxyHandler(),
    _NoRedirectHandler(),
)

_TRUSTED_GIT_SHELL = r"""
git_trusted() {
  /usr/bin/env -i \
    PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    GIT_CONFIG_GLOBAL=/dev/null \
    GIT_CONFIG_SYSTEM=/dev/null \
    GIT_NO_REPLACE_OBJECTS=1 \
    GIT_OPTIONAL_LOCKS=0 \
    /usr/bin/git --no-replace-objects \
      -c core.hooksPath=/dev/null \
      -c core.fsmonitor=false "$@"
}
"""

_REMOTE_SETUP_SCRIPT = _TRUSTED_GIT_SHELL + r"""
set -eu
root=$1
bundle_sha=$2
commit_sha=$3
tree_sha=$4
base_sha=$5
operator_sha=$6
umask 077
bundle="$root/candidate.bundle"
operator_tar="$root/operator.tar"
checkout="$root/candidate"
operator="$root/operator"

actual_bundle=$(sha256sum "$bundle" | awk '{print $1}') || exit 90
[ "$actual_bundle" = "$bundle_sha" ] || { echo "bundle digest mismatch"; exit 90; }
actual_operator=$(sha256sum "$operator_tar" | awk '{print $1}') || exit 90
[ "$actual_operator" = "$operator_sha" ] || { echo "operator harness digest mismatch"; exit 90; }

git_trusted clone --no-checkout "$bundle" "$checkout" >/dev/null 2>&1 || exit 90
git_trusted -C "$checkout" checkout --detach "$commit_sha" >/dev/null 2>&1 || exit 90
actual_commit=$(git_trusted -C "$checkout" rev-parse HEAD) || exit 90
actual_tree=$(git_trusted -C "$checkout" rev-parse 'HEAD^{tree}') || exit 90
[ "$actual_commit" = "$commit_sha" ] || { echo "commit mismatch"; exit 90; }
[ "$actual_tree" = "$tree_sha" ] || { echo "tree mismatch"; exit 90; }
git_trusted -C "$checkout" merge-base --is-ancestor "$base_sha" "$actual_commit" || exit 90

[ -x /opt/opencomputer-eval/.venv/bin/python ] || {
  echo "eval image is missing the fixed operator venv"
  exit 90
}
mkdir -m 700 "$operator" || exit 90
tar -xf "$operator_tar" -C "$operator" || exit 90
[ -f "$operator/pyproject.toml" ] || { echo "operator harness missing pyproject"; exit 90; }
ln -s /opt/opencomputer-eval/.venv "$checkout/.venv" || exit 90
printf 'OC_OPERATOR_HARNESS_SHA256 %s\n' "$actual_operator"
printf 'OC_EVAL_IDENTITY %s %s %s\n' "$actual_commit" "$actual_tree" "$actual_bundle"
"""

_REMOTE_SUITE_SCRIPT = _TRUSTED_GIT_SHELL + r"""
set -eu
root=$1
base_sha=$2
commit_sha=$3
suite=$4
operator_sha=$5
checkout="$root/candidate"
operator="$root/operator"
cd "$checkout" || exit 90
ulimit -c 0
ulimit -f 524288
ulimit -n 1024
ulimit -u 512 2>/dev/null || true
ulimit -v 4194304 2>/dev/null || true
final_rc=0

record_rc() {
  rc=$1
  if [ "$rc" -ne 0 ] && [ "$final_rc" -eq 0 ]; then
    final_rc=$rc
  fi
}

run_and_record() {
  set +e
  "$@"
  rc=$?
  set -e
  record_rc "$rc"
}

verify_checkout_clean() {
  actual_commit=$(git_trusted -C "$checkout" rev-parse HEAD) || return 90
  actual_tree=$(git_trusted -C "$checkout" rev-parse 'HEAD^{tree}') || return 90
  [ "$actual_commit" = "$commit_sha" ] || return 90
  expected_tree=$(git_trusted -C "$checkout" rev-parse "$commit_sha^{tree}") || return 90
  [ "$actual_tree" = "$expected_tree" ] || return 90
  [ -z "$(git_trusted -C "$checkout" status --porcelain=v1 --untracked-files=all)" ] || return 90
}

# Candidate-executing remote checks are delegated to a root-owned image component.
# The SSH shell never treats candidate stdout, pytest output, or an in-repo helper as
# trusted evidence. The image gate must isolate the candidate, run the committed
# operator harness including behavioral smoke, and emit exactly one parent-owned receipt.
run_trusted_operator_gate() {
  label=$1
  runner=/opt/opencomputer-eval/bin/oc-eval-gate
  if [ ! -f "$runner" ] || [ -L "$runner" ]; then
    echo "OC_EVAL_TRUSTED_GATE_UNAVAILABLE $label"
    return 91
  fi
  owner=$(stat -c '%u' "$runner" 2>/dev/null || echo invalid)
  mode=$(stat -c '%a' "$runner" 2>/dev/null || echo invalid)
  if [ "$owner" != 0 ] || [ "$mode" != 555 ]; then
    echo "OC_EVAL_TRUSTED_GATE_UNSAFE $label"
    return 91
  fi
  verify_checkout_clean || return 90
  set +e
  gate_output=$(
    "$runner" \
      --checkout "$checkout" \
      --operator "$operator" \
      --operator-sha256 "$operator_sha" \
      --suite "$label" \
      --behavioral 2>&1
  )
  rc=$?
  set -e
  printf '%s\n' "$gate_output"
  [ "$rc" -eq 0 ] || return "$rc"
  receipt="OC_EVAL_TRUSTED_GATE $label $operator_sha PASS"
  [ "$(printf '%s\n' "$gate_output" | grep -Fxc "$receipt")" -eq 1 ] || return 90
  verify_checkout_clean || return 90
  return 0
}

# Candidate-owned pytest code can forge or suppress its own in-process evidence.
# Keep changed tests visible but do not execute them; this is a named evidence
# gap rather than an operator-check failure.
run_candidate_tests() {
  changed=$(git_trusted -C "$checkout" diff --name-only "$base_sha" "$commit_sha" -- 'tests/' \
    | grep -E '(^|/)(test_[^/]*|[^/]*_test)\.py$' || true)
  [ -z "$changed" ] && return 0
  echo "## candidate-tests"
  # shellcheck disable=SC2086
  for rel in $changed; do
    printf '%s\n' "$checkout/$rel"
  done
  echo "OC_EVAL_CANDIDATE_TESTS_UNTRUSTED PASS-WITH-NAMED-GAPS candidate-owned tests were not executed and do not count as trusted evidence; run a trusted external evaluator or operator-authored tests"
  return 0
}

case "$suite" in
  opencomputer.release)
    run_and_record run_trusted_operator_gate opencomputer.release
    echo "## ruff"
    run_and_record /opt/opencomputer-eval/.venv/bin/ruff check --no-cache --config "$operator/pyproject.toml" "$checkout"
    run_and_record run_candidate_tests
    ;;
  opencomputer.engineering)
    run_and_record run_trusted_operator_gate opencomputer.engineering
    echo "## ruff"
    run_and_record /opt/opencomputer-eval/.venv/bin/ruff check --no-cache --config "$operator/pyproject.toml" "$checkout"
    run_and_record run_candidate_tests
    ;;
  opencomputer.evaluator)
    run_and_record run_trusted_operator_gate opencomputer.evaluator
    echo "## ruff"
    run_and_record /opt/opencomputer-eval/.venv/bin/ruff check --no-cache --config "$operator/pyproject.toml" \
      "$checkout/plugins/oc_orchestrator/evaluation" "$checkout/scripts"
    run_and_record run_candidate_tests
    ;;
  *)
    echo "suite is not allowlisted"
    exit 90
    ;;
esac
exit "$final_rc"
"""


class PlatformHttpError(AcquisitionRejected):
    """A definitive platform HTTP rejection.

    Subclasses ``AcquisitionRejected`` so that when it escapes ``acquire`` the
    evaluator treats it as a lease-free rejection and blocks WITHOUT a
    destructive cleanup. ``acquire`` only ever lets a 4xx (e.g. 409 conflict)
    propagate; ambiguous provider failures are converted into a pending lease
    that stays on the verified recovery path instead of raising.
    """

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class _RemoteSession:
    run_id: str
    expected_candidate_sha: str
    expected_candidate_digest: str
    cleanup_claim: dict[str, str]
    temp_root: Path
    known_hosts: Path
    bundle_path: Path
    artifact_path: Path
    operator_path: Path
    operator_sha256: str
    lease_id: str | None = None
    server_id: int | None = None
    host: str | None = None
    ssh_host_public_key: str | None = None


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _git_environment() -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0",
        }
    )
    return environment


def _git_command(git_executable: str, *arguments: str) -> tuple[str, ...]:
    return (git_executable, *_TRUSTED_GIT_OPTIONS, *arguments)


def _parse_setup_identity(
    output: str,
    *,
    repository: str,
    base_sha: str,
    artifact_sha256: str,
) -> CandidateIdentity:
    matches = _IDENTITY_RE.findall(output)
    if len(matches) != 1:
        raise RuntimeError("remote setup did not emit exactly one candidate identity")
    commit_sha, tree_sha, bundle_sha256 = matches[0]
    identity = CandidateIdentity(
        repository=repository,
        base_sha=base_sha,
        commit_sha=commit_sha,
        tree_sha=tree_sha,
        bundle_sha256=bundle_sha256,
        artifact_sha256=artifact_sha256,
    )
    identity.validate()
    return identity


def _lease_request_payload(request: EvaluationRequest) -> dict[str, Any]:
    return {
        "runId": request.run_id,
        "candidateSha": request.candidate.commit_sha,
        "candidateDigest": request.candidate.digest,
        "ttlSeconds": request.policy.ttl_seconds,
        "maxCostMicros": request.policy.max_cost_micros,
    }


def _lease_request_digest(payload: dict[str, Any]) -> str:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


class PlatformSshBundleHost:
    """Acquire a policy-owned eval VM and run one fixed suite over SSH."""

    def __init__(
        self,
        *,
        api_url: str,
        api_token: str,
        ssh_key_file: Path | str,
        bundle_path: Path | str,
        artifact_path: Path | str,
        operator_root: Path | str = _DEFAULT_OPERATOR_ROOT,
        git_executable: Path | str = "git",
        ssh_executable: Path | str = "ssh",
        scp_executable: Path | str = "scp",
        ssh_user: str = "root",
    ) -> None:
        self.api_url = self._validate_api_url(api_url)
        if not api_token.strip():
            raise ValueError("the scoped eval API token is required")
        if not _SSH_USER_RE.fullmatch(ssh_user):
            raise ValueError("invalid SSH user")
        self._api_token = api_token
        self.ssh_key_file = Path(ssh_key_file).expanduser().resolve()
        self.bundle_path = Path(bundle_path).expanduser().resolve()
        self.artifact_path = Path(artifact_path).expanduser().resolve()
        self.operator_root = Path(operator_root).expanduser().resolve()
        if self.operator_root.is_symlink() or not (self.operator_root / "pyproject.toml").is_file():
            raise ValueError("operator evaluation root is missing or unsafe")
        self.git_executable = str(git_executable)
        self.ssh_executable = str(ssh_executable)
        self.scp_executable = str(scp_executable)
        self.ssh_user = ssh_user
        self._sessions: dict[str, _RemoteSession] = {}

    def cleanup_claim_for(self, request: EvaluationRequest) -> dict[str, str]:
        return {"requestDigest": _lease_request_digest(_lease_request_payload(request))}

    def acquire(self, request: EvaluationRequest) -> HostLease:
        self._validate_inputs(request)
        payload = _lease_request_payload(request)
        session = self._new_session(request, self.cleanup_claim_for(request))

        try:
            record = self._request_json("POST", "/v1/eval-leases", payload)
        except PlatformHttpError as exc:
            if exc.status in {400, 401, 403, 409}:
                shutil.rmtree(session.temp_root, ignore_errors=True)
                raise
            lease = HostLease(
                id=request.run_id,
                host="pending",
                cleanup_claim=self._session_cleanup_claim(session),
            )
            self._sessions[lease.id] = session
            return lease
        except Exception:
            lease = HostLease(
                id=request.run_id,
                host="pending",
                cleanup_claim=self._session_cleanup_claim(session),
            )
            self._sessions[lease.id] = session
            return lease

        try:
            self._apply_record(session, record)
        except PlatformHttpError:
            shutil.rmtree(session.temp_root, ignore_errors=True)
            raise
        except Exception:
            lease_id = record.get("id")
            if not isinstance(lease_id, str) or not lease_id:
                lease_id = request.run_id
            lease = HostLease(
                id=lease_id,
                host="pending",
                cleanup_claim=self._session_cleanup_claim(session),
            )
            self._sessions[lease.id] = session
            return lease
        lease_id = record.get("id")
        if not isinstance(lease_id, str) or not lease_id:
            lease_id = request.run_id
        lease = HostLease(
            id=lease_id,
            host=session.host or "pending",
            cleanup_claim=self._session_cleanup_claim(session),
        )
        self._sessions[lease.id] = session
        return lease

    def execute(self, lease: HostLease, request: EvaluationRequest) -> HostExecution:
        session = self._sessions.get(lease.id)
        if session is None:
            raise RuntimeError("unknown platform evaluation lease")
        if request.suite not in _REMOTE_SUITES:
            raise ValueError(f"suite {request.suite!r} is not allowlisted")
        self._ensure_active(session, request)
        self._wait_for_ssh(session)
        self._upload_candidate(session)
        observed = self._run_remote_setup(session, request)
        if observed != request.candidate:
            raise RuntimeError("remote setup observed a different candidate identity")
        return_code, output = self._run_remote_suite(session, request)
        if return_code == 255:
            raise RuntimeError("remote SSH transport failed")
        return HostExecution(
            candidate_digest=observed.digest,
            command_exit_codes=(return_code,),
            output=f"OC_OPERATOR_HARNESS_SHA256 {session.operator_sha256}\n{output}",
        )

    def release(self, lease: HostLease) -> CleanupReceipt:
        session = self._sessions.pop(lease.id, None)
        if session is None:
            return CleanupReceipt(
                attempted=False,
                confirmed_absent=False,
                detail="platform lease identity was not found",
            )
        try:
            record = self._request_json(
                "POST",
                f"/v1/eval-leases/{urllib.parse.quote(session.run_id, safe='')}/destroy",
                self._session_cleanup_claim(session),
            )
            return self._cleanup_receipt(
                record,
                run_id=session.run_id,
                candidate_sha=session.expected_candidate_sha,
                candidate_digest=session.expected_candidate_digest,
                request_digest=session.cleanup_claim["requestDigest"],
                lease_id=session.lease_id,
                server_id=session.server_id,
            )
        finally:
            shutil.rmtree(session.temp_root, ignore_errors=True)

    def recover(
        self,
        request: EvaluationRequest,
        cleanup_claim: dict[str, str] | None = None,
    ) -> CleanupReceipt:
        claim = self._validated_cleanup_claim(request, cleanup_claim)
        record = self._request_json(
            "POST",
            f"/v1/eval-leases/{urllib.parse.quote(request.run_id, safe='')}/destroy",
            claim,
        )
        return self._cleanup_receipt(
            record,
            run_id=request.run_id,
            candidate_sha=request.candidate.commit_sha,
            candidate_digest=request.candidate.digest,
            request_digest=claim["requestDigest"],
            lease_id=None,
            server_id=None,
        )

    @staticmethod
    def _session_cleanup_claim(session: _RemoteSession) -> dict[str, str]:
        claim = dict(session.cleanup_claim)
        if session.lease_id is not None:
            claim["leaseId"] = session.lease_id
        return claim

    def _validated_cleanup_claim(
        self,
        request: EvaluationRequest,
        cleanup_claim: dict[str, str] | None,
    ) -> dict[str, str]:
        expected = self.cleanup_claim_for(request)
        if cleanup_claim is None:
            return expected
        claim = dict(cleanup_claim)
        if set(claim) - {"requestDigest", "leaseId"}:
            raise ValueError("cleanup claim contains unsupported fields")
        if claim.get("requestDigest") != expected["requestDigest"]:
            raise ValueError("cleanup claim does not match the eval lease request")
        lease_id = claim.get("leaseId")
        if lease_id is not None and not lease_id:
            raise ValueError("cleanup claim lease id is invalid")
        return claim

    @staticmethod
    def _cleanup_receipt(
        record: dict[str, Any],
        *,
        run_id: str,
        candidate_sha: str,
        candidate_digest: str,
        request_digest: str,
        lease_id: str | None,
        server_id: int | None,
    ) -> CleanupReceipt:
        state = record.get("state")
        confirmation = record.get("cleanupConfirmedAt")
        if state == "absent":
            if (
                record.get("runId") != run_id
                or record.get("requestDigest") != request_digest
                or not isinstance(confirmation, str)
                or not confirmation
            ):
                raise RuntimeError("cleanup response did not match the exact eval lease")
            return CleanupReceipt(
                attempted=True,
                confirmed_absent=True,
                detail="provider absence confirmed",
            )
        if (
            record.get("runId") != run_id
            or record.get("candidateSha") != candidate_sha
            or record.get("candidateDigest") != candidate_digest
            or (lease_id is not None and record.get("id") != lease_id)
            or (server_id is not None and record.get("serverID") != server_id)
        ):
            raise RuntimeError("cleanup response did not match the exact eval lease")
        confirmed = state == "destroyed" and isinstance(confirmation, str) and bool(confirmation)
        return CleanupReceipt(
            attempted=True,
            confirmed_absent=confirmed,
            detail=(
                "provider absence confirmed"
                if confirmed
                else f"platform lease state: {state or 'unknown'}"
            ),
        )

    def _new_session(
        self,
        request: EvaluationRequest,
        cleanup_claim: dict[str, str],
    ) -> _RemoteSession:
        temp_root = Path(tempfile.mkdtemp(prefix=f"oc-eval-ssh-{request.run_id}-"))
        os.chmod(temp_root, 0o700)
        known_hosts = temp_root / "known_hosts"
        known_hosts.touch(mode=0o600)
        bundle_path = temp_root / "candidate.bundle"
        artifact_path = temp_root / "candidate.tar"
        operator_path = temp_root / "operator.tar"
        try:
            shutil.copyfile(self.bundle_path, bundle_path)
            shutil.copyfile(self.artifact_path, artifact_path)
            self._write_operator_archive(operator_path)
            bundle_path.chmod(0o600)
            artifact_path.chmod(0o600)
            operator_path.chmod(0o600)
            operator_sha256 = _file_sha256(operator_path)
            if _file_sha256(bundle_path) != request.candidate.bundle_sha256:
                raise ValueError("copied candidate bundle digest does not match the request")
            if _file_sha256(artifact_path) != request.candidate.artifact_sha256:
                raise ValueError("copied candidate artifact digest does not match the request")
            return _RemoteSession(
                run_id=request.run_id,
                expected_candidate_sha=request.candidate.commit_sha,
                expected_candidate_digest=request.candidate.digest,
                cleanup_claim=cleanup_claim,
                temp_root=temp_root,
                known_hosts=known_hosts,
                bundle_path=bundle_path,
                artifact_path=artifact_path,
                operator_path=operator_path,
                operator_sha256=operator_sha256,
            )
        except BaseException:
            shutil.rmtree(temp_root, ignore_errors=True)
            raise

    def _validate_inputs(self, request: EvaluationRequest) -> None:
        if request.policy.environment != "hetzner":
            raise ValueError("platform SSH host requires the hetzner environment")
        if not self.bundle_path.is_file():
            raise ValueError("candidate bundle does not exist")
        if not self.artifact_path.is_file():
            raise ValueError("candidate artifact does not exist")
        if not self.ssh_key_file.is_file():
            raise ValueError("eval SSH key does not exist")
        if self.ssh_key_file.stat().st_mode & 0o077:
            raise ValueError("eval SSH key must not be group/world accessible")
        if _file_sha256(self.bundle_path) != request.candidate.bundle_sha256:
            raise ValueError("candidate bundle digest does not match the request")
        if _file_sha256(self.artifact_path) != request.candidate.artifact_sha256:
            raise ValueError("candidate artifact digest does not match the request")

    def _ensure_active(self, session: _RemoteSession, request: EvaluationRequest) -> None:
        if session.host is not None:
            return
        deadline = time.monotonic() + min(180, request.policy.ttl_seconds / 2)
        path = f"/v1/eval-leases/{urllib.parse.quote(session.run_id, safe='')}"
        while time.monotonic() < deadline:
            record = self._request_json("GET", path)
            self._apply_record(session, record)
            if session.host is not None:
                return
            if record.get("state") in {"cleanup_pending", "destroyed"}:
                raise RuntimeError("platform lease became unavailable before execution")
            time.sleep(2)
        raise RuntimeError("platform lease did not become active before the readiness deadline")

    @staticmethod
    def _apply_record(session: _RemoteSession, record: dict[str, Any]) -> None:
        if (
            record.get("runId") != session.run_id
            or record.get("candidateSha") != session.expected_candidate_sha
            or record.get("candidateDigest") != session.expected_candidate_digest
        ):
            raise PlatformHttpError(409, "platform lease binding mismatch")
        lease_id = record.get("id")
        if not isinstance(lease_id, str) or not lease_id:
            raise RuntimeError("platform returned an invalid eval lease identity")
        if session.lease_id is not None and session.lease_id != lease_id:
            raise PlatformHttpError(409, "platform lease identity changed")
        session.lease_id = lease_id
        if record.get("state") != "active":
            return
        host = record.get("host")
        server_id = record.get("serverID")
        try:
            address = ipaddress.ip_address(host)
        except ValueError as exc:
            raise RuntimeError("platform returned an invalid eval host address") from exc
        if not address.is_global or not isinstance(server_id, int) or server_id <= 0:
            raise RuntimeError("platform returned an unsafe eval host identity")
        host_key = record.get("sshHostPublicKey")
        if not isinstance(host_key, str) or not _SSH_HOST_KEY_RE.fullmatch(host_key):
            raise RuntimeError("platform returned an invalid eval SSH host key")
        try:
            base64.b64decode(host_key.split()[1], validate=True)
        except (ValueError, binascii.Error) as exc:
            raise RuntimeError("platform returned an invalid eval SSH host key") from exc
        session.known_hosts.write_text(
            f"{address} {host_key}\n[{address}]:22 {host_key}\n",
            encoding="utf-8",
        )
        session.known_hosts.chmod(0o600)
        session.ssh_host_public_key = host_key
        session.server_id = server_id
        session.host = str(address)

    def _wait_for_ssh(self, session: _RemoteSession) -> None:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            result = subprocess.run(
                (*self._ssh_base(session), self._target(session), "true"),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            if result.returncode == 0:
                return
            time.sleep(2)
        raise RuntimeError("eval host SSH did not become ready")

    def _upload_candidate(self, session: _RemoteSession) -> None:
        remote_root = self._remote_root(session)
        mkdir = subprocess.run(
            (*self._ssh_base(session), self._target(session), f"install -d -m 700 -- {remote_root}"),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if mkdir.returncode != 0:
            raise RuntimeError(
                f"could not prepare eval host: {redact_evaluation_text(mkdir.stderr)}"
            )
        for source, name in ((session.bundle_path, "candidate.bundle"),):
            copy = subprocess.run(
                (
                    self.scp_executable,
                    *self._ssh_options(session),
                    str(source),
                    f"{self._target(session)}:{remote_root}/{name}",
                ),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
            if copy.returncode != 0:
                raise RuntimeError(
                    f"candidate upload failed: {redact_evaluation_text(copy.stderr)}"
                )
        copy = subprocess.run(
            (
                self.scp_executable,
                *self._ssh_options(session),
                str(session.operator_path),
                f"{self._target(session)}:{remote_root}/operator.tar",
            ),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if copy.returncode != 0:
            raise RuntimeError(
                f"operator harness upload failed: {redact_evaluation_text(copy.stderr)}"
            )

    def _run_remote_setup(
        self,
        session: _RemoteSession,
        request: EvaluationRequest,
    ) -> CandidateIdentity:
        command = (
            *self._ssh_base(session),
            self._target(session),
            "bash",
            "-s",
            "--",
            self._remote_root(session),
            request.candidate.bundle_sha256,
            request.candidate.commit_sha,
            request.candidate.tree_sha,
            request.candidate.base_sha,
            session.operator_sha256,
        )
        completed = subprocess.run(
            command,
            input=_REMOTE_SETUP_SCRIPT,
            capture_output=True,
            text=True,
            timeout=min(300, request.policy.ttl_seconds),
            check=False,
        )
        output = completed.stdout + completed.stderr
        if completed.returncode != 0:
            raise RuntimeError(f"remote candidate setup failed: {redact_evaluation_text(output)}")
        operator_match = _OPERATOR_SHA_RE.search(output)
        if operator_match is None or operator_match.group(1) != session.operator_sha256:
            raise RuntimeError("remote setup did not confirm the operator harness digest")
        return _parse_setup_identity(
            output,
            repository=request.candidate.repository,
            base_sha=request.candidate.base_sha,
            artifact_sha256=_file_sha256(session.artifact_path),
        )

    def _run_remote_suite(
        self,
        session: _RemoteSession,
        request: EvaluationRequest,
    ) -> tuple[int, str]:
        command = (
            *self._ssh_base(session),
            self._target(session),
            "bash",
            "-s",
            "--",
            self._remote_root(session),
            request.candidate.base_sha,
            request.candidate.commit_sha,
            request.suite,
            session.operator_sha256,
        )
        try:
            completed = subprocess.run(
                command,
                input=_REMOTE_SUITE_SCRIPT,
                capture_output=True,
                text=True,
                timeout=request.policy.ttl_seconds,
                check=False,
            )
            return_code = completed.returncode
            output = completed.stdout + completed.stderr
        except subprocess.TimeoutExpired as exc:
            return_code = 124
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            output = stdout + stderr + "\nEVALUATION_TIMEOUT\n"
        encoded = output.encode("utf-8", errors="replace")
        if len(encoded) > _MAX_OUTPUT_BYTES:
            encoded = encoded[-_MAX_OUTPUT_BYTES:]
            output = "[earlier output truncated]\n" + encoded.decode("utf-8", errors="replace")
        return return_code, output

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        request = urllib.request.Request(
            f"{self.api_url}{path}",
            method=method,
            data=body,
            headers={
                "Authorization": f"Bearer {self._api_token}",
                "Accept": "application/json",
                **({"Content-Type": "application/json"} if body is not None else {}),
            },
        )
        try:
            with _PLATFORM_OPENER.open(request, timeout=30) as response:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
                status = response.status
        except urllib.error.HTTPError as exc:
            raise PlatformHttpError(exc.code, f"eval platform returned HTTP {exc.code}") from None
        except urllib.error.URLError:
            raise PlatformHttpError(0, "eval platform request failed") from None
        if status < 200 or status >= 300:
            raise PlatformHttpError(status, f"eval platform returned HTTP {status}")
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise PlatformHttpError(status, "eval platform response exceeded the size limit")
        try:
            value = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise PlatformHttpError(status, "eval platform returned invalid JSON") from None
        if not isinstance(value, dict):
            raise PlatformHttpError(status, "eval platform returned a non-object response")
        return value

    def _ssh_base(self, session: _RemoteSession) -> tuple[str, ...]:
        return (self.ssh_executable, *self._ssh_options(session))

    def _ssh_options(self, session: _RemoteSession) -> tuple[str, ...]:
        return (
            "-F",
            "/dev/null",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={session.known_hosts}",
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "IdentityAgent=none",
            "-o",
            "PreferredAuthentications=publickey",
            "-o",
            "PasswordAuthentication=no",
            "-o",
            "KbdInteractiveAuthentication=no",
            "-o",
            "ConnectTimeout=10",
            "-i",
            str(self.ssh_key_file),
        )

    def _target(self, session: _RemoteSession) -> str:
        if session.host is None:
            raise RuntimeError("eval host is not active")
        return f"{self.ssh_user}@{session.host}"

    @staticmethod
    def _remote_root(session: _RemoteSession) -> str:
        return f"/tmp/oc-eval-{session.run_id}"

    @staticmethod
    def _validate_api_url(value: str) -> str:
        parsed = urllib.parse.urlsplit(value.strip())
        if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("invalid eval API URL")
        loopback = parsed.hostname == "localhost"
        try:
            loopback = loopback or ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            pass
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
            raise ValueError("eval API URL must use HTTPS unless it is loopback")
        return value.rstrip("/")

    def _write_operator_archive(self, destination: Path) -> None:
        status = subprocess.run(
            _git_command(
                self.git_executable,
                "-C",
                str(self.operator_root),
                "status",
                "--porcelain=v1",
                "-z",
            ),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=_git_environment(),
            timeout=30,
            check=False,
        )
        if status.returncode != 0:
            raise RuntimeError(
                f"operator harness status failed: {redact_evaluation_text(status.stderr.decode('utf-8', errors='replace'))}"
            )
        if status.stdout:
            raise RuntimeError("operator harness checkout must be clean before remote evaluation")
        completed = subprocess.run(
            _git_command(
                self.git_executable,
                "-C",
                str(self.operator_root),
                "archive",
                "--format=tar",
                f"--output={destination}",
                "HEAD",
            ),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=_git_environment(),
            text=True,
            timeout=120,
            check=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                f"operator harness archive failed: {redact_evaluation_text(completed.stderr)}"
            )
