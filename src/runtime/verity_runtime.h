/*
 * verity_runtime.h -- the zero-dependency C99 runtime for Verity native targets.
 *
 * Generated C code includes this header and nothing else.  Everything here is
 * `static inline`, so the header can be included by a single translation unit
 * (the normal case for `verity driver build`) without producing duplicate symbols.
 *
 * The runtime provides eight things:
 *
 *   1. the primitive ABI: `verity_str`, `verity_tag`, `verity_unit`, `verity_int`,
 *      `verity_float`, `verity_bool`;
 *   2. runtime invariant verification traps (`verity_trap`, `VRT_REQUIRE`,
 *      `VRT_UNREACHABLE`) that abort the process with exit code 70;
 *   3. a bump allocator (`verity_alloc`, `verity_reset`) backing string operations;
 *   4. printing and formatting that reproduces the VM's `print()` output --
 *      in particular `repr(float)`, which is a shortest round-trip decimal,
 *      and `verity_str_repr`, the quoting a list display shows;
 *   5. the primitive surface of `verity/primitives.py`: growable text buffers,
 *      sequences of strings, the read-only `tuple[str, ...]` type over that same
 *      sequence storage, string-keyed tables, the text helpers, file
 *      streams, the standard streams and the host services (arguments,
 *      whole-file IO, environment, child processes);
 *   6. the growable, item-size-typed storage behind the generated `list[T]`
 *      types (`verity__list_*`) and the string-keyed storage behind the generated
 *      `dict[str, V]` types (`verity__dict_*`), which the per-instantiation inline
 *      accessors in the generated unit are built on;
 *   7. the fixed-size record storage behind the generated user classes
 *      (`verity__record_*`), which the per-class inline field accessors in the
 *      generated unit lay a `struct` over;
 *   8. the tagged `verity_any` value behind an `Any` annotation, whose tag is
 *      the backend's kind code, so `isinstance()` is a comparison of the tag and
 *      a `list` or `dict` of `Any` reuses the item-size-typed storage above.
 *
 * There is no reference counting, no garbage collection and no libc beyond the
 * C99 standard library.  Strings are immutable, NUL-terminated and owned by the
 * arena for the lifetime of the process.  Buffers, sequences, tables, lists,
 * dicts, records and open files are named by `int` handles into process-wide
 * tables: a handle is an ordinary value, so it can be stored in a local, a
 * field or a tagged union, and it lives until the process exits (or, for files,
 * until it is closed).
 */

#ifndef VRT_RUNTIME_H
#define VRT_RUNTIME_H

#include <errno.h>
#include <math.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <direct.h>
#include <fcntl.h>
#include <io.h>
#else
#include <sys/stat.h>
#endif

/* ------------------------------------------------------------------------- */
/* Primitive ABI                                                             */
/* ------------------------------------------------------------------------- */

/*: Version of the generated-code ABI described by this header. */
#define VRT_RUNTIME_VERSION 7

/*: Exit status used when a runtime invariant is violated. */
#define VRT_EXIT_TRAP 70

/*: Machine integer, exactly 64 bits wide. */
typedef int64_t verity_int;
/*: Machine float, exactly IEEE-754 binary64. */
typedef double verity_float;
/*: Machine boolean. */
typedef bool verity_bool;
/*: Immutable NUL-terminated UTF-8 string. */
typedef const char *verity_str;
/*: A `list[str]`: a handle into the sequence table, spelled as its own C type.
 *
 * The handle is the same `verity_int` `sequence_new()` answers, but the driver
 * records parameter types as text and reads the kind back out of them, so a
 * `list[str]` parameter has to be distinguishable from an `int` one at the
 * source level even though it lowers to the same value.
 */
typedef verity_int verity_strlist;
/*: Discriminant of a generated tagged union. */
typedef uint8_t verity_tag;
/*: The only inhabitant of `None`. */
typedef uint8_t verity_unit;

/*: Tag of the `Nothing` variant of `Option[T]`. */
#define VRT_OPTION_NOTHING ((verity_tag)0)
/*: Tag of the `Some` variant of `Option[T]`. */
#define VRT_OPTION_SOME ((verity_tag)1)
/*: Tag of the `Ok` variant of `Result[T, E]`. */
#define VRT_RESULT_OK ((verity_tag)0)
/*: Tag of the `Err` variant of `Result[T, E]`. */
#define VRT_RESULT_ERR ((verity_tag)1)

/*: A `None` value as produced by the `None` literal. */
#define VRT_UNIT ((verity_unit)0)

/* ------------------------------------------------------------------------- */
/* Runtime invariant verification traps                                      */
/* ------------------------------------------------------------------------- */

/*
 * A trap is the native counterpart of a Python exception: the generated code
 * cannot recover, so it reports the violated invariant on stderr and exits
 * with VRT_EXIT_TRAP.  Every trap is unconditional and allocation free.
 */
static inline void verity_trap(const char *message, const char *file, int line) {
    fflush(stdout);
    if (file != NULL && line > 0) {
        fprintf(stderr, "verity: runtime invariant violated: %s (%s:%d)\n",
                message != NULL ? message : "trap", file, line);
    } else {
        fprintf(stderr, "verity: runtime invariant violated: %s\n",
                message != NULL ? message : "trap");
    }
    fflush(stderr);
    exit(VRT_EXIT_TRAP);
}

/*: Abort unless `condition` holds. */
#define VRT_REQUIRE(condition, message)                                       \
    do {                                                                      \
        if (!(condition)) {                                                   \
            verity_trap((message), __FILE__, __LINE__);                          \
        }                                                                     \
    } while (0)

/*: Abort: the enclosing branch must never be reached. */
#define VRT_UNREACHABLE(message) verity_trap((message), __FILE__, __LINE__)

/*: Abort when `pointer` is NULL. */
#define VRT_REQUIRE_NONNULL(pointer, message)                                 \
    VRT_REQUIRE((pointer) != NULL, (message))

/* ------------------------------------------------------------------------- */
/* State allocations                                                          */
/* ------------------------------------------------------------------------- */

/*: Bytes reserved for the first arena block; override before including. */
#ifndef VRT_ARENA_BYTES
#define VRT_ARENA_BYTES (1024u * 1024u)
#endif

static char verity__arena[VRT_ARENA_BYTES];
static size_t verity__arena_used = 0u;

/*: A block of arena memory handed out once the first one has filled up. */
typedef struct verity__arena_chunk {
    struct verity__arena_chunk *next;
    size_t size;
    size_t used;
    char *bytes;
} verity__arena_chunk;

static verity__arena_chunk *verity__arena_chunks = NULL;
static size_t verity__arena_chunk_size = VRT_ARENA_BYTES;

/*: Bytes still available in the arena. */
static inline size_t verity_arena_remaining(void) {
    size_t remaining = (size_t)VRT_ARENA_BYTES - verity__arena_used;
    verity__arena_chunk *chunk = verity__arena_chunks;
    while (chunk != NULL) {
        remaining += chunk->size - chunk->used;
        chunk = chunk->next;
    }
    return remaining;
}

/*: Forget every allocation; valid because strings are only read, never freed. */
static inline void verity_reset(void) {
    verity__arena_chunk *chunk = verity__arena_chunks;
    while (chunk != NULL) {
        verity__arena_chunk *next = chunk->next;
        free(chunk);
        chunk = next;
    }
    verity__arena_chunks = NULL;
    verity__arena_chunk_size = VRT_ARENA_BYTES;
    verity__arena_used = 0u;
    verity__arena[0] = '\0';
}

/*: Carve `size` zeroed bytes out of a fresh arena block. */
static inline void *verity__arena_grow(size_t size) {
    size_t wanted = verity__arena_chunk_size > size ? verity__arena_chunk_size : size;
    size_t header = (sizeof(verity__arena_chunk) + 7u) & ~(size_t)7u;
    verity__arena_chunk *chunk =
        (verity__arena_chunk *)malloc(header + wanted);
    void *block;
    if (chunk == NULL) {
        verity_trap("runtime arena exhausted", NULL, 0);
    }
    chunk->bytes = (char *)chunk + header;
    chunk->size = wanted;
    chunk->used = size;
    chunk->next = verity__arena_chunks;
    verity__arena_chunks = chunk;
    if (verity__arena_chunk_size < ((size_t)1u << 24)) {
        verity__arena_chunk_size *= 2u;
    }
    block = chunk->bytes;
    memset(block, 0, size);
    return block;
}

/*
 * Allocate `size` bytes from the arena.  The block is 8-byte aligned and
 * zero-initialised, and the function traps instead of returning NULL.
 */
static inline void *verity_alloc(size_t size) {
    size_t aligned = (size + 7u) & ~(size_t)7u;
    verity__arena_chunk *chunk;
    void *block;
    if (aligned == 0u) {
        aligned = 8u;
    }
    if (aligned <= (size_t)VRT_ARENA_BYTES - verity__arena_used) {
        block = verity__arena + verity__arena_used;
        verity__arena_used += aligned;
        memset(block, 0, aligned);
        return block;
    }
    for (chunk = verity__arena_chunks; chunk != NULL; chunk = chunk->next) {
        if (chunk->size - chunk->used >= aligned) {
            block = chunk->bytes + chunk->used;
            chunk->used += aligned;
            memset(block, 0, aligned);
            return block;
        }
    }
    return verity__arena_grow(aligned);
}

/*: Copy `size` bytes into the arena and return the (always mutable) copy. */
static inline void *verity_alloc_copy(const void *source, size_t size) {
    void *block = verity_alloc(size);
    if (size > 0u && source != NULL) {
        memcpy(block, source, size);
    }
    return block;
}

/* ------------------------------------------------------------------------- */
/* Strings                                                                    */
/* ------------------------------------------------------------------------- */

/*: Length in bytes of `text` (0 for NULL). */
static inline size_t verity_str_len(verity_str text) {
    return text != NULL ? strlen(text) : (size_t)0;
}

/*: Byte-wise equality; NULL is equal to the empty string. */
static inline verity_bool verity_str_eq(verity_str left, verity_str right) {
    return (verity_bool)(strcmp(left != NULL ? left : "",
                             right != NULL ? right : "") == 0);
}

/*: Lexicographic comparison, exactly like `strcmp`. */
static inline int verity_str_compare(verity_str left, verity_str right) {
    return strcmp(left != NULL ? left : "", right != NULL ? right : "");
}

/*: `left + right`, allocated in the arena. */
static inline verity_str verity_str_concat(verity_str left, verity_str right) {
    size_t left_length = verity_str_len(left);
    size_t right_length = verity_str_len(right);
    char *buffer = (char *)verity_alloc(left_length + right_length + 1u);
    if (left_length > 0u) {
        memcpy(buffer, left, left_length);
    }
    if (right_length > 0u) {
        memcpy(buffer + left_length, right, right_length);
    }
    buffer[left_length + right_length] = '\0';
    return buffer;
}

/*: `text * count` (Python's string repetition), allocated in the arena. */
static inline verity_str verity_str_repeat(verity_str text, verity_int count) {
    size_t length = verity_str_len(text);
    size_t total;
    char *buffer;
    verity_int index;
    if (count <= 0) {
        return "";
    }
    total = length * (size_t)count;
    buffer = (char *)verity_alloc(total + 1u);
    for (index = 0; index < count; ++index) {
        if (length > 0u) {
            memcpy(buffer + (size_t)index * length, text, length);
        }
    }
    buffer[total] = '\0';
    return buffer;
}

/*: The `[start, stop)` byte range, allocated in the arena. */
static inline verity_str verity_str_slice(verity_str text, verity_int start, verity_int stop) {
    size_t length = verity_str_len(text);
    size_t from;
    size_t to;
    char *buffer;
    if (start < 0) {
        start += (verity_int)length;
    }
    if (stop < 0) {
        stop += (verity_int)length;
    }
    if (start < 0) {
        start = 0;
    }
    if (stop > (verity_int)length) {
        stop = (verity_int)length;
    }
    if (stop < start) {
        stop = start;
    }
    from = (size_t)start;
    to = (size_t)stop;
    buffer = (char *)verity_alloc(to - from + 1u);
    if (to > from) {
        memcpy(buffer, text + from, to - from);
    }
    buffer[to - from] = '\0';
    return buffer;
}

/*: `text[index]`: a fresh one-character string (traps when out of range). */
static inline verity_str verity_str_char(verity_str text, verity_int index) {
    size_t length = verity_str_len(text);
    char *buffer;
    if (index < 0) {
        index += (verity_int)length;
    }
    if (index < 0 || index >= (verity_int)length) {
        verity_trap("string index out of range", NULL, 0);
    }
    buffer = (char *)verity_alloc(2u);
    buffer[0] = text[(size_t)index];
    buffer[1] = '\0';
    return buffer;
}

/*: `str(value)` for an integer, allocated in the arena. */
static inline verity_str verity_str_from_int(verity_int value) {
    char *buffer = (char *)verity_alloc(32u);
    snprintf(buffer, 32u, "%lld", (long long)value);
    return buffer;
}

/*: `str(value)` for a boolean. */
static inline verity_str verity_str_from_bool(verity_bool value) {
    return value ? "True" : "False";
}

