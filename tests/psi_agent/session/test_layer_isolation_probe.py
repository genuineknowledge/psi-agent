"""Private-module isolation when two content layers are loaded together.

``tool_registry``'s private-module scoping (``_tools_dir_on_sys_path`` plus
the stash/restore pair) assumes *one* tools dir is in scope at a time: a
dir's private modules are stashed out of ``sys.modules`` when its scope
ends and restored when it reopens.  Content layering (shared / team
/ user tool dirs all live at once) breaks that assumption, so these
probes pin down what happens today.

The layers are loaded by a deliberately minimal shell in this file whose
only job is "open both layers' import scopes, then exec them layer by
layer".  ``ToolRegistry`` itself is untouched: the point is to document the
hazard, not to model a fix.  Resolution is judged by reading a ``MARKER``
value back out of the exec'd tool module, never by inspecting
``sys.modules`` internals, so the probes stay valid across whatever fix
lands.
"""

from __future__ import annotations

import sys
import textwrap
import types
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path

import pytest

from psi_agent.session import tool_registry
from psi_agent.session.tool_layers import Layer, executing_tool_file, layers_open
from psi_agent.session.tool_registry import _tools_dir_on_sys_path

# ── the two-layer loading shell ───────────────────────────────────────────────


def _exec_layers_together(layer_dirs: list[Path]) -> dict[str, types.ModuleType]:
    """Open every layer at once through the kernel, then exec layer by layer.

    This is the shape content layering forces: while the user layer's
    files are exec'd, the shared layer is still in scope (that is what
    makes cross-layer derivation possible at all).  Contrast with loading
    one dir, closing its scope, then loading the next — the sequential case
    already covered by ``test_two_workspaces_bind_their_own_private_helper``.

    The shell holds no isolation logic of its own: it calls the kernel's
    ``layers_open`` and ``executing_tool_file`` and nothing else, so what these
    probes judge is ``tool_layers``' behaviour rather than a local reimplementation
    of it.  Priority follows the given order (ascending), which is only about
    ``tools`` last-wins; private-helper resolution ignores it in favour of the
    asking layer, and that is what the criteria here check.  Probes that care
    about collisions run in both layer orders, so a result cannot be an artefact
    of which dir happened to land at the front of ``sys.path``.

    Returns ``{"<layer>/<file stem>": module}`` for every exec'd tool file.
    """
    layers = [Layer(str(d.resolve()), d, priority) for priority, d in enumerate(layer_dirs)]
    modules: dict[str, types.ModuleType] = {}
    with ExitStack() as stack:
        for layer in layers:
            stack.enter_context(_tools_dir_on_sys_path(layer.tools_dir))
        stack.enter_context(layers_open(layers))
        for layer in layers:
            modules.update(_exec_layer_files(layer))
    return modules


def _ordered(shared: Path, user: Path, order: str) -> list[Path]:
    """The two layer dirs, in the requested load order."""
    return [shared, user] if order == "shared-first" else [user, shared]


BOTH_ORDERS = pytest.mark.parametrize("order", ["shared-first", "user-first"])


