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
MODES = ("first_principles", "review", "socratic", "teach_back")
MINUTES = {"review": 5, "remediate": 8, "learn": 10}

# Bayesian Knowledge Tracing parameters (Corbett & Anderson). Guess depends on question type.
P_INIT, P_TRANSIT, P_SLIP = 0.2, 0.15, 0.1
P_GUESS = {"mcq": 0.25, "recall": 0.05, "explain": 0.02}
PASS_SCORE = 0.6  # graded written answers at or above this count as correct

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


# ─── Edge overrides (manual fixes and domain-pack seeds) ─────────────────────
def _edges_path() -> str:
    return os.path.join(get_settings().data_dir, "study_edges.json")


def load_overrides() -> dict:
    """``{"add": [[concept, prerequisite], ...], "remove": [...]}`` keyed by normalised names."""
    try:
        with open(_edges_path(), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {k: [list(x) for x in data.get(k, []) if isinstance(x, list) and len(x) == 2]
                    for k in ("add", "remove")}
    except (OSError, ValueError):
        pass
    return {"add": [], "remove": []}


def edit_edge(action: str, concept: str, requires: str) -> dict:
    """Add or remove "``concept`` requires ``requires``". Later edits win over earlier ones."""
    if action not in ("add", "remove"):
        raise ValidationError("action must be 'add' or 'remove'.")
    a, b = norm_name(concept), norm_name(requires)
    if not a or not b or a == b:
        raise ValidationError("Pick two different concepts.")
    data = load_overrides()
    other = "remove" if action == "add" else "add"
    data[other] = [e for e in data[other] if e != [a, b]]
    if [a, b] not in data[action]:
        data[action].append([a, b])
    if action == "add":  # the reverse link would make a cycle; the newer statement wins
        data["add"] = [e for e in data["add"] if e != [b, a]]
    os.makedirs(os.path.dirname(_edges_path()), exist_ok=True)
    with _store_lock:
        tmp = f"{_edges_path()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, _edges_path())
    reset_learning_cache()
    return data


def apply_overrides(req: dict[str, set[str]], concepts: list[dict], overrides: dict) -> set[tuple[str, str]]:
    """Apply manual links; names resolve through each concept's id, name and aliases.

    Returns the ``(concept, prerequisite)`` pairs that were added by hand."""
    lookup = {}
    for c in concepts:
        for n in [c["id"], c["name"], *c.get("aliases", [])]:
            lookup.setdefault(norm_name(n), c["id"])
    manual = set()
    for a, b in overrides["add"]:
        a, b = lookup.get(a), lookup.get(b)
        if a and b and a != b:
            req.setdefault(a, set()).add(b)
            req.get(b, set()).discard(a)
            manual.add((a, b))
            manual.discard((b, a))
    for a, b in overrides["remove"]:
        a, b = lookup.get(a), lookup.get(b)
        if a and b:
            req.get(a, set()).discard(b)
            manual.discard((a, b))
    return manual


def _relations(graph: dict, ids: set[str]) -> dict[str, dict]:
    """The strongest graph relation between each pair of concepts, keyed ``"source|target"``."""
    out: dict[str, dict] = {}
    for e in graph["edges"]:
        if e["source"] in ids and e["target"] in ids:
            key = f"{e['source']}|{e['target']}"
            if key not in out or e.get("weight", 1) > out[key]["weight"]:
                out[key] = {"label": e["label"], "weight": e.get("weight", 1)}
    return out


def study_path(graph: dict) -> dict:
    """Concepts, cycle-free prerequisites and a study order. Cached per graph and overrides."""
    concepts = concepts_of(graph)
    edges = sorted((e["source"], e["target"], e["label"]) for e in graph["edges"])
    overrides = load_overrides()
    key = [c["id"] for c in concepts] + [list(e) for e in edges] + [overrides]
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
    req = {k: set(v) for k, v in req.items()}
    manual = apply_overrides(req, concepts, overrides)
    weight = {c["id"]: c.get("importance", 0) for c in concepts}
    order, clean = topo_order([c["id"] for c in concepts], req, weight)
    result = {"concepts": {c["id"]: c for c in concepts}, "order": order,
              "requires": {k: sorted(v) for k, v in clean.items()}, "fallback": fallback,
              "edited": bool(overrides["add"] or overrides["remove"]),
              "manual": sorted(f"{a}|{b}" for a, b in manual), "relations": _relations(graph, ids)}
    with _prereq_lock:
        if len(_prereq_cache) > 16:
            _prereq_cache.clear()
        _prereq_cache[digest] = result
    return result


def dependents(path: dict, cid: str) -> list[str]:
    return [k for k, v in path["requires"].items() if cid in v]


def _walk(path: dict, start: str, step, hops: int) -> list[tuple[str, int, str]]:
    """Breadth-first walk; yields ``(concept, hops away, the concept it was reached from)``."""
    seen, frontier, out = {start}, [start], []
    for hop in range(1, hops + 1):
        nxt = []
        for c in frontier:
            for n in step(c):
                if n not in seen:
                    seen.add(n)
                    nxt.append(n)
                    out.append((n, hop, c))
        frontier = nxt
    return out


def link_info(path: dict, concept: str, prereq: str) -> dict:
    """Where the link "``concept`` needs ``prereq``" came from, and the graph relation behind it."""
    rel = path.get("relations", {})
    via = rel.get(f"{concept}|{prereq}") or rel.get(f"{prereq}|{concept}")
    origin = ("manual" if f"{concept}|{prereq}" in path.get("manual", ())
              else "heuristic" if path.get("fallback") else "model")
    return {"origin": origin, "via": via["label"] if via else None, "weight": via["weight"] if via else 0}


def neighborhood(path: dict, cid: str, data: dict, hops: int = 2) -> dict:
    """Prerequisites and dependents up to ``hops`` links away, with mastery and where each link came from."""
    def row(c, hop, link):
        return {"concept": c, "name": path["concepts"][c]["name"], "hop": hop, "mastery": round(mastery(data, c), 3),
                **link}

    before = _walk(path, cid, lambda c: path["requires"].get(c, []), hops)
    after = _walk(path, cid, lambda c: dependents(path, c), hops)
    return {"before": [row(c, h, link_info(path, parent, c)) for c, h, parent in before],
            "after": [row(c, h, link_info(path, c, parent)) for c, h, parent in after]}


def find_concept(path: dict, query: str) -> str | None:
    q = norm_name(query)
    if not q:
        return None
    best = None
    for cid, c in path["concepts"].items():
        names = [norm_name(n) for n in [c["name"], *c.get("aliases", [])]]
        score = 2 if q in names else 1 if any(q in n or n in q for n in names if n) else 0
        if score and (best is None or (score, c.get("importance", 0)) > best[0]):
            best = ((score, c.get("importance", 0)), cid)
    return best[1] if best else None


def before_concept(path: dict, query: str, data: dict) -> dict:
    """Everything that comes before a concept, by walking prerequisite links, in study order."""
    cid = find_concept(path, query)
    if cid is None:
        raise NotFoundError(f"'{query}' is not in your study path.")
    rank = {c: i for i, c in enumerate(path["order"])}
    chain = sorted({c for c, *_ in _walk(path, cid, lambda c: path["requires"].get(c, []), len(path["order"]))},
                   key=lambda c: rank[c])
    rows = [{"concept": c, "name": path["concepts"][c]["name"], "mastery": round(mastery(data, c), 3),
             "ready": mastery(data, c) >= READY} for c in chain]
    return {"concept": cid, "name": path["concepts"][cid]["name"], "before": rows,
            "ready": all(r["ready"] for r in rows)}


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
                  now: float | None = None, missing: list[str] | None = None) -> dict:
    now = now or time.time()
    s = concept_state(data, cid)
    s["p"] = bkt_update(s["p"], correct, kind)
    s["attempts"] += 1
    s["correct"] += int(correct)
    s["last"] = now
    if not correct:
        data["mistakes"] = (data["mistakes"] + [{"concept": cid, "question": question[:300], "given": given[:300],
                                                 "missing": [m[:120] for m in (missing or [])][:3], "at": now}])[-50:]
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
        s = data["concepts"].get(cid) or {}
        items.append({"concept": cid, "name": names[cid], "kind": kind, "reason": reason,
                      "minutes": MINUTES[kind], "mastery": round(mastery(data, cid), 3),
                      "requires": [{"name": names[p], "mastery": round(mastery(data, p), 3)} for p in req.get(cid, [])],
                      "unlocks": len(dependents(path, cid)), "position": rank[cid] + 1,
                      "interval_days": s.get("interval") or None})
        return True

    def last_missing(cid):
        for m in reversed(data["mistakes"]):
            if m.get("concept") == cid and m.get("missing"):
                return m["missing"][0]
        return None

    due = sorted((s["due"], cid) for cid, s in data["concepts"].items()
                 if cid in names and s.get("due") and s["due"] <= now)
    for _, cid in due[:2]:
        s = data["concepts"][cid]
        add(cid, "review", f"Due for review. Last studied {_ago(s['last'] or now, now)}; "
                           f"the gap between reviews is {s.get('interval') or 1:g} day(s).")

    struggling = sorted((cid for cid, s in data["concepts"].items()
                         if cid in names and s["attempts"] >= 2 and s["p"] < 0.4), key=lambda c: mastery(data, c))
    for cid in struggling:
        weak = sorted((p for p in req.get(cid, []) if mastery(data, p) < READY), key=lambda p: mastery(data, p))
        if weak:
            miss = last_missing(cid)
            hint = f" Last time you left out: {miss}." if miss else ""
            add(weak[0], "remediate", f"You've missed questions on {names[cid]}; this comes before it.{hint}")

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


