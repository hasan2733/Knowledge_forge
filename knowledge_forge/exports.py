"""Open formats for what the tutor knows: the concept graph (JSON, GraphML) and Anki cards.

Everything here is a pure function of the study path, the graph and a learner's state, so the
same data the planner uses can be inspected, diffed, shared and loaded into other tools.
"""
from __future__ import annotations

import html
import time
from xml.sax.saxutils import escape, quoteattr

from knowledge_forge import learning

GRAPH_FORMAT = "knowledgeforge-graph/1"


def graph_document(path: dict, graph: dict, data: dict | None = None) -> dict:
    """Concepts, the graph's own relations and the prerequisite links the study order uses."""
    ids = set(path["concepts"])
    rank = {cid: i + 1 for i, cid in enumerate(path["order"])}
    concepts = []
    for cid in path["order"]:
        c = path["concepts"][cid]
        row = {"id": cid, "name": c["name"], "type": c["type"], "description": c.get("description", ""),
               "aliases": c.get("aliases", []), "importance": c.get("importance", 0), "position": rank[cid]}
        if data is not None:
            s = data["concepts"].get(cid) or {}
            row["mastery"] = round(learning.mastery(data, cid), 3)
            row["attempts"] = s.get("attempts", 0)
            row["interval_days"] = s.get("interval")
            row["due"] = s.get("due")
        concepts.append(row)
    relations = [{"source": e["source"], "target": e["target"], "label": e["label"], "weight": e.get("weight", 1)}
                 for e in graph["edges"] if e["source"] in ids and e["target"] in ids]
    prereqs = [{"concept": cid, "requires": p, **learning.link_info(path, cid, p)}
               for cid in path["order"] for p in path["requires"].get(cid, [])]
    return {"format": GRAPH_FORMAT, "exported_at": time.time(), "concepts": concepts, "relations": relations,
            "prerequisites": prereqs, "edits": learning.load_overrides()}


def graphml(doc: dict) -> str:
    """GraphML for Gephi, yEd, Cytoscape or networkx. Prerequisite links point from the prerequisite."""
    node_keys = [("name", "string"), ("type", "string"), ("description", "string"), ("position", "int"),
                 ("importance", "double"), ("mastery", "double")]
    edge_keys = [("kind", "string"), ("label", "string"), ("weight", "double"), ("origin", "string")]
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<graphml xmlns="http://graphml.graphdrawing.org/xmlns">']
    out += [f'  <key id="n_{k}" for="node" attr.name="{k}" attr.type="{t}"/>' for k, t in node_keys]
    out += [f'  <key id="e_{k}" for="edge" attr.name="{k}" attr.type="{t}"/>' for k, t in edge_keys]
    out.append('  <graph id="knowledgeforge" edgedefault="directed">')
    for c in doc["concepts"]:
        out.append(f"    <node id={quoteattr(c['id'])}>")
        for k, _ in node_keys:
            if c.get(k) is not None:
                out.append(f'      <data key="n_{k}">{escape(str(c[k]))}</data>')
        out.append("    </node>")

    def edge(i, source, target, attrs):
        out.append(f'    <edge id="e{i}" source={quoteattr(source)} target={quoteattr(target)}>')
        for k, v in attrs.items():
            if v is not None:
                out.append(f'      <data key="e_{k}">{escape(str(v))}</data>')
        out.append("    </edge>")

    i = 0
    for r in doc["relations"]:
        edge(i, r["source"], r["target"], {"kind": "relation", "label": r["label"], "weight": r["weight"]})
        i += 1
    for p in doc["prerequisites"]:
        edge(i, p["requires"], p["concept"], {"kind": "prerequisite", "label": "comes before", "origin": p["origin"]})
        i += 1
    out += ["  </graph>", "</graphml>", ""]
    return "\n".join(out)


def _cell(text: str) -> str:
    return html.escape(str(text or ""), quote=False).replace("\t", " ").replace("\r", "").replace("\n", "<br>")


def anki_tsv(path: dict, data: dict) -> tuple[str, int]:
    """Tab-separated notes Anki imports directly (File > Import). Returns ``(text, number of notes)``.

    One note per concept (name on the front; description and prerequisites on the back), plus one per
    recent mistake (the question on the front; what was missed on the back). Anki's own scheduler,
    including FSRS, takes over from there.
    """
    lines = ["#separator:tab", "#html:true", "#notetype:Basic", "#deck:KnowledgeForge", "#tags column:3"]
    n = 0
    for i, cid in enumerate(path["order"], 1):
        c = path["concepts"][cid]
        back = _cell(c.get("description"))
        before = [path["concepts"][p]["name"] for p in path["requires"].get(cid, [])]
        if before:
            back += f"<br><br><i>Builds on:</i> {_cell(', '.join(before))}"
        if not back:
            continue
        tags = f"knowledgeforge concept order::{i:03d}"
        if learning.mastery(data, cid) < learning.READY and (data["concepts"].get(cid) or {}).get("attempts"):
            tags += " weak"
        lines.append(f"{_cell(c['name'])}\t{back}\t{tags}")
        n += 1
    seen = set()
    for m in reversed(data.get("mistakes", [])):
        q = m.get("question", "").strip()
        if not q or q in seen or m.get("concept") not in path["concepts"]:
            continue
        seen.add(q)
        back = "; ".join(m.get("missing") or []) or "Review this in KnowledgeForge."
        name = path["concepts"][m["concept"]]["name"]
        lines.append(f"{_cell(q)}\t{_cell(back)}<br><br><i>{_cell(name)}</i>\tknowledgeforge mistake")
        n += 1
    return "\n".join(lines) + "\n", n
