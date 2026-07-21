"""Regression test for #34192 — Dockerfile must keep the tini compat shim
for orchestration templates that still reference /usr/bin/tini.

This is a documentation-as-test guard: removing the shim is a real
choice, but it should be done deliberately (e.g. once Hostinger's
'OpenComputer WebUI' catalog updates to /init) and not by accident.
"""

from __future__ import annotations

from pathlib import Path


def _dockerfile_text() -> str:
    return (Path(__file__).parent.parent / "Dockerfile").read_text(encoding="utf-8")


def test_tini_compat_shim_present():
    """A /usr/bin/tini compat entrypoint must exist for #34192.

    NOTE(merge): this was a plain ``ln -sf /init /usr/bin/tini``. That made
    the path exist but forwarded tini flags (e.g. ``-g``) into s6-overlay's
    rc.init as the container CMD and boot-looped ``restart: unless-stopped``
    deploys (#66679), so it is now a real shim script that strips the tini
    CLI surface before exec'ing /init. Assert the invariant (something
    provides /usr/bin/tini), not the mechanism.
    """
    df = _dockerfile_text()
    assert "/usr/bin/tini" in df, (
        "Dockerfile must keep the tini compat entrypoint (#34192). "
        "Removing it breaks orchestration templates that still pin "
        "/usr/bin/tini as the entrypoint (Hostinger 'OpenComputer WebUI' "
        "catalog as of v0.14.x)."
    )
    shim = Path(__file__).parent.parent / "docker" / "tini-shim.sh"
    assert shim.is_file(), (
        "docker/tini-shim.sh is COPYed to /usr/bin/tini by the Dockerfile; "
        "it must exist or the image build fails."
    )


def test_tini_compat_comment_explains_why():
    """The symlink line is comment-anchored to #34192 so a future reader
    knows why it exists. Removing the comment makes it look like dead
    code worth deleting."""
    df = _dockerfile_text()
    assert "#34192" in df, (
        "The Dockerfile tini compat shim must keep its #34192 anchor "
        "comment so future maintainers know why the shim is there."
    )


def test_entrypoint_still_init_not_tini():
    """Sanity check: the actual ENTRYPOINT is still /init (s6-overlay).
    The shim is for legacy external wrappers, not for the image's own
    runtime — that path must continue to use the canonical /init."""
    df = _dockerfile_text()
    assert 'ENTRYPOINT [ "/init"' in df, (
        "Dockerfile ENTRYPOINT must remain /init (s6-overlay). The "
        "tini shim is only for external wrappers that haven't been "
        "updated yet."
    )
