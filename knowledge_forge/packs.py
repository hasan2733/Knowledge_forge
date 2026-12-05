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
"""
from __future__ import annotations

import json
import os
import re

from knowledge_forge import learning
from knowledge_forge.errors import NotFoundError, ValidationError

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
MAX_SOURCES = 30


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
            sources.append({"type": "text", "title": str(s.get("title") or "")[:120], "text": s["text"]})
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
    return {"id": data["id"], "name": str(data.get("name") or data["id"])[:80],
            "description": str(data.get("description") or "")[:400], "style": style,
            "sources": sources[:MAX_SOURCES], "prerequisites": prereqs}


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
        out.append({k: pack[k] for k in ("id", "name", "description", "style")} |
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
