"""AG2 Assistant configuration.

Resolution order (highest precedence first):
  1. Environment variables (AG2ASSISTANT_*), loaded from .env if present
  2. <root>/config.yaml
  3. Built-in defaults

`resolve_config(env, paths)` is the pure core: it reads nothing but the mapping and
the layout handed to it. `load_config()` is the only boundary that consults the real
process environment. A Config's path fields have no defaults — build one with
`Config.for_paths(paths)`.
"""

import math
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field, model_validator

from assistant.paths import Paths
from assistant.secrets import KEY_ENV
from assistant.yamlio import read_yaml, write_yaml

if TYPE_CHECKING:
    from assistant.profiles import ProfileMeta  # type-only

load_dotenv()

# Env-var overrides use the AG2ASSISTANT_ prefix; the on-disk layout itself lives in
# assistant.paths.Paths.
_ENV_PREFIX = "AG2ASSISTANT_"

# The file whose presence means "this process runs in a container".
_CONTAINER_MARKER = Path("/.dockerenv")

# The model each provider gets when none is named — the tier the app puts forward
# first for it (mirrors KNOWN_MODELS in web/src/lib/knownModels.ts).
_DEFAULT_MODEL = {
    "gemini": "gemini-3.6-flash",
    "openai": "gpt-5.6-luna",
    "anthropic": "claude-sonnet-5",
    "ollama": "llama3.2",
}


class LLMConfig(BaseModel):
    """LLM provider configuration."""

    provider: str = "gemini"  # gemini | anthropic | openai | ollama
    # The llm_configs type the active entry came from, when one governs (see
    # LlmConfigStore.derive_onto). Empty on the flat/env path. Distinct from
    # `provider` because that folds the three OpenAI types into one value, and
    # only openai_responses offers provider-native tools.
    config_type: str = ""
    # Both follow `provider` unless the user names them — see
    # apply_provider_defaults. Ollama is local, so it derives no key env var.
    model: str = _DEFAULT_MODEL["gemini"]
    api_key_env: str = KEY_ENV["gemini"]
    # How the OpenAI provider authenticates:
    #   "api_key"      — pay-per-token via OPENAI_API_KEY (default, unchanged path)
    #   "subscription" — Sign in with ChatGPT (OAuth); routes through the ChatGPT
    #                    backend on the user's Codex/ChatGPT subscription. See
    #                    assistant.codex_auth (unofficial / gray-area vs OpenAI ToS).
    # Ignored for non-OpenAI providers (env: AG2ASSISTANT_OPENAI_AUTH_MODE).
    auth_mode: str = "api_key"
    # AG2 emits ModelMessageChunk events only when provider configs opt into
    # streaming. The web/task UI is built to consume those chunks live.
    streaming: bool = True
    # Optional cheaper model for the passive memory-aggregation pass. None → reuse
    # the main model. Aggregation is a background summarisation, so a smaller/
    # cheaper model is usually fine and saves cost on long chats.
    aggregate_model: str | None = None
    # Optional model for history-compaction summaries (same provider and options).
    # None → compact with the Turn's model.
    compact_model: str | None = None
    # Per-provider advanced options, keyed by provider name; each entry is extra
    # constructor kwargs for that provider's AG2 config, merged in last (so they
    # can also override model/api_key/streaming). This is how the OpenAI and
    # Anthropic clients reach OpenAI-API-compatible servers (llama.cpp, vLLM,
    # LM Studio, LiteLLM): {"openai": {"base_url": "http://host:8080/v1"}}.
    # A config.json value is the install-wide base; each profile's
    # Settings → Model & Keys → Advanced overlays its own entries on top.
    provider_options: dict[str, dict] = Field(default_factory=dict)
    # Provider-native tools switched on for the active configuration, as
    # {tool id: options}; assistant.builtin_tools says which exist per config_type.
    builtin_tools: dict[str, dict] = Field(default_factory=dict)
    # Hard wall-clock ceiling on a single LLM call. Provider SDKs sometimes hang a
    # streaming request indefinitely (no error, no timeout) — a stuck turn then sits
    # "running" forever. The per-call timeout middleware wraps each call and raises
    # after this many seconds so the turn fails cleanly (env: AG2ASSISTANT_LLM_TIMEOUT).
    call_timeout_s: float = 180.0
    # Retries per LLM call for timeouts, connection/stream failures and transient HTTP errors.
    # Two retries allow three attempts; 0 disables them (env: AG2ASSISTANT_LLM_RETRIES).
    call_retries: int = 2
    # Event-silence watchdog: emit a CRITICAL alert onto the turn's stream when NO
    # event has been seen for this long during an active turn — the trigger-driven
    # observers can't fire on the ABSENCE of events (env: AG2ASSISTANT_SILENCE_ALERT).
    silence_alert_s: float = 300.0
    # Second, harder silence threshold: when set (>0) the watchdog escalates to a
    # FATAL alert (→ HaltEvent) so a truly dead turn terminates deterministically
    # rather than alerting forever (env: AG2ASSISTANT_SILENCE_HALT).
    silence_halt_s: float = 900.0
    # True when AG2ASSISTANT_MODEL in the process environment named ``model`` above,
    # which outranks every Chat/Task/profile selection (ADR 0025).
    env_pinned: bool = False

    # Every construction path (config.yaml, a profile overlay, a direct call) gets
    # the provider's model and key env var unless it named them itself.
    @model_validator(mode="after")
    def _follow_provider(self) -> "LLMConfig":
        apply_provider_defaults(self)
        return self


