"""Named provider profiles -> LangChain chat models (model-agnostic core).

A *profile* is a named, env-driven bundle of (provider kind, model, api key,
base url, extra kwargs). Any number of profiles can coexist (e.g. ``zai``,
``anthropic``, ``local``); one is the *active* profile and one optionally the
*cheap* profile (used by the model router for low-stakes subtasks).

Provider kinds map to LangChain chat-model classes. Each provider package is
imported lazily so the harness runs out-of-the-box with only ``langchain-openai``
(the OpenAI-compatible path covers Z.ai, OpenAI, OpenRouter, Together, Groq,
Fireworks, local vLLM, Ollama's OpenAI shim, ...). Missing optional packages
raise a clear, actionable error.

This replaces the original Z.ai-only ``ChatOpenAI`` wiring while preserving
backwards compatibility with the legacy ``ZAI_*`` environment variables.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

# ---------------------------------------------------------------------------
# Provider kinds -> (package, classname). Resolved lazily in build_chat_model.
# ---------------------------------------------------------------------------
# "openai" covers every OpenAI-compatible endpoint (Z.ai, OpenAI, OpenRouter,
# Together, Groq, Fireworks, local vLLM, Ollama OpenAI mode, ...).
_KIND_TABLE: dict[str, tuple[str, str]] = {
    "openai": ("langchain_openai", "ChatOpenAI"),
    "openai_compatible": ("langchain_openai", "ChatOpenAI"),
    "azure_openai": ("langchain_openai", "AzureChatOpenAI"),
    "anthropic": ("langchain_anthropic", "ChatAnthropic"),
    "ollama": ("langchain_ollama", "ChatOllama"),
    "google": ("langchain_google_genai", "ChatGoogleGenerativeAI"),
    "bedrock": ("langchain_aws", "ChatBedrockConverse"),
}

# Hint text shown when a provider package is missing, so users know exactly
# what to install to enable a profile.
_INSTALL_HINT: dict[str, str] = {
    "anthropic": "pip install langchain-anthropic",
    "ollama": "pip install langchain-ollama",
    "google": "pip install langchain-google-genai",
    "bedrock": "pip install langchain-aws",
    "azure_openai": "pip install langchain-openai",
}

# Well-known providers' own standard env var name for their API key, checked
# as a last-resort fallback for a profile named after them (e.g. a user who
# already has OPENROUTER_API_KEY set from another tool shouldn't also have to
# set API_KEY_openrouter just to use it as a Wells profile).
_LEGACY_API_KEY_ENV: dict[str, str] = {
    "zai": "ZAI_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GOOGLE_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "groq": "GROQ_API_KEY",
    "together": "TOGETHER_API_KEY",
    "fireworks": "FIREWORKS_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
}

# Default provider kind inferred from a profile *name* when MODEL_PROVIDER_<N>
# is not set. Names that are well-known OpenAI-compatible endpoints get base
# URLs too, so a one-line ``MODEL_<N>=<model>`` is enough to use them.
# NOTE: the ``zai`` default uses the *coding* endpoint (/api/coding/paas/v4/)
# required by the GLM-4.x/5.x coding models — not the generic /api/paas/v4/.
_NAME_DEFAULTS: dict[str, dict[str, str]] = {
    "zai": {"kind": "openai", "base_url": "https://api.z.ai/api/coding/paas/v4/"},
    "openai": {"kind": "openai"},
    "openrouter": {"kind": "openai", "base_url": "https://openrouter.ai/api/v1"},
    "together": {"kind": "openai", "base_url": "https://api.together.xyz/v1"},
    "groq": {"kind": "openai", "base_url": "https://api.groq.com/openai/v1"},
    "fireworks": {
        "kind": "openai",
        "base_url": "https://api.fireworks.ai/inference/v1",
    },
    "deepseek": {"kind": "openai", "base_url": "https://api.deepseek.com"},
    "mistral": {"kind": "openai", "base_url": "https://api.mistral.ai/v1"},
    "anthropic": {"kind": "anthropic"},
    "ollama": {"kind": "ollama", "base_url": "http://localhost:11434"},
    "local": {"kind": "openai", "base_url": "http://localhost:8000/v1"},
    "google": {"kind": "google"},
    "gemini": {"kind": "google"},
    "bedrock": {"kind": "bedrock"},
    "azure": {"kind": "azure_openai"},
}


@dataclass
class ProviderProfile:
    """A resolved, named provider configuration."""

    name: str
    kind: str
    model: str
    api_key: str = ""
    base_url: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def label(self) -> str:
        """Short human label for logs / reports (e.g. ``zai:glm-5.2``)."""
        return f"{self.name}:{self.model}"

    def safe_label(self) -> str:
        """Like ``label()`` but never leaks the API key into repr/logs."""
        return self.label()


def _env(*names: str, default: str = "") -> str:
    """First non-empty env var from ``names`` (case-insensitive on the suffix)."""
    for n in names:
        v = os.environ.get(n)
        if v and v.strip():
            return v.strip()
    return default


def _resolve_api_key(profile_name: str) -> str:
    """Resolve a profile's API key from explicit value or env-var indirection."""
    direct = _env(f"API_KEY_{profile_name}", f"PROFILE_{profile_name}_API_KEY")
    if direct:
        return direct
    env_name = _env(
        f"API_KEY_ENV_{profile_name}", f"PROFILE_{profile_name}_API_KEY_ENV"
    )
    if env_name:
        return os.environ.get(env_name, "").strip()
    legacy = _LEGACY_API_KEY_ENV.get(profile_name)
    if legacy:
        return _env(legacy)
    return ""