/*: `str(None)`. */
static inline verity_str verity_str_from_unit(verity_unit value) {
    (void)value;
    return "None";
}

/* ------------------------------------------------------------------------- */
/* Number formatting                                                          */
/* ------------------------------------------------------------------------- */

/*
 * Render `value` exactly like the VM's `repr(float)`:
 *
 *   * the shortest decimal that round-trips back to the same double,
 *   * fixed notation for exponents in [-4, 16), scientific otherwise,
 *   * always at least one fractional digit (`7.0`, not `7`),
 *   * a two-digit signed exponent (`1e-05`, `1e+16`).
 */
static inline void verity_format_double(double value, char *out, size_t capacity) {
    char scientific[64];
    char digits[40];
    size_t count = 0u;
    const char *cursor;
    verity_bool negative = false;
    int exponent = 0;
    int precision;
    char *write = out;
    size_t written;

    if (capacity == 0u) {
        return;
    }
    if (isnan(value)) {
        snprintf(out, capacity, "nan");
        return;
    }
    if (isinf(value)) {
        snprintf(out, capacity, value < 0.0 ? "-inf" : "inf");
        return;
    }
    if (value == 0.0) {
        snprintf(out, capacity, signbit(value) ? "-0.0" : "0.0");
        return;
    }

    /* Shortest round-trip mantissa. */
    for (precision = 0; precision <= 17; ++precision) {
        snprintf(scientific, sizeof scientific, "%.*e", precision, value);
        if (strtod(scientific, NULL) == value) {
            break;
        }
    }

    cursor = scientific;
    if (*cursor == '-') {
        negative = true;
        ++cursor;
    }
    digits[count++] = *cursor++;
    if (*cursor == '.') {
        ++cursor;
        while (*cursor != '\0' && *cursor != 'e' && *cursor != 'E') {
            digits[count++] = *cursor++;
        }
    }
    if (*cursor == 'e' || *cursor == 'E') {
        exponent = atoi(cursor + 1);
    }
    while (count > 1u && digits[count - 1u] == '0') {
        --count;
    }
    digits[count] = '\0';

    if (exponent >= -4 && exponent < 16) {
        if (negative) {
            *write++ = '-';
        }
        if (exponent >= 0) {
            int total = exponent + 1;
            int index;
            for (index = 0; index < total; ++index) {
                *write++ = ((size_t)index < count) ? digits[index] : '0';
            }
            *write++ = '.';
            if ((size_t)total < count) {
                size_t rest;
                for (rest = (size_t)total; rest < count; ++rest) {
                    *write++ = digits[rest];
                }
            } else {
                *write++ = '0';
            }
        } else {
            int index;
            *write++ = '0';
            *write++ = '.';
            for (index = 0; index < -exponent - 1; ++index) {
                *write++ = '0';
            }
            for (index = 0; (size_t)index < count; ++index) {
                *write++ = digits[index];
            }
        }
    } else {
        char exponent_buffer[12];
        int exponent_length;
        int index;
        if (negative) {
            *write++ = '-';
        }
        *write++ = digits[0];
        if (count > 1u) {
            *write++ = '.';
            for (index = 1; (size_t)index < count; ++index) {
                *write++ = digits[index];
            }
        }
        *write++ = 'e';
        *write++ = exponent < 0 ? '-' : '+';
        exponent_length = snprintf(exponent_buffer, sizeof exponent_buffer, "%d",
                                   exponent < 0 ? -exponent : exponent);
        if (exponent_length < 2) {
            *write++ = '0';
        }
        for (index = 0; index < exponent_length; ++index) {
            *write++ = exponent_buffer[index];
        }
    }

    written = (size_t)(write - out);
    if (written >= capacity) {
        written = capacity - 1u;
    }
    out[written] = '\0';
}

/*: `str(value)` for a float, allocated in the arena and rounded like Python. */
static inline verity_str verity_str_from_double(double value) {
    char *buffer = (char *)verity_alloc(64u);
    verity_format_double(value, buffer, 64u);
    return buffer;
}

/*: `int(text)`: leading whitespace allowed, trailing junk rejected. */
static inline verity_int verity_str_to_int(verity_str text) {
    char *end = NULL;
    long long parsed;
    if (text == NULL) {
        verity_trap("int() argument must be a string", NULL, 0);
    }
    parsed = strtoll(text, &end, 10);
    if (end == text) {
        verity_trap("invalid literal for int()", NULL, 0);
    }
    while (end != NULL && (*end == ' ' || *end == '\t' || *end == '\n')) {
        ++end;
    }
    if (end != NULL && *end != '\0') {
        verity_trap("invalid literal for int()", NULL, 0);
    }
    return (verity_int)parsed;
}

/*: `float(text)`. */
static inline double verity_str_to_double(verity_str text) {
    char *end = NULL;
    double parsed;
    if (text == NULL) {
        verity_trap("float() argument must be a string", NULL, 0);
    }
    parsed = strtod(text, &end);
    if (end == text) {
        verity_trap("could not convert string to float", NULL, 0);
    }
    return parsed;
}

/* ------------------------------------------------------------------------- */
/* Arithmetic                                                                 */
/* ------------------------------------------------------------------------- */

/*: Python's floor division for integers (trap on a zero divisor). */
static inline verity_int verity_idiv_floor(verity_int left, verity_int right) {
    verity_int quotient;
    verity_int remainder;
    if (right == 0) {
        verity_trap("integer division or modulo by zero", NULL, 0);
    }
    quotient = left / right;
    remainder = left % right;
    if (remainder != 0 && ((remainder < 0) != (right < 0))) {
        quotient -= 1;
    }
    return quotient;
}

/*: Python's `%` for integers: the result carries the sign of the divisor. */
static inline verity_int verity_imod(verity_int left, verity_int right) {
    verity_int remainder;
    if (right == 0) {
        verity_trap("integer division or modulo by zero", NULL, 0);
    }
    remainder = left % right;
    if (remainder != 0 && ((remainder < 0) != (right < 0))) {
        remainder += right;
    }
    return remainder;
}

/*: Integer exponentiation; a negative exponent traps (it is not an int). */
static inline verity_int verity_ipow(verity_int base, verity_int exponent) {
    verity_int result = 1;
    if (exponent < 0) {
        verity_trap("negative integer exponent yields a float", NULL, 0);
    }
    while (exponent > 0) {
        if ((exponent & 1) != 0) {
            result *= base;
        }
        base *= base;
        exponent >>= 1;
    }
    return result;
}

/*: True division; traps on a zero divisor like Python. */
static inline double verity_fdiv(double left, double right) {
    if (right == 0.0) {
        verity_trap("float division by zero", NULL, 0);
    }
    return left / right;
}

/*: Python's float `%`: the result carries the sign of the divisor. */
static inline double verity_fmod(double left, double right) {
    double remainder;
    if (right == 0.0) {
        verity_trap("float modulo by zero", NULL, 0);
    }
    remainder = fmod(left, right);
    if (remainder != 0.0 && ((remainder < 0.0) != (right < 0.0))) {
        remainder += right;
    }
    return remainder;
}

/*: Floor a float and narrow it to an integer. */
static inline verity_int verity_ffloor(double value) {
    return (verity_int)floor(value);
}

/*: Python's float floor division: `floor(left / right)` (traps on zero). */
static inline double verity_fdiv_floor(double left, double right) {
    if (right == 0.0) {
        verity_trap("float floor division by zero", NULL, 0);
    }
    return floor(left / right);
}

/*: `abs(value)` for integers. */
static inline verity_int verity_iabs(verity_int value) {
    return value < 0 ? -value : value;
}

/*: `abs(value)` for floats (keeps `-0.0` positive, unlike `fabs`). */
static inline double verity_fabs(verity_float value) {
    return value < 0.0 ? -value : value;
}

/*: `min(left, right)` for integers. */
static inline verity_int verity_imin(verity_int left, verity_int right) {
    return left < right ? left : right;
}

/*: `max(left, right)` for integers. */
static inline verity_int verity_imax(verity_int left, verity_int right) {
    return left > right ? left : right;
}

/*: `min(left, right)` for floats. */
static inline double verity_fmin(verity_float left, verity_float right) {
    return left < right ? left : right;
}

/*: `max(left, right)` for floats. */
static inline double verity_fmax(verity_float left, verity_float right) {
    return left > right ? left : right;
}

/* ------------------------------------------------------------------------- */
/* Text helpers                                                               */
/* ------------------------------------------------------------------------- */

/*
 * The helpers below are the `str` methods the self-hosted frontend needs, all
 * byte-oriented like the rest of the runtime and all returning fresh arena
 * strings.  "ASCII" is deliberate: case mapping and the `is_*` predicates stop
 * at U+007F, which is what a lexer for a source language wants.
 */

/*: ASCII whitespace, as `str.strip` and `str.split` understand it. */
static inline verity_bool verity__is_space(char character) {
    return (verity_bool)(character == ' ' || character == '\t' ||
                      character == '\r' || character == '\n' ||
                      character == '\v' || character == '\f');
}

/*: ASCII digit. */
static inline verity_bool verity__is_digit(char character) {
    return (verity_bool)(character >= '0' && character <= '9');
}

/*: ASCII letter. */
static inline verity_bool verity__is_alpha(char character) {
    return (verity_bool)((character >= 'a' && character <= 'z') ||
                      (character >= 'A' && character <= 'Z'));
}

/*: Value of an ASCII digit in base 36, or -1 when it is not a digit. */
static inline int verity__digit_value(char character) {
    if (character >= '0' && character <= '9') {
        return (int)(character - '0');
    }
    if (character >= 'a' && character <= 'z') {
        return (int)(character - 'a') + 10;
    }
    if (character >= 'A' && character <= 'Z') {
        return (int)(character - 'A') + 10;
    }
    return -1;
}

/*: `int(text, base)` for a radix between 2 and 36, as Python spells it.
    Digits are ASCII, the sign is optional, and an underscore may sit between
    two digits -- the spelling the self-hosted lexer writes. */
static inline verity_int verity_str_to_int_base(verity_str text, verity_int base) {
    const char *cursor = text;
    verity_int value = 0;
    verity_int digits = 0;
    verity_int sign = 1;
    int digit;
    if (text == NULL) {
        verity_trap("int() argument must be a string", NULL, 0);
    }
    if (base < 2 || base > 36) {
        verity_trap("int() base must be >= 2 and <= 36, or 0", NULL, 0);
    }
    while (verity__is_space(*cursor)) {
        ++cursor;
    }
    if (*cursor == '+' || *cursor == '-') {
        if (*cursor == '-') {
            sign = (verity_int)-1;
        }
        ++cursor;
    }
    while (*cursor != '\0') {
        if (*cursor == '_') {
            /* An underscore only separates two digits of this base. */
            digit = verity__digit_value(cursor[1]);
            if (digits == 0 || digit < 0 || (verity_int)digit >= base) {
                verity_trap("invalid literal for int()", NULL, 0);
            }
            ++cursor;
            continue;
        }
        digit = verity__digit_value(*cursor);
        if (digit < 0 || (verity_int)digit >= base) {
            break;
        }
        value = value * base + (verity_int)digit;
        ++digits;
        ++cursor;
    }
    if (digits == 0) {
        verity_trap("invalid literal for int()", NULL, 0);
    }
    while (verity__is_space(*cursor)) {
        ++cursor;
    }
    if (*cursor != '\0') {
        verity_trap("invalid literal for int()", NULL, 0);
    }
    return (verity_int)(sign * value);
}

/*: Index of the last occurrence of `needle` in `haystack`; -1 when absent. */
static inline verity_int verity_str_rfind(verity_str haystack, verity_str needle) {
    size_t haystack_length = verity_str_len(haystack);
    size_t needle_length = verity_str_len(needle);
    size_t start;
    if (needle_length == 0u) {
        return (verity_int)haystack_length;
    }
    if (needle_length > haystack_length) {
        return (verity_int)-1;
    }
    start = haystack_length - needle_length;
    for (;;) {
        if (memcmp(haystack + start, needle, needle_length) == 0) {
            return (verity_int)start;
        }
        if (start == 0u) {
            return (verity_int)-1;
        }
        --start;
    }
}

/*: Number of non-overlapping occurrences of `needle` in `haystack`. */
static inline verity_int verity_str_count(verity_str haystack, verity_str needle) {
    size_t length = verity_str_len(haystack);
    size_t needle_length = verity_str_len(needle);
    size_t start = 0u;
    verity_int total = 0;
    if (needle_length == 0u) {
        return (verity_int)length + 1;
    }
    while (start + needle_length <= length) {
        if (memcmp(haystack + start, needle, needle_length) == 0) {
            ++total;
            start += needle_length;
        } else {
            ++start;
        }
    }
    return total;
}

