# Pagerless on a public benchmark: ITBench-AA

Pagerless's own 101 incidents were recorded on a lab we built, so a fair question is
"would it work on incidents you didn't make?". [ITBench-AA](https://artificialanalysis.ai/articles/itbench-aa-launch)
(IBM Research and Artificial Analysis, May 2026) answers it: 59 Kubernetes incidents on the
OpenTelemetry demo shop, 40 of them public on
[Hugging Face](https://huggingface.co/datasets/ArtificialAnalysis/ITBench-AA) (CC BY 4.0).
Each task is an offline snapshot (alerts, Kubernetes events and objects, metrics, logs, traces;
about 1.2 GB) and the agent must name the minimal set of Kubernetes entities that caused it.

The published score for Gemma 4 31B, the model Pagerless runs on for free, is **37%**
(reference harness, all 59 tasks, 3 repeats, about 58 commands a task).

## How we run it

`lab/pagerless/itbench.py`. Both agents get one tool, `run_shell`, inside a Docker container with
no network, a read-only file system, and the snapshot mounted at `/home/user` with
`ground_truth.yaml` hidden behind an empty file.

| Agent | What it is |
|---|---|
| `plain` | The reference harness's shape: task, shell (up to 100 commands), answer. |
| `pagerless` | What Pagerless learnt on its own incidents: a starting digest (files, firing alerts, column headers), a symptom-versus-cause guide, tool output capped at 4,000 characters and old results trimmed so a free key's ~15K tokens a minute last, at most 30 commands, and a self-check that every quote is in the result it cites and every named entity exists in the snapshot. |

## Scoring

The published rule: a run that misses any root-cause entity scores 0, otherwise it scores its
precision (root causes named over everything named). The headline averages each task's repeats,
then the tasks. An entity matches a ground-truth group when the kind is the same and the name
matches one of the group's filter patterns; groups listed together under `aliases` count as one.
`lenient` ignores the kind, to show how many misses were only that.

## Caveats

- 40 public tasks, not 59: the 19 held-out tasks aren't available. So our number is close to the
  leaderboard's, not the same measurement.
- Artificial Analysis's exact prompt and entity matcher are not public; ours are described above.
- Free-tier Gemma, temperature 0. One repeat unless stated.

## Run it

```bash
make itbench-pilot                 # 5 tasks (about 6 GB download, about an hour)
make itbench-download              # all 40 tasks, 31 GB, into ITBENCH_DIR (default ~/itbench-aa)
make itbench                       # the pagerless agent; REPEATS=3 to match the leaderboard
make itbench-plain                 # the plain baseline (slow on a free key: about 1M tokens a task)
```

Set `ITBENCH_DIR=/mnt/d/itbench-aa` to keep the data on another drive. Results go to
`results/itbench__<agent>__<model>.json`, saved after every task; rerun the same command to carry on.
