"""Retrieval API on ParadeDB for Auditing (`search_hybrid`, `expand_context`, `query_table`, `build_document_map`)."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from backend.indexing.config import IndexingConfig
from backend.indexing.db import get_connection
from backend.indexing.embedder import Embedder
from backend.indexing.schemas import (
    ClusterMember,
    DocumentMap,
    SearchHit,
    SimilarChunkPair,
    TopicCluster,
    UnitContext,
)
from backend.indexing.tokenizer import tokenize_for_bm25

_NOISY_KEYWORD_RE = re.compile(r"^[\d.,:/\-]+$")


def _vec_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.8f}" for x in vec) + "]"


def _row_to_hit(row: tuple[Any, ...]) -> SearchHit:
    return SearchHit(
        unit_id=row[0],
        doc_id=row[1],
        source_file=row[2],
        unit_type=row[3],
        heading_path=list(row[4] or []),
        raw_content=row[5],
        source_block_ids=list(row[6] or []),
        table_block_id=row[7],
        image_path=row[8],
        location=dict(row[9] or {}),
        is_deprecated=bool(row[10]),
        bm25_score=float(row[11] or 0.0),
        vec_sim=float(row[12] or 0.0),
        rrf_score=float(row[13] or 0.0),
    )


def search_hybrid(
    config: IndexingConfig,
    embedder: Embedder,
    document_set_id: str,
    query: str,
    *,
    top_k: int = 10,
    doc_ids: list[str] | None = None,
    include_deprecated: bool = False,
    per_doc_cap: int | None = None,
    rrf_k: int | None = None,
    candidate_limit: int = 50,
) -> list[SearchHit]:
    """Run BM25 (`pdb.whitespace`) + `pgvector` HNSW + RRF + optional Per-Doc Cap in 1 SQL query."""
    q_tokens = tokenize_for_bm25(query)
    q_vec = _vec_literal(embedder.embed_query(query))
    eff_rrf_k = rrf_k if rrf_k is not None else config.rrf_k
    eff_cap = per_doc_cap if per_doc_cap is not None else config.per_doc_cap

    sql = """
    WITH bm25_hits AS (
        SELECT
            id,
            pdb.score(id) AS bm25_score,
            ROW_NUMBER() OVER (ORDER BY pdb.score(id) DESC) AS bm25_rank
        FROM units
        WHERE document_set_id = %(set_id)s
          AND (%(q)s <> '' AND (heading_tokens ||| %(q)s OR content_tokens ||| %(q)s))
          AND (%(inc_dep)s OR is_deprecated = FALSE)
          AND (%(doc_ids)s::text[] IS NULL OR doc_id = ANY(%(doc_ids)s::text[]))
        ORDER BY bm25_score DESC
        LIMIT %(cand_limit)s
    ),
    vec_hits AS (
        SELECT
            id,
            1 - (embedding <=> %(vec)s::vector) AS vec_sim,
            ROW_NUMBER() OVER (ORDER BY embedding <=> %(vec)s::vector ASC) AS vec_rank
        FROM units
        WHERE document_set_id = %(set_id)s
          AND (%(inc_dep)s OR is_deprecated = FALSE)
          AND (%(doc_ids)s::text[] IS NULL OR doc_id = ANY(%(doc_ids)s::text[]))
        ORDER BY embedding <=> %(vec)s::vector ASC
        LIMIT %(cand_limit)s
    ),
    fused AS (
        SELECT
            COALESCE(b.id, v.id) AS id,
            COALESCE(b.bm25_score, 0.0) AS bm25_score,
            COALESCE(v.vec_sim, 0.0) AS vec_sim,
            COALESCE(1.0 / (%(rrf_k)s + b.bm25_rank), 0.0)
              + COALESCE(1.0 / (%(rrf_k)s + v.vec_rank), 0.0) AS rrf_score
        FROM bm25_hits b
        FULL OUTER JOIN vec_hits v ON b.id = v.id
    ),
    capped AS (
        SELECT
            u.unit_id, u.doc_id, d.source_file, u.unit_type, u.heading_path,
            u.raw_content, u.source_block_ids, u.table_block_id, u.image_path,
            u.location, u.is_deprecated,
            f.bm25_score, f.vec_sim, f.rrf_score,
            ROW_NUMBER() OVER (PARTITION BY u.doc_id ORDER BY f.rrf_score DESC) AS doc_rn
        FROM fused f
        JOIN units u ON u.id = f.id
        JOIN documents d ON d.document_set_id = u.document_set_id AND d.doc_id = u.doc_id
    )
    SELECT
        unit_id, doc_id, source_file, unit_type, heading_path,
        raw_content, source_block_ids, table_block_id, image_path,
        location, is_deprecated, bm25_score, vec_sim, rrf_score
    FROM capped
    WHERE (%(cap)s <= 0 OR doc_rn <= %(cap)s)
    ORDER BY rrf_score DESC
    LIMIT %(top_k)s;
    """

    with get_connection(config.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order;")
            cur.execute(
                sql,
                {
                    "set_id": document_set_id,
                    "q": q_tokens,
                    "vec": q_vec,
                    "inc_dep": include_deprecated,
                    "doc_ids": doc_ids,
                    "cand_limit": max(top_k, candidate_limit),
                    "rrf_k": eff_rrf_k,
                    "cap": eff_cap,
                    "top_k": top_k,
                },
            )
            return [_row_to_hit(r) for r in cur.fetchall()]


def expand_context(
    config: IndexingConfig,
    document_set_id: str,
    unit_id: str,
) -> UnitContext | None:
    """Fetch a unit's raw content, its document's global notes, and all 1-hop `edges` neighbors."""
    with get_connection(config.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    u.unit_id, u.doc_id, d.source_file, u.unit_type, u.heading_path,
                    u.raw_content, u.source_block_ids, u.table_block_id, u.image_path,
                    u.location, u.is_deprecated, 0.0, 0.0, 0.0, d.doc_global_notes
                FROM units u
                JOIN documents d ON d.document_set_id = u.document_set_id AND d.doc_id = u.doc_id
                WHERE u.document_set_id = %s AND u.unit_id = %s
                """,
                (document_set_id, unit_id),
            )
            row = cur.fetchone()
            if row is None:
                return None
            hit = _row_to_hit(row[:14])
            global_notes = str(row[14] or "")

            cur.execute(
                """
                SELECT
                    e.edge_type,
                    CASE WHEN e.src_unit_id = %(uid)s THEN 'outgoing' ELSE 'incoming' END AS direction,
                    u.unit_id, u.doc_id, u.unit_type, u.heading_path,
                    u.raw_content, u.image_path, u.location, u.is_deprecated
                FROM edges e
                JOIN units u
                  ON u.document_set_id = e.document_set_id
                 AND u.unit_id = CASE WHEN e.src_unit_id = %(uid)s THEN e.dst_unit_id ELSE e.src_unit_id END
                WHERE e.document_set_id = %(set_id)s
                  AND (e.src_unit_id = %(uid)s OR e.dst_unit_id = %(uid)s)
                ORDER BY u.unit_order ASC
                """,
                {"set_id": document_set_id, "uid": unit_id},
            )
            neighbors = [
                {
                    "edge_type": r[0],
                    "direction": r[1],
                    "unit_id": r[2],
                    "doc_id": r[3],
                    "unit_type": r[4],
                    "heading_path": list(r[5] or []),
                    "raw_content": r[6],
                    "image_path": r[7],
                    "location": dict(r[8] or {}),
                    "is_deprecated": bool(r[9]),
                }
                for r in cur.fetchall()
            ]
            return UnitContext(unit=hit, doc_global_notes=global_notes, neighbors=neighbors)