def plan_decisions(path: dict, data: dict, items: list[dict], minutes: int, now: float | None = None) -> dict:
    """What the planner looked at and the rules it applied, so the learner can check its choice."""
    now = now or time.time()
    names = {cid: c["name"] for cid, c in path["concepts"].items()}
    req = path["requires"]
    due = [cid for cid, s in data["concepts"].items() if cid in names and s.get("due") and s["due"] <= now]
    struggling = [cid for cid, s in data["concepts"].items()
                  if cid in names and s["attempts"] >= 2 and s["p"] < 0.4]
    open_, blocked, mastered = [], [], 0
    for cid in path["order"]:
        if mastery(data, cid) >= MASTERED:
            mastered += 1
            continue
        weak = [p for p in req.get(cid, []) if mastery(data, p) < READY]
        (blocked if weak else open_).append((cid, weak))
    chosen = {i["concept"] for i in items}
    waiting = [{"name": names[cid], "needs": [names[p] for p in weak][:3]} for cid, weak in blocked
               if cid not in chosen][:4]
    left_out = [names[cid] for cid, _ in open_ if cid not in chosen][:4]
    return {
        "budget_minutes": max(10, minutes), "used_minutes": sum(i["minutes"] for i in items),
        "rules": ["Reviews that are due come first (at most 2 per block).",
                  "Then gaps: a concept you've missed twice or more with mastery under 40% sends you back to its "
                  "weakest prerequisite.",
                  f"Then new concepts in study order, once every prerequisite is at least {READY:.0%} mastered.",
                  f"A concept counts as mastered at {MASTERED:.0%}. Each block holds at most {MAX_ITEMS} items "
                  "and fits the time you picked."],
        "counts": {"due": len(due), "struggling": len(struggling), "ready": len(open_), "blocked": len(blocked),
                   "mastered": mastered, "total": len(path["order"])},
        "order_from": "your edits and the model" if path.get("manual") and not path.get("fallback")
        else "your edits and the graph's links" if path.get("manual")
        else "the graph's links (model unavailable)" if path.get("fallback") else "the model, checked for cycles",
        "manual_links": len(path.get("manual", ())),
        "waiting": waiting, "left_out": left_out,
    }


