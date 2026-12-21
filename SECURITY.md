# Security

`blueboxctl` is a small research utility. It has had no independent security audit, and no support or response time is promised.

## Supported use

- Your own, trusted scripts. **Do not use it to run code you do not trust.**
- One person, one computer, and a Google Cloud project used for nothing else.
- No secrets in scripts, inputs, outputs or printed text. Scripts and files are uploaded to your bucket, and printed text goes to Cloud Logging.
- A normal user account. It never needs `sudo`.

What it protects, and where that stops: [docs/threat-model.md](docs/threat-model.md).

## Limits to know

- **It does not cap your bill.** Limits work on estimates, per computer. Set a budget and a spend cap in Google Cloud as well; those are not instant either.
- **The sandbox is a Google Preview feature.** It passed one set of ordinary checks. That is not proof against an attacker.
- **Without `submitter_identity` in the configuration,** the tool acts with all the rights of your own Google sign-in. It warns about this. See [How BlueBox signs in](docs/authentication.md).
- **`--simulate` isolates nothing.** With `--trust-script`, your script runs as a normal program on your computer, as you. It gets a clean environment and a time limit, but it can read your files and use the network.
- **Zero retries is not a strict promise** that a task can never run twice.
- **Secrets given to a script can be read by the script and everything it starts.** They are off unless the configuration lists them and a request names them. By default they are moved into a folder that only the script's user can read before the script starts; `secret_delivery = "any-sandbox-user"` lets every user in the sandbox read them, for tests with made-up values only. `blueboxctl` never writes a value anywhere; the script can. See [who can read a secret](docs/authentication.md#secrets-for-the-script).
- **Opt-in access was checked live only once.** A development build ran it in December 2026, in one project ([what was seen](docs/provider-assumptions.md#first-live-check-december-2026)). The script then ran as user ID 0 in the sandbox. With the network on, the metadata address still answered name lookups (it is the sandbox's name server), while TCP to its port 80 did not connect: name lookups are not isolated with the network on. A configuration's `[workload]` table can let the script reach the internet, or read listed secrets. Each takes away part of the isolation, and internet traffic is not bounded by the estimate. Leave it out unless you need it. See [the threat model](docs/threat-model.md#opt-in-access-checked-live-once).
- **Whoever picks the configuration decides.** `--config`, `BLUEBOX_CONFIG` and `BLUEBOX_STATE` choose the limits, the network and the secrets. Strict state, a bound ledger and a pinned ledger refuse a changed configuration on this computer only; they cannot stop someone who holds the submitter identity. Limit who can act as the submitter, and grant the worker only the secrets you list. See [who is the operator](docs/threat-model.md#who-is-the-operator).
- **Older versions ignore `BLUEBOX_STRICT_STATE`.** Put `strict_state = true` in the configuration instead: older versions refuse that configuration.

## Stop and clean up

```bash
blueboxctl list --active      # runs that are not finished
blueboxctl cancel RUN         # stop it, then collect and clean up
blueboxctl reconcile          # list what is left; deletes nothing
blueboxctl reconcile RUN      # settle and clean up one run
```

Use the same `--config` as for the run; the tool refuses another project.

**If the tool says "uncertain" (exit 20), do not submit the work again.** Follow its `Next` line. If it cannot settle the run, open Cloud Run > Jobs in the Google Cloud console for your project, look for the job whose name contains the run ID, and cancel or delete it there. Then run `blueboxctl reconcile RUN`.

**If it says `start_refused`,** Google never started the run and reports that it cannot, for example because the worker may not read a secret. Fix the cause. Once the run's start window has closed (15 minutes after the request), `blueboxctl cancel RUN` deletes its job and files, checks they are gone, and closes it. It deletes nothing while the run shows any sign of a start.

**If you think credentials leaked:** run `gcloud auth application-default revoke`, then review the permissions of the two service accounts. The tool creates no key files.

## Reporting a problem

Please report a security problem in private, not in a public issue:
[open a private report](https://github.com/pabloturati/blueboxctl/security/advisories/new). You need a GitHub account.

Say which version you used, what happened, and how to repeat it. Remove project names, account names, tokens and private data from logs first. This is one person's project: there is no promised response time and no reward program.
