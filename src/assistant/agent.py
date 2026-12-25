"""AG2 Assistant agent built on AG2."""

import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Literal

from ag2 import Agent, tool
from ag2.assembly import AssemblerMiddleware
from ag2.config import (
    AnthropicConfig,
    GeminiConfig,
    ModelProvider,
    OllamaConfig,
    OpenAICompletionsConfig,
    OpenAIResponsesConfig,
)
from ag2.middleware import HaltCheckMiddleware, Middleware
from ag2.middleware.base import MiddlewareFactory
from ag2.policies import AlertPolicy, ConversationPolicy, WorkingMemoryPolicy
from ag2.tools import LocalEnvironment, SkillSearchToolkit
from ag2.tools.skills import LocalRuntime, SkillPlugin
from pydantic import Field

from assistant.a2ui import CardCatalog
from assistant.a2ui_skill import A2UISkillRuntime
from assistant.card_author import CardAuthorRuntime
from assistant.codex_auth import BACKEND_BASE, CodexAuth, default_headers
from assistant.coding import acp_provider
from assistant.compaction import (
    BudgetedModelConfig,
    CheckpointMiddleware,
    CompactingAgent,
    CompactionLimits,
    SkillCatalogMiddleware,
    SkillResolver,
    read_compaction_source,
)
from assistant.config import Config, SharedMemory, load_config
from assistant.folders import FolderStore
from assistant.hitl import Asker, build_hitl_hook
from assistant.integrations.google_auth import GoogleAuth
from assistant.llm_configs import ProviderLibraryMissing, require_provider_library
from assistant.media_uploads import MediaUploads, ReferenceCache, UploadingModelConfig
from assistant.memory import (
    build_compaction_config,
    build_knowledge_config,
    build_profile_store,
    knowledge_plugin,
    read_profile_sync,
    remember_note,
)
from assistant.middleware import (
    ACPInstructionsMiddleware,
    CitationMarkerMiddleware,
    LLMRetryMiddleware,
    LLMTimeoutMiddleware,
)
from assistant.model_params import validate_anthropic_options
from assistant.observability import agent_logging_middleware, log_suppressed
from assistant.observers import build_observers
from assistant.permissions import PermissionManager, PermissionStore
from assistant.resources import OwnedSqliteStore, ProfileResources, SharedEnvironment, fingerprint
from assistant.screen_skill import ScreenSkillRuntime
from assistant.secrets import DEFAULT_OLLAMA_BASE, KEY_ENV, OLLAMA_BASE_ENV
from assistant.self_tools import build_self_tools
from assistant.settings import profile_settings
from assistant.skills import (
    SKILL_BLOCKED,
    DiscoveredSkill,
    FilteredSkillRuntime,
    SkillStateStore,
    skill_origin,
)
from assistant.stub_tool_results import StubOldToolResultsMiddleware, stub_old_tool_results
from assistant.tools import build_agent_tools, isolated_environment
from assistant.tools.approval import require_command_approval
from assistant.tools.docker_sandbox import build_docker_skill_runtime, docker_available
from assistant.tools.mcp import build_mcp_tools

logger = logging.getLogger(__name__)

# Default model for memory aggregation and background work, overridden by aggregate_model.
# Ollama uses the main model because a different local model may not be installed.
_DEFAULT_AGGREGATE_MODEL = {
    "gemini": "gemini-4-hydrogen",
    "anthropic": "claude-haiku-4-5-20251001",
    "openai": "gpt-5-mini",
}
# Default model for history-compaction summaries, overridden by compact_model.
_DEFAULT_COMPACT_MODEL = {"gemini": "gemini-4-hydrogen"}

# Providers that are a coding CLI driven over ACP rather than an HTTP API: the
# model config comes from acp_provider.BUILDERS and the per-call timeout does not
# apply (see _build_middleware). Kept as a plain tuple so the branch below can be
# taken without importing the coding package.
ACP_PROVIDERS = ("claude_code", "codex")


