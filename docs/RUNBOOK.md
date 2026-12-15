# Runbook: running Pagerless on your machine

This covers the everyday path (evaluate a model, publish the results, deploy the console) and what to do when a step fails. Commands run from the repository root.

## The everyday path

```bash
git pull                          # get the latest code and incidents
export GEMINI_API_KEY=...         # https://aistudio.google.com/apikey
make check-model                  # prints OK in a few seconds, or the exact problem
make eval                         # the AI agent on all 101 incidents
make baselines                    # runbook script, single prompt, agent without the service map
make improvements                 # agent v2 and the hybrid, for the before/after comparison
make injection                    # poisoned-telemetry attacks (28): triage, agent v2, single prompt; about 4 hours
make repeats                      # agent v2 twice more on the 30 new incidents, for pass^3; about 6.5 hours
make finish                       # report, README table, console data and build
git add results console/public/data README.md
git commit -m "Eval results"
git push                          # Vercel redeploys the console on its own
```

`make eval` and `make baselines` save after every incident. If one stops for any reason (quota, Ctrl-C, closed laptop), run the same command again and it carries on from where it stopped. To start a run over, add `--fresh`: `lab/.venv/bin/pagerless eval --fresh`.

## How long it takes on a free key

- The default model is `gemini:gemma-4-31b-it` (Gemma 4 31B on your AI Studio key). It has its own quota, separate from the Gemini models, so a Gemini model that says "limit: 20" doesn't affect it. Your exact limits are at https://aistudio.google.com/rate-limit.
- The agent uses 5 to 13 requests per incident, and Gemma allows about 15,000 tokens a minute, so the eval sends at most 6 requests a minute and also paces itself to about 14,000 input tokens a minute (late requests in an investigation are 5,000 to 10,000 tokens each, so they go out further apart; `[model] pacing ...` lines say so). Gemma also takes 20 to 90 seconds per answer and its free servers are often busy (`503 provider overloaded` lines; the eval waits and retries), so the eval runs 4 investigations at once. `make eval` takes 6 to 8 hours for all 101 incidents. Leave it running; it saves after every incident. If Google stays unavailable through every retry, the investigation pauses (1 minute, then 3) and carries on from where it was instead of starting over.
- An incident marked `SKIP` hit a provider failure that outlasted the retries. It isn't scored, and the next `make eval` retries just those. When a run finishes, run `make eval` once more if any were skipped.
- If a daily limit runs out, the eval says so and stops cleanly. Run it again the next day (Google resets at midnight Pacific time, which is 1:30 PM in India).
- `make baselines` runs three more investigators, about as long again. Run it the same day or the next.
- Other free and paid options, with their limits, are under [Other models](#other-models). To use one: `make eval MODEL=groq:openai/gpt-oss-120b` with `GROQ_API_KEY` set, and so on.

## Other models

Free tiers, checked on 10 December 2026 (they change often; your own limits are on each provider's dashboard):

| Model setting | Key variable | Free limits | Full run (101 incidents, about 5M input tokens) |
| --- | --- | --- | --- |
| `gemini:gemma-4-31b-it` (default) | `GEMINI_API_KEY` | about 30 requests and 15K tokens a minute; daily cap at [aistudio.google.com/rate-limit](https://aistudio.google.com/rate-limit) | 6 to 8 hours |
| `gemini:gemini-2.5-flash-lite` | `GEMINI_API_KEY` | 20 requests a day on new free keys | not feasible free; under $1 with billing on |
| `groq:openai/gpt-oss-120b` | `GROQ_API_KEY` | 30 requests and 8K tokens a minute, 200K tokens a day | weeks |
| `openrouter:<model>:free` | `OPENROUTER_API_KEY` | 20 a minute, 50 a day (1,000 a day after a one-time $10 credit purchase) | 1 to 2 days with the $10 credit |
| `cerebras:gpt-oss-120b` | `CEREBRAS_API_KEY` | $5 trial credit (card needed), 5 requests a minute, 1M tokens a day | 5 days, about $3 |
| `nvidia:<vendor>/<model>` | `NVIDIA_API_KEY` | about 40 requests a minute at build.nvidia.com; often busy | hours, when it answers |
| `ollama:qwen3:8b` | none | your own machine | depends on your GPU |

## Live mode on your machine

Needs Docker (see below). `make up` starts the lab, `make live` starts the live server (keep `GEMINI_API_KEY` exported in that window for the agent; the triage script needs no key), and `make console` serves the site at http://localhost:3001. Open **Live**, press *Connect to my lab*, then *Break something*. A run takes about 2 minutes before the investigation starts (40 s of healthy traffic, the alert, 30 s more telemetry), then as long as the model takes. After *Approve*, allow a minute or two: the alerts use 1-minute windows.

If a run is interrupted, the next one resets the lab first. To reset by hand: `make down && make up`.

## Windows (WSL 2)

1. In PowerShell as administrator: `wsl --install -d Ubuntu`, then restart.
2. Install Docker Desktop, and turn on Settings > Resources > WSL integration > Ubuntu. You only need Docker to run the live lab or record new incidents, not for evals.
3. In Ubuntu:
   ```bash
   sudo apt update && sudo apt install -y make git build-essential
   curl -LsSf https://astral.sh/uv/install.sh | sh && exec $SHELL
   curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash - && sudo apt install -y nodejs
   ```
4. Work in the Linux filesystem: `cd ~ && git clone https://github.com/RahulGarg-1929/pagerless && cd pagerless`. A clone under `/mnt/c` or `/mnt/d` works, but `npm ci`, the venv and the console build are several times slower there.
5. `make setup`.

To move an existing clone from `/mnt/d/pagerless` into Linux, commit and push first, then clone again in `~`. Copy any results files you haven't pushed: `cp /mnt/d/pagerless/results/*.json ~/pagerless/results/`.

## When something fails

| What you see | What it means | What to do |
| --- | --- | --- |
| `make: uv: command not found` or `lab/.venv/bin/pagerless: No such file` | uv or the venv isn't installed | `curl -LsSf https://astral.sh/uv/install.sh \| sh`, open a new shell, `make setup` |
| `check-model` says `429 ... limit: 20` | That model's free daily quota is tiny (Gemini Flash models on new keys) | Use the default Gemma model: `make check-model` with no `MODEL=` |
| `check-model` says `Tool calling FAILED` or "answered in text instead of calling a tool" | That model or host doesn't support tool calls | Pick another model; the default Gemma 4 31B does |
| `check-model` says `400 ... API key not valid` | The key is wrong or has spaces/quotes in it | Copy it again from AI Studio; `export GEMINI_API_KEY='...'` |
| `check-model` says `403` or `PERMISSION_DENIED` | The Generative Language API isn't enabled for that key's project | Create the key from AI Studio (it sets this up), not from the Cloud console |
| `check-model` says `404 ... model not found` | The model name has changed or retired | Pick a current one from https://ai.google.dev/gemini-api/docs/models and pass `MODEL=gemini:<name>` |
| `[model] 429 rate limited, waiting 20s` lines | The per-minute limit; the eval waits as Google asks | Nothing. If it happens constantly, lower the rate: `--rpm 8` |
| `Stopped early: the model's daily quota is used up` | The daily free quota is gone | Run the same command tomorrow; it resumes |
| `request timed out` or `could not reach model provider` | Network trouble | Try `make check-model` again. On a VPN or office network, try another network. If IPv6 works better for you, set `PAGERLESS_IPV6=1` |
| An incident shows `no answer: invalid final answer` | The model didn't return usable JSON after three tries | That's a real failure of the model and counts as wrong. Bigger models do this less |
| `SKIP ... not graded` | The investigation never ran (network or quota) | Left out of the score; the next run of the same command retries it |
| `make finish` fails at the console build | Console dependencies are missing or Node is too old | `node --version` should be 20 or newer; `cd console && npm ci` |
| `git push` is rejected | GitHub has commits you don't have | `git pull --rebase` and push again |
| `git pull` says local changes to `results/`, `README.md` or `console/public/data` would be overwritten | A local report or baseline run rewrote generated files | Keep your own run files and drop the generated ones: `git stash push results/triage.json results/README.md README.md console/public/data`, then `git pull`, then `make finish` rebuilds them. Your `results/agent__*.json` files are untracked and are never touched |
| `make test` fails | Something in your setup differs from CI | Run the failing part alone (`cd lab && .venv/bin/pytest -q -x`) and read the first failure. `make e2e` needs the lab running (`make up`) |
| `make up` fails or containers keep restarting | Docker isn't running, or is short of memory | Start Docker Desktop; give it at least 6 GB in Settings > Resources |

## Deploy the console on Vercel (free)

1. Sign in at https://vercel.com with GitHub.
2. Add New > Project > import `pagerless`. If it isn't listed, choose "Adjust GitHub App Permissions" and give Vercel access to the repository (private repositories work on the free plan).
3. Set **Root Directory** to `console`. Vercel detects Next.js; leave the build settings as they are. No environment variables are needed.
4. Deploy. You get a URL like `pagerless-<something>.vercel.app`. Under Settings > Domains you can rename it to something like `pagerless-rahul.vercel.app`.
5. Every `git push` to `main` redeploys it. After an eval, run `make finish`, commit and push, and the site shows the new results.

Put the URL in three places: the top of `README.md`, the repository's "About" box on GitHub (the gear icon, "Website"), and your resume next to the project name.

The site is fully static: the browser downloads recorded data and nothing calls a model or touches a server, so it costs nothing to keep online and can't be abused to spend your API quota.

## Make the repository public (when you're ready to share it)

Settings > General > Danger Zone > Change visibility. Before you do, check that no key ever got committed: `git log -p | grep -n "AIza\|AQ\.\|sk-" | head` should print nothing.