def log_plan(data: dict, items: list[dict], decisions: dict, now: float | None = None) -> None:
    """Keep the last 30 plans in the learner file, so past choices can be audited and exported."""
    entry = {"at": now or time.time(), "items": [{"name": i["name"], "kind": i["kind"]} for i in items],
             "counts": decisions["counts"], "order_from": decisions["order_from"]}
    data["plans"] = (data.get("plans", []) + [entry])[-30:]


def digest(path: dict, items: list[dict]) -> str:
    """One line for the top of the session, e.g. "2 reviews due and 1 new concept. X unblocks 3 later ones." """
    if not items:
        return "Nothing is due. Everything you can start is mastered."
    kinds = {k: sum(1 for i in items if i["kind"] == k) for k in ("review", "remediate", "learn")}
    words = {"review": ("review due", "reviews due"), "remediate": ("gap to fill", "gaps to fill"),
             "learn": ("new concept", "new concepts")}
    parts = [f"{n} {words[k][n != 1]}" for k, n in kinds.items() if n]
    line = (", ".join(parts[:-1]) + " and " + parts[-1]) if len(parts) > 1 else parts[0]
    key = max((i for i in items if i["kind"] == "learn"), key=lambda i: i["unlocks"], default=None)
    if key and key["unlocks"]:
        line += f". {key['name']} unblocks {key['unlocks']} later concept{'s' if key['unlocks'] != 1 else ''}"
    return line[:1].upper() + line[1:] + "."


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
                     "due": s.get("due") if s else None, "attempts": s["attempts"] if s else 0,
                     "interval_days": s.get("interval") if s else None})
    due = sum(1 for cid in path["order"] if (data["concepts"].get(cid) or {}).get("due") and
              data["concepts"][cid]["due"] <= now)
    return {"concepts": rows, **counts, "due": due, "streak": streak(data["days"], now),
            "recent_mistakes": [{**m, "name": path["concepts"].get(m["concept"], {}).get("name", m["concept"])}
                                for m in data["mistakes"][-5:]][::-1]}


