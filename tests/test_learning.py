"""Proactive tutor: prerequisites, mastery tracking, spaced review, planning, lessons, grading, endpoints."""
import json

import pytest
from fastapi.testclient import TestClient

from knowledge_forge import learning, studio
from knowledge_forge.errors import ValidationError
from knowledge_forge.web import create_app

GRAPH = {
    "nodes": [
        {"id": "backprop", "name": "Backpropagation", "type": "Concept",
         "description": "Computes gradients layer by layer.", "aliases": [], "importance": 1.0},
        {"id": "gradient", "name": "Gradient", "type": "Concept", "description": "Vector of partial derivatives.",
         "aliases": [], "importance": 0.8},
        {"id": "chain rule", "name": "Chain rule", "type": "Concept", "description": "Derivative of a composition.",
         "aliases": [], "importance": 0.6},
        {"id": "1986", "name": "1986", "type": "Date", "description": "", "aliases": [], "importance": 0.5},
    ],
    "edges": [
        {"source": "backprop", "target": "gradient", "label": "computes"},
        {"source": "backprop", "target": "chain rule", "label": "is based on"},
        {"source": "chain rule", "target": "gradient", "label": "enables"},
    ],
}
TEXT = ("Backpropagation computes the gradient of the loss layer by layer. It is based on the chain rule. "
        "The chain rule gives the derivative of a composition of functions. A gradient is a vector of partial "
        "derivatives. Backpropagation made training deep networks practical.")


def fake_llm(monkeypatch, response):
    def gen(prompt, system=None, json_mode=False):
        r = response(prompt) if callable(response) else response
        if isinstance(r, Exception):
            raise r
        return r if isinstance(r, str) else json.dumps(r)

    monkeypatch.setattr(studio, "generate_content", gen)


@pytest.fixture(autouse=True)
def clean_cache():
    learning.reset_learning_cache()


def test_heuristic_prereqs_order_and_dates_dropped(monkeypatch):
    fake_llm(monkeypatch, "not json")
    path = learning.study_path(GRAPH)
    assert path["fallback"] and "1986" not in path["concepts"]
    assert set(path["requires"]["backprop"]) == {"chain rule"}
    assert path["requires"]["gradient"] == ["chain rule"]
    order = path["order"]
    assert order.index("chain rule") < order.index("gradient") and order.index("chain rule") < order.index("backprop")


def test_model_prereqs_validated_and_cycles_broken(monkeypatch):
    fake_llm(monkeypatch, {"prerequisites": [
        {"concept": "Backpropagation", "requires": ["Gradient", "Chain rule", "Nonexistent"]},
        {"concept": "Gradient", "requires": ["Backpropagation"]},  # cycle
        {"concept": "Chain rule", "requires": ["Chain rule"]},  # self loop
    ]})
    path = learning.study_path(GRAPH)
    assert not path["fallback"]
    req = path["requires"]
    assert not ("backprop" in req["gradient"] and "gradient" in req["backprop"])
    assert req["chain rule"] == []
    pos = {c: i for i, c in enumerate(path["order"])}
    for c, ps in req.items():
        assert all(pos[p] < pos[c] for p in ps)


def test_bkt_moves_toward_evidence():
    p = learning.P_INIT
    up = learning.bkt_update(p, True, "recall")
    down = learning.bkt_update(p, False, "mcq")
    assert up > p and down < up
    assert learning.bkt_update(p, True, "recall") > learning.bkt_update(p, True, "mcq")  # guessing discounted


def test_schedule_sm2_and_streak():
    data = {"concepts": {}, "mistakes": [], "days": []}
    now = 1_700_000_000.0
    s = learning.schedule(data, "x", 1.0, now)
    assert s["interval"] == 1.0 and s["due"] == now + learning.DAY
    s = learning.schedule(data, "x", 1.0, now)
    assert s["interval"] == 6.0
    s = learning.schedule(data, "x", 0.2, now)
    assert s["reps"] == 0 and s["interval"] == 1.0 and s["ease"] < 2.5
    learning.record_answer(data, "x", False, "mcq", "q", "a", now)
    learning.record_answer(data, "x", True, "mcq", now=now - learning.DAY)
    assert learning.streak(data["days"], now) == 2 and len(data["mistakes"]) == 1


