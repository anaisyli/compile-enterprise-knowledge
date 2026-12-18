#!/usr/bin/env python3
"""Optional multilingual semantic vector companion index for prose evidence.

Design principles (ADR-0005 Section 8):
  - Strictly optional companion SQLite file (`02_源资料/knowledge-vectors.sqlite`),
    never required for lexical FTS5 or exact model lookup.
  - Prose only (`kind == "section"`): numeric/SKU tables stay on exact & FTS5 lookup.
  - Tracks model name, version, dims, and `content_sha256` per evidence_id so rebuilds
    only re-embed changed entries.
  - Uses standard OpenAI-compatible `/v1/embeddings` HTTP endpoint via stdlib `urllib`
    (works with OpenAI, DashScope, SiliconFlow, Ollama, etc.), with zero heavy deps.
  - Atomic swap + local read copy matching `kb_index.py` for network-share safety.
  - All vector candidates MUST still pass customer/status/visibility/correction filters.
"""

from __future__ import annotations

import argparse
import array
import hashlib
import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from kb_index import INDEX, get_evidence, index_info, local_copy, replace_with_retry


VECTOR_INDEX = Path("02_源资料/knowledge-vectors.sqlite")
CONFIG_PATH = Path("05_数据与审核/70_构建状态/kb-config.json")
VECTOR_SCHEMA_VERSION = 1
DEFAULT_BATCH_SIZE = 32
MAX_EMBED_CHARS = 1800

EmbedFn = Callable[[list[str]], list[list[float]]]


