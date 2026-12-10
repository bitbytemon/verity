#!/bin/sh
# Build and exercise the self-hosted Verity driver without the Python seed.
#
# stage0/driver.c is the C translation unit the Verity driver emits for
# src/driver/driver.vty, so compiling it with a host C compiler produces the
# driver the seed would have produced: the language builds itself with nothing
# but a C compiler.
#
#   build        compile stage0/driver.c into build/verity, then check that the
#                checked-in unit is current (default)
#   verify       check that the checked-in unit is current, rebuilding first
#   test         run the native programs in tests/selfhost
#   clean        delete the build directory
#
# Every task builds first, so it always starts from a binary compiled out of the
# checked-in unit. A stale unit is a real failure: it would build a driver that
# does not match its own source. Regenerate it with
#
#     build/verity compile src/driver/driver.vty -o stage0/driver.c
#
# usage: tools/selfhost.sh [build|verify|test|clean] [options]
#
#   --cc CMD     the C compiler driver to use (default: VERITY_CC, then the
#                first of cc, gcc, clang, tcc or zig on PATH)
#   --out DIR    where build output goes (default: build/)
#   --no-verify  compile without comparing the unit
#
# Windows users have tools/selfhost.ps1, which also reaches Visual Studio's cl
# inside its developer environment.
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)

#: The checked-in stage-zero unit and the pieces it needs to build.
unit=$root/stage0/driver.c
header=$root/src/runtime
cases=$root/tests/selfhost
build=$root/build
executable=verity

#: The driver's own source as the unit names it, relative to the repository
#: root: the checked-in unit is only reproducible through this exact path.
source_path=src/driver/driver.vty

task=build
requested=
verify=1

while [ $# -gt 0 ]; do
    case $1 in
        build|verify|test|clean) task=$1 ;;
        --cc)
            shift
            [ $# -gt 0 ] || { echo "selfhost: --cc needs a compiler" >&2; exit 2; }
            requested=$1
            ;;
        --cc=*) requested=${1#--cc=} ;;
        --out)
            shift
            [ $# -gt 0 ] || { echo "selfhost: --out needs a directory" >&2; exit 2; }
            build=$1
            ;;
        --out=*) build=${1#--out=} ;;
        --no-verify) verify=0 ;;
        -h|--help)
            sed -n '2,29p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "selfhost: unknown argument $1" >&2
            exit 2
            ;;
    esac
    shift
done

if [ -z "$requested" ]; then
    requested=${VERITY_CC:-}
fi
if [ -n "$requested" ]; then
    compiler=$(command -v "$requested" 2>/dev/null || true)
    if [ -z "$compiler" ]; then
        echo "selfhost: cannot find C compiler '$requested'" >&2
        exit 1
    fi
else
    compiler=
    for candidate in cc gcc clang tcc zig; do
        if found=$(command -v "$candidate" 2>/dev/null); then
            compiler=$found
            break
        fi
    done
    if [ -z "$compiler" ]; then
        echo "selfhost: no C compiler found; install cc, gcc, clang, tcc or zig, or set VERITY_CC" >&2
        exit 1
    fi
fi

name=$(basename "$compiler")
case $name in
    zig) family=zig ;;
    tcc) family=tiny ;;
    *) family=gnu ;;
esac

program=$build/$executable


digest() {
    # The SHA256 of $1, through whichever tool this host has.
    if command -v sha256sum >/dev/null 2>&1; then
        digest_value=$(sha256sum "$1" | cut -d' ' -f1)
    elif command -v shasum >/dev/null 2>&1; then
        digest_value=$(shasum -a 256 "$1" | cut -d' ' -f1)
    else
        digest_value=unavailable
    fi
    printf '%s\n' "$digest_value"
}


compile_unit() {
    # Compile the C unit $1 into the executable $2 with the host compiler.
    #
    # The runtime's float helpers call `fmod` and `floor`, which only the C
    # library on a POSIX host keeps out of the default link: glibc and its peers
    # need `-lm` (MSVC links the CRT on its own, and `zig cc` resolves libm
    # itself). This is a property of the runtime header, not of the driver.
    case $family in
        zig) "$compiler" cc -std=c11 -O2 -I "$header" -o "$2" "$1" ;;
        tiny) "$compiler" -I "$header" -o "$2" "$1" -lm ;;
        *) "$compiler" -std=c11 -O2 -I "$header" -o "$2" "$1" -lm ;;
    esac
}


