"""The claims checker must not let a published headline number drop out of the gate."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_claims", ROOT / "scripts" / "check_claims.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_claims"] = module
    spec.loader.exec_module(module)
    return module


cc = _load()
pytest.importorskip("yaml")


@pytest.fixture(scope="module")
def ledger() -> dict:
    return cc.load_ledger(cc.LEDGER)


def _claim(**overrides: object) -> dict:
    base = {
        "id": "c",
        "statement": "s",
        "value": "40 of 45 cases",
        "match": ["40 of 45 cases"],
        "command": "true",
        "date": "2026-12-04",
        "status": "verified",
        "scope": "s",
    }
    return {**base, **overrides}


def test_phrase_headline_is_published_even_though_the_scanner_never_emits_it() -> None:
    text = "Its outcome matches the label on 40 of 45 cases; the rest are gaps."
    tokens = {t for t, _n, _l in cc.extract_tokens(text)}
    assert "40 of 45 cases" not in tokens
    assert cc.is_published(_claim(), tokens, text)


def test_unpublished_headline_fails_instead_of_skipping(tmp_path: Path, monkeypatch) -> None:
    doc = tmp_path / "README.md"
    doc.write_text("Nothing about the corpus here.\n", encoding="utf-8")
    monkeypatch.setattr(cc, "ROOT", tmp_path)
    ledger = {"docs_scanned": ["README.md"]}
    problems = cc.check_headlines([_claim(headline=True)], ledger)
    assert [p.level for p in problems] == ["FAIL"]
    assert "headline" in problems[0].message
    # A claim that is not a headline is still allowed to be unpublished.
    assert cc.check_headlines([_claim()], ledger) == []


def test_every_headline_claim_in_the_ledger_is_published(ledger: dict) -> None:
    _problems, claims = cc.validate_claims(ledger)
    assert any(c.get("headline") for c in claims), "no headline claims registered"
    assert cc.check_headlines(claims, ledger) == []


def test_every_bold_results_cell_matches_a_ledger_token(ledger: dict) -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    start = readme.index("## Results")
    section = readme[start : readme.index("\n## ", start + 1)]
    rows = [line for line in section.splitlines() if line.startswith("|") and "**" in line]
    assert len(rows) >= 5
    known = {cc.normalise(t) for claim in ledger["claims"] for t in claim["match"]}
    unmatched = [
        bold
        for row in rows
        for bold in re.findall(r"\*\*(.+?)\*\*", row)
        if cc.normalise(bold) not in known
    ]
    assert unmatched == []


def test_outcome_counts_add_up_to_collected_in_the_ledger(ledger: dict) -> None:
    _problems, claims = cc.validate_claims(ledger)
    assert ledger["sums"], "the ledger must register the passed + skipped + xfailed = collected sum"
    assert cc.check_sums(ledger, claims) == []


def test_sum_mismatch_fails() -> None:
    claims = [
        _claim(id="total", value="1190"),
        _claim(id="a", value="1152 passed"),
        _claim(id="b", value="32 skipped"),
        _claim(id="c", value="5 xfailed"),
    ]
    ledger = {"sums": [{"id": "t", "total": "total", "parts": ["a", "b", "c"]}]}
    problems = cc.check_sums(ledger, claims)
    assert [p.level for p in problems] == ["FAIL"]
    assert "1152" in problems[0].message
    ledger_ok = {"sums": [{"id": "t", "total": "total", "parts": ["a", "b", "c", "d"]}]}
    assert cc.check_sums(ledger_ok, claims)[0].message.startswith("unknown claim id")


def test_leading_int_ignores_decimals_and_commas() -> None:
    assert cc.leading_int("1,154 passed") == 1154
    assert cc.leading_int("88.46%") is None
    assert cc.leading_int("n/a") is None


def test_comma_separated_number_does_not_match_a_different_number() -> None:
    assert not cc.contains_value("5,8", "58 passed")
    assert not cc.contains_value("58", "5,8 passed")
    assert cc.contains_value("5,8", "scores 5,8 here")


def test_thousands_separators_still_match() -> None:
    assert cc.contains_value("1,154", "1154 passed")
    assert cc.contains_value("1154", "1,154 passed")
    assert not cc.contains_value("1,154", "11,154 passed")


def test_url_only_contains_claim_is_reported_not_a_keyerror() -> None:
    claim = _claim(artifact_check="contains", url="https://example.com/x")
    problems, valid = cc.validate_claims({"claims": [claim]})
    assert any("needs an `artifact` file" in p.message for p in problems)
    assert cc.check_artifacts(valid) == []


def test_the_smoke_check_date_is_the_date_of_the_committed_report(ledger: dict) -> None:
    root = Path(__file__).resolve().parents[1]
    report = (root / "evals/RESULTS.md").read_text()
    ran = re.search(r"^Last run: (\d{4}-\d{2}-\d{2})", report, re.M)
    assert ran is not None
    claim = next(c for c in ledger["claims"] if c["id"] == "recovery-quality-evals")
    assert claim["date"] == ran[1]
    for page in ("README.md", "docs/EVIDENCE.md"):
        row = next(x for x in (root / page).read_text().splitlines() if "**10/10**" in x)
        assert ran[1] in row, page
