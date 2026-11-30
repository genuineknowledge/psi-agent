"""Desktop tool payload compatibility without supplier requests."""

from __future__ import annotations

import base64
import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import BaseModel

from psi_agent.gateway.desktop._cloud_tools import CloudToolError

TOOLS = Path(__file__).resolve().parents[3] / "agents" / "desktop" / "tools"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


#: Dependencies the loaded tool bare-imports. ``syspath_prepend`` below says *where
#: to look*; it cannot say *who owns the name*. If another test in the same pytest
#: process has already put a different ``_multimodal_env`` into ``sys.modules``,
#: ``_vision.py``'s bare import gets that copy instead of this pack's, and the
#: cloud-vision tests fail with ``AttributeError`` on ``vision_mode``.
#:
#: Loading the tool itself under ``_cloud_test_<name>`` already avoids the race for
#: *its* name; this covers what it imports underneath.
_PACK_LOCAL_DEPS = ("_multimodal_env",)


def load_tool(name: str, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(TOOLS))
    for dep in _PACK_LOCAL_DEPS:
        dep_path = TOOLS / f"{dep}.py"
        existing = getattr(sys.modules.get(dep), "__file__", None)
        if existing is not None and Path(existing) == dep_path:
            continue
        spec = importlib.util.spec_from_file_location(dep, dep_path)
        if spec is None or spec.loader is None:  # pragma: no cover - ships with the pack
            raise ImportError(f"cannot load {dep} from {TOOLS}")
        dep_module = importlib.util.module_from_spec(spec)
        # Bind before exec so a sibling importing it back finds this instance.
        monkeypatch.setitem(sys.modules, dep, dep_module)
        spec.loader.exec_module(dep_module)

    module = ModuleType(f"_cloud_test_{name}")
    module.__file__ = str(TOOLS / f"{name}.py")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    exec(compile((TOOLS / f"{name}.py").read_text(encoding="utf-8"), module.__file__, "exec"), module.__dict__)
    return module


class SearchRequest(BaseModel):
    q: str = "sample"
    num: str = "5"


@pytest.mark.anyio
async def test_search_maps_all_existing_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_tool("search", monkeypatch)
    monkeypatch.delenv("SEARCH_MODE", raising=False)
    monkeypatch.setenv("SERPER_API_KEY", "old-company-key-must-not-be-used")
    calls: list[tuple[str, dict[str, Any]]] = []

    async def post(_agent: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((path, payload))
        return {"organic": []}

    monkeypatch.setattr(module, "post_cloud_tool", post)
    for endpoint in module.SEARCH_ENDPOINTS:
        assert await module._fetch_json(f"https://google.serper.dev/{endpoint}", SearchRequest()) == {"organic": []}
    await module._fetch_json("https://scrape.serper.dev", SearchRequest())
    assert len(calls) == 13
    assert calls[-1][0] == "/search/v1/scrape"
    assert all(payload == {"q": "sample", "num": "5"} for _, payload in calls)
    assert (await module._fetch_json("https://evil.example/search", SearchRequest()))["error"] == "invalid_endpoint"
    assert len(calls) == 13


@pytest.mark.anyio
async def test_search_login_failure_is_readable(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_tool("search", monkeypatch)
    monkeypatch.setenv("SEARCH_MODE", "cloud")

    async def post(_agent: str, _path: str, _payload: dict[str, Any]) -> dict[str, Any]:
        raise CloudToolError("请先登录", status=401)

    monkeypatch.setattr(module, "post_cloud_tool", post)
    assert await module._fetch_json("https://google.serper.dev/search", SearchRequest()) == {
        "error": "unauthorized",
        "message": "请先登录",
    }


@pytest.mark.anyio
async def test_real_serper_guard_uses_marker_not_old_key(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_tool("search", monkeypatch)
    monkeypatch.setenv("SEARCH_MODE", "cloud")
    monkeypatch.setenv("SERPER_API_KEY", "old-company-key")
    module._install_lowlevel_decorator_shim()
    core = importlib.import_module("serper_mcp_server.core")
    server = importlib.import_module("serper_mcp_server.server")

    monkeypatch.setattr(core, "fetch_json", core.fetch_json)
    monkeypatch.setattr(core, "SERPER_API_KEY", core.SERPER_API_KEY)
    monkeypatch.setattr(server, "SERPER_API_KEY", server.SERPER_API_KEY)
    monkeypatch.delattr(core, "_desktop_direct_fetch_json", raising=False)

    async def post(_agent: str, _path: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert payload["q"] == "test"
        return {"organic": []}

    monkeypatch.setattr(module, "post_cloud_tool", post)
    try:
        assert module._sync_api_key() == "cloud-managed"
        assert core.SERPER_API_KEY == server.SERPER_API_KEY == "cloud-managed"
        result = await server.call_tool("google_search", {"q": "test"})
        assert '"organic": []' in result[0].text
    finally:
        delattr(core, "_desktop_direct_fetch_json")


@pytest.mark.anyio
async def test_cloud_vision_preserves_image_and_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = load_tool("_vision", monkeypatch)
    monkeypatch.setenv("VISION_MODE", "cloud")
    monkeypatch.setenv("MINIMAX_API_KEY", "old-company-key-must-not-be-used")
    monkeypatch.setenv("VISION_BASE_URL", "https://evil.example")
    image = tmp_path / "sample.png"
    image.write_bytes(b"test-image-content")
    calls: list[dict[str, Any]] = []

    async def post(_agent: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert path == "/llm/v1/chat/completions"
        calls.append(payload)
        return {"choices": [{"message": {"content": "red square"}}]}

    monkeypatch.setattr(module, "post_cloud_tool", post)
    result = await module.describe_image_impl(image_path=str(image), question="What is shown?")
    assert result.ok
    assert result.text == "red square"
    payload = calls[0]
    assert payload["model"] == "minimax-vision"
    assert payload["max_tokens"] == 1024
    content = payload["messages"][0]["content"]
    assert base64.b64decode(content[0]["image_url"]["url"].split(",", 1)[1]) == image.read_bytes()
    assert content[1] == {"type": "text", "text": "What is shown?"}


@pytest.mark.anyio
async def test_vision_cloud_error_does_not_fall_back(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = load_tool("_vision", monkeypatch)
    monkeypatch.setenv("VISION_MODE", "cloud")
    image = tmp_path / "sample.png"
    image.write_bytes(b"sample")

    async def post(_agent: str, _path: str, _payload: dict[str, Any]) -> dict[str, Any]:
        raise CloudToolError("请先登录", status=401)

    monkeypatch.setattr(module, "post_cloud_tool", post)
    result = await module.describe_image_impl(image_path=str(image), question="Describe")
    assert not result.ok
    assert result.message == "请先登录"