def query_table(
    config: IndexingConfig,
    document_set_id: str,
    doc_id: str,
    table_block_id: str,
    *,
    keyword: str | None = None,
    start_row: int = 0,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Query rows of a large table from `table_rows` (or fallback to `units` for <=200-row tables)."""
    kw = (keyword or "").strip()
    with get_connection(config.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT row_index, headers, row_data, location
                FROM table_rows
                WHERE document_set_id = %(set_id)s
                  AND doc_id = %(doc_id)s
                  AND table_block_id = %(tid)s
                  AND row_index >= %(start_row)s
                  AND (%(kw)s = '' OR row_data::text ILIKE %(kw_like)s)
                ORDER BY row_index ASC
                LIMIT %(limit)s
                """,
                {
                    "set_id": document_set_id,
                    "doc_id": doc_id,
                    "tid": table_block_id,
                    "start_row": max(0, start_row),
                    "kw": kw,
                    "kw_like": f"%{kw}%",
                    "limit": max(1, limit),
                },
            )
            rows = cur.fetchall()
            if rows:
                return [
                    {
                        "row_index": int(r[0]),
                        "headers": list(r[1] or []),
                        "row_data": dict(r[2] or {}),
                        "location": dict(r[3] or {}),
                    }
                    for r in rows
                ]

            # Fallback for small/medium tables stored directly inside `units`
            cur.execute(
                """
                SELECT unit_id, raw_content, location
                FROM units
                WHERE document_set_id = %(set_id)s
                  AND doc_id = %(doc_id)s
                  AND table_block_id = %(tid)s
                  AND (%(kw)s = '' OR raw_content ILIKE %(kw_like)s)
                ORDER BY unit_order ASC
                LIMIT %(limit)s
                """,
                {
                    "set_id": document_set_id,
                    "doc_id": doc_id,
                    "tid": table_block_id,
                    "kw": kw,
                    "kw_like": f"%{kw}%",
                    "limit": max(1, limit),
                },
            )
            return [
                {"unit_id": r[0], "raw_content": r[1], "location": dict(r[2] or {})}
                for r in cur.fetchall()
            ]


