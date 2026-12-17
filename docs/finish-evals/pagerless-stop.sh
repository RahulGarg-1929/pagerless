#!/usr/bin/env bash
# Stop the eval queue. Finished incidents are already saved; unfinished ones run again next time.
tmux kill-session -t =pagerless5 2>/dev/null; tmux kill-session -t =itbdownload 2>/dev/null; sleep 2
pkill -f 'pagerless (eval|itbench) '; sleep 2
docker ps -q --filter name=pagerless-itb- 2>/dev/null | xargs -r docker rm -f >/dev/null
echo "[$(date '+%F %T')] STOPPED" >> ~/pagerless-overnight.log; echo "STOPPED" > ~/pagerless-overnight.state
if pgrep -f 'pagerless (eval|itbench) ' >/dev/null; then echo "Something is still running; run this again."; else echo "Stopped. Safe to restart."; fi
