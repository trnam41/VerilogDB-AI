"""Train a compact bilingual (Vietnamese + English) Latent Semantic Indexing (SVD)
+ BM25 retrieval model over the verified VerilogDB knowledge base.

Exports pure-Python-readable binary float32 vectors + JSON vocabulary so runtime
search in `agent/knowledge_matcher.py` runs in <5ms with zero external dependencies.
"""
from __future__ import annotations

from array import array
from collections import Counter
import json
import math
from pathlib import Path
import re
import unicodedata
import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DB_PATH = ROOT / "knowledge_base" / "hardware_db.json"
ART_DIR = HERE / "artifacts"
META_PATH = ART_DIR / "semantic_rag_meta.json"
VEC_PATH = ART_DIR / "semantic_rag_vecs.bin"

STOPWORDS = {
    "va", "thi", "la", "cac", "cho", "co", "the", "duoc", "mot", "trong", "cua", "khi", "voi", "tren",
    "tai", "den", "tu", "neu", "khong", "hoac", "nhung", "nay", "do", "ra", "vao", "theo", "bang",
    "the", "a", "an", "and", "or", "to", "of", "in", "with", "is", "for", "on", "at", "by", "from",
    "that", "this", "be", "are", "as", "it", "an", "if", "when", "will", "should", "must", "can",
    "module", "thiet", "ke", "mach", "design", "implement", "write", "verilog", "topmodule", "chi", "tiet", "goc",
}


def fold_vi(text: str) -> str:
    text = text.replace("đ", "d").replace("Đ", "D")
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()


def extract_terms(text: str) -> list[str]:
    clean = fold_vi(text)
    # Split camelCase and snake_case identifiers into meaningful hardware tokens too
    clean = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    clean = fold_vi(clean).replace("_", " ")
    toks = [t for t in re.findall(r"[a-z0-9]+", clean) if len(t) >= 2 and not t.isdigit() and t not in STOPWORDS]
    bigrams = [f"{a}_{b}" for a, b in zip(toks, toks[1:])]
    return toks + bigrams


def train_semantic_index(dim: int = 96, max_vocab: int = 5500) -> dict:
    entries = json.loads(DB_PATH.read_text(encoding="utf-8"))
    n_docs = len(entries)
    if n_docs == 0:
        raise RuntimeError("hardware_db.json is empty.")

    doc_tokens: list[Counter] = []
    df = Counter()

    for e in entries:
        text = " ".join([
            str(e.get("name") or "") * 2,
            str(e.get("module_name") or "") * 2,
            str(e.get("category") or ""),
            " ".join(e.get("keywords") or []),
            str(e.get("spec_vi") or ""),
            str(e.get("spec") or ""),
        ])
        tf = Counter(extract_terms(text))
        doc_tokens.append(tf)
        for term in tf:
            df[term] += 1

    # Select informative bilingual terms appearing in at least 2 docs and <65% of corpus
    candidates = [
        (term, count)
        for term, count in df.items()
        if 2 <= count <= max(3, int(0.65 * n_docs))
    ]
    candidates.sort(key=lambda x: x[1], reverse=True)
    vocab_terms = [t for t, _ in candidates[:max_vocab]]
    vocab = {t: i for i, t in enumerate(vocab_terms)}
    v_size = len(vocab)

    idf = np.zeros(v_size, dtype=np.float32)
    for t, i in vocab.items():
        idf[i] = math.log((n_docs + 1.0) / (df[t] + 0.5)) + 1.0

    # Construct sublinear TF-IDF document-term matrix (n_docs x v_size)
    mat = np.zeros((n_docs, v_size), dtype=np.float32)
    for d_idx, tf in enumerate(doc_tokens):
        for term, cnt in tf.items():
            v_idx = vocab.get(term)
            if v_idx is not None:
                mat[d_idx, v_idx] = (1.0 + math.log(cnt)) * idf[v_idx]
        norm = np.linalg.norm(mat[d_idx])
        if norm > 1e-8:
            mat[d_idx] /= norm

    # Truncated SVD via randomized / full SVD: mat ~ U * S * Vt
    u, s, vt = np.linalg.svd(mat, full_matrices=False)
    k = min(dim, len(s))
    # Query projection matrix P = V_k (v_size x k), Doc embeddings D = normalize(U_k * S_k) (n_docs x k)
    doc_emb = (u[:, :k] * s[:k]).astype(np.float32)
    doc_norms = np.linalg.norm(doc_emb, axis=1, keepdims=True)
    doc_emb = np.divide(doc_emb, np.maximum(doc_norms, 1e-8))

    proj = vt[:k, :].T.astype(np.float32)  # shape: (v_size, k)

    ART_DIR.mkdir(parents=True, exist_ok=True)
    # Pack doc_emb followed by proj in a single compact float32 binary file
    buf = array("f")
    buf.frombytes(doc_emb.tobytes())
    buf.frombytes(proj.tobytes())
    with VEC_PATH.open("wb") as f:
        buf.tofile(f)

    meta = {
        "n_docs": n_docs,
        "vocab_size": v_size,
        "dim": int(k),
        "explained_energy": round(float(np.sum(s[:k] ** 2) / max(float(np.sum(s ** 2)), 1e-8)), 4),
        "doc_ids": [e["id"] for e in entries],
        "vocab": vocab,
        "idf": [round(float(x), 5) for x in idf],
    }
    META_PATH.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return {
        "n_docs": n_docs,
        "vocab_size": v_size,
        "dim": int(k),
        "explained_energy": meta["explained_energy"],
        "vec_bytes": VEC_PATH.stat().st_size,
    }


if __name__ == "__main__":
    info = train_semantic_index()
    print(json.dumps(info, indent=2))
