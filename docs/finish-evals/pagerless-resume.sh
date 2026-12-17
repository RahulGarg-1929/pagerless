#!/usr/bin/env bash
# Start (or continue) the Pagerless eval queue, then show progress. Finished incidents are skipped.
if tmux has-session -t =pagerless5 2>/dev/null || pgrep -f 'pagerless (eval|itbench) ' >/dev/null; then
  echo "already running. Watch it with: python3 -u ~/pagerless-progress.py"; exit 1
fi
[ -s ~/.gemini_key ] || { echo "No Gemini key in ~/.gemini_key (see docs/FINISH_EVALS.md)"; exit 1; }
docker info >/dev/null 2>&1 || { echo "Docker is not running. Start Docker Desktop, wait a minute, and run this again."; exit 1; }
mv -n ~/itb-aside/itbench*.json /mnt/d/pagerless/results/ 2>/dev/null
echo "[$(date '+%F %T')] RESUMED" >> ~/pagerless-overnight.log
tmux new-session -d -s pagerless5 "bash $HOME/pagerless-phase5.sh"
echo "Started. Keep this window open."; sleep 3
exec python3 -u ~/pagerless-progress.py