# ─── Lessons ────────────────────────────────────────────────────────────────
WORD_CAPS = {"first_principles": 120, "review": 60, "socratic": 90, "teach_back": 90}
DEEPER_CAP = 260
LESSON_SHAPE = ('{"goal": str, "explanation": str, "example": str, "questions": [{"type": "mcq"|"recall", '
                '"question": str, "options": [4 x str], "answer": int|str, "explanation": str}], "citations": [int], '
                '"conflicts": [{"claim": str, "passages": [int]}]}')
_STYLE = {
    "first_principles": "Teach from first principles: start from what the learner already knows, define every term.",
    "review": "The learner has seen this before. Give a brisk refresher of the key points only.",
    "socratic": "Teach Socratically: open with a guiding question, then reveal the idea step by step.",
    "teach_back": "Give a compact explanation the learner will then have to explain back in their own words.",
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
        '{"type": "recall", "question", "answer": str, "explanation"}], "citations": [passage numbers], '
        '"conflicts": [{"claim": what the passages disagree about, "passages": [n, m]}]}. Only list a conflict when '
        "two passages actually contradict each other; otherwise return an empty list. Never blend contradicting "
        "claims into one.\n\n"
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
            "citations": studio.clean_citations(data.get("citations"), n_passages, 6),
            "conflicts": validate_conflicts(data.get("conflicts"), n_passages)}


def validate_conflicts(data, n_passages: int) -> list[dict]:
    out = []
    for c in data if isinstance(data, list) else []:
        if not isinstance(c, dict):
            continue
        claim = studio.text_field(c.get("claim"), 300)
        cited = studio.clean_citations(c.get("passages"), n_passages, 4)
        if claim and len(cited) >= 2:
            out.append({"claim": claim, "passages": cited})
    return out[:3]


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
    if mode == "teach_back":
        lesson["questions"] = [teach_back_question(concept, lesson, passages)]
    for i, q in enumerate(lesson["questions"]):
        q["id"] = i
    for c in lesson.setdefault("conflicts", []):
        c["sources"] = sorted({passages[n - 1].get("source", "") for n in c["passages"] if 0 < n <= len(passages)})
    return {**lesson, "concept": cid, "name": concept["name"], "mode": mode, "deeper": deeper, "fallback": fallback,
            "sources": [c for c in (studio.citation(n, passages) for n in range(1, len(passages) + 1)) if c],
            "requires": [path["concepts"][p]["name"] for p in path["requires"].get(cid, [])],
            "unlocks": [path["concepts"][d]["name"] for d in dependents(path, cid)][:5],
            "mastery": round(mastery(data, cid), 3)}


def teach_back_question(concept: dict, lesson: dict, passages: list[dict]) -> dict:
    """One "explain it back" prompt, graded against key points taken from the lesson and its sources."""
    points = [s for s in studio.sentences(lesson["explanation"]) if len(s.split()) > 3][:4]
    if len(points) < 2:
        pat = re.compile(re.escape(concept["name"]), re.I)
        points += [s for p in passages for s in studio.sentences(p.get("text", "")) if pat.search(s)][:4 - len(points)]
    return {"type": "explain", "question": f"Explain {concept['name']} in your own words, as if teaching a friend.",
            "answer": lesson["explanation"], "key_points": [_CITE_RE.sub("", p) for p in points], "explanation": ""}