def _connected_components(
    node_ids: set[str],
    edges: list[tuple[str, str, float]],
) -> list[tuple[set[str], list[tuple[str, str, float]]]]:
    """Find connected components (nodes + internal edges) of an undirected similarity graph."""
    adj: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for u, v, w in edges:
        adj[u].append((v, w))
        adj[v].append((u, w))

    visited: set[str] = set()
    comps: list[tuple[set[str], list[tuple[str, str, float]]]] = []
    for start in node_ids:
        if start in visited:
            continue
        stack = [start]
        comp_nodes: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            comp_nodes.add(cur)
            for nxt, _ in adj.get(cur, ()):
                if nxt not in visited:
                    stack.append(nxt)
        comp_edges = [(u, v, w) for (u, v, w) in edges if u in comp_nodes and v in comp_nodes]
        comps.append((comp_nodes, comp_edges))
    return comps


def _split_oversized_component(
    comp_nodes: set[str],
    comp_edges: list[tuple[str, str, float]],
    *,
    max_cluster_size: int,
    depth: int = 0,
) -> list[tuple[set[str], list[tuple[str, str, float]]]]:
    """Adaptively split a snowballed cluster (> max_cluster_size) by raising its edge threshold."""
    if len(comp_nodes) <= max_cluster_size or not comp_edges or depth >= 3:
        return [(comp_nodes, comp_edges)]

    weights = [w for _, _, w in comp_edges]
    lo, hi = min(weights), max(weights)
    if hi - lo < 1e-4:
        return [(comp_nodes, comp_edges)]

    cutoff = lo + (hi - lo) * 0.45
    tighter_edges = [(u, v, w) for (u, v, w) in comp_edges if w >= cutoff]
    if not tighter_edges or len(tighter_edges) == len(comp_edges):
        return [(comp_nodes, comp_edges)]

    active_nodes = {u for u, _, _ in tighter_edges} | {v for _, v, _ in tighter_edges}
    sub_comps = _connected_components(active_nodes, tighter_edges)
    out: list[tuple[set[str], list[tuple[str, str, float]]]] = []
    for sn, se in sub_comps:
        out.extend(_split_oversized_component(sn, se, max_cluster_size=max_cluster_size, depth=depth + 1))
    return out