/*: `text.replace(old, new_text)`, allocated in the arena. */
static inline verity_str verity_str_replace(verity_str text, verity_str old,
                                      verity_str new_text) {
    size_t length = verity_str_len(text);
    size_t old_length = verity_str_len(old);
    size_t new_length = verity_str_len(new_text);
    size_t matches = 0u;
    size_t index = 0u;
    size_t written = 0u;
    size_t total;
    char *buffer;
    if (old_length == 0u) {
        /* Python puts `new_text` around every character, ends included. */
        total = length + (length + 1u) * new_length;
        buffer = (char *)verity_alloc(total + 1u);
        for (index = 0u; index <= length; ++index) {
            if (new_length > 0u) {
                memcpy(buffer + written, new_text, new_length);
                written += new_length;
            }
            if (index < length) {
                buffer[written++] = text[index];
            }
        }
        buffer[written] = '\0';
        return buffer;
    }
    if (old_length > length) {
        return text;
    }
    while (index + old_length <= length) {
        if (memcmp(text + index, old, old_length) == 0) {
            ++matches;
            index += old_length;
        } else {
            ++index;
        }
    }
    if (matches == 0u) {
        return text;
    }
    total = length + matches * new_length - matches * old_length;
    buffer = (char *)verity_alloc(total + 1u);
    index = 0u;
    while (index < length) {
        if (index + old_length <= length &&
            memcmp(text + index, old, old_length) == 0) {
            if (new_length > 0u) {
                memcpy(buffer + written, new_text, new_length);
                written += new_length;
            }
            index += old_length;
        } else {
            buffer[written++] = text[index++];
        }
    }
    buffer[written] = '\0';
    return buffer;
}

/*: Shared body of `text_upper()` and `text_lower()` (ASCII only). */
static inline verity_str verity__str_case(verity_str text, verity_bool upper) {
    size_t length = verity_str_len(text);
    char *copy = (char *)verity_alloc(length + 1u);
    size_t index;
    for (index = 0u; index < length; ++index) {
        char character = text[index];
        if (upper && character >= 'a' && character <= 'z') {
            character = (char)(character - 'a' + 'A');
        } else if (!upper && character >= 'A' && character <= 'Z') {
            character = (char)(character - 'A' + 'a');
        }
        copy[index] = character;
    }
    copy[length] = '\0';
    return copy;
}

/*: `text.upper()` for ASCII, allocated in the arena. */
static inline verity_str verity_str_upper(verity_str text) {
    return verity__str_case(text, true);
}

/*: `text.lower()` for ASCII, allocated in the arena. */
static inline verity_str verity_str_lower(verity_str text) {
    return verity__str_case(text, false);
}

/*: `text.lstrip()`: leading ASCII whitespace removed. */
static inline verity_str verity_str_lstrip(verity_str text) {
    size_t length = verity_str_len(text);
    size_t start = 0u;
    while (start < length && verity__is_space(text[start])) {
        ++start;
    }
    return verity_str_slice(text, (verity_int)start, (verity_int)length);
}

/*: `text.rstrip()`: trailing ASCII whitespace removed. */
static inline verity_str verity_str_rstrip(verity_str text) {
    size_t length = verity_str_len(text);
    while (length > 0u && verity__is_space(text[length - 1u])) {
        --length;
    }
    return verity_str_slice(text, 0, (verity_int)length);
}

/*: `text.startswith(prefix)`. */
static inline verity_bool verity_str_starts_with(verity_str text, verity_str prefix) {
    size_t text_length = verity_str_len(text);
    size_t prefix_length = verity_str_len(prefix);
    if (prefix_length == 0u) {
        return true;
    }
    if (prefix_length > text_length) {
        return false;
    }
    return (verity_bool)(memcmp(text, prefix, prefix_length) == 0);
}

/*: `text.endswith(suffix)`. */
static inline verity_bool verity_str_ends_with(verity_str text, verity_str suffix) {
    size_t text_length = verity_str_len(text);
    size_t suffix_length = verity_str_len(suffix);
    if (suffix_length == 0u) {
        return true;
    }
    if (suffix_length > text_length) {
        return false;
    }
    return (verity_bool)(memcmp(text + (text_length - suffix_length), suffix,
                             suffix_length) == 0);
}

/*: Whether `text` is non-empty and every byte is ASCII whitespace. */
static inline verity_bool verity_str_is_space(verity_str text) {
    size_t length = verity_str_len(text);
    size_t index;
    if (length == 0u) {
        return false;
    }
    for (index = 0u; index < length; ++index) {
        if (!verity__is_space(text[index])) {
            return false;
        }
    }
    return true;
}

/*: Whether `text` is non-empty and every byte is an ASCII digit. */
static inline verity_bool verity_str_is_digit(verity_str text) {
    size_t length = verity_str_len(text);
    size_t index;
    if (length == 0u) {
        return false;
    }
    for (index = 0u; index < length; ++index) {
        if (!verity__is_digit(text[index])) {
            return false;
        }
    }
    return true;
}

/*: Whether `text` is non-empty and every byte is an ASCII letter. */
static inline verity_bool verity_str_is_alpha(verity_str text) {
    size_t length = verity_str_len(text);
    size_t index;
    if (length == 0u) {
        return false;
    }
    for (index = 0u; index < length; ++index) {
        if (!verity__is_alpha(text[index])) {
            return false;
        }
    }
    return true;
}

/*: Whether `text` is non-empty and every byte is a letter or a digit. */
static inline verity_bool verity_str_is_alnum(verity_str text) {
    size_t length = verity_str_len(text);
    size_t index;
    if (length == 0u) {
        return false;
    }
    for (index = 0u; index < length; ++index) {
        char character = text[index];
        if (!verity__is_alpha(character) && !verity__is_digit(character)) {
            return false;
        }
    }
    return true;
}

/* ------------------------------------------------------------------------- */
/* Handles                                                                    */
/* ------------------------------------------------------------------------- */

/*
 * Buffers, sequences, tables and open files are named by `int` handles into
 * process-wide tables.  A handle is an ordinary value -- it can be a local, a
 * field or the payload of a tagged union -- and it is never freed, which keeps
 * the runtime free of ownership rules.  Every accessor re-checks the handle and
 * traps when it names nothing, so a stale handle is a reported invariant
 * violation rather than a wild write.
 */

/*: Python-style index into `length` items: negatives count from the end. */
static inline size_t verity__index_at(size_t length, verity_int index,
                                   const char *message) {
    verity_int offset = index;
    if (offset < 0) {
        offset += (verity_int)length;
    }
    if (offset < 0 || (size_t)offset >= length) {
        verity_trap(message, NULL, 0);
    }
    return (size_t)offset;
}

/* ------------------------------------------------------------------------- */
/* Growable text buffers                                                      */
/* ------------------------------------------------------------------------- */

/*
 * A buffer is how native code assembles text: append pieces, read the result
 * out once.  The frontend builds every emitted C line and every diagnostic
 * message this way, so an append must be cheap (amortised O(1)) and the bytes
 * must not be copied again until `buffer_text()` asks for them.
 */

typedef struct verity__buffer {
    char *bytes;
    size_t length;
    size_t capacity;
} verity__buffer;

static verity__buffer *verity__buffers = NULL;
static size_t verity__buffer_count = 0u;
static size_t verity__buffer_capacity = 0u;

/*: The buffer named by `handle`, or a trap when it is not live. */
static inline verity__buffer *verity__buffer_at(verity_int handle) {
    if (handle < 0 || (size_t)handle >= verity__buffer_count) {
        verity_trap("buffer handle is not live", NULL, 0);
    }
    return &verity__buffers[(size_t)handle];
}

/*: Make room for `extra` more bytes plus the terminator. */
static inline void verity__buffer_reserve(verity__buffer *buffer, size_t extra) {
    size_t wanted = buffer->length + extra + 1u;
    size_t capacity = buffer->capacity;
    char *grown;
    if (wanted <= capacity) {
        return;
    }
    if (capacity == 0u) {
        capacity = 32u;
    }
    while (capacity < wanted) {
        if (capacity > ((size_t)-1) / 2u) {
            verity_trap("text buffer is too large", NULL, 0);
        }
        capacity *= 2u;
    }
    grown = (char *)realloc(buffer->bytes, capacity);
    if (grown == NULL) {
        verity_trap("out of memory for a text buffer", NULL, 0);
    }
    buffer->bytes = grown;
    buffer->capacity = capacity;
}

/*: `buffer_new()`: a fresh, empty buffer. */
static inline verity_int verity_buf_new(void) {
    verity__buffer *grown;
    size_t capacity;
    if (verity__buffer_count == verity__buffer_capacity) {
        capacity = verity__buffer_capacity == 0u ? 8u : verity__buffer_capacity * 2u;
        grown = (verity__buffer *)realloc(verity__buffers,
                                       capacity * sizeof(verity__buffer));
        if (grown == NULL) {
            verity_trap("out of memory for text buffers", NULL, 0);
        }
        verity__buffers = grown;
        verity__buffer_capacity = capacity;
    }
    verity__buffers[verity__buffer_count].bytes = NULL;
    verity__buffers[verity__buffer_count].length = 0u;
    verity__buffers[verity__buffer_count].capacity = 0u;
    return (verity_int)verity__buffer_count++;
}

/*: `buffer_append(handle, text)`. */
static inline void verity_buf_append(verity_int handle, verity_str text) {
    verity__buffer *buffer = verity__buffer_at(handle);
    size_t length = verity_str_len(text);
    verity__buffer_reserve(buffer, length);
    if (length > 0u) {
        memcpy(buffer->bytes + buffer->length, text, length);
    }
    buffer->length += length;
    buffer->bytes[buffer->length] = '\0';
}

/*: `buffer_append_char(handle, code)`: append one byte (`0 <= code <= 255`). */
static inline void verity_buf_append_char(verity_int handle, verity_int code) {
    char one[2];
    if (code < 0 || code > 255) {
        verity_trap("buffer_append_char() needs a byte value", NULL, 0);
    }
    one[0] = (char)(unsigned char)code;
    one[1] = '\0';
    verity_buf_append(handle, one);
}

/*: `buffer_append_line(handle, text)`: `text` followed by a newline. */
static inline void verity_buf_append_line(verity_int handle, verity_str text) {
    verity_buf_append(handle, text);
    verity_buf_append(handle, "\n");
}

/*: `buffer_len(handle)`: the number of bytes held so far. */
static inline verity_int verity_buf_len(verity_int handle) {
    return (verity_int)verity__buffer_at(handle)->length;
}

/*: `buffer_clear(handle)`: drop everything held so far. */
static inline void verity_buf_clear(verity_int handle) {
    verity__buffer *buffer = verity__buffer_at(handle);
    buffer->length = 0u;
    if (buffer->bytes != NULL) {
        buffer->bytes[0] = '\0';
    }
}

/*: `buffer_text(handle)`: the contents as a fresh immutable `str`. */
static inline verity_str verity_buf_text(verity_int handle) {
    verity__buffer *buffer = verity__buffer_at(handle);
    return (verity_str)verity_alloc_copy(buffer->bytes, buffer->length + 1u);
}

/* ------------------------------------------------------------------------- */
/* Sequences of strings                                                       */
/* ------------------------------------------------------------------------- */

/*
 * A sequence is the appendable `list[str]` of the native runtime: tokens,
 * source lines, diagnostics, arguments and table snapshots.  `text_split()`
 * and `text_lines()` produce one, `sequence_join()` consumes one, and between
 * the two the frontend walks it by index.
 */

typedef struct verity__sequence {
    verity_str *items;
    size_t length;
    size_t capacity;
} verity__sequence;

static verity__sequence *verity__sequences = NULL;
static size_t verity__sequence_count = 0u;
static size_t verity__sequence_capacity = 0u;

/*: The sequence named by `handle`, or a trap when it is not live. */
static inline verity__sequence *verity__sequence_at(verity_int handle) {
    if (handle < 0 || (size_t)handle >= verity__sequence_count) {
        verity_trap("sequence handle is not live", NULL, 0);
    }
    return &verity__sequences[(size_t)handle];
}

/*: `sequence_new()`: a fresh, empty sequence. */
static inline verity_int verity_seq_new(void) {
    verity__sequence *grown;
    size_t capacity;
    if (verity__sequence_count == verity__sequence_capacity) {
        capacity =
            verity__sequence_capacity == 0u ? 8u : verity__sequence_capacity * 2u;
        grown = (verity__sequence *)realloc(verity__sequences,
                                         capacity * sizeof(verity__sequence));
        if (grown == NULL) {
            verity_trap("out of memory for sequences", NULL, 0);
        }
        verity__sequences = grown;
        verity__sequence_capacity = capacity;
    }
    verity__sequences[verity__sequence_count].items = NULL;
    verity__sequences[verity__sequence_count].length = 0u;
    verity__sequences[verity__sequence_count].capacity = 0u;
    return (verity_int)verity__sequence_count++;
}

/*: `sequence_push(handle, text)`: append one string. */
static inline void verity_seq_push(verity_int handle, verity_str text) {
    verity__sequence *sequence = verity__sequence_at(handle);
    if (sequence->length == sequence->capacity) {
        size_t capacity =
            sequence->capacity == 0u ? 8u : sequence->capacity * 2u;
        verity_str *items =
            (verity_str *)realloc(sequence->items, capacity * sizeof(verity_str));
        if (items == NULL) {
            verity_trap("out of memory for a sequence", NULL, 0);
        }
        sequence->items = items;
        sequence->capacity = capacity;
    }
    sequence->items[sequence->length++] = text != NULL ? text : "";
}

/*: `sequence_len(handle)`: the number of items. */
static inline verity_int verity_seq_len(verity_int handle) {
    return (verity_int)verity__sequence_at(handle)->length;
}

