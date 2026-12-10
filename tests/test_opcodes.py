"""Tests for the Phase 2 bytecode layer (:mod:`verity.opcodes`).

The module under test owns three things:

* the :class:`~verity.opcodes.Opcode` enum and its documented stack effects;
* the :class:`~verity.opcodes.CodeObject` container (an immutable tree of
  instructions, constant/name pools and a line table);
* the ``.vbc`` envelope, a magic-headed JSON document that round-trips a whole
  code-object tree so modules can be shipped without their source.
"""

from __future__ import annotations

import dataclasses

import pytest

from verity.errors import VerityRuntimeError
from verity.opcodes import (
    BYTECODE_SUFFIX,
    FORMAT_VERSION,
    MAGIC,
    CodeObject,
    Instruction,
    Opcode,
    Param,
    deserialize,
    disassemble,
    serialize,
    stack_effect,
)


def code_of(*instructions: Instruction, **kwargs) -> CodeObject:
    """Build a module code object from ``instructions``."""
    kwargs.setdefault("name", "<module>")
    return CodeObject(instructions=tuple(instructions), **kwargs)


def simple() -> CodeObject:
    """A tiny module: ``answer = 42``."""
    return code_of(
        Instruction(Opcode.LOAD_CONST, 0, line=1),
        Instruction(Opcode.STORE_NAME, 0, line=1),
        Instruction(Opcode.LOAD_CONST, 1, line=1),
        Instruction(Opcode.RETURN_VALUE, None, line=1),
        consts=(42, None),
        names=("answer",),
    )


# ---------------------------------------------------------------------------
# Opcode enum
# ---------------------------------------------------------------------------


def test_opcodes_are_strings() -> None:
    assert Opcode.LOAD_CONST == "LOAD_CONST"
    assert Opcode("RETURN_VALUE") is Opcode.RETURN_VALUE
    assert str(Opcode.BUILD_CLASS) == "BUILD_CLASS"
    assert repr(Opcode.NOP) == "<Opcode.NOP>"


def test_every_opcode_is_unique() -> None:
    names = [opcode.value for opcode in Opcode]
    assert len(names) == len(set(names))


def test_every_opcode_documents_its_stack_effect() -> None:
    for opcode in Opcode:
        effect = stack_effect(opcode)
        assert isinstance(effect, str) and effect, opcode


def test_stack_effect_accepts_plain_strings() -> None:
    assert stack_effect("POP_TOP") == "pop 1"
    with pytest.raises(ValueError):
        stack_effect("NOT_AN_OPCODE")


def test_bytecode_suffix_and_magic_are_stable() -> None:
    assert BYTECODE_SUFFIX == ".vbc"
    assert MAGIC.startswith(b"VRT")
    assert FORMAT_VERSION == 1


# ---------------------------------------------------------------------------
# Instruction and Param
# ---------------------------------------------------------------------------


def test_instruction_renders_its_argument() -> None:
    assert str(Instruction(Opcode.NOP)) == "NOP"
    assert str(Instruction(Opcode.LOAD_CONST, 3)) == "LOAD_CONST 3"
    assert str(Instruction(Opcode.JUMP, "loop")) == "JUMP loop"
    assert (
        str(Instruction(Opcode.CALL_FUNCTION, {"pos": 1, "kw": 0}))
        == "CALL_FUNCTION {pos=1, kw=0}"
    )


def test_instruction_round_trips_through_dict() -> None:
    instruction = Instruction(Opcode.STORE_NAME, 2, line=7, column=5)
    payload = instruction.as_dict()

    assert payload == {"op": "STORE_NAME", "arg": 2, "line": 7, "column": 5}
    assert Instruction.from_dict(payload) == instruction


def test_instruction_from_dict_defaults_metadata() -> None:
    instruction = Instruction.from_dict({"op": "NOP"})

    assert instruction == Instruction(Opcode.NOP, None, line=0, column=0)


def test_instruction_from_dict_rejects_unknown_opcodes() -> None:
    with pytest.raises(VerityRuntimeError) as error:
        Instruction.from_dict({"op": "TELEPORT"})

    assert error.value.phase == "compile"
    assert "TELEPORT" in str(error.value)


def test_param_round_trips_through_dict() -> None:
    param = Param("value", "keyword_only", has_default=True)

    assert param.as_dict() == {
        "name": "value",
        "kind": "keyword_only",
        "has_default": True,
    }
    assert Param.from_dict(param.as_dict()) == param


def test_param_defaults_to_a_plain_positional() -> None:
    assert Param.from_dict({"name": "item"}) == Param("item", "positional", False)

# ---------------------------------------------------------------------------
# CodeObject validation and accessors
# ---------------------------------------------------------------------------


