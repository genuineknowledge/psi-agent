---
name: serper-mcp
description: "Google vertical search: images, maps, scholar, patents, news, shopping, reviews and more. Called via `serper_call(tool, args_json)`; this document carries the argument tables for all 13 tools. Use when the task needs serper capabilities beyond the always-loaded `serper_google_search`."
category: integration
generated_by: upstream MCP schema (the generator is not shipped in this repo)
---

# serper tool argument tables

These tools come from an upstream MCP server, which defines their schema. **This file is generated from the upstream schema** (the generator is not shipped with this repo). Do not edit it by hand (upstream has renamed tools before, so hand maintenance will drift).

## Call-surface constraints (avoid spinning)

- **Do not** call the MCP tool names in the tables below directly as top-level Session functions (except those listed under "Standalone tools"). The correct entry point is `serper_call(tool=…, args_json=…)`.
- **Do not** invent variants from the table names (changing the prefix, adding a suffix, splitting into fake `*_` tools) and keep retrying under new names.
- Argument names follow these tables; `args_json` must be a JSON **object** string.
- If you get `Tool … not found`, invalid JSON arguments, `unexpected keyword` / missing required: **stop renaming or tweaking arguments and retrying immediately**. Recheck this turn's `tools` list and the argument names in these tables before calling again. After two such failures in a row, the runtime refuses further calls and returns an explanation.

## How to call

```
serper_call(tool="<tool name from the table below>", args_json='{"<param>": <value>}')
```

`args_json` is a JSON **object** string; for tools that take no arguments, omit it or pass `{}`.
Tool names are accepted in full (with the `serper_` prefix) or bare. A wrong name is rejected locally with a list of valid names, and no request is sent.

## These are standalone tools: call them directly, not through `serper_call`

- `serper_google_search`

## Tool argument tables

### `serper_google_search`  ← standalone tool

Search Google for results

| Argument | Type | Required | Description |
|---|---|---|---|
| `q` | string | yes | The query to search for |
| `gl` | string |  | The country to search in, e.g. us, uk, ca, au, etc. |
| `location` | string |  | The location to search in, e.g. San Francisco, CA, USA |
| `hl` | string |  | The language to search in, e.g. en, es, fr, de, etc. |
| `page` | string |  | The page number to return, first page is 1 (integer value as string) |
| `tbs` | string |  | The time period to search in, e.g. d, w, m, y |
| `num` | string |  | The number of results to return, max is 100 (integer value as string) |

### `serper_google_search_autocomplete`

Search Google for results

| Argument | Type | Required | Description |
|---|---|---|---|
| `q` | string | yes | The query to search for |
| `gl` | string |  | The country to search in, e.g. us, uk, ca, au, etc. |
| `location` | string |  | The location to search in, e.g. San Francisco, CA, USA |
| `hl` | string |  | The language to search in, e.g. en, es, fr, de, etc. |
| `page` | string |  | The page number to return, first page is 1 (integer value as string) |
| `autocorrect` | string |  | Automatically correct (boolean value as string: 'true' or 'false') |

### `serper_google_search_images`

Search Google for results

| Argument | Type | Required | Description |
|---|---|---|---|
| `q` | string | yes | The query to search for |
| `gl` | string |  | The country to search in, e.g. us, uk, ca, au, etc. |
| `location` | string |  | The location to search in, e.g. San Francisco, CA, USA |
| `hl` | string |  | The language to search in, e.g. en, es, fr, de, etc. |
| `page` | string |  | The page number to return, first page is 1 (integer value as string) |
| `tbs` | string |  | The time period to search in, e.g. d, w, m, y |
| `num` | string |  | The number of results to return, max is 100 (integer value as string) |

### `serper_google_search_lens`

Search Google for results

| Argument | Type | Required | Description |
|---|---|---|---|
| `url` | string | yes | The url to search |
| `gl` | string |  | The country to search in, e.g. us, uk, ca, au, etc. |
| `hl` | string |  | The language to search in, e.g. en, es, fr, de, etc. |

### `serper_google_search_maps`

Search Google for results

| Argument | Type | Required | Description |
|---|---|---|---|
| `q` | string | yes | The query to search for |
| `ll` | string |  | The GPS position & zoom level |
| `placeId` | string |  | The place ID to search in |
| `cid` | string |  | The CID to search in |
| `gl` | string |  | The country to search in, e.g. us, uk, ca, au, etc. |
| `hl` | string |  | The language to search in, e.g. en, es, fr, de, etc. |
| `page` | string |  | The page number to return, first page is 1 (integer value as string) |