def _set_derived(llm: LLMConfig, field: str, value: str) -> None:
    """Assign a value the caller never supplied, leaving the field marked unset so a
    later provider change derives it again."""
    setattr(llm, field, value)
    llm.model_fields_set.discard(field)


def apply_provider_defaults(llm: LLMConfig) -> None:
    """Point ``model`` and ``api_key_env`` at ``llm.provider``'s defaults, for
    whichever of the two was never supplied explicitly (an explicit value wins)."""
    provider = llm.provider.strip().lower()
    if provider not in _DEFAULT_MODEL:
        return
    if "model" not in llm.model_fields_set:
        _set_derived(llm, "model", _DEFAULT_MODEL[provider])
    if "api_key_env" not in llm.model_fields_set:
        _set_derived(llm, "api_key_env", KEY_ENV.get(provider, ""))


class AgentConfig(BaseModel):
    """Agent configuration."""

    name: str = "ag2-assistant"
    system_prompt: str = (
        "You are AG2 Assistant, a helpful personal AI assistant. "
        "You are direct, concise, and helpful."
    )
    # Free-text user location (e.g. "Sydney, Australia"). Used for environment
    # context; local date/time is detected automatically from the system clock.
    location: str | None = None


class GatewayConfig(BaseModel):
    """Configuration for interactive gateway turns."""

    # Wall-clock limit for one chat turn, including clarification waits, model calls,
    # and tool execution. Long-running work belongs in a background task instead.
    reply_timeout_s: float = 600.0
    # Name a chat with one LLM call after its first exchange (env: AG2ASSISTANT_CHAT_TITLES).
    chat_titles: bool = True
    # Emit a TurnSummarized event after each successful chat turn, from one cheap-model call
    # (env: AG2ASSISTANT_TURN_SUMMARIES).
    turn_summaries: bool = False
    # Wall-clock limit for one turn summary call.
    turn_summary_timeout_s: float = Field(default=30, gt=0)
    # Chats whose event streams stay in memory while idle; task runs never take a slot
    # (env: AG2ASSISTANT_CHAT_CACHE_SIZE).
    chat_cache_size: int = Field(default=16, ge=0)
    # Save large attachments once beside the chat log instead of inside it
    # (env: AG2ASSISTANT_STORE_ATTACHMENTS_ONCE).
    store_attachments_once: bool = False


