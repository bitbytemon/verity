"""Tests for the Verity verification DAG kernel (:mod:`verity.dag`)."""

from __future__ import annotations

import json

import pytest

from verity.dag import (
    PARENT_INVALID,
    Kernel,
    SearchEngine,
    SearchStats,
    State,
    TraceEntry,
    TraceLog,
    TraceRecorder,
    active_invariants,
    assert_path,
    audit_path,
    check_invariants,
    clear_invariants,
    format_path,
    freeze,
    invariant,
    invariant_name,
    is_invariant,
    is_strict,
    is_tactic,
    jsonable,
    register_invariant,
    registered_invariants,
    set_strict,
    tactic,
    tactic_name,
    unregister_invariant,
    verify_path,
)
from verity.errors import (
    VeritySearchExhausted,
    VerityTacticError,
    VerityVerificationError,
    Violation,
)


@pytest.fixture(autouse=True)
def _clean_registry():
    """Every test starts with an empty invariant registry."""
    previous = set_strict(False)
    clear_invariants()
    yield
    clear_invariants()
    set_strict(previous)


@pytest.fixture
def add():
    """A simple ``+1`` tactic used by several tests."""

    @tactic(name="add")
    def _add(state: State, amount: int = 1) -> int:
        return state.data + amount

    return _add


# ---------------------------------------------------------------------------
# freeze / jsonable
# ---------------------------------------------------------------------------


def test_freeze_is_hashable_and_order_insensitive():
    first = freeze({"b": [1, 2], "a": {3}})
    second = freeze({"a": {3}, "b": (1, 2)})

    assert first == second
    assert hash(first) == hash(second)
    assert freeze([1, 2]) == freeze((1, 2))
    assert freeze({1, 2}) == freeze(frozenset({2, 1}))


def test_freeze_handles_states_and_unknown_objects():
    state = State(7)

    assert freeze(state) == state.key
    assert freeze(7) == 7
    assert freeze(None) is None
    marker = freeze(object())
    assert marker[0] == "__verity_object__"


def test_jsonable_round_trips_through_json():
    payload = {
        "state": State({"x": 1}),
        "set": {1, 2},
        "nested": [1, (2, 3)],
        "bytes": b"\x00\x01",
    }

    encoded = json.loads(json.dumps(jsonable(payload)))

    assert encoded["set"] == [1, 2]
    assert encoded["nested"] == [1, [2, 3]]
    assert encoded["bytes"] == "0001"
    assert encoded["state"]["target"]


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


def test_root_state_defaults():
    state = State(5)

    assert state.data == 5
    assert state.prev == ()
    assert state.op == "init"
    assert state.depth == 0
    assert state.is_valid is True
    assert state.violations == ()
    assert state.node_id == state.id
    assert "op='init'" in repr(state)


def test_state_accepts_single_parent_and_computes_depth():
    root = State(0)
    child = State(1, prev=root, op="inc")
    grandchild = State(2, prev=(child, root), op="inc")

    assert child.prev == (root,)
    assert grandchild.prev == (child, root)
    assert child.depth == 1
    assert grandchild.depth == 2


def test_state_rejects_non_state_parents():
    with pytest.raises(VerityTacticError):
        State(1, prev=(1,))


def test_state_is_immutable_except_validity():
    state = State(1)

    with pytest.raises(AttributeError):
        state.data = 2  # type: ignore[misc]
    with pytest.raises(AttributeError):
        state.op = "other"  # type: ignore[misc]

    state.is_valid = False
    assert state.is_valid is False


def test_state_equality_and_hashing_follow_payload():
    first = State({"a": [1, 2]})
    second = State({"a": (1, 2)})
    other = State({"a": [1, 3]})

    assert first == second
    assert hash(first) == hash(second)
    assert first != other
    assert first != 5


def test_trace_orders_roots_first_and_deduplicates_fan_in():
    root = State(0)
    left = State(1, prev=root, op="left")
    right = State(2, prev=root, op="right")
    join = State(3, prev=(left, right), op="join")

    trail = join.trace()

    assert trail[0] is root
    assert trail[-1] is join
    assert len(trail) == 4
    assert join.trace_ops() == [state.op for state in trail]
    assert join.ancestors() == trail[:-1]


