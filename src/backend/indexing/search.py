"""Retrieval API on ParadeDB for Auditing (`search_hybrid`, `expand_context`, `query_table`, `build_document_map`)."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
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

# Reject pure numbers/punctuation as well as English ordinals (15th, 20th) and decades (1970s, 2000s)
_NOISY_KEYWORD_RE = re.compile(r"^(?:\d+|\d{1,4}(?:st|nd|rd|th|s)|[\d.,:/\-]+)$", re.IGNORECASE)
# True technical identifier: contains both letter & digit (excluding ordinals/decades above) OR underscore identifier
_TRUE_CODE_RE = re.compile(r"^(?:(?=.*[a-z])(?=.*\d)[a-z0-9_.\-/]{3,}|[a-z0-9]+_[a-z0-9_]{2,})$", re.IGNORECASE)


def _is_true_code(tok: str) -> bool:
    if len(tok) < 3 or _NOISY_KEYWORD_RE.match(tok):
        return False
    return bool(_TRUE_CODE_RE.match(tok))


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
    WITH bm25_hits AS MATERIALIZED (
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
    vec_hits AS MATERIALIZED (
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
            cur.execute("SET LOCAL paradedb.planner_warnings = 'off';")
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


def expand_context_batch(
    config: IndexingConfig,
    document_set_id: str,
    unit_ids: list[str],
) -> dict[str, UnitContext]:
    """Batch-fetch `UnitContext` (raw content + doc_global_notes + 1-hop neighbors) for many `unit_id`s in 2 SQL queries."""
    cleaned = list(dict.fromkeys(str(u).strip() for u in (unit_ids or []) if str(u).strip()))
    if not cleaned:
        return {}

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
                WHERE u.document_set_id = %s AND u.unit_id = ANY(%s)
                """,
                (document_set_id, cleaned),
            )
            base_rows = cur.fetchall()
            if not base_rows:
                return {}

            hits_by_uid: dict[str, tuple[SearchHit, str]] = {}
            for r in base_rows:
                hits_by_uid[r[0]] = (_row_to_hit(r[:14]), str(r[14] or ""))

            found_uids = list(hits_by_uid.keys())
            cur.execute(
                """
                SELECT
                    e.src_unit_id,
                    e.dst_unit_id,
                    e.edge_type,
                    u_src.unit_id, u_src.doc_id, u_src.unit_type, u_src.heading_path,
                    u_src.raw_content, u_src.image_path, u_src.location, u_src.is_deprecated, u_src.unit_order,
                    u_dst.unit_id, u_dst.doc_id, u_dst.unit_type, u_dst.heading_path,
                    u_dst.raw_content, u_dst.image_path, u_dst.location, u_dst.is_deprecated, u_dst.unit_order
                FROM edges e
                JOIN units u_src
                  ON u_src.document_set_id = e.document_set_id AND u_src.unit_id = e.src_unit_id
                JOIN units u_dst
                  ON u_dst.document_set_id = e.document_set_id AND u_dst.unit_id = e.dst_unit_id
                WHERE e.document_set_id = %(set_id)s
                  AND (e.src_unit_id = ANY(%(uids)s) OR e.dst_unit_id = ANY(%(uids)s))
                """,
                {"set_id": document_set_id, "uids": found_uids},
            )
            neighbors_by_uid: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
            found_set = set(found_uids)
            for r in cur.fetchall():
                src_id, dst_id, etype = r[0], r[1], r[2]
                if src_id in found_set:
                    neighbors_by_uid[src_id].append(
                        (
                            int(r[20] or 0),
                            {
                                "edge_type": etype,
                                "direction": "outgoing",
                                "unit_id": r[12],
                                "doc_id": r[13],
                                "unit_type": r[14],
                                "heading_path": list(r[15] or []),
                                "raw_content": r[16],
                                "image_path": r[17],
                                "location": dict(r[18] or {}),
                                "is_deprecated": bool(r[19]),
                            },
                        )
                    )
                if dst_id in found_set and dst_id != src_id:
                    neighbors_by_uid[dst_id].append(
                        (
                            int(r[11] or 0),
                            {
                                "edge_type": etype,
                                "direction": "incoming",
                                "unit_id": r[3],
                                "doc_id": r[4],
                                "unit_type": r[5],
                                "heading_path": list(r[6] or []),
                                "raw_content": r[7],
                                "image_path": r[8],
                                "location": dict(r[9] or {}),
                                "is_deprecated": bool(r[10]),
                            },
                        )
                    )

    out: dict[str, UnitContext] = {}
    for uid, (hit, gnotes) in hits_by_uid.items():
        n_sorted = [item for _, item in sorted(neighbors_by_uid.get(uid, []), key=lambda x: x[0])]
        out[uid] = UnitContext(unit=hit, doc_global_notes=gnotes, neighbors=n_sorted)
    return out


