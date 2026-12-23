# `acco benchmark`

Evaluate recorded paired tasks with supplied model rates.

## Synopsis

```bash
acco benchmark <manifest> --rates FILE [--require-publishable] [--require-savings]
acco benchmark <manifest> --print-task-definition-hash
```

## Arguments and options

- `manifest` — paired benchmark artifact.
- `--rates` supplies pricing JSON and is required for evaluation.
- `--require-publishable` enforces frozen broad-protocol requirements.
- `--require-savings` checks the same protocol and the paired outcomes. It
  requires at least one shared solve and zero lost baseline solves. The
  95% task-cluster intervals for total token reduction, total cost reduction
  and cost-per-success reduction must all have positive lower bounds.
- `--print-task-definition-hash` prints the freeze hash without evaluating costs.

## Exit codes

Exit code `0` means the requested checks passed. Code `1` indicates malformed
evidence, invalid rates or a failed requirement. Use `--require-savings`
alone to retain the JSON report on a failed savings or protocol check.
Malformed inputs and `--require-publishable` protocol failures stop evaluation
before the report is printed.

## Output contract

Evaluation returns JSON. Printing the task-definition hash returns one hash.
See [Machine-readable contracts](../JSON_OUTPUTS.md#legacy-benchmark-always-json).

When experiment runs contain ACCO 1.24 runtime evidence, the JSON result also
includes `evidence.runtime_activation`: enabled-run coverage, raw event/tool
counts, and the number of runs in which each measured runtime surface was
actually active. Activation is reported separately from cost-per-success and
does not create a causal feature claim.

## Authoritative runtime help

Run `acco benchmark --help` for argparse's exact usage text for the installed version.