def test_state_serialisation_nested_and_flat():
    root = State(0)
    child = State(1, prev=root, op="inc")

    nested = child.to_dict()
    flat = child.to_dict(nested=False)

    assert nested["id"] == child.id
    assert nested["parents"][0]["id"] == root.id
    assert flat["root"] == root.id
    assert flat["target"] == child.id
    assert [node["op"] for node in flat["nodes"]] == ["init", "inc"]
    assert json.loads(child.to_json())["id"] == child.id


# ---------------------------------------------------------------------------
# Tactics
# ---------------------------------------------------------------------------


def test_tactic_wraps_result_in_child_state(add):
    root = State(1)
    child = add(root, 4)

    assert is_tactic(add)
    assert tactic_name(add) == "add"
    assert isinstance(child, State)
    assert child.data == 5
    assert child.prev == (root,)
    assert child.op == "add"
    assert child.depth == 1


def test_tactic_supports_bare_decorator_and_keyword_parents():
    @tactic
    def negate(state: State) -> int:
        return -state.data

    root = State(3)
    child = negate(state=root)

    assert tactic_name(negate) == "negate"
    assert child.prev == (root,)


def test_tactic_none_is_a_dead_end():
    @tactic
    def stuck(state: State):
        return None

    assert stuck(State(1)) is None


def test_tactic_can_return_explicit_state():
    @tactic(name="branch")
    def branch(state: State):
        return State(state.data * 2, op="branch")

    child = branch(State(2))

    assert child.data == 4
    assert child.op == "branch"


def test_tactic_judges_explicit_state_by_active_invariants():
    @invariant(name="non_negative")
    def non_negative(state: State) -> bool:
        return state.data >= 0

    @tactic(name="explicit")
    def explicit(state: State):
        return State(-1, op="explicit")

    bad = explicit(State(1))

    assert bad.is_valid is False
    assert [violation.invariant for violation in bad.violations] == ["non_negative"]
    assert verify_path(bad) is False


def test_tactic_rejudging_a_condemned_state_keeps_one_violation():
    @invariant(name="non_negative")
    def non_negative(state: State) -> bool:
        return state.data >= 0

    @tactic(name="condemn")
    def condemn(state: State):
        return State(-1, op="condemn")

    @tactic(name="relay")
    def relay(state: State):
        return state

    again = relay(condemn(State(1)))

    assert [violation.invariant for violation in again.violations] == ["non_negative"]


def test_tactic_marks_state_invalid_when_invariant_fails(add):
    @invariant(name="non_negative")
    def non_negative(state: State) -> bool:
        return state.data >= 0

    bad = add(State(1), -10)
    good = add(State(1), 1)

    assert bad.is_valid is False
    assert [violation.invariant for violation in bad.violations] == ["non_negative"]
    assert good.is_valid is True


def test_tactic_rejects_non_callable():
    with pytest.raises(VerityTacticError):
        tactic(42)  # type: ignore[arg-type]


def test_is_tactic_and_name_for_plain_function():
    def plain() -> None:
        return None

    assert is_tactic(plain) is False
    assert tactic_name(plain) is None


# ---------------------------------------------------------------------------
# Invariants
# ---------------------------------------------------------------------------


def test_invariant_registration_and_helpers():
    @invariant(reason="must stay small")
    def small(state: State) -> bool:
        return state.data < 10

    assert is_invariant(small)
    assert invariant_name(small) == "small"
    assert registered_invariants()[0].name == "small"
    assert registered_invariants()[0].reason == "must stay small"
    assert active_invariants() == registered_invariants()

    unregister_invariant("small")
    assert registered_invariants() == ()


def test_invariant_registration_overrides_name():
    def predicate(state: State) -> bool:
        return True

    register_invariant(predicate, name="renamed")

    assert invariant_name(predicate) == "renamed"


