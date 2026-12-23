"""Lightweight local RAG retriever backed by Ollama embeddings (nomic-embed-text)."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any
import urllib.error
import urllib.request


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _extract_pdf_chunks(pdf_path: Path | None, chunk_chars: int = 500) -> list[str]:
    if pdf_path is None or not pdf_path.is_file():
        return []
    try:
        from pypdf import PdfReader
    except ImportError:
        return []

    try:
        reader = PdfReader(str(pdf_path))
        full_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception:
        return []

    cleaned = " ".join(full_text.split())
    if not cleaned:
        return []
    return [cleaned[i : i + chunk_chars] for i in range(0, len(cleaned), chunk_chars)]


def build_profile_chunks(profile: dict[str, Any], resume_pdf: Path | None = None) -> list[str]:
    """Build text chunks from profile highlights, GitHub projects, and resume PDF."""
    chunks: list[str] = []
    if profile.get("education"):
        chunks.append(f"Education: {profile['education']}")
    if profile.get("employment_status_note"):
        chunks.append(f"Status: {profile['employment_status_note']}")
    for item in profile.get("resume_highlights", []):
        chunks.append(f"Experience: {item}")
    for proj in profile.get("github_projects", []):
        chunks.append(f"Project: {proj}")
    for idx, pdf_chunk in enumerate(_extract_pdf_chunks(resume_pdf), start=1):
        chunks.append(f"Resume PDF chunk {idx}: {pdf_chunk}")
    return [c.strip() for c in chunks if c and c.strip()]


class LocalProfileRAG:
    """Caches embeddings in JSON and retrieves top-K chunks per question/JD."""

    def __init__(
        self,
        profile: dict[str, Any],
        embed_url: str,
        embed_model: str,
        cache_path: Path,
        resume_pdf: Path | None = None,
    ) -> None:
        self.chunks = build_profile_chunks(profile, resume_pdf=resume_pdf)
        self.embed_url = embed_url
        self.embed_model = embed_model
        self.cache_path = cache_path
        self._vectors: list[list[float]] = []

    def _embed_text(self, text: str) -> list[float] | None:
        payload = {"model": self.embed_model, "prompt": text}
        req = urllib.request.Request(
            self.embed_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                vec = data.get("embedding")
                return vec if isinstance(vec, list) and vec else None
        except (urllib.error.URLError, TimeoutError, ValueError):
            return None

    def _ensure_index(self) -> bool:
        if self._vectors and len(self._vectors) == len(self.chunks):
            return True
        if not self.chunks:
            return False

        digest = hashlib.sha256(
            json.dumps({"model": self.embed_model, "chunks": self.chunks}, sort_keys=True).encode("utf-8")
        ).hexdigest()

        if self.cache_path.is_file():
            try:
                cached = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if cached.get("digest") == digest and len(cached.get("vectors", [])) == len(self.chunks):
                    self._vectors = cached["vectors"]
                    return True
            except Exception:
                pass

        vectors: list[list[float]] = []
        for chunk in self.chunks:
            vec = self._embed_text(chunk)
            if vec is None:
                return False
            vectors.append(vec)

        self._vectors = vectors
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(
            json.dumps({"digest": digest, "vectors": vectors}),
            encoding="utf-8",
        )
        return True

    def retrieve(self, query: str, top_k: int = 3) -> list[str]:
        """Return top-K relevant profile/project chunks, or [] if embeddings are unavailable."""
        if not self._ensure_index():
            return []
        q_vec = self._embed_text(query)
        if q_vec is None:
            return []
        scored = [
            (_cosine_similarity(q_vec, vec), chunk)
            for chunk, vec in zip(self.chunks, self._vectors)
        ]
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [chunk for _, chunk in scored[:top_k]]
