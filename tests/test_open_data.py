"""Open data and transparency: link provenance, planner decisions, source conflicts, graph/Anki/pack export
and import, and the local (Ollama) model path."""
import json
import xml.etree.ElementTree as ET

import pytest
import requests
from fastapi.testclient import TestClient

from knowledge_forge import config, embeddings, exports, learning, llm, ollama, packs, studio, web
from knowledge_forge.errors import ConfigurationError, ValidationError
from tests.test_learning import GRAPH, TEXT, fake_llm


@pytest.fixture(autouse=True)
def clean_cache():
    learning.reset_learning_cache()


@pytest.fixture
def client(kb, monkeypatch):
    kb.sync_source([TEXT], "https://example.org/backprop", "web")
    from knowledge_forge import graph

    monkeypatch.setattr(graph, "build_graph", lambda *a, **k: GRAPH)
    fake_llm(monkeypatch, "bad")
    return TestClient(web.create_app(kb))


WHO = {"learner": "abcdef123456"}


def test_neighborhood_says_where_each_link_came_from(monkeypatch):
    fake_llm(monkeypatch, "bad")
    learning.edit_edge("add", "Gradient", "Backpropagation")
    path = learning.study_path(GRAPH)
    hood = learning.neighborhood(path, "backprop", {"concepts": {}, "mistakes": [], "days": []})
    rows = {r["concept"]: r for r in hood["before"]}
    assert rows["chain rule"]["origin"] == "heuristic" and rows["chain rule"]["via"] == "is based on"
    after = {r["concept"]: r for r in hood["after"]}
    assert after["gradient"]["origin"] == "manual" and after["gradient"]["via"] == "computes"


def test_plan_decisions_and_log(monkeypatch):
    fake_llm(monkeypatch, "bad")
    path = learning.study_path(GRAPH)
    data = {"concepts": {}, "mistakes": [], "days": []}
    items = learning.plan_block(path, data, 10)
    d = learning.plan_decisions(path, data, items, 10)
    assert d["counts"]["total"] == 3 and d["counts"]["ready"] == 1 and d["counts"]["blocked"] == 2
    assert d["used_minutes"] <= d["budget_minutes"] and len(d["rules"]) == 4
    assert {w["name"] for w in d["waiting"]} == {"Gradient", "Backpropagation"}
    assert d["order_from"].startswith("the graph's links")
    for _ in range(35):
        learning.log_plan(data, items, d)
    assert len(data["plans"]) == 30 and data["plans"][-1]["items"][0]["name"] == "Chain rule"


def test_lesson_conflicts_validated():
    assert learning.validate_conflicts([{"claim": "Year differs", "passages": [1, 2]},
                                        {"claim": "One passage only", "passages": [1]},
                                        {"claim": "", "passages": [1, 2]}, "junk"], 3) == [
        {"claim": "Year differs", "passages": [1, 2]}]
    assert learning.validate_conflicts(None, 3) == []
    lesson = {"explanation": "The chain rule differentiates compositions of functions. [1]",
              "questions": [{"type": "recall", "question": "What?", "answer": "Compositions."}],
              "conflicts": [{"claim": "Who introduced it", "passages": ["1", "[2]"]}]}
    assert learning.validate_lesson(lesson, 2, 100)["conflicts"][0]["passages"] == [1, 2]


def test_graph_export_json_and_graphml(client):
    c = client
    c.post("/api/learn/edges", json={"action": "add", "concept": "Gradient", "requires": "Backpropagation"})
    doc = json.loads(c.post("/api/learn/graph-export", json={**WHO, "format": "json"}).json()["content"])
    assert doc["format"] == exports.GRAPH_FORMAT and len(doc["concepts"]) == 3
    assert {r["label"] for r in doc["relations"]} == {"computes", "is based on", "enables"}
    assert any(p["origin"] == "manual" for p in doc["prerequisites"]) and "mastery" in doc["concepts"][0]
    r = c.post("/api/learn/graph-export", json={"format": "graphml"}).json()
    root = ET.fromstring(r["content"])
    ns = {"g": "http://graphml.graphdrawing.org/xmlns"}
    assert len(root.findall(".//g:node", ns)) == 3
    assert len(root.findall(".//g:edge", ns)) == len(doc["relations"]) + len(doc["prerequisites"])


def test_anki_export(client):
    c = client
    q = {"type": "recall", "question": "What does the chain rule\tdo?", "answer": "Differentiates compositions."}
    c.post("/api/learn/answer", json={**WHO, "concept": "chain rule", "question": q, "given": "no idea"})
    r = c.post("/api/learn/anki", json=WHO).json()
    lines = r["content"].splitlines()
    assert lines[0] == "#separator:tab" and r["notes"] == len([x for x in lines if not x.startswith("#")])
    notes = [x.split("\t") for x in lines if not x.startswith("#")]
    assert all(len(n) == 3 for n in notes)
    assert any("mistake" in n[2] and "chain rule do?" in n[0] for n in notes)
    assert any(n[0] == "Backpropagation" and "Builds on" in n[1] for n in notes)


def test_merge_chunks_undoes_overlap():
    words = [f"w{i}" for i in range(23)]
    chunks = [" ".join(words[i:i + 10]) for i in range(0, 23, 7)]
    assert packs.merge_chunks(chunks, 3) == " ".join(words)
    assert packs.merge_chunks(chunks) == " ".join(words)
    assert packs.merge_chunks(["a b", "c d"]) == "a b c d"