/*: `sequence_get(handle, index)`: one item (negatives count from the end). */
static inline verity_str verity_seq_get(verity_int handle, verity_int index) {
    verity__sequence *sequence = verity__sequence_at(handle);
    return sequence->items[verity__index_at(sequence->length, index,
                                         "sequence_get() index out of range")];
}

/*: `sequence_contains(handle, text)`: whether one item equals `text`. */
static inline verity_bool verity_seq_contains(verity_int handle, verity_str text) {
    verity__sequence *sequence = verity__sequence_at(handle);
    size_t index;
    for (index = 0u; index < sequence->length; ++index) {
        if (verity_str_eq(sequence->items[index], text)) {
            return true;
        }
    }
    return false;
}

/*: `sequence_set(handle, index, text)`: replace one item. */
static inline void verity_seq_set(verity_int handle, verity_int index, verity_str text) {
    verity__sequence *sequence = verity__sequence_at(handle);
    sequence->items[verity__index_at(sequence->length, index,
                                  "sequence_set() index out of range")] =
        text != NULL ? text : "";
}

/*: `sequence_clear(handle)`: drop every item but keep the storage. */
static inline void verity_seq_clear(verity_int handle) {
    verity__sequence_at(handle)->length = 0u;
}

/*: `sequence_pop(handle, index)`: remove and answer one item, `-1` the last. */
static inline verity_str verity_seq_pop(verity_int handle, verity_int index) {
    verity__sequence *sequence = verity__sequence_at(handle);
    size_t offset =
        verity__index_at(sequence->length, index, "list.pop() from an empty list");
    verity_str item = sequence->items[offset];
    memmove(sequence->items + offset, sequence->items + offset + 1u,
            (sequence->length - offset - 1u) * sizeof(verity_str));
    sequence->length -= 1u;
    return item;
}

/*: `sequence_join(handle, separator)`: the items joined with `separator`. */
static inline verity_str verity_seq_join(verity_int handle, verity_str separator) {
    verity__sequence *sequence = verity__sequence_at(handle);
    size_t separator_length = verity_str_len(separator);
    size_t total = 0u;
    size_t index;
    size_t written = 0u;
    char *buffer;
    for (index = 0u; index < sequence->length; ++index) {
        total += verity_str_len(sequence->items[index]);
        if (index + 1u < sequence->length) {
            total += separator_length;
        }
    }
    buffer = (char *)verity_alloc(total + 1u);
    for (index = 0u; index < sequence->length; ++index) {
        size_t length = verity_str_len(sequence->items[index]);
        if (length > 0u) {
            memcpy(buffer + written, sequence->items[index], length);
            written += length;
        }
        if (index + 1u < sequence->length && separator_length > 0u) {
            memcpy(buffer + written, separator, separator_length);
            written += separator_length;
        }
    }
    buffer[written] = '\0';
    return buffer;
}

/*: `text.split(separator)`: every field, empties included. */
static inline verity_int verity_str_split(verity_str text, verity_str separator) {
    size_t length = verity_str_len(text);
    size_t separator_length = verity_str_len(separator);
    size_t start = 0u;
    size_t index = 0u;
    verity_int handle;
    if (separator_length == 0u) {
        verity_trap("text_split() needs a non-empty separator", NULL, 0);
    }
    handle = verity_seq_new();
    while (index + separator_length <= length) {
        if (memcmp(text + index, separator, separator_length) == 0) {
            verity_seq_push(handle,
                         verity_str_slice(text, (verity_int)start, (verity_int)index));
            index += separator_length;
            start = index;
        } else {
            ++index;
        }
    }
    verity_seq_push(handle, verity_str_slice(text, (verity_int)start, (verity_int)length));
    return handle;
}

/*: `text.splitlines()` for `"\n"` and `"\r\n"`: a trailing break adds no line. */
static inline verity_int verity_str_lines(verity_str text) {
    size_t length = verity_str_len(text);
    size_t start = 0u;
    size_t index;
    size_t stop;
    verity_int handle = verity_seq_new();
    for (index = 0u; index < length; ++index) {
        if (text[index] == '\n') {
            stop = index;
            if (stop > start && text[stop - 1u] == '\r') {
                --stop;
            }
            verity_seq_push(handle,
                         verity_str_slice(text, (verity_int)start, (verity_int)stop));
            start = index + 1u;
        }
    }
    if (start < length) {
        stop = length;
        if (stop > start && text[stop - 1u] == '\r') {
            --stop;
        }
        verity_seq_push(handle,
                     verity_str_slice(text, (verity_int)start, (verity_int)stop));
    }
    return handle;
}

/* ------------------------------------------------------------------------- */
/* Tuples of strings                                                          */
/* ------------------------------------------------------------------------- */

/*
 * A `tuple[str, ...]`: a handle into the sequence table above, behind a struct
 * of its own.  The struct is the whole point -- `verity_strlist` is a plain
 * `verity_int`, so a list and a tuple would spell the same C type and one could
 * be handed to the other's accessor; wrapping the handle keeps them apart at
 * the type the generated code names, which is what the reference backend gets
 * from its own `verity_tuple_str` struct over the same storage.
 *
 * A tuple is read-only, so only the read side of the sequence helpers is
 * reachable here: there is no `verity_tuple_set`, and a lowering that wants one
 * cannot name it.  `verity_tuple_push` exists solely so that a display's items
 * reach the tuple before the value is bound -- `verity_tuple_of` below is its
 * one caller, and the lowering only ever names that.
 */

/*: A `tuple[str, ...]` handle. */
typedef struct verity_tuple {
    verity_int handle;
} verity_tuple;

/*: `tuple_new()`: a fresh, empty tuple. */
static inline verity_tuple verity_tuple_new(void) {
    verity_tuple tuple;
    tuple.handle = verity_seq_new();
    return tuple;
}

/*: `tuple_push(handle, text)`: append one item, which only a display does. */
static inline void verity_tuple_push(verity_tuple tuple, verity_str text) {
    verity_seq_push(tuple.handle, text);
}

/*: `tuple_of(count, ...)`: the display `("a", "b")`, its items in order. */
static inline verity_tuple verity_tuple_of(verity_int count, ...) {
    verity_tuple tuple = verity_tuple_new();
    va_list items;
    verity_int index;
    va_start(items, count);
    for (index = 0; index < count; ++index) {
        verity_tuple_push(tuple, va_arg(items, verity_str));
    }
    va_end(items);
    return tuple;
}

/*: `tuple_len(handle)`: the number of items. */
static inline verity_int verity_tuple_len(verity_tuple tuple) {
    return verity_seq_len(tuple.handle);
}

/*: `tuple_get(handle, index)`: one item (negatives count from the end). */
static inline verity_str verity_tuple_get(verity_tuple tuple, verity_int index) {
    return verity_seq_get(tuple.handle, index);
}

/*: `tuple_contains(handle, text)`: whether one item equals `text`. */
static inline verity_bool verity_tuple_contains(verity_tuple tuple,
                                                verity_str text) {
    return verity_seq_contains(tuple.handle, text);
}

/*: `tuple_index(handle, text)`: the first position of `text`, or a trap. */
static inline verity_int verity_tuple_index(verity_tuple tuple,
                                            verity_str text) {
    verity__sequence *sequence = verity__sequence_at(tuple.handle);
    size_t index;
    for (index = 0u; index < sequence->length; ++index) {
        if (verity_str_eq(sequence->items[index], text)) {
            return (verity_int)index;
        }
    }
    verity_trap("tuple.index() found no such item", text, 0);
    return -1;
}

/*: `tuple_count(handle, text)`: how many items equal `text`. */
static inline verity_int verity_tuple_count(verity_tuple tuple,
                                            verity_str text) {
    verity__sequence *sequence = verity__sequence_at(tuple.handle);
    size_t index;
    verity_int found = 0;
    for (index = 0u; index < sequence->length; ++index) {
        if (verity_str_eq(sequence->items[index], text)) {
            found += 1;
        }
    }
    return found;
}

/* ------------------------------------------------------------------------- */
/* String-keyed tables                                                        */
/* ------------------------------------------------------------------------- */

/*
 * A table is the native `dict[str, str]`: identifier tables, keyword sets, the
 * symbol table and the flags map of the driver.  Lookup is a linear scan over
 * keys compared by length and bytes -- the tables a compiler builds are small,
 * and a scan keeps insertion order, which is what `table_key_at()` promises.
 */

typedef struct verity__entry {
    verity_str key;
    verity_str value;
} verity__entry;

typedef struct verity__table {
    verity__entry *entries;
    size_t length;
    size_t capacity;
} verity__table;

static verity__table *verity__tables = NULL;
static size_t verity__table_count = 0u;
static size_t verity__table_capacity = 0u;

/*: The table named by `handle`, or a trap when it is not live. */
static inline verity__table *verity__table_at(verity_int handle) {
    if (handle < 0 || (size_t)handle >= verity__table_count) {
        verity_trap("table handle is not live", NULL, 0);
    }
    return &verity__tables[(size_t)handle];
}

/*: Index of `key` in `table`, or `(size_t)-1` when it is absent. */
static inline size_t verity__table_find(verity__table *table, verity_str key) {
    size_t key_length = verity_str_len(key);
    size_t index;
    for (index = 0u; index < table->length; ++index) {
        verity_str candidate = table->entries[index].key;
        if (verity_str_len(candidate) == key_length &&
            (key_length == 0u || memcmp(candidate, key, key_length) == 0)) {
            return index;
        }
    }
    return (size_t)-1;
}

/*: `table_new()`: a fresh, empty table. */
static inline verity_int verity_table_new(void) {
    verity__table *grown;
    size_t capacity;
    if (verity__table_count == verity__table_capacity) {
        capacity = verity__table_capacity == 0u ? 8u : verity__table_capacity * 2u;
        grown = (verity__table *)realloc(verity__tables,
                                      capacity * sizeof(verity__table));
        if (grown == NULL) {
            verity_trap("out of memory for tables", NULL, 0);
        }
        verity__tables = grown;
        verity__table_capacity = capacity;
    }
    verity__tables[verity__table_count].entries = NULL;
    verity__tables[verity__table_count].length = 0u;
    verity__tables[verity__table_count].capacity = 0u;
    return (verity_int)verity__table_count++;
}

/*: `table_set(handle, key, value)`: insert or overwrite one entry. */
static inline void verity_table_set(verity_int handle, verity_str key, verity_str value) {
    verity__table *table = verity__table_at(handle);
    size_t found = verity__table_find(table, key != NULL ? key : "");
    if (found != (size_t)-1) {
        table->entries[found].value = value != NULL ? value : "";
        return;
    }
    if (table->length == table->capacity) {
        size_t capacity = table->capacity == 0u ? 8u : table->capacity * 2u;
        verity__entry *entries = (verity__entry *)realloc(
            table->entries, capacity * sizeof(verity__entry));
        if (entries == NULL) {
            verity_trap("out of memory for a table", NULL, 0);
        }
        table->entries = entries;
        table->capacity = capacity;
    }
    table->entries[table->length].key = key != NULL ? key : "";
    table->entries[table->length].value = value != NULL ? value : "";
    ++table->length;
}

/*: `table_get(handle, key)`: the value, or `""` when the key is absent. */
static inline verity_str verity_table_get(verity_int handle, verity_str key) {
    verity__table *table = verity__table_at(handle);
    size_t found = verity__table_find(table, key != NULL ? key : "");
    return found != (size_t)-1 ? table->entries[found].value : "";
}

/*: `table_has(handle, key)`. */
static inline verity_bool verity_table_has(verity_int handle, verity_str key) {
    verity__table *table = verity__table_at(handle);
    return (verity_bool)(verity__table_find(table, key != NULL ? key : "") !=
                      (size_t)-1);
}

/*: `table_delete(handle, key)`: `True` when an entry was removed. */
static inline verity_bool verity_table_delete(verity_int handle, verity_str key) {
    verity__table *table = verity__table_at(handle);
    size_t found = verity__table_find(table, key != NULL ? key : "");
    if (found == (size_t)-1) {
        return false;
    }
    /* Shift down: later keys keep their relative order. */
    memmove(&table->entries[found], &table->entries[found + 1u],
            (table->length - found - 1u) * sizeof(verity__entry));
    --table->length;
    return true;
}

/*: `table_len(handle)`: the number of entries. */
static inline verity_int verity_table_len(verity_int handle) {
    return (verity_int)verity__table_at(handle)->length;
}

/*: `table_key_at(handle, index)`: the key at `index`, in insertion order. */
static inline verity_str verity_table_key_at(verity_int handle, verity_int index) {
    verity__table *table = verity__table_at(handle);
    return table->entries[verity__index_at(table->length, index,
                                        "table_key_at() index out of range")]
        .key;
}

/*: `table_value_at(handle, index)`: the value at `index`, same order. */
static inline verity_str verity_table_value_at(verity_int handle, verity_int index) {
    verity__table *table = verity__table_at(handle);
    return table->entries[verity__index_at(
                              table->length, index,
                              "table_value_at() index out of range")]
        .value;
}

/*: `table_clear(handle)`: drop every entry but keep the storage. */
static inline void verity_table_clear(verity_int handle) {
    verity__table_at(handle)->length = 0u;
}