def model_config(config: Config, model: str | None = None):
    """Build the AG2 ModelConfig for the configured provider.

    `model` overrides `config.llm.model` (used for the cheaper aggregation pass).
    The API key comes from ``config.secret_env`` by the provider's conventional var
    (the secrets store contributes it at resolve time), not the fixed api_key_env field.

    `config.llm.provider_options[provider]` (Settings → Model & Keys → Advanced, or
    config.json) is merged into the provider config's kwargs LAST, so any of its
    constructor settings — base_url, temperature, timeout, even api_key — can be
    set or overridden. A base_url is what points the OpenAI/Anthropic clients at
    OpenAI-API-compatible servers (llama.cpp, vLLM, LM Studio, LiteLLM).
    """
    model = model or config.llm.model
    provider = config.llm.provider.lower()
    api_key = config.secret_env.get(KEY_ENV.get(provider, config.llm.api_key_env), "")
    opts: dict[str, Any] = dict(config.llm.provider_options.get(provider) or {})
    if provider in ACP_PROVIDERS:
        # Coding CLI over ACP: the CLI's own disk login is the auth (no key),
        # and the entry's Advanced options are ACPConfig constructor overrides.
        return acp_provider.BUILDERS[provider](config, model=model, options=opts)
    if provider == "anthropic":
        validate_anthropic_options(opts)  # a bad option is refused before the library check
    require_provider_library(provider)
    if provider == "anthropic":
        anthropic_kwargs: dict[str, Any] = {
            "model": model,
            "api_key": api_key,
            "streaming": config.llm.streaming,
            **opts,
        }
        return AnthropicConfig(**anthropic_kwargs)
    if provider == "openai":
        if config.llm.auth_mode == "subscription":
            # "Sign in with ChatGPT": route requests through the ChatGPT backend on
            # the user's Codex/ChatGPT subscription instead of a pay-per-token key.
            # The OAuth access token rides as api_key (SDK → Authorization: Bearer);
            # the account id + Codex headers go via default_headers. See codex_auth
            # (unofficial / gray-area vs OpenAI ToS). ensure_fresh refreshes the token.
            # best-effort (never raises) — building the agent must not 500 a reload
            # when the token can't be refreshed; the turn then fails with the real
            # OpenAI error (e.g. unsupported_country) instead.
            creds = CodexAuth(config.paths).creds_best_effort()
            # Advanced options (temperature, max_output_tokens, ...) merge first;
            # everything the subscription OWNS is forced afterwards, so options can
            # neither point elsewhere nor leak a key: the endpoint/token/headers are
            # the backend's contract, streaming is REQUIRED by it ("Stream must be
            # set to true") and response storage rejected ("Store must be set to
            # false") — both found live; the Codex CLI sends the same. "api" is our
            # own surface switch and meaningless here.
            sub_kwargs: dict[str, Any] = {
                **{k: v for k, v in opts.items() if k != "api"},
                "model": model,
                "api_key": creds.access_token,
                "base_url": BACKEND_BASE,
                "default_headers": default_headers(creds),
                "streaming": True,
                "store": False,
            }
            return OpenAIResponsesConfig(**sub_kwargs)
        # OpenAI's Responses API (their preferred surface; also enables the native
        # image_generation tool). A custom base_url flips the default to the Chat
        # Completions API instead: OpenAI-compatible servers (llama.cpp, vLLM,
        # LM Studio) implement /v1/chat/completions far more reliably than
        # /v1/responses. Pin either with "api": "responses" | "chat" in the options.
        api = str(opts.pop("api", "") or "").lower()
        if not api:
            api = "chat" if opts.get("base_url") else "responses"
        if api not in ("responses", "chat", "chat_completions"):
            raise ValueError(f'openai option "api" must be "responses" or "chat", not {api!r}')
        kwargs: dict[str, Any] = {
            "model": model,
            "api_key": api_key,
            "streaming": config.llm.streaming,
            **opts,
        }
        if api == "responses":
            return OpenAIResponsesConfig(**kwargs)
        return OpenAICompletionsConfig(**kwargs)
    if provider == "ollama":
        # Ollama config for the local host.
        ollama_kwargs: dict[str, Any] = {
            "model": model,
            "host": config.secret_env.get(OLLAMA_BASE_ENV, DEFAULT_OLLAMA_BASE),
            "streaming": config.llm.streaming,
            **opts,
        }
        return OllamaConfig(**ollama_kwargs)
    files_url = str(opts.pop("files_url", None) or "").strip()
    # Generous output budget so long research notes / briefings aren't truncated
    # mid-sentence. Gemini counts thinking tokens against max_output_tokens, so
    # this must cover reasoning plus the full report text.
    gemini_kwargs: dict[str, Any] = {
        "model": model,
        "api_key": api_key,
        "api_version": "v1beta",
        "max_output_tokens": 32768,
        "streaming": config.llm.streaming,
        **opts,
    }
    gemini_config = GeminiConfig(**gemini_kwargs)
    if not files_url:
        return gemini_config
    if not opts.get("api_key"):
        # The shared key goes to a custom endpoint only when the configuration references it.
        logger.warning("files_url is ignored: the model configuration has no key of its own")
        return gemini_config
    return UploadingModelConfig(
        gemini_config,
        MediaUploads(
            files_url,
            opts["api_key"],
            gemini_kwargs["model"],
            ReferenceCache(config.paths.uploads_db),
        ),
    )


class MissingProviderModelConfig:
    """A ModelConfig stand-in for a provider whose library is not installed: it
    carries the provider and model, and every client call raises the install hint."""

    def __init__(self, config: Config, model: str | None, error: ProviderLibraryMissing) -> None:
        self._provider = ModelProvider(config.llm.provider.lower())
        self._model = model or config.llm.model
        self._error = error

    @property
    def provider(self) -> ModelProvider:
        return self._provider

    @property
    def model(self):
        return self._model

    def copy(self):
        return self

    def create(self):
        raise self._error

    def create_files_client(self):
        raise self._error


class RefreshingModelConfig:
    """A constructor policy whose subscription client reads the current credential file."""

    def __init__(self, config: Config, factory: Callable, model: str | None = None) -> None:
        self._config = config
        self._factory = factory
        self._model = model
        self._initial = factory(config, model)

    @property
    def provider(self):
        return self._initial.provider

    @property
    def model(self):
        return self._initial.model

    def copy(self):
        return self

    def create(self):
        return self._factory(self._config, self._model).create()

    def create_files_client(self):
        return self._factory(self._config, self._model).create_files_client()