def test_code_object_defaults_describe_a_module() -> None:
    code = CodeObject(name="<module>")

    assert code.kind == "module"
    assert code.filename == "<string>"
    assert code.qualified_name == "<module>"
    assert len(code) == 0
    assert list(code) == []
    assert code.sourcemap() == ()


def test_code_object_is_frozen() -> None:
    code = simple()

    with pytest.raises(dataclasses.FrozenInstanceError):
        code.name = "other"


def test_code_object_normalises_sequences() -> None:
    code = CodeObject(
        name="<module>",
        instructions=[Instruction(Opcode.NOP, line=1)],
        consts=[1],
        names=["x"],
    )

    assert isinstance(code.instructions, tuple)
    assert isinstance(code.consts, tuple)
    assert isinstance(code.names, tuple)


def test_code_object_rejects_non_instructions() -> None:
    with pytest.raises(VerityRuntimeError) as error:
        CodeObject(name="<module>", instructions=("NOP",))

    assert "non-instruction" in str(error.value)


def test_code_object_rejects_unknown_opcode_names() -> None:
    with pytest.raises(VerityRuntimeError) as error:
        CodeObject(name="<module>", instructions=({"op": "nope"},))

    assert error.value.phase == "compile"


def test_code_object_accepts_plain_opcode_strings() -> None:
    code = CodeObject(
        name="<module>", instructions=[Instruction("NOP", None, line=1)]
    )

    assert code[0].op is Opcode.NOP


def test_line_table_must_match_instructions() -> None:
    with pytest.raises(VerityRuntimeError) as error:
        CodeObject(
            name="<module>",
            instructions=[Instruction(Opcode.NOP, line=1)],
            linetable=(1, 2),
        )

    assert "line table" in str(error.value)


def test_column_table_must_match_instructions() -> None:
    with pytest.raises(VerityRuntimeError) as error:
        CodeObject(
            name="<module>",
            instructions=[Instruction(Opcode.NOP, line=1)],
            columntable=(1, 2),
        )

    assert "column table" in str(error.value)


def test_line_and_column_lookup_clamp_out_of_range_offsets() -> None:
    code = code_of(
        Instruction(Opcode.NOP, None, line=3, column=8),
        Instruction(Opcode.NOP, None, line=4, column=9),
    )

    assert code.line_for(1) == 4
    assert code.column_for(0) == 8
    assert code.line_for(99) == 0
    assert code.column_for(-1) == 0


def test_code_object_pools_are_bounds_checked() -> None:
    code = simple()

    assert code.const(0) == 42
    assert code.name_at(0) == "answer"
    with pytest.raises(VerityRuntimeError) as consts:
        code.const(5)
    with pytest.raises(VerityRuntimeError) as names:
        code.name_at(5)
    with pytest.raises(VerityRuntimeError) as locals_:
        code.varname_at(0)

    assert consts.value.phase == "runtime"
    assert "constant index" in str(consts.value)
    assert "name index" in str(names.value)
    assert "local index" in str(locals_.value)


def test_varnames_are_addressable() -> None:
    code = code_of(
        Instruction(Opcode.LOAD_FAST, 1, line=1),
        varnames=("first", "second"),
    )

    assert code.varname_at(1) == "second"
    assert code[0].arg == 1


def test_sourcemap_pairs_offsets_with_opcodes_and_lines() -> None:
    code = simple()

    assert [entry[0] for entry in code.sourcemap()] == [0, 1, 2, 3]
    assert code.sourcemap()[1] == (1, "STORE_NAME", 1)


# ---------------------------------------------------------------------------
# Disassembly and fingerprinting
# ---------------------------------------------------------------------------


def test_disassemble_renders_pools_inline() -> None:
    listing = disassemble(simple())

    assert listing.splitlines()[0].startswith("<module <module> file=<string>")
    assert "LOAD_CONST            0 (42)" in listing
    assert "STORE_NAME            0 (answer)" in listing
    assert "consts:" in listing


def test_disassemble_can_hide_the_constant_pool() -> None:
    listing = simple().disassemble(show_consts=False)

    assert "consts:" not in listing


def test_disassemble_marks_unknown_pool_entries() -> None:
    code = code_of(Instruction(Opcode.LOAD_CONST, 7, line=1))

    assert "7 (?)" in code.disassemble()


def test_digest_is_stable_and_sensitive_to_the_body() -> None:
    first = simple()
    second = simple()

    assert first.digest == second.digest
    assert len(first.digest) == 64
    assert first.short_digest == first.digest[:12]

    changed = code_of(
        *(first.instructions + (Instruction(Opcode.NOP, line=1),)),
        consts=first.consts,
        names=first.names,
    )
    assert changed.digest != first.digest


def test_repr_names_the_object_and_its_pools() -> None:
    text = repr(simple())

    assert text.startswith("CodeObject('<module>'")
    assert "instructions=4" in text
    assert "consts=2" in text


