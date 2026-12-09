"""The trusted Rust text the Rust oracle builds around one candidate.

DESIGN.md 20.4: the harness makes a direct call checked by rustc. Identical
types and explicit equal-width integer value adapters are supported;
unsupported bridges are refused before execution. No function-pointer
transmute is justified by counting registers. This is a source-level
behavioral measurement, not certification of binary ABI interchangeability.

The crate is laid out so the candidate keeps its own line numbers::

    <candidate text, lines 1..N>
    // ---- end of candidate; trusted harness below ...
    #[allow(warnings)]
    mod rlcrafter_harness {
        <reference prelude: the imports and items the tests read>
        <how the candidate's symbol is named: nothing for Rust (super::<symbol>),
         extern "Rust" with the original signature for re-assembled machine
         code, extern "C" from the `define` line for LLVM IR>
        pub fn <original name>(<original parameters>) -> <original return> {
            <symbol>(<explicitly adapted arguments>), called inside
            catch_unwind, so a panic that began in the candidate is told apart
            from a failed assertion
        }
        <the reference's test module, unchanged>
        rlcrafter_run(): one case per process, chosen by index, inside catch_unwind
    }
    fn main() { rlcrafter_harness::rlcrafter_run() }

The harness module does not glob-import the crate root, so no candidate
item shadows a name the tests read; the candidate's diagnostics stay on its
own lines, and the harness's own lints are allowed (they are not the
candidate's).  Nothing here edits the candidate: what would subvert the
trusted text -- a crate attribute, a macro definition, a
file inclusion -- is refused by :func:`context_problems`, naming its line.

One case is one ``pub fn test_*()`` of the test module, run in its own
process, so a crash or a hang ends only that case.  The process prints one
protocol line, ``CASE <nonce> <name> PASS`` or ``CASE <nonce> <name>
FAIL|CRASH <message as a Rust Debug string>``, and exits 0 or 1; its panic
hook prints ``PANIC <nonce> <location> <message>`` the moment a panic
starts, so a panic that cannot unwind (through re-assembled code without
unwind tables) still leaves its message.  The nonce is a private constant
of the harness module, which candidate code cannot name, so a candidate
cannot print a pass for itself.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
HARNESS_MODULE = "rlcrafter_harness"
RUN_FUNCTION = "rlcrafter_run"
SEPARATOR = "// ---- end of candidate; trusted harness below (rlcrafter/oracle/harness.py) ----"


# --------------------------------------------------------------------------
# Scanning Rust text: comments and literals, without moving positions.

_RAW_STRING = re.compile(r'(?:b|c)?r(#*)"')


def _word(character: str) -> bool:
    return character.isalnum() or character == "_"


def literal_spans(text: str) -> list[tuple[str, int, int]]:
    """``(kind, start, end)`` for every comment, string and character literal.

    Kinds are ``comment``, ``string`` (``"..."``, ``b"..."``, ``c"..."`` and
    the raw forms) and ``char`` (``'x'``, ``b'x'``).  A lifetime or a loop
    label (``'a``, ``'outer:``) is not a literal.  An unterminated literal
    or comment runs to the end of the text.
    """
    spans: list[tuple[str, int, int]] = []
    i, n = 0, len(text)
    while i < n:
        character = text[i]
        if character == "/" and text.startswith("//", i):
            end = text.find("\n", i)
            end = n if end < 0 else end
            spans.append(("comment", i, end))
            i = end
            continue
        if character == "/" and text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            spans.append(("comment", i, j))
            i = j
            continue
        boundary = i == 0 or not _word(text[i - 1])
        if character in "bcr" and boundary:
            raw = _RAW_STRING.match(text, i)
            if raw:
                close = '"' + raw.group(1)
                end = text.find(close, raw.end())
                end = n if end < 0 else end + len(close)
                spans.append(("string", i, end))
                i = end
                continue
        if character == '"' or (character in "bc" and boundary and text.startswith('"', i + 1)):
            j = i + (1 if character == '"' else 2)
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            end = min(j + 1, n)
            spans.append(("string", i, end))
            i = end
            continue
        if character == "'" or (character == "b" and boundary and text.startswith("'", i + 1)):
            quote = i if character == "'" else i + 1
            if quote + 1 < n and text[quote + 1] == "\\":
                j = quote + 3
                while j < n and text[j] not in "'\n":
                    j += 1
                end = min(j + 1, n)
                spans.append(("char", i, end))
                i = end
                continue
            if quote + 2 < n and text[quote + 2] == "'" and text[quote + 1] not in "'\n":
                spans.append(("char", i, quote + 3))
                i = quote + 3
                continue
            i = quote + 1
            continue
        i += 1
    return spans


def code_view(text: str) -> str:
    """The text with every comment and literal blanked (newlines kept, positions unmoved)."""
    characters = list(text)
    for _kind, start, end in literal_spans(text):
        for k in range(start, end):
            if characters[k] != "\n":
                characters[k] = " "
    return "".join(characters)


def brace_depths(view: str) -> list[int]:
    """The ``{}`` nesting depth at each position of a code view."""
    depths, depth = [], 0
    for character in view:
        if character == "}":
            depth -= 1
        depths.append(depth)
        if character == "{":
            depth += 1
    return depths


def line_of(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def _matching(view: str, start: int) -> int:
    """The index of the delimiter closing ``view[start]``, or -1 (``->`` is not a bracket)."""
    closer = {"(": ")", "[": "]", "{": "}", "<": ">"}[view[start]]
    opener, depth, i = view[start], 0, start
    while i < len(view):
        if view.startswith("->", i):
            i += 2
            continue
        if view[i] == opener:
            depth += 1
        elif view[i] == closer:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_spans(view: str, start: int, end: int, separator: str = ",") -> list[tuple[int, int]]:
    """Spans of ``view[start:end]`` between top-level separators, whitespace trimmed."""
    spans, depth, begin, i = [], 0, start, start
    while i < end:
        if view.startswith("->", i):
            i += 2
            continue
        character = view[i]
        if character in "([{<":
            depth += 1
        elif character in ")]}>":
            depth -= 1
        elif character == separator and depth == 0:
            spans.append((begin, i))
            begin = i + 1
        i += 1
    spans.append((begin, end))
    trimmed = []
    for left, right in spans:
        while left < right and view[left].isspace():
            left += 1
        while right > left and view[right - 1].isspace():
            right -= 1
        if left < right:
            trimmed.append((left, right))
    return trimmed


def _top_level(text: str) -> str:
    """The characters of ``text`` outside any bracket."""
    out, depth = [], 0
    for character in text:
        if character in "([{<":
            depth += 1
        elif character in ")]}>":
            depth -= 1
        elif depth == 0:
            out.append(character)
    return "".join(out)


# --------------------------------------------------------------------------
# Rust signatures.

_TOKEN = re.compile(r"'[A-Za-z_][A-Za-z0-9_]*|[A-Za-z_][A-Za-z0-9_]*|\d[\w.]*|::|->|\S")


def collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def type_key(text: str) -> str:
    """A type's spelling for comparison: whitespace and lifetimes do not count."""
    spelled = ""
    for token in _TOKEN.findall(text):
        if token.startswith("'"):
            continue
        if spelled and _word(spelled[-1]) and _word(token[0]):
            spelled += " "
        spelled += token
    spelled = re.sub(r"<,*>", "", spelled)
    spelled = re.sub(r"<,+", "<", spelled)
    return re.sub(r",+>", ">", spelled)


