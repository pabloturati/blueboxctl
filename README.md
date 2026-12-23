# BlueBox

[![tests](https://github.com/pabloturati/blueboxctl/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/pabloturati/blueboxctl/actions/workflows/tests.yml?query=branch%3Amain)

Run one Python script on short-lived Google Cloud compute. See the estimate first, get the files back, and confirm that nothing is left running. The command is `blueboxctl`.

> **Research preview.** Run only your own, trusted scripts. Read [SECURITY.md](SECURITY.md) first.
>
> The live runs described here were made in December 2026, some before the tool was renamed to BlueBox. The opt-in access and the handling of a run that never starts were checked live once, on development builds, before this release ([what was seen](docs/provider-assumptions.md#first-live-check-december-2026)); everything else since then was tested offline only. See the [changelog](CHANGELOG.md).

Try it now, with no Google account, no configuration and no cost:

```bash
brew install pabloturati/tap/blueboxctl
blueboxctl run example:split --tasks 3 --timeout 1m --dry-run
blueboxctl run example:split --tasks 3 --timeout 1m --simulate
```

## Three modes

| Mode | What happens | Cost |
| --- | --- | --- |
| `run … --dry-run` (the same as `plan …`) | Checks the request and prints the estimate. Runs nothing | None |
| `run … --simulate` | Plays a whole run on your computer, against a simulated cloud | None |
| `run …` | **Live:** a real run in your Google Cloud project | Real money |

The first two never contact Google or read a Google sign-in. More in [Offline modes](docs/offline-modes.md).

## What it does

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/how-a-run-works-dark.png">
  <img src="docs/images/how-a-run-works-light.png" alt="One run in five steps. On your computer: check and estimate, then upload. On Google Cloud: one Cloud Run job whose tasks run the script in a sandbox, under a time limit that Google enforces. Back on your computer: collect the files, then clean up and confirm." width="820">
</picture>

1. Checks the request against fixed limits, and refuses before anything is created.
2. Shows an upper **estimate**. It is not a maximum bill.
3. Uploads the script and starts one Cloud Run job with a time limit that Google enforces and zero retries.
4. Runs the script in a Cloud Run **sandbox** (Preview), by default with no internet, no credentials and no access to the bucket. If the sandbox does not work, the script does not run. There is no fallback to unsandboxed execution.
5. Downloads the outputs and checks their hashes.
6. Deletes the job and files, then confirms both are gone.

If your laptop sleeps or dies, the compute still ends. Run `blueboxctl fetch RUN` later to collect the result. While `run` waits, keep the computer awake (on a Mac, for example, `caffeinate -i blueboxctl run …`), or use `--detach` and `fetch` later: see [When things go wrong](#when-things-go-wrong).

### Splitting a job

With `--tasks`, every task gets the same script and is told which slice is its own. The built-in `example:split` adds up a million numbers this way:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/job-cut-into-slices-dark.png">
  <img src="docs/images/job-cut-into-slices-light.png" alt="The numbers 1 to 12 are dealt out to three workers, each taking every third number. Their sums, 22, 26 and 30, add up to 78." width="820">
</picture>

## What it does not do

- **Cap your bill.** Limits work on estimates. The estimate leaves out internet traffic if the sandbox ever failed to block it, log lines that Google writes about the sandbox, and anything else in the project. With the [opt-in network](#opt-in-access-for-the-script), it also leaves out all of the script's internet traffic.
- **Make untrusted code safe.** The sandbox passed one set of checks here, which is not proof. See the [threat model](docs/threat-model.md).
- **Share a budget.** Daily limits work on one machine.
- **Prove that a job Google calls "not found" is gone.** After five "not found" answers in a row (about 8 s), the run is held and its compute is marked `unknown`. It keeps its place among the active runs until the provider's own time limit must have ended any script of it, even if you discard it, so new runs may be refused meanwhile. Its reservation is kept either way. See [P14](docs/provider-assumptions.md#a-job-that-the-provider-reports-missing-p14).
- Install packages, build images, use GPUs or run services. Run more than 4 tasks at once, unless your configuration [explicitly allows it](#more-than-4-tasks).

## Requirements

| | |
| --- | --- |
| Computer | macOS on Apple silicon, or Linux: the install, the tests and the offline modes are checked on Ubuntu (x86-64 and ARM) and Debian 13 (x86-64). Real cloud runs have only been started from a Mac. On a minimal Linux system, `--simulate` needs the `ps` command (package `procps`). Windows does not work (the ledger uses `fcntl`) |
| Python | 3.12 or later. The tests run on 3.12 and 3.14 for every change, and passed on 3.13 |
| Installer | [Homebrew](https://brew.sh), or [uv](https://docs.astral.sh/uv/) (for example `brew install uv`). uv finds or downloads a suitable Python by itself, so an older system Python is no problem |
| For real runs | A Google Cloud project used only for this tool, the `gcloud` CLI to sign in, and access to the Cloud Run sandbox (Preview). The offline modes need none of this |

## Install

Some commands below end with a `# comment`. A new macOS terminal (zsh) does not accept those until you run `setopt interactive_comments` in it.

**With Homebrew:**

```bash
brew install pabloturati/tap/blueboxctl
blueboxctl --version
```

**With uv,** from GitHub:

```bash
uv tool install --constraints https://raw.githubusercontent.com/pabloturati/blueboxctl/v0.3.0rc1/constraints.txt 'blueboxctl[gcp] @ git+https://github.com/pabloturati/blueboxctl@v0.3.0rc1'
```

Or from your own copy of this repository:

```bash
uv tool install --constraints constraints.txt '.[gcp]'   # puts `blueboxctl` in ~/.local/bin
```

The Homebrew package includes the Google client libraries. With uv, `[gcp]` adds the Google client libraries. Without it, `plan` and `setup` still work, but `run` stops with `client_missing`. If `blueboxctl` is not found, run `uv tool update-shell` and open a new terminal.

`constraints.txt` holds the exact library versions that were tested. Without it, uv picks the newest compatible ones. No step needs `sudo`.

**To remove everything on your computer:** run `blueboxctl reconcile` first, so that nothing is left in the cloud. (If you never started a run, skip this; it needs a configuration and a sign-in.) Then `brew uninstall blueboxctl` or `uv tool uninstall blueboxctl`, and delete `~/.config/blueboxctl` and `~/.local/state/blueboxctl` (the record of your runs). uv keeps downloaded packages in its own cache, shared with your other uv tools; `uv cache clean` empties it. The cloud project is yours to keep or delete.

## Try it without an account

**Dry run.** Without a configuration, it uses made-up names and the default limits, and says so.

```bash
blueboxctl run example:split --tasks 3 --timeout 1m --dry-run
```

**Simulation.** The same steps as a live run: checks, upload, tasks, collection, cleanup. Three scripts are built in:

```bash
blueboxctl run example:split --tasks 3 --timeout 1m --simulate     # succeeds, exit 0
blueboxctl run example:fail --tasks 2 --timeout 1m --simulate      # one task fails, exit 10
blueboxctl run example:slow --timeout 5s --simulate                # timed out, exit 11
blueboxctl run example:split --simulate --max-estimated-cost 0.001 # refused, exit 3
```

Start one in the background, cancel it, and check that nothing is left:

```bash
blueboxctl run example:slow --simulate --detach    # prints the RUN name, such as sim0123456789ab
blueboxctl cancel RUN --simulate                   # exit 12
blueboxctl reconcile --simulate                    # "nothing left", exit 0 (exit 30 if a run is still open)
```

`status`, `logs`, `fetch` and `list` work the same way. **Add `--simulate` to every command about a simulated run.**

**Your own script** needs `--trust-script` because the simulator runs it as a normal program, as you, with **no isolation**.

To try this example, run the command from the root of a clone of this repository, where
[`examples/hello.py`](examples/hello.py) and [`examples/numbers.json`](examples/numbers.json) are available.
If you installed only the CLI, use the built-in `example:split` instead.

```bash
blueboxctl run examples/hello.py --input examples/numbers.json --tasks 2 --simulate --trust-script
```

Simulated runs have names that start with `sim`, and a ledger and budget of their own. Their times say nothing about Google Cloud.

## One-time owner setup

Do this once per project. It is the only part that needs project owner rights.

1. **A dedicated project.** Create a new Google Cloud project that holds nothing else, and link it to billing yourself. Use the region `us-central1`: it is the only region in the packaged price table, so other regions are refused (exit 4).
2. **The configuration.** Copy [`examples/config.example.toml`](examples/config.example.toml) to `~/.config/blueboxctl/config.toml` and replace every value: project, bucket name, the two identities and, if you want, a tighter `[policy]`. You can also pass `--config PATH` or set `BLUEBOX_CONFIG`.
3. **The resources.** `blueboxctl setup --print` prints the `gcloud` commands for the services, a private bucket with no soft delete, no object versioning and a 2-day expiry, two identities without keys, and their permissions. **It never runs them.** Save them to a file (`blueboxctl setup --print > setup.sh`), read each one, replace `YOUR_ACCOUNT`, and run the file yourself with `bash -e setup.sh`. `-e` stops at the first error.
4. **Budgets.** In the console, under Billing > Budgets, create a spend cap budget for the project's Cloud Run use and an alert budget for the whole project (step 7 of the printed setup). A spend cap is not instant and does not cover Cloud Storage.
5. **The sandbox (Preview).** The script runs in a Cloud Run sandbox, which is a Preview feature. Not every account or region may have it, and you may need to accept Preview terms or turn it on in the console. If it is not available, runs end with `sandbox_failed` and the script never runs.
6. **Sign in.** Run `gcloud auth application-default login`. The tool uses this sign-in (your Application Default Credentials). It is **separate from your everyday `gcloud auth login`**, which `blueboxctl` does not use. With `submitter_identity` set, it acts as that narrow identity through short-lived credentials. Without it, the tool acts with **all the rights of your own sign-in**, and warns. No key files are used. To sign out later: `gcloud auth application-default revoke`. That **also signs out other programs** on your computer that use the same sign-in. Diagram and examples: [How BlueBox signs in](docs/authentication.md).

## Each run

```bash
blueboxctl plan task.py --timeout 5m        # estimate and checks; nothing is sent
blueboxctl run task.py --timeout 5m         # run, wait, collect, clean up
blueboxctl run task.py --tasks 4 --detach   # submit four copies and return
blueboxctl status RUN                       # look once, without waiting
blueboxctl fetch RUN                        # wait, collect the outputs, clean up
blueboxctl logs RUN
blueboxctl cancel RUN                       # stop, then collect and clean up
blueboxctl list --active                    # runs that are not finished
blueboxctl reconcile                        # report anything this tool left in the project
blueboxctl budget                           # limits and today's total; reads the ledger only
blueboxctl backup /safe/ledger-copy.db      # a consistent copy of the ledger; changes nothing
```

`--label KEY=VALUE` (up to 8) puts labels of your own on the job and in the ledger, for your own bookkeeping; the tool never acts on them. Keys and values use lowercase letters, digits, `_` and `-`; names starting with `bluebox` or `goog`, and `managed-by`, are refused. Labels are part of the request, so the same `--idempotency-key` with other labels is refused. A run whose configuration turns on the [network](#opt-in-access-for-the-script) also carries the tool's own label `bluebox-network=internet`, on the job and its executions, for audit and to match the job with the run; a default run has no such label. Whether Google keeps it on the job and passes it to billing data is [not checked live](docs/provider-assumptions.md#network-access-label-and-the-clock-p12-and-p13).

Outputs land in `out/RUN/task-N/` unless you pass `--out DIR`. Only you can read them. A folder named `.bluebox-partial-*` is left from a command that was killed, and can be deleted. The text report says whether the compute **may still be active**, and ends with the next command to run, if there is one. Add `--json` to any command for one JSON document on standard output instead; see [JSON output](#json-output).

### Where your files go

Output files travel through your private Cloud Storage bucket:

1. Your script writes to `BLUEBOX_OUTPUT_DIR`. In the cloud, that folder is in the task's memory.
2. When the script ends, the runner, the trusted code around it, copies the files to the bucket, under `runs/RUN/`. The script itself cannot reach the bucket.
3. `blueboxctl` downloads them to your computer and checks the hash of every file.
4. They land in `out/RUN/task-N/`, or below your `--out DIR`.

When the copy in the cloud is deleted:

| Situation | What happens to the files in the bucket |
| --- | --- |
| The download is verified | Deleted at once, together with the job. Then both are confirmed gone |
| The download cannot be verified (`held`) | Kept, so that you can run `blueboxctl fetch RUN` again |
| You used `--detach`, or your computer was asleep or off | They wait until you run `blueboxctl fetch RUN` |
| Nobody comes back for them | The bucket deletes them after 2 days. Google gives no exact time; it can take a day or more longer |

> **Fetch within 2 days.** After that, the results may be gone, and the work has to be run again.

For example, to collect a run later:

```bash
blueboxctl run task.py --tasks 4 --detach --out results   # prints the RUN name and returns
blueboxctl status RUN                                     # has it ended?
blueboxctl fetch RUN                                      # download, check, then clean up the cloud
```

The folder is chosen when the run starts; `fetch` puts the files there.

**What stays in the cloud:** whatever your script prints goes to Cloud Logging, and remains there until the project's log retention ends. Cleanup does not remove it.

The 2-day rule is part of the [one-time setup](#one-time-owner-setup). A bucket that was made in another way may not have it.

### Time limits and the estimate

- `--timeout` is the **script's** limit. The runner stops the script there. The **provider** stops the whole task 30 seconds later, even if your laptop is off. Retries are always 0.
- The **estimate** counts, per task: the provider limit, 10 s of shutdown and a **120 s start-up allowance**. The allowance is a conservative planning assumption informed by measurements, not an observed maximum or a proven billing duration. In the live study, start-up took 11 to 97 s and was not billed; billed time matched task time with a 60 s minimum per task. That was an observation, not a guarantee. Each finished run reports its own observed start-up separately.
- `--max-estimated-cost USD` is a **refusal threshold**: the run is refused before anything is created if the estimate is above it. It does not cap the bill, and it can only lower the per-run limit. The configuration's `[policy]` sets the per-run and daily limits.
- **Billing data arrives hours later** (2 to 4 hours in the study). The tool never shows billed cost; `Usage` is derived from provider times and is not a bill.
- The packaged prices are dated 2026-12-18. After 30 days, `plan` and `run` refuse with `price_stale` (exit 4) until `src/blueboxctl/prices.json` is checked and updated.
- **Money rule.** A submitted run's estimate (`reserved_usd`) stays counted in the UTC day of its submission. Closing or settling a run never frees its money. It frees the run's place among the active runs, except for a run whose end was never seen: that one keeps its place until `holds_slot_until` (see [Active runs](#the-ledger-and-strict-state)). Only a `voided` run, for which no job was created, is released to $0. The estimate is an upper estimate, not a bill, and it is never corrected afterwards: `billed_cost_usd` is always null, so read the bill from billing data.
- `blueboxctl budget` shows the limits, today's reserved total (UTC), what is left, the number of active runs, the price table's dates and the ledger's pin. It reads the ledger only: it signs in nowhere, writes nothing and creates no ledger. A ledger it cannot read is an error, never an empty budget.

### The ledger, and strict state

The daily total and the active runs are counted in a local ledger, in `$BLUEBOX_STATE` or `~/.local/state/blueboxctl`. By default the first command creates it. A new ledger starts from zero, so a different `BLUEBOX_STATE` would also be a new daily budget.

**Active runs.** The same rule counts them for a new run, for `budget` (`active_runs`), for `list` and for the reports. A run holds a place while it is being prepared, submitted, pending, running or cancelling. A run whose end nobody saw (`compute_state` `unknown` or `may_be_active`) also holds one, even once it is held or closed: for example a run held after its job was reported "not found", the same run after `reconcile --discard-outputs`, or a submission closed because its job could never be found. Such a run keeps its place until the provider's own time limit must have ended any script of it: the end of its start window, plus its provider time limit, 10 s of shutdown and 120 s of margin, by this computer's clock (`holds_slot_until` gives the time). A run whose cleanup found its execution still active keeps its place until a command settles it, with no time limit. For a run that counts because its end was not seen, no command in this version frees the place without seeing the end, not even `reconcile --discard-outputs`. A held run: `blueboxctl fetch RUN` follows it again and frees the place if it sees the end. A closed run frees it at `holds_slot_until`. Because of one such run, with `max_active_runs` 1, new runs can be refused for up to about 15 minutes (the start window) + the run's provider time limit (its script time limit + 30 s) + about 2 minutes (10 s + 120 s) after the request: for a 1-hour script time limit, about 1 h 18 min. A run seen to end, or for which no job was created, holds none. A run that comes back, such as a held run whose job is listed again, takes its place back without any check and is followed again, so the count can go above `max_active_runs` that way only. While the count is at or above the limit, every new run is refused with `too_many_active` (exit 3). Details and the way out: [P14](docs/provider-assumptions.md#a-job-that-the-provider-reports-missing-p14).

To make that a refusal instead, turn on strict state, with `strict_state = true` in the configuration or `BLUEBOX_STRICT_STATE=1`. The variable can turn it on, never off. Then every live command, `plan` and `budget` included, refuses with exit 2, before any sign-in:

- `ledger_missing` if the expected ledger is not there. Restore it from its backup, or find out where it went: starting a new one would forget the runs and reservations it holds.
- `ledger_corrupt`, `ledger_unreadable` or `ledger_is_link` if a file is there but is not a usable ledger: empty, damaged, locked by another process, interrupted mid-write, or a link. It is left as it is.
- `state_path_unset` if neither `BLUEBOX_STATE` nor the configuration's `state_path` names the folder. Strict state never uses the per-user default.
- `state_path_relative` or `state_path_link` if the folder is a relative path or a symbolic link, or `state_path_mismatch` if `BLUEBOX_STATE` and `state_path` differ.

A new environment creates its ledger once, on purpose: `blueboxctl init --new-ledger`. It refuses if anything of a ledger is already there, even an empty or broken file, and says that the new ledger's history and reservations start from zero. Without `--new-ledger`, `init` only checks an existing ledger and never creates one. Simulated runs are never strict.

**One ledger per configuration.** With `strict_state = true` in the configuration, `init --new-ledger` binds the new ledger to that configuration and prints the line to add to it, such as `ledger_id = "0123456789ab"`. The configuration can also name its folder, as an absolute path: `state_path = "/srv/bluebox/state"` (then `BLUEBOX_STATE` must be unset or the same). From then on, that ledger refuses with `ledger_mismatch` any configuration that does not name its `ledger_id`, and the configuration refuses any other ledger. Two environments, such as a lab and a separate production setup, cannot use each other's ledger by accident. `init --new-ledger` refuses while the configuration names a `ledger_id`. A copy of the ledger file has the same install ID, so two copies in use would each count their own runs and each allow a full day's budget: see [moving a ledger](#moving-a-ledger-to-another-computer).

**Pinning the owner's settings.** `blueboxctl init --pin-policy` pins the ledger to what the owner set: `[policy]`, `[workload]` (network, secrets, secret delivery) and the project, region, bucket, image and identities. From then on, `plan` and `run` refuse with `workload_changed`, `policy_changed` or `settings_changed` (exit 3) while any of them differs, before any sign-in. That includes switching `--config` or `BLUEBOX_CONFIG` to another file. Changing the pin is a separate, deliberate step: `blueboxctl init --pin-policy --accept-policy-change --reason "why"`. Each pin is kept in an append-only record in the ledger; `budget` shows the last one and whether the current configuration matches it.

**Older versions.** A ledger that is pinned or bound refuses every new run that does not carry the matching settings, by a check in SQLite itself, so an older `blueboxctl` fails with an internal error before anything is uploaded. Older versions also refuse a configuration with `strict_state`, `state_path` or `ledger_id`. They ignore `BLUEBOX_STRICT_STATE`: to rely on strict state, put it in the configuration. Pinning and binding need a SQLite with JSON functions, as in current Python builds.

These checks are on this computer only. They stop mistakes; they cannot stop someone who holds the submitter identity and uses other tools. See [the threat model](docs/threat-model.md#who-is-the-operator).

### Moving a ledger to another computer

Only one copy of a ledger should ever take runs. A ledger is **active**, **frozen** or **retired**, and each change is a row of an append-only record inside it. `budget` shows it when it is not active.

- `blueboxctl init --freeze --reason "why"` stops new runs: `plan` and `run` refuse with `ledger_frozen` (exit 3), before any sign-in. The runs it holds can still be followed, fetched, cancelled and reconciled. `init --activate --reason "why"` takes runs again.
- `blueboxctl backup PATH` writes a consistent copy with SQLite's backup API, while other commands keep using the ledger. It never replaces a file, never creates a ledger, and changes nothing in the ledger. It checks the copy's integrity and prints the ledger's install ID, its number of runs, a digest of its content (the same in the ledger and the copy) and the copy's file digest. The copy is frozen: it takes no run until `init --activate` is run where it is used.
- `blueboxctl backup PATH --retire` is the hand-over. It needs a frozen ledger in which every run is finished (`ledger_not_frozen`, `ledger_busy` otherwise). Once the copy is in place, it retires the ledger for good, with the same hand-over ID as the copy. A retired ledger takes no run and changes no run (`ledger_retired`, exit 3); `list` and `budget` still read it, and nothing makes it active again.

To move: freeze the old ledger and settle its runs (`list --active`, `fetch`, `reconcile`), then `backup PATH --retire`. Move the copy to `ledger.db` in a new, empty state folder (a leftover `ledger.db-journal` beside it could be replayed into it), check its install ID, digest and hand-over ID with `budget --json`, and run `init --activate` there only after the old one shows `retired` with that same hand-over ID. If the hand-over was cut off before the old ledger was retired, the old ledger is still the one in charge: delete the copy and hand over again. Going back is another hand-over, from the new copy; a retired file is never used again.

Like the other checks here, this only makes a stale copy refuse on the computer that holds it. A copy made with `cp`, or one restored from an older backup, carries no mark, and nothing here stops a second computer that has the submitter identity. The fence that holds is on the cloud side: at a hand-over, take the submitter identity away from the old computer. See [the threat model](docs/threat-model.md#who-is-the-operator).

### Fixed limits

A `[policy]` can change the defaults, up to the fixed ceilings and never above them.

| | Fixed ceiling | Default policy |
| --- | ---: | ---: |
| Tasks per run | **32** | **4** |
| vCPU per task | 4 | 2 |
| Memory per task | 16 GiB | 8 GiB |
| Script time limit | 60 min | 60 min |
| All tasks of a run together: vCPU (`max_total_vcpu`) | 32 | 8 |
| … memory (`max_total_memory_gib`) | 64 GiB | 32 GiB |
| … task-seconds (`max_total_task_seconds`) | 20,000 | 14,520 |
| … output (`max_total_output_mib`) | 800 MiB | 200 MiB |
| Estimate per run / per day | $5 / $20 | $0.50 / $2.00 |
| Active runs on this computer | 10 | 2 |
| Tasks per run × active runs | 32 | 8 |

Task-seconds are tasks × (script limit + 30 s), the time after which the provider stops them. They leave out the shutdown and start-up time that the cost estimate adds. The default totals are what the default per-task limits allow together, so they only matter once you raise something. A request above any limit is refused (exit 3) before anything is created.

### More than 4 tasks

This needs an explicit `[policy]`: raise `max_tasks` **and** the totals, and allow one run at a time. For example, for up to 32 small tasks:

```toml
[policy]
max_tasks = 32
max_active_runs = 1          # required above 4 tasks
max_cpu = 1
max_memory_gib = 2
max_output_mib = 1           # per task
max_total_vcpu = 32
max_total_memory_gib = 64
max_total_task_seconds = 20000
max_total_output_mib = 32
max_estimated_cost_per_run_usd = "0.60"
```

The tool asks for every task at once, but **that does not prove that they ran together**. The report shows what the provider's times say: the start-up, how far apart the tasks started, and how many ran at the same time. It warns if the starts are more than 60 s apart or if fewer tasks than requested overlapped, and says *unknown* if a time is missing. In 5 live runs at 32 tasks and 3 at 8, all tasks ran together; 16 was only tested against the simulator.

### What to expect

- **Start-up is slow and varies:** 11 to 97 s from execution creation to task start. Short scripts are dominated by it.
- **One cloud CPU is slower than a laptop core:** by about 3.9 times on the study's script (Apple M4). Four CPU models appeared, with nearly the same speed.
- **Splitting helps, if the pieces are long enough.** Google bills at least 60 s per task.

Measured on one script, one laptop and one region, in December 2026. Medians, from start to finish:

| Same work | Laptop, 1 process | Laptop, all 10 cores | Cloud, 32 tasks | Cloud cost, list price |
| --- | ---: | ---: | ---: | ---: |
| Smaller job | 322 s | **84 s** | 147 s | $0.04 |
| 5 times the numbers | not measured | 487 s | **382 s** (2 runs) | $0.16 |

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/same-job-three-computers-dark.png">
  <img src="docs/images/same-job-three-computers-light.png" alt="Seconds from start to finish. 300 million numbers: cloud with 32 workers 382, MacBook Air 487, Mac mini 190. 60 million numbers: cloud 147, MacBook Air 84, Mac mini 34." width="820">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/where-the-time-goes-dark.png">
  <img src="docs/images/where-the-time-goes-light.png" alt="Two cloud runs with 32 workers. Larger job, 367 seconds: 62 starting up, 267 computing, 38 for the rest. Smaller job, 147 seconds: 59 starting up, 54 computing, 34 for the rest." width="820">
</picture>

These are a few runs, not a promise, and a faster local computer beat both. All numbers are in [Benchmarks](docs/benchmarks.md). To repeat them, see `workloads/` and `experiments/local_baseline.py`.

### Opt-in access for the script

**Checked live once, not proven.** A development build ran with these settings on Google Cloud in December 2026, in one project and one region, with made-up secret values; [what was seen, and what was not checked](docs/provider-assumptions.md#first-live-check-december-2026). Otherwise they were tested against the simulator only, and rest on [provider assumptions](docs/provider-assumptions.md#opt-in-access-checked-live-once).

By default the script has no internet and no credentials. Only the owner can change that, by turning on the following in the configuration. A request cannot turn on anything that the configuration does not list. Older versions of `blueboxctl` refuse a configuration that has a `[workload]` table.

```toml
[workload]
network = "internet"   # default "none"; applies to every run of this configuration

[workload.secrets]     # default: none; each request names the ones it needs
api = "projects/my-bluebox-lab/secrets/api-token/versions/3"
```

- **`network = "internet"`** lets the script open connections. The sandbox's network isolation is off for these runs. Before every script, the runner still checks that the metadata server (IPv4 and IPv6) and a Google API address do not answer, and does not start the script if one does. The metadata server is where a process would get the worker's token; the Google API address is checked as a sign that traffic is not routed somewhere unexpected. A check that times out is tried once more, for longer, and each check's outcome (connected, refused, unreachable, timeout) is recorded in the run's report. This is a check before the script, not a guarantee from Google. Google does not document whether a sandbox with the network on can reach the metadata server.
- **Its internet traffic is not bounded** by the estimate or by any limit here. `plan` shows the setting and a warning, and the report and the record of each run say what it was allowed. See the [threat model](docs/threat-model.md#opt-in-access-checked-live-once).
- **`[workload.secrets]`** lists Secret Manager secrets by reference, each with a pinned version number, in the configuration's project. A run gets a secret only if the request names it: `blueboxctl run job.py --secret api`. A name that is not listed is refused, and no option takes a value. The script reads the value from the file `$BLUEBOX_SECRETS_DIR/api`.
- **How the value reaches the script.** By default (`secret_delivery = "script-user"`), the runner hands the files to the sandbox, where they are moved into a folder that only the script's own user can read (folder 0700, files 0400), before the script starts. The short hand-off copy is readable by any user in the sandbox until then; no request code runs during that time. A hand-off copy that is a link, or that has a second name, is refused, and the script does not run; so does any other failure of the move. The private copy is removed when the script ends, stops or times out, and the hand-off folder is removed after each task, even when the sandbox did not start. The modes keep other users out; they do not keep the value from the script's own user, which can read the file, as it must. `secret_delivery = "any-sandbox-user"` in `[workload]` keeps one shared, read-only copy (0444) instead; it is meant only for a first live check with a made-up value, and `plan` warns about it. Each task's report records the delivery, the file modes and owners and the user IDs, never the value.
- **Who can read a secret:** the script and every process it starts, the worker identity, and anyone who can start jobs as the worker, the submitter included. With `any-sandbox-user`, also every other user in the sandbox. With the network on, the script can also send it anywhere. `blueboxctl` never writes a value to your computer, the bucket, the logs, the ledger, a report or an error message; the script can. `setup --print` prints the one permission to grant per secret and grants nothing. See [who can read what](docs/authentication.md#secrets-for-the-script).
- **Who decides.** Whoever controls the configuration file, `--config`, `BLUEBOX_CONFIG` or the environment of the command is the operator: they can turn these settings on. A [pinned ledger](#the-ledger-and-strict-state) refuses a changed configuration, but only on this computer.

### When things go wrong

| Situation | What to do |
| --- | --- |
| Laptop slept, network dropped, or you pressed Ctrl-C | The cloud run is not affected. Run `blueboxctl fetch RUN` (or `status`) when you are back |
| `run` stays at `pending` after the computer slept | Every call to Google has its own time limit (30 s). After a sleep, the tool says so; a connection that died meanwhile is asked again a few times, each retry is shown, and after about three minutes without an answer the command stops with exit 20 (`provider_unclear`). Nothing about the run is changed by that: `blueboxctl fetch RUN` collects it later. To avoid it, keep the computer awake while `run` waits, or use `--detach` |
| Exit 20 with `start_refused` | Google created the job but did not start it, and reports that it cannot, for example because the worker may not read a listed secret. The provider's reason is in the message. The script has not run, and such a run may never end by itself, so it keeps its place among the active runs. Fix the cause, then settle it with `blueboxctl cancel RUN`: it deletes the job and files, confirms both are gone and closes the run as `failed` (`start_refused`, exit 10). It does that only once the run's start window (15 minutes after the request) has closed, when the runner would refuse to start the script anyway; before that, it deletes nothing and says when. The window is measured with this computer's clock, so keep it set correctly. It never deletes a job whose execution shows a start, or one that does not carry this run's labels. If the job is not found just before the deletion, `cancel` stops with exit 20 `job_not_seen` and deletes and records nothing: one such answer proves nothing, and the run keeps its place; run `cancel` again. If `cancel` is interrupted after the job was deleted, the next `cancel` holds the run (`held`), because it cannot tell who deleted the job: settle it with `blueboxctl reconcile RUN --discard-outputs` |
| Exit 6, "not submitted" | The sign-in, the network or a first check failed before anything was uploaded or created. Fix that and run the same command again; the same `--idempotency-key` is safe |
| Exit 20 with "no job was created" | No compute was started, but files may have been uploaded. The same command can be repeated |
| A cancel had no effect | Run `blueboxctl cancel RUN` again; each command sends one more |
| "belongs to another project, region or bucket" | Use the `--config` that the run was started with. The commands that the tool prints include it |
| Exit 20, "uncertain" | The tool could not confirm what happened, and will not resubmit. Follow the `Next` line: usually `blueboxctl fetch RUN` or `blueboxctl reconcile RUN` |
| `held` | Outputs could not be verified, or files exist that no result explains. Read the problems, then `blueboxctl fetch RUN` again or `blueboxctl reconcile RUN --discard-outputs` |
| `held` after "not found" for the job, with a `Slot` line saying that the run is still counted | The tool cannot prove that the job is gone, so the run keeps its place among the active runs. Run `blueboxctl fetch RUN` again: it follows the run if the job is listed again. Otherwise the run stops counting at the time in `holds_slot_until` (also on the `Slot` line), and stays `held` for your decision about its outputs. `blueboxctl reconcile RUN --discard-outputs` deletes its files and closes it, but the place stays counted until that time |
| Exit 3 with `too_many_active` | The runs that hold a place are at the limit. `blueboxctl list --active` shows them; settle one first |
| Exit 30, cleanup incomplete | Something could not be deleted, also after a cancelled preparation. `blueboxctl reconcile RUN` retries. Files left behind are deleted by the bucket's 2-day rule |
| Not sure anything is left | `blueboxctl reconcile` lists leftovers and deletes nothing |

After a verified cleanup, the job and the run's files are gone. Log entries stay until the project's log retention ends them.

## Exit codes

| Code | Meaning | Code | Meaning |
| ---: | --- | ---: | --- |
| 0 | OK | 10 | The script failed |
| 1 | Internal error | 11 | Timed out |
| 2 | Invalid request or configuration | 12 | Cancelled, also before a job was created |
| 3 | Refused by a limit | 20 | Uncertain: follow the `Next` line |
| 4 | Price missing or stale | 30 | Cleanup incomplete |
| 5 | Run not found in the local ledger | | |
| 6 | Not submitted: the sign-in, the network or a first check failed before any upload or create call | | |

- **5 comes before any sign-in.** `status`, `logs`, `fetch`, `cancel` and `reconcile RUN` look in the local ledger first. `status` and `fetch` also report a closed run without signing in. `reconcile RUN` always looks at the project again, so it finds anything that came back.
- **6 is only used when nothing can have been sent.** The error says `"submitted": false`, with the code `auth_failed_before_submit`, `network_failed_before_submit` or `refused_before_submit`. No reservation is kept, so the same request can be repeated. `status` of such a run is also 6.
- **20 with `auth_failed`** means that the sign-in failed for a known run, or for `reconcile`, which has to look at the project.
- **20 with `"job_created": false`** means that uploading or creating the job failed for certain. No job exists, but some files may.

## JSON output

`--json` prints one document. Fields are added over time, not renamed or removed; `schema_version` stays `1` while that holds, so a reader should ignore fields it does not know. `mode` is `live`, `simulated` or `dry_run`. Three separate facts about a run:

| Field | Values |
| --- | --- |
| `compute_state` | Whether compute may still exist. `not_started`: no job was created, or the provider never started the run and its job was deleted (`start_refused`). `unknown`: a create call may have arrived, or nobody saw the run end. `may_be_active`: submitted, and not yet seen to end. `ended`: the provider reported the end |
| `workload.status` | What the script did: `succeeded`, `failed`, `timed_out`, `cancelled`, `unknown`, or null before collection |
| `cleanup.status` | `pending`, `verified` or `failed` |
| `cleanup.deleted`, `cleanup.not_found` | In a verified cleanup: what this command deleted and saw gone (`job`, `files`), and what it did not find (`not_found`). `deleted` may be empty. `not_found` is missing in records of older versions |

`state` is the tool's own step in the ledger. `compute_state` is what was last seen, and only `status` or `fetch` refresh it.

Run reports also have three fields that are worked out from the ledger record and never stored. `phase` says in one word what the run is and what to do next. It never hides `compute_state`: read both, and treat `unknown` as unknown.

| `phase` | Meaning, and what to do |
| --- | --- |
| `preparing` | Recorded, not yet submitted |
| `not_submitted` | Voided: no job was created (uploaded files, if any, are deleted). The same `--idempotency-key` may be used again |
| `submission_unknown` | A create call may have arrived. Never submit again; `blueboxctl reconcile RUN` later |
| `active` | Submitted and in progress. `fetch RUN` waits for it |
| `start_refused` | The provider says it cannot start the run. `blueboxctl cancel RUN` once `settle_after` has passed |
| `held` | Waiting for your decision: `fetch RUN` again, or `reconcile RUN --discard-outputs` |
| `cleaning` | Collected, cleanup not yet verified |
| `cleanup_failed` | Something could not be deleted. `blueboxctl reconcile RUN` |
| `closed` | Finished and cleaned up (or cancelled before any job) |

`holds_slot` is true if the run counts among the active runs (see [the ledger](#the-ledger-and-strict-state)). `holds_slot_until` is the time (UTC, ISO 8601) at which a run that counts only because its end was not seen stops counting; it is null for a run in progress, for one that counts until it is settled, and for one that does not count. `settle_after` is the end of the run's start window (UTC, ISO 8601), only while `phase` is `start_refused`, otherwise null. A run report has `previous_voids` only if its idempotency key was used again after a voided attempt: a list with, for each earlier attempt, `created_unix`, `spec_hash`, `void_reason`, `uploads` and, if present, `workload` and `cleanup`.

Once the execution has ended, `observed` also has these. `null` means unknown:

| Field | Meaning |
| --- | --- |
| `observed.startup_s` | `first_task` and `last_task`: seconds from creating the execution to the first and last task start |
| `observed.concurrency` | `start_spread_s`, `max_overlap` (the most tasks that ran at the same moment), `tasks_expected` and `tasks_with_times` |

`outputs.verified` is true only if every task left a valid result and every file matched. A run that failed or was cancelled can have `false` there and still be fully cleaned up.

While the provider reports that a run's execution cannot start, `observed.start_refused_since` says since when this tool has seen that, and `next_command` is `blueboxctl cancel RUN`. Once `cancel` has settled such a run, `workload.category` is `start_refused` (status `failed`, no exit code) and `warnings` holds `start_refused`: the script never ran, and no task time was seen. Its reservation is kept, as for any submitted run: it stays in `reserved_usd` and in the reserved total of the UTC day the run was submitted, because a job existed and only billing data can show whether anything was billed. It is counted once; repeating `cancel` or `reconcile` adds or releases nothing. Once the run is closed, it no longer holds a place among the active runs, so `budget` stops counting it in `active_runs` and a new run can start. Closing frees the place, not the money. The bill, if any, is in the billing data.

`warnings` can then hold `start_spread_above_60_s`, `overlap_below_task_count` or `concurrency_unknown`. They do not change the result or the exit code. Each task's CPU model is in `workload.tasks[].environment.cpu`.

`access` says what the script was allowed to reach: `network` is `none` or `internet`, `secrets` lists the names of the secrets it was given, never their values, and `secret_delivery` (only when there are secrets) is `script-user` or `any-sandbox-user` (see [Opt-in access](#opt-in-access-for-the-script)). A run recorded by an older version reports `none` and `[]`, which was true then. `plan --json` has the same field. With opt-in access, each task in `workload.tasks[]` can also have `probes` (what each network check met, with the network on) and `secret_delivery` (the delivery, user IDs, and the mode and owner of each secret file, never a value).

Each row of `list --json` has `run_id`, `state`, `phase`, `holds_slot`, `holds_slot_until`, `workload`, `reserved_usd`, `created` (UTC, ISO 8601), `idempotency_key`, `labels` and `access`. A run recorded by an older version has `null` and `{}` for the key and labels, and `none` and `[]` for access.

A program should also read [Using blueboxctl from a program](#using-blueboxctl-from-a-program).

`logs --json` has `lines` (the text of each line, oldest first) and `entries`: the same lines, each with `text`, `timestamp` (UTC), `insert_id` and `task_index`, `null` where the provider did not say. A line that the script printed as one JSON object is given back as JSON (with sorted keys, and whole numbers as integers), never in Python's notation. This was tested against stand-in log entries, and seen once live, where `logs --json` gave such lines back with sorted keys; how long entries take to appear was [not measured](docs/provider-assumptions.md#first-live-check-december-2026).

`budget --json` has `ledger` (`path`, `exists`, `install_id`, `strict`, `bound`, `created`, `created_by`, `custody`, `content_sha256`, `pinned_settings`, `pins`, `last_pin`), `today_utc`, `reserved_today_usd`, `remaining_today_usd`, `active_runs`, `limits` (the configuration's `[policy]`), `policy_version`, `settings_version`, `settings_match_pin` (`null` without a pin) and `prices` (`as_of`, `max_age_days`, `usable_until`, `usable`). `init --json` has `ledger`, `created`, `install_id`, `bound`, `pin_changed`, `pinned_settings`, `pins`, `last_pin` (`version`, `parts`, `previous`, `at`, `tool_version`, `reason`), `custody` and `custody_changed`. `custody` is `state` (`active`, `frozen` or `retired`), `since` (UTC), `reason`, `handover` (the hand-over ID, for a copy or a retired ledger) and `records`; a ledger without any record is `active`. `content_sha256` is a digest of the ledger's runs, settings and pins, not of the file. `backup --json` has `ledger`, `backup`, `install_id`, `handover`, `retired`, `runs`, `content_sha256` and `file_sha256`.

## Using blueboxctl from a program

The command line with `--json` is the supported interface for a program. There is no supported Python API: the package exports only `__version__`. The new fields and the counting rules below were tested offline or in the simulator only. A simulated result says nothing about Google Cloud.

**How to call it**

- Use the absolute path of the binary, and pass `--config ABS_PATH` on every call. Do not rely on the working directory or on `BLUEBOX_CONFIG`.
- Name the state folder with an absolute path, with `state_path` in the configuration or `BLUEBOX_STATE`, and turn on [strict state](#the-ledger-and-strict-state).
- Pass `--json`, and `--out ABS_DIR` where outputs are collected.
- Give the process a minimal environment: the variables the tool needs, and nothing else.
- Check `blueboxctl --version` at start-up, and refuse a version you have not tested.

**Before any submission.** Read `blueboxctl budget --json`. It signs in nowhere and changes nothing. Submit only if all of this holds:

| Field | Required |
| --- | --- |
| `ledger.exists` | `true` |
| `ledger.strict` | `true` |
| `ledger.bound` | `true` |
| `ledger.custody.state` | `"active"` |
| `ledger.pinned_settings` | not null (a pin exists) |
| `settings_match_pin` | `true` (it is `null` without a pin) |
| `prices.usable` | `true` |

**Submitting.** Always pass `--idempotency-key`, and write the key down before the call. Use `run --detach --json`: it returns once the run is recorded (exit 0) and `fetch RUN` collects it later. If the call returns no clear answer, was killed or timed out, repeat the same command with the same key: the same request returns the same run and never a second job. A new key means a new run, so do not use one to retry an unclear call. A new key is only certain to be safe when nothing was sent: after `not_submitted` (exit 6, `"submitted": false`), or after a refusal that came before any reservation (an `error` and no `run_id`, such as exit 2, 3 or 4). In those cases the same key is free again as well.

**Reading the answer**

- Read exactly one JSON document from standard output. Standard error is for people; do not parse it.
- Require `schema_version == 1`, and ignore fields you do not know. Fields are added, never renamed or removed.
- An `error` object can sit beside a full run report. Branch on `error.code`, never on the message text.
- Exit codes are in [the table above](#exit-codes). A call that was killed counts as exit 20.

**Under exit 20,** branch on `error.code`:

| `error.code` | Do |
| --- | --- |
| `start_refused` | Wait until `settle_after`, then `blueboxctl cancel RUN` |
| `still_active` | `blueboxctl cancel RUN` |
| `job_not_seen` | `blueboxctl cancel RUN` again. One such answer proves nothing |
| `submission_unknown` | Never submit again. `blueboxctl reconcile RUN` later |
| anything else | Run the report's `next_command`. Never submit again |

**State.** Use `phase` and `holds_slot` (see [JSON output](#json-output)) together with `compute_state`, `workload.status` and `cleanup.status`. `compute_state` `unknown` means unknown: never assume that the compute ended. A `null` `next_command` means that nothing is left to do. Treat `phase` `held` as a decision for a person: a program never runs `reconcile --discard-outputs` by itself. For a held run whose end was not seen, `next_command` is `fetch RUN`; repeating it is safe.

**Money.** A submitted run's estimate stays counted in its UTC day. Closing or settling a run never frees its money. Only a `voided` run (no job was created) is released to $0. The estimate is an upper estimate, not a bill and not corrected later, and `billed_cost_usd` is always null: read the bill from billing data.

**Capacity.** Runs in progress hold a place among the `max_active_runs`. So does any run whose end was never seen, held or closed, until the time in its `holds_slot_until`, and a run whose cleanup met its execution active, until it is settled. For a run whose end was never seen, no command frees the place before `holds_slot_until` without seeing the end; see [the ledger](#the-ledger-and-strict-state). While the count is at or above the limit, a new run is refused with `too_many_active` (exit 3); `list --active --json` shows the runs that count. A run that comes back takes its place without a check, so the count can go above the limit that way only. See [the ledger](#the-ledger-and-strict-state).

**Upgrades.** Copy the ledger with `blueboxctl backup PATH` before upgrading the tool, and run `budget --json` again afterwards.

## Writing a script

Use the Python standard library only. Your script gets:

| Variable | Meaning |
| --- | --- |
| `BLUEBOX_INPUT_DIR` | Folder with your `--input` files, read-only |
| `BLUEBOX_OUTPUT_DIR` | Write results here |
| `BLUEBOX_TASK_INDEX`, `BLUEBOX_TASK_COUNT` | Which copy this is, with `--tasks` |
| `BLUEBOX_SECRETS_DIR` | Only with `--secret`: a read-only folder with one file per secret, named as in the configuration |

Scratch files go in `/tmp`. Output stops being logged after 10,000 lines or 1 MiB per task, and `logs` shows the newest 2,000 lines that the container printed. Google's own system and audit entries are only in the Cloud console; audit entries name whoever ran the command. Up to 100 output files per task are collected, in at most 1,000 folders. Two names that differ only in upper and lower case are refused. Inputs, outputs and scratch files all use the task's memory. [`examples/hello.py`](examples/hello.py) is a small example.

## Development

```bash
uv sync --extra gcp
uv run pytest          # offline; the network is blocked; about 5 minutes
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

The tests need the Google client libraries, so run `uv sync --extra gcp` first. Some test files (for example `tests/test_gcp.py`) import them, and they are not skipped without them: pytest then stops with import errors.

## Documents

| | |
| --- | --- |
| [SECURITY.md](SECURITY.md) | Supported use, limits, how to stop and clean up |
| [Changelog](CHANGELOG.md) | What changed in each version, and known limits |
| [How BlueBox signs in](docs/authentication.md) | Which identity does what, with a diagram and examples |
| [Offline modes](docs/offline-modes.md) | What the dry run and the simulator do, and do not do |
| [Benchmarks](docs/benchmarks.md) | All measured times, with the data in `benchmarks/` |
| [Threat model](docs/threat-model.md) | What is protected, by whom, and what was not checked |
| [Provider assumptions](docs/provider-assumptions.md) | What the tool expects from Google Cloud, and what was seen |

## Contributing

This is one person's research project, with no promised support. Bug reports and small fixes are welcome: run the development checks above, and add a test. Never include project names, account names, tokens or private data. Report security problems as [SECURITY.md](SECURITY.md) says, not in an issue.

Licensed under [Apache-2.0](LICENSE).
