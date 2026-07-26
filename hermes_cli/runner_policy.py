"""Explicit runner contract for control-plane worker dispatch.

Implements ADR 0005 D6.  Before this module the choice of worker runtime
lived in a *sentence inside a skill markdown file* -- ``eng-build/SKILL.md``
told the coordinator to type ``claude -p ...`` into a ``terminal`` call --
while the pipeline documentation declared the build stage to be Codex.  No
code layer existed that could have noticed the two disagreeing, which is
why they drifted apart and stayed apart.

The fix is structural rather than textual: provider, model alias, effort
and instruction-policy version are resolved from *versioned policy*,
recorded on the run record, and enforced at dispatch.  There is no silent
fallback anywhere in this path -- a runner that cannot be resolved or
validated blocks the dispatch instead of quietly becoming something else.
"""

from __future__ import annotations

import copy
import importlib.util
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

__all__ = [
    "PROVIDERS",
    "ENABLED_PROVIDERS",
    "PROVIDER_REQUIRED_DISTRIBUTION",
    "provider_runtime_available",
    "ENV_ALLOWLIST",
    "TRACE_ENV_PREFIXES",
    "REASONING_EFFORTS",
    "DEFAULT_POLICY",
    "PolicyError",
    "PolicyRejected",
    "ProviderNotEnabled",
    "RunnerUnavailable",
    "RunnerSpec",
    "resolve",
    "validate",
    "build_argv",
    "build_child_env",
    "declared_build_provider",
]

#: Vocabulary the policy may express.  ``codex`` is a legitimate term --
#: naming it is how the enablement decision stays explicit -- but see
#: :data:`ENABLED_PROVIDERS`.
PROVIDERS = ("claude", "codex", "custom")

#: Providers that may actually dispatch today.  ``codex`` is deliberately
#: absent: it reports no cost anywhere in this repository (so a Codex leg
#: would be *unmeasured*, not free), its auth and sandbox posture for an
#: untrusted build stage is unproven here, and the gateway is down so none
#: of it can be verified live.  Enabling it is a funded decision with its
#: own evidence, not a side effect of this change.
ENABLED_PROVIDERS = frozenset({"claude", "custom"})

#: Import name of the SDK each provider needs before it can initialize.
#: ``None`` means the provider is served by a core dependency and needs no
#: optional extra.
#:
#: This exists because "the policy enables it" and "the runtime can actually
#: start it" are different facts, and only the first one was ever checked.
#: ``claude`` resolves to hermes' ``anthropic`` provider (see the alias map in
#: ``providers.py``), which raises at agent start-up when the ``anthropic``
#: distribution is absent.  Every developer checkout installs that extra, so
#: the gap is invisible locally and total in production: the sealed release
#: venv is built from a fixed extras list.  ``tests/scripts`` asserts that list
#: covers every provider in :data:`ENABLED_PROVIDERS`, so enabling a provider
#: without shipping its SDK now fails a test instead of a production dispatch.
PROVIDER_REQUIRED_DISTRIBUTION: dict[str, Optional[str]] = {
    # `codex` is vocabulary-only today (see ENABLED_PROVIDERS); it is driven as
    # an external CLI rather than a Python SDK, so it needs no distribution.
    "codex": None,
    "claude": "anthropic",
    # OC Router is a configured OpenAI-compatible custom endpoint.  It must
    # use ``custom`` rather than ``openai-api``: the latter deliberately only
    # accepts OPENAI_API_KEY and api.openai.com, while the router endpoint and
    # its profile-scoped key live in config.yaml.
    "custom": None,
}

REASONING_EFFORTS = ("low", "medium", "high", "xhigh")

#: Versioned defaults.  Behavioural configuration, so it belongs in
#: ``config.yaml`` under ``kanban.runner_policy`` -- never in ``.env``,
#: which is for secrets only.
DEFAULT_POLICY: dict[str, Any] = {
    "version": "1",
    "instruction_policy_version": "1",
    "stages": {
        "plan": {
            "provider": "custom",
            "model_alias": "claude-opus-4-8",
            "reasoning_effort": "xhigh",
        },
        # OPERATOR DECISION 2026-07-25 (Saksham, explicit): the executor uses
        # Claude-class models through OC Router, not a direct Anthropic SDK
        # and not Codex. This resolves the long-standing mismatch between the
        # pipeline document and the runtime transport. `eng-pipeline/SKILL.md`
        # is updated to match, and a test asserts the two agree.
        #
        # Consequence accepted with the decision: build and assurance now
        # share a provider. Independence is preserved by *fresh contexts and
        # separate sessions* (enforced in `assurance.py`), not by provider
        # diversity. `codex` remains valid policy vocabulary so the decision
        # stays reversible without a code change.
        "build": {
            "provider": "custom",
            "model_alias": "claude-opus-4-8",
            "reasoning_effort": "xhigh",
        },
        "assurance_review": {
            "provider": "custom",
            "model_alias": "claude-opus-4-8",
            "reasoning_effort": "high",
        },
        "assurance_security": {
            "provider": "custom",
            "model_alias": "claude-opus-4-8",
            "reasoning_effort": "xhigh",
        },
        "eval": {
            "provider": "custom",
            "model_alias": "claude-sonnet-5",
            "reasoning_effort": "xhigh",
        },
        "monitor": {
            "provider": "custom",
            "model_alias": "claude-sonnet-5",
            "reasoning_effort": "medium",
        },
    },
}