def load_profile(name: str) -> ProviderProfile | None:
    """Resolve a named profile from environment variables.

    Returns ``None`` when the profile has no model configured. The well-known
    ``zai`` profile is also seeded from the legacy ``ZAI_*`` variables so
    existing deployments keep working unchanged.

    Precedence (highest first) for each field:
      1. explicit profile vars (``MODEL_<name>``, ``BASE_URL_<name>``, ...)
      2. legacy ``ZAI_*`` vars (only for the ``zai`` profile)
      3. the name's built-in default (``_NAME_DEFAULTS``)
    """
    name = name.strip()
    defaults = _NAME_DEFAULTS.get(name, {"kind": "openai"})
    is_zai = name == "zai"

    kind = _env(
        f"MODEL_PROVIDER_{name}",
        f"PROFILE_{name}_PROVIDER",
        # zai legacy: ZAI_MODEL_PROVIDER isn't a thing, but keep the default.
        default=defaults["kind"],
    )
    # For each field we try: explicit profile var -> legacy ZAI_* (zai only)
    # -> built-in name default. _env() returns the first non-empty value, so
    # listing the legacy name before `default=` gives it priority over the
    # name default while still letting an explicit BASE_URL_zai override it.
    legacy_model = "ZAI_MODEL" if is_zai else None
    legacy_url = "ZAI_ENDPOINT" if is_zai else None
    model = _env(
        f"MODEL_{name}",
        f"PROFILE_{name}_MODEL",
        *([legacy_model] if legacy_model else []),
        default="glm-5.2" if is_zai else "",
    )
    base_url = _env(
        f"BASE_URL_{name}",
        f"PROFILE_{name}_BASE_URL",
        *([legacy_url] if legacy_url else []),
        default=defaults.get("base_url", ""),
    )
    # API key: explicit API_KEY_<name> (or indirection) -> legacy provider var.
    api_key = _resolve_api_key(name)

    extra_raw = _env(f"EXTRA_{name}", f"PROFILE_{name}_EXTRA")
    extra: dict[str, Any] = {}
    if extra_raw:
        try:
            extra = json.loads(extra_raw)
            if not isinstance(extra, dict):
                extra = {}
        except Exception:
            extra = {}

    if not model and not extra:
        # A profile with no model and no extras is "not configured".
        return None

    return ProviderProfile(
        name=name,
        kind=kind,
        model=model,
        api_key=api_key,
        base_url=base_url,
        extra=extra,
    )


