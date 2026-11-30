"""OpenAPI fragment specific to the desktop surface: tray attention, one-shot SPA preferences, workspace browsing.

The ``AttentionHub`` / ``UIPrefs`` / ``WorkspaceManager`` behind these endpoints
all know desktop concepts (pystray / pywebview / Windows drive letters), so a
server-side container has none of them.

This fragment references no surface-specific schema -- only the shared
``#/components/responses/Error``.
"""

from __future__ import annotations

from typing import Any

# ``code`` is set only for a recorded upload; other errors carry just ``error``.
_UPLOAD_ERROR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "error": {"type": "string"},
        "code": {"type": "string", "enum": ["upload_changed", "upload_missing", "upload_too_large"]},
    },
}

DESKTOP_PATHS: dict[str, Any] = {
    "/ui/attention": {
        "post": {
            "summary": "Flash tray icon / native window when chat completes in background",
            "operationId": "requestAttention",
            "responses": {
                "200": {"description": "Attention cue dispatched (best-effort)"},
            },
        },
    },
    "/ui/prefs/survey": {
        "get": {
            "summary": "Survey flag kept for older clients; the current UI does not call it",
            "operationId": "getSurveyPref",
            "responses": {
                "200": {"description": "Survey flag state"},
            },
        },
        "post": {
            "summary": "Set the survey flag kept for older clients",
            "operationId": "setSurveyPref",
            "responses": {
                "200": {"description": "Survey flag persisted"},
            },
        },
    },
    "/workspace/places": {
        "get": {
            "summary": "List quick-access paths and drives for path picker",
            "operationId": "listWorkspaceRoots",
            "responses": {
                "200": {"description": "Roots and drives"},
            },
        },
    },
    "/workspace/browse": {
        "get": {
            "summary": "Browse directories for workspace selection",
            "operationId": "browseWorkspace",
            "parameters": [
                {
                    "name": "path",
                    "in": "query",
                    "schema": {"type": "string"},
                },
                {
                    "name": "kind",
                    "in": "query",
                    "schema": {"type": "string", "enum": ["directory", "file", "all"], "default": "directory"},
                },
                {
                    "name": "q",
                    "in": "query",
                    "schema": {"type": "string"},
                },
            ],
            "responses": {
                "200": {"description": "Directory listing"},
                "400": {"$ref": "#/components/responses/Error"},
            },
        },
    },
    "/workspace/cwd": {
        "get": {
            "summary": "Get the server's current working directory",
            "operationId": "getCwd",
            "responses": {
                "200": {"description": 'CWD string (e.g. {"cwd": "/home/user"})'},
            },
        },
    },
    "/workspace/file": {
        "get": {
            "summary": "Read one file as base64 for preview, authorized by a server-side record",
            "operationId": "readWorkspaceFile",
            "parameters": [
                {"name": "path", "in": "query", "required": True, "schema": {"type": "string"}},
                {"name": "session_id", "in": "query", "required": False, "schema": {"type": "string"}},
                {"name": "root", "in": "query", "required": False, "schema": {"type": "string"}},
            ],
            "responses": {
                "200": {"description": "File contents ({name, data (base64), path})"},
                "400": {"$ref": "#/components/responses/Error"},
                "403": {"$ref": "#/components/responses/Error"},
                "404": {
                    "description": (
                        "File not found. For a recorded upload whose file is gone "
                        'the body carries "code": "upload_missing".'
                    ),
                    "content": {"application/json": {"schema": _UPLOAD_ERROR_SCHEMA}},
                },
                "413": {
                    "description": (
                        "A recorded upload larger than the 30 MiB serving ceiling "
                        '(body: {"error": ..., "code": "upload_too_large"}).'
                    ),
                    "content": {"application/json": {"schema": _UPLOAD_ERROR_SCHEMA}},
                },
                "409": {
                    "description": (
                        "A recorded upload whose bytes no longer match the sha256/size in the upload ledger "
                        '(body: {"error": ..., "code": "upload_changed"}).'
                    ),
                    "content": {"application/json": {"schema": _UPLOAD_ERROR_SCHEMA}},
                },
            },
        },
    },
    "/workspace/reveal": {
        "post": {
            "summary": "Reveal a path in the OS file manager",
            "operationId": "revealWorkspacePath",
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["path"],
                            "properties": {
                                "path": {
                                    "type": "string",
                                    "description": "Absolute or resolvable filesystem path to select/open",
                                },
                            },
                        }
                    }
                },
            },
            "responses": {
                "200": {"description": "File manager launched ({path, ok})"},
                "400": {"$ref": "#/components/responses/Error"},
                "404": {"$ref": "#/components/responses/Error"},
            },
        },
    },
}