def expand_context(
    config: IndexingConfig,
    document_set_id: str,
    unit_id: str,
) -> UnitContext | None:
    """Fetch a single unit's raw content, its document's global notes, and all 1-hop `edges` neighbors."""
    return expand_context_batch(config, document_set_id, [unit_id]).get(unit_id)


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


def profile_table(
    config: IndexingConfig,
    document_set_id: str,
    doc_id: str,
    table_block_id: str,
    *,
    max_distinct_per_col: int = 12,
) -> dict[str, Any]:
    """Compute SQL column value distributions for a large table (>200 rows) to surface rare/outlier values."""
    with get_connection(config.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*)
                FROM table_rows
                WHERE document_set_id = %(set_id)s
                  AND doc_id = %(doc_id)s
                  AND table_block_id = %(tid)s
                """,
                {"set_id": document_set_id, "doc_id": doc_id, "tid": table_block_id},
            )
            total_rows = int((cur.fetchone() or (0,))[0])
            if total_rows == 0:
                return {"total_rows": 0, "columns": {}}

            cur.execute(
                """
                SELECT
                    kv.key AS col_name,
                    kv.value AS col_val,
                    COUNT(*) AS cnt,
                    MIN(tr.row_index) AS sample_row_index
                FROM table_rows tr
                CROSS JOIN LATERAL jsonb_each_text(tr.row_data) AS kv(key, value)
                WHERE tr.document_set_id = %(set_id)s
                  AND tr.doc_id = %(doc_id)s
                  AND tr.table_block_id = %(tid)s
                GROUP BY kv.key, kv.value
                ORDER BY kv.key ASC, cnt ASC
                """,
                {"set_id": document_set_id, "doc_id": doc_id, "tid": table_block_id},
            )
            by_col: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for col_name, col_val, cnt, sample_idx in cur.fetchall():
                by_col[str(col_name)].append(
                    {"value": str(col_val), "count": int(cnt), "sample_row_index": int(sample_idx)}
                )

    columns_summary: dict[str, Any] = {}
    for col_name, entries in by_col.items():
        n_distinct = len(entries)
        if n_distinct <= max_distinct_per_col:
            columns_summary[col_name] = {
                "distinct_count": n_distinct,
                "values": entries,
            }
        else:
            columns_summary[col_name] = {
                "distinct_count": n_distinct,
                "rarest_samples": entries[:3],
                "most_common_samples": entries[-3:],
            }
    return {"total_rows": total_rows, "columns": columns_summary}


def match_table_rows(
    config: IndexingConfig,
    document_set_id: str,
    doc_id: str,
    table_block_id: str,
    *,
    keywords: list[str] | None = None,
    row_indices: list[int] | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Fetch concrete SQL rows from `table_rows` by exact `row_index` outliers and/or candidate value keywords."""
    idx_list = sorted({int(i) for i in (row_indices or []) if i is not None and int(i) >= 0})[:limit]
    kws = [str(k).strip() for k in (keywords or []) if str(k).strip() and len(str(k).strip()) >= 2][:4]
    if not idx_list and not kws:
        return []

    out_by_idx: dict[int, dict[str, Any]] = {}
    with get_connection(config.database_url) as conn:
        with conn.cursor() as cur:
            if idx_list:
                cur.execute(
                    """
                    SELECT row_index, row_data, location
                    FROM table_rows
                    WHERE document_set_id = %s AND doc_id = %s AND table_block_id = %s
                      AND row_index = ANY(%s)
                    ORDER BY row_index ASC
                    LIMIT %s
                    """,
                    (document_set_id, doc_id, table_block_id, idx_list, limit),
                )
                for r_idx, r_data, loc in cur.fetchall():
                    out_by_idx[int(r_idx)] = {
                        "row_index": int(r_idx),
                        "row_data": dict(r_data or {}),
                        "location": dict(loc or {}),
                    }
            for kw in kws:
                if len(out_by_idx) >= limit:
                    break
                cur.execute(
                    """
                    SELECT row_index, row_data, location
                    FROM table_rows
                    WHERE document_set_id = %s AND doc_id = %s AND table_block_id = %s
                      AND row_data::text ILIKE %s
                    ORDER BY row_index ASC
                    LIMIT %s
                    """,
                    (document_set_id, doc_id, table_block_id, f"%{kw}%", max(1, limit - len(out_by_idx))),
                )
                for r_idx, r_data, loc in cur.fetchall():
                    out_by_idx.setdefault(
                        int(r_idx),
                        {"row_index": int(r_idx), "row_data": dict(r_data or {}), "location": dict(loc or {})},
                    )
    return [out_by_idx[k] for k in sorted(out_by_idx.keys())[:limit]]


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


