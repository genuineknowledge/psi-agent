"""Hatch build hook: write SDIST-INVENTORY.txt into the finished sdist.

Why ``finalize`` and not ``initialize``: the sdist's member list does not exist
yet when ``initialize`` runs. In hatchling 1.33.0 (pinned in
packaging/build-constraints.txt) ``builders/plugin/interface.py:164-176`` calls every
hook's ``initialize()`` before the builder selects files, and ``sdist.py:193-208``
adds ``PKG-INFO`` only after the file walk, so no hook can see the final members
before the archive is written. ``finalize()`` runs after the archive is written and
before the path is handed to the frontend (the same ``interface.py`` block), so the
frontend receives the replaced file.

Only files the source tree tracks are kept: ``git ls-files`` in a checkout, the
inventory's list when building from an unpacked sdist, plus the configured build
artifacts and ``PKG-INFO``. Hatch itself packs every file on disk that no ignore
rule names, so without this filter any untracked local file would ship. A tree
with neither git nor an inventory (a forge tarball) is packed as hatch found it.

The work (hashing, safety checks, reproducible rewrite, re-verification) lives in
scripts/_inventory.py, which the check scripts also use. Both files are in the sdist.
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from typing import Any

# ``hatchling`` exists only in the isolated build environment ``uv build`` creates from
# packaging/build-constraints.txt, not in the project environment, so type checking
# cannot resolve a static import of it. Going through ``importlib`` keeps the base class
# opaque to the checker (no suppression, no second hatchling pin in uv.lock) and is the
# same module object hatch itself loads this file with.
_interface = importlib.import_module("hatchling.builders.hooks.plugin.interface")

# hatch's own default for reproducible builds (hatchling.builders.utils).
DEFAULT_EPOCH = 1580601600


class InventoryHook(_interface.BuildHookInterface):
    PLUGIN_NAME = "custom"

    def finalize(self, version: str, build_data: dict[str, Any], artifact_path: str) -> None:
        if self.target_name != "sdist":
            return
        root = Path(self.root)
        scripts = str(root / "scripts")
        sys.path.insert(0, scripts)
        try:
            inventory = importlib.import_module("_inventory")
            tracked_files = importlib.import_module("_tracked_files")
        finally:
            sys.path.remove(scripts)
        tracked = tracked_files.git_tracked_files(root)
        if tracked is None and (root / inventory.INVENTORY_NAME).is_file():
            tracked = inventory.listed_files(root)
        keep = None
        if tracked is not None:
            known = {*tracked, "PKG-INFO"}
            config = self.build_config

            def keep(rel: str) -> bool:
                return rel in known or config.path_is_artifact(rel)

        epoch = int(os.environ.get("SOURCE_DATE_EPOCH", DEFAULT_EPOCH))
        inventory.append_inventory(Path(artifact_path), epoch=epoch, keep=keep)
