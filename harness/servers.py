"""Start/stop the StudyFlow backend and frontend with given experiment switches.

Used by `evaluate.py --manage-servers` so Stage 2 can walk through every
(variant, fault) pair without restarting terminals by hand. Environment variables
are read only at server start, which is why each pair needs a fresh start.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
import urllib.request
from urllib.parse import urlparse
from pathlib import Path
from typing import Any, Dict, List, Optional

NPM = "npm.cmd" if os.name == "nt" else "npm"


def _get(url: str, timeout: float = 3.0) -> Optional[str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:  # noqa: S310 - local URL
            return r.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return None


def port_in_use(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def listening_pids(port: int) -> List[int]:
    """PIDs listening on a local port (Windows netstat, else lsof)."""
    pids = set()
    if os.name == "nt":
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True,
                             errors="replace").stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[3] == "LISTENING" and parts[1].endswith(f":{port}"):
                pids.add(int(parts[4]))
    else:
        out = subprocess.run(["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"], capture_output=True,
                             text=True).stdout
        pids.update(int(p) for p in out.split() if p.isdigit())
    return sorted(pids)


def kill_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except ProcessLookupError:
            pass


def frontend_switches(base_url: str) -> Dict[str, Optional[str]]:
    """Read the Vite env the running frontend was started with.

    Vite dev inlines `import.meta.env` into served modules, so the transformed
    experiment module reveals VITE_STUDYFLOW_VARIANT / VITE_STUDYFLOW_FAULT."""
    src = _get(base_url.rstrip("/") + "/src/research/experiment.ts") or ""
    out: Dict[str, Optional[str]] = {}
    for key in ("VITE_STUDYFLOW_VARIANT", "VITE_STUDYFLOW_FAULT"):
        m = re.search(r'"%s"\s*:\s*"([^"]*)"' % key, src)
        out[key] = m.group(1) if m else None
    return out


class AppServers:
    """Backend (:3000) + frontend (:5173) started with one (variant, fault) pair."""

    def __init__(self, root: Path, variant: str, fault: Optional[str], reach_log: Optional[Path],
                 log_dir: Path, api_url: str = "http://localhost:3000",
                 base_url: str = "http://localhost:5173") -> None:
        self.root, self.variant, self.fault = root, variant, fault
        self.reach_log, self.log_dir = reach_log, log_dir
        self.api_url, self.base_url = api_url.rstrip("/"), base_url.rstrip("/")
        self.procs: List[subprocess.Popen] = []
        self._logs: List[Any] = []

    def _spawn(self, name: str, cwd: Path, extra_env: Dict[str, str]) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log = (self.log_dir / f"server-{name}-{self.variant}-{self.fault or 'none'}.log").open("w", encoding="utf-8")
        self._logs.append(log)
        kwargs: Dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        else:
            kwargs["start_new_session"] = True
        env = dict(os.environ, **extra_env)
        self.procs.append(subprocess.Popen([NPM, "run", "dev"], cwd=str(cwd), env=env, stdout=log,
                                           stderr=subprocess.STDOUT, **kwargs))

    def start(self, timeout_s: float = 90.0) -> Dict[str, Any]:
        fault = self.fault or "none"
        backend_env = {"STUDYFLOW_RESEARCH_API": "1", "STUDYFLOW_VARIANT": self.variant, "STUDYFLOW_FAULT": fault}
        if self.reach_log:
            self.reach_log.parent.mkdir(parents=True, exist_ok=True)
            backend_env["STUDYFLOW_REACH_LOG"] = str(self.reach_log.resolve())
        self._spawn("backend", self.root / "backend", backend_env)
        self._spawn("frontend", self.root / "frontend",
                    {"VITE_STUDYFLOW_VARIANT": self.variant, "VITE_STUDYFLOW_FAULT": fault})
        deadline = time.time() + timeout_s
        info = None
        while time.time() < deadline:
            raw = _get(self.api_url + "/api/__research/info")
            info = json.loads(raw) if raw else None
            if info and _get(self.base_url + "/") is not None:
                fe = frontend_switches(self.base_url)
                if fe.get("VITE_STUDYFLOW_VARIANT") is not None:
                    return {"backend": info, "frontend": fe}
            if any(p.poll() is not None for p in self.procs):
                break
            time.sleep(1.0)
        self.stop()
        raise SystemExit(f"servers did not come up for variant={self.variant} fault={fault}; "
                         f"see logs in {self.log_dir}")

    def stop(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                kill_tree(p.pid)
        for p in self.procs:
            try:
                p.wait(timeout=15)
            except Exception:  # noqa: BLE001
                pass
        for log in self._logs:
            log.close()
        self.procs, self._logs = [], []
        # tsx watch / vite may leave a child bound to the port for a moment
        ports = [urlparse(u).port or 80 for u in (self.api_url, self.base_url)]
        for _ in range(20):
            if not any(port_in_use(pt) for pt in ports):
                break
            time.sleep(0.5)

    def __enter__(self) -> "AppServers":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()