def available_profiles() -> list[str]:
    """Names of profiles declared via ``MODEL_PROFILES`` (plus auto-detected)."""
    declared = _env("MODEL_PROFILES", default="zai")
    names = [n.strip() for n in declared.split(",") if n.strip()]
    # Always include the legacy zai profile if old vars are present and not listed.
    if "zai" not in names and (_env("ZAI_API_KEY") or _env("ZAI_MODEL")):
        names.append("zai")
    # Auto-detect gemini/google profiles if an API key or model is configured.
    auto_kinds = {
        "gemini": ("API_KEY_gemini", "MODEL_gemini"),
        "google": ("API_KEY_google", "MODEL_google"),
    }
    for pname, (keyvar, modelvar) in auto_kinds.items():
        if pname not in names and (_env(keyvar) or _env(modelvar)):
            names.append(pname)
    return names


# (base_url, model) pairs already warmed this process — avoids re-issuing a
# reload (a multi-second, model-reloading call) on every run_executor() call
# within the same session; a fresh interpreter re-warms once, harmlessly.
_OLLAMA_WARMED: set[tuple[str, str]] = set()


def _looks_like_local_ollama(profile: ProviderProfile) -> bool:
    """Heuristic: is this profile actually talking to an Ollama server?

    True for the native ``ollama`` provider kind, for ``openai``-kind
    profiles whose base_url points at Ollama's default port — the common
    case, since most Wells local-model profiles use Ollama's OpenAI-
    compatible shim (``http://127.0.0.1:11434/v1``) rather than the native
    langchain-ollama integration — and for profiles explicitly flagged via
    ``LOCAL_OLLAMA_<name>``. The port check alone misses Ollama reverse-
    proxied behind a custom domain (Cloudflare Tunnel, ngrok, ...), which
    has no ``:11434`` anywhere in the URL despite being the same server;
    the explicit flag lets those profiles opt in instead of silently
    losing structured-output/grammar mode and the small-model step cap.
    """
    if profile.kind == "ollama":
        return True
    if ":11434" in (profile.base_url or ""):
        return True
    return _env(f"LOCAL_OLLAMA_{profile.name}") not in ("", "0", "false", "False")


_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}


def _looks_like_local_endpoint(profile: ProviderProfile | None) -> bool:
    """True for any locally-served model: Ollama, a loopback OpenAI-compatible
    server (llama.cpp, vLLM, LM Studio, …), or an explicitly flagged profile.

    ``_looks_like_local_ollama`` stays narrow on purpose (it gates Ollama-only
    behaviour); this broader check selects the local-model prompt/steps/stream
    budget and the progressive tool menu for servers Ollama detection misses.
    """
    if profile is None:
        return False
    if _looks_like_local_ollama(profile):
        return True
    try:
        from urllib.parse import urlparse

        host = (urlparse(profile.base_url or "").hostname or "").lower()
    except Exception:
        host = ""
    return host in _LOOPBACK_HOSTS