class PolicyError(Exception):
    """Base class for runner-policy failures."""


class PolicyRejected(PolicyError):
    """The requested runner is not what policy authorizes for this stage."""


class ProviderNotEnabled(PolicyRejected):
    """A vocabulary-valid provider that is not yet approved for dispatch."""


class RunnerUnavailable(PolicyError):
    """The runner could not be validated, so dispatch must not proceed."""


@dataclass(frozen=True)
class RunnerSpec:
    """The resolved, recordable identity of a worker runtime."""

    stage: str
    provider: str
    model_alias: str
    reasoning_effort: str
    instruction_policy_version: str
    policy_version: str
    external_session_id: Optional[str] = None

    def as_run_record_runner(self) -> dict[str, Any]:
        """Shape stored in ``task_runs.runner`` by the run ledger."""
        return {
            "provider": self.provider,
            "model_alias": self.model_alias,
            "reasoning_effort": self.reasoning_effort,
            "instruction_policy_version": self.instruction_policy_version,
            "external_session_id": self.external_session_id,
        }


def resolve(
    policy: Optional[Mapping[str, Any]],
    stage: str,
    *,
    requested_provider: Optional[str] = None,
) -> RunnerSpec:
    """Resolve *stage* to a runner, or refuse.

    ``requested_provider`` lets a caller state what it believes it is
    dispatching.  A disagreement with policy is an error, never a
    negotiation -- that disagreement is precisely the defect this module
    exists to make impossible.
    """
    effective = copy.deepcopy(dict(policy)) if policy else copy.deepcopy(DEFAULT_POLICY)
    # A configured policy REPLACES the defaults; it does not merge with them.
    # That is deliberate -- a half-specified policy silently inheriting stage
    # models is exactly the invisible drift this module exists to prevent. But
    # the natural operator action is "add approved_aliases to config", and doing
    # only that would disable every stage while reporting the misleading
    # "policy defines no stage 'plan'". Name the real cause instead.
    if policy and "stages" not in effective:
        raise PolicyRejected(
            "configured runner policy has no 'stages' key. A configured policy "
            "replaces the built-in defaults rather than merging with them, so a "
            "config supplying only 'approved_aliases' disables every stage. "
            "Restate the full stages map alongside it."
        )
    stages = effective.get("stages") or {}
    entry = stages.get(stage)
    if not isinstance(entry, Mapping):
        raise PolicyRejected(
            f"runner policy defines no stage {stage!r}; refusing to dispatch"
        )

    provider = entry.get("provider")
    if provider not in PROVIDERS:
        raise PolicyRejected(
            f"stage {stage!r} names provider {provider!r}, which is not in {PROVIDERS}"
        )
    if requested_provider is not None and requested_provider != provider:
        raise PolicyRejected(
            f"stage {stage!r} is policy-bound to provider {provider!r}; "
            f"requested {requested_provider!r}. No fallback is applied."
        )
    if provider not in ENABLED_PROVIDERS:
        raise ProviderNotEnabled(
            f"provider {provider!r} is valid policy vocabulary but not enabled for "
            f"dispatch. Enabling it requires evidence for auth posture, sandbox "
            f"posture and cost telemetry; see ADR 0005 D6."
        )

    model_alias = entry.get("model_alias")
    if not model_alias:
        raise PolicyRejected(f"stage {stage!r} has no model_alias")

    # Required, not defaulted. A typo'd or omitted key silently becoming
    # "medium at policy version 1" would be a silent fallback in the module
    # whose entire thesis is that there are none -- and the run record
    # would then attest to a fabricated policy version.
    effort = entry.get("reasoning_effort")
    if effort not in REASONING_EFFORTS:
        raise PolicyRejected(
            f"stage {stage!r} names reasoning_effort {effort!r}, "
            f"which is not in {REASONING_EFFORTS}"
        )
    instruction_version = effective.get("instruction_policy_version")
    if not instruction_version:
        raise PolicyRejected("runner policy has no instruction_policy_version")
    policy_version = effective.get("version")
    if not policy_version:
        raise PolicyRejected("runner policy has no version")

    return RunnerSpec(
        stage=stage,
        provider=provider,
        model_alias=model_alias,
        reasoning_effort=effort,
        instruction_policy_version=str(instruction_version),
        policy_version=str(policy_version),
    )


