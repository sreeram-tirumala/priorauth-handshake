"""The deploy scripts are only ever dry-run here."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = [ROOT / "scripts/deploy_ec2.sh", ROOT / "scripts/deploy_ec2_push.sh", ROOT / "deploy/user-data.sh"]


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_shell_syntax(script):
    subprocess.run(["bash", "-n", str(script)], check=True)


def dry_run(tmp_path, *args: str) -> subprocess.CompletedProcess:
    """Run with an `aws` on PATH that leaves a marker if anything calls it."""
    fake = tmp_path / "aws"
    fake.write_text(f"#!/bin/sh\ntouch {tmp_path}/aws-was-called\nexit 1\n")
    fake.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "AWS_REGION": "xx-test-1",
        "BEDROCK_MODEL_ID": "test.model-1",
    }
    result = subprocess.run(["bash", *args], env=env, capture_output=True, text=True, cwd=ROOT)
    assert not (tmp_path / "aws-was-called").exists(), "a dry run called aws"
    return result


def test_dry_run_prints_commands_and_calls_nothing(tmp_path):
    out = dry_run(tmp_path, "scripts/deploy_ec2.sh", "203.0.113.7/32")
    assert out.returncode == 0, out.stderr
    for expected in ("DRY RUN", "create-role", "put-role-policy", "run-instances", "HttpPutResponseHopLimit=2"):
        assert expected in out.stdout
    assert "arn:aws:bedrock:xx-test-1::foundation-model/test.model-1" in out.stdout.replace("\\", "")
    push = dry_run(tmp_path, "scripts/deploy_ec2_push.sh", "i-0abc")
    assert push.returncode == 0 and "DRY RUN" in push.stdout


@pytest.mark.parametrize("args", [[], ["0.0.0.0/0"]])
def test_needs_a_narrow_ssh_range(tmp_path, args):
    assert dry_run(tmp_path, "scripts/deploy_ec2.sh", *args).returncode != 0


def test_policy_allows_one_action_on_one_resource():
    policy = json.loads((ROOT / "deploy/bedrock-invoke-policy.json").read_text())
    [statement] = policy["Statement"]
    assert statement["Action"] == "bedrock:InvokeModel"
    assert isinstance(statement["Resource"], str) and "*" not in statement["Resource"]