def _build_similarity_clusters(
    pairs: list[SimilarChunkPair],
    *,
    max_cluster_size: int = 15,
    max_clusters: int = 50,
) -> list[TopicCluster]:
    """Group cross-doc `SimilarChunkPair`s into dynamic `TopicCluster`s via graph components."""
    if not pairs:
        return []

    node_meta: dict[str, ClusterMember] = {}
    edges: list[tuple[str, str, float]] = []
    for p in pairs:
        if p.unit_a_id not in node_meta:
            node_meta[p.unit_a_id] = ClusterMember(
                unit_id=p.unit_a_id,
                doc_id=p.doc_a,
                heading_path=p.heading_a,
                snippet=p.snippet_a,
            )
        if p.unit_b_id not in node_meta:
            node_meta[p.unit_b_id] = ClusterMember(
                unit_id=p.unit_b_id,
                doc_id=p.doc_b,
                heading_path=p.heading_b,
                snippet=p.snippet_b,
            )
        edges.append((p.unit_a_id, p.unit_b_id, p.similarity))

    raw_comps = _connected_components(set(node_meta.keys()), edges)
    final_comps: list[tuple[set[str], list[tuple[str, str, float]]]] = []
    for cn, ce in raw_comps:
        final_comps.extend(_split_oversized_component(cn, ce, max_cluster_size=max_cluster_size))

    clusters: list[TopicCluster] = []
    for cn, ce in final_comps:
        members = sorted((node_meta[uid] for uid in cn), key=lambda m: (m.doc_id, m.unit_id))
        doc_ids = sorted({m.doc_id for m in members})
        if len(doc_ids) < 2 or not ce:
            continue
        sims = [w for _, _, w in ce]
        clusters.append(
            TopicCluster(
                cluster_id="",
                doc_ids=doc_ids,
                members=members[:max_cluster_size],
                max_similarity=round(max(sims), 4),
                avg_similarity=round(sum(sims) / len(sims), 4),
            )
        )

    clusters.sort(key=lambda c: (c.max_similarity, len(c.doc_ids), c.avg_similarity), reverse=True)
    capped = clusters[: max(1, max_clusters)]
    for idx, cl in enumerate(capped, start=1):
        cl.cluster_id = f"C-{idx:03d}"
    return capped


