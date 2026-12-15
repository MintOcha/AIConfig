#!/usr/bin/env python3
"""Manage Cloudflare Tunnels, their ingress configuration, and DNS routes."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.cloudflare.com/client/v4"
PASS_ROOT = "aiconfig/cloudflare"
CATCH_ALL = {"service": "http_status:404"}
ACTIVE_PROFILE: str | None = None

ENV_NAMES = {
    "api-token": ("CF_API_TOKEN", "CLOUDFLARE_API_TOKEN"),
    "api-key": ("CF_API_KEY", "CLOUDFLARE_API_KEY"),
    "email": ("CF_API_EMAIL", "CLOUDFLARE_EMAIL", "CF_EMAIL"),
    "account-id": ("CF_ACCOUNT_ID", "CLOUDFLARE_ACCOUNT_ID"),
}


class APIError(RuntimeError):
    pass


def _pass_store_dir() -> str:
    return os.environ.get("PASSWORD_STORE_DIR") or os.path.expanduser("~/.password-store")


def _pass_show(path: str) -> str | None:
    try:
        result = subprocess.run(
            ["pass", "show", path],
            capture_output=True, text=True, check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip() or None


def discover_profiles() -> list[str]:
    """Auto-scan every email/account entry under pass aiconfig/cloudflare/."""
    base = os.path.join(_pass_store_dir(), PASS_ROOT)
    if not os.path.isdir(base):
        return []
    found: list[str] = []
    for root, dirs, files in os.walk(base):
        dirs.sort()
        for fname in sorted(files):
            if not fname.endswith(".gpg"):
                continue
            stem = fname[:-4]
            if stem in ("host-tunnel-token",):
                continue
            rel = os.path.relpath(os.path.join(root, stem), base).replace(os.sep, "/")
            found.append(rel)
    return found


def _parse_profile_entry(profile: str) -> dict[str, str]:
    """Parse a single pass entry stored as an email-key pair (line 1 = key/token, optional key: value metadata)."""
    raw = _pass_show(f"{PASS_ROOT}/{profile}")
    if not raw:
        return {}
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return {}
    data: dict[str, str] = {}
    first = lines[0]
    if ":" not in first:
        # Line 1 is the credential itself (Global API key or scoped API token)
        if first.startswith(("cfut_", "cfat_")):
            data["api-token"] = first
        else:
            data["api-key"] = first
        meta_lines = lines[1:]
    else:
        meta_lines = lines
    for line in meta_lines:
        if ":" in line:
            k, v = line.split(":", 1)
            k = k.strip().lower().replace("_", "-")
            v = v.strip()
            if k in ("key", "api-key", "global-api-key", "password", "pw"):
                data["api-key"] = v
            elif k in ("token", "api-token"):
                data["api-token"] = v
            elif k in ("email", "user", "login"):
                data["email"] = v
            elif k in ("account-id", "account"):
                data["account-id"] = v
    # Fall back to the entry filename when it is an email address
    basename = profile.rsplit("/", 1)[-1]
    if "email" not in data and "@" in basename:
        data["email"] = basename
    # If an entry has a key/secret but no email anywhere, treat it as a Bearer API token
    if "api-key" in data and "email" not in data and "api-token" not in data:
        data["api-token"] = data.pop("api-key")
    return data


def secret(name: str, profile: str | None = None) -> str | None:
    prof = profile if profile is not None else ACTIVE_PROFILE
    if prof is None:
        for env in ENV_NAMES[name]:
            value = os.environ.get(env)
            if value:
                return value
        profiles = discover_profiles()
        if not profiles:
            return None
        prof = profiles[0]
    return _parse_profile_entry(prof).get(name)


def request(method: str, path: str, params=None, body=None, profile: str | None = None):
    url = API + path
    query = {k: v for k, v in (params or {}).items() if v is not None}
    if query:
        url += "?" + urllib.parse.urlencode(query)

    token = secret("api-token", profile=profile)
    key = secret("api-key", profile=profile)
    email = secret("email", profile=profile)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    elif key and email:
        headers["X-Auth-Email"] = email
        headers["X-Auth-Key"] = key
    elif key:
        raise APIError(
            "a global API key needs its account email: store it as "
            f"pass {PASS_ROOT}/<email> with key on line 1"
        )
    else:
        raise APIError(
            "no credentials: set CF_API_TOKEN, or CF_API_KEY + CF_API_EMAIL, "
            f"or store email-key pairs under pass {PASS_ROOT}/<email>"
        )

    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read()
    except urllib.error.URLError as exc:
        raise APIError(f"cannot reach Cloudflare API: {exc.reason}") from exc

    try:
        payload = json.loads(raw or b"{}")
    except json.JSONDecodeError as exc:
        raise APIError(f"unexpected API response: {raw[:200]!r}") from exc

    if not payload.get("success"):
        errors = payload.get("errors") or [
            {"code": "http", "message": raw.decode(errors="replace")[:300]}
        ]
        detail = "; ".join(f"{e.get('code')}: {e.get('message')}" for e in errors)
        raise APIError(detail)
    return payload


def accounts() -> list[dict]:
    return request("GET", "/accounts", {"per_page": 50})["result"]


def resolve_account(ref: str | None) -> dict:
    ref = ref or secret("account-id")
    known = accounts()
    if ref:
        for account in known:
            if ref in (account["id"], account["name"]):
                return account
        lowered = ref.lower()
        matches = [a for a in known if lowered in a["name"].lower()]
        if len(matches) == 1:
            return matches[0]
        raise APIError(f"account {ref!r} not found or ambiguous")
    if len(known) == 1:
        return known[0]
    raise APIError("multiple accounts; pass --account <name|id>")


def zones(profile: str | None = None) -> list[dict]:
    return request("GET", "/zones", {"per_page": 50}, profile=profile)["result"]


def _has_env_creds() -> bool:
    return any(
        os.environ.get(env)
        for key in ("api-token", "api-key")
        for env in ENV_NAMES[key]
    )


def select_profile_for_zone(ref: str | None = None, hostname: str | None = None) -> None:
    """When no --profile is pinned, auto-scan all pass profiles to find the one owning the target zone."""
    global ACTIVE_PROFILE
    if ACTIVE_PROFILE is not None or _has_env_creds():
        return
    profiles = discover_profiles()
    if len(profiles) <= 1:
        if profiles:
            ACTIVE_PROFILE = profiles[0]
        return
    for prof in profiles:
        try:
            known = zones(profile=prof)
        except APIError:
            continue
        if ref and any(ref in (z["id"], z["name"]) for z in known):
            ACTIVE_PROFILE = prof
            return
        if hostname and any(
            hostname == z["name"] or hostname.endswith("." + z["name"])
            for z in known
        ):
            ACTIVE_PROFILE = prof
            return


def resolve_zone(ref: str | None, hostname: str | None = None) -> dict:
    select_profile_for_zone(ref=ref, hostname=hostname)
    known = zones()
    if ref:
        for zone in known:
            if ref in (zone["id"], zone["name"]):
                return zone
        raise APIError(f"zone {ref!r} not found")
    if not hostname:
        raise APIError("pass --zone or a hostname inside a zone")
    matches = [
        z for z in known
        if hostname == z["name"] or hostname.endswith("." + z["name"])
    ]
    if not matches:
        raise APIError(f"no zone contains {hostname}")
    return max(matches, key=lambda z: len(z["name"]))


def tunnels(account: dict, include_deleted: bool = False) -> list[dict]:
    return request(
        "GET",
        f"/accounts/{account['id']}/cfd_tunnel",
        {"is_deleted": None if include_deleted else "false", "per_page": 100},
    )["result"]


def resolve_tunnel(account: dict, ref: str) -> dict:
    for tunnel in tunnels(account):
        if ref in (tunnel["id"], tunnel["name"]):
            return tunnel
    raise APIError(f"tunnel {ref!r} not found in account {account['name']!r}")


def tunnel_config(account: dict, tunnel: dict) -> dict:
    return request(
        "GET", f"/accounts/{account['id']}/cfd_tunnel/{tunnel['id']}/configurations"
    )["result"]["config"]


def put_tunnel_config(account: dict, tunnel: dict, config: dict) -> dict:
    return request(
        "PUT",
        f"/accounts/{account['id']}/cfd_tunnel/{tunnel['id']}/configurations",
        body={"config": config},
    )["result"]


def upsert_cname(zone: dict, hostname: str, tunnel: dict) -> tuple[dict, bool]:
    target = f"{tunnel['id']}.cfargotunnel.com"
    body = {"type": "CNAME", "name": hostname, "content": target, "proxied": True, "ttl": 1}
    existing = request(
        "GET", f"/zones/{zone['id']}/dns_records",
        {"type": "CNAME", "name": hostname, "per_page": 50},
    )["result"]
    if existing:
        record = request(
            "PUT", f"/zones/{zone['id']}/dns_records/{existing[0]['id']}", body=body
        )["result"]
        return record, False
    record = request("POST", f"/zones/{zone['id']}/dns_records", body=body)["result"]
    return record, True


def print_table(rows: list[list], headers: list[str]) -> None:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))
    print("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip())
    print("  ".join("-" * widths[i] for i in range(len(headers))).rstrip())
    for row in rows:
        print("  ".join(str(c).ljust(widths[i]) for i, c in enumerate(row)).rstrip())


def emit(args, payload) -> None:
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return


def cmd_whoami(args) -> None:
    user = request("GET", "/user")["result"]
    if args.json:
        print(json.dumps(user, indent=2, sort_keys=True))
        return
    print(f"user     {user.get('email')} ({user['id']})")
    for account in accounts():
        print(f"account  {account['name']} ({account['id']})")


def cmd_zones(args) -> None:
    if ACTIVE_PROFILE is not None or _has_env_creds():
        known = zones()
        if args.json:
            print(json.dumps(known, indent=2, sort_keys=True))
            return
        print_table(
            [[z["name"], z["id"], z["status"]] for z in known],
            ["name", "id", "status"],
        )
        return

    profiles = discover_profiles() or [None]
    all_rows = []
    raw = []
    for prof in profiles:
        try:
            for z in zones(profile=prof):
                raw.append({"profile": prof or "env", **z})
                all_rows.append([prof or "env", z["name"], z["id"], z["status"]])
        except APIError as exc:
            all_rows.append([prof or "env", f"<error: {exc}>", "-", "error"])
    if args.json:
        print(json.dumps(raw, indent=2, sort_keys=True))
        return
    print_table(all_rows, ["profile", "name", "id", "status"])


def cmd_tunnels_list(args) -> None:
    account = resolve_account(args.account)
    rows = tunnels(account)
    if args.json:
        print(json.dumps(rows, indent=2, sort_keys=True))
        return
    print_table(
        [[t["id"], t["name"], t.get("status", "?"), t.get("created_at", "")] for t in rows],
        ["id", "name", "status", "created"],
    )


def cmd_tunnels_show(args) -> None:
    account = resolve_account(args.account)
    tunnel = resolve_tunnel(account, args.tunnel)
    config = tunnel_config(account, tunnel)
    payload = {"tunnel": tunnel, "config": config}
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    print(f"name     {tunnel['name']}")
    print(f"id       {tunnel['id']}")
    print(f"status   {tunnel.get('status', '?')}")
    print(f"created  {tunnel.get('created_at', '')}")
    print("ingress:")
    for rule in config.get("ingress", []):
        host = rule.get("hostname", "*")
        path = rule.get("path", "")
        print(f"  {host}{path} -> {rule.get('service', '')}")


def cmd_tunnels_create(args) -> None:
    account = resolve_account(args.account)
    tunnel = request(
        "POST",
        f"/accounts/{account['id']}/cfd_tunnel",
        body={"name": args.name, "config_src": "cloudflare"},
    )["result"]
    if args.json:
        print(json.dumps(tunnel, indent=2, sort_keys=True))
        return
    print(f"created {tunnel['name']} ({tunnel['id']})")
    print(f"run it: cloudflared tunnel run --token <token from: cf.py tunnels token {tunnel['name']}>")


def cmd_tunnels_token(args) -> None:
    account = resolve_account(args.account)
    tunnel = resolve_tunnel(account, args.tunnel)
    token = request(
        "GET", f"/accounts/{account['id']}/cfd_tunnel/{tunnel['id']}/token"
    )["result"]
    print(token)


def cmd_tunnels_cleanup(args) -> None:
    account = resolve_account(args.account)
    tunnel = resolve_tunnel(account, args.tunnel)
    request(
        "DELETE", f"/accounts/{account['id']}/cfd_tunnel/{tunnel['id']}/connections"
    )
    print(f"cleaned up connections for {tunnel['name']} ({tunnel['id']})")


def cmd_tunnels_delete(args) -> None:
    account = resolve_account(args.account)
    tunnel = resolve_tunnel(account, args.tunnel)
    target = f"{tunnel['id']}.cfargotunnel.com"
    removed_records = []
    if args.dns:
        for zone in zones():
            for record in request(
                "GET", f"/zones/{zone['id']}/dns_records",
                {"type": "CNAME", "content": target, "per_page": 100},
            )["result"]:
                request("DELETE", f"/zones/{zone['id']}/dns_records/{record['id']}")
                removed_records.append(f"{record['name']} ({zone['name']})")
    request(
        "DELETE", f"/accounts/{account['id']}/cfd_tunnel/{tunnel['id']}/connections"
    )
    request(
        "DELETE",
        f"/accounts/{account['id']}/cfd_tunnel/{tunnel['id']}",
        {"cascade": "true"},
    )
    if args.json:
        print(json.dumps({"deleted": tunnel["name"], "dns": removed_records}, indent=2))
        return
    print(f"deleted tunnel {tunnel['name']} ({tunnel['id']})")
    for entry in removed_records:
        print(f"deleted DNS record {entry}")


def read_config(path: str | None) -> dict:
    try:
        raw = open(path, encoding="utf-8").read() if path else sys.stdin.read()
        parsed = json.loads(raw)
    except OSError as exc:
        raise APIError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise APIError(f"config is not valid JSON: {exc}") from exc
    config = parsed.get("config", parsed) if isinstance(parsed, dict) else None
    if not isinstance(config, dict):
        raise APIError("config must be a JSON object")
    return config


def cmd_config_get(args) -> None:
    account = resolve_account(args.account)
    tunnel = resolve_tunnel(account, args.tunnel)
    config = tunnel_config(account, tunnel)
    print(json.dumps(config, indent=2, sort_keys=True))


def cmd_config_put(args) -> None:
    account = resolve_account(args.account)
    tunnel = resolve_tunnel(account, args.tunnel)
    config = read_config(args.file)
    result = put_tunnel_config(account, tunnel, config)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return
    print(f"updated config for {tunnel['name']} ({tunnel['id']}), version {result.get('version')}")


def apply_route(account: dict, tunnel: dict, hostname: str, service: str,
                path: str | None, zone_ref: str | None,
                update_dns: bool) -> tuple[int, list[dict], dict | None, bool | None]:
    config = tunnel_config(account, tunnel) or {}
    ingress = config.get("ingress") or []
    rule = {"hostname": hostname, "service": service}
    if path:
        rule["path"] = path

    catch_all = next(
        (r for r in ingress if not r.get("hostname") and not r.get("path")), CATCH_ALL
    )
    rules = [
        r for r in ingress
        if (r.get("hostname") or r.get("path")) and r is not catch_all
    ]
    rules = [
        r for r in rules
        if not (r.get("hostname") == hostname and r.get("path") == path)
    ]
    insert_at = len(rules)
    for index, existing in enumerate(rules):
        if existing.get("hostname") == hostname and not existing.get("path"):
            insert_at = index
            break
    rules.insert(insert_at, rule)
    rules.append(catch_all)

    config["ingress"] = rules
    result = put_tunnel_config(account, tunnel, config)

    record = None
    created = None
    if update_dns:
        zone = resolve_zone(zone_ref, hostname)
        record, created = upsert_cname(zone, hostname, tunnel)
    return result.get("version"), rules, record, created


def report_route(args, tunnel: dict, hostname: str, service: str,
                 version, rules, record, created) -> None:
    if args.json:
        print(json.dumps({"version": version, "ingress": rules, "dns": record},
                         indent=2, sort_keys=True))
        return
    print(f"routed {hostname} -> {service} on {tunnel['name']}")
    if record:
        print(f"{'created' if created else 'updated'} CNAME {record['name']} -> {record['content']}")


def cmd_route(args) -> None:
    account = resolve_account(args.account)
    tunnel = resolve_tunnel(account, args.tunnel)
    version, rules, record, created = apply_route(
        account, tunnel, args.hostname, args.service, args.path, args.zone,
        update_dns=not args.no_dns,
    )
    report_route(args, tunnel, args.hostname, args.service, version, rules,
                 record, created)


def probe_origin(service: str) -> bool | None:
    parsed = urllib.parse.urlparse(service)
    if parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        return None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        socket.create_connection((parsed.hostname, port), timeout=1).close()
        return True
    except OSError:
        return False


def connector_token(account: dict, tunnel: dict) -> str:
    return request(
        "GET", f"/accounts/{account['id']}/cfd_tunnel/{tunnel['id']}/token"
    )["result"]


def exec_connector(tunnel: dict, token: str) -> None:
    binary = shutil.which("cloudflared")
    if not binary:
        raise APIError("cloudflared is not installed")
    print(f"starting connector for {tunnel['name']} ({tunnel['id']})", file=sys.stderr)
    os.execv(binary, ["cloudflared", "tunnel", "run", "--token", token])


def cmd_run(args) -> None:
    account = resolve_account(args.account)
    tunnel = resolve_tunnel(account, args.tunnel)
    exec_connector(tunnel, connector_token(account, tunnel))


def cmd_deploy(args) -> None:
    account = resolve_account(args.account)
    existing = tunnels(account)
    if args.tunnel:
        matches = [t for t in existing if args.tunnel in (t["id"], t["name"])]
        if matches:
            tunnel = matches[0]
        elif args.create:
            tunnel = request(
                "POST",
                f"/accounts/{account['id']}/cfd_tunnel",
                body={"name": args.tunnel, "config_src": "cloudflare"},
            )["result"]
        else:
            raise APIError(f"tunnel {args.tunnel!r} not found; add --create")
    elif len(existing) == 1:
        tunnel = existing[0]
    else:
        raise APIError("several tunnels exist; pass --tunnel <name> [--create]")

    reachable = probe_origin(args.service)
    if reachable is False:
        print(f"warning: nothing is listening on {args.service} yet", file=sys.stderr)

    version, rules, record, created = apply_route(
        account, tunnel, args.hostname, args.service, args.path, args.zone,
        update_dns=True,
    )
    if args.json:
        print(json.dumps({"tunnel": {"id": tunnel["id"], "name": tunnel["name"]},
                          "version": version, "ingress": rules, "dns": record},
                         indent=2, sort_keys=True))
    else:
        print(f"routed {args.hostname} -> {args.service} on {tunnel['name']}")
        if record:
            print(f"{'created' if created else 'updated'} CNAME {record['name']} -> {record['content']}")

    if args.run:
        exec_connector(tunnel, connector_token(account, tunnel))


def cmd_dns_list(args) -> None:
    zone = resolve_zone(args.zone)
    records = request(
        "GET", f"/zones/{zone['id']}/dns_records",
        {"per_page": 100, "type": args.type},
    )["result"]
    if args.json:
        print(json.dumps(records, indent=2, sort_keys=True))
        return
    print_table(
        [[r["type"], r["name"], r["content"], r.get("proxied", False)] for r in records],
        ["type", "name", "content", "proxied"],
    )


def cmd_dns_delete(args) -> None:
    zone = resolve_zone(args.zone, args.hostname)
    records = request(
        "GET", f"/zones/{zone['id']}/dns_records",
        {"name": args.hostname, "per_page": 100, "type": None if args.all else "CNAME"},
    )["result"]
    if not records:
        raise APIError(f"no {'records' if args.all else 'CNAME records'} named {args.hostname}")
    for record in records:
        request("DELETE", f"/zones/{zone['id']}/dns_records/{record['id']}")
    if args.json:
        print(json.dumps([{"name": r["name"], "type": r["type"]} for r in records], indent=2))
        return
    for record in records:
        print(f"deleted {record['type']} {record['name']} -> {record['content']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cf.py",
        description="Manage Cloudflare Tunnels, ingress config, and DNS routes.",
    )
    parser.add_argument(
        "--profile",
        default=os.environ.get("CF_PROFILE"),
        help="pass credential profile under aiconfig/cloudflare (default: auto-scan)",
    )
    parser.add_argument("--account", help="account name or id (default: $CF_ACCOUNT_ID or pass account-id)")
    parser.add_argument("--json", action="store_true", help="print raw JSON instead of tables")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("profiles", help="list auto-discovered pass credential profiles").set_defaults(func=cmd_profiles)
    sub.add_parser("whoami", help="show the authenticated user and accounts").set_defaults(func=cmd_whoami)
    sub.add_parser("zones", help="list zones").set_defaults(func=cmd_zones)

    tunnels_parser = sub.add_parser("tunnels", help="manage tunnels")
    tunnels_sub = tunnels_parser.add_subparsers(dest="tunnels_command", required=True)

    p = tunnels_sub.add_parser("list", help="list tunnels")
    p.set_defaults(func=cmd_tunnels_list)

    p = tunnels_sub.add_parser("show", help="show a tunnel and its ingress config")
    p.add_argument("tunnel")
    p.set_defaults(func=cmd_tunnels_show)

    p = tunnels_sub.add_parser("create", help="create a remotely configured tunnel")
    p.add_argument("name")
    p.set_defaults(func=cmd_tunnels_create)

    p = tunnels_sub.add_parser("delete", help="delete a tunnel (and optionally its DNS records)")
    p.add_argument("tunnel")
    p.add_argument("--dns", action="store_true", help="also delete CNAMEs pointing at the tunnel")
    p.set_defaults(func=cmd_tunnels_delete)

    p = tunnels_sub.add_parser("token", help="print the connector token for cloudflared")
    p.add_argument("tunnel")
    p.set_defaults(func=cmd_tunnels_token)

    p = tunnels_sub.add_parser("cleanup", help="drop active connections before deleting")
    p.add_argument("tunnel")
    p.set_defaults(func=cmd_tunnels_cleanup)

    config_parser = sub.add_parser("config", help="read or replace tunnel ingress config")
    config_sub = config_parser.add_subparsers(dest="config_command", required=True)
    p = config_sub.add_parser("get", help="print the ingress config as JSON")
    p.add_argument("tunnel")
    p.set_defaults(func=cmd_config_get)
    p = config_sub.add_parser("put", help="replace the ingress config with JSON (file or stdin)")
    p.add_argument("tunnel")
    p.add_argument("--file", help="JSON file; omit to read stdin")
    p.set_defaults(func=cmd_config_put)

    p = sub.add_parser("route", help="point a hostname at a local service through a tunnel")
    p.add_argument("tunnel")
    p.add_argument("hostname")
    p.add_argument("service", help="origin URL, e.g. http://localhost:3000")
    p.add_argument("--zone", help="zone name or id (default: longest matching zone)")
    p.add_argument("--path", help="path prefix for the ingress rule")
    p.add_argument("--no-dns", action="store_true", help="only update ingress, do not touch DNS")
    p.set_defaults(func=cmd_route)

    p = sub.add_parser("deploy", help="route a hostname to a service and optionally start the connector")
    p.add_argument("hostname")
    p.add_argument("service", help="origin URL, e.g. http://localhost:3000")
    p.add_argument("--tunnel", help="tunnel name or id (default: the only tunnel)")
    p.add_argument("--create", action="store_true", help="create --tunnel if it does not exist")
    p.add_argument("--zone", help="zone name or id (default: longest matching zone)")
    p.add_argument("--path", help="path prefix for the ingress rule")
    p.add_argument("--run", action="store_true", help="exec cloudflared for the tunnel after routing")
    p.set_defaults(func=cmd_deploy)

    p = sub.add_parser("run", help="run the connector for a tunnel in the foreground")
    p.add_argument("tunnel")
    p.set_defaults(func=cmd_run)

    dns_parser = sub.add_parser("dns", help="inspect or remove DNS records")
    dns_sub = dns_parser.add_subparsers(dest="dns_command", required=True)
    p = dns_sub.add_parser("list", help="list records in a zone")
    p.add_argument("--zone", help="zone name or id (default: only if one zone)")
    p.add_argument("--type", help="filter by record type")
    p.set_defaults(func=cmd_dns_list)
    p = dns_sub.add_parser("delete", help="delete CNAMEs (or all records) for a hostname")
    p.add_argument("hostname")
    p.add_argument("--zone", help="zone name or id (default: longest matching zone)")
    p.add_argument("--all", action="store_true", help="delete every record type, not just CNAME")
    p.set_defaults(func=cmd_dns_delete)

    return parser


def cmd_profiles(args) -> None:
    profiles = discover_profiles()
    if args.json:
        print(json.dumps(profiles, indent=2))
        return
    if not profiles:
        print(f"no credential profiles found under pass {PASS_ROOT}/")
        return
    print_table(
        [[p, PASS_ROOT if p == "default" else f"{PASS_ROOT}/{p}"] for p in profiles],
        ["profile", "pass path"],
    )


def main(argv: list[str] | None = None) -> int:
    global ACTIVE_PROFILE
    args = build_parser().parse_args(argv)
    ACTIVE_PROFILE = args.profile
    if getattr(args, "hostname", None) or getattr(args, "zone", None):
        select_profile_for_zone(
            ref=getattr(args, "zone", None),
            hostname=getattr(args, "hostname", None),
        )
    try:
        args.func(args)
    except APIError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