/* ------------------------------------------------------------------------- */
/* Lists                                                                     */
/* ------------------------------------------------------------------------- */

/*
 * A list is the growable array behind `list[T]`.  The frontend monomorphises
 * the item type the way it monomorphises `Option[T]`: every `list[T]` in a
 * unit gets its own `static inline` accessors over the storage declared here,
 * and each entry remembers the item size it was created with, so a handle used
 * as the wrong instantiation is a reported invariant violation instead of a
 * reinterpreted buffer.
 *
 * Handles are 1-based and 0 is never live, so a module-level `xs: list[int]`
 * that was declared but never assigned traps on first use rather than aliasing
 * the first list the program happened to create.  The table holds pointers, so
 * growing it never moves a list that a caller is holding.
 */

typedef struct verity__list {
    char *items;
    size_t length;
    size_t capacity;
    size_t item_size;
} verity__list;

/*: Three-way item order, like `strcmp`: negative, zero or positive. */
typedef int (*verity__order)(const void *left, const void *right);

static verity__list **verity__lists = NULL;
static size_t verity__list_count = 0u;
static size_t verity__list_capacity = 0u;

/*: The list named by `handle`, or a trap when it is not live. */
static inline verity__list *verity__list_at(verity_int handle) {
    if (handle <= 0 || (size_t)handle > verity__list_count) {
        verity_trap("list handle is not live", NULL, 0);
    }
    return verity__lists[(size_t)handle - 1];
}

/*: `list_new(item_size)`: a fresh, empty list of `item_size`-byte items. */
static inline verity_int verity__list_new(size_t item_size) {
    verity__list *list;
    verity__list **grown;
    size_t capacity;
    if (verity__list_count == verity__list_capacity) {
        capacity = verity__list_capacity == 0u ? 8u : verity__list_capacity * 2u;
        grown = (verity__list **)realloc(verity__lists,
                                      capacity * sizeof(verity__list *));
        if (grown == NULL) {
            verity_trap("out of memory for lists", NULL, 0);
        }
        verity__lists = grown;
        verity__list_capacity = capacity;
    }
    list = (verity__list *)malloc(sizeof(verity__list));
    if (list == NULL) {
        verity_trap("out of memory for a list", NULL, 0);
    }
    list->items = NULL;
    list->length = 0u;
    list->capacity = 0u;
    list->item_size = item_size == 0u ? 1u : item_size;
    verity__lists[verity__list_count++] = list;
    return (verity_int)verity__list_count;
}

/*: Make room for `extra` more items. */
static inline void verity__list_reserve(verity__list *list, size_t extra) {
    size_t wanted = list->length + extra;
    size_t capacity = list->capacity;
    char *grown;
    if (wanted <= capacity) {
        return;
    }
    if (capacity == 0u) {
        capacity = 8u;
    }
    while (capacity < wanted) {
        if (capacity > ((size_t)-1) / 2u) {
            verity_trap("list is too large", NULL, 0);
        }
        capacity *= 2u;
    }
    grown = (char *)realloc(list->items, capacity * list->item_size);
    if (grown == NULL) {
        verity_trap("out of memory for a list", NULL, 0);
    }
    list->items = grown;
    list->capacity = capacity;
}

/*: Append an uninitialised item and return it; the caller stores the value. */
static inline void *verity__list_push(verity__list *list) {
    void *slot;
    verity__list_reserve(list, 1u);
    slot = list->items + list->length * list->item_size;
    list->length += 1u;
    return slot;
}

/*: The item at `offset`, which the caller has already bounds checked. */
static inline void *verity__list_item(verity__list *list, size_t offset) {
    return list->items + offset * list->item_size;
}

/*: The item at `index` (negatives count from the end), or a trap. */
static inline void *verity__list_slot(verity__list *list, verity_int index,
                                   const char *message) {
    return list->items +
           verity__index_at(list->length, index, message) * list->item_size;
}

/*: `list.insert(index, item)`: insert before `index`, clamping like Python. */
static inline void verity__list_insert(verity__list *list, verity_int index,
                                    const void *item) {
    verity_int length = (verity_int)list->length;
    verity_int offset = index;
    char *target;
    if (offset < 0) {
        offset += length;
        if (offset < 0) {
            offset = 0;
        }
    }
    if (offset > length) {
        offset = length;
    }
    verity__list_reserve(list, 1u);
    target = list->items + (size_t)offset * list->item_size;
    if ((size_t)offset < list->length) {
        memmove(target + list->item_size, target,
                (list->length - (size_t)offset) * list->item_size);
    }
    memcpy(target, item, list->item_size);
    list->length += 1u;
}

/*: Remove the item at `offset`, shifting the tail down. */
static inline void verity__list_remove(verity__list *list, size_t offset) {
    char *source = list->items + offset * list->item_size;
    if (offset + 1u < list->length) {
        memmove(source, source + list->item_size,
                (list->length - offset - 1u) * list->item_size);
    }
    list->length -= 1u;
}

/*: `list.pop(index)`: remove one item and copy it into `item`. */
static inline void verity__list_pop(verity__list *list, verity_int index, void *item,
                                 const char *message) {
    size_t offset = verity__index_at(list->length, index, message);
    memcpy(item, list->items + offset * list->item_size, list->item_size);
    verity__list_remove(list, offset);
}

/*: `list.reverse()`: in place. */
static inline void verity__list_reverse(verity__list *list) {
    size_t index = 0u;
    size_t mirror = list->length == 0u ? 0u : list->length - 1u;
    size_t offset;
    while (index < mirror) {
        for (offset = 0u; offset < list->item_size; ++offset) {
            char *low = list->items + index * list->item_size + offset;
            char *high = list->items + mirror * list->item_size + offset;
            char temporary = *low;
            *low = *high;
            *high = temporary;
        }
        index += 1u;
        mirror -= 1u;
    }
}

/*: `list.sort()`: a stable bottom-up merge sort ordered by `before`. */
static inline void verity__list_sort(verity__list *list, verity__order before) {
    size_t size = list->item_size;
    size_t length = list->length;
    char *items = list->items;
    char *scratch;
    size_t width;
    if (length < 2u) {
        return;
    }
    scratch = (char *)malloc(length * size);
    if (scratch == NULL) {
        verity_trap("out of memory for a list", NULL, 0);
    }
    for (width = 1u; width < length; width *= 2u) {
        size_t start;
        for (start = 0u; start < length; start += 2u * width) {
            size_t middle = start + width < length ? start + width : length;
            size_t stop =
                start + 2u * width < length ? start + 2u * width : length;
            size_t left = start;
            size_t right = middle;
            size_t out = start;
            /* Take from the right run only when it is strictly smaller, which
             * is what makes the sort stable. */
            while (left < middle && right < stop) {
                if (before(verity__list_item(list, right),
                           verity__list_item(list, left)) < 0) {
                    memcpy(scratch + out * size, items + right * size, size);
                    right += 1u;
                } else {
                    memcpy(scratch + out * size, items + left * size, size);
                    left += 1u;
                }
                out += 1u;
            }
            while (left < middle) {
                memcpy(scratch + out * size, items + left * size, size);
                left += 1u;
                out += 1u;
            }
            while (right < stop) {
                memcpy(scratch + out * size, items + right * size, size);
                right += 1u;
                out += 1u;
            }
        }
        memcpy(items, scratch, length * size);
    }
    free(scratch);
}

/*: `list.clear()`: drop every item but keep the storage. */
static inline void verity__list_clear(verity__list *list) {
    list->length = 0u;
}

/*: `list.copy()`: a fresh list holding the same items. */
static inline verity_int verity__list_copy(verity__list *list) {
    verity_int handle = verity__list_new(list->item_size);
    verity__list *copy;
    if (list->length == 0u) {
        return handle;
    }
    copy = verity__list_at(handle);
    verity__list_reserve(copy, list->length);
    memcpy(copy->items, list->items, list->length * list->item_size);
    copy->length = list->length;
    return handle;
}

/*: `list.extend(other)`: append every item of `other`. */
static inline void verity__list_extend(verity__list *list, verity__list *other) {
    size_t other_length = other->length;
    if (other_length == 0u) {
        return;
    }
    if (other->item_size != list->item_size) {
        verity_trap("list.extend() needs two lists of the same type", NULL, 0);
    }
    verity__list_reserve(list, other_length);
    /* `memmove` so that `xs.extend(xs)` is well defined. */
    memmove(list->items + list->length * list->item_size, other->items,
            other_length * list->item_size);
    list->length += other_length;
}

/*: `list[start:stop]`: a fresh list of the items in that range. */
static inline verity_int verity__list_slice(verity__list *list, verity_int start,
                                      verity_int stop) {
    verity_int length = (verity_int)list->length;
    verity_int first = start;
    verity_int last = stop;
    verity_int handle;
    verity__list *slice;
    size_t count;
    if (first < 0) {
        first += length;
        if (first < 0) {
            first = 0;
        }
    }
    if (first > length) {
        first = length;
    }
    if (last < 0) {
        last += length;
        if (last < 0) {
            last = 0;
        }
    }
    if (last > length) {
        last = length;
    }
    handle = verity__list_new(list->item_size);
    count = last > first ? (size_t)(last - first) : 0u;
    if (count == 0u) {
        return handle;
    }
    slice = verity__list_at(handle);
    verity__list_reserve(slice, count);
    memcpy(slice->items, list->items + (size_t)first * list->item_size,
           count * list->item_size);
    slice->length = count;
    return handle;
}

/*: `repr(text)`: the Python spelling of a string, quotes and escapes included. */
static inline verity_str verity_str_repr(verity_str text) {
    size_t length = verity_str_len(text);
    verity_int buffer = verity_buf_new();
    verity_bool has_single = false;
    verity_bool has_double = false;
    char quote;
    size_t index;
    for (index = 0u; index < length; ++index) {
        if (text[index] == '\'') {
            has_single = true;
        } else if (text[index] == '"') {
            has_double = true;
        }
    }
    /* Python quotes with the mark the text does not contain, single by default. */
    quote = has_single && !has_double ? '"' : '\'';
    verity_buf_append_char(buffer, quote);
    for (index = 0u; index < length; ++index) {
        char character = text[index];
        if (character == quote || character == '\\') {
            verity_buf_append_char(buffer, '\\');
            verity_buf_append_char(buffer, character);
        } else if (character == '\n') {
            verity_buf_append(buffer, "\\n");
        } else if (character == '\r') {
            verity_buf_append(buffer, "\\r");
        } else if (character == '\t') {
            verity_buf_append(buffer, "\\t");
        } else if ((unsigned char)character < 0x20u || character == 0x7f) {
            static const char digits[] = "0123456789abcdef";
            unsigned char byte = (unsigned char)character;
            char escape[5];
            escape[0] = '\\';
            escape[1] = 'x';
            escape[2] = digits[byte >> 4];
            escape[3] = digits[byte & 0x0fu];
            escape[4] = '\0';
            verity_buf_append(buffer, escape);
        } else {
            verity_buf_append_char(buffer, (verity_int)(unsigned char)character);
        }
    }
    verity_buf_append_char(buffer, quote);
    return verity_buf_text(buffer);
}

/* ------------------------------------------------------------------------- */
/* Dictionaries                                                              */
/* ------------------------------------------------------------------------- */

/*
 * A dictionary is the storage behind `dict[str, V]`, monomorphised the way
 * `list[T]` is: every `dict[str, V]` in a unit gets its own `static inline`
 * accessors over the storage declared here, and every dictionary remembers the
 * value size it was created with, so a handle used as the wrong instantiation
 * is a reported invariant violation instead of a reinterpreted buffer.
 *
 * Keys are immutable `verity_str` and lookup is a scan over them compared by
 * length and bytes: the dicts a module builds are small, and a scan keeps
 * insertion order, which is the order Python prints entries in, iterates them
 * and pops them.  Handles are 1-based and 0 is never live, so a module-level
 * `counts: dict[str, int]` that was declared but never assigned traps on first
 * use rather than aliasing the first dict the program happened to create.
 */

typedef struct verity__dict {
    verity_str *keys;
    char *values;
    size_t length;
    size_t capacity;
    size_t value_size;
} verity__dict;

static verity__dict **verity__dicts = NULL;
static size_t verity__dict_count = 0u;
static size_t verity__dict_capacity = 0u;

/*: The dict named by `handle`, or a trap when it is not live. */
static inline verity__dict *verity__dict_at(verity_int handle) {
    if (handle <= 0 || (size_t)handle > verity__dict_count) {
        verity_trap("dict handle is not live", NULL, 0);
    }
    return verity__dicts[(size_t)handle - 1];
}

/*: Index of `key` in `dict`, or `(size_t)-1` when it is absent. */
static inline size_t verity__dict_find(verity__dict *dict, verity_str key) {
    verity_str wanted = key != NULL ? key : "";
    size_t index;
    for (index = 0u; index < dict->length; ++index) {
        if (verity_str_eq(dict->keys[index], wanted)) {
            return index;
        }
    }
    return (size_t)-1;
}