def _build_middleware(config: Config) -> list[MiddlewareFactory]:
    """The per-agent LLM middleware stack for this provider."""
    middleware: list[MiddlewareFactory] = [
        agent_logging_middleware(),  # per-turn LLM/tool logs → ag2assistant.log
        CitationMarkerMiddleware(),
        # Retry a failed call before it kills the attempt/task. Listed BEFORE
        # the timeout so it wraps it (AG2 nests later middleware closer to the
        # call): each retry re-enters the timeout, getting a fresh window. A
        # transient hang or 429/5xx becomes a hiccup, not a failure.
        LLMRetryMiddleware(config.llm.call_retries),
    ]
    if config.llm.provider.lower() not in ACP_PROVIDERS:
        # Wall-clock ceiling per LLM call: a hung/stalled provider call raises
        # instead of awaiting forever (the incident's silent 2-hour hang). NOT
        # for the CLI agent: there one "call" is the CLI agent's whole inner
        # tool loop, so the per-call ceiling is ACPConfig.turn_timeout; the
        # silence watchdog covers wedges.
        middleware.append(LLMTimeoutMiddleware(config.llm.call_timeout_s))
    else:
        middleware.append(ACPInstructionsMiddleware())
    return middleware


def _default_aggregate_model(config: Config) -> str | None:
    """The provider's cheap-tier default for background work — suppressed when the
    provider is pointed at a custom base_url (an OpenAI-compatible server won't
    serve OpenAI's model names; reuse the main model instead, like Ollama)."""
    provider = config.llm.provider.lower()
    if (config.llm.provider_options.get(provider) or {}).get("base_url"):
        return None
    return _DEFAULT_AGGREGATE_MODEL.get(provider)


def compact_model(config: Config) -> str | None:
    """The compaction summary model; None compacts with the Turn's model."""
    provider = config.llm.provider.lower()
    if config.llm.compact_model or (config.llm.provider_options.get(provider) or {}).get(
        "base_url"
    ):
        return config.llm.compact_model
    return _DEFAULT_COMPACT_MODEL.get(provider)


def cheap_model(config: Config) -> str | None:
    """A faster/cheaper model for bulk work (research subtasks, verification)."""
    return config.llm.aggregate_model or _default_aggregate_model(config)


def bundled_skills_dir():
    """Directory of first-party skills shipped with AG2 Assistant (read-only)."""
    return Path(__file__).parent / "skills"


def build_skills_runtime(config: Config):
    """The runtime backing skill discovery, load, and script execution.

    Skills install into ``config.skills_dir``. Profile runtimes inherit the Global
    skills directory read-only, and every runtime inherits Bundled first-party
    skills. Search order is Profile → Global → Bundled.

    When the Docker sandbox is selected (`config.tools.sandbox == "docker"`),
    skill *scripts* run inside a one-shot, bind-mounted container — so untrusted
    skill code can't reach the user's files. Storage/discovery stay local.
    """
    config.skills_dir.mkdir(parents=True, exist_ok=True)
    global_skills = config.root_dir / "skills"
    extra = []
    if config.skills_dir.resolve() != global_skills.resolve():
        extra.append(str(global_skills))
    extra.append(str(bundled_skills_dir()))

    if config.tools.sandbox == "docker":
        if docker_available(config.search_path):
            return build_docker_skill_runtime(
                install_dir=config.skills_dir,
                blocked=SKILL_BLOCKED,
                image=config.tools.docker_image,
                network=config.tools.docker_network,
                extra_paths=extra,
            )

    return LocalRuntime(dir=str(config.skills_dir), blocked=SKILL_BLOCKED, extra_paths=extra)


def _availability(config: Config) -> Callable[[DiscoveredSkill], bool]:
    """The availability predicate every skill view is filtered by, whichever runtime
    discovered the skill: default-on unless the store turns the name off here."""
    store = SkillStateStore(config.root_dir)
    profile = config.data_dir.name
    profile_root = config.skills_dir if config.data_dir != config.root_dir else None
    return lambda skill: store.is_available(
        skill.name,
        profile,
        origin=skill_origin(skill.location, bundled_skills_dir(), profile_root),
    )


def resolve_skills(config: Config, runtime):
    """`runtime` filtered down to the skills resolved available for `config`.

    This is the single resolution seam (ADR 0016): a skill turned off in the
    install-wide `SkillStateStore`, or suppressed for this profile, is absent from
    the view and unloadable through it. No other code path decides availability.
    Resolution is **default-on** (a skill is available unless a record turns it
    off) — the inverse of a Folders Grant; see `SkillStateStore` for why not to
    "fix" that. `.skills` on the result is what an agent build would see.
    """
    return FilteredSkillRuntime(runtime, _availability(config))


def resolve_a2ui_skill(config: Config):
    """The A2UI Skill (ADR 0038) behind that same predicate, over its own
    `CardCatalog`, so the Card catalog is disclosed and turned off like any Bundled skill."""
    return FilteredSkillRuntime(A2UISkillRuntime(CardCatalog(config)), _availability(config))


SKILL_USAGE_GUIDANCE = """The following skills provide specialized instructions for specific tasks.
When a task matches a skill, follow its instructions. Call load_skill(name) before
using it only if its full instructions are missing from the current context or there
is evidence they changed. Reuse unchanged instructions and resource text already in
the current context across messages; a new message alone does not require reloading.
Use read_skill_resource only for references you need that are missing or changed.
A catalog entry or compaction summary is not the full instructions or resource text.
After compaction, reload only the needed texts that are no longer fully present.
If a skill, resource or Card definition changed, read its current version before use.
Read mutable user data and current file state separately when the task requires it.
"""


