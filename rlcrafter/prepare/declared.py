"""Prepare the declared interface of every frozen training label (DESIGN 20.203).

Chang, 2026-11-16: rules receive each function's source signature and the
definitions of the types it names, never bodies, with field layout from the
unstripped build's debug information. This operator command runs inside the
training boundary and writes one document per label beside the frozen training
set, ``declared/<label>.json`` (contracts/declared.yaml), with a receipt,
``DECLARED.json``. Nothing that exists changes: the training set, the records,
the ELFs, the oracle and every learned artifact stay as they are. The whole
preparation is refused, by label, when any label cannot be read.

  python -m rlcrafter.prepare.declared /state/prepared            write every label
  python -m rlcrafter.prepare.declared /state/prepared --show L   print label L's document, write nothing
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from ..reader.declared import DIRECTORY, SCHEMA, check_rows

RECEIPT = "DECLARED.json"
_OPEN, _CLOSE = "([{<", ")]}>"


class PreparationError(ValueError):
    pass


def _split(text: str, separator: str) -> list[str]:
    """``text`` cut at ``separator`` outside every bracket; ``->`` and ``=>`` close nothing."""

    parts, depth, start = [], 0, 0
    for index, character in enumerate(text):
        if character in _OPEN:
            depth += 1
        elif character in _CLOSE and not (character == ">" and index and text[index - 1] in "-="):
            depth -= 1
        elif character == separator and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def signature_parts(signature: str) -> tuple[list[str], str]:
    """The parameters as the source writes them and the return type as written ('' when it states none)."""

    keyword = re.search(r"\bfn\s+[A-Za-z_][A-Za-z0-9_]*", signature)
    if keyword is None:
        raise PreparationError(f"no function name in the signature {signature!r}")
    index = keyword.end()
    while index < len(signature) and signature[index].isspace():
        index += 1
    if index < len(signature) and signature[index] == "<":      # generic parameters
        depth = 0
        for index in range(index, len(signature)):
            character = signature[index]
            if character == "<":
                depth += 1
            elif character == ">" and signature[index - 1] not in "-=":
                depth -= 1
                if depth == 0:
                    index += 1
                    break
    opening = signature.find("(", index)
    if opening < 0:
        raise PreparationError(f"no parameter list in the signature {signature!r}")
    depth = 0
    for closing in range(opening, len(signature)):
        if signature[closing] in "([{":
            depth += 1
        elif signature[closing] in ")]}":
            depth -= 1
            if depth == 0:
                break
    else:
        raise PreparationError(f"an unclosed parameter list in the signature {signature!r}")
    parameters = [part.strip() for part in _split(signature[opening + 1:closing], ",") if part.strip()]
    rest = signature[closing + 1:].strip()
    result = ""
    if rest.startswith("->"):
        result, depth = rest[2:], 0
        for index, character in enumerate(result):     # a where clause outside every bracket ends the type
            if character in _OPEN:
                depth += 1
            elif character in _CLOSE and not (character == ">" and index and result[index - 1] in "-="):
                depth -= 1
            elif depth == 0 and re.match(r"where\b", result[index:]) and not re.match(r"\w", result[index - 1:index]):
                result = result[:index]
                break
        result = result.strip()
    return parameters, result


def binding_name(parameter: str) -> str:
    """The binding a written parameter introduces: ``self`` for a receiver, a plain identifier, or ''."""

    if re.fullmatch(r"(?:&\s*(?:'[A-Za-z_][A-Za-z0-9_]*\s+)?)?(?:mut\s+)?self(?:\s*:.*)?", parameter, re.S):
        return "self"
    pattern = _split(parameter, ":")[0].strip()
    pattern = re.sub(r"^(?:mut|ref)\s+", "", pattern)
    return pattern if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", pattern) else ""


def enclosing_impl(recipe, program: str, start: int) -> tuple[str, str] | None:
    """(kind, header) of the impl block that directly encloses the item at ``start``; None for any other scope."""

    tokens = recipe.code(recipe.tokens(program))
    opened = []
    for index, token in enumerate(tokens):
        if token.start >= start:
            break
        if token.kind == "punct" and token.text in "([{":
            opened.append(index)
        elif token.kind == "punct" and token.text in ")]}" and opened:
            opened.pop()
    braces = [index for index in opened if tokens[index].text == "{"]
    if not braces:
        return None
    brace, first, depth = braces[-1], braces[-1] - 1, 0
    while first >= 0:
        token = tokens[first]
        if token.kind == "punct":
            if token.text in ")]":
                depth += 1
            elif token.text in "([":
                depth -= 1
            elif token.text in ";{}" and depth == 0:
                break
        first -= 1
    head = first + 1
    while head < brace and tokens[head].text == "#":       # attributes on the block
        head += 1
        if head < brace and tokens[head].text == "!":
            head += 1
        depth = 0
        while head < brace:
            if tokens[head].text == "[":
                depth += 1
            elif tokens[head].text == "]":
                depth -= 1
                if depth == 0:
                    head += 1
                    break
            head += 1
    words = [token.text for token in tokens[head:brace]]
    lead = [word for word in words[:3] if word in ("unsafe", "default", "impl")]
    if "impl" not in lead:
        return None
    angle, kind = 0, "inherent"
    for position, token in enumerate(tokens[head:brace]):
        following = words[position + 1] if position + 1 < len(words) else ""
        if token.text == "<":
            angle += 1
        elif token.text == ">" and position and words[position - 1] not in ("-", "="):
            angle -= 1
        elif token.kind == "ident" and token.text == "where" and angle == 0:
            break
        elif token.kind == "ident" and token.text == "for" and angle == 0 and following != "<":
            kind = "trait"
    return kind, " ".join(program[tokens[head].start:tokens[brace].start].split())


def _targets(directory: Path, only: str | None = None) -> list[dict]:
    """Every presented label with the binding preparation already verified for it."""

    train = json.loads((directory / "train.json").read_text())
    targets, records = [], {}
    for row in train["objects"]:
        label = f"{row['name']}_{row['level']}"
        if only is not None and label != only:
            continue
        if row["name"] not in records:
            records[row["name"]] = json.loads((directory / "records" / f"{row['name']}.json").read_text())
        record = records[row["name"]]
        cargo = record.get("cargo")
        if not isinstance(cargo, dict):
            raise PreparationError(f"{label}: the record has no Cargo source binding")
        bound = cargo["level_bindings"][row["level"]]
        binding = bound["binding"]
        sites = binding.get("dwarf_sites") or []
        if binding.get("status") != "verified" or len(sites) != 1 or binding.get("entry") != row["entry"]:
            raise PreparationError(f"{label}: the prepared binding is not one verified definition at the label entry")
        unstripped = Path(str(row["module"]) + ".unstripped")
        if not unstripped.is_file():
            raise PreparationError(f"{label}: no unstripped twin at {unstripped}")
        program = record.get("program") or ""
        if program[bound["start"]:bound["end"]] != bound["original"]:
            raise PreparationError(f"{label}: the record's source file does not hold the bound definition")
        targets.append(dict(label=label, function=row["name"], level=row["level"], entry=int(row["entry"]),
                            elf=str(row["module"]), unstripped=str(unstripped), die=int(sites[0]["die"]),
                            crate=str(bound["package"]), signature=str(bound["signature"]), program=program,
                            start=int(bound["start"])))
    if only is not None and not targets:
        raise PreparationError(f"{only}: not a label of this training set")
    return targets


def _read_types(targets: list[dict]) -> dict[str, dict]:
    """One helper run per unstripped ELF, with the image's pyelftools interpreter."""

    interpreter = os.environ.get("OXIDIZER_EVAL_PYTHON")
    if not interpreter:
        raise PreparationError("OXIDIZER_EVAL_PYTHON names no interpreter: run inside the toolchain image")
    helper = Path(__file__).with_name("declared_dwarf.py")
    by_elf: dict[str, list[dict]] = {}
    for target in targets:
        by_elf.setdefault(target["unstripped"], []).append(
            {key: target[key] for key in ("label", "die", "entry", "crate")})

    def run(item):
        elf, functions = item
        done = subprocess.run([interpreter, str(helper)], input=json.dumps(dict(elf=elf, functions=functions)),
                              capture_output=True, text=True, timeout=1800)
        if done.returncode:
            raise PreparationError(f"{elf}: the debug-information reader failed: {done.stderr[-1500:]}")
        return json.loads(done.stdout)

    answers: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(by_elf))) as pool:
        for answer in pool.map(run, sorted(by_elf.items())):
            answers.update(answer)
    return answers


