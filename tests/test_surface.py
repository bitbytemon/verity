"""Tests for the Phase 1.5 Verity surface (:mod:`verity.adt` and its checker support).

The surface adds three things to the language:

* ``Option[T]`` (``Some`` / ``Nothing``) and ``Result[T, E]`` (``Ok`` / ``Err``)
  as native algebraic data types, checked against their annotations;
* native ``@tactic`` / ``@invariant`` decorators that supply the annotations
  they imply;
* ``with verification_scope(...)`` blocks that activate invariants for a body.
"""

from __future__ import annotations

import pytest

from verity.adt import (
    Err,
    Nothing,
    Ok,
    Option,
    Result,
    Some,
    VerificationScope,
    runtime_namespace,
    verification_scope,
)
from verity.ast import INT, NOTHING, OPTION, RESULT, STR, VerityType, option_of, result_of
from verity.checker import (
    ARITY_MISMATCH,
    ASSIGNMENT_MISMATCH,
    DECORATOR_MISMATCH,
    INVALID_ANNOTATION,
    MISSING_ANNOTATION,
    RETURN_MISMATCH,
    UNKNOWN_ATTRIBUTE,
    UNSUPPORTED,
    CheckResult,
    check_source,
)
from verity.dag import (
    State,
    active_invariants,
    active_scope_names,
    clear_invariants,
    clear_scopes,
    invariant,
    is_strict,
    set_strict,
    tactic,
)
from verity.errors import VerityRuntimeError, VerityTacticError, VerityVerificationError
from verity.runner import execute


@pytest.fixture(autouse=True)
def _clean_registry():
    """Every test starts with no invariants, no scopes and default strictness."""
    previous = set_strict(False)
    clear_invariants()
    clear_scopes()
    yield
    clear_scopes()
    clear_invariants()
    set_strict(previous)


def codes(result: CheckResult) -> list:
    """Diagnostic codes of ``result``, in order."""
    return [diagnostic.code for diagnostic in result.diagnostics]


def only(result: CheckResult) -> str:
    """The single diagnostic code of ``result``."""
    assert len(result.diagnostics) == 1, result.format()
    return result.diagnostics[0].code


def clean(source: str) -> CheckResult:
    """Assert that ``source`` type-checks without diagnostics."""
    result = check_source(source, path="surface.vty")
    assert result.ok, result.format()
    return result


# ---------------------------------------------------------------------------
# Option
# ---------------------------------------------------------------------------


def test_some_carries_a_payload() -> None:
    option = Some(3)

    assert isinstance(option, Option)
    assert option.is_some
    assert not option.is_none
    assert option.unwrap() == 3
    assert option.unwrap_or(0) == 3
    assert bool(option) is True


def test_nothing_is_an_empty_option() -> None:
    assert isinstance(Nothing, Option)
    assert Nothing.is_none
    assert not Nothing.is_some
    assert not Nothing
    assert repr(Nothing) == "Nothing"


def test_nothing_is_a_singleton_but_not_some() -> None:
    assert Nothing is not Some(0)
    assert Nothing != Some(0)
    assert Some(3) == Some(3)


def test_unwrap_of_nothing_raises() -> None:
    with pytest.raises(VerityRuntimeError):
        Nothing.unwrap()


def test_nothing_unwrap_or_returns_the_default() -> None:
    assert Nothing.unwrap_or("fallback") == "fallback"
    assert Nothing.unwrap_or(7) == 7


def test_option_map_only_touches_present_values() -> None:
    assert Some(3).map(lambda value: value + 1) == Some(4)
    assert Nothing.map(lambda value: value + 1) is Nothing


def test_option_is_frozen() -> None:
    with pytest.raises(AttributeError):
        Some(1).value = 2  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


def test_ok_carries_a_success_payload() -> None:
    result = Ok(2)

    assert isinstance(result, Result)
    assert result.is_ok
    assert not result.is_err
    assert result.unwrap() == 2
    assert result.unwrap_or(0) == 2


def test_err_carries_a_failure_payload() -> None:
    result = Err("boom")

    assert result.is_err
    assert not result.is_ok
    assert result.unwrap_error() == "boom"
    assert result.unwrap_or(0) == 0
    assert repr(result) == "Err('boom')"


def test_result_unwraps_the_matching_side_only() -> None:
    with pytest.raises(VerityRuntimeError):
        Err("boom").unwrap()
    with pytest.raises(VerityRuntimeError):
        Ok(1).unwrap_error()


def test_result_map_propagates_the_error() -> None:
    assert Ok(2).map(lambda value: value * 2) == Ok(4)
    assert Err("boom").map(lambda value: value * 2) == Err("boom")