def build_skills_plugin(
    config: Config, runtime, *, catalog=None, snapshot: bool = False, drafts=None, preview=None
):
    """Build progressive disclosure and activation tools over resolved Skill availability."""
    author = FilteredSkillRuntime(
        CardAuthorRuntime(drafts, catalog or CardCatalog(config)),
        _availability(config),
        snapshot=snapshot,
    )
    screens = FilteredSkillRuntime(
        ScreenSkillRuntime(config, catalog or CardCatalog(config), drafts=drafts, preview=preview),
        _availability(config),
        snapshot=snapshot,
    )
    if snapshot:
        runtime.invalidate()
        views = FilteredSkillRuntime(
            A2UISkillRuntime(catalog or CardCatalog(config)),
            _availability(config),
            snapshot=True,
        )
        files = FilteredSkillRuntime(runtime, _availability(config), snapshot=True)
    else:
        views = resolve_a2ui_skill(config)
        files = resolve_skills(config, runtime)
    plugin = SkillPlugin(author, screens, views, files)
    plugin.add_middleware(
        Middleware(SkillCatalogMiddleware, resolver=SkillResolver([author, screens, views, files]))
    )
    # Keep AG2's catalog and activation tools with context-aware reading instructions.
    plugin._system_prompt = [
        SKILL_USAGE_GUIDANCE + part[part.index("<available_skills>") :]
        if "<available_skills>" in part
        else part
        for part in plugin._system_prompt
    ]
    return plugin


def build_skills_install_tools(
    config: Config, runtime, *, toolkit_factory: Callable = SkillSearchToolkit
) -> list:
    """Build registry tools writing to the runtime's Skill directories.
    install_skill asks through the same command approval as run_code."""
    toolkit = toolkit_factory(runtime)
    return [
        toolkit.search_skills(),
        toolkit.install_skill(middleware=[require_command_approval()]),
        toolkit.remove_skill(),
    ]


# Always-on behavioural guidance, kept separate from the (user-customisable)
# persona so it applies even when someone overrides the system prompt.
BEHAVIOR_GUIDANCE = (
    "Do what the user asks directly, with the tools you actually have. Every tool "
    "describes what it covers and what it does not — read those descriptions and "
    "pick the one whose remit fits the request. A specialist tool is the fast, "
    "reliable path for the job it names; where it doesn't reach, your general "
    "research tools do. Reach for a tool rather than answering from memory whenever "
    "the answer depends on the real world right now.\n"
    "Do not answer a question a tool could answer by guessing, and do not press an "
    "unrelated tool into service to look successful. When something is genuinely out "
    "of reach — a tool fails, a resource isn't found, access is denied, or nothing "
    "you have covers it — deliver whatever you legitimately could, say plainly what "
    "you could not do and why, and ask how they'd like to proceed. An honest gap is "
    "always better than an invented answer.\n"
    "When a packaged skill in <available_skills> matches the request, prefer it: it "
    "is the curated path, and one structured call beats many guesswork searches.\n"
    "Running code and shell commands is for when the user wants code run, a command "
    "executed, or their own local files worked on. It is not a way to look around, "
    "orient yourself, inspect your environment, or work around a tool that failed.\n"
    "You cannot watch video or listen to audio unless a tool you hold accepts it. If "
    "asked about a video link, say so and offer to work from the page or from a "
    "transcript the user provides."
)


def behavior_guidance() -> str:
    return BEHAVIOR_GUIDANCE


# Shown only to an agent that actually holds Google tools — their content lives in
# the cloud, so it is reached through those tools rather than the local filesystem.
GOOGLE_GUIDANCE = (
    "The user's Google content (Gmail, Calendar, Drive/Docs/Sheets) lives in the "
    "cloud, not on this machine: reach it with the Google tools you hold, never with "
    "shell commands, code, or local file paths, and never invent a path. An item is "
    "addressed by id — search for it to get the id before reading it, and a link the "
    "user pastes can be passed straight to the reader."
)


# Describes the whole system to the one universal agent, so it knows what it can
# do and reaches for its system tools to find things / act — on any surface.
CAPABILITY_GUIDANCE = (
    "You are AG2 Assistant — ONE assistant the user works with everywhere: a web chat, a "
    "task's own page, and messaging channels (Telegram, etc.). It must always feel "
    "like the same entity. You can:\n"
    "- Chat and use your tools (web search/fetch, code, local files, and the user's "
    "Google when connected) to answer or act directly for small things.\n"
    "{task_guidance}\n"
    "- Look things up with your system tools instead of needing them in context: list/"
    "get tasks, list/read past conversations{open_questions}.\n"
    "- Answer with a rich information experience where possible: a rich view when a "
    "skill offers one that fits, otherwise well-structured markdown (headings, lists, "
    "tables, links).\n"
    "When the user asks what exists or its status ('what tasks do I have?', 'how's X "
    "going?', 'what did we discuss?'), USE a tool to check — never say you can't see "
    "it. Prefer doing small things now; spin up a task for big or long-running jobs."
)