run_build() {
    mkdir -p "$build"
    echo "selfhost: building $executable with $name ($compiler)"
    compile_unit "$unit" "$program"
    if [ ! -x "$program" ]; then
        echo "selfhost: the compiler reported success but produced no $program" >&2
        exit 1
    fi
    echo "selfhost: wrote $program"
}


run_verify() {
    # The banner records the path the driver was given, so the comparison only
    # holds when the driver runs from the repository root on the same relative
    # source path the checked-in unit was emitted from.
    regenerated=$build/driver.regen.c
    ( cd "$root" && "$program" compile "$source_path" -o "$regenerated" )
    stored=$(digest "$unit")
    emitted=$(digest "$regenerated")
    if [ "$stored" != "$emitted" ]; then
        {
            echo "selfhost: stage0/driver.c is stale: the built driver emits a different unit."
            echo "  stage0/driver.c  $stored"
            echo "  $regenerated  $emitted"
            echo "Regenerate the checked-in unit from the same path the build uses:"
            echo "  $executable compile src/driver/driver.vty -o stage0/driver.c"
        } >&2
        exit 1
    fi
    echo "selfhost: stage0/driver.c is current (sha256 $stored)"
}


run_tests() {
    # Each case is a `.vty` module beside a `.expected` file with the exact
    # standard output it prints. Comparing text rather than exit status is what
    # makes the cases worth keeping: a driver that miscompiles a loop still
    # exits zero. Line endings are normalised first, because a C `stdout` in
    # text mode turns each newline into CRLF on some hosts.
    mkdir -p "$build/selfhost"
    total=0
    failures=0
    for case in "$cases"/*.vty; do
        if [ ! -e "$case" ]; then
            echo "selfhost: no cases in $cases" >&2
            exit 1
        fi
        total=$((total + 1))
        base=$(basename "$case" .vty)
        expected=$cases/$base.expected
        if [ ! -e "$expected" ]; then
            echo "FAIL $base (no $base.expected beside it)"
            failures=$((failures + 1))
            continue
        fi
        if ! "$program" check "$case" >/dev/null; then
            echo "FAIL $base (check reported diagnostics)"
            failures=$((failures + 1))
            continue
        fi
        if ! "$program" compile "$case" -o "$build/selfhost/$base.c" >/dev/null; then
            echo "FAIL $base (compile failed)"
            failures=$((failures + 1))
            continue
        fi
        if ! compile_unit "$build/selfhost/$base.c" "$build/selfhost/$base"; then
            echo "FAIL $base (the host compiler rejected the unit)"
            failures=$((failures + 1))
            continue
        fi
        if ! "$build/selfhost/$base" > "$build/selfhost/$base.out"; then
            echo "FAIL $base (exited with a failure status)"
            failures=$((failures + 1))
            continue
        fi
        tr -d '\r' < "$build/selfhost/$base.out" > "$build/selfhost/$base.norm"
        if cmp -s "$build/selfhost/$base.norm" "$expected"; then
            echo "ok   $base"
            continue
        fi
        failures=$((failures + 1))
        echo "FAIL $base (output differs)"
        diff -u "$expected" "$build/selfhost/$base.norm" | sed -n '1,20p' | sed 's/^/     /'
    done
    if [ "$failures" -gt 0 ]; then
        echo "selfhost: $failures of $total native cases failed"
        exit 1
    fi
    echo "selfhost: $total native cases passed"
}


if [ "$task" = clean ]; then
    if [ -d "$build" ]; then
        rm -rf "$build"
        echo "selfhost: removed $build"
    else
        echo "selfhost: nothing to remove; $build does not exist"
    fi
    exit 0
fi

run_build
if [ "$verify" -eq 1 ]; then
    run_verify
fi
if [ "$task" = test ]; then
    run_tests
fi

