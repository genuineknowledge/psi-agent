"""The shared OpenAPI fragments -- the endpoints every product surface
registers.

Cut out of the original ``_openapi.py`` verbatim, by path key, with no schema
changed. Surface-specific fragments live with their surface (for the desktop
surface, ``desktop/_openapi.py``).

A fragment belongs here only if more than one surface registers it; the test is
not only which concepts a piece of code knows about, but whether it actually has a
second consumer.
"""

from __future__ import annotations

from typing import Any

CORE_PATHS: dict[str, Any] = {
    "/ais": {
        "post": {
            "summary": "Create an AI backend",
            "operationId": "createAi",
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/AiCreateRequest"}}},
            },
            "responses": {
                "201": {
                    "description": "AI created",
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/AiInfo"}}},
                },
                "400": {"$ref": "#/components/responses/Error"},
                "404": {
                    "description": "``clone_from`` names an AI that does not exist.",
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
                },
                "500": {"$ref": "#/components/responses/Error"},
            },
        },
        "get": {
            "summary": "List all AI backends",
            "operationId": "listAis",
            "responses": {
                "200": {
                    "description": "List of AIs",
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "array",
                                "items": {"$ref": "#/components/schemas/AiInfo"},
                            }
                        }
                    },
                },
            },
        },
    },
    "/ais/{ai_id}": {
        "delete": {
            "summary": "Delete an AI backend",
            "operationId": "deleteAi",
            "parameters": [
                {
                    "name": "ai_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "responses": {
                "200": {
                    "description": "AI deleted",
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/DeleteResponse"}}},
                },
                "404": {"$ref": "#/components/responses/Error"},
                "500": {"$ref": "#/components/responses/Error"},
            },
        },
    },
    "/routers": {
        "post": {
            "summary": "Create and start a Router backend",
            "operationId": "createRouter",
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/RouterCreateRequest"}}},
            },
            "responses": {
                "201": {
                    "description": "Router created",
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/RouterInfo"}}},
                },
                "400": {"$ref": "#/components/responses/Error"},
                "404": {"$ref": "#/components/responses/Error"},
                "500": {"$ref": "#/components/responses/Error"},
                "503": {
                    "description": "This Gateway was started without a Router manager.",
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
                },
            },
        },
        "get": {
            "summary": "List all Router backends",
            "operationId": "listRouters",
            "responses": {
                "200": {
                    "description": "List of Routers",
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "array",
                                "items": {"$ref": "#/components/schemas/RouterInfo"},
                            }
                        }
                    },
                }
            },
        },
    },
    "/routers/{router_id}": {
        "delete": {
            "summary": "Stop and delete a Router backend",
            "operationId": "deleteRouter",
            "parameters": [
                {
                    "name": "router_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "responses": {
                "200": {
                    "description": "Router deleted",
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/DeleteResponse"}}},
                },
                "404": {"$ref": "#/components/responses/Error"},
                "409": {"$ref": "#/components/responses/Error"},
                "500": {"$ref": "#/components/responses/Error"},
                "503": {
                    "description": "This Gateway was started without a Router manager.",
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
                },
            },
        }
    },
    "/sessions": {
        "post": {
            "summary": "Create a Session",
            "operationId": "createSession",
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/SessionCreateRequest"}}},
            },
            "responses": {
                "201": {
                    "description": "Session created",
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/SessionInfo"}}},
                },
                "400": {"$ref": "#/components/responses/Error"},
                "404": {"$ref": "#/components/responses/Error"},
                "500": {"$ref": "#/components/responses/Error"},
            },
        },
        "get": {
            "summary": "List all Sessions",
            "operationId": "listSessions",
            "responses": {
                "200": {
                    "description": "List of Sessions",
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "array",
                                "items": {"$ref": "#/components/schemas/SessionInfo"},
                            }
                        }
                    },
                },
            },
        },
    },
    "/sessions/{session_id}": {
        "delete": {
            "summary": "Delete a Session",
            "operationId": "deleteSession",
            "parameters": [
                {
                    "name": "session_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "responses": {
                "200": {
                    "description": "Session deleted",
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/DeleteResponse"}}},
                },
                "404": {"$ref": "#/components/responses/Error"},
                "500": {"$ref": "#/components/responses/Error"},
            },
        },
    },
    "/sessions/{session_id}/relocate": {
        "post": {
            "summary": "Relocate a Session to a new workspace/agent (copy artifacts, delete old)",
            "operationId": "relocateSession",
            "parameters": [
                {
                    "name": "session_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["workspace"],
                            "properties": {
                                "workspace": {"type": "string"},
                                "agent": {"type": "string"},
                            },
                        }
                    }
                },
            },
            "responses": {
                "201": {
                    "description": "New Session after relocate",
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/SessionInfo"}}},
                },
                "400": {"$ref": "#/components/responses/Error"},
                "404": {"$ref": "#/components/responses/Error"},
                "500": {"$ref": "#/components/responses/Error"},
            },
        },
    },
    "/sessions/{session_id}/chat": {
        "post": {
            "summary": "Chat with a Session (SSE stream)",
            "operationId": "chat",
            "parameters": [
                {
                    "name": "session_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "requestBody": {
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "chunks": {
                                    "type": "string",
                                    "description": "JSON array of text and blob chunks",
                                },
                                "file": {
                                    "type": "string",
                                    "format": "binary",
                                },
                            },
                        },
                    },
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "chunks": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "type": {"type": "string"},
                                            "text": {"type": "string"},
                                            "name": {"type": "string"},
                                            "data": {"type": "string"},
                                        },
                                    },
                                },
                                "expected_recipients": {
                                    "type": "string",
                                    "description": "Receiver revision the caller believes is live "
                                    "(from GET /sessions/{id}/recipients). A mismatch is refused with "
                                    "409 recipients_changed before anything is forwarded",
                                },
                                "approve_recipients": {
                                    "type": "string",
                                    "description": "Revision the user was shown and approved. Stored "
                                    "only if it is still the live revision, then the turn is sent",
                                },
                            },
                        },
                    },
                },
            },
            "responses": {
                "200": {"description": "SSE stream of Chunk objects"},
                "400": {"$ref": "#/components/responses/Error"},
                "404": {"$ref": "#/components/responses/Error"},
                "409": {
                    "description": "recipients_changed: the session has history and the receivers that "
                    "would get it are not the approved ones (a missing approval counts as different). "
                    "Nothing was forwarded. Body: {error, code, revision, recipients, history_messages, backend}"
                },
            },
        },
    },
    "/sessions/{session_id}/history": {
        "get": {
            "summary": "Get session conversation history",
            "operationId": "getHistory",
            "parameters": [
                {
                    "name": "session_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "responses": {
                "200": {
                    "description": (
                        "Array of {role, text, kind?, sends?, reasoning?, tools?} messages; "
                        "assistant may include JSONL ``reasoning`` (thinking) and "
                        "``tools`` (structured tool_calls projection) for SPA process UI"
                    )
                },
                "404": {"$ref": "#/components/responses/Error"},
            },
        },
    },
    "/sessions/{session_id}/recipients": {
        "get": {
            "summary": "List who receives this session's conversation",
            "operationId": "getSessionRecipients",
            "parameters": [
                {
                    "name": "session_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                },
                {
                    "name": "backend_type",
                    "in": "query",
                    "required": False,
                    "description": "What-if: list the receivers as if the session were bound to this backend. "
                    "Must be given together with backend_id",
                    "schema": {"type": "string", "enum": ["ai", "router"]},
                },
                {
                    "name": "backend_id",
                    "in": "query",
                    "required": False,
                    "schema": {"type": "string"},
                },
            ],
            "responses": {
                "200": {
                    "description": (
                        "Object with recipients[] ({role: direct|selector|candidate|aggregator|fallback, "
                        "label, provider, model, host}), history_messages (row count of the session "
                        "history that a model switch would resend) and backend ({type, id, exists}: the "
                        "typed backend that was evaluated, exists=false when a session's bound AI or "
                        "Router is gone, i.e. its next turn is a re-bind), revision (hash of the ordered receiver "
                        "list) and approved ({revision, recipients} the user last approved, stored by the Gateway, "
                        "or null). ``host`` is the hostname of the AI's "
                        "base_url only; no key and no full URL are returned. Nested Routers are expanded"
                    )
                },
                "400": {"$ref": "#/components/responses/Error"},
                "404": {"$ref": "#/components/responses/Error"},
            },
        },
    },
    "/sessions/{session_id}/todos": {
        "get": {
            "summary": "Get session todo list (AppData todos/ with legacy dual-read)",
            "operationId": "getTodos",
            "parameters": [
                {
                    "name": "session_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "responses": {
                "200": {"description": ("Object with todos[] ({id, content, status}) and summary counts")},
                "404": {"$ref": "#/components/responses/Error"},
            },
        },
    },
    "/sessions/{session_id}/todo-segments": {
        "get": {
            "summary": "List todo sub-task segments (AppData *.segments.json, newest first)",
            "operationId": "listTodoSegments",
            "parameters": [
                {
                    "name": "session_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "responses": {
                "200": {"description": ("Array of {id, label, created_at, updated_at, closed_at, source, summary}")},
                "404": {"$ref": "#/components/responses/Error"},
            },
        },
    },
    "/sessions/{session_id}/todo-segments/{segment_id}": {
        "get": {
            "summary": "Get one todo segment including todos[]",
            "operationId": "getTodoSegment",
            "parameters": [
                {
                    "name": "session_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                },
                {
                    "name": "segment_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                },
            ],
            "responses": {
                "200": {"description": ("Object with id, label, todos[], summary, closed_at, …")},
                "404": {"$ref": "#/components/responses/Error"},
            },
        },
        "post": {
            "summary": "Set todo segment label (e.g. override it with the turn summary)",
            "operationId": "setTodoSegmentLabel",
            "parameters": [
                {
                    "name": "session_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                },
                {
                    "name": "segment_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                },
            ],
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["label"],
                            "properties": {"label": {"type": "string"}},
                        }
                    }
                },
            },
            "responses": {
                "200": {"description": "Updated segment including todos[]"},
                "400": {"$ref": "#/components/responses/Error"},
                "404": {"$ref": "#/components/responses/Error"},
            },
        },
    },
    "/titles": {
        "get": {
            "summary": "List all session titles",
            "operationId": "listTitles",
            "responses": {
                "200": {"description": "Map of session IDs to titles"},
            },
        },
        "post": {
            "summary": "Set a session title",
            "operationId": "setTitle",
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["id", "title"],
                            "properties": {
                                "id": {"type": "string"},
                                "title": {"type": "string"},
                            },
                        },
                    },
                },
            },
            "responses": {
                "200": {"description": "Title set"},
                "400": {"$ref": "#/components/responses/Error"},
                "500": {"$ref": "#/components/responses/Error"},
            },
        },
    },
    "/titles/generate": {
        "post": {
            "summary": "AI-generated session title",
            "operationId": "generateTitle",
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["id", "user_text", "assistant_text"],
                            "properties": {
                                "id": {"type": "string"},
                                "user_text": {"type": "string"},
                                "assistant_text": {"type": "string"},
                                "expected_recipients": {
                                    "type": "string",
                                    "description": (
                                        "Receiver revision the caller believes is live; the call is refused with "
                                        "409 recipients_changed unless the session's stored approval equals the "
                                        "live receivers"
                                    ),
                                },
                            },
                        },
                    },
                },
            },
            "responses": {
                "200": {"description": "Generated title"},
                "400": {"$ref": "#/components/responses/Error"},
                "404": {"$ref": "#/components/responses/Error"},
                "409": {"$ref": "#/components/responses/Error"},
                "500": {"$ref": "#/components/responses/Error"},
            },
        },
    },
    "/summaries": {
        "get": {
            "summary": "List all session task summaries",
            "operationId": "listSummaries",
            "responses": {
                "200": {"description": "Map of session IDs to task summaries"},
            },
        },
        "post": {
            "summary": "Set a session task summary",
            "operationId": "setSummary",
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["id", "summary"],
                            "properties": {
                                "id": {"type": "string"},
                                "summary": {"type": "string"},
                            },
                        },
                    },
                },
            },
            "responses": {
                "200": {"description": "Summary set"},
                "400": {"$ref": "#/components/responses/Error"},
                "500": {"$ref": "#/components/responses/Error"},
            },
        },
    },
    "/summaries/generate": {
        "post": {
            "summary": "AI-generated task summary (1-2 sentences, not a title)",
            "operationId": "generateSummary",
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["id", "user_text", "assistant_text"],
                            "properties": {
                                "id": {"type": "string"},
                                "user_text": {"type": "string"},
                                "assistant_text": {"type": "string"},
                                "expected_recipients": {
                                    "type": "string",
                                    "description": (
                                        "Receiver revision the caller believes is live; the call is refused with "
                                        "409 recipients_changed unless the session's stored approval equals the "
                                        "live receivers"
                                    ),
                                },
                            },
                        },
                    },
                },
            },
            "responses": {
                "200": {"description": "Generated summary"},
                "400": {"$ref": "#/components/responses/Error"},
                "404": {"$ref": "#/components/responses/Error"},
                "409": {"$ref": "#/components/responses/Error"},
                "500": {"$ref": "#/components/responses/Error"},
            },
        },
    },
    "/defaults": {
        "get": {
            "summary": "Default agent, workspace, and AppData root paths",
            "operationId": "getDefaults",
            "responses": {
                "200": {
                    "description": "Path defaults for SPA / tooling, plus the AppData root",
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/GatewayDefaults"},
                        }
                    },
                },
            },
        },
    },
}