def _document(recipe, target: dict, answer: dict) -> tuple[dict, dict]:
    """One label's document and what the receipt says of it."""

    entry = target["entry"]
    written, result_text = signature_parts(target["signature"])
    listed = answer["parameters"]
    aligned = len(written) == len(listed)
    rows: list[list] = [["declared_signature", [entry, target["signature"]]]]
    impl = enclosing_impl(recipe, target["program"], target["start"])
    if impl is not None:
        rows.append(["declared_impl", [entry, impl[0], impl[1]]])
    for index, parameter in enumerate(listed):
        text = written[index] if aligned else ""
        rows.append(["declared_param", [entry, index, parameter["name"] or binding_name(text), parameter["type"], text]])
    if answer["result"] is not None:
        rows.append(["declared_result", [entry, answer["result"], result_text]])
    rows.extend(answer["rows"])
    check_rows(rows, entry=entry, where=target["label"])
    document = dict(schema=SCHEMA, label=target["label"], function=target["function"], level=target["level"],
                    entry=entry, elf=target["elf"], unstripped=target["unstripped"], die=target["die"],
                    crate=target["crate"], rows=rows)
    counts: dict[str, int] = {}
    for relation, _values in rows:
        counts[relation] = counts.get(relation, 0) + 1
    notes = []
    if not aligned:
        notes.append(f"the source writes {len(written)} parameter(s) and the debug information lists {len(listed)}")
    if bool(result_text) != (answer["result"] is not None):
        notes.append("the written return type and the debug information's result differ in presence")
    return document, dict(rows=len(rows), relations=counts, impl=impl[0] if impl else None, notes=notes)