def test_result_map_error_propagates_the_success() -> None:
    assert Err("boom").map_error(lambda error: error.upper()) == Err("BOOM")
    assert Ok(2).map_error(lambda error: error.upper()) == Ok(2)


# ---------------------------------------------------------------------------
# verification_scope
# ---------------------------------------------------------------------------


def test_scope_activates_its_invariants() -> None:
    def bounded(state: State) -> bool:
        return state.data >= 0

    with verification_scope(invariants=[bounded], name="loop") as scope:
        names = [item.name for item in active_invariants()]

    assert isinstance(scope, VerificationScope)
    assert scope.name == "loop"
    assert scope.active is False
    assert names == ["loop:0:bounded"]


def test_scope_records_violations_without_raising() -> None:
    @invariant
    def bounded(state: State) -> bool:
        return state.data >= 0

    with verification_scope(invariants=[bounded]) as scope:
        good = scope.check(State(1))
        bad = scope.check(State(-1))

    assert scope.ok is False
    assert [violation.invariant for violation in scope.violations] == ["bounded"]
    assert good.is_valid
    assert not bad.is_valid


def test_scope_require_raises_on_violation() -> None:
    @invariant
    def bounded(state: State) -> bool:
        return state.data >= 0

    with verification_scope(invariants=[bounded]) as scope:
        scope.require(State(0))
        with pytest.raises(VerityVerificationError):
            scope.require(State(-5))

    assert len(scope.violations) == 1


def test_scope_deactivates_on_exit() -> None:
    with verification_scope(name="inner"):
        assert active_scope_names() == ("inner",)

    assert active_scope_names() == ()
    assert active_invariants() == ()


def test_scopes_nest_innermost_last() -> None:
    with verification_scope(name="outer"):
        with verification_scope(name="inner"):
            assert active_scope_names() == ("outer", "inner")
        assert active_scope_names() == ("outer",)


def test_scope_restores_strict_mode() -> None:
    assert is_strict() is False

    with verification_scope(strict=True):
        assert is_strict() is True

    assert is_strict() is False


def test_scope_rejects_unbalanced_entry() -> None:
    scope = verification_scope(name="twice")
    scope.__enter__()
    try:
        with pytest.raises(VerityTacticError):
            scope.__enter__()
    finally:
        scope.__exit__(None, None, None)


def test_scope_rejects_non_callable_invariants() -> None:
    with pytest.raises(VerityTacticError):
        verification_scope(invariants=[3])


def test_scope_checks_tactics_run_inside_it() -> None:
    @invariant
    def bounded(state: State) -> bool:
        return state.data >= 0

    @tactic(name="dec")
    def dec(state: State) -> int:
        return state.data - 1

    with verification_scope(invariants=[bounded]):
        first = dec(State(1))
        second = dec(first)

    assert first.is_valid
    assert not second.is_valid


# ---------------------------------------------------------------------------
# Ambient names
# ---------------------------------------------------------------------------


def test_runtime_namespace_exposes_the_surface() -> None:
    namespace = runtime_namespace()

    assert namespace["Some"] is Some
    assert namespace["Ok"] is Ok
    assert namespace["Nothing"] is Nothing
    assert namespace["verification_scope"] is verification_scope
    assert namespace["Option"] is Option
    assert namespace["Result"] is Result
    assert namespace["tactic"] is tactic
    assert namespace["invariant"] is invariant


def test_runner_injects_the_surface(tmp_path, capsys: pytest.CaptureFixture) -> None:
    source = (
        "def pick(flag: bool) -> Option[int]:\n"
        "    if flag:\n"
        "        return Some(1)\n"
        "    return Nothing\n"
        "\n"
        "print(pick(True).unwrap())\n"
        "\n"
        'with verification_scope(name="run"):\n'
        "    print(pick(False).unwrap_or(0))\n"
    )
    result = check_source(source, path=str(tmp_path / "surface.vty"))

    assert result.ok, result.format()
    assert execute(result) == 0
    assert capsys.readouterr().out.split() == ["1", "0"]


# ---------------------------------------------------------------------------
# Type layer and package exports
# ---------------------------------------------------------------------------


def test_adt_type_helpers_describe_their_arguments() -> None:
    option = option_of(INT)
    result = result_of(INT, STR)

    assert option.is_option and option.is_adt and not option.is_result
    assert option.payload_type == INT
    assert result.is_result and result.is_adt and not result.is_option
    assert result.ok_type == INT
    assert result.error_type == STR
    assert NOTHING.is_nothing
    assert not option.is_nothing


def test_bare_adt_types_have_no_arguments() -> None:
    assert VerityType(OPTION).payload_type is None
    assert VerityType(RESULT).ok_type is None
    assert VerityType(RESULT).error_type is None