@dataclass(frozen=True)
class RustSignature:
    """One Rust function header, as the harness reads it."""

    name: str
    parameters: tuple[str, ...]
    result: str = ""  # "" when the function returns ()
    generics: str = ""  # "<'a>"; a type parameter is listed in type_parameters
    unsafe: bool = False
    abi: str = ""  # 'extern "C"' when declared; "" for the Rust ABI
    asynchronous: bool = False
    type_parameters: tuple[str, ...] = ()
    line: int = 0  # 1-based line of the name in the text it was read from

    def pointer_type(self) -> str:
        """The function-pointer type a caller of this signature holds."""
        prefix = ("unsafe " if self.unsafe else "") + (self.abi + " " if self.abi else "")
        result = f" -> {self.result}" if self.result else ""
        return f"{prefix}fn({', '.join(self.parameters)}){result}"

    def spelled(self) -> str:
        """The header as one line: ``fn gcd(u64, u64) -> u64`` (parameter types only)."""
        prefix = ("unsafe " if self.unsafe else "") + (self.abi + " " if self.abi else "")
        result = f" -> {self.result}" if self.result else ""
        return f"{prefix}fn {self.name}{self.generics}({', '.join(self.parameters)}){result}"


_HEADER = re.compile(
    r"(?:\bpub\s*(?:\([^)]*\)\s*)?)?"
    r"(?P<qualifiers>(?:(?:const|async|unsafe|default)\s+|extern\s+(?:\"[^\"]*\"\s+)?)*)"
    r"\bfn\s+(?:r#)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*"
)


def _parse_header(text: str, view: str, match: re.Match[str]) -> RustSignature | str:
    """The header whose ``fn <name>`` the match found, or why it cannot be read."""
    name = match.group("name")
    qualifiers = text[match.start("qualifiers"):match.end("qualifiers")]
    position = match.end()
    generics, type_parameters = "", []
    if view.startswith("<", position):
        close = _matching(view, position)
        if close < 0:
            return f"the generic parameters of {name} are not closed"
        generics = collapse(text[position:close + 1])
        type_parameters = [collapse(text[left:right]) for left, right in _split_spans(view, position + 1, close)
                           if not view[left] == "'"]
        position = close + 1
        while position < len(view) and view[position].isspace():
            position += 1
    if not view.startswith("(", position):
        return f"{name} has no parameter list"
    close = _matching(view, position)
    if close < 0:
        return f"the parameter list of {name} is not closed"
    parameters: list[str] = []
    for left, right in _split_spans(view, position + 1, close):
        colon = _top_colon(view, left, right)
        if colon < 0:
            return f"parameter {len(parameters)} of {name} has no type: `{collapse(text[left:right])}`"
        parameters.append(collapse(text[colon + 1:right]))
    result = ""
    arrow = re.compile(r"\s*->").match(view, close + 1)
    if arrow:
        start = i = arrow.end()
        depth = 0
        while i < len(view):
            if view.startswith("->", i):
                i += 2
                continue
            character = view[i]
            if character in "([<":
                depth += 1
            elif character in ")]>":
                depth -= 1
            elif depth == 0 and (character in "{;" or (
                    view.startswith("where", i) and not _word(view[i - 1])
                    and (i + 5 >= len(view) or not _word(view[i + 5])))):
                break
            i += 1
        result = collapse(text[start:i])
        if type_key(result) == "()":
            result = ""
    abi = ""
    extern = re.search(r'\bextern\b\s*("[^"]*")?', qualifiers)
    if extern:
        abi = "extern " + (extern.group(1) or '"C"')
        if abi == 'extern "Rust"':
            abi = ""
    return RustSignature(
        name=name,
        parameters=tuple(parameters),
        result=result,
        generics=generics,
        unsafe=bool(re.search(r"\bunsafe\b", qualifiers)),
        abi=abi,
        asynchronous=bool(re.search(r"\basync\b", qualifiers)),
        type_parameters=tuple(type_parameters),
        line=line_of(text, match.start("name")),
    )


