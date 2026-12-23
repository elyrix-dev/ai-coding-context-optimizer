# ACCO cost reduction plan

**Decision for the next release** — Aim for 20% lower equivalent API cost per independently solved task with the same model. Keep every baseline solve in the paired evaluation and require a reduction in total tokens. This is a proposed target. The current evidence supports a smaller tool context on the replays below. End-to-end quality and billing impact remain open.

## Why this order

The [1.24.0 study](../benchmarks/e2e-swebench-24-1.24-fresh.frozen.result.md) measured 23.6% fewer total tokens and 19.5% lower equivalent API cost. Plain Claude Code solved **55 of 72** trials and ACCO solved **52 of 72**. Both solved 49. Six baseline wins disappeared and three different trials improved. The 95% interval for the change in success rate spans −9.7 to +1.4 percentage points. This study cannot establish equal quality.

The task contract ran in all 72 enabled trials. Recovery v2 ran in 28, the proxy was off and MCP was unused. The aggregate cannot identify which feature caused a given outcome. In particular, a proxy improvement alone cannot explain or repair those six losses. The [1.22.1 study](../benchmarks/e2e-swebench-24-subscription.frozen.result.md) measured 26.2% lower cost per solve and 58 of 72 solves in both arms on a different cohort. Keep the two studies separate.

### Project review