# Tells the agent how its long-term memory works, so it stops claiming it "can't"
# save anything. Included whenever memory is on (the default everywhere).
MEMORY_GUIDANCE = (
    "You have long-term memory of the user that persists across every conversation "
    "and surface. You learn it automatically as you chat (it's distilled in the "
    "background), and what you've learned so far is given to you at the start of "
    "each conversation. When the user explicitly asks you to remember something, or "
    "states a lasting preference, call the `remember` tool to save it right away — "
    "never claim you have no way to remember. The user can also view and edit this "
    "memory themselves in Settings → Advanced."
)


_NOTE_FIELD = Field(
    description="The durable preference or fact about the user to save, "
    "in your own concise words (e.g. 'Always include citations and "
    "source links in research answers')."
)
_CATEGORY_FIELD = Field(
    description="Which part of the profile this belongs under: "
    "how=how they like things done; when=timing/cadence/scheduling; "
    "dislikes=things to avoid or past corrections; "
    "writing=tone/phrasing for emails & messages."
)


def build_memory_tool(store_path, user_store_path, *, shared: SharedMemory = "read_write"):
    """A tool the agent calls to save an explicit user preference/fact to long-term
    memory immediately (the passive aggregator otherwise only updates every few
    turns, and won't reliably capture a one-off 'remember this').

    Two layers, chosen by the tool's ``scope`` argument:
      - ``store_path`` is THIS profile's ``profile.db`` — persona-scoped memory;
      - ``user_store_path`` is the shared ``root_dir/user.db`` — the universal
        "who the user is" memory read by EVERY profile.
    Unless ``shared`` is "read_write" the tool has no ``scope`` and writes only
    ``store_path``."""

    async def save(target, note, category, where) -> str:
        try:
            await remember_note(target, note, category)
        except Exception as exc:  # surface a clear failure rather than a tool error
            return f"Could not save to memory: {exc}"
        return f"Saved to {where} (under '{category}')."

    if shared != "read_write":

        @tool(name="remember")
        async def remember_in_profile(
            note: Annotated[str, _NOTE_FIELD],
            category: Annotated[
                Literal["how", "when", "dislikes", "writing"], _CATEGORY_FIELD
            ] = "how",
        ) -> str:
            """Save a durable preference or fact about the user to this profile's memory now.

            Use when the user says "remember ...", "from now on ...", or states a
            lasting preference. NOT for one-off task details. What you save is injected
            into future conversations in this profile and is viewable/editable by the
            user in Settings → Memory.
            """
            return await save(store_path, note, category, "this profile's memory")

        return remember_in_profile

    @tool
    async def remember(
        note: Annotated[str, _NOTE_FIELD],
        category: Annotated[Literal["how", "when", "dislikes", "writing"], _CATEGORY_FIELD] = "how",
        scope: Annotated[
            Literal["profile", "universal"],
            Field(
                description="Which memory layer to write to. "
                "universal = a lasting fact about the user AS A PERSON, true in any "
                "context regardless of which persona they're using (their name, "
                "location, timezone, family, health constraints, how they write). "
                "profile = a preference, correction, or bit of context for the work "
                "THIS persona does (how they want answers here, tools they favour). "
                "Default 'profile'; choose 'universal' only for genuine identity facts."
            ),
        ] = "profile",
    ) -> str:
        """Save a durable preference or fact about the user to long-term memory now.

        Use when the user says "remember ...", "from now on ...", or states a
        lasting preference. NOT for one-off task details. Pick `scope`: 'universal'
        for who-they-are identity facts shared across every profile, 'profile' for
        this persona's own preferences. What you save is injected into future
        conversations and is viewable/editable by the user in Settings → Memory.
        """
        if scope == "universal":
            return await save(user_store_path, note, category, "shared 'who you are' memory")
        return await save(store_path, note, category, "this profile's memory")

    return remember


def environment_context(config: Config) -> str:
    """Live environment context (date, time, location) for the agent.

    Local date/time is read from the system clock at call time; location comes
    from config if set. Passed each turn.

    When the timezone is probably wrong (container, no TZ) one line is added asking the
    agent to name the zone as it confirms a schedule, so "6:00 AM UTC" gives the user
    something to notice. It is deliberately omitted otherwise: once the clock is right,
    repeating "AEST" on every reply is noise, and this text ships on every turn.
    """
    now = datetime.now().astimezone()
    when = now.strftime("%A, %d %B %Y, %-I:%M %p")
    tz = now.strftime("%Z")
    offset = now.strftime("%z")  # e.g. +1000
    off = f"UTC{offset[:3]}:{offset[3:]}" if offset else ""
    lines = [f"- Current date and time: {when} {tz} ({off})".rstrip()]
    if config.agent.location:
        lines.append(f"- User location: {config.agent.location}")
    if config.tz_unset_in_container:
        lines.append("- Tasks fire in this timezone — say it when confirming a time.")
    return "Environment (live):\n" + "\n".join(lines)


def stable_environment(config: Config) -> str:
    """Environment text that stays the same between turns; user messages carry the time."""
    now = datetime.now().astimezone()
    offset = now.strftime("%z")
    lines = [
        "- A user message may end with [Sent: <date, time> UTC]. The most recent stamp is "
        "the current UTC time, to the minute. Convert times to the user's time zone when "
        "you show them; ask if you don't know it. Don't repeat stamps in replies.",
        f"- Tasks fire on this clock: {now:%Z} (UTC{offset[:3]}:{offset[3:]}).",
    ]
    if config.agent.location:
        lines.append(f"- User location: {config.agent.location}")
    if config.tz_unset_in_container:
        lines.append("- Say the timezone when confirming a task's time.")
    return "Environment:\n" + "\n".join(lines)


