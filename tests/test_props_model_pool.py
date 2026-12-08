from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from typing import Any
from unittest import mock

import httpx
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from penna.context.config import Config
from penna.context.settings import Settings
from penna.model.client import ModelHTTPError
from penna.model.dialect import EngineProbe
from penna.model.pool import VALID_ROLES, CircuitBreaker, ModelNodeConfig, ModelPool, RoleRouting, resolve_api_key
from penna.model.sampling import Sampling
from penna.runtime import events as ev
from penna.config.defaults import float_constant, int_constant

BREAKER_COOLDOWN_S = float_constant("MODEL_BREAKER_COOLDOWN_S")
BREAKER_FAILURES = int_constant("MODEL_BREAKER_FAILURES")
RETRY_BACKOFF_S = float_constant("MODEL_RETRY_BACKOFF_S")
STREAM_RETRIES = int_constant("MODEL_STREAM_RETRIES")


PROPS = settings(max_examples=40, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
MACHINE = settings(max_examples=40, stateful_step_count=30, deadline=None, derandomize=True, database=None,
                   suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

BASE_URL = "http://gpu.test:8080/v1"
MODEL_NAMES = st.sampled_from(["m1", "m2", "m3", "m4"])
OTHER_ROLES = [r for r in VALID_ROLES if r != "lead"]
MAX_NODES = 1 + len(VALID_ROLES) + (len(VALID_ROLES) - 1)


def fresh_pool() -> ModelPool:
    node = ModelNodeConfig("default", BASE_URL, model="base")
    return ModelPool({"default": node}, RoleRouting(lead="default"))


class RoleSwitching(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.pool = fresh_pool()
        self.expected = {role: "base" for role in VALID_ROLES}
        self.following = set(OTHER_ROLES)

    def set_name(self, role: str, name: str) -> None:
        self.expected[role] = name
        if role == "lead":
            for follower in self.following:
                self.expected[follower] = name
        else:
            self.following.discard(role)

    @rule(role=st.sampled_from(VALID_ROLES), name=MODEL_NAMES)
    def switch_to_a_model(self, role: str, name: str) -> None:
        node = self.pool.role_node_name(role)
        shared = any(self.pool.role_node_name(other) == node for other in VALID_ROLES
                     if other != role and (role != "lead" or other not in self.following))
        before = len(self.pool.models)
        self.pool.switch_role(role, name)
        self.set_name(role, name)
        if not shared:
            assert len(self.pool.models) == before

    @rule(role=st.sampled_from(VALID_ROLES), name=MODEL_NAMES)
    def switch_to_the_base_node_with_a_model(self, role: str, name: str) -> None:
        self.pool.switch_role(role, f"default:{name}")
        self.set_name(role, name)

    @rule(role=st.sampled_from(VALID_ROLES))
    def switch_back_to_the_base_node(self, role: str) -> None:
        self.set_name(role, self.pool.models["default"].name)
        self.pool.switch_role(role, "default")

    @invariant()
    def every_role_has_the_model_it_was_last_given(self) -> None:
        for role in VALID_ROLES:
            assert self.pool.for_role(role).name == self.expected[role], role

    @invariant()
    def node_configs_and_models_agree(self) -> None:
        assert set(self.pool.configs) == set(self.pool.models)
        for name, model in self.pool.models.items():
            assert self.pool.configs[name].model == model.name, name

    @invariant()
    def routing_only_names_existing_nodes_and_the_node_count_stays_bounded(self) -> None:
        for role in VALID_ROLES:
            target = self.pool.routing.get(role)
            assert target == "" or target in self.pool.models
        assert len(self.pool.models) <= MAX_NODES

    @invariant()
    def every_clone_shares_the_server_limit_of_the_base_node(self) -> None:
        limits = {m.semaphore for m in self.pool.models.values()}
        assert len(limits) == 1


TestRoleSwitching = RoleSwitching.TestCase
TestRoleSwitching.settings = MACHINE


@PROPS
@given(toggler=st.sampled_from(VALID_ROLES), sharers=st.sets(st.sampled_from(OTHER_ROLES)), toggles=st.integers(1, 6),
       models=st.lists(MODEL_NAMES, min_size=6, max_size=6))
def test_toggling_a_role_between_a_shared_node_and_a_model_never_piles_up_nodes(toggler, sharers, toggles, models):
    pool = fresh_pool()
    explicit = sharers - {toggler}
    for role in explicit:
        pool.switch_role(role, "default")
    shared = bool(explicit) or toggler != "lead"
    for i in range(toggles):
        pool.switch_role(toggler, models[i])
        assert pool.for_role(toggler).name == models[i]
        pool.switch_role(toggler, "default")
        assert pool.for_role(toggler).name == pool.models["default"].name == ("base" if shared else models[i])
        assert len(pool.models) <= 2
        assert all(pool.for_role(role).name == "base" for role in explicit)


SERVER_URLS = [("a", "http://a.test:8080/v1"), ("a", "http://A.TEST:8080/v1/"), ("b", "http://b.test:8000/v1"),
               ("b", "HTTP://B.test:8000/v1/")]
DIALECT_DEFAULT = {"auto": 2, "generic": 2, "vllm": 8, "llamacpp": 2, "ollama": 2}


@st.composite
def fleets(draw: st.DrawFn) -> dict[str, Any]:
    count = draw(st.integers(1, 4))
    nodes = [dict(server=draw(st.integers(0, 3)), setting=draw(st.one_of(st.none(), st.integers(1, 16))),
                  engine=draw(st.sampled_from(sorted(DIALECT_DEFAULT)))) for _ in range(count)]
    return dict(nodes=nodes, global_limit=draw(st.one_of(st.none(), st.integers(1, 16))),
                slots={server: draw(st.one_of(st.none(), st.integers(1, 16))) for server in ("a", "b")})


def server_of(index: int) -> str:
    return SERVER_URLS[index][0]


def config_of(i: int, node: dict[str, Any]) -> ModelNodeConfig:
    return ModelNodeConfig(f"n{i}", SERVER_URLS[node["server"]][1], model=f"m{i}", engine=node["engine"],
                           max_concurrency=node["setting"])


def expected_limits(fleet: dict[str, Any]) -> dict[str, int]:
    groups: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for i, node in enumerate(fleet["nodes"]):
        groups.setdefault(server_of(node["server"]), []).append((i, node))
    out: dict[str, int] = {}
    for server, members in groups.items():
        explicit = [n["setting"] for _, n in members if n["setting"]]
        if explicit:
            limit = min(explicit)
        elif fleet["global_limit"]:
            limit = fleet["global_limit"]
        else:
            limit = max((fleet["slots"][server] or DIALECT_DEFAULT[n["engine"]]) for _, n in members)
        for i, _ in members:
            out[f"n{i}"] = limit
    return out


def apply_slots(pool: ModelPool, fleet: dict[str, Any]) -> None:
    for i, node in enumerate(fleet["nodes"]):
        slots = fleet["slots"][server_of(node["server"])]
        if slots:
            pool.models[f"n{i}"].apply_probe(EngineProbe(dialect="generic", source="setting", slots=slots))


@PROPS
@example(fleet=dict(nodes=[dict(server=0, setting=None, engine="vllm"), dict(server=1, setting=None, engine="generic"),
                           dict(server=0, setting=None, engine="generic")], global_limit=None,
                    slots={"a": None, "b": None}))
@example(fleet=dict(nodes=[dict(server=0, setting=3, engine="generic"), dict(server=1, setting=9, engine="vllm"),
                           dict(server=0, setting=5, engine="vllm")], global_limit=1, slots={"a": 7, "b": None}))
@given(fleet=fleets())
def test_a_servers_limit_is_the_nodes_own_setting_else_the_global_value_else_slots_or_the_dialect_default(fleet):
    configs = {f"n{i}": config_of(i, node) for i, node in enumerate(fleet["nodes"])}
    pool = ModelPool(configs, RoleRouting(lead="n0"), global_concurrency=fleet["global_limit"])
    apply_slots(pool, fleet)
    pool.wire()
    expected = expected_limits(fleet)
    assert {name: m.max_concurrency for name, m in pool.models.items()} == expected
    by_server: dict[str, set[int]] = {}
    for i, node in enumerate(fleet["nodes"]):
        by_server.setdefault(server_of(node["server"]), set()).add(id(pool.models[f"n{i}"].semaphore))
    assert all(len(ids) == 1 for ids in by_server.values())
    assert len({id(m.semaphore) for m in pool.models.values()}) == len(by_server)


@PROPS
@given(fleet=fleets())
def test_nodes_added_one_by_one_get_the_same_limits_as_nodes_built_together(fleet):
    first, *rest = [config_of(i, node) for i, node in enumerate(fleet["nodes"])]
    pool = ModelPool({first.name: first}, RoleRouting(lead=first.name), global_concurrency=fleet["global_limit"])
    for cfg in rest:
        pool.add_node(cfg)
    apply_slots(pool, fleet)
    pool.wire()
    assert {name: m.max_concurrency for name, m in pool.models.items()} == expected_limits(fleet)


class Reference:
    def __init__(self) -> None:
        self.mode, self.count, self.until, self.trial = "closed", 0, 0.0, False

    def state(self, now: float) -> str:
        if self.mode == "closed":
            return "closed"
        return "open" if now < self.until else "half-open"

    def failure(self, now: float) -> bool:
        self.trial = False
        if self.mode == "closed":
            self.count += 1
            if self.count >= BREAKER_FAILURES:
                self.mode, self.until = "open", now + BREAKER_COOLDOWN_S
                return True
            return False
        self.until = now + BREAKER_COOLDOWN_S
        return False

    def success(self) -> bool:
        recovered = self.mode != "closed"
        self.mode, self.count, self.trial = "closed", 0, False
        return recovered

    def begin(self, now: float) -> None:
        if self.state(now) == "half-open":
            self.trial = True


class BreakerMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.now = 1000.0
        self.breaker = CircuitBreaker(lambda: self.now)
        self.ref = Reference()

    @rule()
    def a_switchable_error(self) -> None:
        assert self.breaker.failure() == self.ref.failure(self.now)

    @rule()
    def a_clean_stream(self) -> None:
        assert self.breaker.success() == self.ref.success()

    @rule()
    def a_request_starts(self) -> None:
        self.breaker.begin()
        self.ref.begin(self.now)

    @rule()
    def a_request_ends_without_a_verdict(self) -> None:
        self.breaker.release()
        self.ref.trial = False

    @rule()
    def the_breaker_opens_and_the_cooldown_passes(self) -> None:
        for _ in range(BREAKER_FAILURES):
            assert self.breaker.failure() == self.ref.failure(self.now)
        self.now += BREAKER_COOLDOWN_S

    @rule()
    def a_probe_starts_and_is_given_up(self) -> None:
        self.breaker.begin()
        self.ref.begin(self.now)
        self.breaker.release()
        self.ref.trial = False

    @rule(seconds=st.sampled_from([0, 1, 30, 59, 60, 61, 1000]))
    def time_passes(self, seconds: int) -> None:
        self.now += seconds

    @invariant()
    def the_breaker_matches_the_reference(self) -> None:
        state = self.ref.state(self.now)
        assert self.breaker.state() == state
        assert self.breaker.usable() == (state == "closed" or (state == "half-open" and not self.ref.trial))
        expected_wait = 0.0 if state == "closed" else max(0.0, self.ref.until - self.now)
        assert self.breaker.retry_in() == expected_wait

    @invariant()
    def only_one_trial_request_is_let_through_after_the_cooldown(self) -> None:
        if self.breaker.state() == "half-open" and self.breaker.trial_in_flight:
            assert not self.breaker.usable()


TestBreakerMachine = BreakerMachine.TestCase
TestBreakerMachine.settings = MACHINE


class ScriptedNode:
    def __init__(self, name: str, script: list[str]) -> None:
        self.name, self.script, self.calls, self.outcomes = name, list(script), 0, []

    async def stream(self, messages, tools, *, sampling=None):
        self.calls += 1
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if step == "bad-request":
            raise ModelHTTPError(400, "bad request")
        if step == "unavailable":
            self.outcomes.append("fail")
            raise ModelHTTPError(503, "unavailable")
        if step == "down":
            self.outcomes.append("fail")
            raise httpx.ConnectError("refused")
        yield ev.TextDelta(text=f"from {self.name}")
        if step == "half":
            self.outcomes.append("fail")
            raise httpx.ConnectError("dropped mid-stream")
        self.outcomes.append("ok")


STEPS = st.sampled_from(["ok", "down", "unavailable", "half", "bad-request"])
FAILOVER_STEPS = st.sampled_from(["down", "unavailable", "half"])


@st.composite
def chains(draw: st.DrawFn, steps: st.SearchStrategy[str] = STEPS) -> dict[str, Any]:
    count = draw(st.integers(1, 4))
    names = [f"n{i}" for i in range(count)]
    fallback = draw(st.lists(st.sampled_from([*names, "ghost"]), max_size=5))
    scripts = {name: draw(st.lists(steps, min_size=1, max_size=4)) for name in names}
    return dict(names=names, fallback=fallback, scripts=scripts)


def run_chain(spec: dict[str, Any]) -> dict[str, Any]:
    nodes = {name: ScriptedNode(name, spec["scripts"][name]) for name in spec["names"]}
    configs = {name: ModelNodeConfig(name, f"http://{name}.test/v1", model=name) for name in nodes}
    pool = ModelPool(configs, RoleRouting(lead="n0"), fallback_order=spec["fallback"], instances=nodes)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    pool.sleep = fake_sleep
    served: dict[str, Any] = {}
    events: list[ev.Event] = []
    error: BaseException | None = None

    async def go() -> None:
        nonlocal error
        try:
            async for event in pool.stream_with_fallback(pool.for_role("lead"), [], [], role="lead", served=served):
                events.append(event)
        except Exception as exc:
            error = exc

    asyncio.run(go())
    chain = ["n0", *[n for n in spec["fallback"] if n in nodes and n != "n0"]]
    answer = ""
    for event in events:
        if isinstance(event, ev.StreamRestart):
            answer = ""
        elif isinstance(event, ev.TextDelta):
            answer += event.text
    return dict(nodes=nodes, pool=pool, sleeps=sleeps, served=served, events=events, error=error, answer=answer,
                chain=chain, calls=sum(n.calls for n in nodes.values()))


@PROPS
@given(spec=chains())
def test_a_request_ends_after_a_bounded_number_of_calls_with_a_clean_answer_or_the_last_error(spec):
    run = run_chain(spec)
    assert run["calls"] <= len(run["chain"]) + STREAM_RETRIES
    assert run["sleeps"] == [RETRY_BACKOFF_S * 2 ** i for i in range(len(run["sleeps"]))]
    assert len(run["sleeps"]) <= STREAM_RETRIES
    if run["error"] is None:
        assert run["answer"] == f"from {run['served']['node']}"
        assert run["nodes"][run["served"]["node"]].outcomes[-1] == "ok"
    else:
        assert isinstance(run["error"], (ModelHTTPError, httpx.ConnectError))
        assert run["served"] and run["calls"] >= 1


@PROPS
@given(spec=chains(steps=st.just("ok")))
def test_a_healthy_primary_node_answers_with_one_call_and_no_wait(spec):
    run = run_chain(spec)
    assert run["error"] is None and run["calls"] == 1 and run["sleeps"] == [] and run["answer"] == "from n0"


@PROPS
@given(spec=chains(steps=FAILOVER_STEPS).filter(lambda s: all(
    step in ("down", "unavailable") for script in s["scripts"].values() for step in script)))
def test_when_every_node_keeps_failing_each_node_is_tried_once_then_exactly_the_retries_are_spent(spec):
    run = run_chain(spec)
    assert isinstance(run["error"], (ModelHTTPError, httpx.ConnectError))
    assert run["calls"] == len(set(run["chain"])) + STREAM_RETRIES
    assert len(run["sleeps"]) == STREAM_RETRIES


@PROPS
@given(spec=chains())
def test_an_error_that_is_not_a_connection_problem_is_raised_at_once_without_trying_another_node(spec):
    spec["scripts"]["n0"] = ["bad-request"]
    run = run_chain(spec)
    assert isinstance(run["error"], ModelHTTPError) and run["error"].status_code == 400
    assert run["calls"] == 1 and run["sleeps"] == [] and run["nodes"]["n0"].outcomes == []
    assert run["pool"].breaker("n0").state() == "closed" and run["pool"].breaker("n0").failures == 0


@PROPS
@given(spec=chains())
def test_a_nodes_breaker_is_open_exactly_when_its_last_two_switchable_results_were_failures(spec):
    run = run_chain(spec)
    for name, node in run["nodes"].items():
        trailing = 0
        for outcome in reversed(node.outcomes):
            if outcome != "fail":
                break
            trailing += 1
        breaker = run["pool"].breaker(name)
        assert (breaker.state() == "open") == (trailing >= BREAKER_FAILURES), (name, node.outcomes)


@PROPS
@given(spec=chains())
def test_the_user_is_told_about_a_node_exactly_when_two_switchable_errors_in_a_row_suspended_it(spec):
    run = run_chain(spec)
    told = {name for name in run["nodes"]
            if any(isinstance(e, ev.Notice) and f"節點 {name} 連續" in e.text for e in run["events"])}
    suspended = {name for name, node in run["nodes"].items()
                 if any(a == b == "fail" for a, b in zip(node.outcomes, node.outcomes[1:]))}
    assert told == suspended


@PROPS
@given(spec=chains(steps=st.sampled_from(["half", "ok"])))
def test_output_from_a_dropped_stream_is_marked_so_the_consumer_can_discard_it(spec):
    run = run_chain(spec)
    texts = [e for e in run["events"] if isinstance(e, (ev.TextDelta, ev.StreamRestart))]
    for before, after in zip(texts, texts[1:]):
        assert not (isinstance(before, ev.TextDelta) and isinstance(after, ev.TextDelta))


KEY_VALUE = st.from_regex(r"[A-Za-z0-9]{12,24}", fullmatch=True).map(lambda s: "Zq" + s)
ENV_NAME = st.from_regex(r"[A-Z][A-Z0-9_]{3,12}", fullmatch=True).map(lambda s: "PROPS_" + s)


@PROPS
@given(literal=st.one_of(st.just("local"), KEY_VALUE), env_name=st.one_of(st.just(""), ENV_NAME),
       env_value=st.one_of(st.none(), st.just(""), st.just("   "), KEY_VALUE.map(lambda s: "E" + s)))
def test_a_key_read_from_an_environment_variable_is_never_saved_or_named_in_a_warning(literal, env_name, env_value):
    cfg = ModelNodeConfig("edge", BASE_URL, api_key=literal, api_key_env=env_name)
    previous = os.environ.pop(env_name, None) if env_name else None
    try:
        if env_name and env_value is not None:
            os.environ[env_name] = env_value
        key, warning = resolve_api_key(cfg)
    finally:
        os.environ.pop(env_name, None)
        if previous is not None:
            os.environ[env_name] = previous
    saved = json.dumps(cfg.to_dict())
    if env_name:
        assert "api_key" not in cfg.to_dict() and (literal == "local" or literal not in saved)
        assert cfg.to_dict()["api_key_env"] == env_name
        if env_value and env_value.strip():
            assert (key, warning) == (env_value.strip(), "")
        else:
            assert key == (literal or "local") and env_name in warning
            assert literal not in warning and (env_value or "x") not in warning.replace(env_name, "")
    else:
        assert warning == "" and key == literal
        assert ("api_key" in cfg.to_dict()) == (literal != "local")


SAMPLING_FIELDS = st.fixed_dictionaries({}, optional={
    "top_p": st.floats(0, 1, allow_nan=False), "top_k": st.integers(0, 200), "min_p": st.floats(0, 1, allow_nan=False),
    "presence_penalty": st.floats(-2, 2, allow_nan=False), "repetition_penalty": st.floats(0, 5, allow_nan=False),
    "max_tokens": st.integers(1, 100_000), "seed": st.integers(-5, 10**6),
    "extra_body": st.dictionaries(st.sampled_from(["mirostat", "x"]), st.integers(0, 3), min_size=1, max_size=2)})


@st.composite
def saved_nodes(draw: st.DrawFn) -> ModelNodeConfig:
    return ModelNodeConfig(
        name="edge", base_url=draw(st.sampled_from(["http://edge.test:8080/v1", "https://edge.test/api/v1"])),
        model=draw(st.sampled_from(["", "qwen3", "llama3:8b"])), api_key=draw(st.sampled_from(["local", "sk-abcdef12345"])),
        api_key_env=draw(st.sampled_from(["", "EDGE_KEY"])), timeout_s=draw(st.one_of(st.none(), st.floats(1, 900))),
        engine=draw(st.sampled_from(["auto", "vllm", "llamacpp", "ollama", "generic"])),
        tier=draw(st.sampled_from(["primary", "low"])), context_tokens=draw(st.sampled_from([0, 8192, 65536])),
        max_concurrency=draw(st.one_of(st.none(), st.integers(1, 16))), temperature=draw(st.sampled_from([0.0, 0.2, 1.0])),
        sampling=Sampling(**draw(SAMPLING_FIELDS)))


def clean_config(global_limit: int | None) -> Config:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_", "OPENAI_", "PENNA_MEMORY", "PENNA_DISABLE"))}
    if global_limit is not None:
        env["AGENT_MAX_CONCURRENT_MODEL_CALLS"] = str(global_limit)
    with mock.patch.dict(os.environ, env, clear=True):
        return Config.from_env()


@PROPS
@given(node=saved_nodes(), global_limit=st.one_of(st.none(), st.integers(1, 16)))
def test_a_saved_node_reloads_as_the_same_node_and_never_pins_the_global_limit(node, global_limit):
    saved = node.to_dict()
    assert ("max_concurrency" in saved) == (node.max_concurrency is not None)
    settings_ = Settings()
    settings_.nodes = {"edge": saved}
    pool = ModelPool.from_settings(settings_, clean_config(global_limit))
    assert pool.errors == []
    expected = replace(node, api_key="local" if node.api_key_env else node.api_key)
    assert pool.configs["edge"] == expected
    assert pool.models["edge"].concurrency_setting == node.max_concurrency
    assert pool.models["edge"].global_concurrency == global_limit
