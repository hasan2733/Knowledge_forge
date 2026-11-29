"""Measure KnowledgeForge retrieval against a JSONL set of known matches."""
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path

from knowledge_forge.knowledge_base import KnowledgeBase, get_knowledge_base


@dataclass(frozen=True)
class Case:
    question: str
    expected_source: str | None
    expected_chunk_id: str | None


def load_cases(path: Path) -> list[Case]:
    cases = []
    with path.open(encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"line {line_number}: invalid JSON ({exc.msg})") from exc
            if not isinstance(row, dict):
                raise ValueError(f"line {line_number}: expected a JSON object")
            question = row.get("question")
            expected_source = row.get("expected_source")
            expected_chunk_id = row.get("expected_chunk_id")
            if not isinstance(question, str) or not question.strip():
                raise ValueError(f"line {line_number}: question must be a non-empty string")
            for name, value in (("expected_source", expected_source), ("expected_chunk_id", expected_chunk_id)):
                if name in row and (not isinstance(value, str) or not value.strip()):
                    raise ValueError(f"line {line_number}: {name} must be a non-empty string")
            if expected_source is None and expected_chunk_id is None:
                raise ValueError(f"line {line_number}: supply expected_source or expected_chunk_id")
            cases.append(Case(question, expected_source, expected_chunk_id))
    if not cases:
        raise ValueError("no evaluation cases found")
    return cases


def evaluate(kb: KnowledgeBase, cases: list[Case], k: int) -> dict[str, float | int]:
    hits = 0
    reciprocal_rank = 0.0
    for case in cases:
        for rank, hit in enumerate(kb.hybrid_search(case.question, k=k), start=1):
            if case.expected_source is not None and hit["source"] != case.expected_source:
                continue
            if case.expected_chunk_id is not None and hit["id"] != case.expected_chunk_id:
                continue
            hits += 1
            reciprocal_rank += 1 / rank
            break
    return {"cases": len(cases), "k": k, "recall_at_k": hits / len(cases), "mrr_at_k": reciprocal_rank / len(cases)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path, help="JSONL file with questions and expected matches")
    parser.add_argument("--k", type=int, default=5, help="maximum number of retrieved chunks per question")
    args = parser.parse_args(argv)
    if args.k < 1:
        parser.error("--k must be a positive integer")
    try:
        cases = load_cases(args.cases)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(evaluate(get_knowledge_base(), cases, args.k)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