def _top_colon(view: str, start: int, end: int) -> int:
    """The position of the ``:`` between a parameter's pattern and its type, or -1."""
    depth = 0
    for k in range(start, end):
        character = view[k]
        if character in "([{<":
            depth += 1
        elif character in ")]}>":
            depth -= 1
        elif character == ":" and depth == 0:
            if view.startswith("::", k) or view[k - 1] == ":":
                continue
            return k
    return -1


def parse_signature(header: str) -> RustSignature:
    """One ``fn name(params) -> ret`` header (qualifiers and a trailing ``{`` or ``;`` allowed)."""
    text = header.strip().rstrip("{;").strip()
    view = code_view(text)
    matches = list(_HEADER.finditer(view))
    if len(matches) != 1:
        raise ValueError(f"expected one `fn name(params) -> ret` header, found {len(matches)} in {header!r}")
    parsed = _parse_header(text, view, matches[0])
    if isinstance(parsed, str):
        raise ValueError(parsed)
    return parsed


def find_function(text: str, name: str) -> RustSignature | str | None:
    """The header of the crate-level ``fn <name>``: None when absent, a reason when unreadable."""
    view = code_view(text)
    depths = brace_depths(view)
    for match in _HEADER.finditer(view):
        if match.group("name") == name and depths[match.start("name")] == 0:
            return _parse_header(text, view, match)
    return None


# --------------------------------------------------------------------------
# Where an argument or a result travels (rustc 1.81, x86-64 SysV, Rust ABI).
#
# The model covers the classes the corpus signatures use (DESIGN 6.3 item 2):
# scalars and thin pointers take one integer register, f32/f64 one vector
# register, fat pointers and 128-bit integers two integer registers, Vec and
# String travel by pointer and are returned through a hidden pointer (the
# `sret` argument) ahead of the others.  A type outside the model is placed
# only when both signatures spell it identically: one rustc then places it
# one way on both sides.  Anything else is refused by name (open issue 8).

_INTEGERS = frozenset("u8 u16 u32 u64 usize i8 i16 i32 i64 isize bool char".split())
_FLOATS = frozenset(("f32", "f64"))
_WIDE = frozenset(("u128", "i128"))
_POINTER = re.compile(r"(?:&(?:mut\b)?|\*(?:const|mut)\b)\s*(?P<target>.+)\Z")
_BOXED = re.compile(r"(?:(?:::)?(?:std|alloc|core)::(?:boxed|ptr)::)?(?:Box|NonNull)<(?P<target>.+)>\Z")
_FN_POINTER = re.compile(r"(?:unsafe ?)?(?:extern(?:\"[^\"]*\")? ?)?fn\(")


def _unsized(target: str) -> bool:
    if target == "str" or target.startswith("dyn"):
        return True
    if target.startswith("[") and target.endswith("]"):
        return ";" not in _top_level(target[1:-1])
    return False


def call_class(type_text: str) -> str | None:
    """``void``, ``int``, ``float``, ``pair`` or ``indirect``; None outside the model."""
    key = type_key(type_text)
    if key in ("", "()", "!"):
        return "void"
    if key in _INTEGERS:
        return "int"
    if key in _FLOATS:
        return "float"
    if key in _WIDE:
        return "pair"
    pointer = _POINTER.match(key) or _BOXED.match(key)
    if pointer:
        return "pair" if _unsized(pointer.group("target")) else "int"
    if _FN_POINTER.match(key):
        return "int"
    option = re.fullmatch(r"Option<(?P<inner>.+)>", key)
    if option:
        inner = option.group("inner")
        if inner in ("bool", "char"):
            return "int"  # the niche holds None: one scalar
        if _POINTER.match(inner) or _BOXED.match(inner) or _FN_POINTER.match(inner):
            return call_class(inner)  # the null pointer is None
        return None
    if re.fullmatch(r"Vec<.+>|String", key):
        return "indirect"
    return None


_LLVM_CLASSES = {
    "void": "void", "i1": "int", "i8": "int", "i16": "int", "i32": "int", "i64": "int",
    "ptr": "int", "float": "float", "double": "float",
}
# How the harness declares an LLVM function to Rust.
LLVM_RUST_TYPES = {
    "i1": "bool", "i8": "u8", "i16": "u16", "i32": "u32", "i64": "u64",
    "float": "f32", "double": "f64", "ptr": "*mut u8",
}
_RUST_LLVM = {
    "bool": "i1", "u8": "i8", "i8": "i8", "u16": "i16", "i16": "i16", "u32": "i32", "i32": "i32", "char": "i32",
    "u64": "i64", "i64": "i64", "usize": "i64", "isize": "i64", "f32": "float", "f64": "double",
    "u128": "i128", "i128": "i128",
}