def universal_memory_guidance(config: Config) -> str:
    """The shared "who the user is" document as a system-prompt part, or "" when it's
    empty. Read FRESH each turn from ``config.root_dir / "user.db"`` (mirroring
    ``focuses_guidance``'s read-settings-per-turn pattern) so an edit or a
    remember(scope="universal") shows up on the next turn without a reload — and so
    EVERY profile's agent injects the same identity facts. Empty doc or a profile
    whose ``memory.shared`` is "off" → no section."""
    if config.memory.shared == "off":
        return ""
    try:
        doc = read_profile_sync(config.root_dir / "user.db")
    except Exception:
        return ""
    if not doc.strip():
        return ""
    return "Who the user is (shared across all profiles):\n" + doc.strip()


def focuses_guidance(config: Config) -> str:
    """The profile's focus areas as a persona line, or "" when none are set.

    Focuses are a per-profile persona attribute chosen in onboarding / Settings and
    persisted to that profile's ``config.yaml``. Read here (mirroring core.py's
    ``profile_settings(config.data_dir)`` pattern) so a reference-swap reload picks up
    changes on the next turn. Empty focuses → no line at all."""
    try:
        focuses = profile_settings(config.data_dir).get_focuses()
    except Exception:
        return ""
    if not focuses:
        return ""
    return "The user's focus areas for this profile: " + ", ".join(focuses) + "."


def workspace_guidance(config: Config) -> str:
    """Tell the agent about its working file space (only when it has the file tools)."""
    return (
        "You have a persistent working folder (your workspace) where you can save "
        "and organise files for the user: use write_file to create a file (e.g. a "
        "markdown report), update_file to edit one, find_files to list them, and "
        "delete_file to remove one. Paths are relative to the workspace and you may "
        "use subfolders. When asked to produce or save a file, write it there and "
        f"tell the user the filename. Your workspace is at: {config.workspace_dir}."
    )


def chat_turn_timeout_guidance(config: Config) -> str:
    """Tell the universal chat agent the gateway's total turn budget."""
    seconds = config.gateway.reply_timeout_s
    return (
        f"This chat turn must complete within {seconds:g} seconds total, including time waiting "
        "for a user answer, model calls, and tool execution. Before work that might exceed that "
        "budget (such as recursive filesystem scans), use a bounded or shallow probe first. "
        "For substantial or long-running work, create a background task and report its progress; "
        "do not start an unbounded scan or command in this chat turn."
    )


def turn_prompt(
    config: Config,
    memory: bool = True,
    workspace: bool = True,
    google: bool | None = None,
    google_auth: "GoogleAuth | None" = None,
) -> list[str]:
    """Per-turn system prompt: persona + live environment context.

    `ask(prompt=...)` replaces the base prompt for that turn, so we include the
    persona, the always-on behaviour guidance, optional memory guidance, and the
    refreshed environment.

    `google` says whether this agent holds the Google tools; None means "whenever the
    user is signed in". A scoped agent (a task subagent) passes False so it is never
    told to reach for tools its capability list left out.
    """
    parts = [config.agent.system_prompt, BEHAVIOR_GUIDANCE]
    if memory:
        parts.append(MEMORY_GUIDANCE)
        universal = universal_memory_guidance(config)  # shared "who the user is" (root/user.db)
        if universal:
            parts.append(universal)
    if workspace:
        parts.append(workspace_guidance(config))
    try:
        ready = (google_auth or GoogleAuth(config.paths)).google_ready()
        if ready if google is None else google:
            parts.append(GOOGLE_GUIDANCE)
    except Exception as exc:
        log_suppressed("google token check for turn prompt", exc)
    parts.append(environment_context(config))
    return parts


def universal_turn_prompt(
    config: Config,
    surface: str = "",
    *,
    google: bool | None = None,
    open_questions: bool = True,
    local_timed_tasks: bool = True,
) -> list[str]:
    """Per-turn prompt for the universal agent: behaviour + capability map + (Google
    when signed in) + the SURFACE it's being addressed on + stable env. It follows the
    agent's own system prompt (persona + plugins), which the caller puts first.

    `surface` is a short paragraph the caller builds describing where the user is
    (web chat / new-task box / a specific task + its state / a channel) so the one
    agent has the right local context without changing identity.
    """
    parts = [
        BEHAVIOR_GUIDANCE,
        CAPABILITY_GUIDANCE.format(
            open_questions=", and list/answer open questions" if open_questions else "",
            task_guidance=(
                "- Run background TASKS for substantial or multi-step work: create them, "
                "schedule them (one-off or recurring — standard 5-field cron, e.g. "
                "'0 9 * * 1-5'), inspect and edit them (add subtasks or deliverables, "
                "change the objective), reschedule, run now, cancel, or archive."
                if local_timed_tasks
                else "- Create, inspect, edit, and run background TASKS on demand. "
                "Local timed tasks are disabled. Do not promise timed runs through these "
                "task tools or silently replace a requested reminder with an on-demand task."
            ),
        ),
        chat_turn_timeout_guidance(config),
        MEMORY_GUIDANCE,
        workspace_guidance(config),  # the universal agent always has the file tools
    ]
    universal = universal_memory_guidance(config)  # shared "who the user is" (root/user.db)
    if universal:
        parts.append(universal)
    focuses = focuses_guidance(config)  # per-profile persona attribute (settings.json)
    if focuses:
        parts.append(focuses)
    try:
        if GoogleAuth(config.paths).google_ready() if google is None else google:
            parts.append(GOOGLE_GUIDANCE)
    except Exception as exc:
        log_suppressed("google token check for universal prompt", exc)
    if surface:
        parts.append(surface)
    parts.append(stable_environment(config))
    return parts


