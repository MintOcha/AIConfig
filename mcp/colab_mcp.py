#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["fastmcp==3.4.5", "google-colab-cli==0.7.2"]
# [tool.uv]
# override-dependencies = ["jupyter-kernel-client==0.9.0"]
# ///
"""Manage Colab projects through Google's CLI. Login: colab --auth oauth2 sessions.

For interactive work, create/reuse a named session, send short stdin cells with
exec, and launch long jobs separately so their kernel stays responsive.

A managed run is asynchronous. Runtimes are not kept alive beyond provider limits;
training code must checkpoint periodically under /content for explicit retrieval.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tempfile
import time
from uuid import UUID, uuid4

import filelock
from fastmcp import FastMCP
import requests
from colab_cli.auth import AuthProvider, get_credentials
from colab_cli.client import (
    Client,
    ColabRequestError,
    HIGH_MEM_ONLY_ACCELERATORS,
    Prod,
    shape_display_label,
)
from colab_cli.commands.session import spawn_keep_alive
from colab_cli.common import kill_process
from colab_cli.history import HistoryLogger
from colab_cli.runtime import ColabRuntime
from colab_cli.state import SessionState, StateStore
from colab_cli.utils import get_status_code

app = FastMCP("colab", instructions=(
    "Authenticate with official `colab --auth oauth2 sessions`. Use list_accelerators to inspect "
    "eligible GPUs/TPUs, machine-shape support (--high-mem), compute-unit balance, and live "
    "session VRAM/RAM/disk usage. For interactive work, use session_list, session_new, "
    "session_adopt, session_unassign, session_status, session_exec, session_restart_kernel, "
    "session_download, and session_stop with explicit names. Use session_launch for long commands (it maintains a "
    "job-scoped kernel heartbeat until the job exits) and session_job_status/session_job_logs "
    "to inspect them without tying up the kernel. Use stage with an explicit session to transfer "
    "files in verified chunks. For managed batch runs use save, stage, push, status, logs, wait, "
    "pull, release, and cancel. One managed run; TPU is verified by XLA forward/backward. Colab "
    "quota and termination are provider-controlled. Checkpoint under /content and retrieve "
    "checkpoints before stopping the VM."
))
WORKSPACE = Path(os.environ.get("COLAB_MCP_WORKSPACE", Path.cwd())).resolve()
ROOT = Path(os.environ.get("COLAB_MCP_ROOT", WORKSPACE / "colab")).resolve()
STATE = Path.home() / ".config" / "colab-mcp"
HEARTBEAT_DIR = STATE / "heartbeats"
COLAB_HISTORY_DIR = Path.home() / ".config" / "colab-cli" / "history"
SESSION = os.environ.get("COLAB_MCP_SESSION", "managed-train")
CLI = [str(Path(sys.executable).with_name("colab")), "--auth", "oauth2"]
CHUNK = 8 * 1024 * 1024
REMOTE_ROOT = "/content/colab-managed"
LIVE_ROOT = "/content/colab-live"
DEFAULT_HEARTBEAT_SECONDS = 240
MAX_HEARTBEAT_SECONDS = 43200
HEARTBEAT_MAX_CONSECUTIVE_ERRORS = 5
ACCELERATORS = ("CPU", "T4", "L4", "G4", "A100", "H100", "V5E1", "V6E1")
HIGH_MEM_ONLY_ACCELS = frozenset(accel.value for accel in HIGH_MEM_ONLY_ACCELERATORS)
RUNTIME_RESOURCES_TIMEOUT = 5
KERNEL_RESTART_TIMEOUT = 30
ASSIGN_RECOVERY_POLL_SECONDS = 30.0
ASSIGN_RECOVERY_INTERVAL_SECONDS = 3.0


class SessionReclaimedError(RuntimeError):
    """Raised when a locally tracked session is no longer active on Colab."""


def _norm_accel(value: str) -> str:
    upper = value.upper()
    return "CPU" if upper == "NONE" else upper


def _accel_kind(accelerator: str) -> str:
    if accelerator == "CPU":
        return "CPU"
    return "TPU" if accelerator.startswith("V") else "GPU"


def _shape_support(accelerator: str) -> str:
    if accelerator in HIGH_MEM_ONLY_ACCELS:
        return "single high-RAM (--high-mem ignored)"
    return "Standard or --high-mem"


def _session_arg(session: str) -> str:
    if not session.strip() or any(char in session for char in ("/", "\\", "\0")):
        raise ValueError("Provide an explicit Colab session name without path separators")
    return f"--session={session}"


def _endpoint_arg(endpoint: str) -> str:
    cleaned = endpoint.strip()
    if not cleaned or any(char in cleaned for char in ("/", "\\", "\0")) or any(char.isspace() for char in cleaned):
        raise ValueError("Provide a valid Colab assignment endpoint ID without whitespace or path separators")
    return cleaned


def _resolve_session_name(session: str | None) -> str:
    if session is None:
        return SESSION
    _session_arg(session)
    return session


def _provider_call(action: str, fn):
    try:
        client = Client(Prod(), get_credentials())
        return fn(client)
    except ColabRequestError as exc:
        code = get_status_code(exc)
        if code in (401, 403):
            raise RuntimeError(
                f"Colab authentication/authorization failed (HTTP {code}): {exc}. "
                "Re-authenticate with `colab --auth oauth2 sessions`."
            ) from exc
        raise RuntimeError(
            f"Colab provider API error {action} (HTTP {code}): {exc}"
        ) from exc
    except Exception as exc:
        raise RuntimeError(
            f"Failed to contact Colab provider or refresh credentials: "
            f"{type(exc).__name__}: {exc}"
        ) from exc


def _list_provider_assignments():
    return _provider_call("listing assignments", lambda client: client.list_assignments())


def _fetch_account_info() -> dict:
    """Query /tun/m/ccu-info for compute-unit balance, burn rate, and eligible accelerators."""
    return _provider_call(
        "fetching account info",
        lambda client: client._issue_request(
            f"{client.colab_domain}/tun/m/ccu-info", schema=dict
        ) or {},
    )


def _runtime_proxy_headers(token: str) -> dict[str, str]:
    return {
        "X-Colab-Runtime-Proxy-Token": token,
        "X-Colab-Client-Agent": "colab-cli",
        "Accept": "application/json",
    }


def _runtime_proxy_get(url: str, token: str, path: str):
    """Issue a short read-only GET against a runtime proxy endpoint without touching the kernel."""
    try:
        resp = requests.get(
            f"{url.rstrip('/')}{path}",
            headers=_runtime_proxy_headers(token),
            timeout=RUNTIME_RESOURCES_TIMEOUT,
        )
        if not resp.ok:
            return None
        body = resp.text.removeprefix(")]}'\n")
        return json.loads(body) if body else None
    except (requests.RequestException, ValueError):
        return None


def _runtime_resources(url: str, token: str) -> dict | None:
    """Read live RAM, disk, and GPU/VRAM telemetry from the runtime proxy without touching the kernel."""
    data = _runtime_proxy_get(url, token, "/api/colab/resources")
    return data if isinstance(data, dict) else None


def _find_live_kernel(url: str, token: str) -> str | None:
    """Return the most recently active running kernel ID on the runtime proxy, if any."""
    kernels = _runtime_proxy_get(url, token, "/api/kernels")
    if not isinstance(kernels, list):
        return None
    ready = [
        k for k in kernels
        if isinstance(k, dict) and k.get("id") and k.get("execution_state") in ("idle", "busy")
    ]
    if not ready:
        return None
    ready.sort(key=lambda k: k.get("last_activity") or "", reverse=True)
    return str(ready[0]["id"])


def _fmt_gib(num_bytes: int | float) -> str:
    return f"{num_bytes / (1024 ** 3):.1f} GiB"


def _format_resources(resources: dict | None) -> str:
    if not resources:
        return ""
    parts: list[str] = []
    for gpu in resources.get("gpus") or ():
        name = gpu.get("name", "GPU")
        details: list[str] = []
        used = gpu.get("memoryUsedBytes")
        total = gpu.get("memoryTotalBytes")
        if used is not None and total:
            details.append(f"{_fmt_gib(used)} / {_fmt_gib(total)} VRAM")
        elif total:
            details.append(f"{_fmt_gib(total)} VRAM")
        if (util := gpu.get("gpuUtilization")) is not None:
            details.append(f"{round(util * 100)}% util")
        if (mem_util := gpu.get("memoryUtilization")) is not None:
            details.append(f"{round(mem_util * 100)}% mem")
        parts.append(f"GPU: {name} ({', '.join(details)})" if details else f"GPU: {name}")
    mem = resources.get("memory") or {}
    if total := mem.get("totalBytes"):
        free = mem.get("freeBytes")
        ram = f"{_fmt_gib(total - free)} / {_fmt_gib(total)}" if free is not None else _fmt_gib(total)
        parts.append(f"RAM: {ram}")
    disks = resources.get("disks") or ()
    fs = next(
        (d.get("filesystem") for d in disks if (d.get("filesystem") or {}).get("label") == "kernel"),
        (disks[0].get("filesystem") if disks else None),
    )
    if fs and (total := fs.get("totalBytes")):
        used = fs.get("usedBytes")
        disk = f"{_fmt_gib(used)} / {_fmt_gib(total)}" if used is not None else _fmt_gib(total)
        parts.append(f"Disk: {disk}")
    return " | ".join(parts)


def _format_assignment(name: str, assignment, *, status: str | None = None,
                       resources: dict | None = None) -> str:
    accel = _norm_accel(assignment.accelerator.value)
    shape_label = shape_display_label(assignment.machine_shape)
    if accel in HIGH_MEM_ONLY_ACCELS:
        shape_text = f"{shape_label} (single shape; --high-mem ignored)"
    elif shape_label == "Standard":
        shape_text = f"{shape_label} (supports --high-mem)"
    else:
        shape_text = shape_label
    parts = [
        f"[{name}] {assignment.endpoint}",
        f"Hardware: {accel}",
        f"Shape: {shape_text}",
        f"Variant: {assignment.variant.name}",
    ]
    if status is not None:
        parts.append(f"Status: {status}")
    lines = [" | ".join(parts)]
    if res_line := _format_resources(resources):
        lines.append(f"  {res_line}")
    return "\n".join(lines)


def _sync_provider_sessions() -> tuple[dict[str, SessionState], list]:
    """Reconcile local colab-cli/heartbeat state against live Colab assignments."""
    assignments = _list_provider_assignments()
    active_endpoints = {a.endpoint for a in assignments}
    store = StateStore()
    local = store.list()
    for name, saved in list(local.items()):
        if saved.endpoint not in active_endpoints:
            _prune_local_session(name, saved)
            del local[name]
    return local, assignments


def _last_session_clue(name: str, endpoint: str) -> str:
    """Read the last provider-reclamation clue for an endpoint from colab-cli history."""
    path = COLAB_HISTORY_DIR / f"{name}.jsonl"
    if not path.is_file():
        return ""
    try:
        with path.open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - 65536))
            lines = stream.read(65536).decode(errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        et = event.get("event_type")
        if et == "session_created" and event.get("endpoint") == endpoint:
            break
        if et == "keep_alive_error" and endpoint in str(event.get("error", "")):
            return f"keep-alive HTTP {event.get('status_code')} at {event.get('timestamp')}"
        if et == "session_terminated":
            return f"terminated ({event.get('reason')}) at {event.get('timestamp')}"
    return ""


def _prune_local_session(name: str, saved: SessionState | None = None) -> None:
    """Clean up local heartbeat, keep-alive daemon, and stale colab-cli state."""
    _stop_heartbeat(name)
    store = StateStore()
    saved = saved or store.get(name)
    if saved and saved.keep_alive_pid:
        kill_process(saved.keep_alive_pid)
    store.remove(name)


def _session(session: str | None = None) -> dict:
    """Refresh a live assignment's short-lived proxy token before kernel calls."""
    store = StateStore()
    name = _resolve_session_name(session)
    saved = store.get(name)
    if session is not None and saved is None:
        raise RuntimeError(f"Unknown Colab session {session!r}; list sessions or create it first")
    assignments = _list_provider_assignments()
    if saved:
        matches = [assignment for assignment in assignments if assignment.endpoint == saved.endpoint]
    else:
        matches = [assignment for assignment in assignments if assignment.accelerator.value != "NONE"]
        if len(assignments) == 1 and not matches:
            matches = assignments
        if len(assignments) != 1 or len(matches) != 1:
            raise RuntimeError("Cannot adopt ambiguous or missing Colab assignment; inspect `colab sessions`")
    if len(matches) != 1:
        details = [f"endpoint {saved.endpoint}"] if saved else []
        if saved and saved.last_execution:
            details.append(f"last kernel exec {saved.last_execution[2]}")
        if saved and (clue := _last_session_clue(name, saved.endpoint)):
            details.append(clue)
        if saved is not None:
            _prune_local_session(name, saved)
            suffix = f" ({'; '.join(details)})" if details else ""
            raise SessionReclaimedError(
                f"Colab session {name!r} is no longer active on the provider{suffix}. "
                f"Stale local state was pruned; recreate with `new -s {name}`."
            )
        raise SessionReclaimedError(f"Colab session {name!r} is not active on the provider")
    assignment = matches[0]
    # Re-read under StateStore lock before writing so concurrent updates to
    # kernel_id / last_execution / running are not clobbered by a stale snapshot.
    latest = store.get(name)
    if latest is None or latest.endpoint != assignment.endpoint:
        latest = SessionState(name=name, token=assignment.runtime_proxy_info.token,
                              url=assignment.runtime_proxy_info.url, endpoint=assignment.endpoint,
                              variant=assignment.variant.name, accelerator=assignment.accelerator.value,
                              machine_shape=assignment.machine_shape.name)
    else:
        latest.token = assignment.runtime_proxy_info.token
        latest.url = assignment.runtime_proxy_info.url
    store.add(latest)
    return {"endpoint": assignment.endpoint, "accelerator": _norm_accel(assignment.accelerator.value),
            "variant": assignment.variant.name}


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w") as stream:
        os.chmod(temp, 0o600)
        json.dump(data, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


def _project(name: str) -> Path:
    if not name or Path(name).name != name or name in (".", "..") or "/" in name or "\\" in name:
        raise ValueError("Project must be a single folder name")
    folder = (ROOT / name).resolve()
    if not folder.is_relative_to(ROOT) or not folder.is_dir():
        raise ValueError("Project folder missing")
    return folder


def _safe_remote(path: str) -> str:
    remote = PurePosixPath(path)
    if not path.startswith("/content/") or ".." in remote.parts or str(remote) != path:
        raise ValueError("Remote path must be an absolute path under /content without traversal")
    return path


def _source(folder: Path) -> tuple[Path, dict]:
    meta = _load(folder / "colab-metadata.json")
    source = next((folder / name for name in ("train.py", "notebook.ipynb") if (folder / name).is_file()), None)
    if not source or not source.stat().st_size:
        raise ValueError("Expected nonempty train.py or notebook.ipynb")
    if meta.get("accelerator") not in ACCELERATORS:
        raise ValueError("Invalid accelerator")
    seconds = meta.get("max_seconds", 36000)
    if type(seconds) is not int or not 1 <= seconds <= 43200:
        raise ValueError("max_seconds must be integer 1..43200")
    inputs = meta.get("inputs", [])
    if not isinstance(inputs, list) or any(not isinstance(item, str) for item in inputs):
        raise ValueError("inputs must list local workspace-relative paths")
    for item in inputs:
        _local_input(item)
    return source, meta


def _local_input(path: str) -> Path:
    if not path or Path(path).is_absolute() or ".." in Path(path).parts:
        raise ValueError("Input must be workspace-relative without traversal")
    local = (WORKSPACE / path).resolve(strict=True)
    if not local.is_relative_to(WORKSPACE):
        raise ValueError("Input escapes workspace")
    return local


def _hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _summarize_cli_error(command: str, returncode: int, output: str) -> str:
    text = output.strip()
    if command == "new":
        if "Service Unavailable" in text or "Error 503" in text:
            return (
                "Colab backend returned HTTP 503 Service Unavailable (temporary provider "
                "capacity/allocation timeout). Retry shortly or try another eligible "
                "accelerator (`accelerators`)."
            )
        if "Gateway Timeout" in text:
            return "Colab backend returned HTTP 504 Gateway Timeout while provisioning. Retry shortly."
        if "Bad Gateway" in text:
            return "Colab backend returned HTTP 502 Bad Gateway while provisioning. Retry shortly."
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    colab_msgs = [
        line for line in lines
        if line.startswith("[colab]")
        and not line.startswith("[colab] Creating session ")
        and not line.startswith("[colab] Stopping session ")
    ]
    if colab_msgs and "Traceback" not in text:
        return " ".join(colab_msgs)
    for line in reversed(lines):
        if any(line.startswith(prefix) for prefix in (
            "ColabRequestError:", "RuntimeError:", "ReadTimeout:", "ConnectTimeout:",
            "ConnectionError:", "requests.exceptions.ReadTimeout:",
            "requests.exceptions.ConnectTimeout:", "requests.exceptions.ConnectionError:",
        )):
            return f"Colab command {command} failed: {line}"
    return f"Colab command {command} failed (exit {returncode}): {text[-1000:]}"


def _is_timeout_error(exc: Exception) -> bool:
    if isinstance(exc, subprocess.TimeoutExpired):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in ("readtimeout", "timed out", "gateway timeout"))


