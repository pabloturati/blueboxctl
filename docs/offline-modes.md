# Offline modes

Two ways to use BlueBox without an account, a sign-in, a configuration or any cost. Neither imports a Google library, looks for credentials or opens a connection.

## Dry run

`blueboxctl run … --dry-run` is the same as `blueboxctl plan …`: it checks the script, the inputs and the limits, and prints the estimate. It starts nothing and reserves nothing; it only creates the empty local ledger if there is none, and with [strict state](../README.md#the-ledger-and-strict-state) it refuses instead, as it does for a ledger it cannot read. Other options of `run`, such as `--detach`, are accepted and have no effect.

- It uses your configuration if you have one. If not, it uses made-up names and the default limits, and warns. A file that you name with `--config` or `BLUEBOX_CONFIG` must exist.
- Prices come from a table in the package, with a date. They are list prices, without free tier or credits. With your own configuration, prices older than 30 days are refused, as in a live run.
- **It does not check** your sign-in, permissions, quota, the bucket or the sandbox. Only a live run meets those.

## Simulation

`blueboxctl run … --simulate` uses the same code as a live run for limits, reservations, uploads, waiting, time limits, cancelling, collecting, hash checks and cleanup. Only the cloud behind it is replaced, by folders and processes on your computer. The test suite uses the same simulator.

| Part | In the simulator |
| --- | --- |
| Your script | **Really runs**, once per task, as a local process. A result is a real result of the script on your computer |
| Tasks, time limits, cancelling, exit codes, outputs | Real processes, really stopped, really checked. A background process that your script detaches can be missed. It then keeps running after the run and its time limit, and the report does not show it |
| The estimate | The same calculation as a live run. Nothing is charged |
| Google Cloud: jobs, storage, logs | Local files that follow the documented behavior, as the project understands it |
| Start-up time, speed, CPU type, billing | **Not modeled.** Never read a simulated time as a cloud time |
| The sandbox and its blocked network | **Not there.** The runner's isolation check is answered by the simulator |
| Time to delete a sandbox | The simulated launcher has 30 s, for computers with many processes. The real runner keeps 5 s. This is a difference of the simulator only |
| Permissions, quota, outages | Not modeled. The test suite injects some failures; the command line does not |

A passed simulation shows that the script and the request work together here. It does not show that a live run will work. It is not a Google emulator.

### Your own script

The built-in scripts are `example:split`, `example:fail` and `example:slow`. Any other script is refused unless you add `--trust-script`, because it runs as you, with **no isolation**: it can read your files and use the network. It gets a new, almost empty environment, a private temporary folder as its home, and the time limit of the run. The number of tasks is limited as in a live run; CPU, memory and the processes it starts are not.

### Separate from live runs

- Run names start with `sim`. `status`, `logs`, `fetch`, `cancel`, `list` and `reconcile` need `--simulate` to see them, and refuse a live run's name together with `--simulate`, and the other way round.
- The ledger, the daily budget and the simulated cloud are in `~/.local/state/blueboxctl/simulated`. To start again, delete that folder when nothing is running (`chmod -R u+w` first, if a run was killed). What scripts printed stays there until then, for `logs`. Outputs go to `out/RUN` or to `--out`.
- The names of the project, bucket and identities are always made up. `--config PATH` only changes the limits and the [`[workload]` settings](../README.md#opt-in-access-for-the-script). With the network setting on, the simulated "internet" answers and the simulated metadata server does not: that is what the tool expects from Google, not something seen there. A requested secret gets a made-up value ("made-up value of NAME"); no real secret is read. The simulator isolates nothing either way.
- Text starts with `SIMULATED`, and JSON has `"mode": "simulated"`.
- If the simulator fails, the command fails. It never falls back to a live run.