def test_plan_reviews_first_then_ready_concepts(monkeypatch):
    fake_llm(monkeypatch, "bad")
    path = learning.study_path(GRAPH)
    now = 1_700_000_000.0
    fresh = {"concepts": {}, "mistakes": [], "days": []}
    items = learning.plan_block(path, fresh, 30, now)
    assert [i["concept"] for i in items] == ["chain rule"]  # only concept with no prerequisites
    data = {"concepts": {}, "mistakes": [], "days": []}
    for _ in range(4):
        learning.record_answer(data, "chain rule", True, "recall", now=now)
    learning.schedule(data, "chain rule", 1.0, now - 3 * learning.DAY)
    items = learning.plan_block(path, data, 30, now)
    assert items[0]["kind"] == "review" and items[0]["concept"] == "chain rule"
    assert {i["concept"] for i in items[1:]} == {"gradient", "backprop"}
    assert sum(i["minutes"] for i in items) <= 30


def test_plan_remediates_weak_prerequisite(monkeypatch):
    fake_llm(monkeypatch, {"prerequisites": [{"concept": "Backpropagation", "requires": ["Gradient"]}]})
    path = learning.study_path(GRAPH)
    data = {"concepts": {}, "mistakes": [], "days": []}
    for _ in range(3):
        learning.record_answer(data, "backprop", False, "mcq")
    items = learning.plan_block(path, data, 30)
    assert items[0]["kind"] == "remediate" and items[0]["concept"] == "gradient"


def test_lesson_validation_caps_and_fallback(kb, monkeypatch):
    kb.sync_source([TEXT], "bp.txt", "text")
    fake_llm(monkeypatch, "bad")
    path = learning.study_path(GRAPH)
    data = {"concepts": {}, "mistakes": [], "days": []}
    lesson = learning.build_lesson(kb, path, "backprop", data, mode="review")
    assert lesson["fallback"] and lesson["questions"] and lesson["sources"]
    assert len(lesson["explanation"].split()) <= learning.WORD_CAPS["review"] + 1
    assert lesson["requires"] == ["Chain rule"]
    for q in lesson["questions"]:
        if q["type"] == "mcq":
            assert "backpropagation" not in q["question"].lower()
    long = " ".join(["word"] * 400)
    v = learning.validate_lesson({"explanation": long, "questions": [
        {"type": "mcq", "question": "Q?", "options": ["a", "b", "c", "d"], "answer": "2"},
        {"type": "mcq", "question": "bad", "options": ["a"], "answer": 0},
        {"type": "recall", "question": "Why?", "answer": "Because."}]}, 3, 50)
    assert len(v["explanation"].split()) == 51 and [q["type"] for q in v["questions"]] == ["mcq", "recall"]
    assert v["questions"][0]["answer"] == 2
    with pytest.raises(ValidationError):
        learning.build_lesson(kb, path, "backprop", data, mode="shout")


def test_grading(monkeypatch):
    assert learning.grade({"type": "mcq", "answer": 1}, 1)["correct"]
    assert not learning.grade({"type": "mcq", "answer": 1}, "0")["correct"]
    monkeypatch.setattr(studio, "generate_content", lambda *a, **k: (_ for _ in ()).throw(studio.LLMError("x")))
    q = {"type": "recall", "question": "What does backprop compute?", "answer": "the gradient of the loss"}
    r = learning.grade(q, "It computes the loss gradient")
    assert r["correct"] and r["method"] == "overlap"
    assert not learning.grade(q, "pizza")["correct"]
    fake_llm(monkeypatch, {"correct": True, "feedback": "Right."})
    assert learning.grade(q, "derivatives")["method"] == "model"


def test_learner_store_and_ids():
    with pytest.raises(ValidationError):
        learning.load_learner("../../etc")
    data = learning.load_learner("learner-0001")
    learning.record_answer(data, "x", True, "mcq")
    learning.save_learner("learner-0001", data)
    assert learning.load_learner("learner-0001")["concepts"]["x"]["attempts"] == 1
    learning.reset_learner("learner-0001")
    assert learning.load_learner("learner-0001")["concepts"] == {}


