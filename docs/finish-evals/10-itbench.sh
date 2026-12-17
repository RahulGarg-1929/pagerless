#!/usr/bin/env bash
# ITBench-AA: 5-task pilot, then all public tasks, scoring whatever is fully downloaded. Resumable.
cd /mnt/d/pagerless || exit 1
LOG=~/pagerless-overnight.log
STATE=~/pagerless-overnight.state
say() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG" >/dev/null; echo "$*" > "$STATE"; }
export PAGERLESS_ITBENCH_DIR=/mnt/d/itbench-aa
export GEMINI_API_KEY="$(tr -d ' \r\n' < ~/.gemini_key)"
export PATH="$HOME/.local/bin:$PATH"
PL=lab/.venv/bin/pagerless
PY=lab/.venv/bin/python
NAME=itbench__pagerless__gemini_gemma-4-31b-it
MARK=$PAGERLESS_ITBENCH_DIR/.done
mkdir -p "$MARK" /mnt/d/bifrost/pagerless-itbench

if [ "$($PY -c "
import json
try: print(sum(1 for r in json.load(open('results/$NAME.json'))['rows'] if not r.get('infra_error')))
except Exception: print(0)")" -ge 40 ]; then say "ITBENCH already complete"; exit 0; fi
say "ITBENCH setup"
if ! git merge-base --is-ancestor 1875645 HEAD; then
  git fetch -q origin main && git merge --ff-only 1875645 >>"$LOG" 2>&1 || { say "ITBENCH pull failed"; exit 1; }
fi
make itbench-setup >>"$LOG" 2>&1 || { say "ITBENCH setup failed"; exit 1; }

# One scenario at a time, with a marker when complete, so a half-downloaded task is never scored.
cat > ~/itbench-download.sh <<'EOF'
#!/usr/bin/env bash
cd /mnt/d/pagerless || exit 1
export PAGERLESS_ITBENCH_DIR=/mnt/d/itbench-aa
M=$PAGERLESS_ITBENCH_DIR/.done
list() { lab/.venv/bin/python -c "
from huggingface_hub import HfApi
fs = HfApi().list_repo_files('ArtificialAnalysis/ITBench-AA', repo_type='dataset')
s = {f.split('/')[1] for f in fs if f.startswith('sre/Scenario-')}
print('\n'.join(sorted(s, key=lambda x: int(x.split('-')[1]))))"; }
until list > "$M/all.tmp" && [ -s "$M/all.tmp" ]; do sleep 30; done
mv "$M/all.tmp" "$M/all.txt"
echo "$(wc -l < "$M/all.txt") scenarios to download"
for round in 1 2 3 4 5; do
  for s in $(cat "$M/all.txt"); do
    [ -e "$M/$s" ] && continue
    if lab/.venv/bin/pagerless itbench-download --scenarios "$s" && [ -f "$PAGERLESS_ITBENCH_DIR/sre/$s/ground_truth.yaml" ]; then
      touch "$M/$s"; echo "[$(date '+%F %T')] downloaded $s"
    else echo "[$(date '+%F %T')] FAILED $s"; sleep 20; fi
  done
done
touch "$M/finished"
EOF
rm -f "$MARK/finished"
tmux has-session -t =itbdownload 2>/dev/null || tmux new-session -d -s itbdownload "bash $HOME/itbench-download.sh > $HOME/itbench-download.log 2>&1"

ready() { [ -f "$MARK/all.txt" ] && while read -r s; do [ -e "$MARK/$s" ] && echo "$s"; done < "$MARK/all.txt"; }
scored() { $PY -c "
import json
try: print(sum(1 for r in json.load(open('results/$NAME.json'))['rows'] if not r.get('infra_error')))
except Exception: print(0)"; }

say "ITBENCH waiting for the first 5 tasks to download"
for _ in $(seq 1 360); do [ "$(ready | wc -l)" -ge 5 ] && break; sleep 20; done
[ "$(ready | wc -l)" -ge 1 ] || { say "ITBENCH no tasks downloaded"; exit 1; }


# Other waiting jobs (two-fault runs) go between batches of 8 tasks.
others() {
  local j
  for j in ~/pagerless-jobs/0*.sh; do
    [ -e "$j" ] || continue
    say "JOB $(basename "$j")"
    if bash "$j" >>"$LOG" 2>&1; then say "JOB OK $(basename "$j")"; else say "JOB FAILED $(basename "$j")"; fi
    mv "$j" ~/pagerless-jobs/done/
  done
}
unscored() { $PY -c "
import json
try: ok={r['scenario'] for r in json.load(open('results/$NAME.json'))['rows'] if not r.get('infra_error')}
except Exception: ok=set()
import sys
print('\n'.join(x for x in sys.stdin.read().split() if x not in ok))"; }

declare -A tries
quota=0
total=$(wc -l < "$MARK/all.txt")
while [ $quota -lt 30 ]; do
  others
  for _ in $(seq 1 30); do docker info >/dev/null 2>&1 && break; say "ITBENCH waiting: Docker Desktop is not running"; sleep 60; done
  docker info >/dev/null 2>&1 || { say "ITBENCH stopped: Docker Desktop is not running"; exit 1; }
  # fewest attempts first; a task that failed 3 times is left out
  batch=$(for t in $(ready | unscored); do n=${tries[$t]:-0}; [ "$n" -lt 3 ] && echo "$n ${t#Scenario-}"; done | sort -n -k1,1 -k2,2 | head -8 | awk '{print "Scenario-"$2}')
  if [ -z "$batch" ]; then
    [ -e "$MARK/finished" ] && break
    say "ITBENCH $(scored)/$total scored; waiting for downloads"; sleep 60; continue
  fi
  say "RUN itbench ($(scored)/$total scored): $(echo $batch)"
  out=$(mktemp)
  $PL itbench --agent pagerless --workers 3 --scenarios "$(echo "$batch" | paste -sd,)" 2>&1 | tee -a "$LOG" > "$out"
  cp "results/$NAME.json" /mnt/d/bifrost/pagerless-itbench/ 2>/dev/null
  if grep -q "daily quota used up" "$out"; then quota=$((quota+1)); rm -f "$out"; say "QUOTA itbench at $(scored)/$total: waiting 45 min"; sleep 2700; continue; fi
  rm -f "$out"
  for t in $batch; do tries[$t]=$(( ${tries[$t]:-0} + 1 )); done
done
n=$(scored)
if [ "$n" -ge "$total" ]; then say "DONE itbench $n/$total"; else say "GAVE UP itbench at $n/$total"; fi
