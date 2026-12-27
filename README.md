# forge

A system for taking projects from specification to shipped software with quality
enforced along the whole lifecycle — and for measuring how changes to the system
itself affect that lifecycle.

## The idea

A project is a **trajectory, not an artifact**. No repo is right after one
iteration; what matters is that every iteration moves inside an area that gets
more and more sharply defined over time. The definition comes from two kinds of
rules:

- **Deterministic gates** — formatters, linters, type checkers, tests,
  diff-coverage thresholds. Cheap, objective, run on every commit and push.
- **Non-deterministic gates** — agent review passes judging design, flexibility,
  performance, and presentation against the project's spec and preferences.
  Subjective, but repeatable enough to trend.

The intended default routine for a new project:

1. **Intake** — collect details, specification, and preferences.
2. **Generate** — produce a repo skeleton: README, CI, gates wired up.
3. **Iterate** — build, test against both rule kinds, edit until compliant.
4. **Tighten** — as the project matures, the acceptable area shrinks: thresholds
   rise, review criteria sharpen, new gates appear.

## North stars

**Flexibility** · **Performance** · **Quality** (including presentation).

A meta-goal sits above these: the system should make it possible to **compare
the impact of different changes** on a project's trajectory. How fast and how
easily can an agent make a correct change in the codebase? Changes to CLAUDE.md,
skills, gate thresholds, or repo structure should be evaluable by their effect
on that answer.

## What's here now

The deterministic gate layer, published for projects to use by reference.

| Piece | Purpose |
|---|---|
| `.pre-commit-hooks.yaml` | forge's gate hooks: repo hygiene, the TODO gate, and tests under coverage with ≥90% required on changed lines |
| `src/forge/hooks/` | The hooks' implementations |
| `.github/workflows/gates.yml` | Reusable CI: every hook on each platform lane, then one coverage gate over all lanes' merged reports |
| `.pre-commit-config.yaml`, `.github/workflows/ci.yml` | forge's own gates, run from this checkout |

## Using forge from a project

A project never copies forge's files. It pins a forge commit in two places
and moves both pins together. forge is public, so neither needs a
credential. Workflows that call an older `gates.yml` with a `forge-token`
secret must drop that `secrets:` mapping in the same change that moves the
pins, because the current workflow no longer declares it.

`.pre-commit-config.yaml`:

```yaml
default_install_hook_types: [pre-commit, pre-push]
default_stages: [pre-commit]
repos:
  - repo: https://github.com/poipoi300/forge
    rev: <forge commit SHA>
    hooks:
      - id: trailing-whitespace
      # ... the other hygiene hooks and no-todo ...
      - id: gitleaks
      - id: osv-scanner
      - id: semgrep
      - id: tests-and-diff-coverage
        args: [--python]  # --python, --rust, and/or --bun (with --bun-dir <dir> if nested)
```

`.github/workflows/ci.yml`:

```yaml
on: [push, pull_request]
permissions:
  contents: read
jobs:
  gates:
    uses: poipoi300/forge/.github/workflows/gates.yml@<forge commit SHA>
    with:
      scanners: true
      apt-packages: libfoo-dev
      rust: true
      cargo-tools: cargo-nextest@0.9.151,cargo-llvm-cov@0.9.1
```

The workflow's inputs are listed at the top of `gates.yml`. Each lane runs
the commit stage and the push stage on its platform; the coverage hook
collects that platform's reports, and a final job merges every lane's
reports, so a line counts as covered when any platform runs it.

Install `gitleaks`, `osv-scanner`, and `semgrep` on `PATH` for local pushes.
Gitleaks scans committed history and redacts findings. OSV-Scanner checks
resolved dependencies against the OSV database. Semgrep uses the rules shipped
at the pinned Forge revision and runs with telemetry disabled. CI installs the
scanners on Linux x64 and ARM64, macOS ARM64, and Windows x64 when
`scanners: true` is set.

