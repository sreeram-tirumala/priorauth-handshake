"""One case end to end across separate processes, with the stub model. Prints both audit logs.

    python scripts/demo_one_case.py [synthetic-pt-003]
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

from chaos.cluster import LocalCluster  # noqa: E402


def main() -> int:
    patient = sys.argv[1] if len(sys.argv) > 1 else "synthetic-pt-003"
    case_id = "demo-1"
    with tempfile.TemporaryDirectory() as tmp, LocalCluster(Path(tmp)) as cluster:
        p, q = cluster.urls["provider"], cluster.urls["payer"]
        httpx.post(f"{p}/cases", json={"case_id": case_id, "patient_id": patient}).raise_for_status()
        terminal = {"APPROVED", "DENIED", "ESCALATED"}
        for _ in range(100):
            time.sleep(0.2)
            views = [httpx.get(f"{u}/cases/{case_id}") for u in (p, q)]
            if all(r.status_code == 200 and r.json()["state"] in terminal for r in views):
                break
        else:
            print("case did not finish", file=sys.stderr)
            return 1
        for name, url in (("provider", p), ("payer", q)):
            print(f"\n== {name} audit log ==")
            for row in httpx.get(f"{url}/cases/{case_id}/audit").json():
                print(f"  {row['at']}  {row['event']:<13} -> {row['to_state']:<13} {row['auth_number'] or ''}")
        hashes = [httpx.get(f"{u}/cases/{case_id}/hash").json()["hash"] for u in (p, q)]
        print(f"\nstate hashes equal: {hashes[0] == hashes[1]}  ({hashes[0][:16]})")
        return 0 if hashes[0] == hashes[1] else 1


if __name__ == "__main__":
    raise SystemExit(main())