class ToolsConfig(BaseModel):
    """Configuration for the agent's execution tools (shell/code)."""

    # "local" = subprocess on the host (command-filtered + approval-gated).
    # "docker" = isolated container with no host FS access (approval dropped).
    # "jailed" = Landlock-confined host subprocess, Linux 6.12+ (approval dropped).
    # Any other value offers no code or shell tool.
    sandbox: str = "local"
    preview_browser: str = ""
    docker_image: str = "python:3.12-slim"
    # "bridge" allows outbound network (pip, fetches); "none" is strictest.
    docker_network: str = "bridge"
    # Remove the tools that only work in the native app (env: AG2ASSISTANT_DISABLE_NATIVE_TOOLS).
    disable_native: bool = False
    # Let web_fetch reach loopback, private and link-local hosts
    # (env: AG2ASSISTANT_WEB_FETCH_ALLOW_PRIVATE).
    web_fetch_allow_private: bool = False
    # Allow jailed TCP and UDP egress (env: AG2ASSISTANT_SANDBOX_ALLOW_NET).
    sandbox_allow_net: bool = False


SharedMemory = Literal["read_write", "read", "off"]


class MemoryConfig(BaseModel):
    """Configuration for the passive user-profile memory."""

    # This profile's use of the shared root/user.db: write and read, read only, or neither.
    shared: SharedMemory = "read_write"

    # Distil the profile every N conversation turns (an LLM call each time).
    aggregate_every_n_turns: int = 4
    # Wall-clock limit for one background profile update.
    aggregate_timeout_s: float = Field(default=120, gt=0)
    # Longest text one tool result adds to a profile update.
    aggregate_tool_result_chars: int = Field(default=1_000, gt=0)
    # Budget the estimated full model input; zero disables new compaction.
    compact_max_tokens: int = 50_000
    compact_max_calls: int = Field(default=8, gt=0)
    compact_timeout_s: float = Field(default=180, gt=0)
    compact_summary_max_tokens: int = Field(default=2_000, gt=0)
    # Seconds idle before old tool results are stubbed in the model's view; zero is off.
    stub_tool_results_after_idle_s: float = Field(default=0, ge=0)
    # Newest tool-result characters kept whole; older results are stubbed.
    stub_keep_result_chars: int = Field(default=30_000, ge=0)
    # Results shorter than this are never stubbed.
    stub_min_result_chars: int = Field(default=300, ge=0)
    # Tools whose results are never stubbed.
    stub_exclude_tools: list[str] = Field(default_factory=list)


# The Config sections a profile's config.yaml may overlay. Settings keys in the same
# file (voice, focuses, mcp_servers, voice_provider) are read by
# assistant.settings, not here.
_OVERLAY_SECTIONS = ("llm", "agent", "gateway", "tools", "memory")


def apply_overlay(cfg: "Config", path: Path) -> None:
    """Merge a profile's config.yaml onto ``cfg`` in place, field-wise per known
    section (a key present in the overlay wins; absent keys inherit the global).
    A section that fails validation is skipped wholesale — same tolerance as a
    malformed global config file."""
    data = read_yaml(path)
    for section in _OVERLAY_SECTIONS:
        raw = data.get(section)
        if not isinstance(raw, dict) or not raw:
            continue
        current = getattr(cfg, section)
        try:
            merged = type(current)(**{**current.model_dump(), **raw})
        except Exception:
            continue
        # A field neither the global nor the overlay named stays unset, so an overlay
        # that switches only `llm.provider` still derives the rest from it.
        merged.model_fields_set.intersection_update(current.model_fields_set | set(raw))
        setattr(cfg, section, merged)