def load_vector_config(vault: Path) -> dict[str, Any]:
    """Read embedding endpoint config from kb-config.json (`vectors`) and environment variables."""
    cfg: dict[str, Any] = {}
    cfg_path = vault / CONFIG_PATH
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw.get("vectors"), dict):
                cfg.update(raw["vectors"])
        except (OSError, json.JSONDecodeError):
            pass
    api_base = str(cfg.get("api_base") or os.environ.get("EMBEDDING_API_BASE") or "").strip().rstrip("/")
    api_key = str(cfg.get("api_key") or os.environ.get("EMBEDDING_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
    model = str(cfg.get("model") or os.environ.get("EMBEDDING_MODEL") or "").strip()
    enabled = bool(cfg.get("enabled", bool(api_base and model)))
    return {
        "enabled": enabled,
        "api_base": api_base,
        "api_key": api_key,
        "model": model,
        "version": str(cfg.get("version") or "v1"),
        "timeout": int(cfg.get("timeout") or 30),
    }


def make_openai_embedder(cfg: dict[str, Any]) -> EmbedFn:
    """Create a stdlib-only callable for any OpenAI-compatible `/v1/embeddings` API."""
    base = cfg["api_base"].rstrip("/")
    url = base if base.endswith("/embeddings") else (base + "/embeddings" if base.endswith("/v1") else base + "/v1/embeddings")
    model = cfg["model"]
    api_key = cfg.get("api_key") or ""
    timeout = int(cfg.get("timeout") or 30)

    def _embed(texts: list[str]) -> list[list[float]]:
        payload = json.dumps({"model": model, "input": texts}, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Embedding 请求失败（{url}）：{exc}") from exc
        items = sorted(data.get("data") or [], key=lambda x: int(x.get("index", 0)))
        if len(items) != len(texts):
            raise RuntimeError(f"Embedding 返回条数不匹配：期望 {len(texts)}，实际 {len(items)}")
        return [[float(v) for v in item["embedding"]] for item in items]

    return _embed


def _pack_vector(vec: list[float]) -> bytes:
    """L2-normalize and serialize float32 array to compact bytes."""
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    arr = array.array("f", (v / norm for v in vec))
    return arr.tobytes()


def _dot_bytes(a: bytes, b: bytes) -> float:
    """Cosine similarity between two L2-normalized float32 byte vectors."""
    if len(a) != len(b) or not a:
        return 0.0
    try:
        import numpy as np  # type: ignore
        va = np.frombuffer(a, dtype=np.float32)
        vb = np.frombuffer(b, dtype=np.float32)
        return float(np.dot(va, vb))
    except Exception:
        aa = array.array("f")
        bb = array.array("f")
        aa.frombytes(a)
        bb.frombytes(b)
        return sum(x * y for x, y in zip(aa, bb))


def local_vector_copy(vault: Path) -> Path:
    source = vault / VECTOR_INDEX
    stat = source.stat()
    key = hashlib.sha256(str(source.resolve()).encode("utf-8")).hexdigest()[:16]
    folder = Path(tempfile.gettempdir()) / "cek-vectors"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{key}.{stat.st_size}.{stat.st_mtime_ns}.sqlite"
    if not target.is_file():
        partial = folder / f"{key}.{os.getpid()}.part"
        shutil.copyfile(source, partial)
        try:
            os.replace(partial, target)
        except OSError:
            partial.unlink(missing_ok=True)
            if not target.is_file():
                raise
        for old in folder.glob(f"{key}.*.sqlite"):
            if old != target:
                try:
                    old.unlink()
                except OSError:
                    pass
    return target


def vector_info(vault: Path) -> dict[str, Any]:
    source = vault / VECTOR_INDEX
    if not source.is_file():
        return {"exists": False, "schema_version": 0}
    conn = sqlite3.connect(local_vector_copy(vault))
    try:
        meta = dict(conn.execute("select key, value from meta").fetchall())
        return {
            "exists": True,
            "schema_version": int(meta.get("schema_version") or 0),
            "model": meta.get("model", ""),
            "version": meta.get("version", ""),
            "dims": int(meta.get("dims") or 0),
            "vector_count": int(meta.get("vector_count") or 0),
            "built_at": meta.get("built_at", ""),
        }
    except sqlite3.DatabaseError as exc:
        return {"exists": True, "schema_version": 0, "error": str(exc)}
    finally:
        conn.close()


def build_vectors(
    vault: Path,
    *,
    embed_fn: EmbedFn | None = None,
    model_name: str | None = None,
    model_version: str = "v1",
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """Build or incrementally update prose-only (`kind='section'`) vectors from knowledge-index.sqlite."""
    idx_meta = index_info(vault)
    if not idx_meta.get("exists") or idx_meta.get("needs_rebuild"):
        raise RuntimeError(f"主索引不可用或需升级，请先运行 kb_index.py build：{idx_meta.get('reason', '')}")

    cfg = load_vector_config(vault)
    model = model_name or cfg.get("model") or ""
    if embed_fn is None:
        if not (cfg.get("api_base") and model):
            raise RuntimeError("未配置 Embedding 接口（请设置 EMBEDDING_API_BASE 与 EMBEDDING_MODEL 或 kb-config.json 的 vectors 字段）")
        embed_fn = make_openai_embedder({**cfg, "model": model})
        model_version = cfg.get("version") or model_version
    elif not model:
        model = "custom-embedder"

    # Load prose-only evidence from main index.
    main_conn = sqlite3.connect(local_copy(vault))
    try:
        rows = main_conn.execute(
            "select evidence_id, doc_id, title, section, exact_text, content_sha256, status, layer "
            "from evidence where kind = 'section' and status not in ('已失效', '待重整')"
        ).fetchall()
    finally:
        main_conn.close()

    # Reuse unchanged vectors if existing companion index uses the same model & version.
    cached: dict[str, tuple[str, int, bytes]] = {}
    vec_path = vault / VECTOR_INDEX
    if vec_path.is_file():
        old_conn = sqlite3.connect(local_vector_copy(vault))
        try:
            old_meta = dict(old_conn.execute("select key, value from meta").fetchall())
            if old_meta.get("model") == model and old_meta.get("version") == model_version:
                for eid, c_hash, dims, blob in old_conn.execute(
                    "select evidence_id, content_sha256, dims, vector from evidence_vectors"
                ).fetchall():
                    cached[eid] = (c_hash, int(dims), blob)
        except sqlite3.DatabaseError:
            pass
        finally:
            old_conn.close()

    to_embed: list[tuple[str, str, str]] = []
    final_records: dict[str, tuple[str, int, bytes]] = {}
    reused = 0
    for eid, _doc_id, title, section, exact_text, c_hash, _status, _layer in rows:
        hit = cached.get(eid)
        if hit and hit[0] == c_hash:
            final_records[eid] = hit
            reused += 1
        else:
            snippet = f"{title} | {section}\n{exact_text}"[:MAX_EMBED_CHARS]
            to_embed.append((eid, c_hash, snippet))

    embedded = 0
    dims = next((rec[1] for rec in final_records.values()), 0)
    for start in range(0, len(to_embed), batch_size):
        batch = to_embed[start:start + batch_size]
        vecs = embed_fn([item[2] for item in batch])
        for (eid, c_hash, _), vec in zip(batch, vecs):
            dims = len(vec)
            final_records[eid] = (c_hash, dims, _pack_vector(vec))
            embedded += 1

    # Write atomically.
    vec_path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(suffix=".sqlite", dir=vec_path.parent)
    os.close(handle)
    temp = Path(temp_name)
    temp.unlink()
    conn = sqlite3.connect(temp)
    try:
        conn.execute("create table meta (key text primary key, value text)")
        conn.execute("create table evidence_vectors (evidence_id text primary key, content_sha256 text, dims integer, vector blob)")
        conn.executemany(
            "insert into evidence_vectors values (?,?,?,?)",
            [(eid, c_hash, d, blob) for eid, (c_hash, d, blob) in final_records.items()],
        )
        conn.executemany(
            "insert into meta values (?,?)",
            [
                ("schema_version", str(VECTOR_SCHEMA_VERSION)),
                ("model", model),
                ("version", model_version),
                ("dims", str(dims)),
                ("vector_count", str(len(final_records))),
                ("built_at", datetime.now().isoformat(timespec="seconds")),
            ],
        )
        conn.commit()
        conn.close()
        replace_with_retry(temp, vec_path)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        temp.unlink(missing_ok=True)
        raise

    return {
        "vector_index": str(vec_path),
        "model": model,
        "version": model_version,
        "dims": dims,
        "total_vectors": len(final_records),
        "reused": reused,
        "embedded": embedded,
    }


def search_vectors(
    vault: Path,
    query: str,
    *,
    limit: int = 15,
    min_score: float = 0.25,
    embed_fn: EmbedFn | None = None,
) -> list[dict[str, Any]]:
    """Return top prose evidence records ranked by cosine similarity.

    Gracefully returns [] when no companion vector index or embedding backend is configured.
    """
    vec_path = vault / VECTOR_INDEX
    if not vec_path.is_file() or not (vault / INDEX).is_file():
        return []
    info = vector_info(vault)
    if not info.get("exists") or info.get("vector_count", 0) == 0:
        return []

    if embed_fn is None:
        cfg = load_vector_config(vault)
        if not (cfg.get("enabled") and cfg.get("api_base") and (cfg.get("model") or info.get("model"))):
            return []
        cfg["model"] = cfg.get("model") or info.get("model")
        embed_fn = make_openai_embedder(cfg)

    try:
        q_vecs = embed_fn([query[:MAX_EMBED_CHARS]])
        if not q_vecs:
            return []
        q_bytes = _pack_vector(q_vecs[0])
    except Exception:
        return []

    conn = sqlite3.connect(local_vector_copy(vault))
    try:
        scored: list[tuple[float, str, str]] = []
        for eid, c_hash, blob in conn.execute("select evidence_id, content_sha256, vector from evidence_vectors").fetchall():
            sim = _dot_bytes(q_bytes, blob)
            if sim >= min_score:
                scored.append((sim, eid, c_hash))
    finally:
        conn.close()

    if not scored:
        return []
    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[:limit]
    ev_map = get_evidence(vault, [eid for _, eid, _ in top])
    hits: list[dict[str, Any]] = []
    for sim, eid, c_hash in top:
        ev = ev_map.get(eid)
        if not ev:
            continue
        # Skip stale vector if main index evidence content changed.
        if ev.get("content_sha256") and c_hash and ev["content_sha256"] != c_hash:
            continue
        ev_copy = {**ev, "match_mode": "vector", "score": round(sim, 4)}
        hits.append(ev_copy)
    return hits


def main() -> int:
    parser = argparse.ArgumentParser(description="Build or inspect optional prose semantic vectors for a vault.")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("--project", required=True)
    b.add_argument("--model", help="Override embedding model name")
    i = sub.add_parser("info")
    i.add_argument("--project", required=True)
    args = parser.parse_args()
    vault = Path(args.project).resolve()
    if args.command == "build":
        res = build_vectors(vault, model_name=args.model)
    else:
        res = vector_info(vault)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
