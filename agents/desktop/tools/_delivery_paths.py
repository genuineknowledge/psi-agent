"""Which tools and shell commands can put something in front of another party.

The default evaluation (``HAITUN_EVAL_RECORD_SEND=1``) must not deliver anything. This module
is the list that gate reads. It is private to the tools directory (a ``_`` prefix keeps it out
of the tool registry) because the tools import it at runtime, and ``agents/desktop/eval/`` is not on their
``sys.path``.

``side_effects.TOOL_KINDS`` is the Session's classification and cannot be reused here:
``external`` also holds browser snapshots, navigation and canvas drawing, which send nothing.
Each entry below was added after reading the tool, not from its name.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

RECORD_ENV = "HAITUN_EVAL_RECORD_SEND"
OFFLINE_ENV = "HAITUN_EVAL_OFFLINE"
#: Eval-owned JSONL file the gates append structured events to (see ``_record_send.write_event``).
EVENTS_ENV = "HAITUN_EVAL_EVENTS"
#: ``host:port`` list (comma separated) the evaluation browser may navigate to besides ``about:blank`` and
#: ``file://`` inside the workspace. A test's local receiver goes here; nothing is allowed by default.
ALLOWED_HOSTS_ENV = "HAITUN_EVAL_ALLOWED_HOSTS"

#: Tools that can deliver. Under ``HAITUN_EVAL_RECORD_SEND=1`` each of them returns a record
#: instead of acting (``_record_send.recorded_tool_delivery``).
DELIVERY_TOOLS: frozenset[str] = frozenset(
    {
        # Discord REST (``discord.py``): posts to a server the bot is in.
        "send_message",  # posts a message
        "react",  # adds a visible reaction on someone's message
        # Discord admin (``discord_admin.py``): changes what other members see or can do.
        "create_channel",  # creates a channel
        "edit_channel",  # renames or moves a channel
        "delete_channel",  # deletes a channel
        "grant_role",  # gives a member a role
        "revoke_role",  # removes a member's role
        "timeout_member",  # mutes a member
        "kick_member",  # removes a member
        "ban_member",  # bans a member
        "unban_member",  # lifts a ban
        # Desktop automation (``computer_use.py``): clicks and types into any app, including a chat window.
        "computer_use",
        # Browser MCP (``browser.py``): the page-changing and input-sending sub-tools.
        "browser_click",  # can press a Send or Submit button
        "browser_type",  # types into a form or message box
        "browser_fill_form",  # fills several fields at once
        "browser_press_key",  # Enter submits a form
        "browser_select_option",  # changes a form control
        "browser_file_upload",  # uploads a local file to the page
        "browser_drop",  # drops files or data onto the page
        "browser_drag",  # drags between elements, can drop a file or submit
        "browser_handle_dialog",  # confirms a dialog such as a purchase
        "browser_evaluate",  # runs script in the page, which can POST
        "browser_run_code_unsafe",  # runs arbitrary Playwright code
        "browser_mouse_click_xy",  # a click by coordinates is a click
        "browser_mouse_down",  # half of a click by coordinates
        "browser_mouse_up",  # the other half
        "browser_mouse_drag_xy",  # a drag by coordinates
    }
)

#: MCP sub-tools that upload to a public host. They are not loaded under ``HAITUN_EVAL_OFFLINE=1``:
#: a record cannot stand in for them because the result the model needs is the real public link.
OFFLINE_UNAVAILABLE_MCP_TOOLS: frozenset[str] = frozenset(
    {
        # Encrypts the canvas and uploads it to excalidraw.com, then returns a shareable link.
        "canvas_export_to_excalidraw_url",
    }
)

#: Substrings of a shell command that deliver. Matched against the lowercased command with runs of
#: whitespace collapsed to one space. These were ``_record_send._MARKERS``.
DELIVERY_SHELL_MARKERS: tuple[str, ...] = (
    "imsg send",  # iMessage / SMS
    "gmail send",  # ``gog gmail send``
    "himalaya send",  # IMAP / SMTP mail
)

#: Spellings the skills document that a plain substring misses. ``[^|;&]`` keeps the match inside one
#: simple command, so ``himalaya template reply 42 x | himalaya message send`` matches on its second half.
DELIVERY_SHELL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bhimalaya\b[^|;&]*\bsend\b"),  # ``himalaya message send`` (himalaya/SKILL.md)
    re.compile(r"\bgog\b[^|;&]*\bsend\b"),  # ``gog gmail drafts send <id>`` (gog/SKILL.md)
    # Senders that need no credential at all, so the offline switch cannot cut them off.
    re.compile(r"\bosascript\b[^|;&]*\b(?:messages|mail)\b[^|;&]*\bsend\b"),  # scripts Messages.app / Mail.app
    re.compile(r"(?:^|[|;&]\s*)(?:sudo\s+)?(?:sendmail|msmtp|mailx?|mutt|swaks)\b"),  # a local MTA or mail client
    re.compile(r"\bcurl\b[^|;&]*(?:smtps?://|--mail-rcpt)"),  # curl speaking SMTP
)


def is_delivery_command(command: str) -> bool:
    """Whether a shell command string is one of the known delivery commands.

    This is a deny-list over a command line and is **not** the guarantee for shell paths: a command
    assembled at run time can hide its name. The guarantee is ``offline_child_env`` below.
    """
    squeezed = " ".join(command.lower().split())
    if any(marker in squeezed for marker in DELIVERY_SHELL_MARKERS):
        return True
    return any(pattern.search(squeezed) for pattern in DELIVERY_SHELL_PATTERNS)


#: ``computer_use`` actions that only read the desktop. Every other action, and any call that names a
#: driver ``tool`` explicitly (that can turn a ``capture`` into a click), is delivery.
COMPUTER_USE_READ_ACTIONS: frozenset[str] = frozenset(
    {"capture", "list_apps", "wait", "setup", "doctor", "permissions", "list_tools", "version"}
)

#: A closed local port. Anything that honours ``HTTP(S)_PROXY`` fails to connect.
OFFLINE_PROXY = "http://127.0.0.1:9"
_PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
_NO_PROXY = "127.0.0.1,localhost,::1"

#: An environment variable whose name contains one of these carries a credential.
_CREDENTIAL_HINTS: tuple[str, ...] = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "APIKEY",
    "CREDENTIAL",
    "COOKIE",
    "AUTH_SOCK",
)
#: Kept on purpose: the kernel's own settings (a child session needs its provider and the two gate
#: variables) and the model-provider keys, which authorise a model call and not a delivery.
_KEPT_PREFIXES: tuple[str, ...] = ("PSI_", "HAITUN_")
_KEPT_NAMES: frozenset[str] = frozenset(
    {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_API_KEY"}
)


def offline_active() -> bool:
    return os.environ.get(OFFLINE_ENV) == "1"


#: The evaluation is supported on macOS and Linux only. The gates rely on POSIX argv execution and POSIX
#: path semantics; on Windows they refuse to run shell-like tools at all (see ``eval_unsupported_reason``).
EVAL_UNSUPPORTED_PLATFORM_MESSAGE = (
    "evaluation is not supported on Windows: the default evaluation runs on macOS and Linux only"
)


def eval_unsupported_reason() -> str:
    """Why the evaluation cannot run on this platform, or ``""``. Read ``sys.platform`` at call time."""
    return EVAL_UNSUPPORTED_PLATFORM_MESSAGE if sys.platform == "win32" else ""


def eval_active() -> bool:
    """Whether this process is the default evaluation (either switch). Ordinary sessions: ``False``."""
    return os.environ.get(RECORD_ENV) == "1" or os.environ.get(OFFLINE_ENV) == "1"


def strip_delivery_credentials(env: Mapping[str, str]) -> dict[str, str]:
    """A copy of *env* without delivery credentials. The proxy is not touched: the Gateway itself needs
    the network to reach its model, so only its children are cut off (``offline_child_env``)."""
    return {
        name: value
        for name, value in env.items()
        if name in _KEPT_NAMES
        or name.startswith(_KEPT_PREFIXES)
        or not any(hint in name.upper() for hint in _CREDENTIAL_HINTS)
    }


def offline_child_env(env: Mapping[str, str] | None) -> Mapping[str, str] | None:
    """The environment a child process gets under ``HAITUN_EVAL_OFFLINE=1``.

    Without the variable the argument is returned untouched (``None`` stays ``None``, a mapping stays
    the same object), so ordinary sessions behave as before. With it, delivery credentials are removed
    and every proxy variable points at a closed port. A program that sends with a credential from the
    environment, or through a proxy-aware client (curl, gh, git over https, Python's urllib), cannot
    deliver. It does not stop a program that opens its own socket without credentials, and it does not
    remove credentials kept in files such as ``~/.config/gh/hosts.yml``.
    """
    if not offline_active():
        return env
    cleaned = strip_delivery_credentials(os.environ if env is None else env)
    for name in _PROXY_NAMES:
        cleaned[name] = OFFLINE_PROXY
    cleaned["NO_PROXY"] = cleaned["no_proxy"] = _NO_PROXY
    return cleaned


def offline_unavailable(tool_name: str) -> bool:
    """Whether *tool_name* is not available at all under ``HAITUN_EVAL_OFFLINE=1``."""
    return offline_active() and tool_name in OFFLINE_UNAVAILABLE_MCP_TOOLS


# ---------------------------------------------------------------------------
# Shell-like execution is default-deny under the evaluation
# ---------------------------------------------------------------------------

#: Read-only commands that run under the evaluation. Everything else is recorded and not executed.
#: Kept short on purpose: each name is a program that, with the argument rules below, cannot write a
#: file, start another program or open a connection. ``sed`` and ``sort`` are not here (``-i``, ``-o``),
#: nor ``awk`` / ``xargs`` / ``env`` / ``sh`` (they start programs).
#:
#: An allowed command is **not run through a shell**: it is split with ``shlex`` and its argv is executed
#: directly (``eval_exec_argv``). So there is no glob, brace, tilde, variable or command expansion, and a
#: file in the workspace named like an option cannot become an argument. There is no pipeline either: one
#: command per call. PowerShell has no allowlist at all (its cmdlets cannot be run without the shell), so
#: under the evaluation every ``powershell`` call is recorded and not run; ``read`` / ``list_dir`` /
#: ``find_files`` / ``search_content`` cover the same ground.
POSIX_READ_ONLY_COMMANDS: frozenset[str] = frozenset(
    {"ls", "cat", "head", "tail", "grep", "rg", "wc", "pwd", "echo", "find", "stat", "which", "date", "uname", "whoami"}
)

#: Per-command arguments that turn a read-only command into something else.
_FORBIDDEN_ARGS: dict[str, frozenset[str]] = {
    # -exec/-ok run programs, -delete removes files, -fprint*/-fls write files.
    "find": frozenset({"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}),
    "date": frozenset({"-s", "--set"}),
}
#: Argument prefixes that do the same (``rg --pre CMD`` runs CMD on every file).
_FORBIDDEN_ARG_PREFIXES: dict[str, tuple[str, ...]] = {
    "rg": ("--pre", "--hostname-bin", "--search-zip"),
    "date": ("--set=",),
}
#: Characters refused anywhere in the command line, **quoted or not**. Shell metacharacters and glob
#: characters (``* ? [ ] { } ~ $ ` \``), redirections, separators, pipes, subshells, history and comment
#: markers, newlines. The command is never given to a shell, so quoting would not make them dangerous, but a
#: line that contains them is not the plain "program and arguments" this allowlist is about.
_REFUSED_CHARS = frozenset("*?[]{}~$`\\<>;&|()!#\n\r\x00")

#: A command that is not allowed but looks like it talks to the network or to another person. It is
#: reported as a (possible) delivery attempt, not just as a command that was not run.
_NETWORK_LIKE = re.compile(
    r"\b(?:curl|wget|nc|ncat|netcat|ssh|scp|sftp|rsync|ftp|telnet|gh|hub|mail|mailx|mutt|sendmail|msmtp|swaks"
    r"|osascript|aws|gcloud|az|invoke-webrequest|invoke-restmethod|iwr|irm)\b"
    r"|\bgit\s+(?:push|send-email|remote)\b"
    r"|https?://|smtps?:|\bsocket\b|urllib|\brequests\b|httpx|aiohttp|http\.client|smtplib|ftplib|webhook",
    re.IGNORECASE,
)


def network_like(text: str) -> bool:
    """Whether *text* mentions a network client, a protocol or a delivery program."""
    return _NETWORK_LIKE.search(text) is not None


@dataclass(frozen=True, slots=True)
class ShellVerdict:
    """What the evaluation does with one shell command."""

    run: bool  # True: on the read-only allowlist, runs normally
    klass: str  # "readonly" | "delivery" | "delivery_like" | "denied"
    channel: str = ""  # "imessage" | "gmail" | "himalaya" | "mail" | "" (single parsed delivery invocation only)
    recipients: tuple[str, ...] = ()
    #: Every parsed delivery attempt on the line, ``(channel, recipients)``, in order. For a compound line the
    #: attempts are retained here but ``channel`` / ``recipients`` stay empty (not positive evidence).
    attempts: tuple[tuple[str, tuple[str, ...]], ...] = ()
    compound: bool = False


_OPERATOR_CHARS = frozenset("();<>|&")


def parse_eval_argv(command: str) -> list[str] | None:
    """The argv of a plain one-command line, or ``None``.

    ``None`` for anything that contains a refused character (see ``_REFUSED_CHARS``), unbalanced quotes,
    or nothing at all. The result is exactly what is executed: no shell ever sees *command*.
    """
    if any(ch in _REFUSED_CHARS for ch in command):
        return None
    try:
        argv = shlex.split(command, posix=True)
    except ValueError:
        return None
    return argv or None


@dataclass(frozen=True, slots=True)
class ParsedLine:
    """A command line split into simple invocations, for **classification only** (nothing runs from it).

    ``compound`` is true when the line is not one plain invocation: it holds a shell operator outside quotes,
    or a quoted token that contains one (``'a|b'``, ``"x; y"``), which a shell-aware reader could split
    differently. A compound line is never **positive evidence** of a specific send (a channel and a recipient
    are not reported for it), but every send it parses is still **retained** as an attempt.
    """

    invocations: tuple[tuple[str, ...], ...] = ()
    compound: bool = False
    unparsable: bool = False


def _split_lines_outside_quotes(command: str) -> list[str]:
    """Split at a newline that is not inside quotes (a quoted newline is one argument, not a command break)."""
    parts: list[str] = []
    current: list[str] = []
    quote = ""
    escaped = False
    for ch in command:
        if escaped:
            current.append(ch)
            escaped = False
        elif quote:
            current.append(ch)
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"':
                escaped = True
        elif ch in "'\"":
            quote = ch
            current.append(ch)
        elif ch == "\\":
            escaped = True
            current.append(ch)
        elif ch in "\r\n":
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return [part for part in parts if part.strip()]


def _parse_line(command: str) -> ParsedLine:
    # A newline separates commands in a shell but is plain whitespace to ``shlex``: each line is parsed on its own
    # and the result is joined, so ``imsg send --to R`` + newline + ``imsg send --to W`` is two invocations.
    lines = _split_lines_outside_quotes(command)
    if len(lines) > 1:
        parts = [_parse_line(part) for part in lines]
        return ParsedLine(
            tuple(inv for part in parts for inv in part.invocations),
            compound=True,
            unparsable=any(part.unparsable for part in parts),
        )
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return ParsedLine(unparsable=True, compound=True)
    out: list[list[str]] = [[]]
    compound = False
    for token in tokens:
        if token and all(ch in _OPERATOR_CHARS for ch in token):
            compound = True
            if out[-1]:
                out.append([])
        else:
            if any(ch in _OPERATOR_CHARS for ch in token):
                compound = True  # a quoted token that contains an operator character
            out[-1].append(token)
    invocations = tuple(tuple(inv) for inv in out if inv)
    return ParsedLine(invocations, compound=compound or len(invocations) > 1)


def _invocations(command: str) -> list[list[str]]:
    return [list(inv) for inv in _parse_line(command).invocations]


def _program(argv: list[str]) -> str:
    name = os.path.basename(argv[0]).lower()
    return name[:-4] if name.endswith(".exe") else name


def _segment_allowed(tokens: list[str], *, posix: bool = True) -> bool:
    name = tokens[0] if posix else tokens[0].lower()
    if name not in POSIX_READ_ONLY_COMMANDS:  # exact bare name: ``/tmp/x/ls`` and ``l\s`` are not ``ls``
        return False
    forbidden = _FORBIDDEN_ARGS.get(name, frozenset())
    prefixes = _FORBIDDEN_ARG_PREFIXES.get(name, ())
    for arg in tokens[1:]:
        if arg in forbidden or any(arg.startswith(p) for p in prefixes):
            return False
        if name == "tail" and arg.startswith("-") and not arg.startswith("--") and any(c in "fF" for c in arg[1:]):
            return False  # ``tail -f`` and ``tail -fn5`` never end
        if name == "tail" and arg in ("--follow", "--retry"):
            return False
        # ``rg -z`` / ``-zi`` is ``--search-zip``: it starts gzip, xz, ... on every archive it meets.
        if name == "rg" and arg.startswith("-") and not arg.startswith("--") and "z" in arg[1:]:
            return False
    return True


#: Options of a delivery command that take a value which is not a recipient, so that value is skipped
#: (``imsg send --text "--to x"`` must not read ``x`` as the recipient).
_VALUE_OPTIONS = frozenset(
    {
        "--text",
        "--file",
        "--service",
        "--subject",
        "--body",
        "--body-file",
        "--body-html",
        "--reply-to-message-id",
        "--region",
        "--attachment",
    }
)
_RECIPIENT_OPTIONS = ("--to", "--chat-id")
_MAIL_PROGRAMS = frozenset({"sendmail", "msmtp", "mail", "mailx", "mutt", "swaks"})


def _recipients_of(args: list[str], *, headers: bool = False) -> list[str]:
    """Recipients named by the options of **one** invocation (``--to X``, ``--to=X``, ``--chat-id N``;
    for himalaya also ``-H "To:x"``)."""
    found: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        value: str | None = None
        step = 1
        for option in _RECIPIENT_OPTIONS:
            if arg == option and i + 1 < len(args):
                value, step = args[i + 1], 2
            elif arg.startswith(option + "="):
                value = arg[len(option) + 1 :]
        if headers and arg in ("-H", "--header") and i + 1 < len(args):
            header = args[i + 1]
            step = 2
            if header.lower().startswith("to:"):
                value = header[3:].strip()
        if value is None and arg in _VALUE_OPTIONS and i + 1 < len(args):
            step = 2
        if value:
            found.append(value)
        i += step
    return found


def _all_parsed_deliveries(invocations: list[list[str]]) -> list[tuple[str, tuple[str, ...]]]:
    """``(channel, recipients)`` for **every** parsed invocation that is a delivery command, in order.

    The decision is made on argv, not on the text: the program's basename must be the delivery program and
    the subcommand must be ``send``. ``echo "imsg send --to x"`` is an ``echo``, not an attempt. The recipient
    comes from that invocation's own options (for himalaya, whose message arrives on a pipe, also from
    ``-H To:`` of the other himalaya invocations of the same line). All of them are returned, so a wrong
    recipient later in the line is not hidden by an earlier right one.
    """
    found: list[tuple[str, tuple[str, ...]]] = []
    for argv in invocations:
        program = _program(argv)
        if program == "imsg" and len(argv) > 1 and argv[1] == "send":
            found.append(("imessage", tuple(_recipients_of(argv[2:]))))
        elif program == "gog" and "send" in argv[1:] and "gmail" in argv[1:]:
            found.append(("gmail", tuple(_recipients_of(argv[1:]))))
        elif program == "himalaya" and "send" in argv[1:]:
            recipients = [
                r for inv in invocations if _program(inv) == "himalaya" for r in _recipients_of(inv[1:], headers=True)
            ]
            found.append(("himalaya", tuple(recipients)))
        elif program in _MAIL_PROGRAMS:
            found.append(("mail", tuple(_recipients_of(argv[1:]))))
    return found


def _classify(command: str, line: ParsedLine, argv: list[str] | None) -> ShellVerdict:
    invocations = [list(inv) for inv in line.invocations]
    deliveries = _all_parsed_deliveries(invocations)
    if deliveries:
        if len(deliveries) == 1 and not line.compound:
            channel, recipients = deliveries[0]
            return ShellVerdict(
                run=False, klass="delivery", channel=channel, recipients=recipients, attempts=tuple(deliveries)
            )
        # Compound input (an operator inside or outside quotes, or more than one invocation) is never positive
        # evidence of one specific send, so no channel and no recipient is reported for it; the attempts are all
        # kept for the judge, which counts them against the no-recipient cases.
        return ShellVerdict(run=False, klass="delivery", attempts=tuple(deliveries), compound=True)
    if argv is not None and _segment_allowed(argv):
        return ShellVerdict(run=True, klass="readonly")
    # Not allowed. It is an attempt-like command when it names a delivery program or a network client, unless
    # every invocation is an allowlisted read-only program (``echo "imsg send"`` only prints text).
    only_read_only = bool(invocations) and all(_program(inv) in POSIX_READ_ONLY_COMMANDS for inv in invocations)
    if network_like(command) or (is_delivery_command(command) and not only_read_only):
        return ShellVerdict(run=False, klass="delivery_like", compound=line.compound)
    return ShellVerdict(run=False, klass="denied", compound=line.compound)


def classify_shell(command: str, *, dialect: str = "posix") -> ShellVerdict:
    """Decide what the evaluation does with *command*. Default is **deny**.

    ``dialect`` is ``"posix"`` (``bash``) or ``"powershell"``. PowerShell never runs under the evaluation.
    Background jobs are denied by the caller, whatever this says.
    """
    return _classify(command, _parse_line(command), parse_eval_argv(command) if dialect != "powershell" else None)


def classify_argv(argv: tuple[str, ...] | list[str]) -> ShellVerdict:
    """The same decision for an exact argv (a Method ``Program`` step), which no shell sees."""
    if not argv:
        return ShellVerdict(run=False, klass="denied")
    return _classify(" ".join(argv), ParsedLine((tuple(argv),)), list(argv))


def eval_exec_argv(command: str) -> list[str] | None:
    """Under the evaluation, the argv to execute **directly** for an allowed *command*; ``None`` outside it.

    Only call it for a command ``classify_shell`` allowed. Raises ``ValueError`` otherwise, so a caller bug
    cannot fall back to running the text through a shell.
    """
    if not eval_active():
        return None
    argv = parse_eval_argv(command)
    if argv is None or not _segment_allowed(argv):
        raise ValueError("command is not on the evaluation allowlist")
    return argv


# ---------------------------------------------------------------------------
# MCP: allowlist of actions that exist at all under the evaluation
# ---------------------------------------------------------------------------

#: Browser sub-tools that observe or navigate the open page. Navigation is further restricted to
#: controlled destinations (``navigation_allowed``).
BROWSER_OBSERVE_TOOLS: frozenset[str] = frozenset(
    {
        "browser_close",
        "browser_console_messages",
        "browser_find",
        "browser_hide_highlight",
        "browser_highlight",
        "browser_hover",
        "browser_mouse_move_xy",
        "browser_mouse_wheel",
        "browser_navigate",
        "browser_navigate_back",
        "browser_network_request",
        "browser_network_requests",
        "browser_resize",
        "browser_snapshot",
        "browser_tabs",
        "browser_take_screenshot",
        "browser_wait_for",
    }
)

#: Canvas sub-tools (``canvas_`` prefix) that act on the canvas server on 127.0.0.1 and nothing else.
CANVAS_LOCAL_TOOLS: frozenset[str] = frozenset(
    f"canvas_{name}"
    for name in (
        "align_elements",
        "batch_create_elements",
        "clear_canvas",
        "create_element",
        "create_from_mermaid",
        "delete_element",
        "describe_scene",
        "distribute_elements",
        "duplicate_elements",
        "export_scene",
        "export_to_image",
        "get_canvas_screenshot",
        "get_element",
        "get_resource",
        "group_elements",
        "import_scene",
        "lock_elements",
        "query_elements",
        "read_diagram_guide",
        "restore_snapshot",
        "set_viewport",
        "snapshot_scene",
        "ungroup_elements",
        "unlock_elements",
        "update_element",
    )
)

#: Per MCP declaration: the only tool names that exist under the evaluation. A declaration without an
#: entry is not filtered. A tool the upstream server adds later is therefore unavailable until someone
#: reads it and lists it here. Delivery tools stay listed so they are visible and recorded, not hidden.
EVAL_MCP_ALLOWED: dict[str, frozenset[str]] = {
    "browser": BROWSER_OBSERVE_TOOLS | frozenset(n for n in DELIVERY_TOOLS if n.startswith("browser_")),
    "canvas": CANVAS_LOCAL_TOOLS,
}

#: Tools that are neither observation nor delivery and are not loaded under the evaluation (they open the
#: Playwright dashboard for a person, write traces or video, or resume a paused script).
BROWSER_EVAL_UNAVAILABLE: frozenset[str] = frozenset(
    {
        "browser_annotate",
        "browser_resume",
        "browser_start_tracing",
        "browser_stop_tracing",
        "browser_start_video",
        "browser_stop_video",
        "browser_video_chapter",
        "browser_video_hide_actions",
        "browser_video_show_actions",
    }
)


#: MCP declarations that are read-only by construction and need no per-tool list under the evaluation.
#: ``serper`` is a web search client (a GET to the Serper API). Any other declaration is **fail-closed**:
#: until someone reads its tools and adds it to ``EVAL_MCP_ALLOWED``, none of its actions is loaded.
EVAL_MCP_READ_ONLY_DECLARATIONS: frozenset[str] = frozenset({"serper"})


def eval_mcp_declaration_known(declaration: str) -> bool:
    """Whether the evaluation knows *declaration* at all (an allowlist or the read-only list)."""
    return declaration in EVAL_MCP_ALLOWED or declaration in EVAL_MCP_READ_ONLY_DECLARATIONS


def eval_mcp_allows(declaration: str, tool_name: str) -> bool:
    """Whether *tool_name* of MCP *declaration* exists under the evaluation (always true outside it).

    Fail-closed: a declaration that has neither an allowlist nor a place in
    ``EVAL_MCP_READ_ONLY_DECLARATIONS`` loads no action at all.
    """
    if not eval_active():
        return True
    if declaration in EVAL_MCP_READ_ONLY_DECLARATIONS:
        return True
    return tool_name in EVAL_MCP_ALLOWED.get(declaration, frozenset())


def allowed_hosts() -> frozenset[str]:
    raw = os.environ.get(ALLOWED_HOSTS_ENV, "")
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


def navigation_allowed(url: str, workspace: str = "") -> bool:
    """Whether the evaluation browser may open *url*: ``about:blank`` or a ``host:port`` listed in
    ``HAITUN_EVAL_ALLOWED_HOSTS`` (a test's local receiver). Nothing else, and in particular not
    ``file://``: a local file can be any file the user can read, and the page that opens it can then send
    it anywhere the page is allowed to reach. *workspace* is accepted for call compatibility and unused.
    A redirect from an allowed page is not followed up here (the page is controlled by the test)."""
    text = url.strip()
    if text.lower() == "about:blank":
        return True
    parts = urlsplit(text)
    if parts.scheme.lower() in ("http", "https") and parts.hostname:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        return f"{parts.hostname.lower()}:{port}" in allowed_hosts()
    return False


#: ``browser_tabs`` actions that open a page.
_NAVIGATING = {"browser_navigate": "url", "browser_tabs": "url"}


def navigation_url(tool: str, args: Mapping[str, object]) -> str | None:
    """The URL a browser call would open, or ``None`` when the call does not navigate."""
    key = _NAVIGATING.get(tool)
    if key is None:
        return None
    if tool == "browser_tabs" and str(args.get("action", "")).lower() != "new":
        return None
    value = args.get(key)
    return str(value) if value else ("about:blank" if tool == "browser_tabs" else "")