# ---------------------------------------------------------------------------
# Serialisation: the ``.vbc`` envelope
# ---------------------------------------------------------------------------


def test_serialize_prefixes_the_magic_header() -> None:
    data = serialize(simple())

    assert data.startswith(MAGIC)
    assert b'"magic":"verity"' in data
    assert b'"version":1' in data


def test_round_trip_preserves_the_code_tree() -> None:
    code = simple()
    restored = deserialize(serialize(code))

    assert restored == code
    assert restored.digest == code.digest
    assert restored.disassemble() == code.disassemble()


def test_round_trip_preserves_tagged_constants() -> None:
    nested = CodeObject(
        name="inner",
        kind="function",
        instructions=(Instruction(Opcode.RETURN_VALUE, 0, line=2),),
        consts=(None,),
    )
    code = code_of(
        Instruction(Opcode.RETURN_VALUE, 0, line=1),
        consts=(
            None,
            1,
            2.5,
            "text",
            True,
            (1, "two", (3,)),
            b"\x00\xff",
            1 + 2j,
            Ellipsis,
            nested,
        ),
    )

    restored = deserialize(serialize(code))

    assert restored.consts[5] == (1, "two", (3,))
    assert restored.consts[6] == b"\x00\xff"
    assert restored.consts[7] == 1 + 2j
    assert restored.consts[8] is Ellipsis
    assert isinstance(restored.consts[9], CodeObject)
    assert restored.consts[9] == nested
    assert restored.consts[4] is True


def test_round_trip_keeps_nested_code_objects_typed() -> None:
    inner = CodeObject(
        name="f",
        kind="function",
        instructions=(Instruction(Opcode.RETURN_VALUE, 0, line=3),),
        consts=(None,),
        params=(Param("x"),),
        varnames=("x",),
    )
    code = code_of(
        Instruction(Opcode.LOAD_CONST, 0, line=1),
        Instruction(Opcode.RETURN_VALUE, None, line=1),
        consts=(inner, None),
    )

    restored = deserialize(serialize(code))
    child = restored.consts[0]

    assert isinstance(child, CodeObject)
    assert child.params == (Param("x"),)
    assert child.varnames == ("x",)
    assert child.kind == "function"


def test_unserialisable_constants_are_rejected() -> None:
    code = code_of(
        Instruction(Opcode.LOAD_CONST, 0, line=1),
        consts=(object(),),
    )

    with pytest.raises(VerityRuntimeError) as error:
        serialize(code)

    assert "cannot serialise" in str(error.value)


def test_serialize_requires_a_code_object() -> None:
    with pytest.raises(VerityRuntimeError):
        serialize("not bytecode")


def test_deserialize_requires_bytes() -> None:
    with pytest.raises(VerityRuntimeError) as error:
        deserialize("VRTBYTECODE")

    assert "must be bytes" in str(error.value)


def test_deserialize_rejects_foreign_payloads() -> None:
    with pytest.raises(VerityRuntimeError) as error:
        deserialize(b"\x00\x01\x02")

    assert "magic" in str(error.value)


def test_deserialize_rejects_corrupted_json() -> None:
    with pytest.raises(VerityRuntimeError) as error:
        deserialize(MAGIC + b"{not json")

    assert "corrupted" in str(error.value)


def test_deserialize_rejects_payloads_without_a_code_object() -> None:
    with pytest.raises(VerityRuntimeError) as error:
        deserialize(MAGIC + b'{"magic": "verity", "version": 1}')

    assert "missing code object" in str(error.value)


def test_deserialize_rejects_future_format_versions() -> None:
    payload = (
        MAGIC + b'{"code": {"name": "<module>"}, "magic": "verity", "version": 99}'
    )

    with pytest.raises(VerityRuntimeError) as error:
        deserialize(payload)

    assert "unsupported bytecode version 99" in str(error.value)


def test_deserialize_reports_malformed_code_objects() -> None:
    payload = MAGIC + b'{"code": {"kind": "module"}, "magic": "verity", "version": 1}'

    with pytest.raises(VerityRuntimeError) as error:
        deserialize(payload)

    assert "malformed code object" in str(error.value)


def test_deserialize_rejects_malformed_bytes_constants() -> None:
    payload = (
        MAGIC
        + b'{"code": {"name": "<module>", "consts": [{"__bytes__": "zz"}]}, '
        b'"magic": "verity", "version": 1}'
    )

    with pytest.raises(VerityRuntimeError) as error:
        deserialize(payload)

    assert "malformed bytes constant" in str(error.value)


def test_code_object_offers_byte_helpers() -> None:
    code = simple()

    assert CodeObject.from_bytes(code.to_bytes()) == code