def warm_ollama_context(
    profile: ProviderProfile, *, num_ctx: int, keep_alive: str = ""
) -> None:
    """Best-effort: ask Ollama to (re)load ``profile.model`` with a larger
    context window than its server-side default (commonly 4096, regardless
    of what the model architecturally supports) and/or pin it in memory.

    Only Ollama's *native* API (``/api/chat`` with ``options.num_ctx``)
    honors a per-request context override and reloads the running model at
    that size; the OpenAI-compatible endpoint (what Wells profiles normally
    talk to) silently ignores an equivalent field. Since the context size is
    a property of the currently-loaded model instance — not renegotiated
    per request — one native warm-up call before a run raises the ceiling
    for every subsequent request against that model, regardless of which
    endpoint carries the actual conversation.

    ``keep_alive`` (Ollama duration string or "-1" for forever) rides along
    on the same warm-up call. Ollama's server default unloads an idle model
    after ~5 minutes — a context-size reload was measured at ~294s live
    against a real 7B model on Apple Silicon, so letting the model unload
    between tasks silently re-pays a multi-minute (or at best multi-second)
    load on the next run. Pinning costs nothing extra: the warm-up request
    happens anyway, and a keep_alive-only ping against an already-loaded
    model returns in milliseconds.

    Never raises: a local dev server being briefly unreachable, slow, or
    running a version that doesn't support this must not break the run —
    worst case, the model stays at whatever context/keep-alive it already had.
    """
    if (num_ctx <= 0 and not keep_alive) or not _looks_like_local_ollama(profile):
        return
    key = (profile.base_url, profile.model)
    if key in _OLLAMA_WARMED:
        return
    root = (profile.base_url or "http://127.0.0.1:11434").rstrip("/")
    if root.endswith("/v1"):
        root = root[: -len("/v1")]
    payload: dict[str, Any] = {
        "model": profile.model,
        "messages": [{"role": "user", "content": ""}],
        "stream": False,
    }
    if num_ctx > 0:
        payload["options"] = {"num_ctx": num_ctx}
    if keep_alive:
        # Ollama accepts a number (seconds; -1 = keep loaded forever) or a
        # duration string ("30m"). Pass numerics as real numbers so "-1"
        # means forever rather than the (invalid) string "-1".
        try:
            payload["keep_alive"] = int(keep_alive)
        except ValueError:
            payload["keep_alive"] = keep_alive
    try:
        import httpx
        # A context-size reload measured ~294s live — a short timeout here
        # would silently "fail" on every single call (never actually
        # completing the reload it exists to trigger) while still paying
        # most of the wait. Generous margin over the measured cost. A
        # keep_alive-only ping (num_ctx unset) rides the same generous
        # timeout: worst case it's the model's first load of the session,
        # which was going to happen on the first real request anyway.
        httpx.post(f"{root}/api/chat", json=payload, timeout=600.0)
    except Exception:
        return
    _OLLAMA_WARMED.add(key)