#: Injected by whatever can actually talk to OC Router.  Left ``None`` on
#: purpose: there is no unchecked fallback, so an unconfigured validator
#: blocks dispatch rather than waving it through.
#: Passed explicitly at every call site.  There is deliberately **no**
#: module-global validator and no public setter: process-global mutable
#: state with a setter makes the fail-closed property only as strong as
#: the weakest importer in the process -- any plugin, skill-loaded module,
#: or test that forgot to restore could install ``lambda s: True`` and
#: every later dispatch would pass unverified.
AliasValidator = Callable[[RunnerSpec], bool]


def provider_runtime_available(provider: str) -> bool:
    """True when the SDK ``provider`` needs in order to start is importable.

    A pure importability probe -- it never imports the module, so it costs
    nothing and cannot execute third-party code at dispatch time.  An unknown
    provider returns ``False``: a provider nobody described the requirements
    for is not one to gamble a dispatch on.
    """
    if provider not in PROVIDER_REQUIRED_DISTRIBUTION:
        return False
    distribution = PROVIDER_REQUIRED_DISTRIBUTION[provider]
    if distribution is None:
        return True
    try:
        return importlib.util.find_spec(distribution) is not None
    except (ImportError, ValueError):
        # A namespace package with a broken parent raises rather than
        # returning None. Unimportable is unavailable.
        return False


def validate(spec: RunnerSpec, *, validator: Optional[AliasValidator] = None) -> RunnerSpec:
    """Verify the model alias, or block the dispatch.

    Fail-closed by construction.  OC Router alias verification is an
    external dependency this program does not own; until it is wired in,
    an unconfigured validator is an explicit blocker rather than an
    implicit "assume it's fine".
    """
    active = validator
    if active is None:
        raise RunnerUnavailable(
            "no model-alias validator is configured; refusing to dispatch "
            f"{spec.provider}/{spec.model_alias} unverified (fail-closed)"
        )
    try:
        ok = active(spec)
    except Exception as exc:  # a validator that errors is a failed validation
        raise RunnerUnavailable(
            f"model-alias validation errored for {spec.model_alias!r}: {exc}"
        ) from exc
    if not ok:
        raise RunnerUnavailable(
            f"model alias {spec.model_alias!r} is not verified for provider "
            f"{spec.provider!r}; refusing to dispatch"
        )
    return spec


def build_argv(
    spec: RunnerSpec,
    *,
    hermes_argv: Sequence[str],
    profile: str,
    task_id: str,
    skills: Iterable[str] = (),
    toolsets: Iterable[str] = (),
    goal_mode: bool = False,
) -> list[str]:
    """Assemble the worker command **from the resolved policy**.

    Mirrors the existing dispatcher assembly so behaviour is unchanged for
    the default policy, with one difference that is the entire point: the
    model and provider come from ``spec``, not from a literal.  Change the
    policy and the argv changes.
    """
    argv = [*hermes_argv, "-p", profile, "--cli", "--accept-hooks"]
    for skill in skills:
        argv.extend(["--skills", skill])
    argv.extend(["-m", spec.model_alias])
    argv.extend(["--provider", spec.provider])
    # Hermes has no per-invocation reasoning-effort CLI flag. Passing an
    # invented flag causes argparse to treat the effort as a command and the
    # worker exits before it can contact the provider. The profile config is
    # the runtime source of reasoning effort; the policy value remains in the
    # signed run record for admission and audit.
    toolset_list = list(toolsets)
    if toolset_list:
        argv.extend(["--toolsets", ",".join(toolset_list)])
    argv.extend(["chat", "-q", f"work kanban task {task_id}"])
    if goal_mode:
        argv.append("-Q")
    return argv


#: The worker environment is an **allowlist**, not a denylist.  A denylist
#: over an environment you do not control cannot be made complete: the
#: regex below correctly catches ``ANTHROPIC_API_KEY`` and
#: ``OC_REVIEW_ATTESTATION_KEY``, and silently passes
#: ``GOOGLE_CHAT_SERVICE_ACCOUNT_JSON`` (a GCP private key), ``CSC_LINK``
#: (a code-signing cert), and every ``*_WEBHOOK_URL`` (bearer credentials)
#: -- while *stripping* ``HERMES_REDACT_SECRETS``, which is a security
#: control rather than a secret.  Enumerate what a worker needs instead.
ENV_ALLOWLIST = frozenset(
    {
        "PATH", "HOME", "USER", "LOGNAME", "SHELL", "PWD", "TMPDIR",
        "LANG", "LC_ALL", "TZ", "TERM",
        "PYTHONHASHSEED", "PYTHONDONTWRITEBYTECODE", "PYTHONNOUSERSITE",
        "HERMES_HOME", "HERMES_HOME_MODE", "HERMES_PROFILE", "HERMES_TENANT",
        "HERMES_SESSION_ID", "HERMES_REDACT_SECRETS",
        "TERMINAL_CWD", "TERMINAL_TIMEOUT", "TERMINAL_MAX_FOREGROUND_TIMEOUT",
    }
)

