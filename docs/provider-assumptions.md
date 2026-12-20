# Provider assumptions

What the code relies on, and what happens if it is wrong. "Documented" means read in public documentation or in the client library, not observed. The table is as written before the first live run; [what the live runs showed](#what-the-live-runs-showed) comes after it.

"Checked by" names the live checks of the study: V1 and V2 are the isolation checks, and E02 to E13 are numbered experiments. "Stop the study" means that no further job would have been started.

| # | Assumption | Basis | Checked by | If wrong |
| --- | --- | --- | --- | --- |
| A1 | A repeated job ID is rejected with "already exists" | **Unverified** | V1 | Two jobs could exist. The tool still never repeats the call itself |
| A2 | `startExecutionToken` starts one execution, named `<job>-<token>` | Documented as a suffix; uniqueness **unverified** | V1 | The execution is not found, and the run ends as uncertain |
| A3 | With 0 retries, a task runs once | Documented. A known issue reports false retries | Every run | The runner refuses a second attempt, and a warning is shown |
| A4 | The provider limit ends a container that ignores SIGTERM, 10 s later | Documented | E13 | **Stop the study.** This is the main safety claim |
| A5 | The time limit starts close to when billing starts | **Unverified** | E02, E11 | The allowance may be too small. It was 60 s then and is 120 s now |
| A6 | `only-dir` limits a mount to one folder, and an existing `.keep` object is enough to mount an empty one | `only-dir` documented; `.keep` **unverified** | V1 | The run fails at start; nothing keeps billing |
| A7 | A file closed by the runner is visible in the bucket before the task ends | **Unverified** | V1 | The result looks missing, and the run is held as uncertain |
| A8 | Deleting a job removes its executions, and the lookup then returns "not found" | Documented for jobs | V1 | Cleanup reports "failed", not "verified" |
| A9 | A deletion with an outdated etag is refused | Client library field | V1 | Protection against a changed job is weaker; the name and label checks remain |
| A10 | Task start and end times are exposed | Client library fields | V1 | Observed usage is reported as missing |
| A11 | Run labels reach the billing data | Documented as shared; row format **unverified** | E11 | Costs are compared by day instead of by run |
| A12 | The launch error of a job that never starts appears in its final condition | **Unverified** | Not planned | The run ends as uncertain, not as failed |
| A14 | A job can define a sandbox template, and the launcher is at `/usr/local/gcp/bin/sandbox` | Documented, Preview | V1 | `sandbox_failed`; the script never runs |
| A15 | Outbound traffic, name lookups and the metadata server are blocked by default | Documented, Preview | V2, and partly before every script | **Stop the study** |
| A16 | A template sandbox sees only its own image and the volumes it is given | Documented in parts; **inferred** as a whole | V2 | **Stop the study** |
| A17 | `sandbox run` accepts `--mount type=volume` for job volumes that the template does not list, and `readonly` is enforced | Flag documented; this use **inferred** | V1, V2 | `sandbox_failed` or `isolation_failed` |
| A18 | The sandbox starts within 15 s, including fetching the template's image | **Unverified** | V1 | `sandbox_failed`. Measure before changing the limit |
| A19 | `sandbox delete --force` ends every process inside, and answers 0 within 5 s | Documented, except the time | V1, E06 | Runs are held as uncertain |
| A20 | The sandbox's user can read the input volume and write to the output volume | **Unverified**; folder modes allow any user | V1 | The run fails |
| A21 | `/usr/local/bin/python3` works in a read-only template sandbox | **Unverified** | V1 | `sandbox_failed` |
| A22 | The provider's time limit also ends the sandbox | Documented as running in the same instance; **inferred** | E13 | **Stop the study** |
| A23 | Available in `us-central1` | **Unverified**: no region list was found | V1 | The create call is refused, or the launch fails |
| A24 | `gcloud run jobs replace` creates the native job without starting it | Documented as creating only; **unverified** | E12 | The script counts executions and stops if there is not exactly one |
| A13 | The laptop clock is roughly right | – | Compared with provider times in V1 | A slow clock makes the runner refuse to start, which is safe |
| A25 | A detached template session needs its own long-running command before `exec` works | **Inferred** from the first V1 and the documented example | Second V1 | `sandbox_failed`; the script never runs |

## What the live runs showed

Ten runs, 2026-12-16, `us-central1`. A few observations are not a guarantee. The data is in [`benchmarks/`](../benchmarks/cloud-1-to-4-workers.csv).

| Result | Assumptions |
| --- | --- |
| **Observed as assumed** | A2 (one execution, named `<job>-<token>`), A3, A4 (one run), A6, A7, A8, A10, A14, A17, A18 (164 to 215 ms), A20, A21, A22 (one run), A23, A25 |
| **Observed, with limits** | A15: connections and lookups were blocked, but the metadata server's *name* resolves from the hosts file. A16: also visible are the provider's launcher, which did not work there, and two task counters. A19: deletion answered 0 within 0.2 s; not yet tested on a busy script |
| **Wrong** | `sandbox run --detach` without a command leaves a template session ready for `exec` |
| **Doubtful** | The 60 s start-up allowance: 5 of 10 runs took longer, up to 89.7 s. Whether that time is billed is unknown (A5) |
| **Still unknown** | A1, A9, A12 (A5, A11 and A24 were settled in stages 3 and 4, below) |

### Stages 3 and 4 (2026-12-17)

| Assumption | What was seen |
| --- | --- |
| A5, start-up and billing | **Answered for these runs.** The billing export for stages 0 to 2 lists 1,021.03 CPU-seconds. Task time from provider timestamps, with a 60-second minimum per task, adds up to 1,021.0 s. Start-up (18 to 94 s) was not billed. The tool's 120 s start-up allowance is a conservative planning assumption informed by these measurements, not an observed maximum or a proven billing duration |
| A11, labels in billing | **Observed.** The run label reaches the billing rows: 10 distinct values for 10 runs. Costs can be matched per run |
| A24, `replace` without starting | **Observed** in 5 native runs: the job existed with no execution until `execute` |
| Provider stop (E13) | Three of three: the task ended 101.8 to 102.1 s after it started, with a 90 s limit, and no retry |
| Cancel | The provider stopped a running task about 6 to 15 s after a cancel request. When two requests came at once, it once refused the second as a conflict and once accepted both. Neither started a second execution |
| Several tasks | With 4 tasks, the environment check saw only the two accepted counters, and every task got its own output path. The 4 tasks ran on 4 different CPU models |
| CPU models | Four models appeared: AMD EPYC 7B13 and Intel Xeon at 2.00, 2.20 and 2.80 GHz. The native runs do not report theirs. Task speed may differ by model, so every tool timing records it |

### For scaling beyond 4 tasks (documentation and quota read-back, 2026-12-17; updated after the runs of 2026-12-18)

| Assumption | Status |
| --- | --- |
| A26, 32 tasks of 1 vCPU and 2 GiB fit in the regional quota | **Read back** for the test project: 32 tasks used a small part of it. Check your own project's quota |
| A27, the tasks of one execution start together, not in waves | **Observed** in 8 runs on 2026-12-18 (3 at 8 tasks, 5 at 32): all started within 0.5 s and all overlapped. Not a guarantee; whether extra tasks would wait or fail is not documented |
| A28, the sandbox has no limit on concurrent sandboxes per region | 32 at once **observed** in 5 runs. No limit is documented (Preview) |
| A29, billing is task time with a 1-minute minimum per task | **Documented** and matches the bill of the first study. Below about 60 s per task, splitting further raises cost |
| A30, the spend cap counts gross cost by calendar month, and when it triggers, running tasks can fail | **Documented** ("in-progress tasks fail to complete"; enforcement "isn't instant"). |
| A31, CPU speed per task is uniform | **Nearly, so far.** The contract promises only "variable CPU platforms". Over 184 tasks on 4 models, medians were 8.3 to 8.5 million steps per second, and single tasks 7.8 to 8.9. The wider spread noted in the first study came mostly from uneven work |

**Price recheck, 2026-12-18:** the official Cloud Run, Cloud Storage and VPC network pricing pages were read again, and every amount in `prices.json` is unchanged (storage per GiB-month is derived from the hourly price). The bill of the first study agrees with the cost computed from task time to within 1%. None of these pages shows an effective date, so `as_of` is the date of the check.

## Opt-in access, not checked live

Added 2026-12-20 for the configuration's `[workload]` table. **No assumption here has been checked on Google Cloud.** Each was read in the documentation, or inferred from it, and the code was tested against the simulator only. Each row names the smallest live check that would settle it. None has been run, and each would be a paid run that needs the owner's approval.

| # | Assumption | Basis | Smallest live check | If wrong |
| --- | --- | --- | --- | --- |
| A32 | `sandbox run --allow-egress` lets the sandbox open outbound connections, and changes nothing else about the template session, its mounts or `exec` | Flag documented ("Allow outbound network egress"); the rest **unverified** | One job, 1 task, 1 vCPU, `--timeout 1m`, network on, with a script that opens and closes one connection to a public address and prints whether it worked | `sandbox_failed`, or a script without internet. Runs without the network are not affected |
| A33 | With `--allow-egress`, the sandbox still cannot reach the metadata server (169.254.169.254) | **Unknown.** Documented: sandboxes have no access to it "by default", and egress "exposes VPC/external endpoints reachable by the host". The metadata server is reachable by the host | The same job. The runner's check reports it: `isolation_failed`, "the metadata server is reachable", means wrong | Every run with the network on ends as `isolation_failed` before the script starts. The tool fails closed; using the network would then need a different design, which is the owner's decision |
| A34 | With `--allow-egress`, the Google API address 199.36.153.8 does not answer | **Unverified** | The same job | As A33. Reaching a Google API without a token is not a credential, so relaxing this one check could be considered; it is not relaxed now |
| A35 | The IPv6 metadata address that Compute Engine documents (fd20:ce::254) does not answer in the sandbox, or does not exist there | **Unverified**; not documented for Cloud Run | The same job | As A33 |
| A36 | The runner's extra command-line words (`--network internet`) reach the container unchanged | The job's `args` field, as for the existing arguments | The same job | The runner refuses unknown arguments and writes no result; the run fails |
| A37 | A job created with the submitter's custom role can mount a secret volume: creating it needs no Secret Manager permission of the caller, only the worker's `secretAccessor` | Documented for jobs: the job's service identity needs the role. A check on the caller at creation is **unverified** | One job, 1 task, 1 vCPU, `--timeout 1m`, one test secret with a made-up value, a script that prints only the value's length | Creation is refused (`create_job` fails, no run starts) and the setup would need one more permission |
| A38 | The secret volume, owned by root with mode 0400, is readable by the runner (the image's default user, root) | Documented: "root owns the volume" for jobs; the image's user is root | The same job | The runner refuses to start: "secret NAME cannot be read" |
| A39 | A secret that cannot be read (no permission, version disabled) fails at the runner's read, not at start | Documented: volume secrets have no start-up check, and a read fails at run time | The same job, once without the binding | The task may fail before the runner; the run still ends as failed, with less detail |
| A40 | The sandbox's user can read the copied file (mode 0444) in the read-only input volume | As A20, which is also **unverified** | The same job | The script does not start; the run ends as `sandbox_failed` |
| A41 | A mount at `/bluebox/secrets/NAME` is allowed: not under a reserved path, not sharing a path with another mount | Documented limits: not `/dev`, `/proc`, `/sys`, and two mounts cannot share a path | The same job | The job is refused at creation; no run starts |
