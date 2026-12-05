"""Domain packs: a ready-made set of sources, a default teaching style and prerequisite seeds.

A pack is one JSON file in ``packs/`` (or ``PACKS_DIR``)::

    {
      "id": "ml-fundamentals",
      "name": "ML fundamentals",
      "description": "...",
      "style": "first_principles",              # default Learn style: one of learning.MODES
      "sources": [{"type": "web", "url": "https://..."},
                  {"type": "text", "title": "...", "text": "..."}],
      "prerequisites": [{"concept": "Backpropagation", "requires": ["Chain rule", "Gradient"]}]
    }

Installing a pack ingests its sources like any other source and records its prerequisites as
edge overrides. Seeds match concepts by normalised name, so they only take effect for concepts
the knowledge graph actually extracts; the model and the graph still decide everything else.

``export_pack`` writes the current knowledge base back out in the same format: every source's
text (so importing works offline, with the original URL kept for reference), the full
prerequisite set behind the current study order, and the concept graph for people to inspect.
"""
from __future__ import annotations

import json
import os
import re

from knowledge_forge import learning
from knowledge_forge.config import get_settings
from knowledge_forge.errors import NotFoundError, ValidationError

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
MAX_SOURCES = 500
PACK_FORMAT = "knowledgeforge-pack/1"


def packs_dir() -> str:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.environ.get("PACKS_DIR") or os.path.join(root, "packs")


def validate_pack(data) -> dict:
    if not isinstance(data, dict) or not _ID_RE.match(str(data.get("id", ""))):
        raise ValidationError("A pack needs an 'id' of lowercase letters, digits and dashes.")
    sources = []
    for s in data.get("sources") or []:
        if not isinstance(s, dict):
            continue
        if s.get("type") == "text" and isinstance(s.get("text"), str) and s["text"].strip():
            src = {"type": "text", "title": str(s.get("title") or "")[:500], "text": s["text"]}
            if isinstance(s.get("url"), str) and s["url"].startswith("https://"):
                src["url"] = s["url"][:2000]
            sources.append(src)
        elif s.get("type") in ("web", "youtube") and isinstance(s.get("url"), str) and s["url"].startswith("https://"):
            sources.append({"type": s["type"], "url": s["url"][:2000]})
    if not sources:
        raise ValidationError(f"Pack '{data['id']}' has no usable sources.")
    prereqs = []
    for p in data.get("prerequisites") or []:
        if isinstance(p, dict) and isinstance(p.get("concept"), str) and isinstance(p.get("requires"), list):
            prereqs.append({"concept": p["concept"][:80],
                            "requires": [r[:80] for r in p["requires"] if isinstance(r, str)][:10]})
    style = data.get("style") if data.get("style") in learning.MODES else "first_principles"
    version = data.get("version") if isinstance(data.get("version"), int) and data["version"] > 0 else 1
    pack = {"id": data["id"], "name": str(data.get("name") or data["id"])[:80], "version": version,
            "description": str(data.get("description") or "")[:400], "style": style,
            "sources": sources[:MAX_SOURCES], "prerequisites": prereqs[:2000]}
    if isinstance(data.get("graph"), dict):
        pack["graph"] = data["graph"]
    return pack


def list_packs() -> list[dict]:
    out = []
    d = packs_dir()
    if not os.path.isdir(d):
        return out
    for name in sorted(os.listdir(d)):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                pack = validate_pack(json.load(f))
        except (OSError, ValueError, ValidationError):
            continue
        out.append({k: pack[k] for k in ("id", "name", "description", "style", "version")} |
                   {"sources": len(pack["sources"]), "prerequisites": len(pack["prerequisites"])})
    return out


def load_pack(pack_id: str) -> dict:
    if not isinstance(pack_id, str) or not _ID_RE.match(pack_id):
        raise ValidationError("Unknown pack id.")
    path = os.path.join(packs_dir(), f"{pack_id}.json")
    try:
        with open(path, encoding="utf-8") as f:
            return validate_pack(json.load(f))
    except FileNotFoundError as exc:
        raise NotFoundError(f"No pack called '{pack_id}'.") from exc
    except ValueError as exc:
        raise ValidationError(f"Pack '{pack_id}' is not valid JSON.") from exc


def install_pack(pack: dict, ingest) -> dict:
    """Ingest every source with ``ingest(source_dict) -> (label, added, error)`` and seed prerequisites."""
    results = []
    for s in pack["sources"]:
        label, added, error = ingest(s)
        results.append({"source": label, "added": added, "error": error})
    seeded = 0
    for p in pack["prerequisites"]:
        for r in p["requires"]:
            try:
                learning.edit_edge("add", p["concept"], r)
                seeded += 1
            except ValidationError:
                continue
    return {"pack": pack["id"], "style": pack["style"], "sources": results, "seeded_edges": seeded,
            "added": sum(r["added"] for r in results), "failed": sum(1 for r in results if r["error"])}


def merge_chunks(chunks: list[str], overlap: int | None = None) -> str:
    """Rebuild a source's text from its overlapping chunks by dropping each repeated lead-in.

    Tries the configured overlap first (the usual case) and otherwise the longest shared run."""
    words: list[str] = []
    for chunk in chunks:
        nxt = chunk.split()
        k = overlap if overlap and overlap <= min(len(words), len(nxt)) else 0
        if not k or words[-k:] != nxt[:k]:
            k = min(len(words), len(nxt))
            while k and words[-k:] != nxt[:k]:
                k -= 1
        words.extend(nxt[k:])
    return " ".join(words)


def export_pack(kb, meta: dict, path: dict | None = None, graph_doc: dict | None = None, sources=None) -> dict:
    """The knowledge base (or the ``sources`` subset) as a pack another install can import."""
    pid = str(meta.get("id") or "").strip().lower()
    if not _ID_RE.match(pid):
        raise ValidationError("Give the pack an id of lowercase letters, digits and dashes.")
    out_sources = []
    for src in kb.list_sources():
        name = src["source"]
        if sources and name not in sources:
            continue
        text = merge_chunks([c["text"] for c in kb.list_chunks(name)], get_settings().chunk_overlap)
        if not text:
            continue
        entry = {"type": "text", "title": name, "text": text}
        if name.startswith("https://"):
            entry["url"] = name
        out_sources.append(entry)
    if not out_sources:
        raise ValidationError("There are no sources to put in a pack.")
    prereqs = []
    if path:
        for cid in path["order"]:
            req = path["requires"].get(cid, [])
            if req:
                prereqs.append({"concept": path["concepts"][cid]["name"],
                                "requires": [path["concepts"][p]["name"] for p in req]})
    pack = {"format": PACK_FORMAT, "id": pid, "name": str(meta.get("name") or pid)[:80],
            "version": meta.get("version") if isinstance(meta.get("version"), int) else 1,
            "description": str(meta.get("description") or "")[:400],
            "style": meta.get("style") if meta.get("style") in learning.MODES else "first_principles",
            "sources": out_sources[:MAX_SOURCES], "prerequisites": prereqs}
    if graph_doc:
        pack["graph"] = {k: graph_doc[k] for k in ("concepts", "relations", "prerequisites")}
    return pack


def save_pack(pack: dict) -> str:
    """Add an imported pack to the local library. Refuses to overwrite a pack with the same id."""
    d = packs_dir()
    path = os.path.join(d, f"{pack['id']}.json")
    if os.path.exists(path):
        raise ValidationError(f"A pack called '{pack['id']}' is already in your library.")
    os.makedirs(d, exist_ok=True)
    with open(path, "x", encoding="utf-8") as f:
        json.dump(pack, f, ensure_ascii=False, indent=1)
    return path
