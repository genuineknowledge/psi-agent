"""Runtime — the registry and lifecycle management of AI / Session / Router
instances.

The highest-level concepts this layer knows are the kernel ones (``session`` /
``ai`` / ``router`` / ``protocol`` / ``channel._core``): it knows how to spawn a
Session, how to resolve a Router's typed dependencies, and how to project JSONL
history into a structure the frontend can render. It does **not** know any
integration surface — no web interface, no chat channel, no desktop tray, no login.
Therefore ``git grep "from psi_agent.gateway" -- src/psi_agent/runtime/`` must
produce no output; that is the whole point of this package's existence.

The dependency in the opposite direction is allowed and expected: ``gateway``
assembles these managers and wires them to REST + the Web UI, and a product
surface may reuse ``SessionManager`` to spawn a separate Session per end user.
The direction is single — gateway → runtime, never back.

Naming: the resemblance to ``session/runtime_context.py`` is only superficial, and
the two do not shadow each other in the Python namespace (one is the top-level
package ``psi_agent.runtime``, the other a module under ``psi_agent.session``); all
4 ``runtime_context`` import sites in the repository are fully qualified as well.
"""
