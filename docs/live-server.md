# Live server access

**Deployments go through GitHub.** Commit and push (from anywhere, the server included), then on the server run **`cd ~/repo/agent-coach && scripts/deploy.sh`**. It refuses while tracked files have uncommitted changes, pushes any server commit GitHub lacks, fast-forwards to GitHub's `main`, runs the tests and restarts `agent-coach` and `agent-lifecoach`. Restart only the enabled bots: restarting `agent-german` or `agent-supernova` would start them. Do not edit application code on the server outside git (env files under `EnvironmentFile` are the exception).

The server pushes with its own deploy key (`/root/.ssh/agent_coach_deploy`, SSH host alias `github-agent-coach` in `/root/.ssh/config`), which needs write access in the repo's deploy keys. Fetches use the public HTTPS address. A `post-commit` hook in the server checkout (`.git/hooks/post-commit`, not in the repo) pushes every commit made there at once, so a change made on the server is on GitHub before it is deployed.

To inspect or debug the production deployment:

1. **SSH**: `ssh YOUR_SERVER`
2. **Repo** on the server: `~/repo/agent-coach` (same project as this repository)
3. **systemd** — four services, all running `bot.py` from that repo with different env files:
  - **Gym coach**: `agent-coach.service` (`.env.gym`), enabled
  - **Life coach**: `agent-lifecoach.service` (`.env.lifecoach`), enabled
  - **German exam coach**: `agent-german.service` (`.env.german`), installed but disabled
  - **Gym coach (supernova)**: `agent-supernova.service` (`.env.supernova`), installed but disabled

Useful commands (on the server):

```bash
systemctl status agent-coach.service agent-lifecoach.service
journalctl -u agent-coach.service -f
journalctl -u agent-lifecoach.service -f
```

List related units: `systemctl list-unit-files 'agent-*'`.

The server reaches Telegram and OpenRouter directly, so no proxy is set. [outbound-proxy.md](outbound-proxy.md) describes the old WireGuard + tinyproxy setup in case one is needed again.