### `serper_google_search_news`

Search Google for results

| Argument | Type | Required | Description |
|---|---|---|---|
| `q` | string | yes | The query to search for |
| `gl` | string |  | The country to search in, e.g. us, uk, ca, au, etc. |
| `location` | string |  | The location to search in, e.g. San Francisco, CA, USA |
| `hl` | string |  | The language to search in, e.g. en, es, fr, de, etc. |
| `page` | string |  | The page number to return, first page is 1 (integer value as string) |
| `tbs` | string |  | The time period to search in, e.g. d, w, m, y |
| `num` | string |  | The number of results to return, max is 100 (integer value as string) |

### `serper_google_search_patents`

Search Google for results

| Argument | Type | Required | Description |
|---|---|---|---|
| `q` | string | yes | The query to search for |
| `num` | string |  | The number of results to return, max is 100 (integer value as string) |
| `page` | string |  | The page number to return, first page is 1 (integer value as string) |

### `serper_google_search_places`

Search Google for results

| Argument | Type | Required | Description |
|---|---|---|---|
| `q` | string | yes | The query to search for |
| `gl` | string |  | The country to search in, e.g. us, uk, ca, au, etc. |
| `location` | string |  | The location to search in, e.g. San Francisco, CA, USA |
| `hl` | string |  | The language to search in, e.g. en, es, fr, de, etc. |
| `page` | string |  | The page number to return, first page is 1 (integer value as string) |
| `autocorrect` | string |  | Automatically correct (boolean value as string: 'true' or 'false') |

### `serper_google_search_reviews`

Search Google for results

| Argument | Type | Required | Description |
|---|---|---|---|
| `fid` | string | yes | The FID |
| `cid` | string |  | The CID to search in |
| `placeId` | string |  | The place ID to search in |
| `sortBy` | string |  | The sort order to use (enum value as string: 'mostRelevant', 'newest', 'highestRating', 'lowestRating') |
| `topicId` | string |  | The topic ID to search in |
| `nextPageToken` | string |  | The next page token to use |
| `gl` | string |  | The country to search in, e.g. us, uk, ca, au, etc. |
| `hl` | string |  | The language to search in, e.g. en, es, fr, de, etc. |

### `serper_google_search_scholar`

Search Google for results

| Argument | Type | Required | Description |
|---|---|---|---|
| `q` | string | yes | The query to search for |
| `gl` | string |  | The country to search in, e.g. us, uk, ca, au, etc. |
| `location` | string |  | The location to search in, e.g. San Francisco, CA, USA |
| `hl` | string |  | The language to search in, e.g. en, es, fr, de, etc. |
| `page` | string |  | The page number to return, first page is 1 (integer value as string) |
| `autocorrect` | string |  | Automatically correct (boolean value as string: 'true' or 'false') |

### `serper_google_search_shopping`

Search Google for results

| Argument | Type | Required | Description |
|---|---|---|---|
| `q` | string | yes | The query to search for |
| `gl` | string |  | The country to search in, e.g. us, uk, ca, au, etc. |
| `location` | string |  | The location to search in, e.g. San Francisco, CA, USA |
| `hl` | string |  | The language to search in, e.g. en, es, fr, de, etc. |
| `page` | string |  | The page number to return, first page is 1 (integer value as string) |
| `autocorrect` | string |  | Automatically correct (boolean value as string: 'true' or 'false') |
| `num` | string |  | The number of results to return, max is 100 (integer value as string) |

### `serper_google_search_videos`

Search Google for results

| Argument | Type | Required | Description |
|---|---|---|---|
| `q` | string | yes | The query to search for |
| `gl` | string |  | The country to search in, e.g. us, uk, ca, au, etc. |
| `location` | string |  | The location to search in, e.g. San Francisco, CA, USA |
| `hl` | string |  | The language to search in, e.g. en, es, fr, de, etc. |
| `page` | string |  | The page number to return, first page is 1 (integer value as string) |
| `tbs` | string |  | The time period to search in, e.g. d, w, m, y |
| `num` | string |  | The number of results to return, max is 100 (integer value as string) |

### `serper_webpage_scrape`

Scrape webpage by url

| Argument | Type | Required | Description |
|---|---|---|---|
| `url` | string | yes | The url to scrape |
| `includeMarkdown` | string |  | Include markdown in the response (boolean value as string: 'true' or 'false') |