def _cli(args: list[str], *, timeout: int = 120, input: str | None = None,
         session: str | None = None) -> str:
    if args[0] in ("exec", "upload", "download"):
        _session(session)
    result = subprocess.run(CLI + args, input=input, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=timeout)
    if result.returncode:
        raise RuntimeError(_summarize_cli_error(args[0], result.returncode, result.stdout))
    return result.stdout


def _exec(code: str, timeout: int = 30, retries: int = 1, *, session: str | None = None) -> str:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            target = f"--session={SESSION}" if session is None else _session_arg(session)
            return _cli(["exec", target, "--timeout", str(timeout)], input=code,
                        timeout=timeout + 15, session=session)
        except (subprocess.TimeoutExpired, RuntimeError) as exc:
            last_exc = exc
            is_timeout = isinstance(exc, subprocess.TimeoutExpired) or "timed out" in str(exc).lower()
            if attempt >= retries or not is_timeout:
                raise
    raise last_exc  # pragma: no cover


def _remote_json(code: str, timeout: int = 30, retries: int = 1, *, session: str | None = None) -> dict:
    output = _exec(code, timeout=timeout, retries=retries, session=session)
    for line in reversed(output.splitlines()):
        if line.startswith("COLAB_JSON:"):
            return json.loads(line.removeprefix("COLAB_JSON:"))
    raise RuntimeError("Remote command did not return expected JSON: " + output[-500:])


