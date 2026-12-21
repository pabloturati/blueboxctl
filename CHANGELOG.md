# Changelog

Fields of the JSON output are added over time, never renamed or removed; see [JSON output](README.md#json-output). Changes before 0.3.0 are not listed here; see the commit history.

## 0.3.0 (unreleased)

Not released yet. A first candidate would be `0.3.0rc1`. With the defaults, a run does what it did in 0.2.0: no network, no secrets, the same job sent to Google byte for byte, and the same spec hash.

### Added

- **Opt-in network for the script.** `network = "internet"` in the configuration's new `[workload]` table lets the script open connections. Off by default, and a request cannot turn it on. Before every script, the runner checks that the metadata server (IPv4 and IPv6) and a Google API address do not answer, records what each check met, and does not start the script if one connects. Internet traffic is not bounded by the estimate or by any limit.
- **Secrets by reference.** `[workload.secrets]` lists Secret Manager secrets by reference, each with a pinned version, and a request picks some by name with `--secret NAME`. No option takes a value, and the tool never writes one anywhere. By default (`secret_delivery = "script-user"`), the values are moved into a folder that only the script's user can read (0700, files 0400) before the script starts, and removed afterwards; linked or multiply-named hand-off copies are refused. `secret_delivery = "any-sandbox-user"` keeps one shared read-only copy, for tests with made-up values only.
- **Strict state.** `strict_state = true` (or `BLUEBOX_STRICT_STATE=1`, which can only turn it on) makes every live command refuse a missing, damaged, unreadable or linked ledger, or an unnamed, relative or linked state folder, before any sign-in. `init --new-ledger` creates a ledger on purpose and only where nothing of one exists.
- **Bound and pinned ledgers.** With strict state, a new ledger is bound to its configuration (`ledger_id`, `state_path`). `init --pin-policy` pins `[policy]`, `[workload]` and the project, region, bucket, image and identities; a changed configuration is refused until the pin is changed on purpose, with a reason, in an append-only record. SQLite triggers make older versions fail closed on a pinned or bound ledger.
- **Ledger custody.** `init --freeze` and `init --activate`; `backup PATH`, a consistent copy made while other commands keep working; `backup PATH --retire`, a hand-over that retires the old ledger for good. A frozen or retired ledger takes no new run, also from older versions.
- **`budget`**, a read-only view of the limits, today's reserved total, active runs, the price table's dates, the pin and the custody.
- **Caller labels.** `--label KEY=VALUE` (up to 8) puts labels of your own on the job and in the ledger. `list --json` rows also show when each run was made, its idempotency key, its labels and its access.
- **A network-access label.** A job whose configuration turns on the network also carries the tool's own label `bluebox-network=internet`, on the job and its executions, for audit and to match jobs with runs. Default jobs carry no new label. Whether the label stays on the real job and reaches billing data is not checked live.
- **Runs that the provider never starts.** When Google creates a job but reports that it cannot start its execution (for example, the worker may not read a listed secret), `run`, `fetch` and `reconcile` stop after about two minutes with exit 20 `start_refused` and the provider's reason, and delete nothing. Once the run's 15-minute start window has closed, `cancel` deletes the job and files, confirms both are gone and closes the run (`failed`, `start_refused`, `compute_state` `not_started`). It never does that for an execution that shows any start, for a job without this run's labels, or while the run's output folder holds anything a runner wrote. The reservation stays in the day's total; the run stops holding an active slot.
- **Calls that go unanswered.** Every retry of an unclear answer from Google is shown; a pause of the computer during a watch is reported. The README says to keep the computer awake while `run` waits, or use `--detach` and `fetch`.
- **`logs` gives JSON lines back as JSON** (sorted keys, whole numbers as integers), and `logs --json` adds each entry's time, ID and task.
- **JSON fields, all additive.** `access` in run reports, `plan` and `list` rows (a run recorded by an older version reports `none` and `[]`); `labels` in `plan`; `observed.start_refused_since`; the `start_refused` category and warning; the fields of `budget`, `init` and `backup`.
- `CHANGELOG.md`.

### Changed

- A run interrupted after it was recorded as never started, but before its files were deleted, is now cleaned up by the next `fetch`, `cancel` or `reconcile`, instead of being held. So is one that a `fetch` was already watching.
- A single "not found" for the job just before a never-started run's deletion now stops the settlement (exit 20 `job_not_seen`); nothing is deleted or recorded, and the run keeps its slot. A run that a development build recorded as never started while its job still existed takes its slot back and is settled again by `cancel`.
- Ledger errors are named for what they are (`ledger_missing`, `ledger_corrupt`, `ledger_unreadable`, `ledger_is_link`); `budget` fails with them instead of showing an empty budget.

### Known limits

- **The bill is not capped and not recorded.** Limits work on estimates. The tool never shows billed cost (`billed_cost_usd` is always null); read it from billing data, which arrives hours to days later. With the network on, the script's internet traffic is not bounded by anything here.
- **The packaged prices** are dated 2026-12-18 and are refused after 30 days (from 2027-01-18) until they are checked and updated.
- **Secrets and the script's own user.** File modes keep other users out, not the script's own user and the processes it starts. In the one live check, the script ran as user ID 0 in the sandbox. With the network on, a secret can leave.
- **The sandbox is a Cloud Run Preview feature.** It may not be available to every account or region, and its isolation passed a few checks, which is not proof.
- **A never-started run is settled with this computer's clock.** Keep it set correctly.
- **A job reported missing frees its slot.** After five "not found" answers in a row for a run's job, the run is held with `compute_state` `unknown` and stops counting as an active run. The reservation is kept, so the daily limit holds; if the answers were wrong and the job still exists, only the active-run limit could be exceeded. Unchanged since 0.2.0; see [P14](docs/provider-assumptions.md#a-job-that-the-provider-reports-missing-p14).
- **The checks of the ledger bind one computer.** A plain file copy of a ledger carries no mark; at a hand-over, take the submitter identity away from the old computer.
- **Live evidence.** The opt-in access and the never-started case were checked live once, on development builds, in one project and one region; see [provider assumptions](docs/provider-assumptions.md#first-live-check-december-2026). Later changes, including the network-access label, were tested offline only.