| Implementation reviewed | Finding | Design decision |
| --- | --- | --- |
| [ACCO at the starting revision](https://github.com/elyrix-dev/ai-coding-context-optimizer/tree/285487578358065aa5a749896559b44c1b86cdd5) | Hooks, the context router and the provider adapter can touch the same output. A warm prefix previously disabled provider deduplication. | Protect explicit reads and recovery throughout the pipeline. Factor exact duplicates in request order. Measure the final text including recovery instructions. |
| [Codico provider integration](https://github.com/elyrix-dev/codico/blob/be3b1e5d8b1884498a6d3d17eec41f4cbe25d9b3/src/accoProviderOptimizer.ts) | The client submits a copy to a local optimizer and can fall back to the original. Character counts alone cannot give billed savings. | Keep the endpoint and defaults compatible. Compare the returned copy with the original, then reconcile actual provider usage per completed task. |
| [RTK cache alignment](https://github.com/rtk-ai/rtk/blob/a73d9bb7546d175c1fcf2cf3bc9a0dd3e1bd6caa/proxy/src/pipeline/cache_align.rs) | Stable anchors and existing cache controls matter when a request grows. | Test append-only history for prefix stability. Measure cache reads and writes before enabling additional cache controls. |
| [Context Mode query handling](https://github.com/mksglu/context-mode/blob/a5ad4c507cd70da545193434b47b007debfb1943/src/core/hooks/handle-query.ts) | Rare terms can focus a local result set. | Evaluate rare symbols and paths as retrieval signals, with exact source ranges and a fallback for ambiguous matches. |

## Implemented in this change

| Problem | Change | Regression check |
| --- | --- | --- |
| A later identical result expanded again when a conversation grew. Tool names, errors and read requests received inconsistent protection. | Share tool traversal across supported provider formats. Keep a recoverable pointer for later exact duplicates. Skip protected results in both passes. | [Provider and prefix tests](../tests/test_content_router_live_zone.py) |
| The 40-line hook threshold skipped entire minified API responses. | For successful short JSON of at least 4,096 characters, store repeated ordered field names once. Keep every row, value, duplicate and null. Reject ambiguous keys and numbers that would round. | [Record reconstruction and opt-out tests](../tests/test_dense_json.py) |
| Old output could replace a new failure, or be referenced after a session reset. Recovery requests could get compressed again. | Require a session and clean success for cross-turn reuse. Reset deduplication with lost history. Pass through direct page and recovery requests. | [Session tests](../tests/test_session_efficiency.py) and [native hooks](../tests/test_native_hooks.py) |
| A small saving could disappear after adding instructions. Logs, diffs and Docker builds could lose decisive details. | Include marker overhead in the acceptance check. Preserve late and nested failures, ordered and repeated edits, failed build steps and Dockerfile frames. Leave unsupported diffs intact. | [Router](../tests/test_context_router.py), [content](../tests/test_content_engine.py) and [processor tests](../tests/test_output_processor_expansion.py) |
| Outdated price verification blocked cost routing. The old model check could match a variant. A setup test touched the real home directory. | Rechecked the five packaged models against [standard Claude pricing](https://platform.claude.com/docs/en/about-claude/pricing) on 2026-12-23. Rates and the 30-day expiry stay unchanged. Match full model names and isolate test configuration. | [Price checks](../tests/test_pricing_registry.py) and [setup tests](../tests/test_native_hook_setup.py) |
| Equal aggregate solve rates can hide lost solves. A run could omit a declared repeat and still pass the minimum. | Validate declared repeat counts. Add [`--require-savings`](commands/benchmark.md) with a per-pair quality check and confidence intervals. | [Benchmark tests](../tests/test_benchmark_evidence.py) |

## What the local replay measured

The same [replay script](../scripts/replay_context_savings.py) was run against the starting revision and this change with `tiktoken` 0.14.0 and `o200k_base`. Lower is better. The last column compares the candidate with the previous implementation.

| Input | Raw tokens | ACCO at `2854875` | Candidate | Fewer than previous |
| --- | ---: | ---: | ---: | ---: |
| 86 captured CLI outputs across three corpora | 11,017 | 8,979 | 7,657 | **14.72%** |
| One synthetic API response, 300 records | 9,003 | 9,003 | 4,285 | **52.40%** |
| Six synthetic requests with repeated results | 58,062 | 58,062 | 34,113 | **41.25%** |

- The CLI result is **30.50% below raw stdout**. Only 8 of 86 captures changed. The previous version changed five. Docker captures informed the fix, so these are regression fixtures. The check covers designated critical lines, failing Docker instructions and source locations. Both local recovery paths restored the changed outputs.
- The hook counts cover stdout with both recovery notes. A fixed-width digest replaces the random page ID for repeatability. They exclude unrelated prompt text and any subsequent model calls.
- The JSON check reconstructs all ordered records. The history check counts each complete serialized request, verifies the prior prefix and restores every original tool result. Repeated prefixes may be billed at a different rate.
- A second local encoding, `cl100k_base`, gave 8,918 → 7,617 tokens on the CLI outputs. Neither encoding measures actual Claude usage. Do not combine the three scenarios into a single savings estimate.
- The two frozen output suites passed 7/7 and 40/40. The 25 internal retrieval tasks retained full file and symbol recall. The six-task external set met its existing floors, with 1.000 file recall, 0.833 symbol recall and 0.667 symbol recall within the expected files.

### Reproduce without a model call

Use an editable installation of the checkout. The default estimator needs no tokenizer. The optional encoder may download a vocabulary on first use. The external retrieval check downloads pinned source repositories if missing.

```bash
python -m pip install -e '.[dev]'
python -m pytest -q
python scripts/replay_context_savings.py --check
acco output-replay benchmarks/output-quality-session-v17.frozen.json --require-frozen
acco output-replay benchmarks/cli-output-compression-ratchet-v1.frozen.json --require-frozen
acco evaluate benchmarks/context-quality.json --path . --max-tokens 6000
python scripts/check_holdout.py benchmarks/holdout-external.floor.json

python -m pip install tiktoken==0.14.0
git worktree add --detach ../acco-control 285487578358065aa5a749896559b44c1b86cdd5
PYTHONPATH=../acco-control/src python scripts/replay_context_savings.py --encoding o200k_base
python scripts/replay_context_savings.py --encoding o200k_base --check
```

## Retrieval and call replay

Compared with [the previous merge](https://github.com/elyrix-dev/ai-coding-context-optimizer/commit/bd6a217b882233d89e4ac04fea59408bd4e9316e), the updated packer finds more of the requested symbols in the right files at both tested budgets. It spends roughly the same number of estimated tokens. These results cover 117 tasks in 24 pinned repositories from external suites [1](../benchmarks/holdout-external.json), [2](../benchmarks/holdout-external-2.json), [3](../benchmarks/holdout-external-3.json) and [4](../benchmarks/holdout-external-4.json). All four suites informed development or regression diagnosis.

| Limit per task | Tasks with every expected symbol in its file | Mean symbol recall in expected files | Mean file recall | Total estimated pack tokens |
| --- | ---: | ---: | ---: | ---: |
| 6,000 | 80 → 88 | 74.36% → 79.06% | 97.44% → 97.44% | 700,439 → 700,276 |
| 3,000 | 76 → 87 | 70.51% → 78.63% | 96.58% → 96.58% | 350,094 → 350,143 |

For a common callable name, a match on the full module name can identify the implementation when it adds independent evidence. A test double alone cannot trigger that rule. A single adjacent letter swap in a method name can contribute evidence when the query explicitly names the containing type and there is a unique correction.

At 6,000 tokens both Zod misses were ranking issues within the right files. Short documentation comments and compound operation names help distinguish similar declarations. Including a thin wrapper's uniquely identified helper recovered a Lodash target. Fitting compact declaration windows to the cost of the clipped result recovered targets in Flask, Tornado, Socket.IO and Jinja. The method spelling check recovered an Axum target. No task lost file or scoped symbol recall at either budget. A visible declaration alone cannot establish that the agent has enough evidence to solve the task.

The [offline call replay](../scripts/replay_retrieval_calls.py) replaces model and counting services with deterministic substitutes. The following workloads measure different operations and should be kept separate.

| Workload | Previous | Updated |
| --- | ---: | ---: |
| Six Smart Reads with two focused requests, two broader requests and two after an edit | 6 selector calls | 2 selector calls |
| Cold three-view semantic query including three source chunks | 4 encoder batches | 2 encoder batches |
| Warm repeat of the same query | 0 batches | 0 batches |
| One edited chunk out of three | 3 re-embedded | 1 re-embedded |
| Two distinct inputs counted twice each on one exact counter | 4 count calls | 2 count calls |

All six Reads included the correct function body. The cold semantic query encoded the same six inputs on both revisions. A [loopback test](../tests/test_provider_retries.py) separately verifies that two overlapping, identically keyed text retries can make one upstream call and that subsequent calls start fresh. Actual billed savings and coding success still require a paired live study.

To repeat the call comparison, use an editable installation of the candidate. For each external suite, place its checkouts at the manifest-relative paths and exact revisions it specifies. Run the same command with both source directories and each limit. The holdout check validates the frozen task hash.

```bash
git worktree add --detach ../acco-before bd6a217b882233d89e4ac04fea59408bd4e9316e
for source in ../acco-before/src src; do
  PYTHONPATH="$source" python scripts/replay_retrieval_calls.py
  for suite in benchmarks/holdout-external{,-2,-3,-4}.json; do
    for limit in 3000 6000; do
      PYTHONPATH="$source" acco evaluate "$suite" --require-holdout --max-tokens "$limit"
    done
  done
done
```

## Next work in priority order

1. **P0 — Explain the lost solves.** Revisit the six baseline-only trials using the retained run traces where available. Otherwise replay those tasks as development cases. Compare plain, task contract only, hook filtering only and combined configurations. Record the first missing source span, lost diagnostic, extra recovery, early stop or missed verification. Require a regression test for each reproducible omission. Do not use these trials for a new headline.
2. **P1 — Validate retrieval on unseen tasks.** The two original scoped misses now pass. Freeze a fresh mixed-language set with exports, aliases, overloaded declarations and callers before running either version. Check whether the implementation body and required dependencies are visible, then compare scoped recall and recovery requests at equal budgets.
3. **P1 — Measure the complete provider path.** Replay Codico sessions with the original model and schemas. Separate hook-only, provider-only and combined runs. Track input, output, cache writes by TTL, cache reads, retries, recovery calls, fallback rate and p95 latency. Reconcile one usage record per provider request. Never sum savings reported independently by hooks and the proxy. Reject prefix churn, missing tool IDs and transformations that increase total task spend.
4. **P2 — Validate a release candidate on unseen work.** Freeze at least 24 new tasks, three randomized paired trials each, exact host and model, prompts, revisions, limits and independent hidden tests. Isolate histories. Include multi-file edits, failing builds and API-heavy tasks. Keep the plain and optimized arms comparable. Collect a blind patch review for correctness, scope and maintainability. Reserve an explicit spend budget before live execution.
5. **P2 — Roll out one change at a time.** Start with a small opt-in cohort. Compare cost per verified solve, retries and recovery against the same-model control. Disable the offending feature if a verified regression appears. Keep cheaper-model routing off during this comparison. Recheck pricing with `python scripts/check_pricing_registry.py --live` before the 30-day window expires.

### Release decision

Divide **all** measured cost, including failed attempts, by independently verified successes in each arm. Keep failed attempts in token totals too. Evaluate an existing run manifest using `acco benchmark runs.json --rates rates.json --require-savings`. This command reads transcripts and never launches a paid run.

The strict check requires the frozen protocol, at least one shared solve, no baseline-only success and strictly positive lower bounds of the 95% task-cluster intervals for total token reduction, total cost reduction and cost-per-success reduction. The proposed 20% target and blind review remain separate release decisions. A passing verifier cannot guarantee identical patch quality or predict savings on another workload.

For rollback, set `ACCO_DENSE_JSON=0` for short JSON, `ACCO_CROSS_TURN_DEDUP=0` for session reuse or `ACCO_PROVIDER_HISTORY_DEDUP=0` for configured provider history reuse. For direct library calls, pass `deduplicate_history=False`. Use the original unmodified request as the control.
