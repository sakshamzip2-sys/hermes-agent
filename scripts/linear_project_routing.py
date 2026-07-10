"""Deterministic project routing for the Open Computer Linear workspace."""

from __future__ import annotations

import re
from dataclasses import dataclass


VALID_LINEAR_PROJECTS = (
    "Workspace",
    "Open Computer",
    "Infrastructure",
    "OC Router",
)


@dataclass(frozen=True)
class LinearProjectDecision:
    project: str
    matched_by: str
    dependent_projects: tuple[str, ...] = ()


_EXPLICIT_PATH_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Workspace",
        (
            r"(?<![\w.-])workspace[\\/]",
            r"(?<![\w.-])oc-onyx(?:[\\/]|\b)",
        ),
    ),
    (
        "Infrastructure",
        (
            r"(?<![\w.-])oc-platform[\\/]",
            r"(?<![\w.-])packages[\\/]service-api[\\/]",
            r"(?<![\w.-])packages[\\/]oc-compute[\\/]",
        ),
    ),
    (
        "OC Router",
        (r"(?<![\w.-])oc-router[\\/]",),
    ),
    (
        "Open Computer",
        (
            r"(?<![\w.-])opencomputerv2[\\/]",
            r"(?<![\w.-])ui-tui[\\/]",
            r"(?<![\w.-])apps[\\/]desktop[\\/]",
        ),
    ),
)

_DOMAIN_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Workspace",
        (
            r"\bfrontend\b",
            r"\bnext(?:\.js|js)\b",
            r"\breact\b",
            r"\bdashboard\b",
            r"\bchat (?:layout|ui|interface|screen)\b",
            r"\bnovnc\b",
        ),
    ),
    (
        "Infrastructure",
        (
            r"\bservice[- ]api\b",
            r"\boc[- ]compute\b",
            r"\bvm lifecycle\b",
            r"\b(?:vm|tenant) provision",
            r"\bcloudflare\b",
            r"\bhetzner\b",
            r"\bsupabase\b",
            r"\bapp runner\b",
            r"\brazorpay\b",
            r"\bbilling\b",
        ),
    ),
    (
        "OC Router",
        (
            r"\bprovider (?:account )?pool\b",
            r"\baccount pool\b",
            r"\bprovider capacity\b",
            r"\bcapacity routing\b",
            r"\bmodel routing\b",
            r"\bprovider routing\b",
            r"\brouter (?:400|429|503)\b",
            r"\bmodel alias",
        ),
    ),
    (
        "Open Computer",
        (
            r"\bopencomputer\b",
            r"\bhermes\b",
            r"\bagent (?:runtime|state|session|orchestration)\b",
            r"\bmcp\b",
            r"\bgateway\b",
            r"\btui\b",
            r"\bdesktop\b",
            r"\boc cli\b",
        ),
    ),
)


def _ordered_matches(
    text: str,
    patterns: tuple[tuple[str, tuple[str, ...]], ...],
) -> list[str]:
    matches: list[tuple[int, int, str]] = []
    for project_order, (project, project_patterns) in enumerate(patterns):
        positions = [
            match.start()
            for pattern in project_patterns
            if (match := re.search(pattern, text, flags=re.IGNORECASE)) is not None
        ]
        if positions:
            matches.append((min(positions), project_order, project))
    matches.sort()
    return [project for _, _, project in matches]


def _normalize_override(project_override: str | None) -> str | None:
    value = str(project_override or "").strip()
    if not value or value.casefold() == "auto":
        return None
    by_name = {name.casefold(): name for name in VALID_LINEAR_PROJECTS}
    normalized = by_name.get(value.casefold())
    if normalized is None:
        valid = ", ".join(VALID_LINEAR_PROJECTS)
        raise ValueError(f"invalid Linear project {value!r}; valid Linear projects: {valid}")
    return normalized


def route_linear_project(
    text: str | None,
    *,
    project_override: str | None = None,
) -> LinearProjectDecision:
    """Route work to its primary owning project and identify dependencies."""
    source = str(text or "")
    explicit = _ordered_matches(source, _EXPLICIT_PATH_PATTERNS)
    domain = _ordered_matches(source, _DOMAIN_PATTERNS)
    detected = [*explicit, *(project for project in domain if project not in explicit)]

    override = _normalize_override(project_override)
    if override is not None:
        dependencies = tuple(project for project in detected if project != override)
        return LinearProjectDecision(override, "override", dependencies)

    if explicit:
        primary = explicit[0]
        dependencies = tuple(project for project in detected if project != primary)
        return LinearProjectDecision(primary, "explicit_path", dependencies)
    if domain:
        primary = domain[0]
        return LinearProjectDecision(
            primary,
            "domain",
            tuple(project for project in domain if project != primary),
        )
    return LinearProjectDecision("Open Computer", "fallback")