def _exec_layer_files(layer: Layer) -> dict[str, types.ModuleType]:
    """Compile + exec one layer's public tool files; caller owns the scope.

    Each file runs inside ``executing_tool_file``, which is what the kernel's
    own loader does per file — that is where the asking layer is pinned and the
    file's transient plain-name aliases are released.
    """
    out: dict[str, types.ModuleType] = {}
    name = layer.tools_dir.parent.name
    for py_file in sorted(layer.tools_dir.glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        module_name = f"psi_probe_{name}_{py_file.stem}"
        module = types.ModuleType(module_name)
        module.__file__ = str(py_file)
        sys.modules[module_name] = module
        with executing_tool_file(layer.layer_id):
            exec(compile(py_file.read_text(encoding="utf-8"), str(py_file), "exec"), module.__dict__)
        out[f"{name}/{py_file.stem}"] = module
    return out


# ── layer fixtures on disk ────────────────────────────────────────────────────


def _write_bare_layer(tools_dir: Path, marker: str) -> None:
    """A layer with a bare-name private helper and a tool that imports it."""
    tools_dir.mkdir(parents=True)
    (tools_dir / "_layer_helper.py").write_text(f"MARKER = {marker!r}\n", encoding="utf-8")
    (tools_dir / "probe.py").write_text(
        textwrap.dedent(
            """
            from _layer_helper import MARKER as SEEN
            """
        ),
        encoding="utf-8",
    )


def _write_dotted_layer(tools_dir: Path, marker: str) -> None:
    """A layer whose private helper lives in a dotted package (``_pkg.sub``).

    This is the shape a multi-module tool pack ships.
    """
    pkg = tools_dir / "_layer_pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "sub.py").write_text(f"MARKER = {marker!r}\n", encoding="utf-8")
    (tools_dir / "probe.py").write_text(
        textwrap.dedent(
            """
            from _layer_pkg.sub import MARKER as SEEN
            """
        ),
        encoding="utf-8",
    )


@pytest.fixture(autouse=True)
def _isolate_import_state() -> Iterator[None]:
    """Undo every global this probe touches, so probes cannot leak into each other.

    Teardown runs after the test body, so the side-effect probe can still
    observe residue before it is cleaned up.
    """
    path_before = list(sys.path)
    modules_before = dict(sys.modules)
    depth_before = dict(tool_registry._path_scope_depth)
    stash_before = dict(tool_registry._private_module_stash)
    try:
        yield
    finally:
        sys.path[:] = path_before
        for name in set(sys.modules) - set(modules_before):
            del sys.modules[name]
        sys.modules.update(modules_before)
        tool_registry._path_scope_depth.clear()
        tool_registry._path_scope_depth.update(depth_before)
        tool_registry._private_module_stash.clear()
        tool_registry._private_module_stash.update(stash_before)


# ── P1 / P2 — same-named private module in two layers ─────────────────────────


@BOTH_ORDERS
def test_p1_bare_name_helper_resolves_per_layer(tmp_path: Path, order: str) -> None:
    """P1: each layer's tool must bind its *own* bare-name private helper.

    Run in both layer orders: whichever dir sits earlier on ``sys.path`` must
    not decide the outcome, so a result that is an artefact of open order fails
    in one of the two orders.

    Without per-layer scoping there is one ``sys.modules['_layer_helper']`` slot,
    so one layer answers both lookups.  The shell opens the layers through
    ``layers_open``, and the kernel's hook gives each layer its own scoped name.
    """
    shared = tmp_path / "shared" / "tools"
    user = tmp_path / "user" / "tools"
    _write_bare_layer(shared, "LAYER-SHARED")
    _write_bare_layer(user, "LAYER-USER")

    modules = _exec_layers_together(_ordered(shared, user, order))

    assert modules["shared/probe"].SEEN == "LAYER-SHARED", "shared layer bound the user layer's private helper"
    assert modules["user/probe"].SEEN == "LAYER-USER", "user layer bound the shared layer's private helper"


@BOTH_ORDERS
def test_p2_dotted_helper_resolves_per_layer(tmp_path: Path, order: str) -> None:
    """P2: same as P1 but the private helper is a dotted package (``_pkg.sub``).

    Two things can break it: P1's collision, and a ``_stash_private_modules``
    that skips every name containing a dot, which leaves dotted submodules in
    ``sys.modules`` even on the sequential path.  The hook scopes the package per
    layer and the stash keys dotted names by their package dir.
    """
    shared = tmp_path / "shared" / "tools"
    user = tmp_path / "user" / "tools"
    _write_dotted_layer(shared, "LAYER-SHARED")
    _write_dotted_layer(user, "LAYER-USER")

    modules = _exec_layers_together(_ordered(shared, user, order))

    assert modules["shared/probe"].SEEN == "LAYER-SHARED", "shared layer bound the user layer's private package"
    assert modules["user/probe"].SEEN == "LAYER-USER", "user layer bound the shared layer's private package"


# ── P3 / P4 — a per-user-layer tool deriving from the shared layer ──────────


def test_p3_user_tool_imports_shared_bare_helper(tmp_path: Path) -> None:
    """P3: a per-user tool importing a shared-layer private helper works.

    The shared layer's own tools deliberately do *not* import the helper,
    so this only passes if the shared dir is genuinely in scope while the
    user layer is exec'd — not because ``sys.modules`` happened to be
    warm.
    """
    shared = tmp_path / "shared" / "tools"
    user = tmp_path / "user" / "tools"
    shared.mkdir(parents=True)
    (shared / "_shared_only.py").write_text("MARKER = 'FROM-SHARED'\n", encoding="utf-8")
    (shared / "probe.py").write_text("SEEN = 'shared-tool'\n", encoding="utf-8")
    user.mkdir(parents=True)
    (user / "probe.py").write_text(
        textwrap.dedent(
            """
            from _shared_only import MARKER as SEEN
            """
        ),
        encoding="utf-8",
    )

    modules = _exec_layers_together([shared, user])

    assert modules["user/probe"].SEEN == "FROM-SHARED"


def test_p4_user_tool_imports_shared_dotted_helper(tmp_path: Path) -> None:
    """P4: same derivation as P3, with the shared helper in a dotted package."""
    shared = tmp_path / "shared" / "tools"
    user = tmp_path / "user" / "tools"
    pkg = shared / "_shared_pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "sub.py").write_text("MARKER = 'FROM-SHARED-DOTTED'\n", encoding="utf-8")
    (shared / "probe.py").write_text("SEEN = 'shared-tool'\n", encoding="utf-8")
    user.mkdir(parents=True)
    (user / "probe.py").write_text(
        textwrap.dedent(
            """
            from _shared_pkg.sub import MARKER as SEEN
            """
        ),
        encoding="utf-8",
    )

    modules = _exec_layers_together([shared, user])

    assert modules["user/probe"].SEEN == "FROM-SHARED-DOTTED"


# ── side effects ──────────────────────────────────────────────────────────────


def test_layered_load_restores_sys_path_and_clears_bare_modules(tmp_path: Path) -> None:
    """``sys.path`` is restored and bare-name experiment modules do not linger."""
    shared = tmp_path / "shared" / "tools"
    user = tmp_path / "user" / "tools"
    _write_bare_layer(shared, "LAYER-SHARED")
    _write_bare_layer(user, "LAYER-USER")

    path_before = list(sys.path)
    _exec_layers_together([shared, user])

    assert sys.path == path_before
    leaked = _private_modules_under(tmp_path)
    assert leaked == [], f"bare-name private modules left in sys.modules: {leaked}"


def test_layered_load_clears_dotted_modules(tmp_path: Path) -> None:
    """Dotted private submodules must not survive the layered load either.

    A ``_stash_private_modules`` that skips every name containing a dot leaves
    ``_layer_pkg.sub`` in ``sys.modules`` after every scope closes — the residue
    that makes P2 leak.
    """
    shared = tmp_path / "shared" / "tools"
    user = tmp_path / "user" / "tools"
    _write_dotted_layer(shared, "LAYER-SHARED")
    _write_dotted_layer(user, "LAYER-USER")

    _exec_layers_together([shared, user])

    leaked = _private_modules_under(tmp_path)
    assert leaked == [], f"dotted private modules left in sys.modules: {leaked}"


def _private_modules_under(root: Path) -> list[str]:
    """Names of ``_``-prefixed ``sys.modules`` entries whose file is under *root*."""
    found: list[str] = []
    for name, mod in list(sys.modules.items()):
        if not name.startswith("_"):
            continue
        origin = getattr(mod, "__file__", None)
        if not origin:
            continue
        try:
            if root in Path(origin).resolve().parents:
                found.append(name)
        except OSError:
            continue
    return sorted(found)