def test_learn_endpoints_flow(kb, monkeypatch):
    kb.sync_source([TEXT], "bp.txt", "text")
    from knowledge_forge import graph

    monkeypatch.setattr(graph, "build_graph", lambda *a, **k: GRAPH)
    fake_llm(monkeypatch, "bad")
    c = TestClient(create_app(kb))
    who = {"learner": "abcdef123456"}
    assert c.post("/api/learn/plan", json={}).status_code == 400
    plan = c.post("/api/learn/plan", json=who).json()
    assert plan["success"] and plan["items"][0]["concept"] == "chain rule" and plan["total"] == 3
    lesson = c.post("/api/learn/lesson", json={**who, "concept": "chain rule"}).json()
    assert lesson["success"] and lesson["questions"]
    q = lesson["questions"][0]
    given = q["answer"] if q["type"] == "mcq" else q["answer"]
    ans = c.post("/api/learn/answer", json={**who, "concept": "chain rule", "question": q, "given": given}).json()
    assert ans["correct"] and ans["mastery"] > learning.P_INIT
    done = c.post("/api/learn/complete", json={**who, "concept": "chain rule", "correct": 1, "total": 1}).json()
    assert done["interval_days"] == 1.0
    assert c.post("/api/learn/complete", json={**who, "concept": "x", "correct": 2, "total": 1}).status_code == 400
    prog = c.post("/api/learn/progress", json=who).json()
    assert prog["learning"] == 1 and prog["new"] == 2
    assert c.post("/api/learn/lesson", json={**who, "concept": "nope"}).status_code == 404
    assert c.post("/api/learn/reset", json=who).json()["success"]


def test_fallback_mcq_never_quotes_the_answer():
    concept = {"id": "bp", "name": "Backpropagation", "description": "Backpropagation computes gradients."}
    others = [concept, {"id": "a", "name": "Gradient"}, {"id": "b", "name": "Loss"}, {"id": "c", "name": "Chain rule"}]
    passages = [{"text": "Backpropagation computes gradients. It uses the chain rule."}]
    lesson = learning.heuristic_lesson(concept, passages, others, 60)
    mcq = next(q for q in lesson["questions"] if q["type"] == "mcq")
    assert "backpropagation" not in mcq["question"].lower() and "This computes gradients." in mcq["question"]
    assert mcq["options"][mcq["answer"]] == "Backpropagation"


def test_mastery_label():
    assert learning.mastery_label(0.2, 0) == "new"
    assert learning.mastery_label(0.18, 3) == "shaky"
    assert learning.mastery_label(0.7, 3) == "getting there" and learning.mastery_label(0.9, 5) == "mastered"


def test_neighborhood_before_and_digest(monkeypatch):
    fake_llm(monkeypatch, {"prerequisites": [{"concept": "Backpropagation", "requires": ["Gradient"]},
                                             {"concept": "Gradient", "requires": ["Chain rule"]}]})
    path = learning.study_path(GRAPH)
    data = {"concepts": {}, "mistakes": [], "days": []}
    hood = learning.neighborhood(path, "gradient", data)
    assert [(r["concept"], r["hop"]) for r in hood["before"]] == [("chain rule", 1)]
    assert [(r["concept"], r["hop"]) for r in hood["after"]] == [("backprop", 1)]
    two = learning.neighborhood(path, "backprop", data)
    assert {(r["concept"], r["hop"]) for r in two["before"]} == {("gradient", 1), ("chain rule", 2)}
    before = learning.before_concept(path, "backpropagation", data)
    assert [r["concept"] for r in before["before"]] == ["chain rule", "gradient"] and not before["ready"]
    with pytest.raises(learning.NotFoundError):
        learning.before_concept(path, "quantum chromodynamics", data)
    items = learning.plan_block(path, data, 30)
    assert items[0]["unlocks"] == 1 and items[0]["position"] == 1
    assert learning.digest(path, items) == "1 new concept. Chain rule unblocks 1 later concept."
    assert learning.digest(path, []).startswith("Nothing is due")


def test_edge_overrides_change_order_and_cache(monkeypatch):
    fake_llm(monkeypatch, "bad")
    path = learning.study_path(GRAPH)
    assert path["requires"]["backprop"] == ["chain rule"] and not path["edited"]
    learning.edit_edge("add", "Backpropagation", "Gradient")
    learning.edit_edge("remove", "Backpropagation", "chain rule")
    path = learning.study_path(GRAPH)
    assert path["requires"]["backprop"] == ["gradient"] and path["edited"]
    learning.edit_edge("add", "Gradient", "Backpropagation")  # reverse link replaces the earlier one
    o = learning.load_overrides()
    assert ["backpropagation", "gradient"] not in o["add"] and ["gradient", "backpropagation"] in o["add"]
    with pytest.raises(ValidationError):
        learning.edit_edge("add", "Gradient", "gradient")
    with pytest.raises(ValidationError):
        learning.edit_edge("swap", "a", "b")