#: Operational namespaces a worker legitimately needs in bulk.
ENV_ALLOWLIST_PREFIXES = ("HERMES_KANBAN_", "XDG_")

#: The only namespaces a trace hook may write into.
TRACE_ENV_PREFIXES = ("TRACEPARENT", "TRACESTATE", "OTEL_", "HERMES_TRACE_")

#: Segment-matched rather than substring-matched.  A plain substring list
#: missed ``OC_REVIEW_ATTESTATION_KEY`` -- the HMAC secret over review and
#: security receipts -- because it matched only ``api_key``/``private_key``
#: and not a bare ``_KEY`` suffix.  A build worker holding that key could
#: forge its own assurance receipts, which defeats the gate entirely.
#: Segment anchoring keeps the pattern broad without swallowing benign
#: names like ``KEYBOARD_LAYOUT`` or ``OAUTH_ISSUER``.
_SECRET_ENV_RE = re.compile(
    r"(?i)(?:^|[_-])("
    r"api[_-]?key|private[_-]?key|keys?|"
    r"secrets?|tokens?|password|passwd|"
    r"credentials?|authorization|bearer|"
    r"attestation|signature|passphrase"
    r")(?:$|[_-])"
)


def build_child_env(
    parent_env: Mapping[str, str],
    *,
    run_record: Optional[Mapping[str, Any]] = None,
    traceparent_hooks: Iterable[Callable[[Mapping[str, Any]], Mapping[str, str]]] = (),
    granted_secret_keys: Iterable[str] = (),
) -> dict[str, str]:
    """Build the worker environment.

    Two behaviours worth calling out:

    * **Secret narrowing.** The existing dispatcher inherits the parent
      environment wholesale (``env = dict(os.environ)``).  Here anything
      secret-shaped is dropped unless the policy explicitly grants that
      key, so a worker receives credentials by grant rather than by
      accident.
    * **Trace propagation is best-effort.** Tracing supplies a pure
      ``(run_record) -> {env: value}`` hook that this function merges in.
      A hook that raises is contained: telemetry must never become an
      availability dependency of dispatch.
    """
    granted = {str(key) for key in granted_secret_keys}
    env: dict[str, str] = {}
    for key, value in parent_env.items():
        if key in granted:
            env[key] = value
            continue
        if key in ENV_ALLOWLIST:
            env[key] = value
        elif any(key.startswith(prefix) for prefix in ENV_ALLOWLIST_PREFIXES):
            if not _SECRET_ENV_RE.search(key):
                env[key] = value
    for hook in traceparent_hooks:
        try:
            injected = hook(dict(run_record or {}))
        except Exception:
            continue  # diagnostic telemetry, never a dispatch blocker
        if not isinstance(injected, Mapping):
            continue
        for key, value in injected.items():
            name = str(key)
            # A hook is best-effort telemetry. Letting it write arbitrary
            # names would hand it PATH, LD_PRELOAD, PYTHONPATH -- total
            # control of the child's execution environment -- and let it
            # re-add a credential the filter just stripped.
            if not any(name.startswith(p) for p in TRACE_ENV_PREFIXES):
                continue
            if _SECRET_ENV_RE.search(name):
                continue
            env[name] = str(value)
    return env


_BUILD_BULLET_RE = re.compile(
    r"^-\s+\*\*build\*\*.*?:\s*(?P<declaration>.+?)(?:\n|$)",
    re.MULTILINE | re.DOTALL,
)


def declared_build_provider(skill_text: str) -> Optional[str]:
    """Extract the build-stage runtime declared in ``eng-pipeline/SKILL.md``.

    Used by a test to assert that the declared contract and the enforced
    policy agree.  Returns ``None`` when the bullet cannot be found, which
    the test treats as a failure rather than a pass.
    """
    match = _BUILD_BULLET_RE.search(skill_text)
    if match is None:
        return None
    declaration = match.group("declaration")
    lowered = declaration.lower()
    if "codex" in lowered:
        return "codex"
    if "custom" in lowered or "oc router" in lowered:
        return "custom"
    if "claude" in lowered:
        return "claude"
    return None