_CITE_RE = re.compile(r"\s*\[\d+(?:,\s*\d+)*\]")


# ─── Grading ────────────────────────────────────────────────────────────────
def _content_words(text: str) -> set[str]:
    return {w for w in tokenize(text or "") if len(w) > 3 or w.isdigit()}


def overlap_grade(expected: str, given: str) -> tuple[bool, float]:
    want, got = _content_words(expected), _content_words(given)
    if not want:
        return norm_name(given) == norm_name(expected), 0.0
    score = len(want & got) / len(want)
    return (score >= 0.5 or norm_name(expected) in norm_name(given)) and bool(got), round(score, 3)


def judge_prompt(question: dict, given: str) -> str:
    points = question.get("key_points") or []
    rubric = ""
    if points:
        rubric = "Key points the answer should cover:\n" + "\n".join(f"- {neutralize(p)}" for p in points) + "\n"
    return ("You are grading a learner's written answer. Judge meaning, not wording. Score from 0 to 1 for how much "
            "of the model answer it gets right, list the specific points it leaves out or gets wrong (short phrases, "
            "at most 3, empty if none) and give one sentence of feedback that says what to fix. Return ONLY JSON: "
            '{"score": number, "missing": [str], "feedback": str}.\n\n'
            f"Question: {neutralize(question.get('question', ''))}\n"
            f"Model answer: {neutralize(question.get('answer', ''))}\n"
            f"{rubric}Learner answer: {neutralize(given)}")


def overlap_missing(question: dict, given: str) -> tuple[float, list[str]]:
    """Fallback rubric: the share of key points (or model-answer words) the answer mentions."""
    got = _content_words(given)
    points = question.get("key_points") or []
    if points:
        hits = [p for p in points if len(_content_words(p) & got) >= max(1, len(_content_words(p)) // 3)]
        return round(len(hits) / len(points), 3), [p for p in points if p not in hits][:3]
    ok, score = overlap_grade(question.get("answer", ""), given)
    missing = sorted(_content_words(question.get("answer", "")) - got)[:3]
    return (max(score, PASS_SCORE) if ok else score), missing


def grade(question: dict, given) -> dict:
    """``{"correct", "score", "missing", "feedback", "method"}`` for one answer."""
    if question.get("type") == "mcq":
        try:
            ok = int(given) == int(question["answer"])
        except (TypeError, ValueError, KeyError) as exc:
            raise ValidationError("Pick one of the options.") from exc
        return {"correct": ok, "score": float(ok), "missing": [], "feedback": question.get("explanation", ""),
                "method": "exact"}
    given = studio.text_field(given, 2000)
    if not given:
        raise ValidationError("Write an answer first.")
    expected = question.get("answer", "")

    def validate(d):
        if not isinstance(d, dict):
            return None
        score = d.get("score")
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            if isinstance(d.get("correct"), bool):
                score = 1.0 if d["correct"] else 0.0
            else:
                return None
        missing = [studio.text_field(m, 120) for m in d.get("missing") or [] if isinstance(m, str) and m.strip()][:3]
        return {"score": round(min(1.0, max(0.0, float(score))), 3), "missing": missing,
                "feedback": studio.text_field(d.get("feedback"), 300)}

    shape = '{"score": number, "missing": [str], "feedback": str}'
    judged = studio.llm_json(judge_prompt(question, given), validate, shape)
    if judged:
        return {**judged, "correct": judged["score"] >= PASS_SCORE, "method": "model", "expected": expected}
    score, missing = overlap_missing(question, given)
    return {"correct": score >= PASS_SCORE, "score": score, "missing": missing,
            "feedback": question.get("explanation", ""), "method": "overlap", "expected": expected}


def mastery_label(p: float, attempts: int) -> str:
    if not attempts:
        return "new"
    return "mastered" if p >= MASTERED else "getting there" if p >= READY else "shaky"


def reset_learning_cache() -> None:
    with _prereq_lock:
        _prereq_cache.clear()

