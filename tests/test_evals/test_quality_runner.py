"""The quality eval runner only writes a file when asked (W5.5)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from evals.quality import runner

RESULTS = Path(runner.__file__).resolve().parent.parent / "RESULTS.md"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _without_run_stamp(path: Path) -> list[str]:
    """The file's lines minus the 'Last run:' timestamp, the only run-dependent line."""
    return [line for line in path.read_text().splitlines() if not line.startswith("Last run:")]


@pytest.mark.asyncio
async def test_default_run_prints_results_and_leaves_results_md_unchanged(monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    before = _digest(RESULTS)

    code = await runner.main([])

    assert code == 0
    assert _digest(RESULTS) == before
    out = capsys.readouterr().out
    assert "# Quality Eval Results" in out
    assert "Results written to" not in out


@pytest.mark.asyncio
async def test_write_results_writes_the_given_path(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    before = _digest(RESULTS)
    target = tmp_path / "results.md"

    code = await runner.main(["--write-results", str(target)])

    assert code == 0
    assert target.read_text().startswith("# Quality Eval Results")
    assert _digest(RESULTS) == before
    assert f"Results written to {target}" in capsys.readouterr().out
    # Drift guard: the committed artifact must be what the runner produces today.
    assert _without_run_stamp(target) == _without_run_stamp(RESULTS), (
        "evals/RESULTS.md is out of date with the runner output. Regenerate it with "
        "`uv run python evals/quality/runner.py --write-results` and commit the file."
    )


def test_write_results_without_a_path_defaults_to_results_md():
    args = runner.build_parser().parse_args(["--write-results"])
    assert args.write_results == runner.DEFAULT_RESULTS_PATH
    assert runner.build_parser().parse_args([]).write_results is None


def test_results_say_that_no_model_was_called():
    """The report is titled as an eval, so it must say what kind of result it holds."""
    text = RESULTS.read_text()
    assert "No model is called" in text.split("## Summary")[0]
    # With the judge on, a model is called, so the same sentence would be false.
    assert "No model is called" not in runner._render_results([], use_judge=True)


@pytest.mark.parametrize("name", ["docs/EVIDENCE.md", "examples/README.md", "docs/claims.yaml"])
def test_docs_call_the_model_free_checks_checks(name):
    """Both runners test fixed code paths with stubs: unit-style checks, not evals."""
    text = (RESULTS.parents[1] / name).read_text().lower()
    for phrase in ("routing evals**", "### quality evals", "eval suite", "routing evals run"):
        assert phrase not in text
