# Finishing the Pagerless evals by hand

Everything below works without Claude. It runs on the laptop, on the free Gemini key.

## Where things stopped (17 December 2026, 9:20 PM)

| Run | Done | Left |
|---|---|---|
| Held-out two-fault: agent-v3, agent-v2, hybrid-v3 | 20/20 each | nothing |
| Held-out two-fault: single-prompt | 17/20 | nothing (the other 3 kept failing on Gemini) |
| Injection: agent-v2 | 28/28 | nothing |
| Injection: single-prompt | 27/28 | 1 incident |
| ITBench | 0/40 | all 40 (data is already in `D:\itbench-aa`) |
| Repeat pass 2, agent-v2 | 0/30 | all 30 |
| Repeat pass 3, agent-v2 | 0/30 | all 30 |

Rough time left: 20 to 45 hours. Every finished incident is saved straight away, so you can stop and
restart as often as you like.

## Each time you want the evals to run

1. Plug the laptop in and keep the lid open.
2. Start **Docker Desktop** from the Start menu and wait until it says it is running. ITBench needs it.
3. Open **Ubuntu** from the Start menu and run:

   ```bash
   bash ~/pagerless-resume.sh
   ```

   It starts the queue, skips everything finished, and shows the progress screen.
4. Leave that Ubuntu window open. Closing it can shut Ubuntu down and stop the evals.

The first time, also run this in **PowerShell** so Windows doesn't sleep while plugged in:

```powershell
powercfg /change standby-timeout-ac 0
```

The order is: injection, ITBench, repeat pass 2, repeat pass 3, with the results tables rebuilt in between.
You are done when the "Now:" line says `PHASE5 ALL FINISHED`.

**Seeing 503, 429 or "pacing" in the log is normal.** Gemini's free tier is busy and the runner waits and
retries. If one incident keeps failing, the runner gives up on it and moves on.

## Stop before a restart

In a second Ubuntu window:

```bash
bash ~/pagerless-stop.sh
```

## Save the results

In Ubuntu, once a day and when everything is finished:

```bash
bash ~/pagerless-save.sh
```

This copies the results to `D:\pagerless-results-backup\<date>` and pushes them to the GitHub branch
`claude/project-thread-qm2zrc`. It does not change `main`. If the push fails, the copy on `D:` is still there.

## Coming back to Claude

Say: *"Read docs/FINISH_EVALS.md on the branch claude/project-thread-qm2zrc in RahulGarg-1929/pagerless,
check the results there, and continue the project."*

## If something goes wrong

| What you see | What to do |
|---|---|
| `already running` | The queue is running. Watch it with `python3 -u ~/pagerless-progress.py` |
| `Docker is not running` | Start Docker Desktop, wait a minute, run the resume command again |
| `No Gemini key` | Get a free key at https://aistudio.google.com/apikey, then run `read -rs K; echo "$K" > ~/.gemini_key; chmod 600 ~/.gemini_key`, paste the key and press Enter (it stays hidden) |
| ITBench finished with fewer than 40 | Run the resume command again; it retries only the missing tasks |
| The progress screen hasn't changed for hours | Run the stop command, then the resume command |

The full log is `~/pagerless-overnight.log`.

## The same runs, one command at a time

Use this only if the scripts are missing. Copies of them are in `docs/finish-evals/`. Run the commands in
Ubuntu, one after the other, never two at once, because they share one key. If a command ends early, run it again;
it carries on where it stopped.

```bash
cd /mnt/d/pagerless
git checkout claude/project-thread-qm2zrc
export PATH="$HOME/.local/bin:$PATH"
export GEMINI_API_KEY="$(cat ~/.gemini_key)"
export PAGERLESS_TPM=16000
M=gemini:gemma-4-31b-it

# 1. Injection, the last incident
lab/.venv/bin/pagerless eval --agent single-prompt --model $M --workers 8 --suite injection

# 2. ITBench, 40 tasks (start Docker Desktop first)
PAGERLESS_ITBENCH_DIR=/mnt/d/itbench-aa lab/.venv/bin/pagerless itbench --agent pagerless --workers 3

# 3. Repeat passes
lab/.venv/bin/pagerless eval --agent agent-v2 --model $M --workers 8 --suite repeat --rep 2
lab/.venv/bin/pagerless eval --agent agent-v2 --model $M --workers 8 --suite repeat --rep 3

# 4. Rebuild the tables and the console data
make finish

# 5. Save
git add results console/public/data README.md
git commit -m "Eval results"
git push origin claude/project-thread-qm2zrc
```

## Where the results are

| Run | File in `D:\pagerless\results` |
|---|---|
| Injection | `injection\agent-v2__gemini_gemma-4-31b-it.json`, `injection\single-prompt__gemini_gemma-4-31b-it.json` |
| ITBench | `itbench__pagerless__gemini_gemma-4-31b-it.json` |
| Repeats | `repeats\agent-v2__gemini_gemma-4-31b-it__rep2.json` and `__rep3.json` |
| Held-out two-fault | `heldout\` |

Note for Claude: the three ITBench scores from 15 December were made while Docker was down and are not valid. They
are not in `results`. Agent-v2 followed none of the 28 planted instructions but also flagged none of them.
