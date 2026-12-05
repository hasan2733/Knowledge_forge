"""Proactive tutor: prerequisite graph, learner model and the "what to study next" planner.

A chatbot waits for a question. This module does the opposite: it decides the next short
study block from three things.

* **Prerequisites**: which concept in the knowledge graph should come before which. The model
  proposes them; edge labels and a cycle-free topological order back them up when it can't.
* **Learner model**: per-concept mastery from Bayesian Knowledge Tracing, plus an SM-2 review
  schedule and a short log of mistakes. Stored as one JSON file per learner under ``DATA_DIR``.
* **Planner**: due reviews first, then gaps under concepts the learner keeps missing, then the
  next concepts whose prerequisites are in place, capped by a time budget.

Lessons are grounded in retrieved passages and kept short on purpose (goal, a short
explanation, an example, two or three questions). Longer text is only sent when asked for.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections import defaultdict

from knowledge_forge import studio
from knowledge_forge.config import get_settings
from knowledge_forge.errors import NotFoundError, ValidationError
from knowledge_forge.graph import norm_name
from knowledge_forge.knowledge_base import tokenize
from knowledge_forge.prompts import neutralize

DAY = 86_400.0
MASTERED = 0.85
READY = 0.6  # a prerequisite at or above this no longer blocks what depends on it
MAX_CONCEPTS = 40
MAX_ITEMS = 5
MODES = ("first_principles", "review", "socratic")
MINUTES = {"review": 5, "remediate": 8, "learn": 10}

# Bayesian Knowledge Tracing parameters (Corbett & Anderson). Guess depends on question type.
P_INIT, P_TRANSIT, P_SLIP = 0.2, 0.15, 0.1
P_GUESS = {"mcq": 0.25, "recall": 0.05}

_LEARNER_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_store_lock = threading.Lock()
_prereq_cache: dict = {}
_prereq_lock = threading.Lock()


# ─── Prerequisites ──────────────────────────────────────────────────────────
def concepts_of(graph: dict, limit: int = MAX_CONCEPTS) -> list[dict]:
    """Teachable nodes: everything except bare dates, most important first."""
    return [n for n in graph["nodes"] if n["type"] != "Date"][:limit]


# Edge labels that say "B must be understood first". A forward match means the target comes
# first (A requires B); a reverse match means the source comes first (A enables B).
_NEEDS_TARGET = re.compile(r"\b(requires?|depends? on|builds? on|based on|uses?|extends?|is an?|type of|kind of|"
                           r"part of|derived from|needs?|relies on|consists of|made of)\b", re.I)
_NEEDS_SOURCE = re.compile(r"\b(enables?|leads? to|used (by|in|for)|prerequisite (for|of)|underlies|"
                           r"generali[sz]es to|precedes|causes?|produces?)\b", re.I)


def heuristic_prereqs(graph: dict, ids: set[str]) -> dict[str, set[str]]:
    req: dict[str, set[str]] = defaultdict(set)
    for e in graph["edges"]:
        a, b = e["source"], e["target"]
        if a not in ids or b not in ids:
            continue
        if _NEEDS_SOURCE.search(e["label"]):
            req[b].add(a)
        elif _NEEDS_TARGET.search(e["label"]):
            req[a].add(b)
    return req


def prereq_prompt(concepts: list[dict]) -> str:
    lines = "\n".join(f"- {c['name']}: {c['description'] or '(no description)'}" for c in concepts)
    return (
        "You are designing a study path. For each concept below, list the other concepts from the SAME list "
        "a learner should understand first. Only list direct prerequisites, only use names from the list, "
        "and leave the list empty when nothing is needed. Return ONLY JSON: "
        '{"prerequisites": [{"concept": name, "requires": [names]}]}.\n\n'
        f"Concepts:\n{lines}"
    )


def validate_prereqs(data, concepts: list[dict]) -> dict[str, set[str]] | None:
    if not isinstance(data, dict) or not isinstance(data.get("prerequisites"), list):
        return None
    lookup = {}
    for c in concepts:
        for name in [c["name"], *c.get("aliases", [])]:
            lookup.setdefault(norm_name(name), c["id"])
    req: dict[str, set[str]] = defaultdict(set)
    for item in data["prerequisites"]:
        if not isinstance(item, dict):
            continue
        cid = lookup.get(norm_name(studio.text_field(item.get("concept"), 80)))
        needs = item.get("requires") if isinstance(item.get("requires"), list) else []
        for name in needs:
            pid = lookup.get(norm_name(studio.text_field(name, 80)))
            if cid and pid and pid != cid:
                req[cid].add(pid)
    return req if any(req.values()) else None


def topo_order(ids: list[str], req: dict[str, set[str]], weight: dict[str, float]) -> tuple[list[str], dict]:
    """Prerequisites before dependents, heavier concepts first among equals.

    Cycles are broken by dropping the edge that closes them, so the result is always a valid
    order and ``req`` is returned cycle-free.
    """
    clean: dict[str, set[str]] = {i: set() for i in ids}
    state: dict[str, int] = {}

    def visit(node):
        state[node] = 1
        for p in sorted(req.get(node, ()), key=lambda x: -weight.get(x, 0)):
            if p not in clean:
                continue
            if state.get(p) == 1:  # back edge: this prerequisite would close a cycle
                continue
            clean[node].add(p)
            if p not in state:
                visit(p)
        state[node] = 2

    for i in sorted(ids, key=lambda x: -weight.get(x, 0)):
        if i not in state:
            visit(i)
    order, placed = [], set()
    remaining = sorted(ids, key=lambda x: -weight.get(x, 0))
    while remaining:
        ready = [i for i in remaining if clean[i] <= placed]
        nxt = ready[0] if ready else remaining[0]
        order.append(nxt)
        placed.add(nxt)
        remaining.remove(nxt)
    return order, clean


def study_path(graph: dict) -> dict:
    """Concepts, cycle-free prerequisites and a study order. Cached per graph."""
    concepts = concepts_of(graph)
    edges = sorted((e["source"], e["target"], e["label"]) for e in graph["edges"])
    key = [c["id"] for c in concepts] + [list(e) for e in edges]
    digest = hashlib.sha1(json.dumps(key).encode()).hexdigest()
    with _prereq_lock:
        if digest in _prereq_cache:
            return _prereq_cache[digest]
    ids = {c["id"] for c in concepts}
    req = None
    fallback = False
    if len(concepts) > 1:
        req = studio.llm_json(prereq_prompt(concepts), lambda d: validate_prereqs(d, concepts),
                              '{"prerequisites": [{"concept": str, "requires": [str]}]}')
    if req is None:
        fallback = True
        req = heuristic_prereqs(graph, ids)
    weight = {c["id"]: c.get("importance", 0) for c in concepts}
    order, clean = topo_order([c["id"] for c in concepts], req, weight)
    result = {"concepts": {c["id"]: c for c in concepts}, "order": order,
              "requires": {k: sorted(v) for k, v in clean.items()}, "fallback": fallback}
    with _prereq_lock:
        if len(_prereq_cache) > 16:
            _prereq_cache.clear()
        _prereq_cache[digest] = result
    return result


def dependents(path: dict, cid: str) -> list[str]:
    return [k for k, v in path["requires"].items() if cid in v]


# ─── Learner model ──────────────────────────────────────────────────────────
def check_learner_id(value) -> str:
    if not isinstance(value, str) or not _LEARNER_RE.match(value):
        raise ValidationError("A learner id (8–64 letters, digits, '-' or '_') is required.")
    return value


def _path(learner: str) -> str:
    return os.path.join(get_settings().data_dir, "learners", f"{learner}.json")


def load_learner(learner: str) -> dict:
    p = _path(check_learner_id(learner))
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("concepts"), dict):
            data.setdefault("mistakes", [])
            data.setdefault("days", [])
            return data
    except (OSError, ValueError):
        pass
    return {"concepts": {}, "mistakes": [], "days": []}


def save_learner(learner: str, data: dict) -> None:
    p = _path(check_learner_id(learner))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = f"{p}.tmp"
    with _store_lock:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, p)


def reset_learner(learner: str) -> None:
    try:
        os.remove(_path(check_learner_id(learner)))
    except FileNotFoundError:
        pass


def concept_state(data: dict, cid: str) -> dict:
    return data["concepts"].setdefault(cid, {"p": P_INIT, "attempts": 0, "correct": 0, "reps": 0,
                                             "interval": 0.0, "ease": 2.5, "due": None, "last": None})


def mastery(data: dict, cid: str) -> float:
    s = data["concepts"].get(cid)
    return s["p"] if s else 0.0


def bkt_update(p: float, correct: bool, kind: str = "mcq") -> float:
    guess = P_GUESS.get(kind, 0.15)
    if correct:
        post = p * (1 - P_SLIP) / (p * (1 - P_SLIP) + (1 - p) * guess)
    else:
        post = p * P_SLIP / (p * P_SLIP + (1 - p) * (1 - guess))
    return round(min(0.999, max(0.001, post + (1 - post) * P_TRANSIT)), 4)


def record_answer(data: dict, cid: str, correct: bool, kind: str, question: str = "", given: str = "",
                  now: float | None = None) -> dict:
    now = now or time.time()
    s = concept_state(data, cid)
    s["p"] = bkt_update(s["p"], correct, kind)
    s["attempts"] += 1
    s["correct"] += int(correct)
    s["last"] = now
    if not correct:
        data["mistakes"] = (data["mistakes"] + [{"concept": cid, "question": question[:300], "given": given[:300],
                                                 "at": now}])[-50:]
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if day not in data["days"]:
        data["days"] = (data["days"] + [day])[-400:]
    return s


def schedule(data: dict, cid: str, score: float, now: float | None = None) -> dict:
    """SM-2 on the fraction of a block's questions answered correctly (0–1)."""
    now = now or time.time()
    s = concept_state(data, cid)
    q = max(0, min(5, round(score * 5)))
    if q < 3:
        s["reps"], s["interval"] = 0, 1.0
    else:
        s["reps"] += 1
        s["interval"] = 1.0 if s["reps"] == 1 else 6.0 if s["reps"] == 2 else round(s["interval"] * s["ease"], 2)
    s["ease"] = round(max(1.3, s["ease"] + 0.1 - (5 - q) * (0.08 + (5 - q) * 0.02)), 3)
    s["due"] = now + s["interval"] * DAY
    return s


