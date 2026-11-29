import json
from pathlib import Path

import pytest

from scripts.eval_retrieval import load_cases, main

FIXTURE = Path(__file__).parent / "data" / "retrieval_cases.jsonl"


def test_retrieval_cli_uses_configured_store_offline(kb, capsys):
    kb.add_chunks(["alpha alpha"], "alpha-guide", "text")
    kb.add_chunks(["beta beta"], "beta-guide", "text")
    assert main([str(FIXTURE), "--k", "2"]) == 0

    result = json.loads(capsys.readouterr().out)
    assert result == {"cases": 3, "k": 2, "recall_at_k": pytest.approx(2 / 3), "mrr_at_k": pytest.approx(0.5)}


def test_expected_chunk_id_is_matched_exactly(kb, tmp_path, capsys):
    kb.add_chunks(["alpha alpha"], "alpha-guide", "text")
    actual_id = kb.list_chunks()[0]["id"]
    cases = [
        {"question": "alpha", "expected_chunk_id": actual_id},
        {"question": "alpha", "expected_source": "other-guide", "expected_chunk_id": actual_id},
    ]
    path = tmp_path / "cases.jsonl"
    path.write_text("\n".join(map(json.dumps, cases)), encoding="utf-8")
    assert main([str(path), "--k", "1"]) == 0
    assert json.loads(capsys.readouterr().out) == {"cases": 2, "k": 1, "recall_at_k": 0.5, "mrr_at_k": 0.5}


@pytest.mark.parametrize(
    "contents",
    ["not json", '{"question":"alpha"}', '{"question":" ","expected_source":"alpha-guide"}'],
)
def test_invalid_case_reports_its_line(tmp_path, contents):
    path = tmp_path / "invalid.jsonl"
    path.write_text("\n" + contents, encoding="utf-8")
    with pytest.raises(ValueError, match=r"line 2"):
        load_cases(path)