def _llvm_lowering(type_text: str) -> tuple[str, ...] | None:
    """The LLVM parameter types rustc lowers one Rust parameter to (for comparison only)."""
    key = type_key(type_text)
    if key in _RUST_LLVM:
        return (_RUST_LLVM[key],)
    return {"int": ("ptr",), "pair": ("ptr", "i64"), "indirect": ("ptr",)}.get(call_class(type_text) or "")


@dataclass(frozen=True)
class CallShape:
    """The argument registers a caller fills, and the class of the value it reads back."""

    result: str  # void | int | float | pair
    integers: int
    floats: int


def rust_shape(signature: RustSignature) -> CallShape | None:
    result = call_class(signature.result)
    if result is None:
        return None
    integers = floats = 0
    if result == "indirect":
        result, integers = "void", 1
    for parameter in signature.parameters:
        shape = call_class(parameter)
        if shape is None:
            return None
        integers += {"int": 1, "pair": 2, "indirect": 1}.get(shape, 0)
        floats += shape == "float"
    return CallShape(result, integers, floats)


@dataclass(frozen=True)
class LLVMSignature:
    """One ``define`` line of an LLVM module, as the harness reads it."""

    name: str
    result: str
    parameters: tuple[str, ...]
    attributes: tuple[tuple[str, ...], ...] = ()
    calling_convention: str = ""
    variadic: bool = False
    line: int = 0
    linkage: str = ""  # internal or private when the define says so: the linker cannot see the symbol

    def spelled(self) -> str:
        parameters = list(self.parameters) + (["..."] if self.variadic else [])
        return f"{self.result} @{self.name}({', '.join(parameters)})"

    def rust_parameters(self) -> tuple[str, ...] | None:
        spelled = tuple(LLVM_RUST_TYPES.get(kind, "") for kind in self.parameters)
        return None if "" in spelled else spelled

    def rust_result(self) -> str | None:
        return "" if self.result == "void" else LLVM_RUST_TYPES.get(self.result)


def llvm_shape(signature: LLVMSignature) -> CallShape | None:
    result = _LLVM_CLASSES.get(signature.result)
    if result is None:
        return None
    integers = floats = 0
    for parameter in signature.parameters:
        shape = _LLVM_CLASSES.get(parameter)
        if shape in (None, "void"):
            return None
        integers += shape == "int"
        floats += shape == "float"
    return CallShape(result, integers, floats)


_WORDS = {"void": "nothing", "int": "an integer or pointer", "float": "a floating-point",
          "pair": "a two-register"}


def call_problems(
    original: RustSignature,
    candidate: RustSignature | LLVMSignature,
    symbol: str,
) -> tuple[str, ...]:
    """Refuse an unsupported typed Rust bridge or a known unsupported LLVM declaration.

    LLVM's legacy shape check is only a preliminary filter: the oracle also
    requires a typed adapter to its explicit extern declaration. Neither
    establishes arbitrary binary ABI or unsafe-value validity.
    """
    problems: list[str] = []
    expected = rust_shape(original)
    if isinstance(candidate, LLVMSignature):
        if candidate.calling_convention:
            problems.append(f"@{symbol} uses the {candidate.calling_convention} calling convention, which the "
                            "original's callers do not use")
        if candidate.variadic:
            problems.append(f"@{symbol} is variadic, which the original's callers do not call")
        for position, attributes in enumerate(candidate.attributes):
            for attribute in attributes:
                word = attribute.split("(", 1)[0]
                if word in ("byval", "inalloca", "preallocated", "byref"):
                    problems.append(f"parameter {position} of @{symbol} is passed {word}, in memory no caller of "
                                    "the original fills")
        given = llvm_shape(candidate)
        if given is None:
            unplaced = [kind for kind in (candidate.result, *candidate.parameters) if kind not in _LLVM_CLASSES]
            problems.append(f"@{symbol} uses {', '.join(dict.fromkeys(unplaced))}, which the harness cannot place "
                            "(it reads i1, i8, i16, i32, i64, float, double, ptr and void)")
    else:
        if candidate.type_parameters:
            problems.append(f"{symbol} is generic over {', '.join(candidate.type_parameters)}; the harness calls "
                            "one monomorphic function")
        if candidate.asynchronous:
            problems.append(f"{symbol} is async, so a call returns a future, never the original's result")
        if not problems and typed_call(original, candidate, symbol) is None:
            problems.append(
                f"{symbol}: no typed call adapter from {original.spelled()} to {candidate.spelled()}; "
                "the current adapter preserves parameter count and accepts identical types or equal-width "
                "signed/unsigned integers only. Register counts do not establish ABI compatibility. "
                "This is an evaluator limitation, not a failed behavioral test"
            )
        return tuple(problems)
    if expected is None or given is None or problems:
        return tuple(problems)
    if expected.result != "void":
        if given.result == "void":
            problems.append(f"the original's callers read a return value, and {symbol} returns nothing, so they "
                            "would read whatever its result register last held")
        elif not (given.result == expected.result or (expected.result == "int" and given.result == "pair")):
            problems.append(f"the original's callers read {_WORDS[expected.result]} return value, and {symbol} "
                            f"returns {_WORDS[given.result]} value, which the calling convention returns in "
                            "another register")
    if given.integers > expected.integers:
        problems.append(f"{symbol} reads {given.integers} integer or pointer argument registers and the original's "
                        f"callers fill {expected.integers}, so a parameter would read a register no caller wrote")
    if given.floats > expected.floats:
        problems.append(f"{symbol} reads {given.floats} floating-point argument registers and the original's "
                        f"callers fill {expected.floats}, so a parameter would read a register no caller wrote")
    return tuple(problems)


