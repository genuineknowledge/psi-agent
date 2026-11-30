"""The hook example both READMEs recommend must run as printed.

Why this exists: the example is the one piece of README code a reader copies
verbatim into ``systems/system.py``, so a name it uses but does not define must
fail here, not on the reader's first turn. A working ``turn_context_builder`` in
``examples/a-all-hooks/systems/system.py`` says nothing about the one
recommended here.

So this test executes the README block itself rather than checking it for
wording. It compiles the snippet in an empty namespace and drives each hook
coroutine to completion, which is what makes an undefined name fail here — a
missing import inside a function body is invisible until the function is called.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
READMES = ("README.md", "README_en.md")

# The snippet is identified by the hook it is teaching, not by position, so
# reordering the README sections does not silently select another block.
_SELECTOR = "async def turn_context_builder"


def _hook_example(filename: str) -> str:
    text = (REPO / filename).read_text(encoding="utf-8")
    blocks = [block for block in re.findall(r"```python\n(.*?)```", text, re.S) if _SELECTOR in block]
    assert len(blocks) == 1, f"{filename}: expected exactly one hook example, found {len(blocks)}"
    return blocks[0]


def _run(coro: Any) -> Any:
    """Drive a coroutine without an event loop: these hooks never await."""
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    raise AssertionError("the README hooks must not await anything the reader has to provide")


@pytest.mark.parametrize("filename", READMES)
def test_the_recommended_hook_example_executes(filename: str) -> None:
    """Compile and call every hook in the block; an undefined name fails here."""
    namespace: dict[str, Any] = {}
    exec(compile(_hook_example(filename), filename, "exec"), namespace)

    prompt = _run(namespace["system_prompt_builder"]())
    assert isinstance(prompt, str) and prompt, "system_prompt_builder must return a non-empty string"

    assert _run(namespace["system_prompt_rebuild_checker"]()) is False

    # The kernel treats a non-string or empty return as "no block this turn", so
    # an example that returns one would be teaching a silently dead hook.
    block = _run(namespace["turn_context_builder"]())
    assert isinstance(block, str) and block.strip(), "turn_context_builder must return a non-empty string"


def test_both_readmes_teach_the_same_example_structure() -> None:
    """The zh and en snippets must teach the same code.

    Prose differs by design — docstrings are translated and the volatile block
    renders a localised label — so comparing source text would fail on a correct
    pair. What has to match is the structure a reader copies: the same imports
    and the same hooks, in the same order.
    """
    shapes: list[list[str]] = []
    for name in READMES:
        shape: list[str] = []
        for node in ast.parse(_hook_example(name)).body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                shape.append(ast.unparse(node))
            elif isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                shape.append(f"{node.name}()")
            else:
                shape.append(type(node).__name__)
        shapes.append(shape)
    assert shapes[0] == shapes[1], f"hook examples have diverged: {shapes[0]} vs {shapes[1]}"