def _build_chat_model(profile: ProviderProfile, *, temperature: float, timeout: float):
    """Construct the LangChain chat model for ``profile`` (lazy provider import).

    Raises a clear error naming the missing package when an optional provider
    is requested but not installed.
    """
    from wells import config as _config
    warm_ollama_context(
        profile,
        num_ctx=_config.OLLAMA_NUM_CTX,
        keep_alive=_config.OLLAMA_KEEP_ALIVE,
    )

    kind = profile.kind
    if kind not in _KIND_TABLE:
        raise ValueError(
            f"Unknown provider kind {kind!r} for profile {profile.name!r}. "
            f"Known kinds: {', '.join(sorted(_KIND_TABLE))}."
        )
    package, classname = _KIND_TABLE[kind]
    try:
        mod = __import__(package, fromlist=[classname])
        ChatCls = getattr(mod, classname)
    except ImportError as exc:
        hint = _INSTALL_HINT.get(kind, f"pip install {package}")
        raise RuntimeError(
            f"Provider package {package!r} is not installed (needed for profile "
            f"{profile.name!r}, kind {kind!r}). Install it with: {hint}"
        ) from exc

    kwargs: dict[str, Any] = {"model": profile.model, "temperature": temperature}

    if kind in ("openai", "openai_compatible", "azure_openai"):
        # OpenAI-compatible path. base_url selects the endpoint (Z.ai, OpenRouter,
        # Together, Groq, Fireworks, local vLLM, Ollama shim, ...).
        kwargs["api_key"] = profile.api_key or "not-required"
        if profile.base_url and kind != "azure_openai":
            kwargs["base_url"] = profile.base_url
        kwargs["timeout"] = timeout
        kwargs["max_retries"] = 0  # we run our own backoff in config._invoke_with_retry
        # openai-python stamps every request with "User-Agent: OpenAI/Python x.x.x"
        # plus X-Stainless-* fingerprint headers. Reverse proxies / WAFs fronting a
        # self-hosted endpoint (Cloudflare, tunnels, etc.) commonly flag that
        # signature as bot traffic and 403 it, even though a browser-like client
        # (curl, OpenCode, ...) hitting the exact same URL sails through. Override
        # with a normal browser UA so we don't get blocked purely on fingerprint.
        kwargs["default_headers"] = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )
        }
        # Use certifi CA bundle for SSL on Windows (httpx doesn't use system store).
        try:
            import certifi
            import httpx
            kwargs["http_client"] = httpx.Client(verify=certifi.where())
            kwargs["http_async_client"] = httpx.AsyncClient(verify=certifi.where())
        except Exception:
            pass
    elif kind == "anthropic":
        if profile.api_key:
            kwargs["api_key"] = profile.api_key
        if profile.base_url:
            kwargs["base_url"] = profile.base_url
        kwargs["timeout"] = timeout
        kwargs["max_retries"] = 0
    elif kind == "ollama":
        if profile.base_url:
            kwargs["base_url"] = profile.base_url
        kwargs["timeout"] = int(timeout)
    elif kind == "google":
        if profile.api_key:
            kwargs["google_api_key"] = profile.api_key
        kwargs["timeout"] = timeout
    elif kind == "bedrock":
        kwargs["model_id"] = profile.model
        kwargs.pop("model")
        kwargs.pop("temperature", None)
    else:  # defensive — shouldn't reach
        if profile.api_key:
            kwargs["api_key"] = profile.api_key
        if profile.base_url:
            kwargs["base_url"] = profile.base_url

    kwargs.update(profile.extra)
    return ChatCls(**kwargs)


@lru_cache(maxsize=16)
def _cached(profile_key: str, temperature: float, timeout: float):
    """Cache constructed clients by (profile name, temperature, timeout)."""
    profile = load_profile(profile_key)
    if profile is None:
        raise RuntimeError(
            f"Provider profile {profile_key!r} is not configured. Set "
            f"MODEL_{profile_key}=<model> (and API_KEY_{profile_key}/BASE_URL_{profile_key} "
            f"as needed), or list it in MODEL_PROFILES."
        )
    return _build_chat_model(profile, temperature=temperature, timeout=timeout)


def get_chat_model(
    profile_name: str, *, temperature: float = 0.3, timeout: float = 180.0
):
    """Return a (cached) LangChain chat model for a named profile."""
    return _cached(profile_name.strip(), temperature, timeout)


def clear_cache() -> None:
    """Drop cached clients (used by tests and config reloads)."""
    _cached.cache_clear()


def build_for(profile_name: str | None, fallback: str) -> tuple[str, ProviderProfile]:
    """Resolve an effective profile name + object, with a fallback when unset."""
    name = (profile_name or "").strip() or fallback
    profile = load_profile(name)
    if profile is None:
        # Fall back to the provided fallback profile rather than hard-failing,
        # so a missing cheap profile silently uses the main one.
        profile = load_profile(fallback)
    if profile is None:
        raise RuntimeError(
            f"No provider profile configured (tried {name!r} and {fallback!r}). "
            "Set MODEL_PROFILES and MODEL_<name>, or the legacy ZAI_* variables."
        )
    return name, profile


# ---------------------------------------------------------------------------
# Cheap-task routing hook (kept here so providers.py owns all model selection).
# ---------------------------------------------------------------------------
def is_cheap_task(task_type: str) -> bool:
    cheap = {t.strip() for t in _env("CHEAP_TASKS", default="").split(",") if t.strip()}
    cheap |= {
        "summarization",
        "compression",
        "classification",
        "validation",
        "query_rewrite",
    }
    return task_type in cheap
