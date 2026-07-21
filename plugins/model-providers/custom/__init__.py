"""Custom / Ollama (local) provider profile.

Covers any endpoint registered as provider="custom", including local
Ollama instances. Key quirks:
  - ollama_num_ctx → extra_body.options.num_ctx (local context window)
  - reasoning_config disabled → top-level reasoning_effort="none"
    (Ollama /v1/chat/completions ignores think=False — ollama#14820)
    + extra_body.think = False for /api/chat and proxies
    (skipped for Claude Haiku, which 400s on the effort parameter)
  - reasoning_config enabled + effort → top-level reasoning_effort
    (the native OpenAI-compatible format GLM/ARK expect; unset omits it
    so the endpoint's server default applies)
"""

from typing import Any

from providers import register_provider
from providers.base import ProviderProfile


class CustomProfile(ProviderProfile):
    """Custom/Ollama local provider — think=false and num_ctx support."""

    def build_api_kwargs_extras(
        self,
        *,
        reasoning_config: dict | None = None,
        ollama_num_ctx: int | None = None,
        **ctx: Any,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        extra_body: dict[str, Any] = {}

        # Ollama context window
        if ollama_num_ctx:
            options = extra_body.get("options", {})
            options["num_ctx"] = ollama_num_ctx
            extra_body["options"] = options

        # Reasoning handling.
        top_level: dict[str, Any] = {}
        if reasoning_config and isinstance(reasoning_config, dict):
            _effort = (reasoning_config.get("effort") or "").strip().lower()
            _enabled = reasoning_config.get("enabled", True)
            _model = (ctx.get("model") or "").lower()
            _is_haiku = "haiku" in _model
            if _effort == "none" or _enabled is False:
                # Ollama-style off switch (ignored by remote OpenAI-compat routers).
                extra_body["think"] = False
                # Ollama's /v1/chat/completions silently ignores
                # extra_body.think (only /api/chat honours it — ollama#14820)
                # but respects the top-level reasoning_effort field, so both
                # are needed to actually stop a thinking-capable model from
                # reasoning (#25758). Endpoints that recognize neither simply
                # ignore them.
                #
                # Remote OpenAI-compat routers (the OpenComputer router) ignore
                # ``think`` but DO honor a top-level ``reasoning_effort``; "none"
                # is the documented OpenAI off switch (GPT-5.x) which the router
                # maps to "disable reasoning" for the providers it proxies.
                # Without this, toggling Thinking OFF was a no-op — ``think`` was
                # dropped and, with no effort sent, the router fell back to the
                # model default (reasoning ON).
                #
                # NOTE(merge): upstream sends reasoning_effort="none"
                # unconditionally here; we keep that (it is what makes the
                # Ollama off switch work) but retain the fork's Claude Haiku
                # carve-out — the OpenComputer router 400s on the effort
                # parameter for Haiku ("This model does not support the effort
                # parameter"), and Haiku already runs with no reasoning, so OFF
                # is its effective default anyway.
                if not _is_haiku:
                    top_level["reasoning_effort"] = "none"
            elif _effort and not _is_haiku:
                # Custom endpoints are OpenAI-compatible, but may not advertise
                # model capabilities through Hermes. When the user explicitly
                # picks an effort, pass it through as the top-level
                # ``reasoning_effort`` field expected by GLM/ARK, Ollama Cloud,
                # and other OpenAI-compatible reasoning APIs. If no effort is
                # configured, omit the field and let the endpoint choose.
                #
                # Claude Haiku is excluded above: the router advertises it as
                # reasoning-capable but rejects the ``reasoning_effort`` parameter
                # for it with HTTP 400 ("This model does not support the effort
                # parameter"), which silently fails every Haiku request when a
                # reasoning effort is set (the default). Skipping reasoning for
                # Haiku makes it answer normally instead.
                top_level["reasoning_effort"] = _effort
                # Anthropic models require temperature == 1 whenever extended
                # thinking is enabled (they reject any other value with HTTP
                # 400), so force it for Claude only. Other backends behind the
                # same router (e.g. xAI/Grok) have no such constraint and prefer
                # the caller's temperature, so don't override it for them.
                # ``top_level`` merges after the base temperature in
                # _build_kwargs_from_profile, so this wins for Claude. (Haiku
                # never reaches here, so it keeps the caller's temperature.)
                if any(p in _model for p in ("claude", "opus", "sonnet")):
                    top_level["temperature"] = 1

        return extra_body, top_level

    def fetch_models(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 8.0,
    ) -> list[str] | None:
        """Custom/Ollama: base_url is user-configured; fetch if set."""
        if not (base_url or self.base_url):
            return None
        return super().fetch_models(api_key=api_key, base_url=base_url, timeout=timeout)


custom = CustomProfile(
    name="custom",
    aliases=(
        "ollama",
        "local",
        "vllm",
        "llamacpp",
        "llama.cpp",
        "llama-cpp",
    ),
    env_vars=(),  # No fixed key — custom endpoint
    base_url="",  # User-configured
    # Without this, no max_tokens is sent and Ollama falls back to its internal
    # num_predict=128, truncating responses after a few tokens (#39281). This is
    # only a floor used when the user hasn't set model.max_tokens — they can
    # override per-model — so we set it generously rather than lowballing it.
    default_max_tokens=65536,
)

register_provider(custom)