def _integer_width(kind: str) -> int | None:
    """A Rust integer's bit width on the project's x86-64 target; bool/char are not integers here."""
    key = type_key(kind)
    if key in ("isize", "usize"):
        return 64
    match = re.fullmatch(r"[iu](8|16|32|64|128)", key)
    return int(match.group(1)) if match else None


def _typed_value(value: str, source: str, target: str) -> str | None:
    if type_key(source) == type_key(target):
        return value
    width = _integer_width(source)
    if width is not None and width == _integer_width(target):
        # This is an explicit, bit-preserving value adapter, not a claim that
        # two differently typed function pointers are interchangeable.
        return f"({value}) as {target}"
    return None


def typed_call(original: RustSignature, candidate: RustSignature, symbol: str) -> str | None:
    """A compiler-checked call with a stated value adapter, never a function-pointer transmute.

    Identical types go directly to rustc (including nominal types and lifetimes).
    Equal-width signed/unsigned integer views preserve all bits. No float width,
    pointer validity, ownership transfer, dropped argument or aggregate adaptation
    is guessed. rustc checks the actual callee's ABI and any track_caller behavior.
    """
    if candidate.type_parameters or candidate.asynchronous or len(original.parameters) != len(candidate.parameters):
        return None
    arguments = [_typed_value(f"p{i}", source, target)
                 for i, (source, target) in enumerate(zip(original.parameters, candidate.parameters))]
    if any(value is None for value in arguments):
        return None
    call = f"{symbol}({', '.join(arguments)})"
    return _typed_value(call, candidate.result or "()", original.result or "()")


def signature_differs(original: RustSignature, candidate: RustSignature | LLVMSignature | None) -> bool:
    """Whether the candidate declares a signature other than the original's."""
    if candidate is None:
        return False
    if isinstance(candidate, LLVMSignature):
        lowered: list[str] = []
        result = original.result
        if call_class(result) == "indirect":
            lowered.append("ptr")
            result = ""
        for parameter in original.parameters:
            pieces = _llvm_lowering(parameter)
            if pieces is None:
                return True
            lowered.extend(pieces)
        expected_result = "void" if not result else (_llvm_lowering(result) or ("?",))[0]
        return tuple(lowered) != candidate.parameters or expected_result != candidate.result
    return (candidate.abi != original.abi
            or [type_key(kind) for kind in candidate.parameters] != [type_key(kind) for kind in original.parameters]
            or type_key(candidate.result) != type_key(original.result))


# --------------------------------------------------------------------------
# LLVM `define` lines.

_LLVM_NAME = re.compile(r'@("[^"\n]*"|[-A-Za-z$._][-A-Za-z$._0-9]*)\s*\(')
_LLVM_TYPE = re.compile(r"(?:void|i\d+|half|bfloat|float|double|x86_fp80|fp128|ppc_fp128|ptr|x86_amx|x86_mmx|"
                        r"label|token|metadata|%[-A-Za-z$._0-9\"]+)\Z")


