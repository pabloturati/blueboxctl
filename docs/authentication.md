# How BlueBox signs in

**In short:** you sign in to Google once. For each command, `blueboxctl` uses that sign-in to borrow the rights of a restricted service account for up to an hour. By default, your script never gets any credentials.

This is only about **live** commands. `--dry-run`, `plan`, `setup --print` and `--simulate` never read a sign-in.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/who-acts-as-whom-dark.png">
  <img src="images/who-acts-as-whom-light.png" alt="Four steps. On your computer: your Google sign-in is used to get a one-hour pass for the submitter, a restricted service account. In your Google Cloud project: the runner acts as the worker, which can reach one bucket; your script runs in the sandbox with no credentials. Without submitter_identity, the second step is skipped." width="820">
</picture>

## The four identities

| Who | What it is used for | What it can do |
| --- | --- | --- |
| **You** | Asking Google for the submitter's pass | Whatever your Google account can do. That is why the tool should not work as you |
| **Submitter**, a service account | Everything `blueboxctl` does in the cloud: upload, create and delete the job, read results and logs | Create, run, cancel and delete Cloud Run jobs in the one project, read its logs, use the one bucket, and start jobs as the worker |
| **Worker**, a service account | The runner, the trusted code around your script | Read and write files in the one bucket |
| **Your script** | Your work, in the sandbox | Nothing in Google Cloud. By default it has no credentials: it gets no token, and the runner checks before every script that the metadata server, which hands them out, does not answer |

That table is the default. The configuration's [opt-in access](../README.md#opt-in-access-for-the-script) can change two rows, as below. Both were checked live only once, on a development build; see [provider assumptions](provider-assumptions.md#first-live-check-december-2026).

## What happens in a live run

1. `blueboxctl` checks the request and the limits. Nothing has been sent yet.
2. Google's library finds your saved sign-in, called **Application Default Credentials**.
3. With it, `blueboxctl` asks Google for a pass (an access token) for the submitter. Google allows this only if you have the role *Service Account Token Creator* on that account. The setup grants it.
4. The pass lasts up to one hour, is kept in memory only, and is renewed while a command runs.
5. As the submitter, `blueboxctl` uploads the files and creates the job. The job is told to run as the worker.
6. In the cloud, the runner reads the input from the bucket as the worker, starts your script in the sandbox without credentials, and writes the results back.
7. As the submitter, `blueboxctl` downloads the results, then deletes the job and the files.

If your computer goes to sleep, the job keeps running: it uses the worker's identity, not your sign-in.

## Two Google sign-ins, easy to mix up

| Command | Who uses it |
| --- | --- |
| `gcloud auth login` | The `gcloud` command itself. You need it for the one-time setup. **`blueboxctl` does not use it** |
| `gcloud auth application-default login` | Programs on your computer, such as `blueboxctl` |

- Being signed in to `gcloud` is not enough. You need the second one too.
- The second one is **shared**: other programs on your computer may use the same sign-in.
- On macOS, `gcloud` saves it in `~/.config/gcloud/application_default_credentials.json`. Treat that file like a password. `blueboxctl` does not copy or print it.
- If `GOOGLE_APPLICATION_CREDENTIALS` is set, Google's library uses the file it names instead.

The project always comes from the BlueBox configuration, not from `gcloud config`.

## Examples

The names are made up. The outputs are real, some shortened.

### Set it up once

Put both service accounts in `~/.config/blueboxctl/config.toml`:

```toml
worker_identity = "bluebox-worker@my-bluebox-lab.iam.gserviceaccount.com"
submitter_identity = "bluebox-submitter@my-bluebox-lab.iam.gserviceaccount.com"
```

Print the commands that create them, read them, replace `YOUR_ACCOUNT`, and run them yourself:

```bash
gcloud auth login
blueboxctl setup --print > setup.sh
bash -e setup.sh
```

This line of it lets your account act as the submitter:

```bash
gcloud iam service-accounts add-iam-policy-binding "$SUBMITTER" --project="$PROJECT" \
  --member="$OPERATOR" --role=roles/iam.serviceAccountTokenCreator
```

Then sign in for programs:

```bash
gcloud auth application-default login
```

### Check who it will act as

This works offline and sends nothing:

```console
$ blueboxctl plan examples/hello.py --timeout 1m
DRY RUN     checks and estimate only; sign-in, permissions and quota are not checked
Project     my-bluebox-lab (us-central1)
Acts as     bluebox-submitter@my-bluebox-lab.iam.gserviceaccount.com
```

### Check that the sign-in works

`reconcile` without a run name only looks; it starts and deletes nothing. If the sign-in and the permissions are right, it ends with `nothing left` (exit 0), or lists what it found (exit 30).

```bash
blueboxctl reconcile
```

### Not signed in

```console
$ blueboxctl run examples/hello.py --timeout 1m
blueboxctl: auth_failed_before_submit: the Google sign-in failed before anything was uploaded or created; nothing was submitted
blueboxctl: sign in (gcloud auth application-default login), then run the same command again; the same --idempotency-key is safe to reuse
$ echo $?
6
```

If the sign-in expires while a run is active, the cloud job is not affected. Sign in again, then run `blueboxctl fetch RUN`.

### Without a submitter

If `submitter_identity` is missing from the configuration, the tool still works, but as **you**, with all your rights:

```console
$ blueboxctl plan examples/hello.py --timeout 1m
Acts as     your own Google sign-in (no submitter_identity is set)
Warning     no_submitter_identity: without submitter_identity in the configuration, the tool acts with all rights of your own Google sign-in
```

### Sign out

```bash
gcloud auth application-default revoke
```

This also signs out every other program that uses the same sign-in. It does not sign out `gcloud` itself; that is `gcloud auth revoke`. A pass that was already issued can stay valid until its hour is over.

## Secrets for the script

Only if the configuration's `[workload.secrets]` lists them, and only those a request names with `--secret`. Checked live once, with made-up values; see [provider assumptions](provider-assumptions.md#first-live-check-december-2026).

| Who | What changes |
| --- | --- |
| **You** | Nothing. `blueboxctl` never reads a value: your sign-in is not used for Secret Manager, and the value never reaches your computer unless the script writes it to an output |
| **Submitter** | No new permission. But it can start jobs as the worker, so **anyone with the submitter's pass can read every secret the worker can**, with a job of their own |
| **Worker** | `roles/secretmanager.secretAccessor` on each listed secret, one binding each, on that secret only. The job's secret volumes use it. The runner, which acts as the worker, reads the value and copies it for the script |
| **Your script** | Can read each secret it was given, and so can every process it starts. Still no Google credentials from this tool, as long as the metadata server does not answer and the secret is not itself a Google credential (a key file or a token). Do not list one |
| **Other users in the sandbox** | By default (`secret_delivery = "script-user"`), none once the script runs: the files are in a folder of the script's own user (0700, files 0400). Before the script starts, the hand-off copy is readable by any user there. With `secret_delivery = "any-sandbox-user"`, a test-only setting for made-up values, every user in the sandbox can read the files for the whole run. Each task's report records the mode and owner of the files, never the value |

`setup --print` prints the bindings and grants nothing:

```bash
gcloud secrets add-iam-policy-binding api-token --project="$PROJECT" \
  --member="serviceAccount:$WORKER" --role=roles/secretmanager.secretAccessor
```

A binding allows every version of that secret. The configuration pins one version, so each run's plan and record say which.

**Rotating a secret.** Add the new version in Secret Manager, change the version number in the configuration (re-pin the ledger with `init --pin-policy --accept-policy-change` if it is pinned), then disable or destroy the old version. The binding stays as it is. A job made by other means could still read every enabled version, so do not leave old ones enabled.

To take access away, remove the binding; the next run that names the secret fails before the script starts.

## What this does not protect

- **Your computer.** Someone who can read your files can use your saved sign-in. So can a script you run with `--simulate --trust-script`, because it runs as you, with no isolation.
- **You.** The submitter limits what the tool does, not what you can do with your own account.
- **A secret, once given to a script.** The script can print it, write it to an output or, with the network on, send it anywhere.

More: [threat model](threat-model.md), [security](../SECURITY.md).