_JOB_RUNNER = """\
import json, os, subprocess, sys, time

status_path, cwd, *command = sys.argv[1:]
def write_state(state):
    temp = status_path + '.tmp'
    with open(temp, 'w') as stream:
        json.dump(state, stream)
    os.replace(temp, status_path)

write_state({'state': 'running', 'pid': os.getpid(), 'started': time.time()})
try:
    result = subprocess.run(command, cwd=cwd)
except (OSError, ValueError) as exc:
    print(f'{type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
    final = {'state': 'error', 'error': str(exc)}
else:
    final = {'state': 'complete' if result.returncode == 0 else 'error',
             'exit_code': result.returncode}
write_state(final | {'finished': time.time()})
"""


def _cell(code: str, **inputs) -> str:
    """Run an internal cell without overwriting the caller's kernel variables."""
    return f"exec({code!r}, {inputs!r})"


def _heartbeat_paths(session: str) -> tuple[Path, Path, Path]:
    name = _resolve_session_name(session)
    HEARTBEAT_DIR.mkdir(parents=True, exist_ok=True)
    base = HEARTBEAT_DIR / f"{name}.json"
    return base, HEARTBEAT_DIR / f"{name}.lock", HEARTBEAT_DIR / f"{name}.log"


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            return stat_path.read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except (OSError, IndexError):
            return False
    return True