The coverage hook needs coverage.py to record repository-relative paths and
to know the project's first-party code, so lanes merge and a module no test
imports still counts. It refuses to run without both:

```toml
[tool.coverage.run]
relative_files = true
source = ["src"]  # directories, not package names

[tool.coverage.report]
include_namespace_packages = true
```

Locally the hook tests the checked-out tree, so it refuses a push of any
other ref or with staged, unstaged or untracked changes; push from a clean
checkout of what you push. pre-commit hands a pre-push hook only the first ref of a multi-ref
push, so push one ref at a time. Call `gates.yml` once per
workflow run: its artifact names are per run.

### README screenshots

`forge screenshots run` regenerates a project's README images. It reads
`docs/screenshots/screenshots.toml` and fetches the fixtures, each checked
against its sha256. It runs the setup commands (build the app into
`{cache}`, which survives between CI runs), then captures every shot on its
own private desk. A desk is a headless sway with Xwayland. It lives in a
fresh runtime directory, with a throwaway `HOME` and `TMPDIR` and ALSA null
audio. Its processes see only an allowlist of the caller's variables
(locale, `PATH`, GPU driver selection), so no session socket address
reaches them. Setup commands get the caller's environment minus its
display, compositor, bus and audio variables, and ALSA null audio. Without
`SSH_AUTH_SOCK`, setup cannot fetch git dependencies over ssh through the
agent; gpg-agent stays reachable at its fixed path, so a setup command that
signs could open pinentry on the caller's display. After setup, the run enters
its own user, network and mount namespaces, which cut abstract sockets
(such as the caller's Xwayland) and the network. `network = "host"` skips
that step, for hosts without unprivileged user namespaces; abstract sockets
are then reachable. A path socket under the caller's runtime
directory stays reachable to an app that names it itself: the harness runs
trusted code, not a sandbox. An image is rewritten only when enough pixels
changed beyond the threshold, so a rerun that looks the same commits
nothing. Changing `format` writes a new file beside the old one; delete the
old image and update the README yourself.

```toml
format = "webp"            # png (default), webp or jpeg; lossy keeps photos under size limits
quality = 90

[desk]
width = 2580
height = 1720
scale = 2                  # {scale}; the app applies it (GPUI_X11_SCALE_FACTOR, WINIT_X11_SCALE_FACTOR)

[[fixtures]]
url = "https://images.example.org/page-01.jpg"
sha256 = "<64 hex digits>"
dest = "books/Sample/01.jpg"   # under {fixtures}

[[setup]]
argv = ["cargo", "build", "--release", "--locked", "--bin", "app"]
env = { CARGO_TARGET_DIR = "{cache}/target" }

[[shots]]
name = "hero"                  # writes docs/screenshots/hero.png
files = [{ path = "{home}/.config/app/first-run-done" }]
services = [{ name = "api", argv = ["{cache}/target/release/api", "--port", "{port}"], ready = { port = "{port}" } }]
app = { argv = ["{cache}/target/release/app", "{fixtures}/books/Sample"], env = { GPUI_X11_SCALE_FACTOR = "{scale}" }, window = "App" }
steps = [{ key = "ctrl+2" }, { type = "filmstrip" }, { click = [160, 83] }, { look = [-300, 0] }, { wait = 2 }]
```

Steps are `key`/`keys` (with `gap`), `type`, `wait`, `move`, `click`,
`drag`, `look` (right-drag in small relative moves, for mouse-look
cameras) and `hold`, all in output pixels. A service's `ready` waits for a
`path`, a `port` or a `log` regex. Templates are `{repo}`, `{fixtures}`,
`{cache}`, `{run}`, `{home}`, `{xdg}`, `{port}`, `{scale}`, `{width}` and
`{height}`; `{{` and `}}` are literal braces and a lone brace is an error
(template values in a `log` regex match literally). Run it from a forge
checkout with `uv run --locked --extra screenshots forge screenshots run
--repo <project>`. `--changed-list FILE` writes the paths of the images it
wrote; `--run-dir DIR` puts the run's logs and captures, kept when a shot
fails, under `DIR`.

`.github/workflows/screenshots.yml` runs it after each push to the default
branch on a self-hosted GPU runner. That job builds your project, so its
token can only read. A second, GitHub-hosted job commits the images, and
accepts only the ones the scenario names. The caller sets a cancelling `concurrency` group, so the latest
merge's images win. Its header has the caller. The capture job refuses every event
but `push` and `workflow_dispatch`, because a pull request's code must never
run on that machine; on a public repository, also require approval for
every outside contributor's workflow runs before registering the runner.

### Search metadata

GitHub's default repository search reads a repo's name, description and
topics, not its README. `forge seo` keeps those fields in one file per
project, `forge.seo.toml`, and records whether people can find the repo:

```toml
schema = 1
repo = "owner/name"
description = "What it is, in the words people search for."  # up to 350 characters
topics = ["comic-reader", "image-viewer"]                    # up to 20
searches = ["comic reader linux"]                            # up to 10, tracked over time
```

A search is rejected when one of its words is missing from the name,
description and topics.

| Command | What it does |
|---|---|
| `forge seo check` | Validate the file and compare it with GitHub. Exits 1 when they differ; `--offline` skips GitHub. |
| `forge seo apply` | Write the description and topics to GitHub. Topics not in the file are removed. Refuses when `repo` is not the checkout's `origin`. `--dry-run` only prints the changes. |
| `forge seo snapshot` | Record stars, forks, traffic and the rank of each search among public repositories. |
| `forge seo report` | Compare the first snapshot with the latest and show when the metadata changed. |
| `forge seo metric NAME` | Print `views`, `visitors`, `clones`, `stars` or `searches-found` as a dashboard metric, taking the day's snapshot first if there is none. |

All but `metric` take several projects: `uv run forge seo report ../app ../library`.
The commands use the [GitHub CLI](https://cli.github.com/)'s account, which
needs push access to read traffic. `visitors` adds up each day's unique
visitors, so someone who returns on another day counts again.

Snapshots are kept in `$XDG_STATE_HOME/forge/seo` (default
`~/.local/state/forge/seo`), one directory per repository. GitHub deletes traffic
after 14 days, so a gap longer than that between snapshots loses days. To
follow a project on the forge dashboard, which reads metrics on a schedule
and charts them, add this to its `forge.project.toml`, with the forge commit
the project pins:

```toml
[[metrics]]
id = "searches-found"
label = "Searches that find this repo"
interval_s = 43200
source = { kind = "command", timeout_s = 300, argv = ["uvx", "--from", "git+https://github.com/poipoi300/forge@<sha>", "forge", "seo", "metric", "searches-found"] }
```

## Setup

```sh
uv sync --locked
uv run pre-commit install --install-hooks -t pre-commit -t pre-push
```

Use `uv run forge doctor` to see which host tools are installed and which
harnesses are available. On Arch Linux, doctor checks the package owner of
the executable selected by `PATH`. A copy with no package owner is marked
`unmanaged`. The report exits with status 1 when a required host or gate
tool is missing. Optional tools, unmanaged tools, and unavailable harnesses
are advisory.

Project manifests (`forge.project.toml`) can use the same declarations as
`forge.toml`. List host executables by name and group gate dependencies under
their gate IDs. A harness is available when its CLI and any tools in its
`required` list are present.

```toml
[requirements]
required = ["git"]
optional = ["gh"]

[requirements.gate.tests-and-diff-coverage]
required = ["git", "uv"]

[requirements.harness.pi]
cli = "pi"
```

Run `uv run forge doctor --manifest <project-directory> --json` to get the
same report for a project's declarations. Project reports check presence and
package ownership by default. With a trusted project and PATH, add
`--trust-manifest` to also run each executable's version command.

Run all gates manually:

```sh
uv run --locked pre-commit run --all-files
uv run --locked pre-commit run --hook-stage pre-push --all-files
```

## Evaluation runs

List the prompt projects with `uv run forge list`. Run two independent
trajectories with `uv run forge run habit-tracker --repeat 2`. A later
invocation of the same project also starts a fresh run. Add
`--through-step 1` to attempt only the initial prompt and first follow-up.

Each run writes `runs/<project>/<run_id>/meta/run.json`. Its versioned
manifest includes all planned steps, their outcomes, and the run's wall time.
The `meta` directory also contains each step's manifest and the stdout and
stderr logs for attempted steps. Log paths are relative to `meta`.
Successful steps seed the next workspace. After a failure, remaining steps
within the requested limit are marked `prior_step_failed`. Steps beyond the
limit are marked `through_step`. Skips have a null exit reason and no
workspace or logs.

Attempt outcomes are `ok`, `timeout`, `crash` (a signal or unclassified
nonzero exit), `gate_fail` (a reported gate rejection), and
`harness_error` (setup, launch, or a reported harness error). The run takes
the first failure's reason, or `ok` when all attempts succeed.

Harness wrappers can include `{telemetry_path}` in their command and write a
JSON object at that path before returning. Optional fields are `tokens`
(nonnegative integer), `cost_usd` (measured dollars), `quota_percent`
(measured share of a quota consumed by the attempt, from 0 to 100), and
`exit_reason` (`gate_fail` or `harness_error`). Forge also reads token
counts from Claude Code's single-invocation JSON results when
`telemetry_format = "claude-json"` is set. Claude reports its CLI dollar
total as a client-side estimate, so Forge leaves that measurement unknown
unless a wrapper supplies it.
[Claude Code cost tracking](https://code.claude.com/docs/en/agent-sdk/cost-tracking)

Unknown measurements are null with a false coverage flag. A measured zero
has a true flag. Run-level coverage counts attempts with a measurement for
each unit. `cost_usd_per_attempted_task` divides measured dollars by all
attempted steps, including failures, and is null when any attempt lacks
dollar coverage or when there were no attempts.

### Score a trajectory

Evaluated runs need Linux with [Bubblewrap](https://github.com/containers/bubblewrap),
working unprivileged user namespaces, and `prlimit`. Use a private evaluator
bundle owned by the operator:

```sh
uv run --locked forge run habit-tracker --evaluation evaluation/demo.json --harness fixture --through-step 0
```

The checked-in offline harness supplies the working initial habit tracker.
The initial step scores `1.0` and the trajectory scores `0.25` because the
other three steps are capped. For a live comparison, choose an offline agent
from `forge.toml` and supply your private bundle with `--evaluation`.

Forge mounts the agent workspace, prompt, and telemetry inbox in a fresh
sandbox. Configure the named harness in `forge.toml` to run offline. The agent
starts with a clean home directory and can receive named environment variables
through `--agent-env`. Candidate probes run in fresh copies of the submitted
workspace. Both sandboxes have isolated networks. Dependencies must be
available in the system toolchain or the submitted workspace. For arbitrary
untrusted workloads, run Forge on a dedicated worker with aggregate resource
quotas for the workspace, memory, and process count.

The bundle is JSON with a `projects` object keyed by project slug. Each value
is an array of step plans in prompt order, including any steps skipped by
`--through-step`. A step plan has one of these forms.

- **Verifiable** uses `interface` for the public product interface, `gate_files`
  for required workspace-relative files, and `cases` for the private probes.
  The agent exposes the app through an executable `./forge-app`. Forge checks
  that required files are regular, at most 2 MiB, and free of merge markers.
  Each case earns one point when all of its probes pass. A gate rejection
  zeros the step.
  - CLI cases specify `commands` as an array of `args` arrays wrapped in
    objects. Each runs as a new process against the same case workspace.
    Commands may assert exact `json` output and use `contains` or `excludes` to
    check substrings in generated files. A case may supply initial `files` as
    a mapping of relative path to contents.
  - HTTP cases specify `sessions` as arrays of HTTP requests. Each session
    starts the server with `./forge-app serve --unix-socket PATH` and uses the
    same case workspace. Requests specify `method`, `path`, and expected
    `status`, with optional `body`, `headers`, `json`, `response_headers`, and
    `capture` to bind JSON response fields for use in later URL paths.
- **Judgment** uses `rubric` for a list of pass criteria and `artifacts` for
  workspace-relative text files. Set a top-level `judge` argv array to a trusted
  judge that reads its rubric and artifacts from stdin. It receives no run ID,
  harness, workspace path, or telemetry and must return one JSON boolean per
  criterion. Run the judge without tools that can act on artifact instructions.

Forge scores each step in a separate process outside the agent and candidate
sandboxes. Each step's score is the fraction of its cases or criteria passed.
The trajectory score averages all planned steps, with failed and skipped
steps scoring zero. Writes to the reserved `/forge-evaluation` namespace by
the harness or candidate invalidate the entire trajectory. Its watched files
are empty decoys. Keep the real bundle outside the runner workspaces, seeded
repositories, and the sandbox's system mounts. Keep judge credentials and
active test cases private.

[The demonstration bundle](evaluation/demo.json) supplies 48 example cases
across 24 of the 48 existing prompt steps. Use its interfaces as examples and
choose private cases for actual comparisons. The run manifest records the
trajectory score, bundle SHA-256, and each step's status and point counts.

### Run a matched Council pair

`forge hillclimb` iterates on a project's initial task in two arms. Each arm
starts from the same empty workspace or pinned seed and gets the same number
of candidate attempts, model argument, and wall-clock limit per attempt
(`step_timeout_s` in `forge.toml`). Configure an offline harness that honors
the `{model}` argv placeholder and accepts `{prompt}` or `{prompt_path}`.
Use development or validation tasks for these runs.

```sh
uv run --locked forge hillclimb habit-tracker --harness offline-agent \
  --model fixed-model --candidates 3 --council /path/to/council \
  --feedback-evaluation /path/to/feedback.json --evaluation /path/to/final.json
```

For verifiable tasks both arms receive aggregate pass counts from the private
feedback tests. The highest-scoring feedback candidate in each arm is scored
on separate final cases. The bundles must share the public interface and gate
files and exercise distinct inputs. For judgment tasks, omit
`--feedback-evaluation`. The off arm gets no
evaluation feedback. After candidate generation, the blinded rubric judge
scores the candidates in shuffled order and selects each arm's best. Ties
favor the latest successfully scored candidate. Each new attempt starts from
its arm's latest usable workspace, with feedback tied to that workspace.

The on arm also receives Council feedback between candidates. The trusted
Council executable reads a JSON request from stdin with the public task,
interface, aggregate test result when available, and candidate artifacts
(the gate files and entrypoint for verifiable tasks, or the declared
artifacts for judgment tasks). It returns
`{"feedback":"A concrete revision to try next."}`. Use a self-contained
entrypoint that treats candidate artifacts as untrusted data.

The command prints the path to `meta/hillclimb.json`, which records each
candidate and its parent, verifies the matched conditions, and reports final
quality and total cost per arm. Council and rubric judge commands can report
cost by writing `{"cost_usd":0.05}` to `telemetry.json` in their temporary
working directory. Report the sum across all model calls made by the command.
A total is unknown if any attempted call lacks dollar telemetry. Candidate
failures, including tampering, count as zero. A matched run where no candidate
received Council feedback reports `no_treatment` and exits 1. It still
reports both arms' quality and cost. Include these assignments when pooling
matched runs. One pair gives a descriptive result. Judgment scores are also
used for selection, so they can be optimistic.

### Compare two harnesses

Use `forge compare` to estimate the quality difference and plan an
independent confirmation. Keep verifiable and judgment workloads in
separately named split plans if they need separate family targets. Use the
same evaluation bundle, step cap, and run budget in both arms. Published
installs need the `comparison` extra.

Write a JSON plan, using the bundle SHA-256 from the run manifests. Each
family contains all the project variants that share its underlying task.

```json
{
  "split": "validation-verifiable",
  "baseline": "control",
  "candidate": "treatment",
  "evaluation_revision": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "through_step": null,
  "target_effect": 0.10,
  "minimum_effect": 0.02,
  "alpha": 0.05,
  "power": 0.80,
  "runs_per_project": 2,
  "judge_repeats": 1,
  "families": {
    "ledger": ["ledger", "ledger-followup-variant"],
    "queue": ["queue"]
  }
}
```

```sh
uv run --locked forge compare pilot.json pilot-runs/*/*/meta/run.json --pilot
uv run --locked forge compare confirmation.json confirmation-runs/*/*/meta/run.json
```

The pilot averages repeats within each project, projects within each family,
and paired differences across families. It uses the earliest planned runs per
arm and project, ordered by start time and run ID, and lists surplus pilot
runs separately. It produces no winner. The report's `sizing` gives
`paired_sd` and `families_required` for the named split. A zero-spread pilot
leaves sizing unknown. The calculation searches up to one million families
using the paired t model, which assumes independent, approximately normal
family differences. Power is the probability of declaring the correct arm
at `target_effect`, given the pilot spread and the same repeat budget.

Before collecting confirmation runs, copy the pilot's positive `paired_sd`
into a plan with fresh, comparable families. Freeze the candidate, decision
rule, and budget, and use each held-out batch once. Use
`forge confirm --baseline CONTROL --harness CANDIDATE --decision-rule confirmation.json`
with the private split, prompts, evaluator bundle, and planned repeat counts.
Both arms run under the same holdout reservation. Forge ties their run
manifests to the plan file, so use that same file when comparing them.
Confirmation requires
exactly the planned run count for each project and arm. Forge checks the
task fingerprint across runs of each project. It covers all planned prompt
text, the seed commit, and the step timeout. Projects without a task
fingerprint appear in `unverified_projects` and yield descriptive results.

The report includes the plan SHA-256 and run IDs. It names a winner when the
two-sided (1 − alpha) paired t confidence interval clears `minimum_effect`
in that arm's favor. The default margin is zero. `underpowered` is true
unless the planning power at the report's family count meets the target.
Unknown power counts as underpowered. `sizing.families_short` gives the
number of additional families the target needs. The interpretation of
alpha depends on the paired t assumptions, which can be weak for a small
set of families with discrete or skewed effects. At zero observed spread
the interval and winner are null. Confirmations use the frozen spread for
planning power, including when the fixed budget is smaller than the target.

For judgment workloads, use `forge run --evaluation ... --judge-repeats N`
with at least two judge calls per artifact and at least two runs per
project to estimate both sources of variance. Configure the judge to
produce independent ratings. The report estimates judge variance from
repeated ratings of each artifact. It estimates run variance from the
spread of the repeated trajectory means after subtracting the judge
contribution, with a floor of zero. A missing variance estimate is null.
Evaluator errors are counted separately and leave the affected arm's
variance decomposition and the comparison's inference unavailable.

Each arm's report includes family-weighted quality, run and attempt exit
rates, and measured harness USD per attempted task. Failed runs and
attempts contribute to their respective denominators, and skipped steps
contribute zero to trajectory quality. Task cost is null if any attempted
task lacks dollar telemetry. Evaluator judge calls are outside harness
telemetry.

### Compare Claude Code with pstack

Use `claude-control` and `claude-pstack` with `--evaluation` on the
same validation tasks. Both arms use Claude Code with the same model,
effort, turn limit, tools, and starting workspace policy. The treatment
loads the pinned upstream Claude Code plugin from `forge.toml` read-only
and invokes `/pstack:poteto-mode` on every attempted step. Its run manifest
records `pstack_revision`.

Set `FORGE_CLAUDE_API_KEY` for Anthropic, or `FORGE_CLAUDE_AUTH_TOKEN`
for an authenticated Messages-compatible gateway at `FORGE_CLAUDE_API_URL`.
Forge keeps the credential on the host. The relay accepts only the configured
model and local input content, with a separate per-step request cap equal to
`claude_max_turns` for Messages and token counting. The agent and any shell
commands it starts stay in the isolated network namespace. Git pushes, PR
writes, and plugin file edits are blocked by isolation. Forge fetches the
exact plugin commit on the host and gives the treatment a read-only mount.

```sh
for arm in claude-control claude-pstack; do
  uv run --locked forge run VALIDATION_TASK_1 VALIDATION_TASK_2 \
    --harness "$arm" --splits /private/splits.toml --prompts /private/prompts \
    --evaluation /private/validation-bundle.json --repeat 2
done
uv run --locked forge compare /private/pilot.json RUN_MANIFESTS... --pilot
```

Use the arm names and the validation families in the comparison plan.
Pass the manifests for that plan's run budget. The report records the run IDs
used for each arm. To rerun the headless smoke test with Claude Code,
Bubblewrap, Git, and curl installed, run this command. It uses a scripted model
response on loopback and needs no model credential.

```sh
FORGE_TEST_CLAUDE=1 uv run --locked pytest -q test/test_claude_arms.py
```

The [validation pilot](evaluation/pstack-validation-pilot.md) records the
paired scores, input hashes, and eight run IDs.

### Check splits and confirm on fresh test material

[The versioned split file](evaluation/splits.toml) assigns the public
trajectories to development. Extend it in a private repository with entries
for the validation and test prompts. Keep each project's initial prompt and
follow-ups together. Give variants of the same project a shared `family`,
reruns or variants of a sequence a shared `trajectory`, and tasks from related
repositories, issue chains, or seed histories shared `history` labels. Forge
also groups pins from the same seed repository or with the same commit ID.

Each held-out entry also needs a screening record. Search for accessible
implementations, issue resolutions, patches, and answer keys before admitting
an item. Record the sources searched and the outcome in `screening`, and set
`accessible_solution = false` only when the screen found none. Prefer newly
authored private tasks for test. Keep development and validation material in
their original splits.

```toml
[projects.new-private-task]
split = "test"
family = "new-project-family"
trajectory = "new-private-task"
history = []
accessible_solution = false
screening = "New private prompt and fixture. Searched public issue and code indexes for the task and its solution."
```

Place the private prompt files in a separate directory, using the same naming
convention as `prompts/`. The private split file must also include the
registered assignments from the public catalog. Forge checks every prompt
step and full trajectory across split boundaries. It flags at least 85%
ordered token similarity or substantial reuse of four-word passages after
normalizing Unicode, case, and punctuation. Family, trajectory, and history
labels stay within a split. Private manifests can add history labels to
registered prompts. Screening and identification of related histories are
curator responsibilities.

```sh
uv run --locked forge check-splits --splits /private/splits.toml --prompts /private/prompts
uv run --locked forge run validation-task --splits /private/splits.toml --prompts /private/prompts \
  --evaluation /private/validation-bundle.json
uv run --locked forge confirm new-private-task --splits /private/splits.toml --prompts /private/prompts \
  --evaluation /private/bundle.json --decision-rule /private/decision.txt --harness pinned-candidate
```

Before collecting a corpus, freeze the comparison plans and six
`forge compare --pilot` reports in a private repository. Name each report
`<split>-<kind>.json` and use that name without `.json` for the comparison
plan's `split` label. The
splits are `development`, `validation`, and `test`. The kinds are
`verifiable` and `judgment`. Use development families for the pilot and
match the scorer and repeat budget to each target. A pilot without a usable
family count cannot set a target.

The [corpus sizing and admission report](evaluation/corpus-pilot.md) records
the current targets, qualified family counts, and assumptions. The
[final power report](evaluation/power-report.md) gives the corpus's power and
the families it still needs.

```sh
uv run --locked forge check-splits --splits /private/splits.toml --prompts /private/prompts \
  --evaluation /private/corpus-bundle.json --targets /private/targets
```

This reports available and required independent families for every split
and scorer, and exits 1 if any target falls short. Each line also gives the
confirmation power on the available families and any shortfall. It also
gives the family target at each end of the (1 − alpha) chi-square interval
for the pilot's paired SD. The command needs the `comparison` extra.
The bundle must cover every held-out trajectory, with a scoring plan for
every step. Development prompts can stay in the catalog without a plan.
Related trajectories share one scorer and count together as one family.
Retired tests do not count toward a fresh confirmation.

Qualify each evaluator before counting its family. Run the evaluator on a
known-good, a near-miss, and a broken submission for every step, and record
the scores and bundle revision. Require strictly descending scores. For
judgment steps, score those artifacts with the same blinded judge and repeat
budget planned for the corpus. Score reference submissions directly with
`forge.evaluator.score_step` so the holdout remains available for a future
confirmation. Keep references, probes, rubrics, and results private.

Regular runs can select development and validation projects. `run --all`
skips test projects, which are reserved for `confirm`. When the catalog
includes test projects, regular runs require `--evaluation` for isolation.
Ad hoc `run --prompt` material is recorded as development.
Keep test prompts, split files, decision rules, and bundles outside workspace
directories, seed snapshots, and sandbox system mounts. Use a separate
worker or account for any unisolated work that should never see those files.

Use a pinned offline executable or wrapper and pin any dependencies and
model artifacts it or the judge uses. Put the acceptance criterion in the
decision file before running the test. `confirm` records the configured
harness and a hash of its executable,
the decision text, prompt hashes, seed commits, bundle and split revisions,
and the repeat count before opening any test trajectory. Run manifests carry
their split and split-file revision, plus the confirmation ID for tests.
The ledger records an exit code and the available run IDs when the
confirmation returns. An interrupted confirmation has its frozen plan but
no completion record. Apply the recorded rule to the results.

The confirmation retires its selected test tasks in one transaction, including
if the run fails or is interrupted. Set `--repeat` before starting if the same
confirmation calls for multiple runs per task. Keep retired tasks in the
catalog. `check-splits` lists them, and the next `confirm` must name fresh test
projects with distinct groups and prompts. Select all projects in each
related group together. Omitting project names selects every test project.
The ledger also keeps material run in development and
validation in its original split. Keep one durable, private ledger for the
corpus and all its confirmations.
Forge uses `${XDG_STATE_HOME:-$HOME/.local/state}/forge/confirmations.sqlite3`
across worktrees. Preserve it when moving the confirmation worker.

## Start a task from a pinned commit

Add a seed for the project in `forge.toml`. For a project with a prompt at
`prompts/my-task.md`, use the following table and replace the example commit
with the full commit ID from your local fixture repository.

```toml
[seed.my-task]
repository = "fixtures/my-task"
commit = "0123456789abcdef0123456789abcdef01234567"
```

Register the prompt in `evaluation/splits.toml` and run
`uv run forge run my-task`. Relative fixture paths are relative to
`forge.toml`. The initial workspace checks out the pinned commit with a detached
HEAD and contains its Git ancestry. The initial manifest at
`runs/my-task/<run_id>/meta/step-00-initial.json` records the Git SHA in
`starting_head` before the harness runs. Follow-ups copy the previous workspace's files without
its Git metadata. Steps without a Git seed record `starting_head` as `null`.

## License

MIT. See [LICENSE](LICENSE).