def build_document_map(
    config: IndexingConfig,
    document_set_id: str,
    *,
    target_doc_ids: list[str] | None = None,
    top_keywords: int = 40,
    top_pairs: int = 100,
    sim_threshold: float | None = None,
    neighbors_per_unit: int = 5,
    max_edges: int = 500,
    cluster_max_size: int = 15,
    max_clusters: int = 50,
) -> DocumentMap:
    """Build `DocumentMap` (`Table of Contents` + `Cross-Doc Keywords` + `Similar Chunks` + `Clusters`).

    Supports both Full Audit (`target_doc_ids=None`) and Delta Audit (`target_doc_ids=[new_docs]`).
    """
    eff_thresh = sim_threshold if sim_threshold is not None else config.similar_chunk_threshold
    target_set = set(target_doc_ids) if target_doc_ids else None

    with get_connection(config.database_url) as conn:
        with conn.cursor() as cur:
            # 1. Cross-Doc Similar Chunks using Approximate k-NN (JOIN LATERAL + HNSW)
            cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order;")
            cur.execute(
                """
                SELECT
                    u1.unit_id, u1.doc_id, u1.heading_path, LEFT(u1.raw_content, 240),
                    u2.unit_id, u2.doc_id, u2.heading_path, LEFT(u2.raw_content, 240),
                    u2.sim
                FROM units u1
                JOIN LATERAL (
                    SELECT
                        u2.unit_id, u2.doc_id, u2.heading_path, u2.raw_content,
                        1 - (u2.embedding <=> u1.embedding) AS sim
                    FROM units u2
                    WHERE u2.document_set_id = %(set_id)s
                      AND u2.is_deprecated = FALSE
                      AND u2.doc_id <> u1.doc_id
                      AND (%(target_ids)s::text[] IS NOT NULL OR u1.doc_id < u2.doc_id)
                    ORDER BY u2.embedding <=> u1.embedding ASC
                    LIMIT %(k)s
                ) u2 ON TRUE
                WHERE u1.document_set_id = %(set_id)s
                  AND u1.is_deprecated = FALSE
                  AND (%(target_ids)s::text[] IS NULL OR u1.doc_id = ANY(%(target_ids)s::text[]))
                  AND u2.sim >= %(thresh)s
                ORDER BY u2.sim DESC
                LIMIT %(limit)s;
                """,
                {
                    "set_id": document_set_id,
                    "target_ids": target_doc_ids,
                    "k": max(1, neighbors_per_unit),
                    "thresh": eff_thresh,
                    "limit": max(top_pairs * 2, max_edges),
                },
            )
            seen_pairs: set[tuple[str, str]] = set()
            all_pairs: list[SimilarChunkPair] = []
            related_old_docs: set[str] = set()
            for r in cur.fetchall():
                key = (min(r[0], r[4]), max(r[0], r[4]))
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                all_pairs.append(
                    SimilarChunkPair(
                        unit_a_id=r[0],
                        doc_a=r[1],
                        heading_a=list(r[2] or []),
                        snippet_a=r[3],
                        unit_b_id=r[4],
                        doc_b=r[5],
                        heading_b=list(r[6] or []),
                        snippet_b=r[7],
                        similarity=round(float(r[8]), 4),
                    )
                )
                related_old_docs.add(r[1])
                related_old_docs.add(r[5])
                if len(all_pairs) >= max_edges:
                    break

            clusters = _build_similarity_clusters(
                all_pairs,
                max_cluster_size=cluster_max_size,
                max_clusters=max_clusters,
            )
            similar_chunks = all_pairs[:top_pairs]

            # 2. Cross-Doc Keywords (tokens appearing in >= 2 distinct documents)
            cur.execute(
                """
                SELECT doc_id, content_tokens
                FROM units
                WHERE document_set_id = %s AND is_deprecated = FALSE
                """,
                (document_set_id,),
            )
            token_docs: dict[str, set[str]] = defaultdict(set)
            for doc_id, tok_str in cur.fetchall():
                for tok in set((tok_str or "").split()):
                    if len(tok) < 2 or _NOISY_KEYWORD_RE.match(tok):
                        continue
                    token_docs[tok].add(doc_id)

            shared_kw: list[dict[str, Any]] = []
            for tok, docs_set in token_docs.items():
                if len(docs_set) < 2:
                    continue
                if target_set is not None and not (docs_set & target_set):
                    continue
                # Prioritize codes/identifiers containing digits or delimiters, then doc frequency
                has_code_shape = any(ch.isdigit() for ch in tok) or ("-" in tok) or ("_" in tok)
                shared_kw.append(
                    {
                        "token": tok,
                        "doc_count": len(docs_set),
                        "doc_ids": sorted(docs_set),
                        "_score": (1 if has_code_shape else 0, len(docs_set), len(tok)),
                    }
                )
            shared_kw.sort(key=lambda x: x["_score"], reverse=True)
            cross_doc_keywords = [
                {"token": x["token"], "doc_count": x["doc_count"], "doc_ids": x["doc_ids"]}
                for x in shared_kw[:top_keywords]
            ]
            for kw in cross_doc_keywords:
                related_old_docs.update(kw["doc_ids"])

            # 3. Table of Contents (Full: all docs; Delta: target docs + linked old docs)
            cur.execute(
                """
                SELECT doc_id, source_file, source_format, num_pages, outline
                FROM documents
                WHERE document_set_id = %s
                ORDER BY doc_id ASC
                """,
                (document_set_id,),
            )
            toc: list[dict[str, Any]] = []
            for doc_id, src_file, fmt, num_pages, outline in cur.fetchall():
                if target_set is not None and doc_id not in target_set and doc_id not in related_old_docs:
                    continue
                toc.append(
                    {
                        "doc_id": doc_id,
                        "source_file": src_file,
                        "source_format": fmt,
                        "num_pages": num_pages,
                        "is_target": (target_set is None or doc_id in target_set),
                        "outline": list(outline or []),
                    }
                )

    return DocumentMap(
        document_set_id=document_set_id,
        target_doc_ids=target_doc_ids,
        table_of_contents=toc,
        cross_doc_keywords=cross_doc_keywords,
        similar_chunks=similar_chunks,
        clusters=clusters,
    )