def test_rubric_grading_and_mistake_memory(monkeypatch):
    fake_llm(monkeypatch, {"score": 0.4, "missing": ["the chain rule step"], "feedback": "Mention the chain rule."})
    q = {"type": "explain", "question": "Explain backprop", "answer": "x", "key_points": ["uses the chain rule"]}
    r = learning.grade(q, "it trains networks")
    assert not r["correct"] and r["missing"] == ["the chain rule step"] and r["score"] == 0.4
    monkeypatch.setattr(studio, "generate_content", lambda *a, **k: (_ for _ in ()).throw(studio.LLMError("x")))
    q = {"type": "explain", "question": "Explain", "answer": "x",
         "key_points": ["computes the gradient of the loss", "applies the chain rule layer by layer"]}
    r = learning.grade(q, "It computes the gradient of the loss.")
    assert r["method"] == "overlap" and r["score"] == 0.5 and r["missing"] == ["applies the chain rule layer by layer"]
    data = {"concepts": {}, "mistakes": [], "days": []}
    learning.record_answer(data, "backprop", False, "explain", "Explain", "...", missing=r["missing"])
    learning.record_answer(data, "backprop", False, "mcq")
    fake_llm(monkeypatch, {"prerequisites": [{"concept": "Backpropagation", "requires": ["Gradient"]}]})
    item = learning.plan_block(learning.study_path(GRAPH), data, 30)[0]
    assert item["kind"] == "remediate" and "applies the chain rule layer by layer" in item["reason"]


def test_teach_back_lesson(kb, monkeypatch):
    kb.sync_source([TEXT], "bp.txt", "text")
    fake_llm(monkeypatch, "bad")
    path = learning.study_path(GRAPH)
    lesson = learning.build_lesson(kb, path, "backprop", {"concepts": {}, "mistakes": [], "days": []},
                                   mode="teach_back")
    assert [q["type"] for q in lesson["questions"]] == ["explain"]
    assert lesson["questions"][0]["key_points"] and "[" not in " ".join(lesson["questions"][0]["key_points"])


def test_new_learn_endpoints(kb, monkeypatch):
    kb.sync_source([TEXT], "bp.txt", "text")
    from knowledge_forge import graph

    monkeypatch.setattr(graph, "build_graph", lambda *a, **k: GRAPH)
    fake_llm(monkeypatch, "bad")
    c = TestClient(create_app(kb))
    who = {"learner": "abcdef123456"}
    plan = c.post("/api/learn/plan", json=who).json()
    assert plan["digest"] and plan["items"][0]["requires"] == []
    lesson = c.post("/api/learn/lesson", json={**who, "concept": "backprop"}).json()
    assert lesson["neighborhood"]["before"][0]["name"] == "Chain rule"
    assert {x["concept"] for x in lesson["concepts"]} == {"gradient", "chain rule"}
    b = c.post("/api/learn/before", json={**who, "query": "Backpropagation"}).json()
    assert [r["name"] for r in b["before"]] == ["Chain rule"]
    assert c.post("/api/learn/edges", json={"action": "add", "concept": "Backpropagation",
                                            "requires": "Gradient"}).json()["add"] == [["backpropagation", "gradient"]]
    assert c.get("/api/learn/edges").json()["add"]
    assert c.post("/api/learn/edges", json={"action": "add", "concept": "x", "requires": "x"}).status_code == 400
    exp = c.post("/api/learn/export", json=who).json()
    assert exp["format"] == "knowledgeforge-progress/1" and exp["edges"]["add"]
    q = {"type": "explain", "question": "Explain", "answer": "x", "key_points": ["computes the gradient"]}
    r = c.post("/api/learn/answer", json={**who, "concept": "backprop", "question": q,
                                          "given": "It computes the gradient."}).json()
    assert r["correct"] and r["score"] == 1.0
