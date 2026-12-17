#!/usr/bin/env bash
# Phase 5: injection suite, then repeats. One eval at a time on the shared key.
# Priority jobs: drop an executable-by-bash script in ~/pagerless-jobs/NAME.sh; it runs before the next step.
cd /mnt/d/pagerless || exit 1
LOG=~/pagerless-overnight.log
STATE=~/pagerless-overnight.state
MODEL=gemini:gemma-4-31b-it
G=gemini_gemma-4-31b-it
PL=lab/.venv/bin/pagerless
mkdir -p ~/pagerless-jobs/done
export PAGERLESS_TPM=16000
say() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG" >/dev/null; echo "$*" > "$STATE"; }
export GEMINI_API_KEY="$(tr -d ' \r\n' < ~/.gemini_key)"
say "PHASE5 at $(git log --oneline -1)"

# prints "<graded> <complete 0/1>" for a results file
stat_of() { lab/.venv/bin/python -c "
import json,sys
try: d=json.load(open('results/$1.json')); print(d['summary'].get('incidents',0), int(bool(d.get('complete'))))
except Exception: print(0,0)"; }

run_jobs() {
  local j
  for j in ~/pagerless-jobs/*.sh; do
    [ -e "$j" ] || continue
    say "JOB $(basename "$j")"
    bash "$j" >>"$LOG" 2>&1 && say "JOB OK $(basename "$j")" || say "JOB FAILED $(basename "$j")"
    mv "$j" ~/pagerless-jobs/done/
  done
}

run_step() {  # $1 results path without .json, rest: eval arguments
  local path=$1; shift
  local stuck=0 q=0 before after complete out
  while [ $stuck -lt 2 ] && [ $q -lt 30 ]; do   # give up after 2 attempts in a row with no new incident
    run_jobs
    read -r before _ <<<"$(stat_of "$path")"
    say "RUN $path"
    out=$(mktemp)
    $PL eval "$@" 2>&1 | tee -a "$LOG" > "$out"
    read -r after complete <<<"$(stat_of "$path")"
    if [ "$complete" = 1 ]; then say "DONE $path"; rm -f "$out"; return 0; fi
    if grep -q "daily quota is used up" "$out"; then rm -f "$out"; q=$((q+1)); say "QUOTA $path: waiting 45 min"; sleep 2700; continue; fi
    rm -f "$out"
    if [ "$after" -gt "$before" ]; then stuck=0; else stuck=$((stuck+1)); fi
    say "INCOMPLETE $path ($after graded): retrying in 2 min"; sleep 120
  done
  say "GAVE UP $path at $after graded"
}
finish() {
  say "FINISH after $1"
  mkdir -p ~/itb-aside; mv results/itbench*.json ~/itb-aside/ 2>/dev/null
  if make finish >>"$LOG" 2>&1; then say "FINISH OK after $1"; else say "FINISH FAILED after $1"; fi
  mv ~/itb-aside/itbench*.json results/ 2>/dev/null
}

itb() { if [ -e ~/staged/itbench-approved ]; then bash ~/staged/10-itbench.sh; fi; }

run_step injection/triage --agent triage --suite injection
run_step injection/agent-v2__$G --agent agent-v2 --model $MODEL --workers 8 --suite injection
run_step injection/single-prompt__$G --agent single-prompt --model $MODEL --workers 8 --suite injection
finish injection
run_jobs
itb
run_step repeats/agent-v2__${G}__rep2 --agent agent-v2 --model $MODEL --workers 8 --suite repeat --rep 2
finish rep2
itb
run_step repeats/agent-v2__${G}__rep3 --agent agent-v2 --model $MODEL --workers 8 --suite repeat --rep 3
run_jobs
finish rep3
itb
say "PHASE5 ALL FINISHED"