def test_pack_export_then_import(client, kb, tmp_path, monkeypatch):
    monkeypatch.setenv("PACKS_DIR", str(tmp_path / "library"))
    monkeypatch.setattr(web, "ensure_model_configured", lambda: None)
    c = client
    r = c.post("/api/packs/export", json={"id": "bp-notes", "name": "Backprop notes", "style": "socratic"}).json()
    pack = json.loads(r["content"])
    assert pack["format"] == packs.PACK_FORMAT and r["sources"] == 1 and r["prerequisites"] >= 1
    assert pack["sources"][0]["url"] == "https://example.org/backprop" and "chain rule" in pack["sources"][0]["text"]
    assert pack["graph"]["concepts"] and pack["style"] == "socratic"
    assert c.post("/api/packs/export", json={"id": "Bad Id"}).status_code == 400

    kb.clear()
    learning.reset_learning_cache()
    got = c.post("/api/packs/import", json={"pack": pack, "save": True}).json()
    assert got["success"] and got["added"] >= 1 and got["seeded_edges"] >= 1
    assert [p["id"] for p in packs.list_packs()] == ["bp-notes"]
    again = c.post("/api/packs/import", json={"pack": pack, "save": True})
    assert again.status_code == 400 and "already" in again.json()["message"]
    assert c.post("/api/packs/import", json={"pack": {"id": "x"}}).status_code == 400


def test_validate_pack_keeps_text_url_and_version():
    v = packs.validate_pack({"id": "abc", "version": 3, "sources": [
        {"type": "text", "title": "t", "text": "hello", "url": "https://a.example/"},
        {"type": "text", "title": "u", "text": "bye", "url": "javascript:alert(1)"}]})
    assert v["version"] == 3 and v["sources"][0]["url"] == "https://a.example/" and "url" not in v["sources"][1]
    with pytest.raises(ValidationError):
        packs.validate_pack(None)


# ─── Local models ───────────────────────────────────────────────────────────
class FakeResp:
    def __init__(self, status=200, body=None, lines=()):
        self.status_code, self._body, self._lines = status, body or {}, lines

    def json(self):
        return self._body

    def iter_lines(self):
        return iter(self._lines)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    config.get_settings.cache_clear()
    calls = []

    def post(url, json=None, stream=False, timeout=None):
        calls.append((url, json))
        if url.endswith("/api/embed"):
            return FakeResp(body={"embeddings": [[0.1] * 16 for _ in json["input"]]})
        if stream:
            parts = [{"message": {"content": "Hel"}}, {"message": {"content": "lo"}}, {"done": True}]
            return FakeResp(lines=[__import__("json").dumps(p).encode() for p in parts])
        return FakeResp(body={"message": {"content": '{"ok": true}' if json.get("format") else "Hi there"}})

    monkeypatch.setattr(ollama.requests, "post", post)
    return calls


def test_settings_provider(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "nonsense")
    config.get_settings.cache_clear()
    assert config.get_settings().llm_provider == "gemini"
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    config.get_settings.cache_clear()
    s = config.get_settings()
    assert s.local_models and s.model_configured and not s.gemini_configured


def test_local_generation_streaming_and_json(local):
    assert llm.generate_content("hi", system="be brief") == "Hi there"
    url, body = local[-1]
    assert url == "http://localhost:11434/api/chat" and body["messages"][0]["role"] == "system"
    assert body["model"] == "qwen2.5:7b" and "format" not in body
    assert llm.generate_content("hi", json_mode=True) == '{"ok": true}' and local[-1][1]["format"] == "json"
    assert "".join(llm.stream_content("hi")) == "Hello"
    with pytest.raises(ConfigurationError):
        llm.ensure_gemini_configured()  # audio/video/images still need Gemini


def test_local_embeddings_use_nomic_prefixes(local):
    vecs = embeddings.gemini_embed(["a passage"])
    assert vecs.shape == (1, 16)
    sent = [b for u, b in local if u.endswith("/api/embed")]
    assert sent[0]["model"] == "nomic-embed-text"
    assert sent[-1]["input"] == ["search_document: a passage"]
    embeddings.gemini_embed_query("what")
    assert [b for u, b in local if u.endswith("/api/embed")][-1]["input"] == ["search_query: what"]


def test_local_dimension_mismatch_is_explained(local, monkeypatch):
    monkeypatch.setattr(ollama.requests, "post",
                        lambda url, **k: FakeResp(body={"embeddings": [[0.1] * 768 for _ in k["json"]["input"]]}))
    with pytest.raises(ConfigurationError, match="EMBED_DIM=768"):
        embeddings.gemini_embed(["x"])


def test_local_errors_are_actionable(local, monkeypatch):
    def refuse(*a, **k):
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(ollama.requests, "post", refuse)
    with pytest.raises(ConfigurationError, match="ollama serve"):
        llm.generate_content("hi")
    monkeypatch.setattr(ollama.requests, "post", lambda *a, **k: FakeResp(status=404))
    with pytest.raises(ConfigurationError, match="ollama pull qwen2.5:7b"):
        llm.generate_content("hi")
    with pytest.raises(ConfigurationError):
        ollama.generate(["file", "prompt"])


def test_ready_reports_local_models(local, kb, monkeypatch):
    tags = {"models": [{"name": "qwen2.5:7b"}, {"name": "nomic-embed-text:latest"}]}
    monkeypatch.setattr(ollama.requests, "get", lambda *a, **k: FakeResp(body=tags))
    r = TestClient(web.create_app(kb)).get("/api/ready").json()
    assert r["provider"] == "ollama" and r["local_models"]["models"] == {"qwen2.5:7b": True, "nomic-embed-text": True}
    assert r["gemini_configured"] is True
    monkeypatch.setattr(ollama.requests, "get", lambda *a, **k: FakeResp(body={"models": []}))
    assert TestClient(web.create_app(kb)).get("/api/ready").json()["gemini_configured"] is False


def test_studio_uses_local_model(local):
    assert studio.generate_content("x") == "Hi there"