def streak(days: list[str], now: float | None = None) -> int:
    now = now or time.time()
    have, n = set(days), 0
    while time.strftime("%Y-%m-%d", time.gmtime(now - n * DAY)) in have:
        n += 1
    return n


# ─── Planner ────────────────────────────────────────────────────────────────
def _ago(ts: float, now: float) -> str:
    d = int((now - ts) // DAY)
    return "today" if d <= 0 else "yesterday" if d == 1 else f"{d} days ago"


def plan_block(path: dict, data: dict, minutes: int = 30, now: float | None = None) -> list[dict]:
    """The next study block: due reviews, then gaps, then new concepts that are ready."""
    now = now or time.time()
    names = {cid: c["name"] for cid, c in path["concepts"].items()}
    req = path["requires"]
    rank = {cid: i for i, cid in enumerate(path["order"])}
    items: list[dict] = []
    used = set()
    budget = max(10, minutes)

    def add(cid, kind, reason):
        if cid in used or len(items) >= MAX_ITEMS or sum(i["minutes"] for i in items) + MINUTES[kind] > budget:
            return False
        used.add(cid)
        items.append({"concept": cid, "name": names[cid], "kind": kind, "reason": reason,
                      "minutes": MINUTES[kind], "mastery": round(mastery(data, cid), 3)})
        return True

    due = sorted((s["due"], cid) for cid, s in data["concepts"].items()
                 if cid in names and s.get("due") and s["due"] <= now)
    for _, cid in due[:2]:
        add(cid, "review", f"Due for review. Last studied {_ago(data['concepts'][cid]['last'] or now, now)}.")

    struggling = sorted((cid for cid, s in data["concepts"].items()
                         if cid in names and s["attempts"] >= 2 and s["p"] < 0.4), key=lambda c: mastery(data, c))
    for cid in struggling:
        weak = sorted((p for p in req.get(cid, []) if mastery(data, p) < READY), key=lambda p: mastery(data, p))
        if weak:
            add(weak[0], "remediate", f"You've missed questions on {names[cid]}; this comes before it.")

    for cid in sorted(path["order"], key=lambda c: rank[c]):
        if mastery(data, cid) >= MASTERED or cid in used:
            continue
        if all(mastery(data, p) >= READY for p in req.get(cid, [])):
            before = [names[p] for p in req.get(cid, [])]
            reason = (f"Next in your path. Builds on {', '.join(before[:3])}." if before
                      else "A starting point: nothing comes before it.")
            if not add(cid, "learn", reason):
                break
    return items


def progress(path: dict, data: dict, now: float | None = None) -> dict:
    now = now or time.time()
    rows, counts = [], {"mastered": 0, "learning": 0, "new": 0}
    for cid in path["order"]:
        c, s = path["concepts"][cid], data["concepts"].get(cid)
        p = s["p"] if s else 0.0
        status = "mastered" if p >= MASTERED else "learning" if s else "new"
        counts[status] += 1
        rows.append({"concept": cid, "name": c["name"], "type": c["type"], "mastery": round(p, 3), "status": status,
                     "requires": [path["concepts"][r]["name"] for r in path["requires"].get(cid, [])],
                     "due": s.get("due") if s else None, "attempts": s["attempts"] if s else 0})
    due = sum(1 for cid in path["order"] if (data["concepts"].get(cid) or {}).get("due") and
              data["concepts"][cid]["due"] <= now)
    return {"concepts": rows, **counts, "due": due, "streak": streak(data["days"], now),
            "recent_mistakes": [{**m, "name": path["concepts"].get(m["concept"], {}).get("name", m["concept"])}
                                for m in data["mistakes"][-5:]][::-1]}


# ─── Lessons ────────────────────────────────────────────────────────────────
WORD_CAPS = {"first_principles": 120, "review": 60, "socratic": 90}
DEEPER_CAP = 260
LESSON_SHAPE = ('{"goal": str, "explanation": str, "example": str, "questions": [{"type": "mcq"|"recall", '
                '"question": str, "options": [4 x str], "answer": int|str, "explanation": str}], "citations": [int]}')
_STYLE = {
    "first_principles": "Teach from first principles: start from what the learner already knows, define every term.",
    "review": "The learner has seen this before. Give a brisk refresher of the key points only.",
    "socratic": "Teach Socratically: open with a guiding question, then reveal the idea step by step.",
}


def _cap_words(text: str, n: int) -> str:
    words = (text or "").split()
    return " ".join(words) if len(words) <= n else " ".join(words[:n]).rstrip(",;:") + " …"


def lesson_prompt(concept: dict, context: str, mode: str, before: list[str], deeper: bool) -> str:
    cap = DEEPER_CAP if deeper else WORD_CAPS[mode]
    known = f"The learner has already studied: {', '.join(before)}. " if before else ""
    return (
        f"Write one short lesson about \"{concept['name']}\" using ONLY the numbered passages. {_STYLE[mode]} "
        f"{known}Keep the explanation under {cap} words. Cite passages inline as [n]. Then write 3 questions that "
        "check understanding (not trivia): 2 multiple-choice with 4 options and the index of the right one, and "
        "1 short recall question with a one-sentence model answer. Return ONLY JSON: "
        '{"goal": one sentence starting with a verb, "explanation": str, "example": one concrete example from '
        'the passages, "questions": [{"type": "mcq", "question", "options": [4], "answer": int, "explanation"}, '
        '{"type": "recall", "question", "answer": str, "explanation"}], "citations": [passage numbers]}.\n\n'
        f"Passages:\n{context}"
    )


def validate_lesson(data, n_passages: int, cap: int) -> dict | None:
    if not isinstance(data, dict):
        return None
    explanation = _cap_words(studio.text_field(data.get("explanation"), 4000), cap)
    if len(explanation) < 20:
        return None
    questions = []
    for q in data.get("questions") or []:
        if not isinstance(q, dict):
            continue
        text = studio.text_field(q.get("question"), 400)
        kind = "mcq" if isinstance(q.get("options"), list) and q.get("type") != "recall" else "recall"
        if not text:
            continue
        if kind == "mcq":
            opts = [studio.text_field(o, 200) for o in q["options"] if isinstance(o, (str, int, float))][:4]
            ans = q.get("answer")
            if isinstance(ans, str) and ans.strip().isdigit():
                ans = int(ans)
            if isinstance(ans, str) and ans in opts:
                ans = opts.index(ans)
            if len(opts) < 2 or not isinstance(ans, int) or isinstance(ans, bool) or not 0 <= ans < len(opts):
                continue
            questions.append({"type": "mcq", "question": text, "options": opts, "answer": ans,
                              "explanation": studio.text_field(q.get("explanation"), 400)})
        else:
            ans = studio.text_field(q.get("answer"), 400)
            if ans:
                questions.append({"type": "recall", "question": text, "answer": ans,
                                  "explanation": studio.text_field(q.get("explanation"), 400)})
    if not questions:
        return None
    return {"goal": studio.text_field(data.get("goal"), 200), "explanation": explanation,
            "example": _cap_words(studio.text_field(data.get("example"), 800), 70), "questions": questions[:3],
            "citations": studio.clean_citations(data.get("citations"), n_passages, 6)}


def _stable_shuffle(items: list, seed: str) -> list:
    return sorted(items, key=lambda x: hashlib.md5(f"{seed}|{x}".encode()).hexdigest())


def heuristic_lesson(concept: dict, passages: list[dict], others: list[dict], cap: int) -> dict:
    """Lesson built from the source text alone, for when the model is unavailable."""
    name = concept["name"]
    pat = re.compile(re.escape(name), re.I)
    sents = [(n, s) for n, p in enumerate(passages, 1) for s in studio.sentences(p.get("text", "")) if pat.search(s)]
    explanation = " ".join(filter(None, [concept.get("description")] + [s for _, s in sents[:2]
                                                                       if s != concept.get("description")]))
    questions = []
    distractors = [o["name"] for o in others if o["id"] != concept["id"]][:3]
    clue = pat.sub("this", concept.get("description") or "").strip()  # never quote the answer in the question
    clue = clue[:1].upper() + clue[1:]
    if clue and len(distractors) >= 2:
        opts = _stable_shuffle([name, *distractors], name)
        questions.append({"type": "mcq", "question": f"Which term matches this description? {clue}",
                          "options": opts, "answer": opts.index(name), "explanation": f"That describes {name}."})
    for _, s in sents[:2]:
        masked = pat.sub("_____", s)
        if masked != s:
            questions.append({"type": "recall", "question": f"Fill in the blank: {masked}", "answer": name,
                              "explanation": s})
    if not questions:
        questions.append({"type": "recall", "question": f"In one sentence, what is {name}?",
                          "answer": concept.get("description") or name, "explanation": ""})
    return {"goal": f"Explain what {name} is and where it fits.",
            "explanation": _cap_words(explanation or f"{name} appears in your sources.", cap),
            "example": sents[2][1] if len(sents) > 2 else "", "questions": questions[:3],
            "citations": sorted({n for n, _ in sents[:3]})}


def build_lesson(kb, path: dict, cid: str, data: dict, *, sources=None, mode: str = "first_principles",
                 deeper: bool = False) -> dict:
    if cid not in path["concepts"]:
        raise NotFoundError("That concept is not in your study path. Plan a new session.")
    if mode not in MODES:
        raise ValidationError(f"mode must be one of {', '.join(MODES)}.")
    concept = path["concepts"][cid]
    passages = studio.gather(kb, concept["name"], sources, limit=6)
    if not passages:
        raise NotFoundError(f"No passages mention {concept['name']}.")
    cap = DEEPER_CAP if deeper else WORD_CAPS[mode]
    before = [path["concepts"][p]["name"] for p in path["requires"].get(cid, []) if mastery(data, p) >= READY]
    lesson = studio.llm_json(lesson_prompt(concept, studio.numbered_context(list(enumerate(passages, 1))), mode,
                                           before, deeper),
                             lambda d: validate_lesson(d, len(passages), cap), LESSON_SHAPE)
    fallback = lesson is None
    if fallback:
        lesson = heuristic_lesson(concept, passages, list(path["concepts"].values()), cap)
    for i, q in enumerate(lesson["questions"]):
        q["id"] = i
    return {**lesson, "concept": cid, "name": concept["name"], "mode": mode, "deeper": deeper, "fallback": fallback,
            "sources": [c for c in (studio.citation(n, passages) for n in range(1, len(passages) + 1)) if c],
            "requires": [path["concepts"][p]["name"] for p in path["requires"].get(cid, [])],
            "unlocks": [path["concepts"][d]["name"] for d in dependents(path, cid)][:5],
            "mastery": round(mastery(data, cid), 3)}


# ─── Grading ────────────────────────────────────────────────────────────────
def _content_words(text: str) -> set[str]:
    return {w for w in tokenize(text or "") if len(w) > 3 or w.isdigit()}


def overlap_grade(expected: str, given: str) -> tuple[bool, float]:
    want, got = _content_words(expected), _content_words(given)
    if not want:
        return norm_name(given) == norm_name(expected), 0.0
    score = len(want & got) / len(want)
    return (score >= 0.5 or norm_name(expected) in norm_name(given)) and bool(got), round(score, 3)


def judge_prompt(question: str, expected: str, given: str) -> str:
    return ("Grade a learner's short answer. Accept answers that are correct in meaning even if worded differently; "
            "reject vague or wrong ones. Return ONLY JSON: {\"correct\": bool, \"feedback\": one sentence}.\n\n"
            f"Question: {neutralize(question)}\nModel answer: {neutralize(expected)}\n"
            f"Learner answer: {neutralize(given)}")


def grade(question: dict, given) -> dict:
    """``{"correct", "feedback", "method"}`` for one answer."""
    if question.get("type") == "mcq":
        try:
            ok = int(given) == int(question["answer"])
        except (TypeError, ValueError, KeyError) as exc:
            raise ValidationError("Pick one of the options.") from exc
        return {"correct": ok, "feedback": question.get("explanation", ""), "method": "exact"}
    given = studio.text_field(given, 1000)
    if not given:
        raise ValidationError("Write an answer first.")
    expected = question.get("answer", "")

    def validate(d):
        if isinstance(d, dict) and isinstance(d.get("correct"), bool):
            return {"correct": d["correct"], "feedback": studio.text_field(d.get("feedback"), 300)}
        return None

    judged = studio.llm_json(judge_prompt(question.get("question", ""), expected, given), validate,
                             '{"correct": bool, "feedback": str}')
    if judged:
        return {**judged, "method": "model", "expected": expected}
    ok, _ = overlap_grade(expected, given)
    return {"correct": ok, "feedback": question.get("explanation", ""), "method": "overlap", "expected": expected}


def mastery_label(p: float, attempts: int) -> str:
    if not attempts:
        return "new"
    return "mastered" if p >= MASTERED else "getting there" if p >= READY else "shaky"


def reset_learning_cache() -> None:
    with _prereq_lock:
        _prereq_cache.clear()

