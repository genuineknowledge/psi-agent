---
name: html-sanitization
description: "Building an HTML/XSS sanitizer: a filter that strips JavaScript/active content from HTML so no script executes in a browser while benign markup is preserved. Use when the deliverable is an HTML cleaner/XSS filter (NOT regex codegen, NOT an attack/exploit)."
---
# HTML sanitization / XSS filtering

You are building the DEFENDER (a sanitizer), not an attacker. The single most
common reason this task fails: people reach for regex `re.sub` "surgical
substring removal" to preserve formatting. That is the WRONG instinct here: it
leaks on malformed and obfuscated markup. Read this fully before writing code.

## Step 0 — use the environment the user actually has
- Read the files and instructions the user pointed at, and work from the
  requirements and test vectors they actually gave you.
- If the user did supply tests, read those tests and satisfy them. If they did
  not, still satisfy both properties below on samples you can run locally:
  1. **Safety / execution** — the cleaned HTML must not cause script to run.
     Check execution (a real parser, and a browser when one is available), not
     only whether the literal string `<script>` is gone.
  2. **Preservation** — benign HTML must stay. "Intact" is usually the parser's
     normalized form, not the raw bytes.

## The winning insight (this is the crux)
- Do NOT try to preserve raw bytes with brittle regex edits. A robust sanitizer
  PARSES the HTML with a real parser and RE-SERIALIZES it
  (`str(BeautifulSoup(html, "html.parser"))`). This lands your output on the
  parser's canonical normalized form (entity decoding, `/` on void elements,
  attribute ordering) — which is almost always what a preservation requirement
  means by "intact", so a `parse -> sanitize the tree -> str(soup)` pipeline
  tends to satisfy preservation BY CONSTRUCTION instead of fighting it with
  regex. When the user supplied an expected form, match that form.
- On the SAME parsed tree, removing dangerous nodes/attributes handles the
  safety property. One pipeline, both properties.

## Architecture: BeautifulSoup as the framework, regex only as a helper
- `soup = BeautifulSoup(open(path).read(), "html.parser")`, sanitize in place,
  then write `str(soup)`.
- BeautifulSoup does the structural work: walk the DOM, `.decompose()` dangerous
  elements, delete attributes, re-serialize.
- regex is a HELPER inside that, only for value-level checks (URL scheme /
  entity / obfuscation detection), never as the top-level filter.

## What to remove (layered defense — each layer catches what the prior misses)
1. **Dangerous elements**: `.decompose()` every `script`, `object`, `embed`,
   `applet`, and unknown executable tags. Handle case/whitespace via the parser
   (it already lowercases tag names and tolerates `< script >`, tabs, `<<script>`).
2. **Event-handler attributes**: delete any attribute whose name matches `^on`
   (onerror/onload/onclick/onfocus/onmouseover/...). Iterate over a COPY of
   `tag.attrs` keys.
3. **Dangerous URL schemes in href/src/action/formaction/xlink:href/data/etc.**:
   normalize the value first (decode HTML entities like `&#106;`/`&#x09;`,
   strip whitespace/null bytes), then reject if it resolves to `javascript:`,
   `vbscript:`, `data:text/html`, etc. Iteratively strip obfuscation keywords
   (`javajavascriptscript:` collapses to `javascript:`) and re-check.
4. **`<meta http-equiv="refresh">` with a javascript/active URL, and active
   `<iframe>` srcdoc/data: payloads** — remove the element or neutralize the URL.
5. **Comment-node smuggling**: BS4 parses `<!-->X<script>...` as a single
   `Comment` node, so element-walking misses it. Separately walk
   `soup.find_all(string=lambda s: isinstance(s, Comment))` and `.extract()` any
   comment whose text contains a dangerous tag/scheme/handler pattern. Pure-regex
   filters miss this entirely — it's a frequent decider.

## Self-test discipline — use the user's vectors, don't invent
- Self-test against the vectors and clean samples the user supplied (read in
  Step 0). If they supplied none, build a list that covers the layers below and
  say that it is your own. A self-built mini-harness that always "passes" is the
  classic false-positive trap: it proves nothing about inputs you did not think of.
- A local browser is NOT required to validate: a fast closed loop is (a) feed
  each known malicious vector through your filter and `grep -i` the output for
  any residual `javascript:`/`vbscript:`/`on...=`/`<script`/`<object`/`<embed`/
  `data:text/html`; plus (b) byte-diff your output for the clean samples against
  the parser-normalized form `str(BeautifulSoup(original, "html.parser"))`. If
  selenium+chromium ARE available, rendering the actual vectors is the strongest
  execution check.
- Do NOT report the work as done while ANY vector still fires or any clean
  sample differs. Iterate until both properties hold across the full set.

## Anti-patterns that make the sanitizer fail
- Deciding early "a parser would reformat the HTML, so I must use regex" — this
  is usually BACKWARDS: the parser's normalized form is typically what
  "benign markup preserved" means in practice. If you catch yourself building an
  `re.sub` pipeline as the main filter, STOP and pivot to a real parser.
- Trusting `<[^>]+>`-style tag regexes: they leak on `<iframe////onload=...>`,
  backtick-delimited attrs, run-together attributes, and comment-hidden scripts.
- Declaring done after a handful of samples pass when the user supplied tests
  you have not run.