def test_strict_mode_filters_invariants():
    @invariant(name="loose")
    def loose(state: State) -> bool:
        return True

    @invariant(name="tight", strict=True)
    def tight(state: State) -> bool:
        return True

    assert is_strict() is False
    assert {item.name for item in active_invariants()} == {"loose", "tight"}

    assert set_strict(True) is False
    assert is_strict() is True
    assert [item.name for item in active_invariants()] == ["tight"]

    assert set_strict(False) is True
    assert len(active_invariants()) == 2


def test_check_invariants_normalises_outcomes():
    def passing(state: State) -> bool:
        return True

    def silent(state: State) -> None:
        return None

    def failing(state: State) -> bool:
        return False

    def message(state: State) -> str:
        return "too big"

    def explicit(state: State) -> Violation:
        return Violation("explicit", "custom")

    def pair(state: State) -> tuple:
        return (False, "paired reason")

    register_invariant(passing, name="passing")
    register_invariant(silent, name="silent")
    assert check_invariants(State(1)) == ()

    clear_invariants()
    register_invariant(failing, name="failing")
    register_invariant(message, name="message")
    register_invariant(explicit, name="explicit")
    register_invariant(pair, name="pair")

    violations = check_invariants(State(1))

    assert [violation.invariant for violation in violations] == [
        "failing",
        "message",
        "explicit",
        "pair",
    ]
    assert violations[1].message == "too big"
    assert violations[3].message == "paired reason"



# ---------------------------------------------------------------------------
# Path verification
# ---------------------------------------------------------------------------


def test_verify_path_replays_instead_of_trusting_stored_flags(add):
    root = State(0)
    broken = State(5, prev=root, op="tampered", is_valid=True)

    assert verify_path(broken) is True

    @invariant(name="bounded")
    def bounded(state: State) -> bool:
        return state.data < 3

    report = audit_path(broken, path="unit.vty")

    assert verify_path(broken) is False
    assert report.ok is False
    assert report.path == "unit.vty"
    assert report.states == 2
    assert [failure.invariant for failure in report.failures] == ["bounded"]
    assert report.summary().startswith("failed after 2 state(s)")


def test_assert_path_raises_with_violations():
    @invariant(name="positive")
    def positive(state: State) -> bool:
        return state.data > 0

    bad = State(-1)

    with pytest.raises(VerityVerificationError) as excinfo:
        assert_path(bad)

    assert excinfo.value.state_id == bad.id
    assert [violation.invariant for violation in excinfo.value.violations] == [
        "positive"
    ]


def test_assert_path_returns_report_when_valid():
    report = assert_path(State(1), path="ok.vty")

    assert report.ok is True
    assert report.violations == ()
    assert format_path(State(1)).startswith("path to ")


def test_audit_reports_kernel_condemnation_without_violations():
    condemned = State(1, is_valid=False)

    report = audit_path(condemned)

    assert [failure.invariant for failure in report.failures] == [PARENT_INVALID]
    assert report.failures[0].message


def test_format_path_lists_every_step(add):
    trail = format_path(add(add(State(0), 1), 1))

    assert trail.splitlines()[0].startswith("path to ")
    assert "init" in trail
    assert trail.count("add") == 2
    assert "ok" in trail


# ---------------------------------------------------------------------------
# Kernel
# ---------------------------------------------------------------------------


def test_kernel_evaluate_records_history(add):
    kernel = Kernel(path="kernel.vty")
    state = add(State(0), 1)

    result = kernel.evaluate(state)

    assert result is state
    assert kernel.history == (state,)
    assert len(kernel) == 1
    assert kernel.path == "kernel.vty"
    assert "Kernel(" in repr(kernel)


def test_kernel_evaluate_condemns_invalid_state(add):
    @invariant(name="small")
    def small(state: State) -> bool:
        return state.data < 2

    kernel = Kernel()
    state = add(State(1), 5)

    kernel.evaluate(state)

    assert state.is_valid is False


def test_kernel_raise_on_violation():
    @invariant(name="positive")
    def positive(state: State) -> bool:
        return state.data > 0

    kernel = Kernel(raise_on_violation=True)

    with pytest.raises(VerityVerificationError) as excinfo:
        kernel.evaluate(State(-1))

    assert "positive" in str(excinfo.value)