/*: Guard one step of a dict scan: a size change traps, as Python's iterator does. */
static inline verity_bool verity__dict_step(verity_int current, verity_int expected) {
    if (current != expected) {
        verity_trap("dict changed size during iteration", NULL, 0);
    }
    return true;
}

/*: `dict_new(value_size)`: a fresh, empty dict of `value_size`-byte values. */
static inline verity_int verity__dict_new(size_t value_size) {
    verity__dict *dict;
    verity__dict **grown;
    size_t capacity;
    if (verity__dict_count == verity__dict_capacity) {
        capacity = verity__dict_capacity == 0u ? 8u : verity__dict_capacity * 2u;
        grown = (verity__dict **)realloc(verity__dicts,
                                      capacity * sizeof(verity__dict *));
        if (grown == NULL) {
            verity_trap("out of memory for dicts", NULL, 0);
        }
        verity__dicts = grown;
        verity__dict_capacity = capacity;
    }
    dict = (verity__dict *)malloc(sizeof(verity__dict));
    if (dict == NULL) {
        verity_trap("out of memory for a dict", NULL, 0);
    }
    dict->keys = NULL;
    dict->values = NULL;
    dict->length = 0u;
    dict->capacity = 0u;
    dict->value_size = value_size == 0u ? 1u : value_size;
    verity__dicts[verity__dict_count++] = dict;
    return (verity_int)verity__dict_count;
}

/*: Make room for `extra` more entries in both halves of the storage. */
static inline void verity__dict_reserve(verity__dict *dict, size_t extra) {
    size_t wanted = dict->length + extra;
    size_t capacity = dict->capacity;
    verity_str *keys;
    char *values;
    if (wanted <= capacity) {
        return;
    }
    if (capacity == 0u) {
        capacity = 8u;
    }
    while (capacity < wanted) {
        if (capacity > ((size_t)-1) / 2u) {
            verity_trap("dict is too large", NULL, 0);
        }
        capacity *= 2u;
    }
    keys = (verity_str *)realloc(dict->keys, capacity * sizeof(verity_str));
    if (keys == NULL) {
        verity_trap("out of memory for a dict", NULL, 0);
    }
    dict->keys = keys;
    values = (char *)realloc(dict->values, capacity * dict->value_size);
    if (values == NULL) {
        verity_trap("out of memory for a dict", NULL, 0);
    }
    dict->values = values;
    dict->capacity = capacity;
}

/*: The key at `offset`, which the caller has already bounds checked. */
static inline verity_str verity__dict_key(verity__dict *dict, size_t offset) {
    return dict->keys[offset];
}

/*: The value at `offset`, which the caller has already bounds checked. */
static inline void *verity__dict_value(verity__dict *dict, size_t offset) {
    return dict->values + offset * dict->value_size;
}

/*: The value stored under `key`, or a trap naming `message`. */
static inline void *verity__dict_slot(verity__dict *dict, verity_str key,
                                   const char *message) {
    size_t found = verity__dict_find(dict, key);
    if (found == (size_t)-1) {
        verity_trap(message, NULL, 0);
    }
    return verity__dict_value(dict, found);
}

/*: `dict[key] = value`: append a new entry, or overwrite one where it is. */
static inline void verity__dict_set(verity__dict *dict, verity_str key,
                                 const void *value) {
    size_t found = verity__dict_find(dict, key);
    if (found != (size_t)-1) {
        memcpy(verity__dict_value(dict, found), value, dict->value_size);
        return;
    }
    verity__dict_reserve(dict, 1u);
    dict->keys[dict->length] = key != NULL ? key : "";
    memcpy(verity__dict_value(dict, dict->length), value, dict->value_size);
    dict->length += 1u;
}

/*: Remove the entry at `offset`, shifting the tail down in insertion order. */
static inline void verity__dict_remove(verity__dict *dict, size_t offset) {
    size_t rest = dict->length - offset - 1u;
    if (rest > 0u) {
        memmove(&dict->keys[offset], &dict->keys[offset + 1u],
                rest * sizeof(verity_str));
        memmove(verity__dict_value(dict, offset),
                verity__dict_value(dict, offset + 1u), rest * dict->value_size);
    }
    dict->length -= 1u;
}

/*: `dict.pop(key)`: copy the value into `value`, then remove the entry. */
static inline void verity__dict_pop(verity__dict *dict, verity_str key, void *value,
                                 const char *message) {
    size_t found = verity__dict_find(dict, key);
    if (found == (size_t)-1) {
        verity_trap(message, NULL, 0);
    }
    memcpy(value, verity__dict_value(dict, found), dict->value_size);
    verity__dict_remove(dict, found);
}

/*: `dict.clear()`: drop every entry but keep the storage. */
static inline void verity__dict_clear(verity__dict *dict) {
    dict->length = 0u;
}

/*: `dict.copy()`: a fresh dict holding the same entries in the same order. */
static inline verity_int verity__dict_copy(verity__dict *dict) {
    verity_int handle = verity__dict_new(dict->value_size);
    verity__dict *copy;
    if (dict->length == 0u) {
        return handle;
    }
    copy = verity__dict_at(handle);
    verity__dict_reserve(copy, dict->length);
    memcpy(copy->keys, dict->keys, dict->length * sizeof(verity_str));
    memcpy(copy->values, dict->values, dict->length * dict->value_size);
    copy->length = dict->length;
    return handle;
}

/*: `dict.update(other)`: every entry of `other`, keeping existing positions. */
static inline void verity__dict_merge(verity__dict *dict, verity__dict *other) {
    size_t offset;
    if (other == dict) {
        return;
    }
    if (other->value_size != dict->value_size) {
        verity_trap("dict.update() needs two dicts of the same type", NULL, 0);
    }
    for (offset = 0u; offset < other->length; ++offset) {
        verity__dict_set(dict, verity__dict_key(other, offset),
                      verity__dict_value(other, offset));
    }
}

/* ------------------------------------------------------------------------- */
/* Records                                                                    */
/* ------------------------------------------------------------------------- */

/*
 * A record is the storage behind one user class: a fixed-size block of field
 * bytes per instance, held in a table of pointers so that assigning a record
 * aliases it exactly as assigning an instance does on the VM.  The generated
 * unit lays a `struct` over the block and reads and writes its fields through
 * `static inline` accessors, so a field costs one indirection and no lookup.
 *
 * Handles are 1-based and never reused, which makes `handle == handle` the
 * identity `==` the VM gives two instances, and makes 0 a handle no live record
 * ever has: a `box: Box` that was declared but never assigned therefore traps on
 * first use instead of aliasing whatever was allocated first.  Every block also
 * remembers its size, so a handle used as the wrong record type is a reported
 * invariant violation rather than a reinterpreted structure.
 */

typedef struct verity__record {
    char *bytes;
    size_t size;
} verity__record;

static verity__record **verity__records = NULL;
static size_t verity__record_count = 0u;
static size_t verity__record_capacity = 0u;

/*: The record named by `handle`, or a trap when it is not live. */
static inline verity__record *verity__record_at(verity_int handle) {
    if (handle <= 0 || (size_t)handle > verity__record_count) {
        verity_trap("record handle is not live", NULL, 0);
    }
    return verity__records[(size_t)handle - 1];
}

/*: `record_new(size)`: a fresh, zeroed record of `size` bytes. */
static inline verity_int verity__record_new(size_t size) {
    size_t wanted = size == 0u ? 1u : size;
    verity__record *record;
    verity__record **grown;
    size_t capacity;
    if (verity__record_count == verity__record_capacity) {
        capacity = verity__record_capacity == 0u ? 8u : verity__record_capacity * 2u;
        grown = (verity__record **)realloc(verity__records,
                                        capacity * sizeof(verity__record *));
        if (grown == NULL) {
            verity_trap("out of memory for records", NULL, 0);
        }
        verity__records = grown;
        verity__record_capacity = capacity;
    }
    record = (verity__record *)malloc(sizeof(verity__record));
    if (record == NULL) {
        verity_trap("out of memory for a record", NULL, 0);
    }
    record->bytes = (char *)calloc(wanted, 1u);
    if (record->bytes == NULL) {
        verity_trap("out of memory for a record", NULL, 0);
    }
    record->size = wanted;
    verity__records[verity__record_count++] = record;
    return (verity_int)verity__record_count;
}

/*: The `size` bytes of `handle`, trapping when it is dead or of another type. */
static inline void *verity__record_bytes(verity_int handle, size_t size) {
    verity__record *record = verity__record_at(handle);
    if (record->size != (size == 0u ? 1u : size)) {
        verity_trap("record handle names a value of another type", NULL, 0);
    }
    return record->bytes;
}

/*
 * `record_prefix(size)`: the same block, read through a *base* class's struct.
 *
 * A subclass composes its base's fields first, so the base's field struct is a
 * byte-identical prefix of the subclass's own.  A base's accessors therefore
 * accept any record at least their size: exactly their size for an instance of
 * the base itself, and more for an instance of anything that inherits from it.
 * The check still catches a dead handle and a record too small to hold the
 * fields being read, which is what a handle of an unrelated class almost always
 * is; a class nothing inherits from keeps the exact check above.
 */
static inline void *verity__record_prefix(verity_int handle, size_t size) {
    verity__record *record = verity__record_at(handle);
    if (record->size < (size == 0u ? 1u : size)) {
        verity_trap("record handle names a value of another type", NULL, 0);
    }
    return record->bytes;
}

/* ------------------------------------------------------------------------- */
/* Printing                                                                   */
/* ------------------------------------------------------------------------- */

/*: Print `text` without a trailing newline. */
static inline void verity_print_str(verity_str text) {
    fputs(text != NULL ? text : "", stdout);
}

/*: Print an integer in decimal. */
static inline void verity_print_int(verity_int value) {
    printf("%lld", (long long)value);
}

/*: Print a float with Python's `repr` formatting. */
static inline void verity_print_double(double value) {
    char buffer[64];
    verity_format_double(value, buffer, sizeof buffer);
    fputs(buffer, stdout);
}

/*: Print `True` or `False`. */
static inline void verity_print_bool(verity_bool value) {
    fputs(value ? "True" : "False", stdout);
}

/*: Print `None`. */
static inline void verity_print_unit(verity_unit value) {
    (void)value;
    fputs("None", stdout);
}

/*: The separator `print()` inserts between two arguments. */
static inline void verity_print_space(void) {
    fputc(' ', stdout);
}

/*: The newline `print()` appends to every line. */
static inline void verity_print_newline(void) {
    fputc('\n', stdout);
}

/*: Flush stdout; called after every top-level statement and before a trap. */
static inline void verity_flush(void) {
    fflush(stdout);
}

/* ------------------------------------------------------------------------- */
/* Dynamic values (`Any`)                                                     */
/* ------------------------------------------------------------------------- */

/*
 * `Any` is the one annotation the native backend cannot resolve statically: a
 * variable of that type may hold a value of any kind, so its C type is a tagged
 * struct rather than a machine word.  The tag numbers are the backend's own kind
 * codes, which is what makes `isinstance()` a comparison of the tag, and a
 * `verity_any` is a fixed-size value like an `int`, so `list[Any]` and
 * `dict[str, Any]` reuse the item-size-typed storage above unchanged.
 *
 * A tag from `VRT_ANY_RECORD` up numbers a *class*: the driver's prescan numbers
 * every class of the module, so a record's tag is that number added to the base
 * and the `integer` beside it is the record's handle.  A handle and a class
 * number are the whole of what a class value is in native code (see `Records`
 * above), so the tag really does carry what the record needs -- and
 * `isinstance()` of one stays the same comparison, because a base class answers
 * for its subclasses in the driver, which knows the chain, rather than in the
 * runtime, which does not.
 *
 * The coercions trap instead of guessing: `x + 1` where `x` holds a string is a
 * TypeError in Python, and a trap is its native counterpart.  Only `str()` and
 * truthiness accept every tag, as they do in the VM -- and `str()` has no
 * spelling for a record, whose text belongs to the class the driver emitted.
 */

/*: Tag of an `Any` holding `None`. */
#define VRT_ANY_UNIT ((verity_tag)0)
/*: Tag of an `Any` holding a `bool`. */
#define VRT_ANY_BOOL ((verity_tag)1)
/*: Tag of an `Any` holding an `int`. */
#define VRT_ANY_INT ((verity_tag)2)
/*: Tag of an `Any` holding a `float`. */
#define VRT_ANY_FLOAT ((verity_tag)3)
/*: Tag of an `Any` holding a `str`. */
#define VRT_ANY_STR ((verity_tag)4)

/*
 * First tag of an `Any` holding a record: `VRT_ANY_RECORD + index` numbers the
 * class the driver's prescan numbered `index`.  The five scalars keep the low
 * tags, and the gap between them and this base leaves room to add another
 * scalar without renumbering a class; the rest of `verity_tag`'s range is the
 * classes', which is 240 of them.
 */
/*: Tag of an `Any` holding a record of the class numbered `0`. */
#define VRT_ANY_RECORD ((verity_tag)16)

typedef struct verity_any {
    verity_tag tag;
    verity_int integer;
    verity_float number;
    verity_str text;
} verity_any;

/*: An `Any` holding `None`. */
static inline verity_any verity_any_of_unit(void) {
    verity_any value;
    value.tag = VRT_ANY_UNIT;
    value.integer = (verity_int)0;
    value.number = 0.0;
    value.text = "";
    return value;
}

