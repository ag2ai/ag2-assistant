"""The optional compaction model: routing, inherited provider params, timeout default."""

from ag2.events import ModelMessage, ModelRequest, ModelResponse
from ag2.stream import MemoryStream

from assistant.agent import cheap_model, compact_model, create_agent
from assistant.compaction import CHECKPOINT_SCHEMA, CompactionLimits
from assistant.config import Config, apply_env_overrides, resolve_config
from assistant.gateway.core import Gateway
from assistant.llm_configs import LlmConfigStore
from assistant.memory import build_compaction_config
from tests.support.apps import compacting_agent
from tests.support.fakes import CheckpointTestConfig


async def _compact_once(turn, override):
    stream = MemoryStream()
    history = []
    for index in range(8):
        history.extend(
            [
                ModelRequest.ensure_request([f"history {index}: " + "x" * 4_000]),
                ModelResponse(ModelMessage(f"reply {index}")),
            ]
        )
    await stream.history.replace(history)
    knowledge = build_compaction_config(max_tokens=4_000, model=override)
    await compacting_agent(turn, knowledge).ask("continue", stream=stream)


def _summaries(config) -> int:
    return sum(1 for r in config.requests if r[2].get("response_schema") is CHECKPOINT_SCHEMA)


async def test_summary_calls_use_the_override_model_when_set():
    turn, override = CheckpointTestConfig("done"), CheckpointTestConfig("unused")
    await _compact_once(turn, override)
    assert _summaries(override) > 0
    assert _summaries(turn) == 0


async def test_summary_calls_use_the_turn_model_when_unset():
    turn = CheckpointTestConfig("done")
    await _compact_once(turn, None)
    assert _summaries(turn) > 0


def _named_gemini(paths, **params):
    store = LlmConfigStore(paths)
    entry = store.save_config(
        {"name": "NEON", "type": "gemini", "model": "main-model", "params": params}
    )
    store.set_active(entry["id"])


def test_compact_model_carries_the_active_configs_thinking_params(paths):
    _named_gemini(paths, thinking_level="low")
    cfg = resolve_config({"AG2ASSISTANT_COMPACT_MODEL": "compact-model"}, paths)
    agent = create_agent(cfg, memory=False, skills=False, compact=True)
    knowledge = next(
        e.middleware.config for e in agent.middleware if hasattr(e.middleware, "config")
    )
    model = knowledge.compact.model
    assert model.model == "compact-model"
    assert model.thinking_level == "low"


def test_memoryful_path_also_gets_the_compact_model(paths):
    _named_gemini(paths, thinking_level="low")
    cfg = resolve_config({"AG2ASSISTANT_COMPACT_MODEL": "compact-model"}, paths)
    agent = create_agent(cfg, memory=True, skills=False, compact=True)
    knowledge = next(
        e.middleware.config
        for e in agent.middleware
        if hasattr(e.middleware, "config") and hasattr(e.middleware.config, "aggregate_trigger")
    )
    assert knowledge.compact.model.model == "compact-model"
    assert knowledge.compact.model.thinking_level == "low"


def _compact_strategy_model(cfg):
    agent = create_agent(cfg, memory=False, skills=False, compact=True)
    knowledge = next(
        e.middleware.config for e in agent.middleware if hasattr(e.middleware, "config")
    )
    return knowledge.compact.model


def test_gemini_compacts_on_hydrogen_and_aggregates_on_neon_by_default(paths):
    cfg = Config.for_paths(paths)
    assert _compact_strategy_model(cfg).model == "gemini-4-hydrogen"
    assert cheap_model(cfg) == "gemini-4-neon"


def test_custom_base_url_leaves_the_turn_model_in_charge(paths):
    cfg = Config.for_paths(paths)
    cfg.llm.provider_options = {"gemini": {"base_url": "http://proxy.local"}}
    assert compact_model(cfg) is None


def test_provider_without_a_default_leaves_the_turn_model_in_charge(paths):
    cfg = Config.for_paths(paths)
    cfg.llm.provider = "ollama"
    assert compact_model(cfg) is None


def test_compact_env_overrides(paths):
    cfg = Config.for_paths(paths)
    assert cfg.llm.compact_model is None
    apply_env_overrides(
        cfg,
        {"AG2ASSISTANT_COMPACT_MODEL": "m", "AG2ASSISTANT_COMPACT_TIMEOUT": "240.5"},
    )
    assert cfg.llm.compact_model == "m"
    assert cfg.memory.compact_timeout_s == 240.5


def test_compaction_timeout_defaults_to_180_seconds(paths):
    assert Config.for_paths(paths).memory.compact_timeout_s == 180
    assert CompactionLimits().timeout_s == 180


def test_compact_model_rebuilds_the_agent_but_not_the_main_model(paths):
    plain = Config.for_paths(paths)
    named = Config.for_paths(paths)
    named.llm.compact_model = "compact-model"
    gw = Gateway(config=plain, memory=False, agent_factory=lambda cfg, **kw: None)
    assert gw._model_key(plain) == gw._model_key(named)
    assert gw._constructor_key(plain) != gw._constructor_key(named)


def test_compact_timeout_env_ignores_non_positive_and_non_finite(paths):
    for bad in ("0", "-5", "nan", "inf", "soon"):
        cfg = Config.for_paths(paths)
        apply_env_overrides(cfg, {"AG2ASSISTANT_COMPACT_TIMEOUT": bad})
        assert cfg.memory.compact_timeout_s == 180, bad
