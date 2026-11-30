---
name: obsidian
description: "Read/search/create/edit Markdown notes in an Obsidian vault. A vault is just a directory on disk that contains `.obsidian/`; notes are `.md` files with YAML frontmatter (properties), `[[wikilink]]` links and `#tag` tags. Work on these files directly with the existing read / write / edit / find_files / search_content / list_dir + bash tools. The Obsidian app does not need to run, and no dependencies are added. LOAD whenever the user mentions 'Obsidian' / 'vault' / '知识库笔记' (knowledge-base notes) / 'wikilink' / '双链笔记' (linked notes), or wants to: find/read a note in the vault, full-text search notes, filter by tag or frontmatter property, create a note (with frontmatter and [[links]]), edit an existing note, maintain/fix wikilinks and backlinks, or turn knowledge into a network of linked notes (as the underlying knowledge store for the `llm-wiki` skill and the `wiki_*` tools). NOT for features that depend on the Obsidian plugin runtime (rendered Dataview queries, Canvas whiteboards, graph visualization)."
category: knowledge-base
---

# Obsidian: read / search / create / edit vault notes

Use this skill to work directly on an **Obsidian vault**: read notes, search full text or by tag, create notes with frontmatter and
wikilinks, edit existing notes, and maintain the `[[wikilink]]` link network. It can serve as the **underlying knowledge store** for the **`llm-wiki`** skill (the `wiki_*` tools such as `wiki_write` / `wiki_read` / `wiki_search`).
It turns knowledge the agent accumulates into Markdown files that Obsidian can open, browse and show in its graph view directly.

**Key fact: a vault is just a folder on disk.** Obsidian itself does not need to run. Each note is a plain-text
`.md` file, and links, tags and properties are all **text conventions** inside the file. So this skill **does not call Obsidian,
install any CLI, wrap a Python tool, add dependencies, or change pyproject / nuitka / pyinstaller**. Everything uses
the file tools already in the workspace:

- `read`: read a single note in full.
- `write`: create / overwrite a whole note.
- `edit`: exact string replacement in an existing note (change a title, add a link, update a property).
- `find_files`: find notes by filename/path (glob).
- `search_content`: full-text search across the vault (regex supported; use it to search `[[links]]`, `#tags`, frontmatter).
- `list_dir`: browse the vault's directory structure.
- `bash`: fallback for bulk operations (counting, collecting backlinks across files, etc.).

> Answer in **Chinese** by default, unless the user clearly uses another language.

## When to use

- **Read**: locate and read a note (by title/path), or list the notes in a folder.
- **Search**: full-text keyword search, filter by `#tag` or frontmatter properties (`tags:` / `aliases:` / custom fields),
  find which notes reference a concept (backlinks).
- **Create**: create a note with proper YAML frontmatter and `[[wikilinks]]` to other notes.
- **Edit**: edit an existing note's body/properties, fix every `[[link]]` pointing to it after a rename, add or fix broken links.
- **Accumulate**: compile a batch of knowledge into a network of linked notes for long-term reuse (the LLM wiki pattern).

**Do not use this skill for** anything that needs the Obsidian plugin runtime to compute: rendered Dataview queries, visualizing Canvas
`.canvas` whiteboards, the graph view. Either read the raw file text, or accept that this skill cannot cover them.

## Vault structure and note format (understand these conventions first)

A vault is a root directory marked by a `.obsidian/` config folder inside it. To locate the vault root:

```bash
# from a directory, look down for one containing .obsidian/ (the vault root)
find . -type d -name .obsidian -prune -exec dirname {} \; 2>/dev/null
```

A note = optional **YAML frontmatter** (called "properties" in Obsidian) + a Markdown body:

```markdown
---
title: Rotary Positional Embeddings
aliases: [RoPE, 旋转位置编码]
tags: [transformers, attention, positional-encoding]
created: 2026-07-13
updated: 2026-07-13
---

RoPE 通过旋转 query/key 向量来编码相对位置。参见 [[Attention Is All You Need]]
和 [[Self-Attention|自注意力]]，对比 [[Absolute Positional Embeddings]]。

相关技术 #attention #长上下文
```

Obsidian's three core text conventions (all plain text; read/write and regex-search them directly):

- **wikilink**: `[[笔记标题]]` or `[[笔记标题|显示文字]]` (note title, optional display text); block/heading anchors are written `[[笔记#标题]]`,
  `[[笔记#^blockid]]`. **Matching is by filename by default** (with Obsidian's default settings `[[X]]` points to the note whose filename is `X.md`,
  without the path). Embeds are also supported: `![[图片.png]]` / `![[另一篇笔记]]`.
- **tag**: `#标签` in the body (nestable as `#area/子标签`), or the frontmatter `tags:` list.
- **properties**: any YAML field in the frontmatter. `aliases:` makes aliases linkable with `[[别名]]` too.