def create_agent(
    config: Config | None = None,
    memory: bool = True,
    platform: str = "cli",
    knowledge_store=None,
    skills: bool = True,
    asker=None,
    single_shot: bool = False,
    capabilities: list[str] | None = None,
    model: str | None = None,
    extra_tools: list | None = None,
    compact: bool = False,
    invocation_only: bool = False,
    model_factory: Callable = model_config,
    extra_plugins: list | None = None,
    default_model=None,
    resources: ProfileResources | None = None,
    environment_factory: Callable | None = None,
    compaction_store=None,
    aggregate_in_turn: bool = True,
) -> Agent:
    """Construct a standalone Agent or a Profile base with invocation-supplied capabilities.
    Standalone resource ownership is available through dependencies or ``agent_session``."""
    if config is None:
        config = load_config()

    owner = None if invocation_only else (resources or ProfileResources())
    factory = model_factory

    def owned_resource(kind, key, factory):
        assert owner is not None
        return owner.acquire(kind, key, factory).value

    def owned_model(config, model=None):
        assert owner is not None
        key = fingerprint([config.llm.model_dump(), config.secret_env, model])
        return owner.acquire("model", key, lambda: factory(config, model)).value

    if owner is not None:
        model_factory = owned_model
    llm_config = None if invocation_only else model_factory(config, model)

    knowledge = None
    assembly: list = []
    agg_model = config.llm.aggregate_model or _default_aggregate_model(config)
    try:
        agg_config = model_factory(config, agg_model) if memory else None
    except ProviderLibraryMissing as exc:
        # The base agent still boots; the first model call reports the missing library.
        agg_config = MissingProviderModelConfig(config, agg_model, exc)
    compact_config = None
    if compact and (summary_model := compact_model(config)):
        try:
            compact_config = model_factory(config, summary_model)
        except ProviderLibraryMissing as exc:
            compact_config = MissingProviderModelConfig(config, summary_model, exc)
    if memory:
        if owner is not None and knowledge_store is None:
            knowledge_store = owned_resource(
                "memory",
                "memory",
                lambda: OwnedSqliteStore(build_profile_store(config.data_dir / "profile.db")),
            )
        knowledge = build_knowledge_config(
            platform=platform,
            store_path=config.data_dir / "profile.db",  # this profile's learned memory
            aggregate_config=agg_config,
            store=knowledge_store,
            every_n_turns=config.memory.aggregate_every_n_turns if aggregate_in_turn else 0,
            on_end=single_shot,
            compact=compact,
            compact_max_tokens=config.memory.compact_max_tokens,
            compaction_limits=CompactionLimits(
                max_tokens=config.memory.compact_max_tokens,
                max_calls=config.memory.compact_max_calls,
                timeout_s=config.memory.compact_timeout_s,
                summary_max_tokens=config.memory.compact_summary_max_tokens,
            ),
            compaction_store=compaction_store,
            compact_config=compact_config,
            store_media=config.gateway.store_attachments_once,
        )
        assembly = [WorkingMemoryPolicy()]
    elif compact:
        # Memory-less agents (task subagents) still get their context bounded.
        knowledge = build_compaction_config(
            max_tokens=config.memory.compact_max_tokens,
            store=compaction_store,
            limits=CompactionLimits(
                max_tokens=config.memory.compact_max_tokens,
                max_calls=config.memory.compact_max_calls,
                timeout_s=config.memory.compact_timeout_s,
                summary_max_tokens=config.memory.compact_summary_max_tokens,
            ),
            model=compact_config,
            store_media=config.gateway.store_attachments_once,
        )

    sandbox_factory = environment_factory or isolated_environment(config.tools.sandbox)
    tools = (
        []
        if invocation_only
        else build_agent_tools(
            config.llm.config_type,
            sandbox=config.tools.sandbox,
            docker_image=config.tools.docker_image,
            docker_network=config.tools.docker_network,
            capabilities=capabilities,
            workspace_dir=config.workspace_dir,
            config=config,  # enables generate_image (needs provider/keys)
            builtin=config.llm.builtin_tools,
            environment_factory=lambda **kwargs: owned_resource(
                "sandbox",
                fingerprint(kwargs),
                lambda: SharedEnvironment(sandbox_factory(**kwargs)),
            ),
            local_environment_factory=lambda: owned_resource(
                "local", "local", lambda: SharedEnvironment(LocalEnvironment())
            ),
            mcp_factory=lambda servers: [
                owned_resource("mcp", fingerprint(server), lambda: build_mcp_tools([server])[0])
                for server in servers
                if server.get("enabled", True)
            ],
        )
    )
    plugins: list = []
    if not invocation_only and skills and (capabilities is None or "skills" in capabilities):
        # One runtime backs both the disclosure/run plugin and the registry
        # install tools, so an install writes to the store the plugin reads from.
        skills_runtime = build_skills_runtime(config)
        plugins.append(build_skills_plugin(config, skills_runtime))
        tools.extend(build_skills_install_tools(config, skills_runtime))

    # Self-knowledge: read-only tools reporting this agent's own live state (folder
    # access for this persona+chat, what's connected, active model). The bundled
    # `self-knowledge` skill is the static map; these answer the live half. Wired
    # here rather than in build_system_tools so every surface gets them.
    # Chat only, like ask_user: a scoped task subagent answers to the task, not to
    # questions about the product.
    if not invocation_only and capabilities is None:
        settings = profile_settings(config.data_dir, voice_provider=config.voice_provider)
        tools.extend(build_self_tools(config, settings))

    # system tools (retrieval + actions over tasks/chats/questions) — these make
    # the agent "universal": it can know and do everything via tools (create/
    # schedule included; the chat agent no longer needs a separate start_task tool).
    if extra_tools:
        tools.extend(extra_tools)
    if compact:
        tools.append(read_compaction_source)

    # When the profile memory is on, let the agent commit an explicit "remember
    # this" immediately (the passive aggregator alone is slow and may filter it).
    # The tool closes over BOTH stores: THIS profile's ``profile.db`` (persona
    # memory) and the shared ``root_dir/user.db`` (universal "who the user is"
    # memory). With memory.shared "read_write" its `scope` argument picks the layer;
    # otherwise it writes only profile.db.
    if memory:
        tools.append(
            build_memory_tool(
                config.data_dir / "profile.db",
                config.root_dir / "user.db",
                shared=config.memory.shared,
            )
        )

    # One injected authority for all permission decisions (knows the sandbox mode
    # so prompts can say where a command actually runs — host vs container).
    # Commands: the install-wide permissions.json. Folder access: the install-wide
    # Folder registry + this profile's Grants (ADR 0006); the profile's own
    # workspace is implicitly read+write.
    dependencies: dict = {
        PermissionManager: PermissionManager(
            PermissionStore(config.root_dir / "permissions.json"),
            asker=asker,
            sandbox=config.tools.sandbox,
            folders=FolderStore(config.root_dir / "folders.json"),
            profile=config.data_dir.name,
            workspace_dir=config.workspace_dir,
        )
    }
    if owner is not None:
        dependencies[ProfileResources] = owner
    if asker is not None:
        # The ask_user tool pulls the turn's asker from dependencies so the model
        # can pose option-carrying Questions (context.input is string-only).
        dependencies[Asker] = asker

    hitl_hook = None
    if asker is not None:
        hitl_hook = build_hitl_hook(asker)

    middleware = [] if invocation_only else _build_middleware(config)
    # Deliver observer alerts and halt FATAL turns, including memory-less workers.
    middleware.extend(
        [
            Middleware(
                AssemblerMiddleware, policies=[*assembly, AlertPolicy(), ConversationPolicy()]
            ),
            Middleware(HaltCheckMiddleware),
        ]
    )
    trim = None
    if config.memory.stub_tool_results_after_idle_s > 0:
        trim = partial(
            stub_old_tool_results,
            idle_s=config.memory.stub_tool_results_after_idle_s,
            keep_chars=config.memory.stub_keep_result_chars,
            min_chars=config.memory.stub_min_result_chars,
            exclude=config.memory.stub_exclude_tools,
        )
        if not compact:
            middleware.append(Middleware(StubOldToolResultsMiddleware, trim=trim))
    if knowledge is not None:
        plugins.append(knowledge_plugin(knowledge))
    selected_model = default_model or llm_config
    if compact:
        assert knowledge is not None
        if selected_model is not None:
            selected_model = BudgetedModelConfig(selected_model)
    agent_cls = CompactingAgent if compact else Agent
    agent = agent_cls(
        config.agent.name,
        prompt=BEHAVIOR_GUIDANCE if invocation_only else config.agent.system_prompt,
        config=selected_model,
        tools=tools,
        plugins=[*plugins, *(extra_plugins or [])],
        hitl_hook=hitl_hook,
        dependencies=dependencies,
        middleware=middleware,
        observers=build_observers(  # stuck-turn + wedged-turn guards → stream alerts
            silence_alert_s=config.llm.silence_alert_s,
            silence_halt_s=config.llm.silence_halt_s,
        ),
    )
    if compact:
        assert knowledge is not None
        agent.insert_middleware(
            Middleware(
                CheckpointMiddleware,
                strategy=knowledge.compact,
                actor=config.agent.name,
                store=knowledge.store,
                trim=trim,
            )
        )

    return agent


@asynccontextmanager
async def agent_session(config: Config, **kwargs):
    """Construct a standalone Agent and dispose its resources when the caller exits."""
    owner = ProfileResources()
    try:
        yield create_agent(config, resources=owner, **kwargs)
    finally:
        await owner.aclose()


async def ask(
    message: str,
    config: Config | None = None,
    memory: bool = True,
    platform: str = "cli",
    asker=None,
) -> str | None:
    """Send a message to the agent and return the response (single-shot), or None
    when the turn produced no text body."""
    if config is None:
        config = load_config()
    async with agent_session(
        config, memory=memory, platform=platform, asker=asker, single_shot=True, compact=True
    ) as agent:
        reply = await agent.ask(message, prompt=turn_prompt(config))
        return reply.body
