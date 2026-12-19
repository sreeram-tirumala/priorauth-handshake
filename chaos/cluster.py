"""Run proxy + provider + payer as three local processes, restarting agents that die.

The lightweight equivalent of `docker compose up` with a restart policy: a
crashed agent (kill -9) comes back with the same database file.
"""

from __future__ import annotations

import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LocalCluster:
    def __init__(self, workdir: Path, env: dict[str, str] | None = None):
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        ports = {name: free_port() for name in ("proxy", "provider", "payer")}
        self.urls = {name: f"http://127.0.0.1:{p}" for name, p in ports.items()}
        self.ports = ports
        self.restarts = {"provider": 0, "payer": 0}
        base = {
            **os.environ,
            # Throwaway per-run HMAC keys, never written to disk.
            "PROVIDER_PARTNER_KEY": secrets.token_hex(32),
            "PAYER_PARTNER_KEY": secrets.token_hex(32),
            "PROVIDER_URL": self.urls["provider"],
            "PAYER_URL": self.urls["payer"],
            "LLM_BACKEND": "stub",
            **(env or {}),
        }
        self.envs = {
            "proxy": base,
            "provider": {**base, "PEER_URL": f"{self.urls['proxy']}/payer", "DB_PATH": str(self.db("provider"))},
            "payer": {**base, "PEER_URL": f"{self.urls['proxy']}/provider", "DB_PATH": str(self.db("payer"))},
        }
        self.procs: dict[str, subprocess.Popen] = {}
        self._stop = threading.Event()
        self._supervisor = threading.Thread(target=self._supervise, daemon=True)

    def db(self, role: str) -> Path:
        return self.workdir / f"{role}.db"

    def _spawn(self, name: str) -> None:
        app = {
            "proxy": ["chaos.proxy:app"],
            "provider": ["agents.provider.app:create_app", "--factory"],
            "payer": ["agents.payer.app:create_app", "--factory"],
        }[name]
        with open(self.workdir / f"{name}.log", "ab") as out:
            self.procs[name] = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", *app, "--host", "127.0.0.1", "--port", str(self.ports[name]),
                 "--log-level", "warning", "--no-access-log"],
                cwd=ROOT, env=self.envs[name], stdout=out, stderr=subprocess.STDOUT,
            )

    def wait_healthy(self, name: str, timeout: float = 30.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                if httpx.get(f"{self.urls[name]}/health", timeout=1.0).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        raise RuntimeError(f"{name} did not become healthy; see {self.workdir / (name + '.log')}")

    def _supervise(self) -> None:
        while not self._stop.is_set():
            for role in self.restarts:
                if self.procs[role].poll() is not None and not self._stop.is_set():
                    self.restarts[role] += 1
                    self._spawn(role)
            self._stop.wait(0.2)

    def __enter__(self) -> LocalCluster:
        try:
            for name in ("proxy", "provider", "payer"):
                self._spawn(name)
            for name in self.procs:
                self.wait_healthy(name)
        except BaseException:
            self.__exit__()
            raise
        self._supervisor.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        if self._supervisor.is_alive():
            self._supervisor.join(timeout=5)
        for p in self.procs.values():  # only processes this object started
            p.terminate()
        for p in self.procs.values():
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