> Note that `[[wikilink]]` is Obsidian-specific syntax, different from standard Markdown `[文字](路径.md)`. A vault
> may mix both, so consider both when searching links. The `wiki_*` tools use the same `[[wikilink]]` +
> frontmatter conventions, so the `wiki/` directory can be opened directly as a vault and the two are interchangeable.

## Read: locate and read a note

1. Title/filename known → find the file, then read it:

   ```
   find_files(pattern="**/Rotary Positional Embeddings.md")
   read(file_path="<path from the previous step>")
   ```

2. Only a rough memory → full-text search first, then read the hits (see the next section).
3. Browse a folder's structure: `list_dir(dir_path="<vault>/某子目录")`.

After reading, each `[[X]]` in the body is another note it links to. Keep following links with `read`.

## Search: full text / tags / properties / backlinks

Use `search_content` (regex supported) under the vault root. Common recipes:

- **Full-text keyword**: `search_content(pattern="旋转位置编码", path="<vault>")`
- **By tag** (body `#tag` or frontmatter):
  `search_content(pattern="(#attention\\b|^\\s*-?\\s*attention$)", path="<vault>")`
  For simplicity you can also search twice: body `#attention`, then frontmatter list item `attention`.
- **By frontmatter property**: search a field value, e.g. `search_content(pattern="^status:\\s*draft", path="<vault>")`.
- **Backlinks (who references this note)**: search wikilinks pointing to the title. Mind aliases, `|display text` and `#anchors`:
  `search_content(pattern="\\[\\[Rotary Positional Embeddings(\\||#|\\]\\])", path="<vault>")`
  Search once for each alias too (aliases are in the target note's `aliases:`).
- **Broken-link audit**: first extract all `\[\[([^\]|#]+)` target names with `search_content`, then check each with `find_files`
  to see whether the `.md` exists; missing ones are broken links. For bulk work, collecting with `bash` + `grep -rhoE` is faster.

## Create: a well-formed new note

Use `write` to create a new `.md` file (the filename is the default link target):

```
write(file_path="<vault>/Rotary Positional Embeddings.md", content="---\ntitle: Rotary Positional Embeddings\naliases: [RoPE]\ntags: [transformers, attention]\ncreated: 2026-07-13\nupdated: 2026-07-13\n---\n\n正文……用 [[Attention Is All You Need]] 交叉引用其它笔记。\n")
```

Conventions:
- **Filename = link target.** If others should link to it with `[[某标题]]`, name the file `某标题.md` (which subfolder it sits in
  usually does not affect link resolution; Obsidian resolves by filename across the whole vault by default).
- Put `title` / `aliases` / `tags` / timestamps in the frontmatter. In the body, actively weave it into the existing network with `[[…]]`,
  so Obsidian's graph view and backlinks connect.
- Optional after creating: add a backlink in the related notes it links to, so links come in pairs (use `edit`, next section).

## Edit: body / properties / fixing links

- **Change body or properties**: exact replacement with `edit`. For example change frontmatter `status: draft` to `status: done`,
  or add a `[[新笔记]]` link in the body. Update the frontmatter `updated:` while you are at it.
- **Rename a note + fix all references** (automatic in the Obsidian app, manual here):
  1. Use the backlink search to find every note that references the old name;
  2. `edit` each one, changing `[[旧名]]` / `[[旧名|显示]]` / `[[旧名#锚点]]` (old name, with display text, with anchor) to the new name (keep `|显示` and `#锚点`);
  3. Rename the file itself (`bash`: `mv "<vault>/旧名.md" "<vault>/新名.md"`);
  4. If the old name is still useful, add it to the new note's `aliases:` so old links do not break.
- **Fix broken links**: for a broken target, either create the matching note (see "Create"), or point `[[断名]]` (the broken name) at the correct existing note.

## Notes

- **Do not modify `.obsidian/`**: it holds app config (themes, plugins, hotkeys). Avoid it when working on notes, and exclude it when searching
  by limiting the path in `find_files` / `search_content`.
- **Wikilink resolution depends on vault settings**: most vaults use the default "shortest unique path / filename only" links; a few enable
  "absolute path" or use standard Markdown links. When unsure, `read` a few existing notes first to see how they **actually** write links,
  and copy that style instead of forcing one.
- **Special characters in filenames**: `[]#|^` have meaning in wikilink syntax. Avoid them in titles/filenames, or links become ambiguous.
- **Interop with the `wiki_*` tools**: `wiki_write` and the other `wiki_*` tools (rules in the `llm-wiki` skill) write pages under `<workspace>/wiki/`, in a format (frontmatter +
  `[[wikilink]]`) fully compatible with Obsidian. To let the user open this knowledge base in Obsidian, just open `wiki/`
  (or any notes directory) as a vault. Conversely, this skill can read/edit pages created by the `wiki_*` tools directly.