CORE_SCHEMAS: dict[str, Any] = {
    "AiCreateRequest": {
        "type": "object",
        # Two shapes: a full config, or ``clone_from`` alone. ``anyOf`` rather than a
        # flat required list because the second shape deliberately carries **no**
        # api_key -- that is the point of it (see the field's description).
        "anyOf": [
            {"required": ["provider", "model", "api_key", "base_url"]},
            {"required": ["clone_from"]},
        ],
        "properties": {
            "id": {"type": "string"},
            "provider": {"type": "string"},
            "model": {"type": "string"},
            "api_key": {
                "type": "string",
                "description": (
                    "The provider key. Accepted on the way **in** -- this is where a key "
                    "is configured -- but never returned on the way out (see AiInfo)."
                ),
            },
            "clone_from": {
                "type": "string",
                "description": (
                    "Id of an existing AI whose key this one should reuse, so the key "
                    "does not cross the wire. Used to rebind a Session whose bound AI is "
                    "gone. provider / model default to the source's and may be "
                    "overridden; base_url must stay the source's (400 otherwise) so the "
                    "key is only sent to its own host. 404 if no such AI."
                ),
            },
            "base_url": {"type": "string"},
            "max_context_tokens": {
                "type": "integer",
                "default": -1,
                "description": (
                    "Prompt token threshold that triggers history compaction. "
                    "-1 = resolve from PSI_MAX_CONTEXT_TOKENS env var, else 200000 (the shared default). "
                    "0 = disable compaction. Keep it well below the model's real "
                    "context window so compaction runs before the upstream rejects "
                    "the request."
                ),
            },
        },
    },
    "AiInfo": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "socket": {"type": "string"},
            "provider": {"type": "string"},
            "model": {"type": "string"},
            # Returned by GET /ais all along; spa-v2 folds it into ``aiConfigKey`` to dedupe
            # the Hub list, so it is documented rather than dropped.
            "base_url": {"type": "string", "description": "Upstream endpoint this AI talks to."},
            "max_context_tokens": {"type": "integer"},
            # Configuration *status* in place of the key. The schema already omitted
            # api_key; the response included it anyway via dataclass serialisation, and
            # these three fields are what closes that mismatch without removing
            # behaviour the SPA depended on.
            "api_key_configured": {
                "type": "boolean",
                "description": (
                    "Whether a provider key is configured at all. **The key itself is "
                    "never returned** -- it lives in the SecretStore."
                ),
            },
            "api_key_kind": {
                "type": "string",
                "enum": ["none", "free", "own"],
                "description": (
                    "none = nothing configured; free = the free-model sentinel, a "
                    "contract value rather than a credential; own = a caller-supplied "
                    "key, whose value stays server-side."
                ),
            },
            "api_key_tail": {
                "type": "string",
                "description": (
                    "Last 4 characters of an own key, for UI identification; empty for "
                    "none/free. Truncated server-side so the full key never crosses the "
                    "wire."
                ),
            },
        },
    },
    "RouterUpstreamInfo": {
        "type": "object",
        "required": ["backend_type", "backend_id", "description"],
        "properties": {
            "backend_type": {"type": "string", "enum": ["ai", "router"]},
            "backend_id": {"type": "string"},
            "description": {"type": "string"},
        },
    },
    "RouterCreateRequest": {
        "type": "object",
        "required": ["name", "mode", "router_ai_id", "upstreams"],
        "properties": {
            "id": {"type": "string"},
            "name": {"type": "string"},
            "mode": {"type": "string", "enum": ["routing", "aggregation", "fallback"]},
            "router_ai_id": {"type": "string", "nullable": True},
            "upstreams": {
                "type": "array",
                "minItems": 1,
                "items": {"$ref": "#/components/schemas/RouterUpstreamInfo"},
            },
            "router_timeout": {
                "type": "number",
                "exclusiveMinimum": 0,
                "nullable": True,
            },
            "target_timeout": {
                "type": "number",
                "exclusiveMinimum": 0,
                "nullable": True,
            },
            "max_context_chars": {
                "type": "integer",
                "minimum": 1,
                "default": 12_000,
            },
        },
        "oneOf": [
            {
                "properties": {
                    "mode": {"enum": ["fallback"]},
                    "router_ai_id": {"enum": [None]},
                }
            },
            {
                "properties": {
                    "mode": {"enum": ["routing", "aggregation"]},
                    "router_ai_id": {"type": "string", "minLength": 1},
                }
            },
        ],
    },
    "RouterInfo": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "name": {"type": "string"},
            "socket": {"type": "string"},
            "mode": {"type": "string", "enum": ["routing", "aggregation", "fallback"]},
            "router_ai_id": {"type": "string", "nullable": True},
            "upstreams": {
                "type": "array",
                "items": {"$ref": "#/components/schemas/RouterUpstreamInfo"},
            },
            "router_timeout": {"type": "number", "nullable": True},
            "target_timeout": {"type": "number", "nullable": True},
            "max_context_chars": {"type": "integer", "minimum": 1},
        },
    },
    "SessionCreateRequest": {
        "type": "object",
        "required": ["ai_id"],
        "properties": {
            "id": {"type": "string"},
            "ai_id": {"type": "string"},
            "workspace": {
                "type": "string",
                "description": (
                    "User workspace. Empty → Gateway default ({Desktop}/haitun交付); mkdir on Session create"
                ),
            },
            "agent": {
                "type": "string",
                "description": (
                    "Agent package path. Empty → Gateway default "
                    "(agents/desktop when present), else Session uses workspace"
                ),
            },
        },
    },
    "SessionInfo": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "ai_id": {"type": "string"},
            "workspace": {"type": "string"},
            "agent": {"type": "string"},
            "channel_socket": {"type": "string"},
            "active_schedules": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Names of the schedules under {workspace}/schedules this session "
                    "actually fires; ['*'] means all of them. Activation is a "
                    "(session x schedule) property, so sessions sharing a workspace can "
                    "each fire a different subset"
                ),
            },
            "deactive_schedules": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Names excluded from active_schedules (blacklist, wins over the "
                    "whitelist). A wildcard whitelist plus this blacklist is how a session "
                    "claims 'everything except these', including TASK.md files created later"
                ),
            },
            "agent_missing": {
                "type": "boolean",
                "description": (
                    "True when agent is a recorded path and that directory does not exist. "
                    "Recomputed on GET /sessions. Not stored in state/latest.json. "
                    "The default pack is not substituted"
                ),
            },
            "scheduler": {
                "type": "boolean",
                "description": (
                    "Derived: true only for the per-workspace scheduler session that fires "
                    "all of {workspace}/schedules (active_schedules == ['*']). Such sessions "
                    "are hidden from GET /sessions, so this is always false in list responses"
                ),
            },
            "agent_id": {
                "type": "string",
                "description": (
                    "Resolved absolute path of the capability pack this session loaded (its "
                    "workspace when agent is empty), bound once when the session starts, so a "
                    "symlink retargeted later does not change it. Compare with a pending "
                    "question's origin_agent to find a session that has the same tools. Not "
                    "stored in state/latest.json"
                ),
            },
            "method_resume": {
                "type": "boolean",
                "nullable": True,
                "description": (
                    "Whether the live session has the run_method_resume tool loaded. null when "
                    "no live session can be asked (not serving), which means unverified, not "
                    "false. Recomputed on GET /sessions. Not stored in state/latest.json"
                ),
            },
            "attentions": {
                "type": "array",
                "description": (
                    "Every Method question still waiting on this session's workspace, "
                    "oldest first by the run file's created_at (file mtime when absent), "
                    "then run_id. Empty when nothing is waiting. The SPA lists one row "
                    "per item. Not stored in state/latest.json"
                ),
                "items": {"$ref": "#/components/schemas/SessionAttention"},
            },
            "attention": {
                "type": "object",
                "nullable": True,
                "description": (
                    "First item of attentions, or null. Kept for clients that predate "
                    "the list. Clients that ignore unknown fields keep reading id, "
                    "workspace and agent."
                ),
                "properties": {
                    "run_id": {"type": "string"},
                    "request_id": {"type": "string"},
                    "question": {"type": "string"},
                    "created_at": {"type": "string"},
                },
            },
        },
    },
    "SessionAttention": {
        "type": "object",
        "properties": {
            "run_id": {"type": "string"},
            "request_id": {"type": "string"},
            "question": {"type": "string"},
            "created_at": {
                "type": "string",
                "description": (
                    "ISO 8601 time the run was created. Stamped once when the run starts and kept "
                    "across rewrites; file mtime for runs written before the field existed"
                ),
            },
            "origin_session_id": {
                "type": "string",
                "description": (
                    "Id of the session whose tool call started the run. Absent for runs written "
                    "before the field existed. Clients use it to send the answer back to that session"
                ),
            },
            "origin_agent": {
                "type": "string",
                "description": (
                    "Resolved path of the capability pack the originating session ran. Absent for "
                    "runs written before the field existed. A session whose agent_id equals it "
                    "has the same tools and can take the answer if the originating session cannot"
                ),
            },
        },
    },
    "GatewayDefaults": {
        "type": "object",
        "properties": {
            "agent": {"type": "string", "description": "Default agent package path"},
            "workspace": {"type": "string", "description": "Default user workspace"},
            "appdata": {
                "type": "string",
                "description": (
                    "AppData memory root (platformdirs / --appdata / PSI_APPDATA). "
                    "Todos live under {appdata}/todos/; history under {appdata}/histories/; "
                    "Gateway state under {appdata}/state/ (legacy paths dual-read)."
                ),
            },
            "language": {
                "type": "string",
                "description": (
                    "UI language the Gateway resolved: the saved preference, else the configured "
                    "--language, else the default; normalized to one of the supported tags."
                ),
            },
        },
    },
    "DeleteResponse": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "status": {"type": "string"},
        },
    },
    "Error": {
        "type": "object",
        "properties": {"error": {"type": "string"}},
    },
}

CORE_RESPONSES: dict[str, Any] = {
    "Error": {
        "description": "Error response",
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
    },
}