def llvm_view(text: str) -> str:
    """LLVM text with comments and string contents blanked (newlines kept)."""
    out, i, n = list(text), 0, len(text)
    while i < n:
        if text[i] == '"':
            j = text.find('"', i + 1)
            j = n if j < 0 else j
            for k in range(i + 1, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j + 1
        elif text[i] == ";":
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
        else:
            i += 1
    return "".join(out)


def _llvm_tokens(text: str) -> list[str]:
    """Top-level tokens; a bracketed group stays part of the token it follows."""
    tokens, current, depth = [], "", 0
    for character in text:
        if character in "([{<":
            depth += 1
        elif character in ")]}>":
            depth -= 1
        if character.isspace() and depth == 0:
            if current:
                tokens.append(current)
            current = ""
        else:
            current += character
    if current:
        tokens.append(current)
    return tokens


def find_llvm_function(text: str, name: str) -> LLVMSignature | str | None:
    """The ``define`` of ``@name``: None when the module defines no such function."""
    view = llvm_view(text)
    for definition in re.finditer(r"(?m)^[ \t]*define\b", view):
        at = _LLVM_NAME.search(view, definition.end())
        if at is None:
            continue
        symbol = text[at.start(1):at.end(1)].strip('"')
        if symbol != name:
            continue
        open_at = at.end() - 1
        close_at = _matching(view, open_at)
        if close_at < 0:
            return f"the parameter list of @{name} is not closed"
        head = _llvm_tokens(view[definition.end():at.start()])
        convention = ""
        for k, token in enumerate(head):
            if token == "cc" and k + 1 < len(head):
                convention = f"cc {head[k + 1]}"
            elif token.endswith("cc") and token != "ccc":
                convention = token
        types = [token for token in head if _LLVM_TYPE.match(token) or token[:1] in "{[<"]
        if not types:
            return f"the return type of @{name} cannot be read from its define line"
        parameters: list[str] = []
        attributes: list[tuple[str, ...]] = []
        variadic = False
        for left, right in _split_spans(view, open_at + 1, close_at):
            tokens = _llvm_tokens(view[left:right])
            if tokens == ["..."]:
                variadic = True
                continue
            kind, rest = tokens[0], tokens[1:]
            if kind == "ptr" and rest[:1] and rest[0].startswith("addrspace("):
                kind, rest = f"ptr {rest[0]}", rest[1:]
            parameters.append(kind)
            attributes.append(tuple(token for token in rest if not token.startswith("%")))
        return LLVMSignature(
            name=name,
            result=types[-1],
            parameters=tuple(parameters),
            attributes=tuple(attributes),
            calling_convention=convention,
            variadic=variadic,
            line=line_of(text, definition.start()),
            linkage=next((token for token in head if token in ("internal", "private")), ""),
        )
    return None


# --------------------------------------------------------------------------
# Limitations of the shared compilation context (DESIGN 20.5). Item lint
# attributes are legal; crate/macro isolation remains future framework work.

_CONTEXT = (
    (re.compile(r"#\s*!\s*\["), True,
     "a crate-level attribute `#![...]`: this oracle still shares a crate with its tests; "
     "independent candidate crate support is not implemented (DESIGN 20.5)"),
    (re.compile(r"\bmacro_rules\s*!"), False,
     "a macro definition, which would be in scope in the trusted test module (its assert_eq! and assert! must "
     "be std's)"),
    (re.compile(r"\binclude(?:_str|_bytes)?\s*!"), False,
     "a file inclusion, which brings text the oracle never saw into the trusted crate"),
)


def context_problems(text: str) -> tuple[tuple[int, str], ...]:
    """``(line, reason)`` for each construct that cannot share the trusted crate."""
    view = code_view(text)
    depths = brace_depths(view)
    found: set[tuple[int, str]] = set()
    for pattern, crate_level, reason in _CONTEXT:
        for match in pattern.finditer(view):
            if crate_level and depths[match.start()] != 0:
                continue  # an inner attribute of a block or a module is not the crate's
            end = text.find("\n", match.start())
            snippet = collapse(text[match.start():len(text) if end < 0 else end])[:80]
            found.add((line_of(text, match.start()), f"{reason}: `{snippet}`"))
    return tuple(sorted(found))


# --------------------------------------------------------------------------
# global_asm! text, line by line, as rustc hands it to the assembler.

_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", "\\": "\\", "'": "'", '"': '"'}


def _string_lines(literal: str, first_line: int) -> list[tuple[str, int]]:
    """A string literal's value split at newlines, each piece with its source line."""
    raw = _RAW_STRING.match(literal)
    if raw:
        body = literal[raw.end():len(literal) - 1 - len(raw.group(1))]
        return [(piece, first_line + k) for k, piece in enumerate(body.split("\n"))]
    body = literal[literal.index('"') + 1:-1]
    lines: list[tuple[str, int]] = []
    current: list[str] = []
    line = start_line = first_line
    i = 0
    while i < len(body):
        character = body[i]
        if character == "\\" and i + 1 < len(body):
            following = body[i + 1]
            if following == "\n":  # a continuation skips the newline and the next line's indent
                i += 1
                while i < len(body) and body[i] in " \t\r\n":
                    line += body[i] == "\n"
                    i += 1
                continue
            if following in _ESCAPES:
                value, i = _ESCAPES[following], i + 2
            elif following == "x":
                value, i = chr(int(body[i + 2:i + 4], 16)), i + 4
            elif following == "u":
                close = body.index("}", i)
                value, i = chr(int(body[i + 3:close], 16)), close + 1
            else:
                value, i = following, i + 2
            if value == "\n":
                lines.append(("".join(current), start_line))
                current, start_line = [], line
            else:
                current.append(value)
            continue
        if character == "\n":
            lines.append(("".join(current), start_line))
            line += 1
            current, start_line = [], line
        else:
            current.append(character)
        i += 1
    lines.append(("".join(current), start_line))
    return lines


def global_asm_lines(text: str) -> list[tuple[str, int]]:
    """The module assembly rustc builds from the text's ``global_asm!`` blocks.

    One ``(assembly line, candidate line)`` per line, in the order rustc
    writes them (probe, 1.81): each block's template pieces joined by
    newlines, between an ``.intel_syntax`` and an ``.att_syntax`` line
    (absent under ``options(att_syntax)``) that carry candidate line 0.  An
    assembler error names a line of this text as ``<inline asm>:L:C``.
    """
    view = code_view(text)
    strings = [(start, end) for kind, start, end in literal_spans(text) if kind == "string"]
    lines: list[tuple[str, int]] = []
    for block in re.finditer(r"\bglobal_asm\s*!\s*([(\[{])", view):
        open_at = block.end() - 1
        close_at = _matching(view, open_at)
        if close_at < 0:
            continue
        intel = not re.search(r"\batt_syntax\b", view[open_at + 1:close_at])
        template: list[tuple[str, int]] = []
        for start, end in strings:
            # A template piece is a literal argument of the macro itself, not
            # one inside options(...) or an operand expression.
            between = view[open_at + 1:start]
            if open_at < start < close_at and sum(c in "([{" for c in between) == sum(c in ")]}" for c in between):
                template.extend(_string_lines(text[start:end], line_of(text, start)))
        lines.extend([(".intel_syntax", 0)] * intel + template + [(".att_syntax", 0)] * intel)
    return lines


# --------------------------------------------------------------------------
# The test module.

def test_module(tests: str) -> tuple[str, tuple[str, ...]]:
    """The test module's name and its ``pub fn test_*()`` functions, in order."""
    view = code_view(tests)
    module = re.search(r"\bmod\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{", view)
    if module is None:
        raise ValueError("the test module source has no `mod <name> { ... }`")
    if view[:module.start()].strip():
        raise ValueError(f"the test module source has text before `mod {module.group(1)}`: "
                         f"{collapse(tests[:module.start()])[:80]!r} (attributes such as #[cfg(test)] must be removed)")
    open_at = module.end() - 1
    close_at = _matching(view, open_at)
    if close_at < 0:
        raise ValueError("the test module is not closed")
    if view[close_at + 1:].strip():
        raise ValueError("the test module source has text after the module")
    if re.search(r"#\s*\[\s*(?:test|cfg\s*\(\s*test\s*\))\s*\]", view):
        raise ValueError("the test module still carries #[test] or #[cfg(test)] attributes")
    depths = brace_depths(view)
    names = tuple(
        function.group(1)
        for function in re.finditer(r"\bpub\s+fn\s+(test_[A-Za-z0-9_]*)\s*\(\s*\)", view)
        if open_at < function.start() < close_at and depths[function.start()] == depths[open_at] + 1
    )
    return module.group(1), names


# --------------------------------------------------------------------------
# The crate.

@dataclass(frozen=True)
class HarnessText:
    text: str
    candidate_lines: int  # crate lines 1..candidate_lines are the candidate's own
    tests_first: int  # the test module's crate lines, inclusive
    tests_last: int


def _strip_lifetimes(type_text: str) -> str:
    stripped = re.sub(r"'(?!static\b)[A-Za-z_][A-Za-z0-9_]*\s*,?\s*", "", type_text)
    return collapse(re.sub(r"<\s*>", "", stripped))


def extern_block(abi: str, symbol: str, parameters: tuple[str, ...], result: str) -> str:
    """An extern block naming the candidate's symbol (re-assembled code or an LLVM object)."""
    spelled = ", ".join(f"p{i}: {_strip_lifetimes(kind)}" for i, kind in enumerate(parameters))
    tail = f" -> {_strip_lifetimes(result)}" if result else ""
    return f'    extern "{abi}" {{\n        fn {symbol}({spelled}){tail};\n    }}\n\n'


def harness_source(
    *,
    candidate: str,
    original: RustSignature,
    symbol_path: str,
    tests: str,
    test_names: tuple[str, ...],
    test_module_name: str,
    nonce: str,
    output_bytes: int,
    memory_bytes: int,
    prelude: str = "",
    declaration: str = "",
    callee: RustSignature | None = None,
) -> HarnessText:
    """The whole crate: the candidate first, then the trusted harness module and ``main``."""
    if candidate and not candidate.endswith("\n"):
        candidate += "\n"
    candidate_lines = candidate.count("\n")
    parameters = ", ".join(f"p{i}: {kind}" for i, kind in enumerate(original.parameters))
    result = f" -> {original.result}" if original.result else ""
    invocation = typed_call(original, callee or original, symbol_path)
    # An unsupported bridge is compiled for diagnostics but never executed:
    # the oracle reports signature_mismatch before running any cases.
    invocation = invocation or '::std::panic!("oracle call adapter unavailable")'
    head = (
        f"{SEPARATOR}\n"
        "#[allow(warnings)]\n"
        f"mod {HARNESS_MODULE} {{\n"
        + (prelude.rstrip("\n") + "\n\n" if prelude.strip() else "")
        + declaration
        + "    static RLCRAFTER_CANDIDATE_PANICKED: ::std::sync::atomic::AtomicBool =\n"
        "        ::std::sync::atomic::AtomicBool::new(false);\n"
        "\n"
        "    // A typed call: rustc checks the actual callee. Any integer view\n"
        "    // adaptation is explicit and preserves width and all bits (DESIGN 20).\n"
        f"    pub {'unsafe ' if original.unsafe else ''}fn {original.name}{original.generics}({parameters}){result} {{\n"
        "        match ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(move || unsafe {\n"
        f"            {invocation}\n"
        "        })) {\n"
        "            ::std::result::Result::Ok(value) => value,\n"
        "            ::std::result::Result::Err(payload) => {\n"
        "                RLCRAFTER_CANDIDATE_PANICKED.store(true, ::std::sync::atomic::Ordering::SeqCst);\n"
        "                ::std::panic::resume_unwind(payload)\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "\n"
    )
    tests_text = tests.strip("\n") + "\n"
    tests_first = candidate_lines + head.count("\n") + 1
    tests_last = tests_first + tests_text.count("\n") - 1
    cases = "".join(f'        ("{name}", {test_module_name}::{name}),\n' for name in test_names)
    tail = (
        "\n"
        f"    const RLCRAFTER_CASES: &[(&str, fn())] = &[\n{cases}    ];\n"
        f'    const RLCRAFTER_NONCE: &str = "{nonce}";\n'
        f"    const RLCRAFTER_OUTPUT_BYTES: u64 = {int(output_bytes)};\n"
        f"    const RLCRAFTER_MEMORY_BYTES: u64 = {int(memory_bytes)};\n"
        "\n"
        '    extern "C" {\n'
        "        fn setrlimit(resource: i32, limit: *const [u64; 2]) -> i32;\n"
        "    }\n"
        "\n"
        "    fn rlcrafter_limit(resource: i32, value: u64) {\n"
        "        let limit = [value, value];\n"
        "        unsafe { setrlimit(resource, &limit) };\n"
        "    }\n"
        "\n"
        "    fn rlcrafter_message(payload: &(dyn ::std::any::Any + ::std::marker::Send)) -> ::std::string::String {\n"
        "        if let ::std::option::Option::Some(text) = payload.downcast_ref::<&'static str>() {\n"
        "            return ::std::string::ToString::to_string(*text);\n"
        "        }\n"
        "        if let ::std::option::Option::Some(text) = payload.downcast_ref::<::std::string::String>() {\n"
        "            return ::std::clone::Clone::clone(text);\n"
        "        }\n"
        '        ::std::string::String::from("<a panic payload that is not a string>")\n'
        "    }\n"
        "\n"
        "    fn rlcrafter_report(line: ::std::string::String) {\n"
        "        use ::std::io::Write;\n"
        "        let mut out = ::std::io::stdout();\n"
        '        let _ = ::std::write!(out, "\\n{}\\n", line);\n'
        "        let _ = out.flush();\n"
        "    }\n"
        "\n"
        f"    pub fn {RUN_FUNCTION}() {{\n"
        "        let index = match ::std::env::args().nth(1).and_then(|text| text.parse::<usize>().ok()) {\n"
        "            ::std::option::Option::Some(index) if index < RLCRAFTER_CASES.len() => index,\n"
        "            _ => {\n"
        '                ::std::eprintln!("rlcrafter harness: run with one case index below {}", RLCRAFTER_CASES.len());\n'
        "                ::std::process::exit(2)\n"
        "            }\n"
        "        };\n"
        "        rlcrafter_limit(1, RLCRAFTER_OUTPUT_BYTES); // RLIMIT_FSIZE: the case's output files\n"
        "        rlcrafter_limit(4, 0); // RLIMIT_CORE\n"
        "        rlcrafter_limit(9, RLCRAFTER_MEMORY_BYTES); // RLIMIT_AS\n"
        "        let (name, case) = RLCRAFTER_CASES[index];\n"
        "        let default_hook = ::std::panic::take_hook();\n"
        "        ::std::panic::set_hook(::std::boxed::Box::new(move |info| {\n"
        "            let location = match info.location() {\n"
        '                ::std::option::Option::Some(at) => ::std::format!("{}:{}:{}", at.file(), at.line(), at.column()),\n'
        "                ::std::option::Option::None => ::std::string::String::new(),\n"
        "            };\n"
        '            rlcrafter_report(::std::format!("PANIC {} {:?} {:?}", RLCRAFTER_NONCE, location, rlcrafter_message(info.payload())));\n'
        "            default_hook(info);\n"
        "        }));\n"
        "        match ::std::panic::catch_unwind(case) {\n"
        "            ::std::result::Result::Ok(()) => {\n"
        '                rlcrafter_report(::std::format!("CASE {} {} PASS", RLCRAFTER_NONCE, name));\n'
        "                ::std::process::exit(0)\n"
        "            }\n"
        "            ::std::result::Result::Err(payload) => {\n"
        "                let kind = if RLCRAFTER_CANDIDATE_PANICKED.load(::std::sync::atomic::Ordering::SeqCst) {\n"
        '                    "CRASH"\n'
        "                } else {\n"
        '                    "FAIL"\n'
        "                };\n"
        '                rlcrafter_report(::std::format!("CASE {} {} {} {:?}", RLCRAFTER_NONCE, name, kind, rlcrafter_message(&*payload)));\n'
        "                ::std::process::exit(1)\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "}\n"
        "\n"
        "fn main() {\n"
        f"    {HARNESS_MODULE}::{RUN_FUNCTION}()\n"
        "}\n"
    )
    return HarnessText(candidate + head + tests_text + tail, candidate_lines, tests_first, tests_last)


__all__ = [
    "CallShape",
    "HARNESS_MODULE",
    "HarnessText",
    "IDENTIFIER",
    "LLVMSignature",
    "LLVM_RUST_TYPES",
    "RustSignature",
    "call_class",
    "call_problems",
    "code_view",
    "context_problems",
    "extern_block",
    "find_function",
    "find_llvm_function",
    "global_asm_lines",
    "harness_source",
    "literal_spans",
    "llvm_shape",
    "parse_signature",
    "rust_shape",
    "signature_differs",
    "test_module",
    "type_key",
]
