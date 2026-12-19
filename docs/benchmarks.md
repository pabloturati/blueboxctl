# Benchmarks

**Date:** 2026-12-19 · Times are medians, start to finish, with the range and the number of runs (n). Every run used the same script ([`workloads/collatz.py`](../workloads/collatz.py), version 1) and gave the expected checksum, except the fractal.


**These runs were made in December 2026, before the tool was renamed to BlueBox.** It was called Evanesce then. The method and the script's calculation are the same, but no benchmark has been repeated with the renamed code.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/same-job-three-computers-dark.png">
  <img src="images/same-job-three-computers-light.png" alt="Seconds from start to finish. 300 million numbers: cloud with 32 workers 382, MacBook Air 487, Mac mini 190. 60 million numbers: cloud 147, MacBook Air 84, Mac mini 34." width="820">
</picture>

## Computers

| | Mini | Air | Cloud |
| --- | --- | --- | --- |
| Hardware | Mac mini, M4 Pro: 10 fast + 4 efficient cores | MacBook Air, M4: 4 fast + 6 efficient cores | Cloud Run jobs, `us-central1`, 1 vCPU and 2 GiB per worker, sandbox (Preview) |
| When | 2026-12-18, evening | 1, 2 and 4 workers: 12-16. Others: 12-18, morning | 12-16 to 12-18 |
| Conditions | Power adapter, almost idle | Normal use on 12-16; battery and light use on 12-18 | Shared CPUs of four models |
| Part of the study? | **No, supplementary** | Yes | Yes |

## Long job: 60 million numbers

| Workers | Mini | Air | Cloud | Cloud, computing only | Cloud cost per run |
| ---: | --- | --- | --- | ---: | ---: |
| 1 | – | 321.6 s (319.7–326.2), n=5 | 1,330.2 s (1,289.0–1,349.8), n=3 | 1,242.7 s | $0.027 |
| 2 | – | 190.5 s (187.7–195.3), n=3 | 760.4 s (703.9–1,202.8), n=3 | 651.3 s | $0.027 |
| 4 | 90.9 s (88.9–92.5), n=3 | 121.1 s (119.4–122.2), n=3 | 398.9 s (384.9–443.0), n=3 | 339.7 s | $0.028 |
| 6 | – | 99.4 s (95.3–101.9), n=3 | – | – | – |
| 8 | 51.2 s (49.9–51.8), n=3 | 95.3 s (83.2–100.0), n=3 | 285.3 s (234.6–290.7), n=3 | 183.1 s | $0.028 |
| 10 | 37.2 s (37.2–37.3), n=3 | **83.8 s** (72.7–85.4), n=3 | – | – | – |
| 14 | **33.5 s** (33.1–34.3), n=3 | – | – | – | – |
| 32 | – | – | **146.7 s** (122.0–153.7), n=3 | 53.9 s | $0.042 |

## XL job: 300 million numbers

| Workers | Mini | Air | Cloud | Cloud, computing only | Cloud cost per run |
| ---: | --- | --- | --- | ---: | ---: |
| 4 | – | 761.4 s, n=1 | – | – | – |
| 10 | 220.2 s (219.3–222.6), n=3 | **487.4 s** (483.6–491.2), n=2 | – | – | – |
| 14 | **189.7 s** (189.3–190.1), n=2 | – | – | – | – |
| 32 | – | – | **381.5 s** (367.1–395.8), n=2 | 268.9 s | $0.156 |

On the Air, 32 parts with 10 at a time were slower than 10 plain workers: 87.7 s on long and 518.6 s on XL, n=3 each.

## Smaller jobs

| Job | Workers | Mini | Air | Cloud |
| --- | ---: | --- | --- | --- |
| Short, 1.25 million | 1 | – | 5.1 s, n=5 | 73.3 s, n=3 |
| Short, 1.25 million | 4 | 1.4 s, n=3 (a test of the command) | – | – |
| Medium, 13 million | 1 | – | 62.5 s, n=5 | 322.0 s, n=3 |

## Fractal, Mini only

2560 × 1440 picture, a different script that is not in this repository. One worker: 72.3 s. Five workers: 16.6 s. One run each, with identical pictures.

## How to read it

- **The fastest was always a local computer** when the Mini is counted. The cloud beat the Air on the XL job only.
- **Cloud time** is the whole command, with start-up, collection and cleanup. "Computing only" is the provider's first task start to last task end, also a median; on long with 1, 2 and 4 workers it covers 4 or 5 runs, because some start-to-finish times were lost while the laptop slept.
- **The 1,202.8 s cloud run** includes an unexplained pause of about 8 minutes on the laptop.
- **Costs** are compute at list price. They agree with the bill so far, which credits covered in full. "Covered by credits" does not mean free.
- **Don't generalize:** one script, small samples, different chips, power and days. No break-even point was measured, and no single cause explains the difference between the Mini and the Air.

## Data

One line per run, also failed and cancelled ones. They cover the 58 cloud jobs of the study; 6 later checks of fixes are not benchmarks.

| File | Content |
| --- | --- |
| [`cloud-1-to-4-workers.csv`](../benchmarks/cloud-1-to-4-workers.csv) | Cloud runs with 1 to 4 workers, with the first checks of the sandbox and the time limit. "E12" runs used plain `gcloud` |
| [`cloud-8-and-32-workers.csv`](../benchmarks/cloud-8-and-32-workers.csv) | Cloud runs with 8 and 32 workers |
| [`macbook-air.csv`](../benchmarks/macbook-air.csv) | Air, 6 to 10 workers and XL |
| [`mac-mini.csv`](../benchmarks/mac-mini.csv) | Mini, long and XL |

The Air's times for 1 to 4 workers and the small jobs, and the Mini's short job and fractal, are only in the tables above.

**To repeat a local run:** `python experiments/local_baseline.py --help`. The sizes are in `workloads/params/`, and the expected result of each size in `workloads/collatz.v1.json`.