def test_kernel_apply_and_reset(add):
    kernel = Kernel()
    child = kernel.apply(add, State(1), 2)

    assert child is not None
    assert child.data == 3
    assert len(kernel) == 1

    kernel.reset()
    assert kernel.history == ()
    assert kernel.apply(lambda state: None, State(0)) is None


def test_kernel_audit_verify_and_trace_log(add):
    @invariant(name="non_negative")
    def non_negative(state: State) -> bool:
        return state.data >= 0

    kernel = Kernel(path="audit.vty")
    goal = add(State(0), 2)

    assert kernel.verify(goal) is True
    assert kernel.audit(goal).ok is True
    assert kernel.trace_log(goal).path == "audit.vty"

    bad = add(State(2), -10)
    with pytest.raises(VerityVerificationError):
        kernel.assert_valid(bad)


def test_kernel_explicit_invariants_override_registry():
    @invariant(name="always_false")
    def always_false(state: State) -> bool:
        return False

    permissive = Kernel(invariants=[])
    permissive.evaluate(State(1))

    assert permissive.verify(State(1)) is True
    assert Kernel().verify(State(1)) is False



# ---------------------------------------------------------------------------
# TraceLog / TraceRecorder
# ---------------------------------------------------------------------------


def test_trace_log_captures_steps_and_metadata(add):
    goal = add(add(State(0), 2), 3)
    log = TraceLog.of(goal, path="trace.vty")

    assert len(log) == 3
    assert log.path == "trace.vty"
    assert log.ops == ("init", "add", "add")
    assert log.goal_op == "add"
    assert log.depth == 2
    assert log.is_valid is True
    assert log.verify() is True
    assert log.broken_invariants() == ()
    assert isinstance(log.entries[0], TraceEntry)
    assert log.entries[0].op == "init"
    assert len(log.entries[0].short_digest) == 12
    assert log.short_digest == log.digest[:12]


def test_trace_digest_is_structural_and_stable(add):
    first = TraceLog.of(add(add(State(1), 1), 1))
    second = TraceLog.of(add(add(State(1), 1), 1))
    different = TraceLog.of(add(add(State(1), 1), 2))

    assert first.digest == second.digest
    assert first.digest != different.digest
    assert first.digest == first.digest.lower()
    assert len(first.digest) == 64


def test_trace_log_reports_broken_invariants():
    @invariant(name="non_negative")
    def non_negative(state: State) -> bool:
        return state.data >= 0

    @tactic(name="negate")
    def negate(state: State) -> int:
        return -state.data

    log = TraceLog.of(negate(State(1)))

    assert log.is_valid is False
    assert log.verify() is False
    assert log.broken_invariants() == ("non_negative",)


def test_trace_log_serialises_to_json(add):
    log = TraceLog.of(add(State(0), 1), path="json.vty")
    payload = json.loads(log.to_json())

    assert payload["path"] == "json.vty"
    assert payload["digest"] == log.digest
    assert payload["entries"][0]["step"] == 0
    assert log.as_dict()["depth"] == 1


def test_trace_recorder_captures_states(add):
    with TraceRecorder(path="recorder.vty") as recorder:
        goal = add(add(State(0), 1), 1)

    assert recorder.active is False
    assert len(recorder) == 3
    assert recorder.goal() is goal
    assert recorder.ops() == ("init", "add", "add")

    log = recorder.log()
    assert log.path == "recorder.vty"
    assert log.goal_op == "add"
    assert recorder.log(goal=goal).digest == log.digest


def test_trace_recorder_reset_and_detach():
    recorder = TraceRecorder()
    with recorder:
        State(1)
        recorder.reset()
        State(2)

    assert len(recorder) == 1
    recorder.stop()
    recorder.stop()
    assert recorder.active is False