class Config(BaseModel):
    """Root AG2 Assistant configuration. Path fields are required — build one with
    :meth:`for_paths` so the on-disk layout always comes from a resolved ``Paths``."""

    llm: LLMConfig = Field(default_factory=LLMConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    # The install root: holds only global files (profiles.json, secrets.json,
    # pricing.json, log) and the profiles/ tree. Stays fixed across with_profile().
    root_dir: Path
    # Profile-owned data dir. Equals root_dir for the base config; with_profile()
    # repoints it at root_dir/profiles/<id>.
    data_dir: Path
    # Where installed skills live (SKILL.md packages).
    skills_dir: Path
    # The agent's working file space — a real, visible folder it can read/write via
    # AG2's FilesystemToolkit (confined to here).
    workspace_dir: Path
    # Env vars the saved secrets contribute (provider keys, channel tokens, Ollama
    # base URL), merged with whatever of those the process env already carried.
    # Read instead of os.environ so no module below the boundary touches the process.
    secret_env: dict[str, str] = Field(default_factory=dict)
    # The INSTALL layout this config was resolved from. Unlike the fields above it is
    # never repointed per profile, so anything holding a Config can locate the global
    # stores (secrets, profiles, google, codex) without reading the environment.
    paths: Paths
    # Directories searched for external CLI binaries (the coding-agent ACP adapters,
    # docker) — the process PATH, split once at the boundary. Empty means "nothing
    # installed": no module below the boundary may fall back to os.environ.
    search_path: list[Path] = Field(default_factory=list)
    # The host ACP bridge to use instead of spawning coding agents locally, as
    # ``host[:port]`` plus its optional shared token (see coding.detect.parse_bridge).
    acp_bridge: str = ""
    acp_bridge_token: str = ""
    # Install-wide model/provider pins for the non-chat surfaces, from
    # AG2ASSISTANT_VOICE_PROVIDER / AG2ASSISTANT_VOICE_MODEL / AG2ASSISTANT_IMAGE_MODEL.
    # Empty means "unpinned"; the surface falls back to its own default.
    voice_provider: str = ""
    voice_model: str = ""
    image_model: str = ""
    # Resolved once at the boundary: containerised with no TZ set, i.e. the process is
    # silently on UTC while scheduled tasks are wall-clock local (see
    # ``tz_unset_in_container``). Nothing below the boundary re-derives it.
    tz_unset_in_container: bool = False

    @classmethod
    def for_paths(cls, paths: Paths, **overrides: Any) -> "Config":
        """A Config whose layout comes from ``paths``, every other field defaulted."""
        base: dict[str, Any] = {
            "paths": paths,
            "root_dir": paths.root,
            "data_dir": paths.root,
            "skills_dir": paths.skills_dir,
            "workspace_dir": paths.workspace,
        }
        return cls(**{**base, **overrides})

    def with_profile(
        self, meta: "ProfileMeta", *, env: Mapping[str, str] | None = None
    ) -> "Config":
        """A deep copy whose path fields are reinterpreted for a profile: data_dir and
        skills_dir land under profiles/<id>, workspace_dir is that profile dir's
        ``workspace/`` subfolder (derived, not user-chosen), and the profile's config.yaml
        overlay is applied (explicit AG2ASSISTANT_* vars in ``env`` still win last).
        root_dir and ``paths`` are unchanged (the global files stay at the root)."""
        cfg = self.model_copy(deep=True)
        cfg.data_dir = self.paths.profile_dir(meta.id)
        cfg.skills_dir = cfg.data_dir / "skills"
        cfg.workspace_dir = cfg.data_dir / "workspace"
        apply_overlay(cfg, cfg.data_dir / "config.yaml")
        # Re-derive the active LLM config from this profile's Active override (ADR 0015),
        # so it wins over the install-wide active; the env re-apply below still wins last.
        try:
            # local imports: both modules import config, so top-level would cycle
            from assistant.llm_configs import LlmConfigStore
            from assistant.settings import profile_settings

            override = profile_settings(cfg.data_dir).get_llm_override()
            if override:
                LlmConfigStore(self.paths).apply_active(cfg, override_id=override)
        except Exception:
            pass
        apply_env_overrides(cfg, env or {})
        return cfg


def read_global_config(paths: Paths) -> dict:
    """The raw global config.yaml document (empty dict when absent/malformed)."""
    return read_yaml(paths.config_yaml)


def update_global_section(paths: Paths, key: str, value) -> None:
    """Read-modify-write one top-level section of the global config.yaml, preserving
    every other key (the file is shared: Config sections, llm_configs, data_dir)."""
    data = read_yaml(paths.config_yaml)
    data[key] = value
    write_yaml(paths.config_yaml, data)


def apply_env_overrides(cfg: Config, env: Mapping[str, str]) -> None:
    """Layer AG2ASSISTANT_* variables from ``env`` on top (highest precedence).

    Path fields are deliberately NOT touched: the on-disk layout is resolved once by
    ``Paths.from_env`` (which reads the same AG2ASSISTANT_DATA_DIR/WORKSPACE), so
    re-applying it here could only make ``cfg.paths`` and ``cfg.root_dir`` disagree."""
    get = env.get
    # Ambient host facts every module below the boundary must be handed, never read:
    # where external CLIs live, and whether a host ACP bridge replaces local spawns.
    # Same split as coding.detect.default_search_path (the boundary for callers with
    # no Config, e.g. the acp-bridge daemon).
    if v := get("PATH"):
        cfg.search_path = [Path(p) for p in v.split(os.pathsep) if p]
    if v := get("AG2ASSISTANT_ACP_BRIDGE"):
        cfg.acp_bridge = v.strip()
    if v := get("AG2ASSISTANT_ACP_BRIDGE_TOKEN"):
        cfg.acp_bridge_token = v.strip()
    if v := get("AG2ASSISTANT_VOICE_PROVIDER"):
        cfg.voice_provider = v.strip()
    if v := get("AG2ASSISTANT_VOICE_MODEL"):
        cfg.voice_model = v.strip()
    if v := get("AG2ASSISTANT_IMAGE_MODEL"):
        cfg.image_model = v.strip()
    if v := get("AG2ASSISTANT_LLM_PROVIDER"):
        cfg.llm.provider = v
    if v := get("AG2ASSISTANT_MODEL"):
        cfg.llm.model = v
    if v := get("AG2ASSISTANT_API_KEY_ENV"):
        cfg.llm.api_key_env = v
    if v := get("AG2ASSISTANT_OPENAI_AUTH_MODE"):
        cfg.llm.auth_mode = v.strip().lower()
    if v := get("AG2ASSISTANT_STREAMING"):
        cfg.llm.streaming = v.strip().lower() not in {"0", "false", "no", "off"}
    if v := get("AG2ASSISTANT_CHAT_TITLES"):
        cfg.gateway.chat_titles = v.strip().lower() not in {"0", "false", "no", "off"}
    if v := get("AG2ASSISTANT_TURN_SUMMARIES"):
        cfg.gateway.turn_summaries = v.strip().lower() not in {"0", "false", "no", "off"}
    if v := get("AG2ASSISTANT_STORE_ATTACHMENTS_ONCE"):
        cfg.gateway.store_attachments_once = v.strip().lower() in {"1", "true", "yes", "on"}
    if v := get("AG2ASSISTANT_CHAT_CACHE_SIZE"):
        try:
            cfg.gateway.chat_cache_size = max(0, int(v))
        except ValueError:
            pass
    if v := get("AG2ASSISTANT_AGGREGATE_MODEL"):
        cfg.llm.aggregate_model = v
    if v := get("AG2ASSISTANT_COMPACT_MODEL"):
        cfg.llm.compact_model = v
    if v := get("AG2ASSISTANT_LLM_TIMEOUT"):
        try:
            cfg.llm.call_timeout_s = float(v)
        except ValueError:
            pass
    if v := get("AG2ASSISTANT_LLM_RETRIES"):
        try:
            cfg.llm.call_retries = int(v)
        except ValueError:
            pass
    if v := get("AG2ASSISTANT_SILENCE_ALERT"):
        try:
            cfg.llm.silence_alert_s = float(v)
        except ValueError:
            pass
    if v := get("AG2ASSISTANT_SILENCE_HALT"):
        try:
            cfg.llm.silence_halt_s = float(v)
        except ValueError:
            pass
    if v := get("AG2ASSISTANT_LOCATION"):
        cfg.agent.location = v
    if v := get("AG2ASSISTANT_REPLY_TIMEOUT"):
        try:
            cfg.gateway.reply_timeout_s = float(v)
        except ValueError:
            pass
    if v := get("AG2ASSISTANT_SANDBOX"):
        cfg.tools.sandbox = v.strip().lower()
    if v := get("AG2ASSISTANT_DOCKER_IMAGE"):
        cfg.tools.docker_image = v
    if v := get("AG2ASSISTANT_DOCKER_NETWORK"):
        cfg.tools.docker_network = v
    if v := get("AG2ASSISTANT_DISABLE_NATIVE_TOOLS"):
        cfg.tools.disable_native = v.strip().lower() not in {"0", "false", "no", "off"}
    if v := get("AG2ASSISTANT_WEB_FETCH_ALLOW_PRIVATE"):
        cfg.tools.web_fetch_allow_private = v.strip().lower() not in {"0", "false", "no", "off"}
    if (v := get("AG2ASSISTANT_SANDBOX_ALLOW_NET")) is not None:
        cfg.tools.sandbox_allow_net = v.strip().lower() in {"1", "true", "yes", "on"}
    if v := get("AG2ASSISTANT_AGGREGATE_EVERY_N"):
        try:
            cfg.memory.aggregate_every_n_turns = int(v)
        except ValueError:
            pass
    for env_name, field_name, cast in (
        ("AG2ASSISTANT_TRIM_IDLE_SECONDS", "stub_tool_results_after_idle_s", float),
        ("AG2ASSISTANT_TRIM_KEEP_CHARS", "stub_keep_result_chars", int),
        ("AG2ASSISTANT_TRIM_MIN_CHARS", "stub_min_result_chars", int),
    ):
        if v := get(env_name):
            try:
                setattr(cfg.memory, field_name, cast(v))
            except ValueError:
                pass
    if v := get("AG2ASSISTANT_TRIM_EXCLUDE_TOOLS"):
        cfg.memory.stub_exclude_tools = [name.strip() for name in v.split(",") if name.strip()]
    if v := get("AG2ASSISTANT_COMPACT_TIMEOUT"):
        try:
            seconds = float(v)
        except ValueError:
            seconds = math.nan
        if math.isfinite(seconds) and seconds > 0:  # 0 would fail every compaction
            cfg.memory.compact_timeout_s = seconds
    if v := get("AG2ASSISTANT_COMPACT_MAX_TOKENS"):
        try:
            cfg.memory.compact_max_tokens = int(v)
        except ValueError:
            pass
    # AG2ASSISTANT_LLM_PROVIDER may have just moved the provider: re-derive the model
    # and key env var unless this layering (or an earlier one) named them.
    apply_provider_defaults(cfg.llm)


def tz_unset_in_container(env: Mapping[str, str], *, marker: Path = _CONTAINER_MARKER) -> bool:
    """True when containerised with no TZ set — i.e. silently running on UTC.

    Scheduled tasks are wall-clock local, so this is the one configuration where the
    clock is probably not the one the user means. The startup banner and the agent's
    environment block both key off this predicate (via ``Config``) so they cannot
    disagree. ``marker`` is the file that says "containerised".
    """
    return marker.exists() and not env.get("TZ")


def resolve_config(env: Mapping[str, str], paths: Paths) -> Config:
    """Resolve a Config from defaults ← config.yaml ← ``env`` (env wins).

    Pure: the only environment it sees is ``env`` and the only layout is ``paths``.
    The saved secrets' env overlay lands on ``cfg.secret_env`` (and feeds the
    AG2ASSISTANT_* layering) so nothing downstream has to read the process env."""
    data = read_yaml(paths.config_yaml)
    data.pop("data_dir", None)  # Paths already resolved the layout
    cfg = Config.for_paths(paths, **data)
    # Derive the active named LLM configuration onto the flat cfg.llm fields
    # (provider/model/provider_options) so model_config & friends stay untouched.
    # Lazy import breaks the cycle; a malformed store is swallowed like a malformed
    # config.yaml — the flat defaults then apply.
    try:
        from assistant.llm_configs import LlmConfigStore  # local: import cycle

        LlmConfigStore(paths).apply_active(cfg)
    except Exception:
        pass
    try:
        from assistant.secrets import SecretStore  # local: import cycle

        cfg.secret_env = SecretStore(paths).merged_env(env)
    except Exception:
        pass
    # Saved secrets may carry AG2ASSISTANT_* values too, but an explicit env entry
    # always wins over the store.
    apply_env_overrides(cfg, {**cfg.secret_env, **dict(env)})
    # The pin is the deployment's own model choice: ``env`` only (a Secret's env is user
    # data), and only a named model (a provider alone pins no model) — ADR 0025.
    cfg.llm.env_pinned = bool(env.get("AG2ASSISTANT_MODEL", "").strip())
    cfg.tz_unset_in_container = tz_unset_in_container(env)
    return cfg


def load_config() -> Config:
    """The entry-point boundary: the one place that reads os.environ and Path.home()
    for configuration. Everything below takes the resolved Config/Paths."""
    paths = Paths.from_env(os.environ, Path.home())
    return resolve_config(os.environ, paths)
