---
name: cloudflare
description: Manage Cloudflare Tunnels end to end — list, create, and delete tunnels; edit ingress routes; create DNS CNAMEs; fetch connector tokens; run connectors. Use for "deploy this site to <hostname>", tunnel outages such as Cloudflare Error 1033, or inspecting what each tunnel routes.
---

# Cloudflare Tunnels

Script: `scripts/cf.py` (Python 3 stdlib only, no install step).

## Credentials

Stored in `pass` as one email-key pair entry per account under `aiconfig/cloudflare/<email>` (line 1 = Global API key or scoped token; optional `email:` / `account-id:` metadata lines):

| entry | contents |
| --- | --- |
| `aiconfig/cloudflare/<email>` | Line 1: API key/token; optional `email:` and `account-id:` lines |

`cf.py` auto-scans every account entry under `aiconfig/cloudflare/`. Use `cf.py profiles` to list discovered accounts or `--profile <email>` to pin one; `deploy`, `route`, `dns`, and `zones` automatically scan all accounts to match the target domain.

Environment overrides, checked first: `CF_API_KEY` + `CF_API_EMAIL`, or `CF_API_TOKEN` for a scoped token, plus `CF_ACCOUNT_ID`. Never echo the key or connector tokens into transcripts or files.

## Deploy a site

```bash
# route URL -> local service through an existing tunnel
python3 scripts/cf.py deploy dkk.i2x-galaxy.com http://localhost:8686 --tunnel i2x-galaxy-main

# new tunnel, new hostname, start the connector in the foreground
python3 scripts/cf.py deploy site.i2x-galaxy.com http://localhost:5173 --tunnel site --create --run
```

`deploy` updates the tunnel's ingress (hostname -> service), upserts the proxied CNAME, warns when a `localhost` origin is not listening, and with `--run` execs `cloudflared`.

Long-lived connector (agent runs it as a supervised service, one process per tunnel):

```bash
python3 scripts/cf.py tunnels token i2x-galaxy-main   # secret; hand to cloudflared only
cloudflared tunnel run --token <token>
```

A tunnel with zero connector processes reports `status: down` and every hostname routed through it returns Cloudflare Error 1033. Origin services must listen on the machine running the connector.

## Commands

| command | purpose |
| --- | --- |
| `whoami` | authenticated user and accounts |
| `zones` | list zones |
| `tunnels list` | id, name, status, created |
| `tunnels show NAME` | tunnel details + ingress rules |
| `tunnels create NAME` | create a remotely configured tunnel |
| `tunnels token NAME` | connector token for `cloudflared tunnel run` |
| `tunnels cleanup NAME` | drop active connections |
| `tunnels delete NAME [--dns]` | delete the tunnel; `--dns` also removes its CNAMEs |
| `config get NAME` | ingress JSON |
| `config put NAME [--file F]` | replace ingress JSON (stdin or file) |
| `route NAME HOSTNAME SERVICE [--path /x] [--zone Z] [--no-dns]` | add one ingress rule + DNS |
| `deploy HOSTNAME SERVICE [--tunnel NAME] [--create] [--run]` | route + DNS, optional connector |
| `run NAME` | exec `cloudflared` for a tunnel in the foreground |
| `dns list [--zone Z] [--type T]` | zone records |
| `dns delete HOSTNAME [--zone Z] [--all]` | delete CNAMEs (or all records) for a name |

`--account` and `--json` are global: `cf.py --json tunnels list`.

## Ingress rules

`config get` returns the live config; `config put` replaces it. Keep a catch-all `{"service": "http_status:404"}` last. More specific path rules (`hostname` + `path`) must precede the hostname-wide rule. `route` inserts a path rule before the first hostname-wide rule automatically.

## Safety

- `tunnels delete` and `dns delete` are destructive. Confirm the exact tunnel name first; `--dns` additionally removes every CNAME pointing at that tunnel.
- Editing config on a live tunnel (`config put`, `route`, `deploy`) takes effect on the next connector config pull; no restart needed.
- A connector token grants full control of its tunnel; print it only into a pipe or a service definition.