def test_trace_recorder_nests_and_keeps_trace_on_error():
    outer = TraceRecorder()
    inner = TraceRecorder(path="inner.vty")

    with outer, inner:
        State(1)

    assert len(inner) == 1
    assert len(outer) == 0

    with pytest.raises(RuntimeError), TraceRecorder() as failing:
        State(2)
        raise RuntimeError("boom")

    assert len(failing) == 1
    assert failing.active is False


def test_trace_recorder_without_states_raises():
    recorder = TraceRecorder()

    with pytest.raises(VerityVerificationError):
        recorder.log()



# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


def test_search_finds_goal_breadth_first():
    def increment(state: State) -> int:
        return state.data + 1

    def double(state: State) -> int:
        return state.data * 2

    engine = SearchEngine([increment, double], max_depth=10)
    goal = engine.search(1, lambda state: state.data == 5)

    assert goal.data == 5
    assert goal.prev
    assert engine.stats.strategy == "bfs"
    assert engine.stats.depth == goal.depth
    assert engine.stats.explored > 0
    assert verify_path(goal) is True


def test_search_accepts_structural_target():
    engine = SearchEngine([lambda state: state.data + 1], max_depth=8)

    goal = engine.search(0, 3)

    assert goal.data == 3
    assert goal.depth == 3


def test_search_depth_first_and_greedy():
    def increment(state: State) -> int:
        return state.data + 1

    def decrement(state: State) -> int:
        return state.data - 1

    dfs = SearchEngine([increment, decrement], strategy="dfs", max_depth=6)
    found = dfs.search(0, lambda state: state.data == 2)
    assert found.data == 2
    assert dfs.stats.strategy == "dfs"

    greedy = SearchEngine(
        [increment, decrement],
        strategy="greedy",
        heuristic=lambda state: abs(5 - state.data),
        max_depth=10,
    )
    reached = greedy.search(0, lambda state: state.data == 5)
    assert reached.data == 5
    assert greedy.stats.strategy == "greedy"


def test_search_prunes_invalid_states():
    @invariant(name="even_only")
    def even_only(state: State) -> bool:
        return state.data % 2 == 0

    engine = SearchEngine(
        [lambda state: state.data + 1, lambda state: state.data + 2],
        max_depth=20,
    )
    goal = engine.search(0, lambda state: state.data == 6)

    assert goal.data == 6
    assert engine.stats.pruned > 0


def test_search_judges_explicit_state_children():
    @invariant(name="non_negative")
    def non_negative(state: State) -> bool:
        return state.data >= 0

    def increment(state: State) -> State:
        return State(state.data + 1, op="increment")

    def dive(state: State) -> State:
        return State(-5, op="dive")

    explored = SearchEngine([increment, dive], max_depth=3).explore(0)
    payloads = [state.data for state in explored]

    assert -5 not in payloads
    assert all(state.is_valid for state in explored)
    assert verify_path(explored[-1]) is True

    engine = SearchEngine([increment, dive], max_depth=3)
    goal = engine.search(0, lambda state: state.data == 2)

    assert goal.data == 2
    assert engine.stats.pruned > 0


def test_search_exhaustion_raises():
    engine = SearchEngine([lambda state: state.data + 1], max_depth=3)

    with pytest.raises(VeritySearchExhausted) as excinfo:
        engine.search(0, lambda state: state.data == 100)

    assert excinfo.value.explored > 0
    assert excinfo.value.visited > 0
    assert engine.stats.depth == 0


def test_search_rejects_unknown_strategy_and_bad_tactic():
    with pytest.raises(VerityTacticError):
        SearchEngine(strategy="bogus")

    engine = SearchEngine([42])  # type: ignore[list-item]

    with pytest.raises(VerityTacticError):
        engine.search(0, lambda state: state.data == 5)


def test_search_explore_returns_reachable_states():
    engine = SearchEngine([lambda state: state.data + 1], max_depth=3)
    states = engine.explore(0)

    assert [state.data for state in states] == [0, 1, 2, 3]
    assert SearchStats().as_dict()["strategy"] == "bfs"
    assert engine.add().tactics == engine.tactics
    assert len(engine) == 1
    assert "SearchEngine(" in repr(engine)

