"""
qwen3-rerank（及可插拔 Rerank 模型）Layer 1 拒答阈值标定脚本（M4 Module B）。

功能：
1. 读取 eval/datasets/rag_agent_eval_v1.json 中的库内可答题（正样本，默认 L1+L2）
   与库外无关拒答题（负样本，默认 L4）；
2. 调用真实混合检索（Dense + BM25 + RRF + Rerank API），缓存每题真实 Top-1
   rerank_score 到本地 JSON，避免重复调用 API；
3. 扫描 RAG_MIN_RERANK_SCORE ∈ [0.35, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70]，计算各档位的：
   - 库外题 Layer 1 零 LLM 短路拦截率（short_circuit_rate）
   - 库内题误杀拒答率（false_refusal_rate）
4. 自动选出满足 false_refusal_rate <= 2% 且库外短路率最大化的推荐拐点阈值，
   写入 eval/reports/rerank_threshold_calibration.json。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

from app.config import PROJECT_ROOT, Settings, get_settings
from app.db.session import DatabaseManager
from app.services.retrieval.clients import (
    EmbeddingProvider,
    HTTPRerankClient,
    OpenAIEmbeddingClient,
    RerankProvider,
)
from app.services.retrieval.hybrid_retriever import HybridRetriever
from app.services.retrieval.index_manager import IndexManager

DEFAULT_DATASET_PATH = PROJECT_ROOT / "eval" / "datasets" / "rag_agent_eval_v1.json"
DEFAULT_CACHE_PATH = PROJECT_ROOT / "eval" / "reports" / "rerank_scores_cache.json"
DEFAULT_REPORT_PATH = PROJECT_ROOT / "eval" / "reports" / "rerank_threshold_calibration.json"
DEFAULT_THRESHOLDS: tuple[float, ...] = (0.35, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70)


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = (len(ordered) - 1) * p
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(float(ordered[lo]), 6)
    frac = idx - lo
    return round(float(ordered[lo] * (1.0 - frac) + ordered[hi] * frac), 6)


def scan_rerank_thresholds(
    scored_samples: list[dict[str, Any]],
    thresholds: tuple[float, ...] = DEFAULT_THRESHOLDS,
) -> dict[str, Any]:
    """
    纯确定性阈值扫描逻辑（供实测与单元测试共用）：
    每个样本需包含：id, layer, is_out_of_domain(bool), top_rerank_score(float|None)。
    """
    pos_samples = [s for s in scored_samples if not s["is_out_of_domain"]]
    neg_samples = [s for s in scored_samples if s["is_out_of_domain"]]

    pos_scores = [
        float(s["top_rerank_score"])
        for s in pos_samples
        if s.get("top_rerank_score") is not None
    ]
    neg_scores = [
        float(s["top_rerank_score"])
        for s in neg_samples
        if s.get("top_rerank_score") is not None
    ]

    rows: list[dict[str, Any]] = []
    for th in thresholds:
        neg_blocked = sum(
            1
            for s in neg_samples
            if s.get("top_rerank_score") is None or float(s["top_rerank_score"]) < th
        )
        pos_false_refused = sum(
            1
            for s in pos_samples
            if s.get("top_rerank_score") is None or float(s["top_rerank_score"]) < th
        )

        short_circuit_rate = (
            round(neg_blocked / len(neg_samples), 4) if neg_samples else 0.0
        )
        false_refusal_rate = (
            round(pos_false_refused / len(pos_samples), 4) if pos_samples else 0.0
        )
        rows.append(
            {
                "threshold": round(float(th), 4),
                "out_of_domain_total": len(neg_samples),
                "out_of_domain_short_circuited": neg_blocked,
                "layer1_short_circuit_rate": short_circuit_rate,
                "in_domain_total": len(pos_samples),
                "in_domain_false_refusals": pos_false_refused,
                "false_refusal_rate": false_refusal_rate,
            }
        )

    recommended = choose_recommended_rerank_threshold(rows)

    return {
        "in_domain_count": len(pos_samples),
        "out_of_domain_count": len(neg_samples),
        "score_distribution": {
            "in_domain": {
                "min": round(min(pos_scores), 6) if pos_scores else None,
                "p10": _percentile(pos_scores, 0.10),
                "median": _percentile(pos_scores, 0.50),
                "max": round(max(pos_scores), 6) if pos_scores else None,
            },
            "out_of_domain": {
                "min": round(min(neg_scores), 6) if neg_scores else None,
                "median": _percentile(neg_scores, 0.50),
                "p90": _percentile(neg_scores, 0.90),
                "max": round(max(neg_scores), 6) if neg_scores else None,
            },
        },
        "recommended_min_rerank_score": recommended,
        "thresholds": rows,
    }


def choose_recommended_rerank_threshold(rows: list[dict[str, Any]]) -> float:
    """
    自动推荐拐点阈值：
    1. 优先筛选库内误杀拒答率 <= 2%（0.02）的档位；
    2. 在满足条件的档位中最大化库外 Layer 1 短路拦截率；
    3. 若多档短路拦截率并列最高，选择误杀率最低且居中偏稳健的档位（留足安全边际）。
    """
    if not rows:
        return 0.55

    qualified = [r for r in rows if float(r["false_refusal_rate"]) <= 0.02]
    pool = qualified if qualified else rows
    best_short = max(float(r["layer1_short_circuit_rate"]) for r in pool)
    top_group = [r for r in pool if float(r["layer1_short_circuit_rate"]) == best_short]
    min_frr = min(float(r["false_refusal_rate"]) for r in top_group)
    tied = sorted(
        [r for r in top_group if float(r["false_refusal_rate"]) == min_frr],
        key=lambda r: float(r["threshold"]),
    )
    # 并列最优时取中位数档位，避免紧贴正/负样本边缘
    chosen = tied[len(tied) // 2]
    return float(chosen["threshold"])


def format_calibration_markdown_table(report: dict[str, Any]) -> str:
    rec = report["recommended_min_rerank_score"]
    lines = [
        (
            "| RAG_MIN_RERANK_SCORE | 库外题总数(L4) | Layer 1 零 LLM 短路数 | 库外短路拦截率 "
            "| 库内题总数(L1+L2) | 库内误杀数 | 库内误杀率 | 推荐 |"
        ),
        "| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for row in report["thresholds"]:
        mark = "**RECOMMENDED**" if row["threshold"] == rec else ""
        lines.append(
            f"| {row['threshold']:.2f} "
            f"| {row['out_of_domain_total']} "
            f"| {row['out_of_domain_short_circuited']} "
            f"| {row['layer1_short_circuit_rate'] * 100:.2f}% "
            f"| {row['in_domain_total']} "
            f"| {row['in_domain_false_refusals']} "
            f"| {row['false_refusal_rate'] * 100:.2f}% "
            f"| {mark} |"
        )
    return "\n".join(lines)


async def collect_rerank_scores(
    *,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    cache_path: Path = DEFAULT_CACHE_PATH,
    positive_layers: tuple[str, ...] = ("L1", "L2"),
    negative_layers: tuple[str, ...] = ("L4",),
    settings: Settings | None = None,
    db_manager: DatabaseManager | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    rerank_provider: RerankProvider | None = None,
    rpm: float = 40.0,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """执行真实混合检索并缓存每题 Top-1 rerank_score（支持增量缓存断点续跑）。"""
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    target_layers = set(positive_layers) | set(negative_layers)
    selected = [q for q in dataset["questions"] if q["layer"] in target_layers]

    cached_by_id: dict[str, dict[str, Any]] = {}
    if use_cache and cache_path.is_file():
        raw_cache = json.loads(cache_path.read_text(encoding="utf-8"))
        for entry in raw_cache.get("samples", []):
            cached_by_id[str(entry["id"])] = entry

    pending = [q for q in selected if str(q["id"]) not in cached_by_id]
    if not pending:
        return [cached_by_id[str(q["id"])] for q in selected]

    cfg = settings or get_settings()
    own_manager = db_manager is None
    manager = db_manager or DatabaseManager(cfg)
    min_interval = (60.0 / rpm) if rpm > 0 else 0.0

    try:
        eff_emb = embedding_provider or OpenAIEmbeddingClient.from_settings(cfg)
        eff_rr = rerank_provider or HTTPRerankClient.from_settings(cfg)
        index_manager = IndexManager(
            session_factory=manager.session_factory,
            settings=cfg,
            embedding_provider=eff_emb,
        )
        loaded_chunks = await index_manager.startup_load_bm25()
        if loaded_chunks == 0:
            raise RuntimeError(
                "BM25 内存索引为空，请先导入并索引演示语料（scripts.seed_demo_corpus）"
            )

        retriever = HybridRetriever(
            index_manager=index_manager,
            embedding_provider=eff_emb,
            rerank_provider=eff_rr,
            settings=cfg,
        )

        last_call_ts = 0.0
        for idx, q in enumerate(pending, start=1):
            if min_interval > 0 and last_call_ts > 0:
                wait_s = min_interval - (time.perf_counter() - last_call_ts)
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
            last_call_ts = time.perf_counter()

            res = await retriever.retrieve(
                q["question"],
                enable_bm25=True,
                enable_rerank=True,
                enable_layer1_refusal=False,
            )
            top_ev = res.evidences[0] if res.evidences else None
            record = {
                "id": q["id"],
                "layer": q["layer"],
                "question": q["question"],
                "is_out_of_domain": q["layer"] in negative_layers,
                "top_rerank_score": res.top_rerank_score,
                "top_dense_score": top_ev.dense_score if top_ev else None,
                "top_bm25_rank": top_ev.bm25_rank if top_ev else None,
                "top_file_name": top_ev.file_name if top_ev else None,
                "top_page_num": top_ev.page_num if top_ev else None,
                "rerank_model": cfg.rerank_model,
                "embedding_model": cfg.embedding_model,
            }
            cached_by_id[str(q["id"])] = record
            print(
                f"[{idx}/{len(pending)}] {q['id']} ({q['layer']}) -> "
                f"top_rerank_score={res.top_rerank_score}",
                flush=True,
            )

            # 每题即时落盘缓存，防止中断丢进度
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            ordered_cache = [
                cached_by_id[str(item["id"])]
                for item in selected
                if str(item["id"]) in cached_by_id
            ]
            cache_path.write_text(
                json.dumps(
                    {
                        "rerank_model": cfg.rerank_model,
                        "embedding_model": cfg.embedding_model,
                        "samples": ordered_cache,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
    finally:
        if own_manager:
            await manager.dispose()

    return [cached_by_id[str(q["id"])] for q in selected]


async def run_rerank_calibration(
    *,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    cache_path: Path = DEFAULT_CACHE_PATH,
    output_path: Path = DEFAULT_REPORT_PATH,
    thresholds: tuple[float, ...] = DEFAULT_THRESHOLDS,
    settings: Settings | None = None,
    rpm: float = 40.0,
    use_cache: bool = True,
) -> dict[str, Any]:
    cfg = settings or get_settings()
    samples = await collect_rerank_scores(
        dataset_path=dataset_path,
        cache_path=cache_path,
        settings=cfg,
        rpm=rpm,
        use_cache=use_cache,
    )
    scan_result = scan_rerank_thresholds(samples, thresholds=thresholds)
    report: dict[str, Any] = {
        "rerank_model": cfg.rerank_model,
        "embedding_model": cfg.embedding_model,
        "dataset": str(dataset_path.name),
        "cache_file": str(cache_path.name),
        **scan_result,
        "samples": samples,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Rerank Layer 1 拒答阈值标定脚本")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE_PATH)
    parser.add_argument("--output", type=Path, default=DEFAULT_REPORT_PATH)
    parser.add_argument("--rpm", type=float, default=40.0, help="外部检索 API 每分钟请求上限")
    parser.add_argument("--no-cache", action="store_true", help="忽略已有缓存重新采集")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    report = asyncio.run(
        run_rerank_calibration(
            dataset_path=args.dataset,
            cache_path=args.cache,
            output_path=args.output,
            rpm=args.rpm,
            use_cache=not args.no_cache,
        )
    )
    print("\n" + format_calibration_markdown_table(report))
    print(
        f"\n推荐拐点阈值 RAG_MIN_RERANK_SCORE = {report['recommended_min_rerank_score']:.2f}"
    )
    print(f"JSON 标定报告已写入: {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
