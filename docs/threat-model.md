# Threat model

**Date:** 2026-12-18, updated 2026-12-20 · This describes what the tool protects, how, and where that stops. It is the project's own review, not a certification or a penetration test.

## What it is for

One trusted person runs **their own** Python script, from their own computer, in a Google Cloud project used for nothing else. The script may have bugs. The time, size and number of tasks are bounded, and by default it has no network access and no credentials.

**It is not** a safe place for hostile code, a multi-user service, or a limit on your bill.

## What is protected

| Asset | Main risk |
| --- | --- |
| Google credentials and tokens | Reaching the script, a log, a report or the repository |
| Money | Work started twice, left running, or larger than agreed |
| Other things in the project | Being deleted or changed by cleanup |
| Files on the computer | Being overwritten, or written outside the output folder |
| The script, inputs and outputs | Being lost, mixed up or read by others |
| The truth of the report | Saying "succeeded" or "cleaned up" when that is not known |

## Who could cause harm

| Actor | Treated as |
| --- | --- |
| The operator | Trusted. Can raise limits in the configuration, use another state folder, or use the console. Nothing here stops a trusted administrator. See [who is the operator](#who-is-the-operator) |
| The script | Trusted intent, possibly buggy. The sandbox limits the damage if a script goes wrong |
| Input and output data | May be malformed or malicious |
| A second process, terminal or computer | Accidental races are expected |
| The container image and Python packages | Trusted once chosen; see [Supply chain](#supply-chain) |
| Google Cloud | Trusted to enforce its own limits. May answer late, unclearly or not at all |

## How data moves, and who enforces what

```
 your computer                     Google Cloud project (dedicated)
 ┌───────────────────┐  upload    ┌──────────────────────────────────────────┐
 │ blueboxctl        │──────────▶ │ private bucket   runs/<run>/in, out       │
 │ config, ledger    │  create    │                      ▲ mounted            │
 │ your Google login │──────────▶ │ Cloud Run job: OUTER RUNNER (trusted)     │
 │                   │            │   worker identity, bucket, time limit     │
 │                   │            │   ┌─────────────────────────────────────┐ │
 │                   │  download  │   │ SANDBOX (Preview): your script      │ │
 │ outputs, checked  │◀────────── │   │ no bucket, credentials or internet  │ │
 └───────────────────┘  delete    │   └─────────────────────────────────────┘ │
                                  └──────────────────────────────────────────┘
```

| Enforced by | Controls |
| --- | --- |
| **The command on your computer** | Limits on size, time, tasks and estimated cost. One create call per run. Ownership checks before deleting. Hash and name checks on downloads. Other computers and the console are outside its view |
| **The outer runner (trusted code)** | Checks input hashes. Starts the script only in the sandbox, after an isolation check. Applies the script's time, output and log limits. It needs the worker identity to read inputs and write results; the script is never given it |
| **Google Cloud** | The time limit for each task, the number of retries (0), the sandbox, access rights, memory, and the bucket's 2-day expiry |
| **You** | The project, its permissions, budgets, the image and the script |

An application check is not a provider guarantee. If the computer dies, only Google's controls remain: the task's time limit, zero retries and the bucket expiry.

## What Google documents, and what it does not

Read 2026-12-18 in the official documentation (links below). "Observed" means seen in this project's 64 live jobs: the 58 in [`benchmarks/`](benchmarks.md#data), and 6 later checks of the fixes.

| Topic | Documented | Not documented, or weaker than it sounds |
| --- | --- | --- |
| Sandbox isolation | "Sandboxes isolate process execution." They run "within the same instance as your container, sharing its allocated CPU and memory" | The technology is not named. There is no list of what it does not protect against. It is a Preview feature, offered "as is". Not a separate machine |
| Sandbox network | Outbound traffic is blocked by default | *Observed* blocked in a full probe. A small check before every script tries the metadata server, one internet address and one Google API address. Nobody tried to get around it |
| Credentials | Sandboxes do not inherit the container's environment. By default they cannot reach the metadata server, which hands out tokens | The mechanism is not described |
| Root file system | Writable by default in a template sandbox | The tool asks for a read-only one |
| Time limit | Task timeout, then a stop signal and a forced stop 10 s later | *Observed* 3 of 3 times with a script that ignored the signal |
| Zero retries | With 0, "tasks only run once and are not retried on failure". During maintenance, tasks without GPUs are moved while running, not restarted | No stated "at most once" guarantee for every kind of failure. *Observed*: no repeat in the 253 task runs of those 58 jobs |
| Spend cap | Covers Cloud Run, per project and month | "Isn't instant and any cost overages are billed as normal" |
| File expiry | Deletes files after 2 days | No guaranteed time. Can take a day or more longer |
| CPU | Only "variable CPU platforms" | Speed varies a little between runs |

**Why the passed probe is not a security proof.** It tried a fixed list of ordinary actions: read a token, open connections, see the bucket, write outside the allowed folders. All were refused. It did not attack the sandbox, its launcher or the kernel. It passed twice at full strength, in one region, on a Preview feature that can change. It supports "a buggy script does not reach the network or credentials by accident". It does not support "a determined attacker cannot get out".

## Scenarios

| What goes wrong | What limits it | What remains |
| --- | --- | --- |
| The script loops forever | Runner limit; Google's limit 30 s later | Cost up to the estimate |
| The computer dies during a run | Google's limit, zero retries. `fetch` later collects and cleans up | The job entry and files stay until then. An ended job costs nothing; files expire |
| The create call gets no clear answer | It is never sent again. The run is looked up by its exact name | You may have to wait and run `reconcile` |
| The computer sleeps, or the connection dies, while `run` waits | Every call to Google has its own deadline; retries are few, said and bounded; a call without a clear answer changes nothing in the ledger | `run` may stop as uncertain (exit 20); `fetch` collects later |
| Google never starts the run, for example because the worker may not read a secret | Reported as `start_refused`. `cancel` deletes the job only when the execution shows no start, the provider reports the failed start or refused the cancel, the start window has closed (the runner then refuses to start the script) and no runner mark is in the files; it reads the execution again just before deleting | The run keeps its place among the active runs until then. Provider behaviour seen once, not yet checked again (see P9 and P10 in the provider assumptions) |
| The same request is sent twice | The same key gives the same run, locally and in the bucket | After a completed cleanup **and** a lost ledger, the same key can run again |
| The script tries to read credentials or use the network | The sandbox; an environment built from scratch; a check before each script | The sandbox is a Preview feature |
| The script writes links, odd names or huge output | Checked in the runner and again on the computer | Output that breaks a rule is refused or held |
| The script lies about its own result | It can only affect its own run | A script can fake its own exit code. Its result is a claim |
| Cleanup runs with another project's configuration | Refused before anything is read or changed | – |
| Cleanup meets something it did not create | Exact name, labels, installation ID and version are checked | Anyone with your project rights can still delete by hand |
| A task is run again by Google | The runner refuses if the task already started or has a result | The check is not atomic, so two starts at the same moment could both pass. A repeat could still be billed |
| The worker identity is misused by changed runner code | The identity reaches one bucket only | It can change other runs' files in that bucket. The runner file is not signed. Use one run at a time if that matters |
| The daily limit is avoided | – | It is per computer and per state folder. It guards against accidents, not against the operator |
| A lost or moved ledger starts a new daily budget | With strict state, live commands refuse a missing ledger, an unnamed, relative or linked state folder, and the per-user default. Only `init --new-ledger` creates a ledger, never over any file that is there, and it says that history starts from zero. The `ledger_missing` message says to restore the ledger | Off by default. Strict state catches accidents, such as another working folder or an unset variable. Whoever can delete the ledger can also run `init --new-ledger` for a configuration that names no `ledger_id` |
| An empty, damaged, locked or half-written ledger | Named as `ledger_corrupt` or `ledger_unreadable`, never as missing. `budget` fails instead of showing a full budget. `init` never adopts such a file | A person has to look at it. The tool does not repair or replace it |
| Two environments use each other's ledger | A ledger made by `init --new-ledger` for a configuration with `strict_state` is bound to it: it refuses any configuration that does not name its `ledger_id`, and the configuration refuses any other ledger or state folder | Off by default. A copy of the ledger has the same ID: see the next row |
| Two copies of one ledger both take runs, each with its own daily total | `init --freeze` stops new runs and `backup PATH --retire` hands the ledger over: a consistent copy, frozen until `init --activate` where it is used, and the old ledger retired for good with the same hand-over ID. SQLite itself refuses a new run on a frozen or retired ledger, older versions included, and a retired ledger changes no run. `budget` shows the state, its time and reason, the hand-over ID and a digest of the content | Marks inside one file. A copy made with `cp` or restored from an older backup carries no mark, and nothing on one computer can see another. The fence is in Google Cloud: at a hand-over, remove the old computer's right to act as the submitter identity. A hand-over cut off before the old ledger is retired leaves two frozen files; the old one is still in charge |
| The configuration is changed or switched (`--config`, `BLUEBOX_CONFIG`) to raise limits, open the network or add secrets | With a pinned ledger, `plan` and `run` refuse any change to `[policy]`, `[workload]`, the project, region, bucket, image or identities (`workload_changed`, `policy_changed`, `settings_changed`). The ledger itself refuses such a run from older versions too. Every pin is kept in an append-only record | Off by default. Whoever can run `init --pin-policy --accept-policy-change`, or edit the ledger file, can change the pin. It binds this computer only, not the submitter identity |
| An older version is used on a strict, pinned or bound setup | Older versions refuse a configuration with `strict_state`, `state_path`, `ledger_id` or `[workload]`, and a pinned or bound ledger refuses their runs | Older versions ignore `BLUEBOX_STRICT_STATE`: with only the variable, they create a new ledger. Use the configuration key |
| A simulation touches something real | Its own ledger, made-up names, and no Google client. Run names of the two modes are refused by the other one. Your own script needs `--trust-script` | With that option the script runs on your computer, as you, with no isolation. See [Offline modes](offline-modes.md) |
| Logs reveal data | Reports do not include secrets | Whatever the script prints goes to Cloud Logging and stays for the project's retention time |

## Who is the operator

Whoever controls the configuration file, `--config`, `BLUEBOX_CONFIG`, `BLUEBOX_STATE`, `BLUEBOX_STRICT_STATE` or the environment of the command is the operator. They choose the limits, the network mode and the secrets. "A request cannot turn it on" means that the options of `plan` and `run` cannot; it does not mean that the person who picks the configuration cannot. A less trusted caller, such as a program that writes requests for you, must go through a wrapper that fixes all of these and passes on only the request.

Strict state, a bound ledger and a pinned ledger make a changed or switched configuration fail loudly **on this computer**. They are client-side checks. They cannot stop anyone who holds the submitter identity, or your own Google login, and uses other tools: such a person can create a job whose runner has the network on, or that mounts any secret the worker identity can read, and no ledger sees it. What bounds that is set up in Google Cloud, by the owner, and is not checked by this tool:

- **Who can act as the submitter.** Grant the right to impersonate the submitter identity (`roles/iam.serviceAccountTokenCreator` on it) only to the one person or machine that runs `blueboxctl`, and create no keys for it.
- **What the worker can read.** Grant the worker `roles/secretmanager.secretAccessor` only on the secrets that the configuration lists, never on the project. Then a job made by other means can mount no other secret.
- **What it can cost.** The project's budget alerts and spend cap, as in the [one-time setup](../README.md#one-time-owner-setup).
- **What was done.** Cloud Audit Logs record who created each job, so a job made outside this tool can be found afterwards. Whether that record shows the job's arguments, such as `--allow-egress`, and whether an organization policy can refuse such jobs beforehand, was not checked.

## Opt-in access: checked live once

Everything above describes the default, which these settings do not change. The owner can give the script more, in the configuration's `[workload]` table. A request can only choose among what the configuration lists, and older versions of the tool refuse such a configuration. **It has run on Google Cloud only once,** on a development build in December 2026 ([what was seen](provider-assumptions.md#first-live-check-december-2026)); otherwise it was tested against the simulator and a fake sandbox launcher, which isolate nothing. The provider facts it relies on are listed in [provider-assumptions.md](provider-assumptions.md#opt-in-access-checked-live-once).

**For code you did not write.** These settings may be used for semi-trusted code, such as code that a program wrote, not one trusted person's own script. Then, as far as the checks above hold: the script still gets no worker token while the metadata server does not answer; it cannot reach the bucket or other runs' files; its time, tasks and size are bounded, and the provider ends it at the time limit. What does not hold: with the network on, everything the script can read, every input and every secret it was given, can leave, and its traffic is not bounded. Give such code only secrets made for it, with the least rights, and treat its outputs as untrusted.

### Network (`network = "internet"`)

| | |
| --- | --- |
| What changes | The runner starts the sandbox with `--allow-egress`. Google documents that this "disables network isolation and exposes VPC/external endpoints reachable by the host" |
| What the runner still checks | Before every script: the metadata server (169.254.169.254, and the IPv6 address that Compute Engine documents) and the Google API address (199.36.153.8) must not answer. The script never starts if one does, and the run ends as `isolation_failed`. A check that times out is tried once more, for 3 s, because a timeout cannot tell "blocked" from "slow"; it still counts as closed, and each check's outcome (connected, refused, unreachable, timeout, error) is recorded in the task's report. The other checks stay: the runner's folders, its environment and the read-only inputs |
| Why the metadata server matters | It hands out the worker identity's token. With that token, a process can read and change every run's files in the bucket |
| What Google does not say | Whether a sandbox with egress can reach the metadata server. The documentation only says that sandboxes have no access to it *by default*. If it can, every run with the network on fails before the script runs. Accepting the token in the sandbox instead would be a separate decision, and it is not offered |
| What is not limited | Where the script connects and what it sends. Anything it can read, its inputs included, can leave. Its traffic is not in the estimate and not under any limit of this tool |
| What the job says | The network mode is in the job's own command line, not only in the bucket. The runner refuses to start if the two differ, so a changed file in the bucket cannot turn the network on |

The check is a check, not proof: it opens a connection to three addresses and closes it. Like the default check, it does not show that a determined script cannot find another way.

What each kind of address means with the network on:

| Address | Expected | Why it matters |
| --- | --- | --- |
| The public internet | Reachable: that is what the setting is for | Anything the script can read can leave |
| Private addresses reachable by the host (VPC, the instance, the outer container's local services, the sandbox launcher) | **Unknown** (P2). In the one live check, five such addresses were tried and none connected; that does not settle P2 | A local service of the outer container would be outside the sandbox. A live check is needed before this is trusted |
| The metadata server (IPv4 and IPv6) | Must not answer; checked before every script | It hands out the worker's token. If it answers, the script does not run |
| 199.36.153.8, the private Google API range | Must not answer; checked before every script | Not a credential: a Google API needs a token. It is a sign that traffic takes an internal route that this design did not expect. Public Google API names are reachable like any other internet address |

### Scenarios with the network on

| What goes wrong | What limits it | What remains |
| --- | --- | --- |
| The script sends data out | Nothing: the owner allowed it | Anything the script can read can leave |
| The script uses the network heavily | Nothing in this tool | The cost of that traffic, outside the estimate |
| The script tries to get the worker's token | The check before the script, if the metadata server answers at that moment | The check is not a provider guarantee |
| A changed specification in the bucket asks for the network | The runner compares it with the job's command line | – |

### Secrets (`[workload.secrets]` and `--secret NAME`)

The configuration lists Secret Manager secrets by reference, each with a pinned version number and in the configuration's project. A request names the ones it needs. Anything else is refused, before any upload, and the refusal does not repeat what was asked for, in case it was a value.

| | |
| --- | --- |
| How the value travels | The job mounts each requested secret as a Cloud Run secret volume, for the trusted runner's container only. By default (`script-user`), the runner copies each value into a hand-off folder of the sandbox's in-memory work volume. Before the script starts, the sandbox's first step, which runs as the script's user, moves it into a new folder under the sandbox's `/tmp` that only that user can open (folder 0700, files 0400), deletes the hand-off copy and checks that it is gone and that it owns the new files. It refuses a hand-off copy that is a link or has a second name, and a hand-off folder that is not a plain folder. If any of that fails, the script does not start. The private copy is removed when the script ends, is stopped or times out; the runner removes the hand-off folder after each task, also when the sandbox never started. With `any-sandbox-user`, the copy stays in the read-only input volume, mode 0444. The script reads `$BLUEBOX_SECRETS_DIR/NAME` |
| Where the value never goes | Your computer, the command line of any process, the bucket, the job's environment, the logs that `blueboxctl` writes, the ledger, `plan`, reports, `--json` output and error messages. Only names reach those; references are in the configuration and the job. Tests follow a made-up value through a whole simulated run and look for it in every file and output |
| Who can read it | The script and every process it starts. The runner. The worker identity, and so anyone who can start jobs as the worker: **the submitter too**, with a job of its own. Anyone with `secretAccessor` on that secret. Inside the sandbox: by default, only the script's user once the script runs, but every user of the sandbox during the hand-off, before any request code runs; with `any-sandbox-user`, every user of the sandbox for the whole run. Root in the sandbox, if there is one, can always read it. File modes keep other users out, never the script's own user, which owns the file |
| What the run records | The delivery, the user and group IDs the script runs as, the processes and their user IDs seen in the sandbox, and the mode and owner of each secret file and folder, never the value. Also whether the hand-off copy was removed, and how many were left after the run. The live check that settles P1 reads this |
| What the script can do with it | Anything. It can print it (then it is in Cloud Logging), write it to an output file (then it is in the bucket and on your computer) or, with the network on, send it anywhere |
| Permission | One `secretAccessor` binding per listed secret, for the worker only, on that secret only. `setup --print` prints it and grants nothing. The worker's other permissions do not change |

**Why this delivery.** Three were possible, and two are ruled out by Google's own documentation. The sandbox reference says, for `--env`, "never pass secrets", and for `--mount`, "never mount secrets"; and a sandbox can only be given in-memory volumes, so a secret volume cannot reach it directly. Reading the value from the laptop and uploading it would put it in the bucket and on the submitter's side. So the value goes from Secret Manager to the runner's container, which already holds the worker's token and is trusted, and from there into one of the sandbox's private in-memory volumes. They belong to one task and are gone when it ends. The runner cannot give the files to the script's user directly: the sandbox may use another user ID, which is not known before a live check. So the files are first readable by any user in the sandbox, and the sandbox's own first step, as the script's user, takes them into a private folder. The only window is before the script starts. In the one live check, the script ran as user ID 0; where the sandbox has no other user, the two modes are equal in practice. The runner hides its own copy of the mount (`/bluebox/secrets`) from the script and checks it is unreachable, as for the bucket folders. This still gives a value to a sandbox, which the reference advises against; it is done only for secrets the owner listed and the request named.

**Checks.** Every secret the job mounts must be listed in the configuration, at the listed version, or the job is not sent. The delivery is named on the job's command line when it is not the default, and the runner refuses to start if the job and the bucket's specification differ, so a changed file in the bucket cannot open the secrets to every user. The runner refuses to start if the job's mounts and the bucket's specification name different secrets, if a value cannot be read, or if it is above 64 KiB. The script does not start if the files cannot be read in the sandbox. A version is always a number, so the plan and the record say which value was used; `latest` is refused.

### Scenarios with secrets

| What goes wrong | What limits it | What remains |
| --- | --- | --- |
| A request asks for a secret that is not listed | Refused before upload | – |
| A request tries to give a value | No option takes one | – |
| A changed specification in the bucket asks for another secret | The job mounts only what was requested; the runner compares the two | – |
| The script leaks the value | Nothing in this tool | The value is in logs, outputs or, with the network on, anywhere |
| The submitter's key is stolen | – | It can start a job as the worker and read every secret the worker can |
| A secret is listed by mistake | Each run's plan shows its name, and `setup --print` the binding | Once granted, every request can name it |
| Another user in the sandbox reads the secret | By default, the file is private to the script's user before the script starts | The hand-off window before the script; root in the sandbox. With `any-sandbox-user`, the whole run |
| A changed specification in the bucket asks for `any-sandbox-user` | The runner compares it with the job's command line | – |

## Supply chain

- The tool itself has no dependency. Real runs use three Google client libraries and what they need. Exact tested versions and hashes are in `uv.lock`.
- The runner uses only Python's standard library. The container image is pinned by digest, not by name. It is the official `python` slim image and is not rebuilt here, so **its own vulnerabilities and updates are yours to follow**.
- Nothing is downloaded or run by the installer except these packages.

## Not checked

- Attacks on the sandbox, its launcher or the kernel.
- Google's isolation between customers.
- The contents of the container image.
- Real cloud runs started from Linux (only the offline modes and tests are checked there), and Windows computers.
- [Opt-in access](#opt-in-access-checked-live-once) on Google Cloud, beyond one live check ([what it did not cover](provider-assumptions.md#first-live-check-december-2026)).
- Behaviour on accounts, regions or machine sizes other than those in the study.

## Sources

Read 2026-12-20, for [opt-in access](#opt-in-access-checked-live-once): `run/docs/code-execution`, `run/docs/reference/sandbox-cli`, `run/docs/configuring/jobs/sandboxes`, `run/docs/configuring/jobs/secrets`.

Read 2026-12-18, on docs.cloud.google.com:
- Sandbox: `run/docs/code-execution`, `run/docs/configuring/jobs/sandboxes`, `run/docs/reference/sandbox-cli`
- Jobs: `run/docs/container-contract`, `run/docs/configuring/task-timeout`, `run/docs/configuring/max-retries`, `run/docs/jobs-retries`, `run/docs/managing/job-executions`
- Access: `run/docs/reference/iam/roles`, `iam/docs/roles-permissions/run`, `storage/docs/access-control/iam-roles`
- Money and files: `billing/docs/how-to/budgets-spend-caps`, `storage/docs/lifecycle`, `storage/docs/soft-delete`

More detail: [provider-assumptions.md](provider-assumptions.md).