def test_package_exports_the_phase_1_5_surface() -> None:
    import verity

    for name in (
        "Err",
        "Nothing",
        "Ok",
        "Option",
        "Result",
        "Some",
        "VerificationScope",
        "runtime_namespace",
        "verification_scope",
    ):
        assert name in verity.__all__
        assert getattr(verity, name) is not None


def test_package_exports_the_phase_2_bytecode_surface() -> None:
    import verity

    for name in (
        "CodeObject",
        "Instruction",
        "Opcode",
        "VerityClass",
        "VerityInstance",
        "VerityVM",
        "compile_file",
        "compile_source",
        "deserialize",
        "disassemble",
        "execute_code",
        "load_code",
        "run_code",
        "save_code",
        "serialize",
    ):
        assert name in verity.__all__
        assert getattr(verity, name) is not None

    space = verity.execute_code(
        verity.compile_source("value: int = 21 * 2\n", path="surface.vty"),
        namespace={"__name__": "__main__"},
    )

    assert space["value"] == 42


# ---------------------------------------------------------------------------
# Checker: annotations and constructors
# ---------------------------------------------------------------------------

OPTION_MODULE = """
def find(key: int) -> Option[int]:
    if key > 0:
        return Some(key)
    return Nothing


def first(values: list[int]) -> Option[int]:
    for value in values:
        return Some(value)
    return Nothing


present: Option[int] = Some(3)
absent: Option[int] = Nothing
found: Option[int] = find(1)
payload: int = found.unwrap()
fallback: int = absent.unwrap_or(0)
flag: bool = found.is_some
discarded: Option[int] = found.map(len)
"""


def test_option_module_type_checks() -> None:
    clean(OPTION_MODULE)


def test_result_module_type_checks() -> None:
    clean(
        """
def parse(text: str) -> Result[int, str]:
    if text == "":
        return Err("empty")
    return Ok(len(text))


good: Result[int, str] = parse("abc")
failure: str = parse("").unwrap_error()
"""
    )


def test_option_payload_mismatch_is_reported() -> None:
    result = check_source("wrong: Option[str] = Some(3)\n", path="surface.vty")

    assert only(result) == ASSIGNMENT_MISMATCH
    assert "Option[str]" in result.diagnostics[0].message


def test_nothing_is_not_an_int() -> None:
    result = check_source(
        "def value() -> int:\n    return Nothing\n", path="surface.vty"
    )

    assert only(result) == RETURN_MISMATCH


def test_result_is_not_an_option() -> None:
    result = check_source("mixed: Option[int] = Ok(3)\n", path="surface.vty")

    assert only(result) == ASSIGNMENT_MISMATCH


def test_members_of_an_adt_are_typed() -> None:
    result = check_source(
        "def f(option: Option[str]) -> int:\n    return option.unwrap()\n",
        path="surface.vty",
    )

    assert only(result) == RETURN_MISMATCH
    assert "str" in result.diagnostics[0].message


def test_unknown_adt_member_is_reported() -> None:
    result = check_source("value: int = Some(3).unwrap_error()\n", path="surface.vty")

    assert only(result) == UNKNOWN_ATTRIBUTE


def test_nothing_is_a_value_not_a_constructor() -> None:
    result = check_source("value: Option[int] = Nothing()\n", path="surface.vty")

    assert only(result) == ARITY_MISMATCH
    assert "without parentheses" in result.diagnostics[0].message


def test_some_takes_exactly_one_argument() -> None:
    result = check_source("value: Option[int] = Some(1, 2)\n", path="surface.vty")

    assert only(result) == ARITY_MISMATCH


def test_option_requires_exactly_one_type_argument() -> None:
    result = check_source("value: Option[int, str] = Some(1)\n", path="surface.vty")

    assert only(result) == INVALID_ANNOTATION
    assert "Option[int]" in result.diagnostics[0].message


def test_result_requires_two_type_arguments() -> None:
    result = check_source("value: Result[int] = Ok(1)\n", path="surface.vty")

    assert only(result) == INVALID_ANNOTATION
    assert "Result[int, str]" in result.diagnostics[0].message


def test_adt_cannot_be_mutated() -> None:
    result = check_source(
        "option: Option[int] = Some(1)\noption.value = 2\n", path="surface.vty"
    )

    assert only(result) == ASSIGNMENT_MISMATCH
    assert "immutable" in result.diagnostics[0].message


def test_adt_is_usable_as_a_condition() -> None:
    clean(
        """
def has(option: Option[int]) -> bool:
    if option:
        return True
    return False
"""
    )


def test_option_can_nest_in_containers() -> None:
    clean("values: list[Option[int]] = [Some(1), Nothing]\n")


def test_adt_names_need_no_import() -> None:
    clean('value: Option[int] = Some(1)\nother: Result[int, str] = Err("x")\n')


# ---------------------------------------------------------------------------
# Checker: native decorators
# ---------------------------------------------------------------------------


