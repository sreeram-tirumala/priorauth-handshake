"""The write-up must not drift from the repo."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

from chaos import runner
from scripts import make_benchmark
from scripts.make_benchmark import ROOT, embed

DOCS = [ROOT / "README.md", ROOT / "docs/DESIGN.md", ROOT / "docs/DEMO.md"]
PATH_RE = re.compile(r"`((?:agents|chaos|contracts|data|deploy|docs|llm|protocol|results|scripts|tests)/[^`\s*<>{]*)`")
LINK_RE = re.compile(r"\]\((?!https?:|#)([^)#\s]+)")
OUTPUT_ONLY = "results/tmp/"  # gitignored run output: named as a destination, absent on a fresh clone


def test_readme_table_is_the_generated_report():
    readme = (ROOT / "README.md").read_text()
    report = (ROOT / "results/benchmark.md").read_text()
    assert embed(readme, report) == readme, "run scripts/make_benchmark.py"
    assert embed(embed(readme, report), report) == readme


def test_generator_writes_report_and_readme_but_not_runs_csv(tmp_path, monkeypatch):
    (tmp_path / "results").mkdir()
    for name in ("README.md", "results/runs.csv"):
        (tmp_path / name).write_bytes((ROOT / name).read_bytes())
    monkeypatch.setattr(make_benchmark, "ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["make_benchmark.py"])
    make_benchmark.main()
    assert (tmp_path / "results/runs.csv").read_bytes() == (ROOT / "results/runs.csv").read_bytes()
    assert (tmp_path / "README.md").read_text() == (ROOT / "README.md").read_text()
    assert (tmp_path / "results/benchmark.md").read_text() == (ROOT / "results/benchmark.md").read_text()


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: p.name)
def test_links_and_paths_exist(doc: Path):
    text = doc.read_text()
    missing = [t for t in LINK_RE.findall(text) if not (doc.parent / t).exists()]
    missing += [p for p in PATH_RE.findall(text) if not p.startswith(OUTPUT_ONLY) and not (ROOT / p).exists()]
    assert missing == []


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: p.name)
def test_runner_commands_parse(doc: Path, monkeypatch):
    seen = []
    monkeypatch.setattr(runner, "run", lambda **kw: (seen.append(kw) or {}, []))
    commands = re.findall(r"^python chaos/runner\.py (.+)$", doc.read_text().replace("\\\n", " "), re.MULTILINE)
    for command in commands:
        runner.main(shlex.split(command, comments=True))
    assert len(seen) == len(commands)
    assert all(kw["llm"] == "stub" for kw in seen)
    assert all(kw["results_dir"] != ROOT / "results" for kw in seen), "docs must not add rows to runs.csv"
