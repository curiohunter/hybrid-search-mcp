# Changelog

All notable changes to hybrid-search-mcp. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions are [SemVer](https://semver.org/spec/v2.0.0.html).

## 0.9.0 — memory that carries an answer, and an instrument you can trust

Memory records that never held an answer (pre-fetch stubs, question-only
logs) no longer enter the index. The search pipeline also stopped demoting
memory that the code lane had already ranked first. The self-evaluation
instrument now counts what agents actually do (shell reads, quoting a
memory hit), so "is this helping?" can finally be measured.

### Upgrade impact — read before upgrading

- **Long conversation turns now keep their conclusion.** A turn's assistant
  side is narration first and the answer last, and the 1,800-char excerpt
  kept only the head — so in 11.6% of one real corpus's turns the decision
  itself was cut. The excerpt keeps the same size but is now the first 400
  chars plus the last 1,400. Your next conversation index run re-chunks the
  affected sessions and re-embeds only the turns that changed. Transcripts
  are also read one line at a time now: one 119 MB transcript took 1.3 GB
  to parse before and 44 MB after.
- **Q&A memory is no longer pruned by age or count by default.** The old
  ceilings (90 days / 2,000 files) assumed ~20 records a day; a busy project
  writes over 1,000 a month, so the count ceiling kept only the last six or
  seven weeks and deleted every older decision record outright. Both now
  default to 0 (= off). `max_files = 0` now means "no ceiling" — it used to
  mean "keep none". Set either in `[memory]` to cap again.
- **Codex integration removed.** The Codex hooks and plugin manifest,
  `setup --codex`, `install-codex-hook`, `codex-hook` and `doctor --codex`
  are gone, and `doctor`/`status`/`memory refresh` no longer check Codex
  readiness. Transcripts from Codex sessions already on disk are still
  indexed and searchable (`index-conversations --source codex|auto`), and
  old qa records tagged `client: codex` still load. If you installed the
  Codex hooks, delete the `hybrid-search` entries from your
  `.codex/hooks.json` and `config.toml` (project `.codex/` and/or
  `~/.codex/`) — they now point at a command that no longer exists.
- **Per-prompt pre-fetch injection is off by default.** In real use
  (2026-10-03 to 10-26) 7% of injections were used (18/245), against 44%
  of the agent's own `hybrid_search` calls (16/36); every injection still
  cost ~400 ms, an embedding call and context. Turn it back on with
  `[hooks] prefetch = true` in `~/.hybrid-search/config.toml` or
  `HYBRID_SEARCH_PREFETCH=1`. Applies to the Claude Code hooks.
  Measurement note: the selfeval pre-fetch lane, and the replay questions it
  harvested, stop accumulating from this release — compare the tool lane
  across this date with that in mind.
- **Ollama bulk requests are smaller (1,024 tokens, no pause between
  them).** A query embedded while a reindex runs waits out the request in
  flight; measured A/B on an idle Mac mini: max wait 2.56 s → 0.51 s, bulk
  throughput unchanged (1,405–1,537 → 1,568–1,713 tok/s). The 0.2 s pause
  between requests stays for hosted APIs only.
- **Git hooks v3: reindex is queued, not launched per event.** Commits,
  merges and branch switches append to `.hybrid-search/.reindex.pending`;
  one background worker waits 30 s (`HYBRID_SEARCH_REINDEX_DEBOUNCE`),
  drains the whole burst at low priority (`nice`, and `taskpolicy -b` on
  macOS), and keeps triggers that arrive mid-pass. A failed pass re-queues
  a full scan instead of dropping the batch. post-commit no longer runs
  `--synthesize`; `maintain` does. Non-ASCII paths in a commit diff are no
  longer dropped (`core.quotePath=false`). **Existing v2 hooks upgrade
  themselves on the next reindex** (or run `install-hook`); `doctor` shows
  `OUTDATED` until then. If `core.hooksPath` points at a tracked directory
  (e.g. `.husky/`), that upgrade is a working-tree change you will see in
  `git status`. The queue needs hard links inside `.hybrid-search/`; on a
  filesystem without them (exFAT, some network mounts) it never runs.
- **The MCP SDK is capped below 2.0** (`mcp[cli]>=1.0,<2`). mcp 2.x removed
  the low-level `Server.list_tools` / `call_tool` registration this server
  uses, so a fresh install that resolved mcp 2.x started a server that died
  on launch. Existing installs on mcp 1.x are unaffected.

- **Answerless memory leaves the index on the first index run.** On the first
  `index`/`reindex` after upgrading (including the post-commit hook), qa records
  with no `## Answer excerpt` are deleted from the index once
  (`index_meta.memory_gate = 1`). This only deletes: no embedding calls, cost 0.
  The qa files on disk are untouched.
- **MCP-only hosts lose their memory.** Claude Code writes answer records
  from its Stop hook, so nothing changes there. A client that uses only the
  MCP server with no Stop hook installed only ever produced answerless
  records. After this upgrade it has no searchable memory. On Claude Code,
  make sure the hooks are installed (`hybrid-search-mcp setup`); other MCP
  clients (now including Codex) have no Stop hook to install, so they keep
  code/commit search but lose Q&A memory.
- **Commit-aware revalidation is effectively inactive for now.** Its anchors
  were written only on the records that are now withheld (on the measured
  project: 290 anchored records, all answerless; 0 of 1,599 answer records
  anchored). Nothing breaks; stale-code warnings simply stop appearing until
  anchors move to answer records (an open decision).
- **selfeval numbers change meaning.** Shell reads now count like `Read`, and
  quoted memory hits are scored separately (see below). Scorecards from before
  and after the upgrade are not directly comparable.

### Added

- **`setup` asks for the embedding provider and verifies it.** On a terminal
  it offers OpenAI key / Ollama address / Gemini key (key input hidden), makes
  one real embedding call, and saves only a choice that worked — key to
  `~/.env.local`, provider to `config.toml`. Without a terminal it does not
  prompt: `setup --backend openai|gemini|ollama [--base-url …]` verifies and
  saves the same way, reading the key from the environment. `--yes` never
  prompts. Provider error text is scrubbed, so a key is never printed.
- **First-index progress with time remaining.** `index` reports
  `[n/N] % · ~time left`, redrawn in place on a terminal and as a line every
  ten seconds in a log, then says what it is doing after the last file.
- `~/.env.local` is read even when the project lives outside the home
  directory (another volume, `/opt`), where the upward walk never reached it.

- **`hybrid-search-mcp miss "<what you looked for>"`.** Logs a missed recall
  to `~/.hybrid-search/benchmarks/misses-<project>.jsonl` (outside the repo).
  Each entry includes the searches from the previous six hours. These cases
  are meant to become regression questions. This is a CLI command, not a new
  MCP tool.
- **selfeval v1.2 — shell reads and quoted-hit adoption.** `grep -n X file`,
  `sed -n`, `cat`, `head` on a file are scored exactly like `Read`: a result
  path is adoption; an outside path or a search that names no file is
  betrayal. Heredoc bodies and redirect targets are not arguments. Memory
  hits quoted into the prompt (which the agent is told not to open) count as
  adopted when the answer carries an id or two phrases unique to that hit —
  reported as `quoted_served` / `quoted_adopted_rank` and `quoted a/s` in the
  scorecard; `verdict` stays the file-lane judgement. Hand-checked precision
  of quoted adoption was about 50% (n=8), so treat it as an upper bound.
  Retro rescoring runner: `benchmarks/selfeval_rescore.py` (read-only).
- **selfeval v1.1 — the pre-fetch lane is scored too.** A per-session sidecar
  hands the served paths from UserPromptSubmit to the Stop hook; Edit/Write
  count as adoption; `selfeval --retro` scores pre-fetches from before the
  sidecar, idempotently.
- **Conversation backfill guard.** `index-conversations --max-memory-ratio`
  (default 0.40) refuses a backfill that would make the corpus mostly
  self-generated, judged before anything is written.
- **Query-grounded judging runner** (`benchmarks/query_judge.py`): compares
  two versions of the code by asking real questions and having a local judge
  pick the better top-10, only where the lists differ, twice with sides
  swapped. Dumps refuse to pair when any search ran BM25-only.

- **The displacement audit now counts answers pushed out of the window.**
  On 2026-09-23 it reported damage 0 while a gold answer had slid from rank 2
  to rank 12: the corpus had grown 36% and nothing was deleted, so an audit
  that only diffs deletions could not see it — and its holdout probes did not
  exist last cycle. `--carry <last cycle's report>` re-asks every probe that
  was in the window last time and reports the ones now outside it, beside
  damage rather than instead of it. Probes still in the window are written
  back as `carried_in_window`, so the watch set accumulates; a record whose
  file was rewritten is counted as gone, not as an exit. `cycle.py` passes the
  previous cycle's report and shows a `창 이탈` column.

### Fixed

- **Memory already ranked first is no longer pushed to third.** On ordinary
  (non-recall) queries the memory splice removed its head from the code lane
  and re-inserted it at position 3, so a memory hit the code lane had put at
  rank 1 or 2 moved down. Measured on 634 real questions with a local judge:
  the fixed lists won 392, the old ones 22.
- **Distilled notes lead their own raw material.** A Reflector note sat in the
  same topic group as the qa records it summarised and was represented by
  them, so it never became a candidate. Notes now leave the group, and in a
  head filled only by raw qa the best note takes the first seat (Set A top3
  0.20 → 0.70 on the regressed snapshot). Conversation turns splice in below
  distilled memory instead of above it.
- **A quoted answer is not the record's own answer.** A record that quotes
  another qa record's `## Answer excerpt` was read as owning that answer in
  six places; `memory/qa_shape.py` is now the one definition. Cards can no
  longer be created from answerless qa.
- **"Same words, different work" applies to re-ordering too, and the default
  branch is not a work artifact.** Two records that name disjoint branches,
  commits, files or worktrees are no longer treated as one topic by the
  recency re-order. `main`/`master` no longer make every operational turn
  look like the same work (6 → 0 labelled damage links).
- **Displacement labels remember the successor they judged**, so a label is
  not silently re-applied when the supersession map picks a different
  successor.

- **A frozen snapshot now freezes the clock too.** Ranking aged memory
  records against the wall clock (`_apply_memory_boost`'s 30-day half-life,
  the `Nd ago` label), so the same snapshot measured ten days later scored
  differently with code and corpus unchanged — pinning the clock alone moved
  Set A top3 0.20 → 0.35 on 2026-09-23. `hybrid_search.clock` is now the one
  clock ranking reads; it honours `HYBRID_SEARCH_NOW` (ISO-8601).
  `cycle.py`'s `freeze()` writes the instant into the snapshot as `frozen_at`,
  and every `--config` runner (`cycle`, `run_conv_bench`, `run_valuein_bench`,
  `displacement_audit`, `supersession_recall`) pins to it. An explicit
  `HYBRID_SEARCH_NOW` wins, which is how a snapshot taken before this change
  is measured at a chosen instant. The cycle record now carries `clock`.

- **Translation lane no longer POSTs to a server that has no chat model.**
  `providers.py` records ollama's missing chat lane as `chat_model=""` and its
  comment says the lane "must not land on a server with only an embedding
  model" — nothing enforced it. The empty name went out as `"model": ""`, the
  server answered 400, and the failure was not cached, so every
  Hangul-dominant query paid a worker thread, a 6s deadline and a doomed round
  trip. The lane is now gated on `provider_has_chat_lane()`, `translate()`
  refuses an empty model, and the observability contract gained
  `cross_language_lane: "unavailable"` — reported apart from `"skipped"`
  because the absence of that distinction is what hid this for days. Setting
  `HYBRID_SEARCH_TRANSLATION_MODEL` re-enables the lane for anyone who pulls a
  generation model onto that server.

- **The routing block no longer eats hand-written rules.** `CLAUDE.md`'s
  `<!-- BEGIN/END hybrid-search-mcp routing v1 -->` span is rewritten
  wholesale on every `reindex` (auto-patch), `setup` and `install-hook`. The
  most natural place to write a project rule — right under the routing table —
  was therefore inside machine-owned text, so rules written there vanished on
  the next `/maintain`, silently and repeatedly. The block now carries a
  human-owned sub-region (`<!-- BEGIN/END hybrid-search-mcp user-additions -->`)
  that updates never touch, and any line found in the machine-owned part that
  no template wrote is **moved into** that region instead of dropped; the CLI
  prints what moved. `apply_update` keeps a pristine copy of the body it last
  wrote in `.hybrid-search/runtime/routing-body-<target>.md`, so a template
  upgrade does not mistake its own retired lines for someone's rule. Pre-v1
  (legacy-marker) migration is unchanged — those bodies were entirely
  tool-written, and rescuing them would relocate a whole retired routing table.

### Changed

- **Bulk embed requests are bounded per provider, not by the OpenAI cap.**
  `MAX_BATCH_TOKENS` (250k, sized for a hosted API) also governed ollama, which
  serves a model from a single runner — so one bulk request could hold the
  server for minutes while every interactive query queued behind it. Measured
  2026-09-23 against the shared Mac-mini instance: an interactive query's wait
  tracked the in-flight request's duration (32k-token request → 15.3s wait),
  and both runs agreed that request duration grows with tokens while the
  per-token gain from bigger batches flattens above ~8k. `ProviderSpec`
  gained `max_batch_tokens`; ollama caps a request at 4,096 tokens (~10 typical
  chunks, ≈2s at the idle rate, and equal to `max_input_tokens` so a maximal
  single chunk still forms a legal batch), while hosted providers keep the
  global cap. Necessary, not sufficient: under concurrent load even 4k requests
  took ~10s, and only the BM25 fail-open covers that.

## 0.8.0 — provider-portable embeddings, and the failures that hid behind them

An OpenAI account suspension took search down completely: the vector lane
died, and it took the BM25 lane with it. Recovering exposed several layers
of the same mistake — a single hard-coded provider, and passes that trusted
their own output.

### Added

- **Provider abstraction** (`providers.py`): an OpenAI-shaped HTTP API is
  described by base URL, key env, model defaults and limits. Gemini's
  `/v1beta/openai` surface drops in without a second client. The KO→EN
  translation lane follows the embedding provider by default — one key,
  one account, one failure domain.
- **Vector reuse on rebuild**: vectors are keyed by a hash of the text
  that produced them, so a forced rebuild re-embeds only what actually
  changed. Most rebuilds are triggered by *our* code changing (chunking,
  module discovery, naming), which leaves the embedded text identical.
  Measured: 2,920 of 2,936 embeddings served from the previous index,
  rebuild 3 minutes → 11.6s. The embedding fingerprint gates it — a
  different model reuses nothing.
- **Rebuild cost preview**: a full rebuild prints files, chars, tokens and
  an upper-bound price, and asks before spending above a threshold. The
  chars-per-token ratio is measured on a sample, not assumed — assuming a
  code-like 3.5 under-counted a Korean-heavy corpus by 47% (measured 2.38).
  Hooks and CI are never blocked; the estimate still reaches their logs.
- **Vector space fingerprint**: an index records the provider, model and
  width it was written in. Search compares per project and drops the vector
  lane on a mismatch — equal width is not equal meaning, and a cosine across
  two spaces is noise rather than a weaker signal. Only a full rebuild may
  claim a fingerprint; an incremental pass that finds a mismatch says so
  and leaves the marker alone.
- **Index writer lock**: Tantivy allows one IndexWriter per directory.
  Every writing command now queues on one lock per project and refuses
  *before* the pipeline runs rather than dying halfway through it.
- **Index coverage warning** in `status`: an index holding a few percent of
  its project is indistinguishable from bad search quality. Three projects
  here had silently collapsed (571 → 12,692 chunks on rebuild). The bar is
  25% — measured healthy coverage ranges 31–99%, so anything stricter
  reports normal exclusions as faults.

### Fixed

- **Provider outage no longer ends search**: `embed_query` was called
  unguarded, so a dead API key raised out of the search entry point and
  killed the BM25 lane with it — even for exact-symbol lookups that need
  no embedding. The lane now degrades, reports `weak`, and names the fix.
  Outage and stale-index are reported apart: one wants an API key, the
  other a rebuild.
- **Module discovery no longer reads the memory layer as architecture**:
  qa logs and memory cards are markdown inside the project tree, and the
  doc-mention pass union-found them into whatever module they named. On one
  project 56.8% of file-to-module assignments (2,590/4,563) were memory-layer
  output, including a single 2,442-file module whose 100,476-char summary
  (median: 334) won three unrelated gold queries on volume. The wiki DAG
  already refused this content; discovery did not. Definitions unified in
  `memory_lane.py`.
- **Module names are unique**: names came from the deepest directory
  segment, so every `_hooks/` in a tree produced a module called `hooks` —
  214 of 386 modules (55%) shared a name. Since a name hit is the scorer's
  strongest signal, one query pulled every same-named module up at once and
  the reader saw identical labels. Colliding names now qualify by path.
- **Module scoring no longer rewards size**: raw `text.count()` made score
  scale with module length. Occurrences saturate at 3.
- **Module rows never exceed half the result slots**: the invariant was
  documented but never enforced — cards (`limit//2`) and members
  (`limit//3`) were capped independently, so `limit=5` returned 3 module
  rows and 2 chunks. One shared budget, cards funded first. Measured
  27% → 18% of slots at `limit=5` with target-hit rate unchanged.
- **Wiki cleanup refuses a total wipe**: rebuilding a project whose sources
  had been deleted marked all 526 synthesised pages orphaned and unlinked
  them. Every eligible page looking orphaned is a symptom of a broken scan,
  not an instruction to delete.
- **`_pid_alive` no longer reads a live process as dead**: `os.kill(pid, 0)`
  raises `PermissionError` for a process owned by someone else, which was
  treated the same as `ProcessLookupError` — enough to steal a lock from a
  running indexer.
- **`status` checks the configured provider's key**, not a hard-coded
  `OPENAI_API_KEY`.

## 0.7.2 — language-general topic-aware supersession

### Fixed

- **English supersession**: the topic matcher was calibrated on Korean
  token statistics (the Hangul 2-char prefix doubled as a stemmer), so
  same-topic English Q&A pairs failed to group — knowledge-update
  collapsed to 1/6 on the first English OSS holdout (encode/httpx).
  New `qa_topics` module: English Snowball stemming, code-identifier
  preservation (`max_connections`, `SSLContext`, `http2` at 3× weight
  plus split parts), mixed-script token handling ("cron이" → `cron`),
  weighted overlap with generic-token downweighting, a hard ≥2
  distinctive-shared-tokens requirement, and an answer-driven path for
  cross-language pairs. httpx: 1/6 → 6/6; Korean dev set unchanged
  (6/6, 3/3); source-ranking metrics unchanged.
- **Bridge-topic chaining**: qa topic grouping switched from union-find
  to complete-link — A≈B and B≈C can no longer pull A and C into one
  group and let recency reorder across topics.
- **Vector index stability** (materializes a fix applied to deployments
  on 2026-06-28 but missed in git): pin USearch scalar kind to f32 —
  the default BF16 routes cosine through a NEON kernel that SIGBUSes on
  Apple Silicon (Python 3.14) — and serialize index mutation/search
  through a lock.
- **Automatic BF16 → F32 index migration**: the scalar kind is persisted
  in the usearch file header and `load()` adopts it, so pinning f32 in
  code alone would leave existing 0.7.1 indexes on the crashy BF16 path
  forever. On first startup after upgrade, a BF16 index is detected via
  the file header and rewritten as f32 — vectors extracted losslessly,
  no re-embedding, no API calls, temp-file + atomic rename so an
  interrupted migration preserves the original index and retries on the
  next startup (`tests/test_vector_dtype_migration.py`, incl. a
  0.7.1-format E2E).

### Added

- `benchmarks/topic_gold_set.json` — 84-entry bilingual gold set
  (ko/en/mixed × same/adjacent/bridge) with per-language recall floors
  enforced in CI (`tests/test_qa_topics.py`); calibration sweep in
  `benchmarks/topic_gold_eval.py` under a zero-false-group constraint.
- Fresh untouched holdout run (BurntSushi/ripgrep, single run,
  published as-is): synthetic update 6/6 incl. Korean→English probes;
  CHANGELOG-derived planted update cases 3/5; abstention 0 false-strong
  across three codebases. Known follow-ups documented: qa-lane exposure
  under corpus crowding, cross-language qa retrieval.
- New runtime dependency: `snowballstemmer` (pure Python).

## 0.7.1 — release-readiness audit

### Fixed

- **Plugin upgrade path**: bootstrap fast-path keyed on git commit SHA
  (content-hash fallback), not `pyproject.toml` diff — source-only
  changes now trigger reinstall. Revision lock written only after a
  fully successful install, so failures retry next session.
- **Bootstrap lock hygiene**: `.installing` always clears via
  EXIT/HUP/INT/TERM trap; stale locks (dead PID or >30 min) are
  reclaimed instead of wedging every future session; concurrent
  SessionStarts no longer double-install.
- **qa ordering**: global newest-first replaced by topic-aware
  supersession — recency reorders only same-topic Q&A groups; an old
  exact-topic answer is no longer displaced by a fresh adjacent-topic
  one.

### Added

- `teardown`: removes the MCP registration, hooks, and skills that
  `setup` installed (plugin uninstall does not run cleanup hooks).
  Ownership-checked: skills are deleted only when their content matches
  the install manifest SHA (a pre-existing user skill of the same name
  is backed up by setup and restored by teardown), and the MCP entry is
  removed only when it points at our server.
- Bench v2: full confidence distribution on present/absent probes
  (incl. strong_on_present), end-to-end latency p50/p95 (includes the
  confidence pipeline), derived embedding-call counts, and an
  adversarial recency track (old exact-topic vs fresh adjacent-topic)
  reported decomposed (both-found / exact-first-given-both).

### Changed (review follow-ups on the audit PR)

- Bootstrap lock acquisition is atomic (`mkdir`), closing the
  check-then-write race between concurrent SessionStarts; the non-git
  revision hash now covers skills/hooks/scripts/.claude-plugin too.
- Ambient memory-head selection is topic-grouped: newest-of-topic
  represents the group, groups rank by their best retrieval score — a
  fresh adjacent-topic Q&A can no longer take the guaranteed slot from
  an old exact-topic one at selection time.
- Corpus-absent confidence cap is skipped for memory-intent queries
  (history answers live in the lanes the source probe excludes) and for
  Korean queries over Hangul-free sources (cross-language matches leave
  no literal trace); the probe's sqlite connections are closed
  explicitly.

## Unreleased

### Added

- **Codex memory hooks**. New `codex-hook` entry handles Codex
  `SessionStart`, `UserPromptSubmit`, and `Stop` payloads. Codex receives
  hybrid-search context before exploratory prompts and completed turns are
  saved as qa logs with `trigger: codex_stop_hook` and `client: codex`.
- **Bounded answer excerpts for Stop-hook memory**. Claude and Codex completed
  turns now persist a sanitized, capped `## Answer excerpt` plus
  `answer_excerpt_chars`, improving memory quality without storing unbounded
  transcripts.
- **`install-codex-hook` CLI**. Writes Codex hooks to `.codex/hooks.json`
  or `~/.codex/hooks.json`, enables `[features].hooks = true`, and
  registers the MCP server using Codex TOML `[mcp_servers.hybrid-search]`.
- Shared hook runtime for Claude Code and Codex prompt classification,
  session context, prompt context, and completed-turn recording.
- Status now reports Codex hook/config presence and warns about
  `AGENTS.override.md` / near-limit `AGENTS.md` project docs.
- **Memory cards**. New `memory-card create/list/show/grep` commands promote
  qa logs into compact semantic memory under
  `.hybrid-search/memory/cards/`, indexed as `node_type="memory_card"`.
- **Memory compaction and graph-lite facts**. New `memory compact`,
  `memory procedural review`, and `memory facts export/list` commands create
  cards from qa logs, write reviewed procedural candidates, and export
  lightweight temporal facts to `.hybrid-search/memory/facts.jsonl`.
- **Router Phase 1 scanner noise filter**. Reindex now skips common content
  binaries/media/archives and oversized Markdown under content roots by
  default, with `[scanner.exclude]` overrides, `reindex --include-content`,
  and a doctor excluded-paths summary.
- **Router Phase 2 — quality signals**. Hybrid search responses now include
  `top_score`, `score_gap`, confidence bands, weak-result fallback hints, and
  a `recalibrate` CLI for project-specific thresholds.
- **Router Phase 3 — heuristic prompt router**. User prompt hooks now surface
  a bounded route suggestion for `hybrid_search`, `grep`, or `memory`, backed
  by a hand-labeled router benchmark.
- **In-flight dirty worktree visibility**. `hybrid_search(..., cwd=...)` now
  overlays tracked uncommitted file changes as ephemeral `[in-flight]` results,
  suppresses deleted dirty paths, and avoids persisting or embedding dirty
  content.
- `setup --dry-run`: preview CLAUDE.md/AGENTS.md changes without writing.
- `setup --force`: recover from a corrupted routing block.

### Changed

- qa log frontmatter accepts an optional `client` field. Existing records
  without it remain valid.
- Memory-aware ranking now boosts curated `memory_card` chunks above raw
  `qa_log` chunks for explicit recall queries.
- Codex hook installation now migrates the deprecated
  `[features].codex_hooks` flag to `[features].hooks`.
- CLAUDE.md and AGENTS.md routing sections now use versioned sentinel
  markers (`<!-- BEGIN/END hybrid-search-mcp routing v1 -->`). Existing
  installs migrate automatically on the next `setup`. Idempotent —
  re-running `setup` on a current install produces no diff.
- Routing block now includes a self-justify rule (one-sentence tool
  choice per call) and a weak-confidence fallback contract. G4 manual
  replay (`benchmarks/router_replay_2026-05.md`) showed these rules
  were already being followed via qa_log priming; the durable value is
  pinning the contract in CLAUDE.md so it survives qa_log churn.

## [0.4.0] — 2026-04-23

**Memory integrity.** v0.3.0 guaranteed every turn persists; v0.4.0 keeps
those persisted turns *useful* over time. Three deterministic passes run
at every reindex — staleness, semantic dedup, archive TTL — so qa_log
stops being an append-only dumpster and becomes actual memory that
consolidates.

### Added

- **Staleness pruning** (`memory.integrity.detect_stale_qa`). qa_log
  files whose ``## Top results`` paths are *all* absent from the store
  DB are archived (not unlinked). Mirrors the v0.3.0 wiki orphan
  detector.
- **Semantic dedup** (`memory.integrity.detect_semantic_duplicates`).
  For every pair of qa_log chunks, compares cosine similarity from the
  already-indexed vectors. Pairs at or above threshold
  (default **0.90**) cluster via union-find; the newest member is kept,
  older members are archived. No re-embedding, no LLM cost.
- **Archive tier**. Every prune (auto-prune, qa-prune, staleness,
  dedup) moves files into ``<project>/.hybrid-search/qa-archive/
  YYYY/MM/*.md`` instead of unlinking. Archive entries older than
  ``archive_ttl_days`` (default **30**) are permanently removed on
  subsequent reindexes — cheap insurance against regret.
- **`qa-restore` CLI**. Brings an archived entry back into qa/. Accepts
  the stem, hash prefix (≥4 hex chars), or friendly id from
  ``qa-list``. Path-preserving restore.
- **`integrity` CLI**. Runs the full pass on demand. `--dedup-threshold`
  lets users tune sensitivity without editing config.
- **`qa-stats` v2**. Surfaces ``active`` / ``archived`` / ``recent
  archive (7d)`` / ``total ever`` counters alongside the existing
  by-type / by-month breakdown. New ``by trigger`` line shows how many
  of the active qa files came from each save path (``mcp_tool``,
  ``stop_hook``, ``user_prompt_submit``).
- **`[memory.integrity]` config block** — ``enabled`` (default true),
  ``dedup_threshold`` (0.90), ``archive_ttl_days`` (30).
- **`VectorEngine.get_vector(chunk_id)`** — surfaces the stored HNSW
  vector to callers that need pairwise cosine without going through
  ``search()``. Used by the dedup pass.
- **Plan doc** `docs/plans/2026-04-23-v0.4.0-memory-integrity.md` with
  architecture, stages, verification gates, and risk register.
- Tests: 23 new in `test_memory_integrity.py` covering archive /
  staleness / dedup / purge / restore / stats. Full suite:
  **845 passing**.

### Changed

- Reindex tail order: `auto_prune` → `wiki_cleanup` → `integrity_pass`
  → `archive purge`. Independent passes; each skips silently when
  applicable sub-state is absent.
- `_ensure_gitignore_entries` now auto-patches ``.hybrid-search/
  qa-archive/`` so archived qa files never leak into git.

### Verification

Ran the full G-gate sweep:

- G1 (staleness): unit suite + single-file smoke → archived correctly
- G2 (dedup): live 3-identical-plants smoke → 1 kept, 2 archived
- G3 (archive TTL): 45-day-old mtime-forge → purged on next pass
- G4 (existing tests): 822 → 845 (+23, 100% pass)
- G5 (new tests): 23 in `test_memory_integrity.py` alone
- G6 (gitignore): ``.hybrid-search/qa-archive/`` auto-added on setup
- G_integrity (valuein live): no new stale or dedup pairs on clean
  run — environment already healthy post-v0.3.0 cleanup

### Non-goals (unchanged from plan)

- No LLM-based summarisation
- No cross-project qa consolidation
- Existing qa_log markdown format stays backward-compatible (additive
  frontmatter only; v0.2.x files still parse cleanly)

## [0.3.0] — 2026-04-23

**Deterministic Memory Layer.** v0.2.0 left two leaks: qa_log save only
fires when Claude chooses the MCP tool (stochastic), and wiki pages
accumulate orphans as source files disappear from the index
(gitignore drift, deletions). v0.3.0 closes both with two new hooks and
automated wiki cleanup — every user–Claude turn persists regardless of
tool choice, and every reindex purges orphan wiki pages.

### Added

- **`Stop` hook** (`hybrid_search.hooks._handle_stop`). Fires at the end
  of every Claude turn; parses the transcript JSONL to find the last
  user prompt + assistant activity, writes a qa_log entry tagged
  ``trigger: stop_hook``. Respects ``stop_hook_active`` to avoid
  continuation loops. Dedups against recent MCP-tool saves (5-second
  window + query hash match) so turns that DID call
  ``hybrid_search`` aren't double-persisted.
- **`UserPromptSubmit` hook** (`_handle_user_prompt_submit`). Fires when
  the user submits a prompt; classifies as exploratory via KO/EN
  keyword heuristics (`어떤`/`어떻게`/`구조`/`how`/`explain`/...) plus
  memory-intent markers (`지난번`/`previously`/...) that bypass the
  length gate. Exploratory prompts trigger an on-the-fly
  ``hybrid_search`` call; top-10 results are injected as
  ``hookSpecificOutput.additionalContext`` and saved to qa_log with
  ``trigger: user_prompt_submit``. Slash commands, bash pass-through,
  `@file` references, and short single-token prompts short-circuit
  before any search.
- **Orphan wiki auto-cleanup** (`hybrid_search.wiki_cleanup`). At the
  end of every reindex, compares each wiki page's ``## Files`` refs
  against the store DB's ``relative_path`` set; pages whose references
  are *all* absent from the DB are deleted. Protects against gitignore
  drift (files excluded from the index but still on disk) and actual
  file deletion. Available as a standalone CLI via
  ``hybrid-search-mcp wiki-cleanup [--dry-run] [--verbose]``.
- **qa_log format v2**: optional frontmatter fields ``trigger``,
  ``tools_used``, ``answer_chars``. Backward-compatible — v0.2.x
  records (without these fields) still parse cleanly.
- **Stronger `CLAUDE.md` routing section**: imperative wording
  ("반드시 이 순서로", "예외 없이") plus explicit
  ``mcp__hybrid-search__hybrid_search`` tool name and trigger-word
  tables per question category. Replaces the descriptive v0.2.x
  "의도 기반 라우팅" section on re-setup.
- **`install-memory-hook` upgrade**: now installs all four hook types
  (PreToolUse, SessionStart, UserPromptSubmit, Stop). Existing
  installs with stale paths are refreshed in place. Idempotent.
- **`scripts/wiki_bloat_audit.py`** gains a `--delete` flag with a
  DB-based orphan detector (previously disk-only, which undercounted
  gitignore-drift zombies by an order of magnitude).
- **Plan doc** at `docs/plans/v0.3.0-deterministic-memory.md` with
  goals, design, stages, verification checklist, risk register.
- Tests: 32 new (`test_memory_hook.py` +TestStopHook +TestUserPromptSubmitHook
  +TestExploratoryClassifier, `test_wiki_orphan_cleanup.py`).
  Full suite: **822 passing**.

### Changed

- `qa_log.record()` accepts a ``trigger`` argument (default
  ``"mcp_tool"`` preserves prior behaviour). Adds ``record_turn()``
  for non-MCP saves.
- `install_memory_hook()` returns ``{added, updated, path, status}``
  — ``updated`` counts stale-path refreshes that were rewritten in
  place. CLI output distinguishes installed vs refreshed blocks.

### Fixed

- **valuein_homepage cleanup**: 765 orphan wiki pages removed
  (2,584 → 1,819 pages, ≈30% reduction). Almost all were
  ``mindvault-out/*`` or ``docs/content_docs/학습/*`` pages that
  had been excluded from the index by `.gitignore` additions but were
  never pruned.
- Stop hook's transcript parser skips local-command stdout,
  command-message envelopes, and system-reminder blocks — only
  genuine user prompts survive the filter.

### Notes

- The bench (`benchmarks/run_compounding_bench.py`) drives the
  orchestrator directly, so it does *not* exercise the v0.3.0
  Stop / UserPromptSubmit guarantees (those only fire inside Claude
  Code). Re-run numbers post-cleanup show Track A identity memory
  surface unchanged at 80 %; Track B paraphrase dropped from 65 % to
  50 % in this environment, attributable to the 30 % fewer wiki
  chunks now in the index. The guaranteed-save property is verified
  by unit tests (``TestStopHook`` suite) rather than the compounding
  bench.
- Non-goals preserved: no MCP tools added; existing qa_log files
  remain readable; module_synth page-generation algorithm untouched.

## [0.2.0] — 2026-04-22

**Memory Layer, evidenced.** v0.1 introduced the qa_log compounding loop
but made no measurable claim. v0.2 closes that gap with a benchmark, disk
retention, and automatic memory consultation hooks — the three pieces that
turn "it works on my machine" into a shippable product.

### Added

- **Compounding benchmark** (`benchmarks/run_compounding_bench.py`,
  `benchmarks/compounding_pairs.json`). LongMemEval / LoCoMo-inspired
  session-separated Q1a → Q1b methodology with leakage split. Two tracks:
  identity re-query (upper bound) and paraphrased follow-up (realistic
  case). Reports memory surface rate, answer-found rate, gold recall@10
  regression guard, with cold/warm deltas per category. Safe to run on
  a live project — the script backs up and restores `.hybrid-search/qa/`
  around the experiment.
  - First run on valuein_homepage (20 pairs, 1,307 files):
    - Identity: answer_found **80% → 95%** (+15pp), memory surface
      **0% → 80%** (+80pp), gold recall@10 flat within noise (−1.7pp).
    - Paraphrase: answer_found **75% → 95%** (+20pp), memory surface
      **0% → 65%** (+65pp).
    - Non-leaky subset (15 pairs): answer_found **73% → 100%**.
- **Auto-prune on reindex** (`[memory]` config section, default on).
  journald-style two-ceiling retention (`retention_days=90`,
  `max_files=2000`). First activation is a dry-run — the user confirms
  via `qa-prune --confirm-first-run` before the policy actually deletes
  anything. Opt-out via `auto_prune=false` in `config.toml`.
  - New reader primitives: `reader.select_over_count`,
    `reader.prune_keep_latest`, `reader.auto_prune`.
- **PreToolUse + SessionStart memory hook** (`hybrid-search qa-hook`,
  `hybrid-search install-memory-hook`). Matches Graphify's pattern: a
  one-time SessionStart summary + per-Grep/Read contextual nudges, both
  returning the v2.1.9 `hookSpecificOutput.additionalContext` JSON so
  Claude sees the hint in-context before running the tool. Hooks are
  silent when they have nothing to say (noise patterns, no matches),
  capped at 800 chars per injection. `install-memory-hook` merges into
  `.claude/settings.local.json` non-destructively — existing hooks are
  preserved, re-running is idempotent.
- **`MemoryConfig`** in `hybrid_search.config` — `auto_prune`,
  `retention_days`, `max_files`, `require_first_run_confirm`.
- Default `config.toml` template now includes a `[memory]` block with
  inline documentation.
- Tests: 37 new (`test_memory_hook.py`, `test_qa_reader::TestPruneKeepLatest`,
  `::TestAutoPrune`). Full suite: **783 passing**.

### Changed

- `README.md` — hero claim ("search quality compounds with usage") now
  cites measured numbers instead of asserting. New sections:
  "Compounding benchmark (2026-04-22)", "Retention — Memory doesn't
  balloon your disk", "Automatic memory consultation — PreToolUse +
  SessionStart hooks". Package description in `pyproject.toml` updated
  to lead with "Memory Layer MCP for Claude Code".
- `cmd_reindex` gains a final-step call to `_run_auto_prune` (no-op when
  `[memory].auto_prune = false` or the qa dir is absent).

### Notes

- No breaking changes. Existing `.hybrid-search/qa/` directories are
  untouched on first reindex (dry-run gate); users must opt in once per
  project.
- Paraphrase track's non-leaky subset achieves 100% answer_found at the
  cost of a modest top-1 redistribution (gold code/doc sometimes drops
  one rank when a qa_log chunk surfaces). This is the expected trade-off
  for memory: the user gets both signals.

## [0.1.0] — 2026-04-21

Initial Memory Layer release. `qa_log` persistence default-on, 30-day
half-life decay, memory-intent boost (지난번에 / previously), secret
filter, per-project scoping. Details in `HANDOFF.md`.