def test_tactic_supplies_its_state_annotation() -> None:
    clean(
        """
@tactic
def step(state: State) -> State:
    return State(state.data + 1)


goal: State = step(State(0))
"""
    )


def test_tactic_may_return_a_payload() -> None:
    clean(
        """
@tactic
def increment(state: State) -> int:
    return state.data + 1


goal: State = increment(State(0))
"""
    )


def test_tactic_may_omit_the_return_annotation() -> None:
    clean(
        """
@tactic
def step(state: State):
    return State(state.data + 1)


goal: State = step(State(0))
"""
    )


def test_tactic_requires_a_state_parameter() -> None:
    result = check_source(
        "@tactic\ndef step() -> State:\n    return State(0)\n", path="surface.vty"
    )

    assert only(result) == DECORATOR_MISMATCH
    assert "@tactic" in result.diagnostics[0].message


def test_invariant_supplies_its_predicate_annotation() -> None:
    clean(
        """
@invariant
def bounded(state: State):
    return state.data >= 0
"""
    )


def test_invariant_rejects_a_non_predicate_return() -> None:
    result = check_source(
        "@invariant\ndef bounded(state: State) -> int:\n    return state.data\n",
        path="surface.vty",
    )

    assert only(result) == DECORATOR_MISMATCH
    assert "bool" in result.diagnostics[0].message


def test_invariant_needs_exactly_one_parameter() -> None:
    result = check_source(
        "@invariant\ndef unary() -> bool:\n    return True\n", path="surface.vty"
    )

    assert only(result) == DECORATOR_MISMATCH


def test_native_decorators_accept_configuration() -> None:
    clean(
        """
@invariant(name="bounded", reason="states stay non-negative")
def bounded(state: State) -> bool:
    return state.data >= 0


@tactic(name="inc")
def increment(state: State) -> State:
    return State(state.data + 1)
"""
    )


def test_unknown_decorators_are_ignored() -> None:
    clean(
        """
def wrap(fn: Any) -> Any:
    return fn


@wrap
def value() -> int:
    return 1
"""
    )


# ---------------------------------------------------------------------------
# Checker: verification scopes
# ---------------------------------------------------------------------------


def test_scope_block_type_checks() -> None:
    clean(
        """
@invariant
def bounded(state: State) -> bool:
    return state.data >= 0


with verification_scope(invariants=[bounded], name="loop") as scope:
    goal: State = State(1)
    scope.check(goal)

with verification_scope([bounded], strict=True):
    inner: State = State(2)
"""
    )


def test_scope_rejects_unknown_keywords() -> None:
    result = check_source(
        "with verification_scope(bogus=1):\n    print(1)\n", path="surface.vty"
    )

    assert only(result) == ARITY_MISMATCH
    assert "bogus" in result.diagnostics[0].message


def test_scope_takes_at_most_one_positional_argument() -> None:
    result = check_source(
        "with verification_scope([], [], []):\n    print(1)\n", path="surface.vty"
    )

    assert only(result) == ARITY_MISMATCH


def test_plain_with_blocks_stay_unsupported() -> None:
    result = check_source(
        'with open("x") as handle:\n    print(handle)\n', path="surface.vty"
    )

    assert only(result) == UNSUPPORTED
    assert "verification_scope" in result.diagnostics[0].message


def test_scope_bodies_share_the_enclosing_scope() -> None:
    clean(
        """
def run(state: State) -> int:
    with verification_scope(name="inner") as scope:
        scope.require(state)
        local: int = 2
    return local
"""
    )


def test_missing_annotations_are_still_reported_inside_scopes() -> None:
    result = check_source(
        'with verification_scope(name="x"):\n    value = 1\n', path="surface.vty"
    )

    assert only(result) == MISSING_ANNOTATION


def test_nested_scope_blocks_obey_module_rules() -> None:
    result = check_source(
        'with verification_scope(name="outer"):\n'
        '    with verification_scope(name="inner"):\n'
        "        value = 1\n",
        path="surface.vty",
    )

    assert only(result) == MISSING_ANNOTATION


def test_tactics_may_be_declared_inside_a_scope_block() -> None:
    clean(
        """
with verification_scope(name="loop"):
    @tactic
    def step(state: State) -> State:
        return State(state.data + 1)

    goal: State = step(State(0))
"""
    )


def test_every_adt_misuse_is_reported() -> None:
    result = check_source(
        "first: Option[int] = Some(1, 2)\nsecond: Result[int] = Ok(1)\n",
        path="surface.vty",
    )

    # Declarations are validated before statement bodies, so the bad annotation
    # (`Result[int]`) surfaces ahead of the bad constructor call.
    assert codes(result) == [INVALID_ANNOTATION, ARITY_MISMATCH]