def _load_heartbeat(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _ensure_heartbeat(session: str | None, endpoint: str, job_root: str, interval: int) -> dict | None:
    """Start or extend a local job-scoped kernel heartbeat for a detached remote job."""
    if interval <= 0:
        return None
    name = _resolve_session_name(session)
    state_path, lock_path, log_path = _heartbeat_paths(name)
    with filelock.FileLock(str(lock_path)):
        current = _load_heartbeat(state_path)
        if current and current.get("endpoint") != endpoint:
            if _pid_alive(current.get("pid")):
                kill_process(current["pid"])
            current = None
        jobs = list(current.get("jobs", [])) if current else []
        if job_root not in jobs:
            jobs.append(job_root)
        effective_interval = min(current["interval"], interval) if current else interval
        pid = current.get("pid") if current else None
        if not _pid_alive(pid):
            with log_path.open("a") as log:
                proc = subprocess.Popen(
                    [sys.executable, __file__, "heartbeat", name, endpoint],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            pid = proc.pid
            started = time.time()
            last_heartbeat = None
            last_error = None
        else:
            started = current.get("started", time.time())
            last_heartbeat = current.get("last_heartbeat")
            last_error = current.get("last_error")
        data = {
            "session": name,
            "endpoint": endpoint,
            "pid": pid,
            "interval": effective_interval,
            "jobs": jobs,
            "started": started,
            "last_heartbeat": last_heartbeat,
            "last_error": last_error,
        }
        _save(state_path, data)
    return {"pid": pid, "interval": effective_interval}


def _remove_heartbeat_job(session: str | None, job_root: str) -> None:
    name = _resolve_session_name(session)
    state_path, lock_path, _ = _heartbeat_paths(name)
    if not state_path.is_file():
        return
    with filelock.FileLock(str(lock_path)):
        current = _load_heartbeat(state_path)
        if not current:
            state_path.unlink(missing_ok=True)
            return
        jobs = [job for job in current.get("jobs", []) if job != job_root]
        if jobs:
            current["jobs"] = jobs
            _save(state_path, current)
        else:
            pid = current.get("pid")
            state_path.unlink(missing_ok=True)
            if pid and pid != os.getpid() and _pid_alive(pid):
                kill_process(pid)


def _stop_heartbeat(session: str | None) -> None:
    name = _resolve_session_name(session)
    state_path, lock_path, _ = _heartbeat_paths(name)
    if not state_path.is_file():
        return
    with filelock.FileLock(str(lock_path)):
        current = _load_heartbeat(state_path)
        pid = current.get("pid") if current else None
        state_path.unlink(missing_ok=True)
    if pid and pid != os.getpid() and _pid_alive(pid):
        kill_process(pid)


def _heartbeat_summary(session: str) -> str:
    state_path, lock_path, _ = _heartbeat_paths(session)
    if not state_path.is_file():
        return ""
    with filelock.FileLock(str(lock_path)):
        current = _load_heartbeat(state_path)
    if not current:
        return ""
    alive = _pid_alive(current.get("pid"))
    if not alive:
        return ""
    last = current.get("last_heartbeat")
    last_str = time.strftime("%H:%M:%S", time.localtime(last)) if last else "pending"
    err = f", last_error={current['last_error']}" if current.get("last_error") else ""
    return (
        f"  Heartbeat: active (pid={current['pid']}, interval={current['interval']}s, "
        f"jobs={len(current.get('jobs', []))}, last_ok={last_str}{err})\n"
    )


def _check_jobs_alive(roots: list[str], *, session: str) -> dict[str, bool]:
    """Check running status for one or more detached jobs in a single kernel call."""
    code = _cell("""\
import json
from pathlib import Path

running = {}
for root in roots:
    path = Path(root) / 'result.json'
    if not path.is_file():
        running[root] = False
        continue
    try:
        state = json.loads(path.read_text())
    except Exception:
        running[root] = False
        continue
    if state.get('state') != 'running':
        running[root] = False
        continue
    try:
        stat = Path(f"/proc/{state['pid']}/stat").read_text()
        alive = stat.rsplit(')', 1)[1].split()[0] != 'Z'
    except (FileNotFoundError, IndexError, KeyError):
        alive = False
    running[root] = alive
print('COLAB_JSON:' + json.dumps({'running': running}), flush=True)
""", roots=roots)
    return _remote_json(code, timeout=30, retries=1, session=session)["running"]


def _last_exec_epoch(saved: SessionState) -> float | None:
    if not saved.last_execution or len(saved.last_execution) < 3 or not saved.last_execution[2]:
        return None
    try:
        return datetime.strptime(saved.last_execution[2], "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return None


def _heartbeat(session: str, endpoint: str) -> None:
    """Keep the Colab Jupyter kernel active while detached jobs on this session are running."""
    state_path, lock_path, _ = _heartbeat_paths(session)
    my_pid = os.getpid()
    started = time.monotonic()
    last_tick = started
    consecutive_errors = 0

    def log(msg: str) -> None:
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [heartbeat:{session}] {msg}", flush=True)

    log(f"started pid={my_pid} endpoint={endpoint}")
    try:
        while time.monotonic() - started < MAX_HEARTBEAT_SECONDS:
            with filelock.FileLock(str(lock_path)):
                current = _load_heartbeat(state_path)
                if (not current or current.get("endpoint") != endpoint
                        or current.get("pid") != my_pid or not current.get("jobs")):
                    log("stopping: no tracked jobs or superseded")
                    return
                interval = max(5, int(current.get("interval", DEFAULT_HEARTBEAT_SECONDS)))
                jobs = list(current["jobs"])

            saved = StateStore().get(session)
            if saved is None or saved.endpoint != endpoint:
                log("stopping: local session removed or endpoint changed")
                return

            last_exec = _last_exec_epoch(saved)
            idle = (time.time() - last_exec) if last_exec is not None else (time.monotonic() - last_tick)
            if idle < interval:
                time.sleep(min(max(interval - idle, 1.0), min(30.0, float(interval))))
                continue
            # Yield briefly if a user cell is actively running in the kernel right now.
            if saved.running and idle < interval + 60:
                time.sleep(15.0)
                continue

            try:
                status_map = _check_jobs_alive(jobs, session=session)
                last_tick = time.monotonic()
                consecutive_errors = 0
            except SessionReclaimedError as exc:
                log(f"stopping: {exc}")
                return
            except Exception as exc:
                consecutive_errors += 1
                err_msg = f"{type(exc).__name__}: {str(exc)[-200:]}"
                log(f"error ({consecutive_errors}/{HEARTBEAT_MAX_CONSECUTIVE_ERRORS}): {err_msg}")
                with filelock.FileLock(str(lock_path)):
                    current = _load_heartbeat(state_path)
                    if current and current.get("pid") == my_pid:
                        current["last_error"] = err_msg
                        _save(state_path, current)
                if consecutive_errors >= HEARTBEAT_MAX_CONSECUTIVE_ERRORS:
                    log("stopping: exceeded consecutive error limit")
                    return
                time.sleep(min(30.0, float(interval)))
                continue

            finished = {root for root, alive in status_map.items() if not alive}
            now = time.time()
            with filelock.FileLock(str(lock_path)):
                current = _load_heartbeat(state_path)
                if not current or current.get("pid") != my_pid:
                    return
                remaining = [job for job in current.get("jobs", []) if job not in finished]
                if not remaining:
                    state_path.unlink(missing_ok=True)
                    log("stopping: all tracked jobs finished")
                    return
                current["jobs"] = remaining
                current["last_heartbeat"] = now
                current["last_error"] = None
                _save(state_path, current)
            log(f"ok active_jobs={len(remaining)}")
        log("stopping: reached max duration")
    finally:
        with filelock.FileLock(str(lock_path)):
            current = _load_heartbeat(state_path)
            if current and current.get("pid") == my_pid:
                state_path.unlink(missing_ok=True)


def _launch(root: str, command: list[str], *, cwd: str, log_name: str,
            kernel_python: bool = False, session: str | None = None,
            heartbeat_seconds: int = DEFAULT_HEARTBEAT_SECONDS) -> dict:
    if heartbeat_seconds < 0:
        raise ValueError("heartbeat_seconds must be >= 0")
    code = _cell("""\
import json, os, subprocess, sys, time
from pathlib import Path

root = Path(root)
root.mkdir(parents=True, exist_ok=True)
status_path = root / 'result.json'
log_path = root / log_name
args = [sys.executable, *command] if kernel_python else command
env = dict(os.environ, PYTHONUNBUFFERED='1')
with log_path.open('wb') as out:
    proc = subprocess.Popen([sys.executable, '-c', runner, str(status_path), cwd, *args],
                            stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                            start_new_session=True, env=env)
deadline = time.monotonic() + 5.0
while not status_path.is_file():
    if proc.poll() is not None or time.monotonic() >= deadline:
        raise RuntimeError(f'Job did not report startup (pid {proc.pid}); inspect {log_path}')
    time.sleep(0.05)
status = json.loads(status_path.read_text())
status.update(pid=proc.pid, status_path=str(status_path), log_path=str(log_path))
print('COLAB_JSON:' + json.dumps(status), flush=True)
""", root=root, command=command, cwd=cwd, log_name=log_name, runner=_JOB_RUNNER,
        kernel_python=kernel_python)
    status = _remote_json(code, retries=0, session=session)
    if status.get("state") == "running" and heartbeat_seconds > 0:
        saved = StateStore().get(_resolve_session_name(session))
        if saved is not None:
            hb = _ensure_heartbeat(session, saved.endpoint, root, heartbeat_seconds)
            if hb:
                status["heartbeat_pid"] = hb["pid"]
                status["heartbeat_interval"] = hb["interval"]
    return status


def _job_dir(job_id: str) -> str:
    if UUID(job_id).hex != job_id:
        raise ValueError("Expected the job_id returned by launch")
    return f"{LIVE_ROOT}/{job_id}"


def _new_args(session: str, accelerator: str, high_mem: bool = False) -> list[str]:
    args = ["new", _session_arg(session)]
    if accelerator.startswith("V"):
        args += ["--tpu", accelerator.lower()]
    elif accelerator != "CPU":
        args += ["--gpu", accelerator]
    if high_mem:
        args.append("--high-mem")
    return args


@app.tool()
def list_accelerators() -> str:
    """List account-eligible Colab accelerators, machine-shape support, CCU balance, and live sessions."""
    account = _fetch_account_info()
    local_sessions, assignments = _sync_provider_sessions()

    eligible_gpus = {a.upper() for a in account.get("eligibleGpus") or ()}
    ineligible_gpus = {a.upper() for a in account.get("ineligibleGpus") or ()}
    eligible_tpus = {a.upper() for a in account.get("eligibleTpus") or ()}
    ineligible_tpus = {a.upper() for a in account.get("ineligibleTpus") or ()}
    eligible = eligible_gpus | eligible_tpus | {"CPU"}
    ineligible = ineligible_gpus | ineligible_tpus

    ordered: list[str] = list(ACCELERATORS)
    for accel in sorted((eligible | ineligible) - set(ordered)):
        ordered.append(accel)

    active_counts: dict[str, int] = {}
    for assignment in assignments:
        accel = _norm_accel(assignment.accelerator.value)
        active_counts[accel] = active_counts.get(accel, 0) + 1

    balance = account.get("currentBalance")
    rate = account.get("consumptionRateHourly")
    assigned = account.get("assignmentsCount", len(assignments))
    balance_str = f"{balance:.2f} CCU" if isinstance(balance, (int, float)) else "unknown"
    rate_str = f"{rate:.2f} CCU/hr" if isinstance(rate, (int, float)) else "unknown"

    lines = [
        f"Compute units: {balance_str} | Usage rate: {rate_str} | Active assignments: {assigned}",
        "",
        "Accelerators:",
    ]
    for accel in ordered:
        status_text = (
            "eligible" if accel in eligible
            else "ineligible" if accel in ineligible
            else "unreported"
        )
        active = f" | active: {active_counts[accel]}" if active_counts.get(accel) else ""
        lines.append(
            f"  {accel:<5} | {_accel_kind(accel):<3} | {status_text:<10} | "
            f"Shape: {_shape_support(accel)}{active}"
        )

    lines.append("")
    if not assignments:
        lines.append("Active sessions: none")
    else:
        lines.append("Active sessions:")
        name_by_endpoint = {s.endpoint: name for name, s in local_sessions.items()}
        for assignment in assignments:
            name = name_by_endpoint.get(assignment.endpoint, "?")
            res = _runtime_resources(assignment.runtime_proxy_info.url, assignment.runtime_proxy_info.token)
            for subline in _format_assignment(name, assignment, resources=res).splitlines():
                lines.append(f"  {subline}")
    return "\n".join(lines) + "\n"


@app.tool()
def session_list() -> str:
    """List active Colab runtimes, official CLI session names, and live resource specs."""
    local_sessions, assignments = _sync_provider_sessions()
    if not assignments:
        return "[colab] No active sessions found on server.\n"
    name_by_endpoint = {s.endpoint: name for name, s in local_sessions.items()}
    blocks = []
    for assignment in assignments:
        name = name_by_endpoint.get(assignment.endpoint, "?")
        res = _runtime_resources(assignment.runtime_proxy_info.url, assignment.runtime_proxy_info.token)
        blocks.append(_format_assignment(name, assignment, resources=res))
    return "\n".join(blocks) + "\n"


def _adopt_assignment(session: str, assignment) -> SessionState:
    """Attach a live provider assignment to StateStore, reuse/start a kernel, and ensure keep-alive."""
    store = StateStore()
    existing = store.get(session)
    url = assignment.runtime_proxy_info.url
    token = assignment.runtime_proxy_info.token
    same_endpoint = existing is not None and existing.endpoint == assignment.endpoint
    kernel_id = (existing.kernel_id if same_endpoint else None) or _find_live_kernel(url, token)
    session_id = existing.session_id if same_endpoint else None
    keep_alive_pid = (
        existing.keep_alive_pid
        if (same_endpoint and _pid_alive(existing.keep_alive_pid))
        else None
    )
    if existing is not None and not same_endpoint:
        _prune_local_session(session, existing)

    state = SessionState(
        name=session,
        token=token,
        url=url,
        endpoint=assignment.endpoint,
        variant=assignment.variant.name,
        accelerator=assignment.accelerator.value,
        machine_shape=assignment.machine_shape.name,
        kernel_id=kernel_id,
        session_id=session_id,
        last_execution=existing.last_execution if same_endpoint else None,
        running=existing.running if same_endpoint else None,
        keep_alive_pid=keep_alive_pid,
    )
    # Persist before spawning keep-alive so the daemon does not race and exit on session_not_found.
    store.add(state)
    if not state.keep_alive_pid:
        state.keep_alive_pid = spawn_keep_alive(
            assignment.endpoint, session, auth_provider=AuthProvider.OAUTH2
        )
        store.add(state)

    if not state.kernel_id:
        def _on_kernel(kid: str) -> None:
            state.kernel_id = kid
            store.add(state)

        def _on_session(sid: str) -> None:
            state.session_id = sid
            store.add(state)

        runtime = ColabRuntime(
            url,
            token,
            session_name=session,
            on_kernel_started=_on_kernel,
            on_session_started=_on_session,
        )
        try:
            _ = runtime.kernel_client
        except Exception:
            # Non-fatal: StateStore + keep-alive are saved; next exec will lazily create a kernel.
            pass
        finally:
            runtime.stop(shutdown_kernel=False)

    if not same_endpoint:
        HistoryLogger().log_event(
            session,
            "session_created",
            {
                "endpoint": assignment.endpoint,
                "variant": state.variant,
                "accelerator": state.accelerator,
                "machine_shape": state.machine_shape,
                "adopted": True,
            },
        )
    return state


def _recover_timed_out_assignment(
    session: str,
    accelerator: str,
    before_endpoints: set[str],
    *,
    poll_seconds: float = ASSIGN_RECOVERY_POLL_SECONDS,
    poll_interval: float = ASSIGN_RECOVERY_INTERVAL_SECONDS,
):
    """Poll Colab briefly for a newly appeared matching assignment after a provisioning timeout."""
    deadline = time.monotonic() + poll_seconds
    while True:
        try:
            local_sessions, assignments = _sync_provider_sessions()
        except RuntimeError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(poll_interval, remaining))
            continue

        if (saved := local_sessions.get(session)) is not None:
            match = next((a for a in assignments if a.endpoint == saved.endpoint), None)
            if match is not None:
                return match

        tracked_endpoints = {s.endpoint for s in local_sessions.values()}
        candidates = [
            a for a in assignments
            if a.endpoint not in before_endpoints
            and a.endpoint not in tracked_endpoints
            and _norm_accel(a.accelerator.value) == accelerator
        ]
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            endpoints = ", ".join(a.endpoint for a in candidates)
            raise RuntimeError(
                f"Multiple unmanaged {accelerator} assignments appeared after timeout ({endpoints}). "
                f"Adopt one with `adopt -s {session} <endpoint>` or clean up with `unassign <endpoint>`."
            )

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(poll_interval, remaining))


def _provision_session(
    session: str,
    accelerator: str,
    high_mem: bool = False,
    *,
    before_endpoints: set[str],
) -> str:
    """Create a named Colab session, auto-adopting the assignment if `colab new` times out mid-allocation."""
    try:
        return _cli(_new_args(session, accelerator, high_mem), timeout=240)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        if not _is_timeout_error(exc):
            raise
        recovered = _recover_timed_out_assignment(session, accelerator, before_endpoints)
        if recovered is None:
            raise RuntimeError(
                f"{exc} (polled Colab for {int(ASSIGN_RECOVERY_POLL_SECONDS)}s; "
                f"no new {accelerator} assignment appeared)"
            ) from exc
        _adopt_assignment(session, recovered)
        return (
            f"[colab] Provisioning request timed out, but Colab completed allocation of "
            f"{recovered.endpoint} ({accelerator}); adopted as session '{session}'.\n"
        )


@app.tool()
def session_new(session: str, accelerator: str = "CPU", high_mem: bool = False) -> str:
    """Create an explicitly named CPU, GPU, or TPU runtime for interactive work."""
    _session_arg(session)
    accelerator = _norm_accel(accelerator)
    if accelerator not in ACCELERATORS:
        raise ValueError(f"Accelerator must be one of {', '.join(ACCELERATORS)}")
    local_sessions, before_assignments = _sync_provider_sessions()
    if (saved := local_sessions.get(session)) is not None:
        raise ValueError(
            f"Colab session {session!r} is already active ({saved.endpoint}); reuse or stop it first"
        )
    before_endpoints = {a.endpoint for a in before_assignments}
    if accelerator != "CPU":
        try:
            account = _fetch_account_info()
        except RuntimeError:
            account = {}
        ineligible = {
            a.upper() for a in (
                list(account.get("ineligibleGpus") or ())
                + list(account.get("ineligibleTpus") or ())
            )
        }
        if accelerator in ineligible:
            gpus = ", ".join(account.get("eligibleGpus") or ()) or "none"
            tpus = ", ".join(account.get("eligibleTpus") or ()) or "none"
            raise RuntimeError(
                f"Accelerator {accelerator!r} is not eligible on this Colab account. "
                f"Eligible GPUs: {gpus}; Eligible TPUs: {tpus} (or CPU)."
            )
    output = _provision_session(session, accelerator, high_mem, before_endpoints=before_endpoints)
    try:
        details = session_status(session)
        if "not found" not in details.lower():
            return output.rstrip("\n") + "\n" + details
    except Exception:
        pass
    return output


@app.tool()
def session_adopt(session: str, endpoint: str) -> str:
    """Adopt an unmanaged Colab assignment endpoint into a named session."""
    _session_arg(session)
    endpoint = _endpoint_arg(endpoint)
    local_sessions, assignments = _sync_provider_sessions()
    assignment = next((a for a in assignments if a.endpoint == endpoint), None)
    if assignment is None:
        raise ValueError(
            f"Colab endpoint {endpoint!r} is not active on the provider; run `sessions` to inspect active endpoints."
        )
    if (existing := local_sessions.get(session)) is not None and existing.endpoint != endpoint:
        raise ValueError(
            f"Colab session {session!r} is already bound to active endpoint {existing.endpoint!r}; "
            "choose another name or stop it first."
        )
    if owner := next((n for n, s in local_sessions.items() if s.endpoint == endpoint and n != session), None):
        raise ValueError(f"Colab endpoint {endpoint!r} is already managed by session {owner!r}.")
    _adopt_assignment(session, assignment)
    return f"[colab] Adopted {endpoint} as session '{session}'.\n" + session_status(session)


@app.tool()
def session_unassign(endpoint: str) -> str:
    """Directly unassign an active Colab assignment endpoint by endpoint ID (including unmanaged [?] VMs)."""
    endpoint = _endpoint_arg(endpoint)
    local_sessions, assignments = _sync_provider_sessions()
    assignment = next((a for a in assignments if a.endpoint == endpoint), None)
    if assignment is None:
        raise ValueError(
            f"Colab endpoint {endpoint!r} is not active on the provider; run `sessions` to inspect active endpoints."
        )
    _provider_call(f"unassigning endpoint {endpoint}", lambda client: client.unassign(endpoint))
    owners = [name for name, saved in local_sessions.items() if saved.endpoint == endpoint]
    history = HistoryLogger() if owners else None
    for name in owners:
        _prune_local_session(name, local_sessions[name])
        history.log_event(name, "session_terminated", {"reason": "unassigned"})
    accel = _norm_accel(assignment.accelerator.value)
    suffix = f" (pruned local session(s): {', '.join(owners)})" if owners else ""
    return f"[colab] Unassigned endpoint {endpoint} ({accel} / {assignment.variant.name}){suffix}.\n"


@app.tool()
def session_status(session: str) -> str:
    """Show provider hardware, live VRAM/RAM/disk usage, kernel activity, and active heartbeat."""
    _session_arg(session)
    local_sessions, assignments = _sync_provider_sessions()
    saved = local_sessions.get(session)
    if saved is None:
        _stop_heartbeat(session)
        return f"[colab] Session '{session}' not found.\n"
    assignment = next((a for a in assignments if a.endpoint == saved.endpoint), None)
    if assignment is None:
        _prune_local_session(session, saved)
        return f"[colab] Session '{session}' not found.\n"
    status = f"BUSY ({saved.running})" if saved.running else "IDLE"
    res = _runtime_resources(assignment.runtime_proxy_info.url, assignment.runtime_proxy_info.token)
    lines = [_format_assignment(saved.name, assignment, status=status, resources=res)]
    if saved.last_execution:
        exec_file, exec_cell, exec_time = saved.last_execution
        cell_str = f" | Cell: {exec_cell}" if exec_cell else ""
        lines.append(f"  Last Execution: {exec_file}{cell_str} at {exec_time}")
    if hb := _heartbeat_summary(session):
        lines.append(hb.rstrip("\n"))
    return "\n".join(lines) + "\n"


@app.tool()
def session_stop(session: str) -> str:
    """Stop the named session, losing its processes and uncollected files."""
    _stop_heartbeat(session)
    return _cli(["stop", _session_arg(session)])


@app.tool()
def session_exec(session: str, code: str, timeout: int = 30) -> str:
    """Run a short Python cell in the named session's existing kernel; use launch for long commands."""
    if not code.strip() or timeout < 1:
        raise ValueError("Provide nonempty Python code and a positive timeout in seconds")
    return _exec(code, timeout=timeout, retries=0, session=session)


@app.tool()
def session_restart_kernel(session: str) -> str:
    """Restart the named session's Jupyter kernel without stopping the VM (releases GPU VRAM / TPU lock)."""
    _session(session)
    store = StateStore()
    saved = store.get(session)
    if saved is None:
        raise RuntimeError(f"Unknown Colab session {session!r}; list sessions or create it first")

    kernel_id = saved.kernel_id or _find_live_kernel(saved.url, saved.token)
    if not kernel_id:
        return f"[colab] Session '{session}' has no active kernel running ({saved.endpoint}); nothing to restart.\n"

    def _post_restart(kid: str) -> requests.Response:
        try:
            return requests.post(
                f"{saved.url.rstrip('/')}/api/kernels/{kid}/restart",
                headers=_runtime_proxy_headers(saved.token),
                timeout=KERNEL_RESTART_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise RuntimeError(
                f"Failed to restart kernel {kid} on session {session!r}: {type(exc).__name__}: {exc}"
            ) from exc

    resp = _post_restart(kernel_id)
    if resp.status_code == 404:
        live_kid = _find_live_kernel(saved.url, saved.token)
        if live_kid and live_kid != kernel_id:
            kernel_id = live_kid
            resp = _post_restart(kernel_id)
        else:
            saved.kernel_id = None
            saved.running = None
            store.add(saved)
            return (
                f"[colab] Kernel {kernel_id} on session '{session}' ({saved.endpoint}) was no longer "
                "running; cleared stale kernel ID.\n"
            )

    if not resp.ok:
        detail = resp.text.strip()[:300]
        suffix = f": {detail}" if detail else ""
        raise RuntimeError(
            f"Failed to restart kernel {kernel_id} on session {session!r} (HTTP {resp.status_code}){suffix}"
        )

    restarted_id = kernel_id
    state_note = ""
    try:
        body = resp.text.removeprefix(")]}'\n")
        payload = json.loads(body) if body else None
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        if payload.get("id"):
            restarted_id = str(payload["id"])
        if payload.get("execution_state"):
            state_note = f" [state={payload['execution_state']}]"

    saved.kernel_id = restarted_id
    saved.running = None
    store.add(saved)
    return f"[colab] Restarted kernel {restarted_id} for session '{session}' ({saved.endpoint}){state_note}.\n"


@app.tool()
def session_launch(session: str, command: list[str], cwd: str = "/content",
                   heartbeat_seconds: int = DEFAULT_HEARTBEAT_SECONDS) -> dict:
    """Detach an argv command on the VM with an automatic job-scoped kernel heartbeat."""
    if not command or not command[0]:
        raise ValueError("Provide a program and any arguments as an argv list")
    job_id = uuid4().hex
    try:
        result = _launch(_job_dir(job_id), command, cwd=cwd, log_name="output.log",
                         session=session, heartbeat_seconds=heartbeat_seconds)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Could not confirm launch of Colab job {job_id}: {exc}") from exc
    return result | {"session": session, "job_id": job_id}


def _job_status(root: str, *, session: str | None = None) -> dict:
    code = _cell("""\
import json
from pathlib import Path

path = Path(root) / 'result.json'
state = json.loads(path.read_text())
if state['state'] == 'running':
    try:
        stat = Path(f"/proc/{state['pid']}/stat").read_text()
        alive = stat.rsplit(')', 1)[1].split()[0] != 'Z'
    except FileNotFoundError:
        alive = False
    if not alive:
        state = json.loads(path.read_text())
        if state['state'] == 'running':
            state.update(state='error', error='Remote job exited without recording a result')
print('COLAB_JSON:' + json.dumps(state), flush=True)
""", root=root)
    state = _remote_json(code, retries=int(session is None), session=session)
    if state.get("state") != "running":
        _remove_heartbeat_job(session, root)
    return state


@app.tool()
def session_job_status(session: str, job_id: str) -> dict:
    """Read the detached job state or exit code on its named session."""
    return _job_status(_job_dir(job_id), session=session) | {"session": session, "job_id": job_id}


def _read_remote_tail(remote_path: str, tail: int, *, session: str | None = None,
                      missing_ok: bool = False) -> str:
    code = _cell("""\
import json
from pathlib import Path

path = Path(remote_path)
if not path.is_file():
    print('COLAB_JSON:' + json.dumps({'exists': False, 'output': ''}), flush=True)
else:
    with path.open('rb') as stream:
        stream.seek(0, 2)
        stream.seek(max(0, stream.tell() - 65536))
        data = stream.read(65536).decode(errors='replace')
    print('COLAB_JSON:' + json.dumps({'exists': True, 'output': ''.join(data.splitlines(keepends=True)[-tail:])}), flush=True)
""", remote_path=remote_path, tail=min(max(tail, 1), 500))
    result = _remote_json(code, retries=0, session=session)
    if not result["exists"]:
        if missing_ok:
            return "No output yet"
        raise FileNotFoundError(f"Remote log file not found: {remote_path}")
    return result["output"]


@app.tool()
def session_job_logs(session: str, job_id: str, tail: int = 40) -> str:
    """Read recent stdout/stderr from a detached job (at most 500 lines and 64 KiB)."""
    return _read_remote_tail(f"{_job_dir(job_id)}/output.log", tail, session=session)


def _remote_file(path: str, *, session: str | None = None) -> dict:
    path = _safe_remote(path)
    code = _cell("""\
import hashlib, json, os
exists = os.path.isfile(path)
if exists:
    with open(path, 'rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    size = os.path.getsize(path)
else:
    digest = None
    size = None
print('COLAB_JSON:' + json.dumps({'exists': exists, 'size': size, 'sha256': digest}), flush=True)
""", path=path)
    return _remote_json(code, session=session)


def _transfer(local: Path, remote: str, *, session: str | None = None) -> dict:
    """Bounded uploads with resumable files, verification, and atomic assembly."""
    remote = _safe_remote(remote)
    if not local.is_file():
        raise ValueError("Only regular files can be transferred")
    target_session = _resolve_session_name(session)
    digest = _hash(local)
    size = local.stat().st_size
    parent = str(Path(remote).parent)
    existing = _remote_json(
        _cell("""\
import hashlib, json, os
os.makedirs(parent, exist_ok=True)
exists = os.path.isfile(path)
if exists:
    with open(path, 'rb') as stream:
        sha = hashlib.file_digest(stream, 'sha256').hexdigest()
    fsize = os.path.getsize(path)
else:
    sha = None
    fsize = None
print('COLAB_JSON:' + json.dumps({'exists': exists, 'size': fsize, 'sha256': sha}), flush=True)
""", path=remote, parent=parent),
        session=session,
    )
    if existing["size"] == size and existing["sha256"] == digest:
        return {"path": remote, "size": size, "sha256": digest, "resumed": True}
    if size <= CHUNK:
        staging = f"{remote}.uploading"
        _cli(["upload", _session_arg(target_session), str(local), staging], timeout=180, session=session)
        code = _cell("""\
import hashlib, json, os
ok = False
if os.path.isfile(src):
    with open(src, 'rb') as stream:
        ok = hashlib.file_digest(stream, 'sha256').hexdigest() == digest
if ok:
    os.replace(src, dst)
print('COLAB_JSON:' + json.dumps({'verified': ok}), flush=True)
""", src=staging, dst=remote, digest=digest)
        if not _remote_json(code, session=session)["verified"]:
            raise RuntimeError("Remote file failed SHA256 verification")
        return {"path": remote, "size": size, "sha256": digest, "resumed": False}
    parts = []
    with local.open("rb") as stream:
        number = 0
        while chunk := stream.read(CHUNK):
            part = f"{remote}.part.{number:05d}"
            part_hash = hashlib.sha256(chunk).hexdigest()
            if _remote_file(part, session=session)["sha256"] != part_hash:
                with tempfile.NamedTemporaryFile() as temp:
                    temp.write(chunk)
                    temp.flush()
                    _cli(["upload", _session_arg(target_session), temp.name, part], timeout=180, session=session)
                if _remote_file(part, session=session)["sha256"] != part_hash:
                    raise RuntimeError(f"Uploaded part {number} failed integrity check")
            parts.append(part)
            number += 1
    code = _cell("""\
import hashlib, json, os
tmp = dst + '.assembling'
os.makedirs(os.path.dirname(dst), exist_ok=True)
with open(tmp, 'wb') as out:
    for part in parts:
        with open(part, 'rb') as src:
            out.write(src.read())
with open(tmp, 'rb') as assembled:
    ok = hashlib.file_digest(assembled, 'sha256').hexdigest() == digest
if ok:
    os.replace(tmp, dst)
    for part in parts:
        os.unlink(part)
print('COLAB_JSON:' + json.dumps({'verified': ok}), flush=True)
""", dst=remote, parts=parts, digest=digest)
    if not _remote_json(code, session=session)["verified"]:
        raise RuntimeError("Remote file failed SHA256 verification")
    return {"path": remote, "size": size, "sha256": digest, "resumed": False}


def _download(remote_path: str, target: Path, *, session: str | None = None) -> dict:
    """Retrieve a remote file under /content in bounded chunks and verify SHA256."""
    remote_path = _safe_remote(remote_path)
    target_session = _resolve_session_name(session)
    descriptor = _remote_file(remote_path, session=session)
    if not descriptor["exists"]:
        raise FileNotFoundError(remote_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = target.with_name(target.name + ".partial")
    if descriptor["size"] <= CHUNK:
        _cli(["download", _session_arg(target_session), remote_path, str(pending)], timeout=180, session=session)
    else:
        with pending.open("wb") as output:
            for offset in range(0, descriptor["size"], CHUNK):
                fragment = f"{remote_path}.download.{offset // CHUNK:05d}"
                _remote_json(
                    _cell("""\
import json
with open(src, 'rb') as f:
    f.seek(offset)
    data = f.read(chunk)
with open(dst, 'wb') as out:
    out.write(data)
print('COLAB_JSON:' + json.dumps({'size': len(data)}), flush=True)
""", src=remote_path, dst=fragment, offset=offset, chunk=CHUNK),
                    session=session,
                )
                with tempfile.NamedTemporaryFile() as temp:
                    _cli(["download", _session_arg(target_session), fragment, temp.name], timeout=180, session=session)
                    temp.seek(0)
                    while block := temp.read(1024 * 1024):
                        output.write(block)
                _exec(_cell("import os; os.unlink(path)", path=fragment), session=session)
    if _hash(pending) != descriptor["sha256"]:
        raise RuntimeError("Downloaded file SHA256 mismatch; partial preserved")
    pending.replace(target)
    return {"path": str(target), "size": target.stat().st_size, "sha256": descriptor["sha256"]}


@app.tool()
def session_download(session: str, remote_path: str, local_path: str) -> dict:
    """Download a file under /content from a named session with chunked SHA256 verification."""
    return _download(remote_path, Path(local_path).expanduser().resolve(), session=session)


def _active() -> dict:
    return _load(STATE / "active.json")


def _latest(folder: Path) -> Path | None:
    runs = sorted((folder / "runs").glob("*/status.json")) if (folder / "runs").exists() else []
    return runs[-1].parent if runs else None


@app.tool()
def save(project: str) -> dict:
    """Validate local .py/.ipynb and accelerator metadata without starting execution."""
    folder = _project(project)
    source, meta = _source(folder)
    info = {"sha256": _hash(source), "accelerator": meta["accelerator"], "inputs": meta.get("inputs", [])}
    _save(folder / "source.json", info)
    return {"project": project, **info}


@app.tool()
def stage(project: str, input_path: str, session: str | None = None) -> dict:
    """Transfer one workspace file/directory in bounded chunks; resume verified files."""
    local = _local_input(input_path)
    files = sorted(path for path in local.rglob("*") if path.is_file()) if local.is_dir() else [local]
    if any(not path.resolve().is_relative_to(WORKSPACE) for path in files):
        raise ValueError("Input directory contains file escaping workspace")
    digest = hashlib.sha256()
    total = 0
    for index, path in enumerate(files, 1):
        item = _transfer(path, f"{REMOTE_ROOT}/{path.relative_to(WORKSPACE).as_posix()}", session=session)
        digest.update(item["sha256"].encode())
        total += item["size"]
        print(json.dumps({"file": index, "of": len(files), "path": path.relative_to(WORKSPACE).as_posix(), "bytes": total, "resumed": item["resumed"]}), file=sys.stderr, flush=True)
    return {"files": len(files), "bytes": total, "sha256": digest.hexdigest()}


def _probe(accelerator: str) -> str:
    if accelerator.startswith("V"):
        code = "import torch,torch_xla.core.xla_model as xm; d=xm.xla_device(); t=torch.randn(32,32,device=d,requires_grad=True); (t@t).square().mean().backward(); xm.mark_step(); print('TPU_PROBE_OK', d,flush=True)"
        marker = "TPU_PROBE_OK"
    elif accelerator == "CPU":
        code = "import torch; print('CPU_PROBE_OK',flush=True)"
        marker = "CPU_PROBE_OK"
    else:
        code = "import torch; assert torch.cuda.is_available(); t=torch.randn(32,32,device='cuda',requires_grad=True); (t@t).square().mean().backward(); print('GPU_PROBE_OK',torch.cuda.get_device_name(),flush=True)"
        marker = "GPU_PROBE_OK"
    output = _exec(code, timeout=180)
    if marker not in output:
        raise RuntimeError("Accelerator forward/backward not verified: " + output[-500:])
    return output.strip()


def _worker(project: str, run: Path, reuse: bool) -> None:
    folder = _project(project)
    source, meta = _source(folder)
    accelerator = _norm_accel(meta["accelerator"])
    step = "init"
    with (run / "worker.log").open("a", buffering=1) as log:
        def mark(name: str, detail: str = "") -> None:
            nonlocal step
            step = name
            log.write(f"[{time.strftime('%H:%M:%S')}] step={name}" + (f" {detail}" if detail else "") + "\n")

        try:
            session = None
            if reuse:
                mark("adopt_session")
                try:
                    session = _session()
                except RuntimeError:
                    if _list_provider_assignments():
                        raise
            if session is None:
                mark("provision", f"accelerator={accelerator}")
                before_endpoints = {a.endpoint for a in _list_provider_assignments()}
                log.write(_provision_session(SESSION, accelerator, before_endpoints=before_endpoints))
                session = _session(SESSION)
            if session["accelerator"] != accelerator:
                raise RuntimeError(f"Live Colab accelerator ({session['accelerator']}) does not match project metadata ({accelerator})")
            mark("probe", f"endpoint={session['endpoint']} accelerator={accelerator}")
            probe = _probe(accelerator)
            log.write(probe + "\n")
            _save(run / "status.json", {"state": "staging", "accelerator": accelerator, "probe": probe, "started": time.time()})
            for item in meta.get("inputs", []):
                mark("stage", item)
                result = stage(project, item)
                log.write(f"Staged {item}: {result['files']} files, {result['bytes']} bytes\n")
            remote = f"{REMOTE_ROOT}/{project}/{run.name}"
            remote_source = f"{remote}/{source.name}"
            mark("upload_source", remote_source)
            _transfer(source, remote_source)
            mark("launch", remote)
            # Launch a detached subprocess; the wrapper owns result.json transitions atomically.
            result = _launch(remote, [remote_source], cwd="/content", log_name="train.log",
                             kernel_python=True)
            mark("running", f"pid={result['pid']}")
            _save(run / "status.json", {"state": "running", "accelerator": accelerator,
                                         "remote": remote, "pid": result["pid"], "started": time.time()})
        except Exception as exc:
            message = f"[{step}] {type(exc).__name__}: {str(exc)[-600:]}"
            log.write(message + "\n")
            _save(run / "status.json", {"state": "error", "step": step, "error": message, "finished": time.time()})


@app.tool()
def push(project: str, reuse: bool = True) -> dict:
    """Start an asynchronous run, optionally attaching to an existing named Colab VM."""
    folder = _project(project)
    source, meta = _source(folder)
    if (STATE / "active.json").exists():
        raise RuntimeError("Managed Colab run already active; retrieve checkpoints and cancel first")
    if not (Path.home() / ".config/colab-cli/token.json").is_file():
        raise RuntimeError("Authenticate first via official `colab --auth oauth2 sessions`")
    run = folder / "runs" / time.strftime("%Y%m%d-%H%M%S")
    run.mkdir(parents=True, exist_ok=False)
    _save(run / "status.json", {"state": "starting", "accelerator": meta["accelerator"], "source_sha256": _hash(source)})
    _save(STATE / "active.json", {"project": project, "run": str(run)})
    with (run / "worker.log").open("a") as log:
        subprocess.Popen([sys.executable, __file__, "worker", project, str(run), str(int(reuse))],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    return {"run": str(run), "state": "starting", "accelerator": meta["accelerator"]}


@app.tool()
def status(project: str) -> dict:
    """Read local status plus remote exit status when a managed process was started."""
    run = _latest(_project(project))
    if not run:
        return {"state": "not_started"}
    state = _load(run / "status.json")
    if state["state"] == "running":
        try:
            current = _job_status(state["remote"])
            if current["state"] != "running":
                state = {**state, **current}
                _save(run / "status.json", state)
        except Exception as exc:
            state["remote_status_unavailable"] = f"{type(exc).__name__}: {str(exc)[-250:]}"
    return state | {"run": str(run)}


@app.tool()
def logs(project: str, tail: int = 40) -> str:
    """Read recent persisted remote training output or staging diagnostics."""
    run = _latest(_project(project))
    if not run:
        return "No run"
    state = _load(run / "status.json")
    if state["state"] in ("running", "complete", "error") and "remote" in state:
        try:
            return _read_remote_tail(f"{state['remote']}/train.log", tail, missing_ok=True)
        except Exception:
            pass
    path = run / "worker.log"
    return "\n".join(path.read_text().splitlines()[-min(max(tail, 1), 500):]) if path.exists() else "No output yet"


@app.tool()
def wait(project: str, timeout: int = 300) -> dict:
    """Wait for completion; timeout or inaccessible remote never means success."""
    deadline = time.monotonic() + min(max(timeout, 1), 1800)
    while time.monotonic() < deadline:
        current = status(project)
        if current["state"] in ("complete", "error", "cancelled", "not_started"):
            return current
        time.sleep(10)
    return status(project) | {"wait_timeout": True}


@app.tool()
def pull(project: str, remote_path: str, local_name: str) -> dict:
    """Retrieve a remote checkpoint in bounded chunks and verify SHA256."""
    _project(project)
    active = _active()
    if active["project"] != project:
        raise ValueError("Active run belongs to another project")
    if local_name in ("", ".", "..") or Path(local_name).name != local_name:
        raise ValueError("local_name must be a basename")
    return _download(remote_path, Path(active["run"]) / local_name)


@app.tool()
def release(project: str) -> dict:
    """Release finished job ownership without stopping its Colab VM."""
    _project(project)
    active = _active()
    if active["project"] != project:
        raise ValueError("Managed run belongs to another project")
    current = status(project)
    if current["state"] not in ("complete", "error", "cancelled"):
        raise RuntimeError("Running job must finish or be cancelled first")
    (STATE / "active.json").unlink()
    return {"released": True, "session_still_running": True}


@app.tool()
def cancel(project: str) -> dict:
    """Stop Colab VM, losing any unpulled checkpoints."""
    _project(project)
    active = _active()
    if active["project"] != project:
        raise ValueError("Active run belongs to another project")
    _stop_heartbeat(SESSION)
    stopped_remote = True
    try:
        _cli(["stop", "-s", SESSION], timeout=120)
    except RuntimeError:
        stopped_remote = False
    (STATE / "active.json").unlink(missing_ok=True)
    run = Path(active["run"])
    previous = _load(run / "status.json")
    if previous["state"] not in ("complete", "error"):
        _save(run / "status.json", {**previous, "state": "cancelled", "finished": time.time()})
    return {"released": True, "stopped_remote": stopped_remote, "run": str(run)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(metavar="COMMAND")
    parser.set_defaults(handler=app.run)

    def command(name, handler, description):
        sub = commands.add_parser(name, help=description, description=description)
        sub.set_defaults(handler=handler)
        return sub

    command("serve", app.run, "Start the MCP server (default)")
    worker = command("worker", _worker, "Run the managed batch worker")
    worker.add_argument("project")
    worker.add_argument("run", type=Path)
    worker.add_argument("reuse", type=lambda value: bool(int(value)))
    hb = command("heartbeat", _heartbeat, "Internal job-scoped kernel keepalive loop")
    hb.add_argument("session")
    hb.add_argument("endpoint")
    for handler in (save, stage, push, status, logs, wait, pull, release, cancel):
        sub = command(handler.__name__, handler, handler.__doc__)
        if handler is stage:
            sub.add_argument("-s", "--session", default=None, metavar="NAME",
                             help="Target Colab session (defaults to managed session)")
            sub.add_argument("project", help="Project name, or workspace-relative input_path when omitted")
            sub.add_argument("input_path", nargs="?", default=None,
                             help="Workspace-relative file or directory to stage")
        else:
            sub.add_argument("project")
        if handler is push:
            sub.add_argument("reuse", nargs="?", default=True,
                             type=lambda value: value.lower() not in ("false", "0"))
        elif handler is logs:
            sub.add_argument("tail", nargs="?", type=int, default=40)
        elif handler is wait:
            sub.add_argument("timeout", nargs="?", type=int, default=300)
        elif handler is pull:
            sub.add_argument("remote_path")
            sub.add_argument("local_name")

    command("accelerators", list_accelerators, list_accelerators.__doc__)
    command("sessions", session_list, session_list.__doc__)
    for name, handler in (
        ("new", session_new), ("adopt", session_adopt), ("session-status", session_status),
        ("stop", session_stop), ("exec", session_exec), ("restart-kernel", session_restart_kernel),
        ("launch", session_launch), ("job-status", session_job_status),
        ("job-logs", session_job_logs), ("download", session_download),
    ):
        description = ("Read a short Python cell from stdin and run it in a named kernel"
                       if handler is session_exec else handler.__doc__)
        sub = command(name, handler, description)
        sub.add_argument("-s", "--session", required=True, metavar="NAME")
        if handler is session_new:
            sub.add_argument("--accelerator", type=str.upper, choices=ACCELERATORS, default="CPU")
            sub.add_argument("--high-mem", action="store_true",
                             help="Request High-RAM shape (supported on CPU/T4/G4/A100/H100; ignored on L4/V5E1/V6E1)")
        elif handler is session_adopt:
            sub.add_argument("endpoint", help="Unmanaged Colab assignment endpoint ID from `sessions`")
        elif handler is session_exec:
            sub.add_argument("--timeout", type=int, default=30,
                             help="Client wait in seconds; timing out does not stop the cell")
        elif handler is session_launch:
            sub.add_argument("--cwd", default="/content", help="Working directory on the Colab VM")
            sub.add_argument("--heartbeat", dest="heartbeat_seconds", type=int,
                             default=DEFAULT_HEARTBEAT_SECONDS,
                             help="Kernel keepalive interval in seconds while job runs (0 disables)")
            sub.add_argument("command", nargs=argparse.REMAINDER, metavar="PROGRAM [ARG ...]")
        elif handler in (session_job_status, session_job_logs):
            sub.add_argument("job_id")
            if handler is session_job_logs:
                sub.add_argument("-n", "--tail", type=int, default=40, metavar="N",
                                 help="Number of trailing lines to show (1..500, default 40)")
        elif handler is session_download:
            sub.add_argument("remote_path")
            sub.add_argument("local_path")

    unassign_cmd = command("unassign", session_unassign, session_unassign.__doc__)
    unassign_cmd.add_argument("endpoint", help="Colab assignment endpoint ID from `sessions`")

    values = vars(parser.parse_args())
    handler = values.pop("handler")
    if handler is stage and values["input_path"] is None:
        values["input_path"] = values["project"]
        values["project"] = ""
    elif handler is session_exec:
        if sys.stdin.isatty():
            parser.error("exec reads a Python cell from stdin; pipe or redirect it")
        values["code"] = sys.stdin.read()
    elif handler is session_launch:
        if values["command"][:1] == ["--"]:
            values["command"] = values["command"][1:]
        if not values["command"]:
            parser.error("launch requires a PROGRAM [ARG ...]")
    if handler is app.run:
        handler(**values)
        return
    try:
        output = handler(**values)
    except (RuntimeError, ValueError, FileNotFoundError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    if isinstance(output, str):
        print(output, end="" if output.endswith("\n") else "\n")
    elif output is not None:
        print(json.dumps(output))


if __name__ == "__main__":
    main()
