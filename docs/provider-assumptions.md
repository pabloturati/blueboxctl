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

## Opt-in access: checked live once

Added 2026-12-20 for the configuration's `[workload]` table. **When this table was written, no assumption here had been checked on Google Cloud.** Each was read in the documentation, or inferred from it, and the code was tested against the simulator only. Each row names the smallest live check that would settle it; each would be a paid run that needs the owner's approval. A first live check followed on 2026-12-21: see [what it showed](#first-live-check-december-2026). The rows below keep their original basis.

| # | Assumption | Basis | Smallest live check | If wrong |
| --- | --- | --- | --- | --- |
| A32 | `sandbox run --allow-egress` lets the sandbox open outbound connections, and changes nothing else about the template session, its mounts or `exec` | Flag documented ("Allow outbound network egress"); the rest **unverified** | One job, 1 task, 1 vCPU, `--timeout 1m`, network on, with a script that opens and closes one connection to a public address and prints whether it worked | `sandbox_failed`, or a script without internet. Runs without the network are not affected |
| A33 | With `--allow-egress`, the sandbox still cannot reach the metadata server (169.254.169.254) | **Unknown.** Documented: sandboxes have no access to it "by default", and egress "exposes VPC/external endpoints reachable by the host". The metadata server is reachable by the host | The same job. The runner's check reports it: `isolation_failed`, "the metadata server is reachable", means wrong | Every run with the network on ends as `isolation_failed` before the script starts. The tool fails closed; using the network would then need a different design, which is the owner's decision |
| A34 | With `--allow-egress`, the Google API address 199.36.153.8 does not answer | **Unverified** | The same job | As A33. Reaching a Google API without a token is not a credential, so relaxing this one check could be considered; it is not relaxed now |
| A35 | The IPv6 metadata address that Compute Engine documents (fd20:ce::254) does not answer in the sandbox, or does not exist there | **Unverified**; not documented for Cloud Run | The same job | As A33 |
| A36 | The runner's extra command-line words (`--network internet`) reach the container unchanged | The job's `args` field, as for the existing arguments | The same job | The runner refuses unknown arguments and writes no result; the run fails |
| A37 | A job created with the submitter's custom role can mount a secret volume: creating it needs no Secret Manager permission of the caller, only the worker's `secretAccessor` | Documented for jobs: the job's service identity needs the role. A check on the caller at creation is **unverified** | One job, 1 task, 1 vCPU, `--timeout 1m`, one test secret with a made-up value, a script that prints only the value's length | Creation is refused (`create_job` fails, no run starts) and the setup would need one more permission |
| A38 | The secret volume, owned by root with mode 0400, is readable by the runner (the image's default user, root) | Documented: "root owns the volume" for jobs; the image's user is root | The same job | The runner refuses to start: "secret NAME cannot be read" |
| A39 | A secret that cannot be read (no permission, version disabled) fails at the runner's read, not at start | Documented: volume secrets have no start-up check, and a read fails at run time. **Seen otherwise once live** (a development build, 2026-12-21): without the worker's permission, the execution was never started. See P9 and P10 | The same job, once without the binding | Seen: the run is never started and may never end by itself. The tool now reports `start_refused` and `cancel` settles it (P9, P10) |
| A40 | By default (`script-user`): the sandbox's user can read the hand-off copy (0444) in the work volume, delete it from its folder (0777, owned by the runner), and create a private folder under the sandbox's `/tmp`. Seen from the sandbox, the copy is a plain file with one link, as written. With `any-sandbox-user`: it can read the copy (0444) in the read-only input volume | Reading and writing these volumes: A20, observed in the live runs. A writable `/tmp`: observed in the isolation check. Deleting another user's file from such a folder, on this kind of volume, and the link count the volume reports: **unverified** | The same job; each task's report records the modes, owners and user IDs | The script does not start; the run ends as `sandbox_failed`. A hand-off copy left behind is deleted by the runner and counted in the report |
| A41 | A mount at `/bluebox/secrets/NAME` is allowed: not under a reserved path, not sharing a path with another mount | Documented limits: not `/dev`, `/proc`, `/sys`, and two mounts cannot share a path | The same job | The job is refused at creation; no run starts |

### Further unknowns for the first live check (P1 to P8)

Added on 2026-12-20, after a second check of these settings. All **unverified**. Like the rows above, each needs a paid run that the owner approves. Record lengths, hashes, modes, user IDs and error kinds only, never a value.

| # | Unknown | What the tool does now | Smallest live check | If wrong |
| --- | --- | --- | --- | --- |
| P1 | How many user IDs and processes the sandbox has, and which user the script runs as | Records them in each task's report (`secret_delivery`: uid, gid, processes, process_uids) when secrets were given | The secrets job of A37, with a made-up value | With one user, both deliveries are equal in practice. With more, only `script-user` keeps the value from the others |
| P2 | With the network on, whether the sandbox can reach the outer container's local services, the sandbox launcher's control endpoint, or instance-internal and private (RFC 1918) addresses | Not probed | Connection attempts to a short fixed list, from the script | Something outside the sandbox is reachable. Treat it as an isolation failure and add it to the runner's checks before any further networked run |
| P3 | With the network on, which DNS resolver the sandbox uses; whether `metadata.google.internal` resolves only to the checked address; whether other metadata addresses exist | Checks the metadata server by address only (IPv4 and IPv6) | Resolve a few names; read `/etc/hosts` and `/etc/resolv.conf` | Add those addresses to the runner's checks |
| P4 | The secret volume's layout: owner, mode (0400 after the volume's default mode?), and whether the file is a link | Reads `/bluebox/secrets/NAME/value`, following a link, and records nothing about it | As A38, with `stat` and `lstat` from the runner | The runner refuses: "secret NAME cannot be read" |
| P5 | A line of JSON on standard output becomes a structured entry (`jsonPayload`) in Cloud Logging; how long entries take to appear | `logs` gives such a line back as JSON, with sorted keys and whole numbers as integers, and `logs --json` adds each entry's time, ID and task. Tested against stand-in entries only | Print 3 numbered JSON lines; read them with `logs --json` | The text differs from what the script printed (key order, number form). The script can prefix its lines so that they stay plain text |
| P6 | Internet traffic and Secret Manager access appear in the billing export, and are small | Leaves both out of the estimate, and says so | Read the billing export about 72 hours after a networked run | Update the notes on what the estimate leaves out |
| P7 | With the network on, how the checks of the metadata server fail (refused, unreachable or timeout), and how long they take | Records each check's outcome in the task's report (`probes`); retries a timeout once, for 3 s; only a connection counts as reachable | The job of A32 | A timeout is ambiguous. If timeouts are seen, a longer check is needed before relying on it |
| P8 | Caller labels (`--label`) are accepted on the job and the execution template, and appear in billing | Sends them, with its own labels | One run with `--label` | Creation is refused (`create_job` fails, no run starts) |

### A run that the provider never starts (P9 to P11)

Added 2026-12-21, after one live run of a development build whose worker could not read a listed secret. P9 and P10 were then seen as described in one live re-check (see [below](#first-live-check-december-2026)); P11 was not tested. What was seen there: the job and its execution were created, and for more than 20 minutes the execution had no start time, no end time, no task counts, and one condition, `Completed`, not true, with no reason and a message with the provider's "Permission denied on secret" text. Cancelling it was refused with `FailedPrecondition`. Deleting the job by hand ended it. The code for this was then tested against the simulator and stand-in clients only. **Everything below is unverified** unless the live check below says otherwise.

| # | Assumption | What the tool does now | Smallest live check | If wrong |
| --- | --- | --- | --- | --- |
| P9 | In the API, that condition is type `Completed` with state `CONDITION_FAILED`, and its message is the provider's reason. The run's own fields (start and end time, every count) stay unset | Reads it as "failed to start" only when all of that holds. While it lasts, the watch says so; after 2 minutes, or at once after a refused cancel, `run`, `fetch` and `reconcile` stop with exit 20 `start_refused`, the provider's words (one line, at most 300 characters) and the next step. Nothing is deleted | One job whose worker may not read its one test secret (made-up value), 1 task, 1 vCPU; `run --json` | With another state or type, the 2-minute stop does not happen. The refused cancel (P10) still leads to the same answer |
| P10 | Cancelling such an execution is refused with `FailedPrecondition`; deleting its job is accepted, and both the job and the execution are then gone; the provider never ends such an execution by itself | `cancel` settles it only when the execution shows no start, the provider reports the failed start or refused the cancel for its state, the run's start window (15 minutes) has closed, and no runner mark is in the run's files. It then reads the execution again, deletes the job, checks that the job is gone, deletes the files and closes the run as `failed`, `start_refused`. Before the window closes, it deletes nothing. Any sign of a start stops it | The same job: `cancel` before and after the start window, then `reconcile` | If deleting is refused, the run stays active and the error says so. If the execution starts later after all, the runner refuses the script once the start window has closed |
| P11 | A call to Google on a connection that died while the computer slept ends at its own deadline (30 s here) with a timeout error, and is not retried without end by the client library | Every call made while waiting passes a deadline; the generated Cloud Run clients have no default retry or deadline of their own. A call without a clear answer is tried up to 5 times in all, and each retry is said; then exit 20 `provider_unclear`, with nothing written to the ledger. After a sleep, the watch says so | Start `run`, put the computer to sleep for 10 minutes, wake it | A `run` that stays silent. The cloud run is not affected: stop it with Ctrl-C and use `fetch` |

### Network-access label, and the clock (P12 and P13)

Added for 0.3.0. **Not verified live.** Tested against the simulator and the request check only.

| # | Assumption | What the tool does now | Smallest live check | If wrong |
| --- | --- | --- | --- | --- |
| P12 | A job and its execution template accept the tool's label `bluebox-network=internet`, the job keeps it when read back, and, as a separate question, the label reaches billing data | Only a job whose configuration turns on the network gets it, on the job and on its execution template; a default job has no new label and is sent byte for byte as in v0.2.0. The label names the access only, never a secret. Its value is checked in the last look at the request; callers cannot set it (names starting with `bluebox` are the tool's). The tool never reads it back to decide anything | **Label on the job:** one run with the network on, then read the job's labels while it exists (read only). **Billing:** read the billing export about 72 hours later and look for the label. A job label that reads back proves nothing about billing | Creation is refused (`create_job` fails, no run starts), or the label is missing from billing data and cannot be used to match costs |
| P13 | This computer's clock and the clock that the runner sees in the cloud agree to well within the 15-minute start window | `cancel` settles a never-started run only after the start window has closed by this computer's clock; the runner refuses to start the script after the same moment by its own clock. A wall clock set back or forward only lengthens or shortens waits, and a watch that passes its limit ends as uncertain, never as finished (tested with simulated clocks). The settlement does not compare this clock with the provider's timestamps: the execution's creation time could only show a clock that was already ahead when the run was sent, not one that moved ahead later, so no such check was added | None needed if the computer keeps its time from the network | With this computer's clock far ahead, `cancel` could delete a never-started job before the window has really closed. The job and files are still deleted and checked, and the reservation is kept, but the claim that the runner would have refused the script rests on the clocks |

### A job that the provider reports missing (P14)

A known limit. The assumption is in the tool since 0.2.0; the way a missing job is counted changed in 0.3.0. **Unverified**, and no live check is planned: a wrong "not found" cannot be caused on purpose. The counting described here was tested offline only.

| # | Assumption | What the tool does now | If wrong |
| --- | --- | --- | --- |
| P14 | When the provider answers "not found" for a run's job five times in a row (polls about 2 s apart), the job is really gone | One such answer proves nothing. After five in a row, the watch stops and the run is held (`held`, warning `provider_status_missing`, `compute_state` `unknown` unless an end had already been seen). The tool cannot prove that a job reported as "not found" does not run, so such a run keeps its place among the active runs (`max_active_runs`) until the provider's own time limit must have ended any script of it, even after `reconcile --discard-outputs` closes it, unless its end is seen first. Its reservation is kept, so the daily limit still counts it | If the job does still exist, it keeps running for at most that time limit, and the run still counts as active, so no new run is let in beside it. The risk is bounded by time, not removed. The time is measured by this computer's clock: a clock ahead by more than the 120 s margin frees the place early by the difference. `reconcile RUN --discard-outputs` deletes nothing while the job is seen with an active execution |

**Who holds a place.** One rule is used by admission, `budget` (`active_runs`), `list` and the reports. Every run in a slot state (prepared, submitting, submit_unknown, pending, running, cancelling) holds a place. So does any run whose end was never seen (`compute_state` `unknown` or `may_be_active`), held or closed: a held run whose job was reported missing, the same run after `reconcile --discard-outputs`, or a submission closed because its job could never be found. It keeps its place until the *watch limit* (`holds_slot_until`): the end of its start window, plus the run's provider time limit, plus 10 s of shutdown, plus a margin of 120 s. After that, no script of it can still be running, because the provider ends a task at its own time limit and the runner refuses to start a script after the start window (a late container may still start, only to refuse). A run whose cleanup found its execution still active, such as a run recorded as never started whose execution then turned out to still exist (it "outlived" the record), keeps its place until a command settles it, with no time limit: an execution that the provider never started may never end. In this version, no command frees a place held until `holds_slot_until` earlier without seeing the run's end. Because of one such run, with `max_active_runs` 1, new runs can be refused for up to about 15 minutes (the start window, 900 s) + the run's provider time limit (its script time limit + 30 s) + about 2 minutes (10 s + 120 s) after the request: for a 1-hour script time limit, about 1 h 18 min. A run seen to end, or for which no job was created, holds none. In 0.2.0 and earlier candidates, a held run whose job was reported missing freed its place at once.

**Recovery is never refused; admission is.** A run that comes back, such as a never-started run whose job outlived its record, a held or cleaned-up run whose job is listed again with an execution that may still run, or a finished run whose job or files reappear, takes its place back without a limit check and is followed again. The count can then be above `max_active_runs`, and only in that way. While the count is at or above the limit, every new run is refused with `too_many_active`.

**The operator's way out** for a held run whose end was not seen:

- Run `blueboxctl fetch RUN` again (this is its `next_command`). If the job is listed again, the run is followed to its end.
- Wait until `holds_slot_until`. The run then stops counting, and stays `held` until you decide about its outputs.
- `blueboxctl reconcile RUN --discard-outputs` is your decision about the outputs only: it deletes the files and closes the run (exit 20, `compute_state` stays `unknown`), but the place stays counted until `holds_slot_until`. In this version, no command frees it earlier without seeing the run's end: only waiting does. A program should never run it by itself.

The human output of a run that is still counted without being in a slot state has a line starting `Slot`. In JSON, read `holds_slot` together with `compute_state`.

### First live check (December 2026)

**LIVE**, by the owner, in one dedicated project and one region (`us-central1`), on 2026-12-21: nine runs of a development build (`81fa099`), then one re-check of the never-started case on `df31a0c`. No real secret was used; values were made up. This is one check, not proof, and it says nothing about later changes, which were tested offline only.

| Rows | What was seen |
| --- | --- |
| Default profile | A connection to one public address failed, and a name lookup for a public name failed; the metadata server (IPv4, IPv6) and the Google API address did not answer; no credential variable or file was visible to the script |
| A32, A36, P7 | With `network = "internet"`, a public address was reachable (name lookup, TCP, TLS, HTTP). The metadata server and the Google API address still did not accept a TCP connection: IPv4 metadata and the Google API address timed out, IPv6 metadata was unreachable, and none connected |
| A33 to A35, P3 | As above. **With the network on, the metadata address still answers DNS:** it is the sandbox's name server, and name lookups work through it, while TCP to port 80 of that address does not connect. HTTP to the metadata server was not tried. Name lookups are not isolated with the network on. Whether other metadata names or addresses exist was not checked |
| P1 | The script runs as user ID 0 in the sandbox. `script-user` therefore keeps a secret from other sandbox users only if a workload creates some; any command the script starts runs as the same user |
| A37, A38, A40 | One made-up secret reached the script with the documented modes (file 0400 in a 0700 folder by default; 0444 in a 0555 folder with `any-sandbox-user`); the hand-off copy was gone afterwards; the length and hash matched. The runner could read the secret volume, but the volume's own owner, mode and links (P4) were not recorded |
| A39, P9, P10 | Without the worker's permission on the secret, the provider never started the execution (it did not fail at the runner's read), for more than 20 minutes. The tool of that build could not settle it; its job was deleted by hand. The re-check on `df31a0c` saw `start_refused` (exit 20) about two minutes after "not started"; inside the start window, `cancel` ended with exit 20 and deleted nothing; `reconcile` ended with exit 20 (`start_refused`, and `still_active` with `--discard-outputs`); after the window, `cancel` deleted the job and files, confirmed both gone and closed the run (`not_started`, exit 10); a second `cancel` changed nothing |
| P5 | `logs --json` gave JSON lines back with sorted keys. How long entries take to appear was not measured |
| Lifecycle | Script failure, the time limit, `cancel` of a run with a secret, and the one-active-run limit behaved as documented. Cleanup was verified for every run except the first never-started one, whose job was deleted by hand; in the re-check, `cancel` verified it. Once, `run` stayed at `pending` for more than a minute after the execution had ended, then finished correctly by itself; the computer may have slept, and it was not seen again with sleep prevented. This is not explained |
| **Not checked** | P2 as a whole: with the network on, five addresses on the host's side were tried and none connected (refused or timed out), which does not settle P2. P4 (the secret volume's own owner, mode and links), P6 (billing data) and P8 (caller labels in billing data), both pending, P11 (sleep), P12 (the network label), P13, billed cost against the estimate, larger images, egress limited to chosen destinations |

