"""A small stdio MCP server that keeps notes in memory. Run by the Session, not by hand."""

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

server = FastMCP("notes")
NOTES: dict[str, str] = {}


@server.tool(annotations=ToolAnnotations(idempotentHint=True, destructiveHint=False))
def add_note(title: str, body: str) -> str:
    """Save a note under a title, replacing any note with the same title."""
    NOTES[title] = body
    return f"saved {title!r}"


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def list_notes() -> list[str]:
    """Return the titles of all saved notes."""
    return sorted(NOTES)


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def read_note(title: str) -> str:
    """Return the body of one note."""
    if title not in NOTES:
        raise ValueError(f"no note titled {title!r}")
    return NOTES[title]


if __name__ == "__main__":
    server.run()
