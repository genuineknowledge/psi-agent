r"""The named-pipe forms in the reference's transport table reach the program intact.

The table is in ``docs/reference.md``, section 传输协议 (Transports).

The table says what to type in cmd, PowerShell, Git Bash and YAML so that the
program receives ``\\.\pipe\psi-ai`` (two leading backslashes). The shell rows
were checked by hand on Windows; the YAML row is checked here, because
``psi-agent run`` parses it with PyYAML and a wrong form fails only at connect time.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
BS = "\\"
PIPE = BS * 2 + "." + BS + "pipe" + BS + "psi-ai"


def _table_row(label: str) -> str:
    text = (REPO / "docs" / "reference.md").read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if line.startswith(f"| {label}"))
    return row


@pytest.mark.parametrize("form", ["plain", "single", "double"])
def test_yaml_forms_parse_to_the_pipe_address(form: str) -> None:
    row = _table_row("YAML")
    plain = re.search(r"`session_socket: ([^`]+)`", row)
    double = re.search(r'`"([^`]+)"`', row)
    assert plain and double, row
    value = {
        "plain": plain.group(1),
        "single": f"'{plain.group(1)}'",
        "double": f'"{double.group(1)}"',
    }[form]
    assert yaml.safe_load(f"session_socket: {value}")["session_socket"] == PIPE


def test_unescaped_double_quotes_are_rejected() -> None:
    # Reverse control for the table's warning: the plain form inside double quotes is a YAML error.
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load(f'session_socket: "{PIPE}"')


def test_git_bash_row_doubles_every_backslash() -> None:
    row = _table_row("Git Bash")
    quoted = re.search(r"'([^']+)'", row)
    assert quoted, row
    # A POSIX shell turns each `\` inside single quotes into one `\` when MSYS
    # converts the argument; doubling every backslash is what survives.
    assert quoted.group(1) == PIPE.replace(BS, BS * 2)


@pytest.mark.parametrize("label", ["cmd", "PowerShell"])
def test_native_shell_rows_use_the_literal_address(label: str) -> None:
    assert PIPE in _table_row(label)
