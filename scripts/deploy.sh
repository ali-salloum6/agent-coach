#!/usr/bin/env bash
# Deploy the coaches on the server from GitHub, so nothing runs that GitHub
# does not have. Run as root in the server checkout: scripts/deploy.sh
#
# 1. Refuses to go on while tracked files have uncommitted changes.
# 2. Pushes server commits GitHub lacks (deploy key, see docs/live-server.md);
#    stops if GitHub and the server have both moved on.
# 3. Fast-forwards to GitHub's main, runs the tests, restarts the enabled bots.
set -euo pipefail
cd "$(dirname "$0")/.."
SERVICES="${SERVICES:-agent-coach agent-lifecoach}"

if ! git diff --quiet || ! git diff --cached --quiet; then
    echo "Uncommitted changes to tracked files; commit them first (the commit is pushed to GitHub):" >&2
    git status --short --untracked-files=no >&2
    exit 1
fi
untracked=$(git ls-files --others --exclude-standard -- '*.py' '*.md' '*.json' '*.sh' ':!backups' ':!data-backup')
if [ -n "$untracked" ]; then
    echo "Untracked files that would not be deployed or kept on GitHub; commit or remove them first:" >&2
    echo "$untracked" >&2
    exit 1
fi

git fetch -q origin main
if [ -n "$(git rev-list origin/main..HEAD)" ]; then
    echo "Pushing server commits to GitHub first:"
    git log --oneline origin/main..HEAD
    git push -q origin HEAD:main
    git fetch -q origin main
fi
git merge -q --ff-only origin/main
echo "Deploying $(git log -1 --oneline)"

.venv/bin/python -B -m unittest discover -q tests
systemctl restart $SERVICES
sleep 3
systemctl is-active $SERVICES
