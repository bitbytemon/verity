"""Verity (``verity``): the seed implementation of the Verity toolchain.

Verity is a sovereign, statically verified language.  This package is its *seed*:
the reference implementation that defines the language's semantics and proves
them.  It depends on CPython to run, which is exactly what the self-hosting
milestone removes -- the compiler frontend (`src/frontend/*.vty`) and the native
driver (`src/driver/driver.vty`) are the parts already written in Verity itself.
The sources are not Python and do not live in this package: they are the Verity
tree at the repository root, which :mod:`verity._paths` locates.

The package bundles these cooperating pieces:

* :mod:`verity.checker` -- a static type checker for the fully annotated Verity
  subset, exposed through :func:`verity.checker.check_source` and
  :func:`verity.checker.check_file`;
* :mod:`verity.dag` -- the ported Monty verification kernel: every computation
  step is a :class:`verity.dag.State` node, tactics grow the graph and invariants
  are re-checked on audit;
* :mod:`verity.adt` -- the Phase 1.5 surface: ``Option[T]`` / ``Result[T, E]``,
  the unit ``Nothing`` value and ``with verification_scope(...)`` blocks;
* :mod:`verity.opcodes` -- the bytecode model: :class:`~verity.opcodes.Opcode`,
  :class:`~verity.opcodes.Instruction`, :class:`~verity.opcodes.CodeObject` and the
  ``.vbc`` container format;
* :mod:`verity.compiler` -- lowers a checked module to those code objects;
* :mod:`verity.vm` -- the stack machine that executes them, including the Verity
  object model and the verification surface.

:mod:`verity.runner` wires every half into the ``verity`` command line interface.
"""

from .adt import (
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
from .ast import (
    ANY,
    BOOL,
    DICT,
    FLOAT,
    INT,
    LIST,
    NONE,
    NOTHING,
    OPTION,
    RESULT,
    STR,
    ClassSignature,
    FunctionSignature,
    ModuleInterface,
    Parameter,
    VerityModule,
    VerityType,
    literal_type,
    option_of,
    parse_annotation,
    result_of,
    union_of,
)
from .checker import (
    CheckResult,
    TypeChecker,
    check_file,
    check_source,
)
from .compiler import (
    Compiler,
    bytecode_path,
    compile_file,
    compile_module,
    compile_result,
    compile_source,
    dump_code,
    load_code,
    parse_code,
    save_code,
)
from .dag import (
    Kernel,
    SearchEngine,
    State,
    TraceLog,
    invariant,
    tactic,
    verify_path,
)
from .errors import (
    Diagnostic,
    VerityError,
    VerityRuntimeError,
    VeritySearchExhausted,
    VerityTacticError,
    VerityTypeError,
    VerityVerificationError,
    Violation,
)
from .opcodes import (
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
from .vm import (
    BoundMethod,
    Frame,
    Function,
    InvariantCheck,
    VerityClass,
    VerityInstance,
    VeritySuper,
    VerityVM,
    TacticCall,
    execute_code,
    run_code,
)

__version__ = "0.1.0"

__all__ = [
    "ANY",
    "BOOL",
    "BYTECODE_SUFFIX",
    "DICT",
    "FLOAT",
    "FORMAT_VERSION",
    "INT",
    "LIST",
    "MAGIC",
    "NONE",
    "NOTHING",
    "OPTION",
    "RESULT",
    "STR",
    "BoundMethod",
    "CheckResult",
    "ClassSignature",
    "CodeObject",
    "Compiler",
    "Diagnostic",
    "Err",
    "Frame",
    "Function",
    "FunctionSignature",
    "Instruction",
    "InvariantCheck",
    "Kernel",
    "ModuleInterface",
    "Nothing",
    "Ok",
    "Opcode",
    "Option",
    "Param",
    "Parameter",
    "VerityClass",
    "VerityError",
    "VerityInstance",
    "VerityModule",
    "VerityRuntimeError",
    "VeritySearchExhausted",
    "VeritySuper",
    "VerityTacticError",
    "VerityType",
    "VerityTypeError",
    "VerityVM",
    "VerityVerificationError",
    "Result",
    "SearchEngine",
    "Some",
    "State",
    "TacticCall",
    "TraceLog",
    "TypeChecker",
    "VerificationScope",
    "Violation",
    "__version__",
    "bytecode_path",
    "check_file",
    "check_source",
    "compile_file",
    "compile_module",
    "compile_result",
    "compile_source",
    "deserialize",
    "disassemble",
    "dump_code",
    "execute_code",
    "invariant",
    "literal_type",
    "load_code",
    "option_of",
    "parse_annotation",
    "parse_code",
    "result_of",
    "run_code",
    "runtime_namespace",
    "save_code",
    "serialize",
    "stack_effect",
    "tactic",
    "union_of",
    "verification_scope",
    "verify_path",
]
