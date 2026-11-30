---
name: database-query-optimization
description: "Optimizing a SQL query (SQLite/Postgres/MySQL) to run faster while producing identical output: reading the execution plan, rewriting query structure (eliminate repeated scans, replace correlated subqueries with joins/window functions, prune needless DISTINCT/ORDER BY), and indexing. Use when a task gives a slow query and asks you to speed it up or produce an equivalent efficient query. NOT for recovering/forensically parsing a corrupted database file."
---
### Measure the database the user actually has
Speed measured on a copy you changed (extra indexes, `ANALYZE`, a rebuilt file)
does not transfer to the database the user asked you to optimize.
*   **Change only what the user asked for.** If they want one query file, do not ship `CREATE INDEX` / `PRAGMA` / `ANALYZE` inside it. A query that is fast only because you indexed a scratch copy is still slow on their original database.
*   **Time the final candidate on that original database** (for example `sqlite3 <their.db> < <your_query.sql>`). A scratch copy is fine for exploring. If the original is still slow, it is not optimized.
*   **One warm reading is not the cost.** Repeat the timing and treat the slowest as the number that matters. Confirm with `EXPLAIN QUERY PLAN` that full-table `SCAN` / `TEMP B-TREE` nodes are gone before trusting a single low timing.
*   **If the user said schema changes are allowed**, add the indexes the plan calls for and include them in what they will run, not only in the scratch copy.

### Diagnose with the execution plan before rewriting
*   **Read the plan of the ORIGINAL query first:** `EXPLAIN QUERY PLAN <query>` (SQLite) / `EXPLAIN ANALYZE` (Postgres). Look for `SCAN` (full table scans), `USE TEMP B-TREE FOR ORDER BY`/`GROUP BY` (sorting/hashing spills), and repeated subquery execution. That tells you WHERE the time goes — optimize that, don't guess.
*   **Inspect the schema and existing indexes:** `PRAGMA table_info(t)`, `PRAGMA index_list(t)`, `.schema`. The query may already have usable indexes, or a join key may be unindexed.
*   **Compare candidate plans:** prefix each rewrite with `EXPLAIN QUERY PLAN` and confirm the expensive SCAN/TEMP-B-TREE nodes are gone before trusting a wall-clock measurement.

### Structural rewrites that cut work (no schema change needed)
*   **Compute each thing once.** If the original runs the same subquery per row (a correlated subquery) or scans a table multiple times, hoist it into a CTE / derived table computed a single time, then join to it.
*   **Replace correlated subqueries and self-joins with window functions** where possible: a per-group "top-1" or "rank" done via `ROW_NUMBER() OVER (PARTITION BY ... ORDER BY ...)` is usually far cheaper than a correlated `MAX`/`NOT EXISTS` subquery — but verify on the plan, since on an unindexed table a window sort can itself be costly.
*   **Push filters down and prune early:** apply `WHERE`/`HAVING` as early as possible (inside the CTE that first produces the rows) so later joins operate on fewer rows.
*   **Remove needless work:** drop `DISTINCT` when a `GROUP BY` or key already guarantees uniqueness; drop `ORDER BY` in subqueries whose order doesn't matter; avoid `SELECT *` feeding a wrapping aggregate.
*   **Aggregate before joining** when you only need grouped values from a large table joined to a small one — group the big table down first, then join the small dimension tables.

### Preserve exact output — equivalence is part of "correct"
*   **The rewrite must produce byte-identical results to the original**, including row count, column order/names, and ORDER BY (a faster query with a different row order or a dropped `LIMIT` fails). Re-read the original for a trailing `LIMIT`/`ORDER BY` that's easy to miss.
*   **Verify by diffing both outputs on the original DB:** run the original and your candidate, sort/compare the full result sets (not just the first rows), and confirm counts match. Only then is "faster" also "correct".
*   **Match the dialect and shape the user asked for:** single statement vs multiple, semicolon termination, comments, the output path, and the engine they named (don't use Postgres-only syntax for SQLite).