/*: An `Any` holding `flag`. */
static inline verity_any verity_any_of_bool(verity_bool flag) {
    verity_any value = verity_any_of_unit();
    value.tag = VRT_ANY_BOOL;
    value.integer = flag ? (verity_int)1 : (verity_int)0;
    return value;
}

/*: An `Any` holding `number`. */
static inline verity_any verity_any_of_int(verity_int number) {
    verity_any value = verity_any_of_unit();
    value.tag = VRT_ANY_INT;
    value.integer = number;
    return value;
}

/*: An `Any` holding `number`. */
static inline verity_any verity_any_of_float(verity_float number) {
    verity_any value = verity_any_of_unit();
    value.tag = VRT_ANY_FLOAT;
    value.number = number;
    return value;
}

/*: An `Any` holding `text`. */
static inline verity_any verity_any_of_str(verity_str text) {
    verity_any value = verity_any_of_unit();
    value.tag = VRT_ANY_STR;
    value.text = text != NULL ? text : "";
    return value;
}

/*: An `Any` holding the record `handle` of the class the driver numbered `klass`. */
static inline verity_any verity_any_of_record(verity_int handle, verity_int klass) {
    verity_any value = verity_any_of_unit();
    value.tag = (verity_tag)(VRT_ANY_RECORD + klass);
    value.integer = handle;
    return value;
}

/*: The kind `value` holds right now (`isinstance` compares this). */
static inline verity_tag verity_any_tag(verity_any value) {
    return value.tag;
}

/*: Whether `value` holds a value of kind `tag`. */
static inline verity_bool verity_any_is(verity_any value, verity_tag tag) {
    return (verity_bool)(value.tag == tag);
}

/*: Whether `value` is an `int`: a `bool` subclasses `int`, so both tags answer. */
static inline verity_bool verity_any_is_int(verity_any value) {
    return (verity_bool)(value.tag == VRT_ANY_INT || value.tag == VRT_ANY_BOOL);
}

/*: Whether `value` holds a record of the class the driver numbered `klass`. */
static inline verity_bool verity_any_is_record(verity_any value, verity_int klass) {
    return (verity_bool)(value.tag == (verity_tag)(VRT_ANY_RECORD + klass));
}

/*: Whether `value` holds a record of any class. */
static inline verity_bool verity_any_is_any_record(verity_any value) {
    return (verity_bool)(value.tag >= VRT_ANY_RECORD);
}

/*: The record `value` holds; traps when it holds anything but a record. */
static inline verity_int verity_any_as_record(verity_any value) {
    if (verity_any_is_any_record(value)) {
        return value.integer;
    }
    verity_trap("an Any value that is not a record was used as one", NULL, 0);
    return (verity_int)0;
}

/*: Python truthiness of `value`: every tag has a meaning. */
static inline verity_bool verity_any_truth(verity_any value) {
    if (verity_any_is_any_record(value)) {
        /* An instance is always true, but only a live one may be tested. */
        (void)verity__record_prefix(value.integer, 0u);
        return true;
    }
    switch (value.tag) {
        case VRT_ANY_BOOL:
        case VRT_ANY_INT:
            return (verity_bool)(value.integer != (verity_int)0);
        case VRT_ANY_FLOAT:
            return (verity_bool)(value.number != 0.0);
        case VRT_ANY_STR:
            return (verity_bool)(verity_str_len(value.text) > 0u);
        default:
            return false;
    }
}

/*: `value` as an `int`; traps when it holds anything else. */
static inline verity_int verity_any_as_int(verity_any value) {
    if (value.tag == VRT_ANY_INT || value.tag == VRT_ANY_BOOL) {
        return value.integer;
    }
    verity_trap("an Any value that is not an int was used as an int", NULL, 0);
    return (verity_int)0;
}

/*: `value` as a `float`; traps when it holds a string or `None`. */
static inline verity_float verity_any_as_float(verity_any value) {
    if (value.tag == VRT_ANY_FLOAT) {
        return value.number;
    }
    if (value.tag == VRT_ANY_INT || value.tag == VRT_ANY_BOOL) {
        return (verity_float)value.integer;
    }
    verity_trap("an Any value that is not a number was used as a float", NULL, 0);
    return 0.0;
}

/*: `value` as a `bool` (its truthiness); refuses nothing. */
static inline verity_bool verity_any_as_bool(verity_any value) {
    return verity_any_truth(value);
}

/*: `value` as a `str`; traps when it holds anything but a string. */
static inline verity_str verity_any_as_str(verity_any value) {
    if (value.tag == VRT_ANY_STR) {
        return value.text;
    }
    verity_trap("an Any value that is not a str was used as a str", NULL, 0);
    return "";
}


/*: `str(value)`: the spelling `print()` shows, valid for every scalar tag. */
static inline verity_str verity_any_text(verity_any value) {
    char local[64];
    verity_int buffer;
    if (value.tag == VRT_ANY_STR) {
        return value.text;
    }
    if (value.tag == VRT_ANY_UNIT) {
        return "None";
    }
    if (value.tag == VRT_ANY_BOOL) {
        return value.integer != (verity_int)0 ? "True" : "False";
    }
    if (verity_any_is_any_record(value)) {
        /* `<Point object>` is the class's own `_text`, which is emitted in the
         * unit; the runtime has the handle and the class number, but not the
         * name of the class, so it has to refuse rather than spell one. */
        verity_trap("an Any value holds a record, which has no text yet", NULL, 0);
        return "";
    }
    if (value.tag == VRT_ANY_FLOAT) {
        verity_format_double(value.number, local, sizeof local);
    } else if (value.tag == VRT_ANY_INT) {
        snprintf(local, sizeof local, "%lld", (long long)value.integer);
    } else {
        verity_trap("an Any value carries an unknown tag", NULL, 0);
        return "";
    }
    buffer = verity_buf_new();
    verity_buf_append(buffer, local);
    return verity_buf_text(buffer);
}

/*: Print `value` the way `print()` prints it. */
static inline void verity_print_any(verity_any value) {
    verity_print_str(verity_any_text(value));
}

/*: Python `==` between two `Any` values: `1 == 1.0 == True`, but not `"1"`. */
static inline verity_bool verity_any_equal(verity_any left, verity_any right) {
    if (left.tag == VRT_ANY_STR || right.tag == VRT_ANY_STR) {
        return (verity_bool)(left.tag == VRT_ANY_STR && right.tag == VRT_ANY_STR &&
                             verity_str_eq(left.text, right.text));
    }
    if (left.tag == VRT_ANY_UNIT || right.tag == VRT_ANY_UNIT) {
        return (verity_bool)(left.tag == VRT_ANY_UNIT && right.tag == VRT_ANY_UNIT);
    }
    if (verity_any_is_any_record(left) || verity_any_is_any_record(right)) {
        /* Two instances are equal when they are the same instance, which is
         * what the class's own `_equal` says: the same tag and the same handle.
         * A handle of one class never matches a handle of another, so the tag
         * has to agree first -- and `_equal` traps on a dead handle, so this
         * does too. */
        if (left.tag != right.tag) {
            return false;
        }
        (void)verity__record_prefix(left.integer, 0u);
        return (verity_bool)(left.integer == right.integer);
    }
    if (left.tag == VRT_ANY_FLOAT || right.tag == VRT_ANY_FLOAT) {
        return (verity_bool)(verity_any_as_float(left) == verity_any_as_float(right));
    }
    return (verity_bool)(left.integer == right.integer);
}

/* ------------------------------------------------------------------------- */
/* Lists of `Any`                                                             */
/* ------------------------------------------------------------------------- */

/*
 * `list[Any]`: the counterpart of `list[str]` for the one annotation the native
 * backend cannot resolve statically.  A `verity_any` is a fixed-size value, so
 * the item-size-typed storage above holds it unchanged and these accessors are
 * the whole of what the kind costs -- the handle is an `int` like every other
 * container's, and the runtime keeps no table of its own for it.
 *
 * The handle is 1-based and 0 is never live (`verity__list_at` traps on it), so
 * a module-level `xs: list[Any]` that was declared but never assigned traps on
 * first use rather than aliasing the first list the program happened to create.
 */

/*: A `list[Any]` handle. */
typedef verity_int verity_anylist;

/*: `anylist_new()`: a fresh, empty `list[Any]`. */
static inline verity_anylist verity_anylist_new(void) {
    return verity__list_new(sizeof(verity_any));
}

/*: `anylist_push(handle, item)`: append one item. */
static inline void verity_anylist_push(verity_anylist handle, verity_any item) {
    *(verity_any *)verity__list_push(verity__list_at(handle)) = item;
}

/*: `anylist_len(handle)`: the number of items. */
static inline verity_int verity_anylist_len(verity_anylist handle) {
    return (verity_int)verity__list_at(handle)->length;
}

/*: `anylist_get(handle, index)`: one item (negatives count from the end). */
static inline verity_any verity_anylist_get(verity_anylist handle,
                                            verity_int index) {
    return *(verity_any *)verity__list_slot(verity__list_at(handle), index,
                                            "anylist_get() index out of range");
}

/*: `anylist_contains(handle, item)`: whether one item equals `item`. */
static inline verity_bool verity_anylist_contains(verity_anylist handle,
                                                  verity_any item) {
    verity__list *list = verity__list_at(handle);
    size_t offset;
    for (offset = 0u; offset < list->length; ++offset) {
        if (verity_any_equal(*(verity_any *)verity__list_item(list, offset),
                             item)) {
            return true;
        }
    }
    return false;
}

/*: `anylist_clear(handle)`: drop every item but keep the storage. */
static inline void verity_anylist_clear(verity_anylist handle) {
    verity__list_at(handle)->length = 0u;
}

/*: `anylist_pop(handle, index)`: remove and answer one item, `-1` the last. */
static inline verity_any verity_anylist_pop(verity_anylist handle,
                                           verity_int index) {
    verity_any item = verity_any_of_unit();
    verity__list_pop(verity__list_at(handle), index, &item,
                     "list.pop() from an empty list");
    return item;
}

/*: `anylist_join(handle, separator)`: each item's own text, joined. */
static inline verity_str verity_anylist_join(verity_anylist handle,
                                             verity_str separator) {
    verity__list *list = verity__list_at(handle);
    verity_str between = separator != NULL ? separator : "";
    verity_int buffer = verity_buf_new();
    size_t index;
    for (index = 0u; index < list->length; ++index) {
        if (index > 0u) {
            verity_buf_append(buffer, between);
        }
        verity_buf_append(
            buffer, verity_any_text(*(verity_any *)verity__list_item(list, index)));
    }
    return verity_buf_text(buffer);
}

/* ------------------------------------------------------------------------- */
/* Host services                                                              */
/* ------------------------------------------------------------------------- */

/*
 * The host services are the primitive layer the native driver itself is built
 * from: process arguments, whole-file IO, environment lookups, child processes
 * and process exit.  They are the only part of the runtime that touches the
 * host, and every one of them is a thin wrapper over C99 stdio/stdlib, so a
 * generated unit stays a single translation unit with no external dependencies.
 */

/*: Exit status `verity_run_command()` reports when the host cannot run a command. */
#define VRT_EXIT_UNAVAILABLE 127

/*: Arguments captured by `verity_set_args`; index 0 is the program itself. */
static int verity__argc = 0;
static char **verity__argv = NULL;

/*: Record `main`'s arguments so generated code can read them. */
static inline void verity_set_args(int argc, char **argv) {
    verity__argc = argc;
    verity__argv = argv;
}

/*: Number of arguments after the program name (`len(argv) - 1`). */
static inline verity_int verity_argc(void) {
    return verity__argc > 0 ? (verity_int)(verity__argc - 1) : (verity_int)0;
}

/*: Argument `index`, counted from 0 after the program name; "" when absent. */
static inline verity_str verity_arg(verity_int index) {
    if (index < 0 || index >= verity_argc()) {
        return "";
    }
    return verity__argv[index + 1] != NULL ? verity__argv[index + 1] : "";
}

/*: Read the whole of `path` into the arena (traps when it cannot be read). */
static inline verity_str verity_read_text(verity_str path) {
    FILE *handle;
    long size;
    char *buffer;
    size_t read;
    if (path == NULL) {
        verity_trap("read_text() needs a path", NULL, 0);
    }
    handle = fopen(path, "rb");
    if (handle == NULL) {
        verity_trap("cannot open file for reading", NULL, 0);
    }
    if (fseek(handle, 0L, SEEK_END) != 0) {
        fclose(handle);
        verity_trap("cannot size file", NULL, 0);
    }
    size = ftell(handle);
    if (size < 0L) {
        fclose(handle);
        verity_trap("cannot size file", NULL, 0);
    }
    rewind(handle);
    buffer = (char *)verity_alloc((size_t)size + 1u);
    read = fread(buffer, 1u, (size_t)size, handle);
    fclose(handle);
    buffer[read] = '\0';
    return buffer;
}

/*: Whether `path` names a readable file. */
static inline verity_bool verity_file_exists(verity_str path) {
    FILE *handle;
    if (path == NULL || path[0] == '\0') {
        return false;
    }
    handle = fopen(path, "rb");
    if (handle == NULL) {
        return false;
    }
    fclose(handle);
    return true;
}

