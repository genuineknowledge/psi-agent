from __future__ import annotations

import sys
from pathlib import Path

TOOLS = Path(__file__).parents[3] / "agents" / "desktop" / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

# The Method skill's own package (``method.job_store`` and friends) is imported by name,
# the same way ``tools/run_method.py`` does it.
SKILL = Path(__file__).parents[3] / "agents" / "desktop" / "skills" / "method"
if str(SKILL) not in sys.path:
    sys.path.insert(0, str(SKILL))
