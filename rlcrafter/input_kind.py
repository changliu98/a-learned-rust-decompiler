"""The input language is fixed: stripped x86-64 ELF read by the Capstone reader.

The names below are what the package reads about it: the default rule directory
(the package directory the stage interfaces are resolved against), which relations
name a function and an instruction, and whether the unnamed base stage is somewhere
a worker can stage into.
"""

from pathlib import Path


_ROOT = Path(__file__).resolve().parent
STEP_DIRECTORY = _ROOT / "steps"
# Input loaders are independent rule-log entries, separate from relation stages.
READER_SOURCE = "readers.dl"
FRONTEND_DIRECTORY = _ROOT / "asm"
FUNCTION_RELATION = "asm_function"
INSTRUCTION_RELATION = "asm_instruction"
SOURCE_LANGUAGE = "assembly"
# Whether the unnamed base stage is somewhere a worker can stage into.  In the
# assembly set every declared input is some substep's declared output, so a
# clause filed under "base" could read only the reader's facts and no substep
# could read what it derives: a helper staged there is a dead end, which two
# workers of elf-humaneval-8-preflight walked into on 2026-09-23.
BASE_STAGE = False
