---
name: cliproxyapi-manage
description: Manage CLIProxyAPI instances, inspect failure logs from Postgres/Docker, synchronize OpenCode/OpenAI-compatible models, and restart proxy server stacks. Use when inspecting proxy health, updating models, investigating request errors, or restarting stacks.
---

# CLIProxyAPI Management Skill

This skill provides utilities to manage, monitor, diagnose, and configure the CLIProxyAPI proxy server and associated provider accounts.

## Utilities Overview

The scripts are located in `scripts/` under this skill directory:

1. **`view-failure-logs.sh`** — Query Postgres `usage_records` and Docker logs to diagnose recent request failures, token usage, latency, and status codes.
2. **`update-server.py`** — Fetch latest OpenCode models, synchronize `config.yaml`, display recent errors, and restart both CLIProxyAPI and Dashboard compose stacks.
3. **`changemodels.py`** — Interactively add, sync, or remove custom OpenAI-compatible model providers in `config.yaml`.

---

## 1. Diagnosing Recent Failures

Inspect failed request logs from Postgres database and Docker container logs.

```bash
# View failures in the last 60 minutes (default 50 records):
scripts/view-failure-logs.sh

# Custom timeframe and record limit (e.g. last 120 minutes, max 10 records):
scripts/view-failure-logs.sh 120 10
```

### Environment Variables:
- `PROXY_CONTAINER`: Docker container name for proxy (default: `cli-proxy-api`).
- `POSTGRES_CONTAINER`: Docker container name for Postgres (default: `cliproxyapi-postgres`).
- `DISPLAY_TIMEZONE`: Display timezone (default: `Asia/Shanghai`).

---

## 2. Updating Models & Server Stacks

Synchronize model definitions from OpenCode and restart Docker Compose stacks.

```bash
# Synchronize models and restart CLIProxyAPI stack (default leaves Dashboard untouched):
python3 scripts/update-server.py

# Also sync and update the Dashboard stack:
python3 scripts/update-server.py --dash

# Update config only without restarting Docker containers:
python3 scripts/update-server.py --no-restart

# Custom project or management dashboard directory:
python3 scripts/update-server.py --project-dir ~/Projects/CLIProxyAPI --dashboard-dir ~/Projects/Dashboard_CPA
```

---

## 3. Custom Model Provider Configuration

Add, sync, or remove custom OpenAI-compatible endpoints.

```bash
python3 scripts/changemodels.py
# or with explicit config:
python3 scripts/changemodels.py --config /path/to/config.yaml
```
