# Corpus sizing and admission

The corpus uses a fixed target of four verifiable families and eight judgment
families per split. These estimates plan for a 0.40 absolute change in trajectory
quality, a 0.05 decision margin, two-sided alpha of 0.05, and 0.80 target power.
They apply to one-step tasks and the repeat budget used in the pilot.

## Sizing

The pilot used five independent development families per scorer, two paired
generations per family, and two blinded ratings per judgment artifact. A local
Qwen2.5-Coder 3B model generated a first draft and a fresh response with an
output-contract checklist. A separate local Qwen2.5 7B model applied the
judgment rubrics. Both generation arms had the same task, seeds, temperature,
and token cap. Forge evaluated the submissions through its isolated runner.

An earlier self-revision pilot produced equal verifiable scores in every pair,
and Forge returned no target. The checklist contrast was frozen after that
result and before generating its treatment submissions. It reused the original
committed drafts as controls and produced positive spread estimates for both
scorers. The comparator reports were committed before collecting any validation
or test tasks. Each split uses the same development pilot for its scorer.

| Scorer | Observed paired SD | Families per split | Sensitivity at the SD interval bounds |
| --- | ---: | ---: | ---: |
| Verifiable | 0.163 | 4 | 3–17 |
| Judgment | 0.294 | 8 | 5–48 |

Sensitivity uses a model-based 95% interval for the paired SD from five family
differences. The counts are planning estimates. A different intervention,
smaller effect, or longer trajectory needs its own sizing. The judgment drafts
averaged 0.85, leaving room for at most 0.15 improvement over those drafts. The
0.40 target can represent a loss of that size in this setting.

## Admitted families

| Split | Verifiable | Judgment |
| --- | ---: | ---: |
| Development | 6 | 8 |
| Validation | 4 | 8 |
| Test | 4 | 8 |

Forge checked 50 catalog assignments. The 38 admitted families each have an
evaluator that scored the known-good reference above the near-miss and the
near-miss above the broken reference. Judgment qualification uses the same
local rubric judge and repeat budget as the pilot. Some judgment controls
received partial credit, and every family met the strict ordering requirement.
One development calibration initially tied. Its revised near-miss omits one
required decision, and the private record retains both results.
Test evaluators were qualified against reference submissions without reserving
their holdouts.

The development set includes two tasks seeded before public fixes, one from
Forge history and one from a closed Forge Dashboard issue. Run manifests
verify both starting commits. The validation and test tasks are newly
authored. Targeted public issue and code searches found no matching solutions
for those tasks. [Forge #12](https://github.com/poipoi300/forge/issues/12) ·
[Forge Dashboard #14](https://github.com/poipoi300/forge-dashboard/issues/14)

Prompts, reference submissions, evaluator bundles, screening records, pilot
manifests, and judge receipts are versioned in the operator's local private
Git repository. The private qualification check verifies the current bundle
and reference submissions against the stored evidence before counting families.
