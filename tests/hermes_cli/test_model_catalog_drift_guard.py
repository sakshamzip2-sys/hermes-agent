"""Drift guard for the hand-maintained model catalogs.

The backend keeps three *intentionally distinct* curated model lists, each
serving a different surface with a different shape and id format:

  * ``gateway.platforms.api_server._DEFAULT_AVAIL_MODELS`` — the live-probe
    prompt-bar picker (flat tuple of bare ids like ``claude-opus-4-8``).
  * ``hermes_cli.models._PROVIDER_MODELS`` — the ``oc model`` CLI, keyed by
    provider, provider-prefixed dotted ids (``anthropic/claude-opus-4.8``).
  * ``hermes_cli.setup._DEFAULT_PROVIDER_MODELS`` — ``oc setup`` defaults,
    keyed by a *different* provider set (copilot/gemini/vertex/...), each in
    that provider's own id format.

They are NOT duplicates and MUST NOT be merged into one source: each surface
offers a different set (Copilot serves different models than the OC router than
the picker), so a naive consolidation would change what a surface advertises.

What this guard actually protects against is the drift a hand-maintained list
is prone to: an accidental duplicate entry, or a whitespace-mangled / empty id
from a bad copy-paste. Those are always bugs regardless of the surface.

It deliberately does NOT assert that every provider list is non-empty: some
providers (e.g. ``azure-foundry``) intentionally ship an empty list because the
model is the user's own Azure deployment, entered at setup time — an empty list
there is by-design, not drift.
"""

from __future__ import annotations


def _within_list_duplicates(seq):
    seen = set()
    dupes = set()
    for item in seq:
        if item in seen:
            dupes.add(item)
        seen.add(item)
    return dupes


def test_avail_models_no_dupes_and_wellformed():
    from gateway.platforms.api_server import _DEFAULT_AVAIL_MODELS

    assert isinstance(_DEFAULT_AVAIL_MODELS, tuple)
    assert _DEFAULT_AVAIL_MODELS, "picker list must not be empty"
    assert not _within_list_duplicates(_DEFAULT_AVAIL_MODELS), (
        f"duplicate ids in _DEFAULT_AVAIL_MODELS: "
        f"{sorted(_within_list_duplicates(_DEFAULT_AVAIL_MODELS))}"
    )
    for mid in _DEFAULT_AVAIL_MODELS:
        assert isinstance(mid, str) and mid == mid.strip() and mid, (
            f"malformed model id in _DEFAULT_AVAIL_MODELS: {mid!r}"
        )


def test_provider_models_no_dupes_and_wellformed():
    from hermes_cli.models import _PROVIDER_MODELS

    assert isinstance(_PROVIDER_MODELS, dict) and _PROVIDER_MODELS
    for provider, models in _PROVIDER_MODELS.items():
        # NOTE: empty lists are allowed (e.g. azure-foundry = user's own
        # deployment). Only duplicate / malformed ids are always bugs.
        dupes = _within_list_duplicates(models)
        assert not dupes, f"duplicate ids in _PROVIDER_MODELS[{provider!r}]: {sorted(dupes)}"
        for mid in models:
            assert isinstance(mid, str) and mid == mid.strip() and mid, (
                f"malformed model id in _PROVIDER_MODELS[{provider!r}]: {mid!r}"
            )


def test_setup_default_provider_models_no_dupes_and_wellformed():
    from hermes_cli.setup import _DEFAULT_PROVIDER_MODELS

    assert isinstance(_DEFAULT_PROVIDER_MODELS, dict) and _DEFAULT_PROVIDER_MODELS
    for provider, models in _DEFAULT_PROVIDER_MODELS.items():
        # Empty lists allowed (user-deployment providers); only dupes/malformed
        # ids are always bugs.
        dupes = _within_list_duplicates(models)
        assert not dupes, (
            f"duplicate ids in _DEFAULT_PROVIDER_MODELS[{provider!r}]: {sorted(dupes)}"
        )
        for mid in models:
            assert isinstance(mid, str) and mid == mid.strip() and mid, (
                f"malformed model id in _DEFAULT_PROVIDER_MODELS[{provider!r}]: {mid!r}"
            )
