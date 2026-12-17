#!/usr/bin/env bash
# Copy the results to D:\pagerless-results-backup and push them to the GitHub branch.
B=claude/project-thread-qm2zrc
cd /mnt/d/pagerless || exit 1
D=/mnt/d/pagerless-results-backup/$(date +%F-%H%M)
mkdir -p "$D" && cp -a results/. "$D"/ && cp ~/pagerless-overnight.log "$D"/ && echo "Copied to $D"
[ "$(git branch --show-current)" = "$B" ] || { echo "The repo is not on branch $B, so nothing was pushed. The copy on D: is safe."; exit 1; }
git add results README.md console/public/data docs
if git diff --cached --quiet; then echo "Nothing new to commit"
elif ! git commit -q -m "Eval results, $(date '+%F %H:%M')"; then echo "COMMIT FAILED, nothing was pushed. The copy on D: is safe."; exit 1; fi
if git push -q origin "$B"; then echo "Pushed to $B"; else echo "PUSH FAILED. The copy on D: is safe; try again later."; exit 1; fi