def build(directory: Path, only: str | None = None) -> tuple[dict[str, dict], dict]:
    """Every label's document, and the receipt; raises naming every label that cannot be read."""

    from ..compiler_probe import corpus_recipe

    targets = _targets(directory, only)
    answers = _read_types(targets)
    failures = [f"{t['label']}: {answers.get(t['label'], {}).get('error', 'no answer')}" for t in targets
                if "error" in answers.get(t["label"], {"error": "no answer"})]
    if failures:
        raise PreparationError("the declared interface cannot be read for " + "; ".join(failures))
    recipe = corpus_recipe()
    documents, per_label = {}, {}
    for target in targets:
        documents[target["label"]], per_label[target["label"]] = _document(recipe, target, answers[target["label"]])
    totals: dict[str, int] = {}
    for item in per_label.values():
        for relation, count in item["relations"].items():
            totals[relation] = totals.get(relation, 0) + count
    receipt = dict(schema="rlcrafter.declared-preparation.v1", document_schema=SCHEMA, directory=DIRECTORY,
                   labels=len(documents), functions=len({t["function"] for t in targets}),
                   binaries=len({t["unstripped"] for t in targets}), rows=sum(i["rows"] for i in per_label.values()),
                   relations=dict(sorted(totals.items())),
                   in_impl=sum(i["impl"] is not None for i in per_label.values()),
                   noted={label: item["notes"] for label, item in per_label.items() if item["notes"]},
                   per_label={label: dict(rows=item["rows"]) for label, item in per_label.items()},
                   scope="source signature, enclosing impl header, and type definitions with layout from the "
                         "unstripped twin's debug information; no body, callee name, symbol or test",
                   existing_inputs_unchanged=True)
    return documents, receipt


def write(directory: Path, documents: dict[str, dict], receipt: dict) -> None:
    """All documents or none: a staging directory renamed into place; an existing one is refused."""

    destination, staging = directory / DIRECTORY, directory / f".{DIRECTORY}.staging-{os.getpid()}"
    if destination.exists() or (directory / RECEIPT).exists():
        raise PreparationError(f"{destination} or its receipt already exists; declared interfaces are written once")
    staging.mkdir()
    for label, document in documents.items():
        (staging / f"{label}.json").write_text(json.dumps(document, indent=1) + "\n")
    os.replace(staging, destination)
    (directory / RECEIPT).write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("prepared", type=Path)
    parser.add_argument("--show", metavar="LABEL", help="print one label's document and write nothing")
    args = parser.parse_args()
    try:
        if args.show:
            documents, _receipt = build(args.prepared.resolve(), args.show)
            print(json.dumps(documents[args.show], indent=1))
            return
        from ..training_isolation import require_training_runtime
        require_training_runtime()
        documents, receipt = build(args.prepared.resolve())
        write(args.prepared.resolve(), documents, receipt)
        print(json.dumps({key: value for key, value in receipt.items() if key != "per_label"}, indent=2))
    except PreparationError as error:
        print(json.dumps(dict(error=str(error))), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
