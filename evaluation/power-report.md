# Final power report

The qualified corpus meets every frozen family target at the pilot's paired
SD, with **0.81 power for verifiable and 0.82 for judgment confirmations**.
That holds only for the planned 0.40 change and the pilot's point estimate of
the spread. Validation and test have no spare families. At the upper end of
the spread's 95% interval, confirmations on the held-out splits have under
0.20 power. The held-out families cannot reliably detect a materially smaller
effect, including the largest improvement the judgment drafts leave room
for. Comparator reports label a comparison `underpowered` when its power is
unknown or its plan's target needs more families than it has.

## Inputs

The sizing inputs and family counts come from the
[corpus sizing and admission report](corpus-pilot.md). Both scorers target a
0.40 change in trajectory quality, with a 0.05 decision margin, a two-sided
alpha of 0.05 and a target power of 0.80. Each scorer's paired SD was estimated
from five development families. The SD is 0.163 for verifiable families and
0.294 for judgment families. Forge's `corpus_power` applied the comparator's
paired t model to those published SDs, which are rounded to three decimals.
It reproduces the frozen targets of 4 and 8 families and the 3–17 and 5–48
sensitivity ranges.

The private targets, evaluator bundle and qualification records stay with the
operator, so this report counts the families admitted on 1 December 2026.
On the private corpus, `forge check-splits --targets` prints power at the
pilot SD, any shortfall, and the family targets across the SD interval. It
excludes test families the confirmation ledger has retired. A family that
fails requalification counts until the operator removes it from the split
file and bundle.

## Power on the corpus

| Split | Scorer | Families (available/target) | Power at pilot SD | Power at upper SD bound | Families across the 95% SD interval |
| --- | --- | ---: | ---: | ---: | ---: |
| Development | Verifiable | 6/4 | 0.98 | 0.32 | 3–17 |
| Development | Judgment | 8/8 | 0.82 | 0.17 | 5–48 |
| Validation | Verifiable | 4/4 | 0.81 | 0.19 | 3–17 |
| Validation | Judgment | 8/8 | 0.82 | 0.17 | 5–48 |
| Test | Verifiable | 4/4 | 0.81 | 0.19 | 3–17 |
| Test | Judgment | 8/8 | 0.82 | 0.17 | 5–48 |

The upper SD bound is 0.468 for verifiable families and 0.845 for judgment
families. Five pilot families leave the spread poorly determined. The targets
are planning estimates, not a guarantee.

## Where the corpus falls short

**The test split has no slack.** Each confirmation retires every test family
it uses. One lost test family lowers power to 0.52 for verifiable and 0.75 for
judgment confirmations. A family is lost when a confirmation retires it or
when its evaluator fails requalification. The corpus therefore supports one
confirmation per scorer at target power. Every later confirmation needs 4
fresh verifiable and 8 fresh judgment test families.

**The planned effect is the smallest one the held-out splits can detect.**
At 0.80 power, their families detect a 0.40 verifiable or 0.39 judgment
change. The pilot's judgment drafts averaged 0.85, which leaves at most 0.15
room for improvement. With the 0.05 margin, eight judgment families have 0.13
power for that improvement. Against drafts of that quality, the judgment
families are powered only to detect a loss of about 0.40 or more.

**Smaller effects need far more families, if the spread carries over.** The
pstack validation plan used a 0.10 target effect with a 0.02 margin. If that
intervention had the checklist pilot's spread, the available families would
give it 0.11 power for verifiable and 0.10 for judgment confirmations. It would
need 35 verifiable or 108 judgment families per split, or 271 and 878 at the
upper SD bound. Detecting the full 0.15 judgment headroom with the 0.05 margin
needs 70 judgment families. Another intervention needs its own pilot. Where
both arms reach the scoring ceiling, harder tasks are needed, not more
families of the same difficulty.

**The pstack validation pilot gives no sizing.** Both arms scored 1.00, so its
paired SD was zero and its power is unknown. The
[validation pilot](pstack-validation-pilot.md) reports no winner. Its report
predates the `underpowered` field, and the comparator now labels a
zero-spread pilot underpowered.

## Families needed

| Goal | Validation | Test |
| --- | --- | --- |
| Hold the frozen targets at the pilot SD | none | none, for one confirmation |
| Each further confirmation | none | 4 verifiable and 8 judgment fresh families |
| Hold 0.80 power across the 95% SD interval | 13 verifiable and 40 judgment more | 13 verifiable and 40 judgment more |
| Size for a 0.10 effect with a 0.02 margin, at the pilot SDs | 31 verifiable and 100 judgment more | 31 verifiable and 100 judgment more |

The cheapest next step is a larger development pilot. It would narrow the SD
interval before any new held-out families are authored. Each new family must
pass the qualification in the corpus report before it counts. A comparison
plan that states its intended effect and frozen spread reports
`"underpowered": true` until its families reach the target.