/*: Write `text` to `path`; `False` when the file cannot be written. */
static inline verity_bool verity_write_text(verity_str path, verity_str text) {
    FILE *handle;
    size_t length;
    if (path == NULL || path[0] == '\0' || text == NULL) {
        return false;
    }
    handle = fopen(path, "wb");
    if (handle == NULL) {
        return false;
    }
    length = verity_str_len(text);
    if (length > 0u && fwrite(text, 1u, length, handle) != length) {
        fclose(handle);
        return false;
    }
    return (verity_bool)(fclose(handle) == 0);
}

/* ------------------------------------------------------------------------- */
/* File handles                                                               */
/* ------------------------------------------------------------------------- */

/*
 * `file_open()` names an open `FILE` by the same kind of `int` handle as the
 * buffers and tables above.  The point is streaming: `file_read_line()` walks a
 * source file without pulling it all into the arena first, which is what a
 * self-hosted lexer wants when it also has to report a line number per token.
 */

typedef struct verity__file {
    FILE *handle;
    verity_bool open;
    verity_bool at_eof;
} verity__file;

static verity__file *verity__files = NULL;
static size_t verity__file_count = 0u;
static size_t verity__file_capacity = 0u;

/*: The open file named by `handle`, or a trap when it is not live. */
static inline verity__file *verity__file_at(verity_int handle) {
    if (handle < 0 || (size_t)handle >= verity__file_count) {
        verity_trap("file handle is not live", NULL, 0);
    }
    if (!verity__files[(size_t)handle].open) {
        verity_trap("file handle is already closed", NULL, 0);
    }
    return &verity__files[(size_t)handle];
}

/*: `file_open(path, mode)`: a handle, or -1 when the file cannot be opened. */
static inline verity_int verity_file_open(verity_str path, verity_str mode) {
    FILE *handle;
    verity__file *grown;
    size_t capacity;
    if (path == NULL || path[0] == '\0' || mode == NULL || mode[0] == '\0') {
        return (verity_int)-1;
    }
    handle = fopen(path, mode);
    if (handle == NULL) {
        return (verity_int)-1;
    }
    if (verity__file_count == verity__file_capacity) {
        capacity = verity__file_capacity == 0u ? 8u : verity__file_capacity * 2u;
        grown = (verity__file *)realloc(verity__files, capacity * sizeof(verity__file));
        if (grown == NULL) {
            fclose(handle);
            verity_trap("out of memory for file handles", NULL, 0);
        }
        verity__files = grown;
        verity__file_capacity = capacity;
    }
    verity__files[verity__file_count].handle = handle;
    verity__files[verity__file_count].open = true;
    verity__files[verity__file_count].at_eof = false;
    return (verity_int)verity__file_count++;
}

/*: `file_read(handle)`: everything left in the file, into the arena. */
static inline verity_str verity_file_read(verity_int handle) {
    verity__file *file = verity__file_at(handle);
    size_t length = 0u;
    size_t capacity = 4096u;
    char *buffer = (char *)verity_alloc(capacity);
    for (;;) {
        size_t read;
        if (length == capacity - 1u) {
            char *grown;
            capacity *= 2u;
            grown = (char *)verity_alloc(capacity);
            memcpy(grown, buffer, length);
            buffer = grown;
        }
        read = fread(buffer + length, 1u, capacity - 1u - length, file->handle);
        length += read;
        if (read == 0u) {
            break;
        }
    }
    buffer[length] = '\0';
    file->at_eof = (verity_bool)(feof(file->handle) != 0);
    return buffer;
}

/*: `file_read_line(handle)`: one line without its terminator, `""` at EOF. */
static inline verity_str verity_file_read_line(verity_int handle) {
    verity__file *file = verity__file_at(handle);
    size_t length = 0u;
    size_t capacity = 128u;
    char *buffer = (char *)verity_alloc(capacity);
    int character = EOF;
    while ((character = fgetc(file->handle)) != EOF) {
        if (length + 1u == capacity) {
            char *grown;
            capacity *= 2u;
            grown = (char *)verity_alloc(capacity);
            memcpy(grown, buffer, length);
            buffer = grown;
        }
        if (character == '\n') {
            break;
        }
        buffer[length++] = (char)character;
    }
    if (character == EOF) {
        file->at_eof = true;
    }
    if (length > 0u && buffer[length - 1u] == '\r') {
        --length;
    }
    buffer[length] = '\0';
    return buffer;
}

/*: `file_eof(handle)`: whether the last read reached the end of the file. */
static inline verity_bool verity_file_eof(verity_int handle) {
    return verity__file_at(handle)->at_eof;
}

/*: `file_write(handle, text)`: `False` when the write fails. */
static inline verity_bool verity_file_write(verity_int handle, verity_str text) {
    verity__file *file = verity__file_at(handle);
    size_t length = verity_str_len(text);
    if (length > 0u && fwrite(text, 1u, length, file->handle) != length) {
        return false;
    }
    return true;
}

/*: `file_flush(handle)`: push buffered bytes to the host. */
static inline verity_bool verity_file_flush(verity_int handle) {
    return (verity_bool)(fflush(verity__file_at(handle)->handle) == 0);
}

/*: `file_close(handle)`: `False` when the file cannot be closed cleanly. */
static inline verity_bool verity_file_close(verity_int handle) {
    verity__file *file = verity__file_at(handle);
    int status = fclose(file->handle);
    file->handle = NULL;
    file->open = false;
    return (verity_bool)(status == 0);
}

/*: `append_text(path, text)`: append to a file, creating it when absent. */
static inline verity_bool verity_append_text(verity_str path, verity_str text) {
    FILE *handle;
    size_t length;
    if (path == NULL || path[0] == '\0' || text == NULL) {
        return false;
    }
    handle = fopen(path, "ab");
    if (handle == NULL) {
        return false;
    }
    length = verity_str_len(text);
    if (length > 0u && fwrite(text, 1u, length, handle) != length) {
        fclose(handle);
        return false;
    }
    return (verity_bool)(fclose(handle) == 0);
}

/*: `file_size(path)`: the size in bytes, or -1 when it cannot be measured. */
static inline verity_int verity_file_size(verity_str path) {
    FILE *handle;
    long size;
    if (path == NULL || path[0] == '\0') {
        return (verity_int)-1;
    }
    handle = fopen(path, "rb");
    if (handle == NULL) {
        return (verity_int)-1;
    }
    if (fseek(handle, 0L, SEEK_END) != 0) {
        fclose(handle);
        return (verity_int)-1;
    }
    size = ftell(handle);
    fclose(handle);
    if (size < 0L) {
        return (verity_int)-1;
    }
    return (verity_int)size;
}

/*: `remove_file(path)`: `True` when the file was removed. */
static inline verity_bool verity_remove_file(verity_str path) {
    if (path == NULL || path[0] == '\0') {
        return false;
    }
    return (verity_bool)(remove(path) == 0);
}

/*: `make_directory(path)`: `True` when the directory now exists. */
static inline verity_bool verity_make_directory(verity_str path) {
    if (path == NULL || path[0] == '\0') {
        return false;
    }
#if defined(_WIN32)
    if (_mkdir(path) == 0) {
        return true;
    }
#else
    if (mkdir(path, 0777) == 0) {
        return true;
    }
#endif
    /* Already there is success: callers create `build/` unconditionally. */
    return (verity_bool)(errno == EEXIST);
}

/* ------------------------------------------------------------------------- */
/* The standard streams                                                       */
/* ------------------------------------------------------------------------- */

/*
 * `print()` is line-oriented; these three are the byte-oriented alternative the
 * driver needs to write a generated file to stdout, or to read a whole source
 * file from a pipe.
 */

/*: `read_stdin_line()`: one line from stdin without its terminator. */
static inline verity_str verity_stdin_line(void) {
    size_t length = 0u;
    size_t capacity = 128u;
    char *buffer = (char *)verity_alloc(capacity);
    int character = EOF;
    verity_flush();
    while ((character = fgetc(stdin)) != EOF) {
        if (length + 1u == capacity) {
            char *grown;
            capacity *= 2u;
            grown = (char *)verity_alloc(capacity);
            memcpy(grown, buffer, length);
            buffer = grown;
        }
        if (character == '\n') {
            break;
        }
        buffer[length++] = (char)character;
    }
    if (length > 0u && buffer[length - 1u] == '\r') {
        --length;
    }
    buffer[length] = '\0';
    return buffer;
}

/*: `read_stdin(limit)`: up to `limit` bytes of stdin; `limit <= 0` reads all. */
static inline verity_str verity_stdin_read(verity_int limit) {
    size_t wanted = limit > 0 ? (size_t)limit : 0u;
    size_t length = 0u;
    size_t capacity = wanted > 0u ? wanted + 1u : 4096u;
    char *buffer = (char *)verity_alloc(capacity);
    verity_flush();
    for (;;) {
        int character;
        /* Check the limit first: a `fgetc` past it would eat a byte that the
           next read should still see. */
        if (wanted > 0u && length >= wanted) {
            break;
        }
        character = fgetc(stdin);
        if (character == EOF) {
            break;
        }
        if (length + 1u == capacity) {
            char *grown;
            capacity *= 2u;
            grown = (char *)verity_alloc(capacity);
            memcpy(grown, buffer, length);
            buffer = grown;
        }
        buffer[length++] = (char)character;
    }
    buffer[length] = '\0';
    return buffer;
}

/*: `write_stdout(text)`: `text` exactly as given, with no added newline. */
static inline void verity_write_stdout(verity_str text) {
    size_t length = verity_str_len(text);
    if (length > 0u) {
        fwrite(text, 1u, length, stdout);
    }
    fflush(stdout);
}

/*
 * `binary_stdio()`: take stdin and stdout out of text mode, so a protocol that
 * frames its own messages (the language server's `Content-Length` headers) sees
 * the bytes it wrote instead of the CRT's `\n` -> `\r\n` translation.  POSIX
 * has no text mode, so the call is a no-op there.
 */
#if defined(_WIN32)
static inline void verity_binary_stdio(void) {
    fflush(stdout);
    (void)_setmode(_fileno(stdin), _O_BINARY);
    (void)_setmode(_fileno(stdout), _O_BINARY);
}
#else
static inline void verity_binary_stdio(void) {
}
#endif

/*: Run `command` through the host shell; returns its exit status. */
static inline verity_int verity_run_command(verity_str command) {
    int status;
    if (command == NULL || command[0] == '\0') {
        return (verity_int)VRT_EXIT_UNAVAILABLE;
    }
    fflush(stdout);
    fflush(stderr);
    status = system(command);
    return (verity_int)status;
}

/*: Value of the environment variable `name`, or `""` when it is not set. */
static inline verity_str verity_env(verity_str name) {
    const char *value;
    char *buffer;
    size_t length;
    if (name == NULL || name[0] == '\0') {
        return "";
    }
    value = getenv(name);
    if (value == NULL) {
        return "";
    }
    length = strlen(value);
    buffer = (char *)verity_alloc(length + 1u);
    memcpy(buffer, value, length + 1u);
    return buffer;
}

/*: Flush the streams and terminate the process with `status`. */
static inline void verity_exit(verity_int status) {
    verity_flush();
    fflush(stderr);
    exit((int)status);
}

/*: Write `text` and a newline to stderr (diagnostics never touch stdout). */
static inline void verity_print_error(verity_str text) {
    fflush(stdout);
    fprintf(stderr, "%s\n", text != NULL ? text : "");
    fflush(stderr);
}

/*: Nth byte of `text`, or -1: `ord()` without allocating. */
static inline verity_int verity_str_ord(verity_str text, verity_int index) {
    size_t length = verity_str_len(text);
    if (index < 0) {
        index += (verity_int)length;
    }
    if (index < 0 || index >= (verity_int)length) {
        return (verity_int)-1;
    }
    return (verity_int)(unsigned char)text[(size_t)index];
}

/*: Index of `needle` in `haystack` at or after `start`; -1 when absent. */
static inline verity_int verity_str_find(verity_str haystack, verity_str needle, verity_int start) {
    const char *found;
    size_t length = verity_str_len(haystack);
    if (needle == NULL) {
        return (verity_int)-1;
    }
    if (start < 0) {
        start = 0;
    }
    if ((size_t)start > length) {
        return (verity_int)-1;
    }
    found = strstr(haystack + (size_t)start, needle);
    return found != NULL ? (verity_int)(found - haystack) : (verity_int)-1;
}

/*: `text` with leading and trailing ASCII whitespace removed (arena copy). */
static inline verity_str verity_str_strip(verity_str text) {
    size_t length = verity_str_len(text);
    size_t start = 0u;
    while (start < length) {
        char character = text[start];
        if (character != ' ' && character != '\t' && character != '\r' &&
            character != '\n') {
            break;
        }
        ++start;
    }
    while (length > start) {
        char character = text[length - 1u];
        if (character != ' ' && character != '\t' && character != '\r' &&
            character != '\n') {
            break;
        }
        --length;
    }
    return verity_str_slice(text, (verity_int)start, (verity_int)length);
}

#endif /* VRT_RUNTIME_H */