def _partition_remaining_oversized(
    comp_nodes: set[str],
    comp_edges: list[tuple[str, str, float]],
    *,
    max_cluster_size: int,
) -> list[tuple[set[str], list[tuple[str, str, float]]]]:
    """Partition an irreducible large component into overlapping star/window sub-clusters without dropping nodes."""
    if len(comp_nodes) <= max_cluster_size:
        return [(comp_nodes, comp_edges)]

    deg: dict[str, float] = defaultdict(float)
    for u, v, w in comp_edges:
        deg[u] += w
        deg[v] += w
    ordered = sorted(comp_nodes, key=lambda n: (deg.get(n, 0.0), n), reverse=True)
    anchors = ordered[:2]
    rest = ordered[2:]
    window = max(2, max_cluster_size - len(anchors))
    out: list[tuple[set[str], list[tuple[str, str, float]]]] = []
    for i in range(0, len(rest), window):
        sub_nodes = set(anchors) | set(rest[i : i + window])
        sub_edges = [(u, v, w) for (u, v, w) in comp_edges if u in sub_nodes and v in sub_nodes]
        if not sub_edges and comp_edges:
            sub_edges = [comp_edges[0]]
        out.append((sub_nodes, sub_edges))
    return out or [(comp_nodes, comp_edges)]


def _split_oversized_component(
    comp_nodes: set[str],
    comp_edges: list[tuple[str, str, float]],
    *,
    max_cluster_size: int,
    depth: int = 0,
) -> list[tuple[set[str], list[tuple[str, str, float]]]]:
    """Adaptively split a snowballed cluster (> max_cluster_size), falling back to lossless overlapping windows."""
    if len(comp_nodes) <= max_cluster_size or not comp_edges:
        return [(comp_nodes, comp_edges)]
    if depth >= 3:
        return _partition_remaining_oversized(comp_nodes, comp_edges, max_cluster_size=max_cluster_size)

    weights = [w for _, _, w in comp_edges]
    lo, hi = min(weights), max(weights)
    if hi - lo < 1e-4:
        return _partition_remaining_oversized(comp_nodes, comp_edges, max_cluster_size=max_cluster_size)

    cutoff = lo + (hi - lo) * 0.45
    tighter_edges = [(u, v, w) for (u, v, w) in comp_edges if w >= cutoff]
    if not tighter_edges or len(tighter_edges) == len(comp_edges):
        return _partition_remaining_oversized(comp_nodes, comp_edges, max_cluster_size=max_cluster_size)

    active_nodes = {u for u, _, _ in tighter_edges} | {v for _, v, _ in tighter_edges}
    sub_comps = _connected_components(active_nodes, tighter_edges)
    # Preserve any nodes dropped when raising edge cutoff if they still had cross-doc edges
    dropped_nodes = comp_nodes - active_nodes
    out: list[tuple[set[str], list[tuple[str, str, float]]]] = []
    for sn, se in sub_comps:
        out.extend(_split_oversized_component(sn, se, max_cluster_size=max_cluster_size, depth=depth + 1))
    if dropped_nodes:
        rem_edges = [(u, v, w) for (u, v, w) in comp_edges if u in dropped_nodes or v in dropped_nodes]
        if rem_edges:
            rem_nodes = {u for u, _, _ in rem_edges} | {v for _, v, _ in rem_edges}
            for rn, re_list in _connected_components(rem_nodes, rem_edges):
                out.extend(_partition_remaining_oversized(rn, re_list, max_cluster_size=max_cluster_size))
    return out


def _build_similarity_clusters(
    pairs: list[SimilarChunkPair],
    *,
    max_cluster_size: int = 12,
    max_clusters: int = 150,
    target_set: set[str] | None = None,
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
                is_deprecated=p.is_deprecated_a,
            )
        if p.unit_b_id not in node_meta:
            node_meta[p.unit_b_id] = ClusterMember(
                unit_id=p.unit_b_id,
                doc_id=p.doc_b,
                heading_path=p.heading_b,
                snippet=p.snippet_b,
                is_deprecated=p.is_deprecated_b,
            )
        edges.append((p.unit_a_id, p.unit_b_id, p.similarity))

    raw_comps = _connected_components(set(node_meta.keys()), edges)
    final_comps: list[tuple[set[str], list[tuple[str, str, float]]]] = []
    for cn, ce in raw_comps:
        final_comps.extend(_split_oversized_component(cn, ce, max_cluster_size=max_cluster_size))

    clusters: list[TopicCluster] = []
    seen_member_sets: set[frozenset[str]] = set()
    for cn, ce in final_comps:
        fset = frozenset(cn)
        if fset in seen_member_sets:
            continue
        seen_member_sets.add(fset)
        members = sorted((node_meta[uid] for uid in cn), key=lambda m: (m.doc_id, m.unit_id))
        doc_ids = sorted({m.doc_id for m in members})
        if len(doc_ids) < 2 or not ce:
            continue
        if target_set is not None and not (set(doc_ids) & target_set):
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
    top_pairs: int = 150,
    sim_threshold: float | None = None,
    neighbors_per_unit: int = 10,
    max_edges: int = 2000,
    cluster_max_size: int = 12,
    max_clusters: int = 150,
) -> DocumentMap:
    """Build scale-ready `DocumentMap` using O(M log N) HNSW + ParadeDB BM25 index fusion.

    Supports both Full Audit (`target_doc_ids=None`) and Delta Audit (`target_doc_ids=[new_docs]`).
    """
    eff_thresh = sim_threshold if sim_threshold is not None else config.similar_chunk_threshold
    target_set = set(target_doc_ids) if target_doc_ids else None
    vec_floor = min(eff_thresh, 0.48)

    with get_connection(config.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL paradedb.planner_warnings = 'off';")
            cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order;")

            # 1. O(1)-bounded DF & Cross-Doc Keyword estimation (caps sample at 5,000 units for large corpora)
            cur.execute(
                """
                SELECT doc_id, content_tokens, heading_tokens
                FROM units
                WHERE document_set_id = %s
                ORDER BY id ASC
                LIMIT 5000
                """,
                (document_set_id,),
            )
            sampled_rows = cur.fetchall()
            n_sample = max(1, len(sampled_rows))
            unit_freq: Counter[str] = Counter()
            token_docs: dict[str, set[str]] = defaultdict(set)
            for did, ctok, htok in sampled_rows:
                combined = f"{htok or ''} {ctok or ''}".split()
                for tok in set(combined):
                    if len(tok) < 2 or _NOISY_KEYWORD_RE.match(tok):
                        continue
                    unit_freq[tok] += 1
                    if len(token_docs[tok]) < 25:
                        token_docs[tok].add(did)

            max_uf = max(3, int(0.18 * n_sample))
            rare_uf = max(6, int(0.04 * n_sample))
            idf: dict[str, float] = {
                tok: math.log((n_sample + 1.0) / (uf + 1.0))
                for tok, uf in unit_freq.items()
                if 2 <= uf <= max_uf and len(tok) >= 3
            }

            # 2A. Dense Vector k-NN via HNSW Index (O(M log N), allows active <-> deprecated for OUTDATED detection)
            cur.execute(
                """
                SELECT
                    u1.unit_id, u1.doc_id, u1.heading_path, LEFT(u1.raw_content, 240),
                    u1.content_tokens, u1.heading_tokens, u1.is_deprecated,
                    u2.unit_id, u2.doc_id, u2.heading_path, LEFT(u2.raw_content, 240),
                    u2.content_tokens, u2.heading_tokens, u2.is_deprecated,
                    u2.sim
                FROM units u1
                JOIN LATERAL (
                    SELECT
                        u2.unit_id, u2.doc_id, u2.heading_path, u2.raw_content,
                        u2.content_tokens, u2.heading_tokens, u2.is_deprecated,
                        1 - (u2.embedding <=> u1.embedding) AS sim
                    FROM units u2
                    WHERE u2.document_set_id = %(set_id)s
                      AND u2.doc_id <> u1.doc_id
                      AND NOT (u1.is_deprecated AND u2.is_deprecated)
                      AND (%(target_ids)s::text[] IS NOT NULL OR u1.doc_id < u2.doc_id)
                    ORDER BY u2.embedding <=> u1.embedding ASC
                    LIMIT %(k)s
                ) u2 ON TRUE
                WHERE u1.document_set_id = %(set_id)s
                  AND (%(target_ids)s::text[] IS NULL OR u1.doc_id = ANY(%(target_ids)s::text[]))
                  AND u2.sim >= %(floor)s
                ORDER BY u2.sim DESC
                LIMIT %(limit)s;
                """,
                {
                    "set_id": document_set_id,
                    "target_ids": target_doc_ids,
                    "k": max(4, neighbors_per_unit),
                    "floor": vec_floor,
                    "limit": max(max_edges * 3, 3000),
                },
            )
            shortlisted: dict[tuple[str, str], dict[str, Any]] = {}

            def _upsert_candidate(
                ua: str, da: str, ha: Any, sa: str, cta: str, hta: str, dep_a: bool,
                ub: str, db: str, hb: Any, sb: str, ctb: str, htb: str, dep_b: bool,
                vsim: float,
            ) -> None:
                if da == db:
                    return
                if target_set is not None and da not in target_set and db not in target_set:
                    return
                if ua > ub:
                    ua, da, ha, sa, cta, hta, dep_a, ub, db, hb, sb, ctb, htb, dep_b = (
                        ub, db, hb, sb, ctb, htb, dep_b, ua, da, ha, sa, cta, hta, dep_a
                    )
                pk = (ua, ub)
                prev = shortlisted.get(pk)
                if prev is None or vsim > prev["vec_sim"]:
                    shortlisted[pk] = {
                        "ua": ua, "da": da, "ha": list(ha or []), "sa": sa or "",
                        "cta": cta or "", "hta": hta or "", "dep_a": bool(dep_a),
                        "ub": ub, "db": db, "hb": list(hb or []), "sb": sb or "",
                        "ctb": ctb or "", "htb": htb or "", "dep_b": bool(dep_b),
                        "vec_sim": float(vsim),
                    }

            for r in cur.fetchall():
                _upsert_candidate(
                    r[0], r[1], r[2], r[3], r[4], r[5], r[6],
                    r[7], r[8], r[9], r[10], r[11], r[12], r[13],
                    float(r[14]),
                )

            # 2B. Batched ParadeDB BM25 Index Probe (O(M log N) in 1 single UNNEST + JOIN LATERAL SQL round-trip!)
            cur.execute(
                """
                SELECT id, unit_id, doc_id, heading_path, LEFT(raw_content, 240),
                       content_tokens, heading_tokens, is_deprecated
                FROM units
                WHERE document_set_id = %(set_id)s
                  AND (%(target_ids)s::text[] IS NULL OR doc_id = ANY(%(target_ids)s::text[]))
                ORDER BY id ASC
                LIMIT 2500
                """,
                {"set_id": document_set_id, "target_ids": target_doc_ids},
            )
            seed_rows = cur.fetchall()
            seed_by_id: dict[int, tuple[Any, ...]] = {}
            probe_sids: list[int] = []
            probe_queries: list[str] = []
            for srow in seed_rows:
                sid, ua, da, ha, sa, cta, hta, dep_a = srow
                toks = {
                    t for t in f"{hta or ''} {cta or ''}".split()
                    if (t in idf and unit_freq[t] <= rare_uf) or (_is_true_code(t) and 2 <= unit_freq[t] <= 10)
                }
                if not toks:
                    continue
                ranked_toks = sorted(
                    toks,
                    key=lambda t: (1 if _is_true_code(t) else 0, idf.get(t, 5.0), len(t)),
                    reverse=True,
                )
                seed_by_id[int(sid)] = srow
                probe_sids.append(int(sid))
                probe_queries.append(" ".join(ranked_toks[:8]))

            # Execute batched BM25 index probes in chunks of 200 seeds per SQL round-trip
            for b_start in range(0, len(probe_sids), 200):
                b_sids = probe_sids[b_start : b_start + 200]
                b_qs = probe_queries[b_start : b_start + 200]
                cur.execute(
                    """
                    SELECT
                        sq.sid,
                        u2.unit_id, u2.doc_id, u2.heading_path, LEFT(u2.raw_content, 240),
                        u2.content_tokens, u2.heading_tokens, u2.is_deprecated,
                        1 - (u2.embedding <=> u1.embedding) AS vsim
                    FROM UNNEST(%(sids)s::bigint[], %(qs)s::text[]) AS sq(sid, q)
                    JOIN units u1 ON u1.id = sq.sid
                    JOIN LATERAL (
                        SELECT id, pdb.score(id) AS bscore
                        FROM units
                        WHERE document_set_id = %(set_id)s
                          AND (content_tokens ||| sq.q OR heading_tokens ||| sq.q)
                        ORDER BY bscore DESC
                        LIMIT 6
                    ) bm ON TRUE
                    JOIN units u2 ON u2.id = bm.id
                    WHERE u2.doc_id <> u1.doc_id
                      AND NOT (u1.is_deprecated AND u2.is_deprecated)
                    """,
                    {"sids": b_sids, "qs": b_qs, "set_id": document_set_id},
                )
                for r in cur.fetchall():
                    srow = seed_by_id.get(int(r[0]))
                    if srow is None:
                        continue
                    _, ua, da, ha, sa, cta, hta, dep_a = srow
                    _upsert_candidate(
                        ua, da, ha, sa, cta, hta, dep_a,
                        r[1], r[2], r[3], r[4], r[5], r[6], r[7],
                        float(r[8]),
                    )

            # 2C. Score shortlisted pairs with continuous Hybrid Dense + Sparse Sublinear TF-IDF
            def _tfidf_vec(ctok_str: str, htok_str: str) -> tuple[dict[str, float], set[str]]:
                tf: Counter[str] = Counter()
                raw_codes: set[str] = set()
                for t in (ctok_str or "").split():
                    if t in idf:
                        tf[t] += 1
                    if _is_true_code(t) and 2 <= unit_freq[t] <= 8:
                        raw_codes.add(t)
                for t in (htok_str or "").split():
                    if t in idf:
                        tf[t] += 1
                    if _is_true_code(t) and 2 <= unit_freq[t] <= 8:
                        raw_codes.add(t)
                weights = {t: (1.0 + math.log(cnt)) * idf[t] for t, cnt in tf.items()}
                norm = math.sqrt(sum(v * v for v in weights.values())) or 1.0
                return {t: v / norm for t, v in weights.items()}, raw_codes

            unit_tfidf_cache: dict[str, tuple[dict[str, float], set[str]]] = {}
            all_pairs: list[SimilarChunkPair] = []
            related_old_docs: set[str] = set()

            for pk, c in shortlisted.items():
                ua, ub = c["ua"], c["ub"]
                if ua not in unit_tfidf_cache:
                    unit_tfidf_cache[ua] = _tfidf_vec(c["cta"], c["hta"])
                if ub not in unit_tfidf_cache:
                    unit_tfidf_cache[ub] = _tfidf_vec(c["ctb"], c["htb"])
                va, codes_a = unit_tfidf_cache[ua]
                vb, codes_b = unit_tfidf_cache[ub]

                shared = [t for t in va if t in vb]
                ssim = sum(va[t] * vb[t] for t in shared)
                rare_shared = sum(1 for t in shared if unit_freq[t] <= rare_uf)
                code_shared = bool(codes_a & codes_b)
                vsim = c["vec_sim"]

                if not (
                    vsim >= eff_thresh
                    or (vsim >= 0.50 and ssim >= 0.15 and rare_shared >= 1)
                    or (ssim >= 0.26 and rare_shared >= 2)
                    or code_shared
                ):
                    continue

                hybrid_score = round(
                    min(
                        0.99,
                        max(
                            vsim,
                            0.55 * vsim
                            + 0.45 * min(1.0, ssim * 1.8)
                            + (0.14 if code_shared else 0.04 * min(2, rare_shared)),
                        ),
                    ),
                    4,
                )
                all_pairs.append(
                    SimilarChunkPair(
                        unit_a_id=ua,
                        doc_a=c["da"],
                        heading_a=c["ha"],
                        snippet_a=c["sa"],
                        is_deprecated_a=c["dep_a"],
                        unit_b_id=ub,
                        doc_b=c["db"],
                        heading_b=c["hb"],
                        snippet_b=c["sb"],
                        is_deprecated_b=c["dep_b"],
                        similarity=hybrid_score,
                    )
                )
                related_old_docs.add(c["da"])
                related_old_docs.add(c["db"])

            all_pairs.sort(key=lambda p: p.similarity, reverse=True)
            all_pairs = all_pairs[:max_edges]

            clusters = _build_similarity_clusters(
                all_pairs,
                max_cluster_size=cluster_max_size,
                max_clusters=max_clusters,
                target_set=target_set,
            )
            similar_chunks = all_pairs[:top_pairs]

            # 2D. Top Cross-Doc Keywords (prioritizing true technical codes, then rare high-IDF cross-doc terms)
            shared_kw: list[dict[str, Any]] = []
            for tok, docs_set in token_docs.items():
                if len(docs_set) < 2:
                    continue
                if target_set is not None and not (docs_set & target_set):
                    continue
                true_code = _is_true_code(tok)
                if not true_code and tok not in idf:
                    continue
                shared_kw.append(
                    {
                        "token": tok,
                        "doc_count": len(docs_set),
                        "doc_ids": sorted(docs_set),
                        "_score": (1 if true_code else 0, round(idf.get(tok, 0.0), 3), len(docs_set), len(tok)),
                    }
                )
            shared_kw.sort(key=lambda x: x["_score"], reverse=True)
            cross_doc_keywords = [
                {"token": x["token"], "doc_count": x["doc_count"], "doc_ids": x["doc_ids"]}
                for x in shared_kw[:top_keywords]
            ]
            for kw in cross_doc_keywords:
                related_old_docs.update(kw["doc_ids"])

            # 2E. Large tables (`unit_type = 'table_summary'`, offloaded >200 rows to `table_rows`)
            cur.execute(
                """
                SELECT unit_id, doc_id, table_block_id, heading_path, LEFT(raw_content, 400)
                FROM units
                WHERE document_set_id = %s
                  AND unit_type = 'table_summary'
                  AND is_deprecated = FALSE
                ORDER BY doc_id ASC, unit_order ASC
                """,
                (document_set_id,),
            )
            large_tables = [
                {
                    "unit_id": r[0],
                    "doc_id": r[1],
                    "table_block_id": r[2],
                    "heading_path": list(r[3] or []),
                    "snippet": r[4] or "",
                }
                for r in cur.fetchall()
                if target_set is None or r[1] in target_set or r[1] in related_old_docs
            ]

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
                # Bound per-document outline items so huge 300-page specs never blow up Plan LLM tokens
                bounded_outline = list(outline or [])[:60]
                toc.append(
                    {
                        "doc_id": doc_id,
                        "source_file": src_file,
                        "source_format": fmt,
                        "num_pages": num_pages,
                        "is_target": (target_set is None or doc_id in target_set),
                        "outline": bounded_outline,
                    }
                )

    return DocumentMap(
        document_set_id=document_set_id,
        target_doc_ids=target_doc_ids,
        table_of_contents=toc,
        cross_doc_keywords=cross_doc_keywords,
        similar_chunks=similar_chunks,
        clusters=clusters,
        large_tables=large_tables,
    )
