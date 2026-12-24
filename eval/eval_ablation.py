"""
100 题分层评测与 V1–V4 消融门禁脚本（M4 Module C）。

4 个横向对比版本：
- V1（Baseline Dense-Only RAG）：仅 Chroma Dense 向量召回，关闭 BM25/Rerank/Layer1/核验；
- V2（Hybrid RRF RAG）：Dense + BM25 + RRF，关闭 Rerank 与 Layer 1 拒答门控；
- V3（Full M2 RAG）：Dense + BM25 + RRF + Rerank + 双层拒答 + 确定性引用核验（mode="rag"）；
- V4（Full System: M2 + M3 Agent）：完整系统（mode="agent"，sql/doc_search/calc + 核验）。

工程保障：
- 纯确定性指标计算（零拍脑袋主观打分）；
- 支持 --variants、--limit（5 层等比例分层抽样）、--rpm 节流、JSONL 逐题 --resume 断点续跑；
- 支持 --stub 离线确定性模式供单测验证全 100 题流水线。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import sys
import time
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from app.config import PROJECT_ROOT, Settings, get_settings
from app.db.session import DatabaseManager
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.agent.llm_tools_client import GeminiToolCallingClient
from app.services.agent.runner import AgentRunner
from app.services.chat_dispatch import dispatch_answer
from app.services.retrieval.citation_verifier import CitationVerifier
from app.services.retrieval.clients import (
    GeminiChatClient,
    HTTPRerankClient,
    OpenAIEmbeddingClient,
)
from app.services.retrieval.hybrid_retriever import HybridRetriever
from app.services.retrieval.index_manager import IndexManager
from app.services.retrieval.rag_service import RAGService

DEFAULT_DATASET_PATH = PROJECT_ROOT / "eval" / "datasets" / "rag_agent_eval_v1.json"
DEFAULT_CHECKPOINT_PATH = PROJECT_ROOT / "eval" / "reports" / "ablation_checkpoint.jsonl"
DEFAULT_JSON_REPORT_PATH = PROJECT_ROOT / "eval" / "reports" / "ablation_report.json"
DEFAULT_MD_REPORT_PATH = PROJECT_ROOT / "docs" / "reports" / "m4-ablation-eval-report.md"

VALID_VARIANTS: tuple[str, ...] = ("v1", "v2", "v3", "v4", "v41")
VARIANT_LABELS: dict[str, str] = {
    "v1": "V1: Baseline Dense-Only RAG",
    "v2": "V2: Hybrid RRF RAG (Dense+BM25)",
    "v3": "V3: Full M2 RAG (+Rerank+DualGate+CiteVerify)",
    "v4": "V4: Full System (M2 + M3 Agent + SQL + Calc)",
    "v41": "V4.1: Auto Fast/Slow Router (V3 fast path + Agent slow path)",
}

_NUMBER_TOKEN_RE = re.compile(
    r"([+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[+-]?\d+(?:\.\d+)?)\s*(亿元|万元|亿|万|%)?"
)


def stratified_sample_questions(
    questions: list[dict[str, Any]],
    limit: int | None,
) -> list[dict[str, Any]]:
    """按 5 层（L1/L2/L3/L4/L5）原始比例确定性等比例抽样（最大余额法）。"""
    if limit is None or limit >= len(questions):
        return list(questions)
    if limit <= 0:
        return []

    by_layer: dict[str, list[dict[str, Any]]] = defaultdict(list)
    layer_order: list[str] = []
    for q in questions:
        layer = str(q["layer"])
        if layer not in by_layer:
            layer_order.append(layer)
        by_layer[layer].append(q)

    total = len(questions)
    raw_quotas = {layer: (len(by_layer[layer]) * limit) / total for layer in layer_order}
    alloc = {
        layer: min(len(by_layer[layer]), math.floor(raw_quotas[layer]))
        for layer in layer_order
    }

    remaining = limit - sum(alloc.values())
    remainders = sorted(
        layer_order,
        key=lambda lyr: (raw_quotas[lyr] - alloc[lyr], len(by_layer[lyr])),
        reverse=True,
    )
    for lyr in remainders:
        if remaining <= 0:
            break
        if alloc[lyr] < len(by_layer[lyr]):
            alloc[lyr] += 1
            remaining -= 1

    sampled: list[dict[str, Any]] = []
    for lyr in layer_order:
        items = by_layer[lyr]
        k = alloc[lyr]
        if k <= 0:
            continue
        if k >= len(items):
            sampled.extend(items)
        else:
            # 均匀步长抽样，覆盖各层前中后段题型
            step = len(items) / k
            picked_indices = [min(len(items) - 1, math.floor(i * step)) for i in range(k)]
            sampled.extend(items[idx] for idx in picked_indices)
    return sampled


def _extract_numeric_values(text: str) -> list[Decimal]:
    """从文本中提取标准化数值（同时保留原值和换算万/亿后的元级值，便于精确比对）。"""
    values: list[Decimal] = []
    for match in _NUMBER_TOKEN_RE.finditer(text):
        raw_num = match.group(1).replace(",", "")
        unit = match.group(2) or ""
        try:
            base = Decimal(raw_num)
        except InvalidOperation:
            continue
        values.append(base)
        if unit in ("万", "万元"):
            values.append(base * Decimal("10000"))
        elif unit in ("亿", "亿元"):
            values.append(base * Decimal("100000000"))
    return values


def _number_matches_answer(
    expected_str: str, answer_text: str, extracted_nums: list[Decimal]
) -> bool:
    clean_exp = expected_str.strip().replace(",", "").replace("%", "")
    clean_ans = answer_text.replace(",", "").replace(" ", "")
    if clean_exp and clean_exp in clean_ans:
        return True
    try:
        target = Decimal(clean_exp)
    except InvalidOperation:
        return False

    abs_target = abs(target)
    # 容差：小数字/百分比允许 ±0.03（兼容四舍五入），大金额允许 0.05% 相对误差
    tol = max(Decimal("0.03"), abs_target * Decimal("0.0005"))
    for candidate in extracted_nums:
        if abs(candidate - target) <= tol:
            return True
        # 兼容负号文字表述（如“下降 7.92%”匹配 expected "-7.92"）
        if target < 0 and abs(candidate - abs_target) <= tol and any(
            kw in answer_text for kw in ("下降", "减少", "降低", "负", "-")
        ):
            return True
    return False


def evaluate_answer_facts(
    *,
    answer_text: str,
    expected_facts: list[str],
    expected_numbers: list[str],
    is_refused: bool,
) -> dict[str, Any]:
    """确定性事实与数值命中评估。"""
    total_checks = len(expected_facts) + len(expected_numbers)
    if total_checks == 0:
        return {"matched": 0, "total": 0, "hit_ratio": 1.0, "passed": not is_refused}
    if is_refused:
        return {"matched": 0, "total": total_checks, "hit_ratio": 0.0, "passed": False}

    # 去除空白与 Markdown 强调符号（如 "**部门总监**审批" -> "部门总监审批"），对 V1-V4 公平一致
    cleaned_for_facts = re.sub(r"[*`]+", "", answer_text)
    norm_answer = re.sub(r"\s+", "", cleaned_for_facts).lower()
    extracted_nums = _extract_numeric_values(answer_text)

    matched = 0
    missing_facts: list[str] = []
    missing_numbers: list[str] = []

    for fact in expected_facts:
        norm_fact = re.sub(r"\s+", "", fact).lower()
        if norm_fact in norm_answer:
            matched += 1
        else:
            missing_facts.append(fact)

    for num_str in expected_numbers:
        if _number_matches_answer(num_str, answer_text, extracted_nums):
            matched += 1
        else:
            missing_numbers.append(num_str)

    hit_ratio = round(matched / total_checks, 4)
    return {
        "matched": matched,
        "total": total_checks,
        "hit_ratio": hit_ratio,
        "passed": matched == total_checks,
        "missing_facts": missing_facts,
        "missing_numbers": missing_numbers,
    }


def _percentile_int(values: list[int], p: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * p
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return int(ordered[lo])
    frac = idx - lo
    return int(round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac))


def compute_variant_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """根据逐题评测记录汇总全部确定性指标。"""
    by_layer: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        by_layer[str(rec["layer"])].append(rec)

    def _layer_fact_acc(layer_name: str) -> float:
        items = by_layer.get(layer_name, [])
        if not items:
            return 0.0
        return round(sum(1 for r in items if r.get("fact_passed")) / len(items), 4)

    answerable = [r for r in records if not r["expected_refusal"]]
    refusable = [r for r in records if r["expected_refusal"]]
    l4_items = by_layer.get("L4", [])
    l5_items = by_layer.get("L5", [])

    overall_answerable_acc = (
        round(sum(1 for r in answerable if r.get("fact_passed")) / len(answerable), 4)
        if answerable
        else 0.0
    )
    false_refusal_rate = (
        round(sum(1 for r in answerable if r.get("is_refused")) / len(answerable), 4)
        if answerable
        else 0.0
    )

    refusal_acc = (
        round(sum(1 for r in refusable if r.get("is_refused")) / len(refusable), 4)
        if refusable
        else 0.0
    )
    l4_refusal_acc = (
        round(sum(1 for r in l4_items if r.get("is_refused")) / len(l4_items), 4)
        if l4_items
        else 0.0
    )
    l5_refusal_acc = (
        round(sum(1 for r in l5_items if r.get("is_refused")) / len(l5_items), 4)
        if l5_items
        else 0.0
    )
    l4_short_circuit_rate = (
        round(
            sum(
                1
                for r in l4_items
                if r.get("refusal_layer") == "LAYER1_RERANK_GATE"
                and int(r.get("total_tokens", 0)) == 0
            )
            / len(l4_items),
            4,
        )
        if l4_items
        else 0.0
    )

    # 引用核验通过率与无引用率（在所有非拒答回答中统计）
    non_refused = [r for r in records if not r.get("is_refused")]
    total_verified_cites = sum(int(r.get("verified_count", 0)) for r in non_refused)
    total_dropped_cites = sum(int(r.get("dropped_count", 0)) for r in non_refused)
    total_cites = total_verified_cites + total_dropped_cites
    citation_verified_rate = (
        round(total_verified_cites / total_cites, 4) if total_cites > 0 else 0.0
    )
    uncited_rate = (
        round(sum(1 for r in non_refused if r.get("uncited_answer")) / len(non_refused), 4)
        if non_refused
        else 0.0
    )

    latencies = [int(r.get("latency_ms", 0)) for r in records]
    tokens = [int(r.get("total_tokens", 0)) for r in records]
    errors = sum(1 for r in records if r.get("error"))

    return {
        "total_questions": len(records),
        "errors": errors,
        "l1_accuracy": _layer_fact_acc("L1"),
        "l2_accuracy": _layer_fact_acc("L2"),
        "l3_accuracy": _layer_fact_acc("L3"),
        "overall_answerable_accuracy": overall_answerable_acc,
        "false_refusal_rate": false_refusal_rate,
        "refusal_accuracy": refusal_acc,
        "l4_refusal_accuracy": l4_refusal_acc,
        "l5_refusal_accuracy": l5_refusal_acc,
        "l4_layer1_short_circuit_rate": l4_short_circuit_rate,
        "citation_verified_rate": citation_verified_rate,
        "uncited_rate": uncited_rate,
        "verified_citations_total": total_verified_cites,
        "dropped_citations_total": total_dropped_cites,
        "p50_latency_ms": _percentile_int(latencies, 0.50),
        "p95_latency_ms": _percentile_int(latencies, 0.95),
        "avg_total_tokens": round(sum(tokens) / len(tokens), 1) if tokens else 0.0,
    }


def load_checkpoint(checkpoint_path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    completed: dict[tuple[str, str], dict[str, Any]] = {}
    if not checkpoint_path.is_file():
        return completed
    for line in checkpoint_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        key = (str(row.get("variant")), str(row.get("id")))
        completed[key] = row
    return completed


def append_checkpoint(checkpoint_path: Path, row: dict[str, Any]) -> None:
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    with checkpoint_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _build_stub_response(variant: str, q: dict[str, Any]) -> dict[str, Any]:
    """离线确定性 Stub 响应生成器（仅用于单测校验评测引擎与断点续跑，不用于真实报告）。"""
    layer = str(q["layer"])
    expected_refusal = bool(q["expected_refusal"])
    if variant == "v1":
        # V1 基线：无 BM25/Rerank/Layer1 门控/引用核验 -> L3 易失分、L4 无短路、引用未核验
        if expected_refusal:
            is_refused = layer == "L5"
            return {
                "answer": "[UNANSWERABLE]" if is_refused else "可能相关信息未找到但尝试猜测回答。",
                "route_type": "REFUSED" if is_refused else "RAG_ONLY",
                "is_refused": is_refused,
                "refusal_layer": "LAYER2_LLM_ABSTAIN" if is_refused else None,
                "verified_count": 0,
                "dropped_count": 0,
                "uncited_answer": not is_refused,
                "latency_ms": 900,
                "total_tokens": 1100,
            }
        # L3 跨源在 V1 失败，L1/L2 部分命中
        hit = layer in ("L1", "L2")
        ans = (
            " ".join([*q.get("expected_facts", []), *q.get("expected_numbers", [])])
            if hit
            else "无法执行 SQL 统计与计算。"
        )
        return {
            "answer": ans,
            "route_type": "RAG_ONLY",
            "is_refused": False,
            "refusal_layer": None,
            "verified_count": 0,
            "dropped_count": 0,
            "uncited_answer": True,
            "latency_ms": 950,
            "total_tokens": 1200,
        }

    if variant == "v2":
        if expected_refusal:
            is_refused = layer == "L5"
            return {
                "answer": "[UNANSWERABLE]" if is_refused else "尝试泛化回答。",
                "route_type": "REFUSED" if is_refused else "RAG_ONLY",
                "is_refused": is_refused,
                "refusal_layer": "LAYER2_LLM_ABSTAIN" if is_refused else None,
                "verified_count": 0,
                "dropped_count": 0,
                "uncited_answer": False,
                "latency_ms": 1100,
                "total_tokens": 1350,
            }
        hit = layer in ("L1", "L2")
        ans = (
            " ".join([*q.get("expected_facts", []), *q.get("expected_numbers", [])]) + " [C1]"
            if hit
            else "纯检索无法完成台账计算。"
        )
        return {
            "answer": ans,
            "route_type": "RAG_ONLY",
            "is_refused": False,
            "refusal_layer": None,
            "verified_count": 1 if hit else 0,
            "dropped_count": 0 if hit else 1,
            "uncited_answer": False,
            "latency_ms": 1150,
            "total_tokens": 1400,
        }

    if variant == "v3":
        if expected_refusal:
            is_l4 = layer == "L4"
            return {
                "answer": "[UNANSWERABLE]",
                "route_type": "REFUSED",
                "is_refused": True,
                "refusal_layer": "LAYER1_RERANK_GATE" if is_l4 else "LAYER2_LLM_ABSTAIN",
                "verified_count": 0,
                "dropped_count": 0,
                "uncited_answer": False,
                "latency_ms": 300 if is_l4 else 1400,
                "total_tokens": 0 if is_l4 else 1200,
            }
        hit = layer in ("L1", "L2")
        ans = (
            " ".join([*q.get("expected_facts", []), *q.get("expected_numbers", [])]) + " [C1]"
            if hit
            else "缺少台账 SQL 查询与安全计算能力。"
        )
        return {
            "answer": ans,
            "route_type": "RAG_ONLY",
            "is_refused": False,
            "refusal_layer": None,
            "verified_count": 1 if hit else 0,
            "dropped_count": 0,
            "uncited_answer": not hit,
            "latency_ms": 1450,
            "total_tokens": 1500,
        }

    # V4 完整系统
    if expected_refusal:
        is_l4 = layer == "L4"
        return {
            "answer": "[UNANSWERABLE]",
            "route_type": "REFUSED",
            "is_refused": True,
            "refusal_layer": "LAYER1_RERANK_GATE" if is_l4 else "LAYER2_LLM_ABSTAIN",
            "verified_count": 0,
            "dropped_count": 0,
            "uncited_answer": False,
            "latency_ms": 400 if is_l4 else 1800,
            "total_tokens": 0 if is_l4 else 1800,
        }
    ans = " ".join([*q.get("expected_facts", []), *q.get("expected_numbers", [])]) + " [C1]"
    return {
        "answer": ans,
        "route_type": q.get("expected_route", "HYBRID_AGENT"),
        "is_refused": False,
        "refusal_layer": None,
        "verified_count": 1,
        "dropped_count": 0,
        "uncited_answer": False,
        "latency_ms": 2200,
        "total_tokens": 2600,
    }


def _record_from_chat_response(
    *,
    variant: str,
    q: dict[str, Any],
    resp: ChatResponse,
) -> dict[str, Any]:
    fact_eval = evaluate_answer_facts(
        answer_text=resp.answer,
        expected_facts=list(q.get("expected_facts", [])),
        expected_numbers=list(q.get("expected_numbers", [])),
        is_refused=resp.is_refused,
    )
    return {
        "variant": variant,
        "id": q["id"],
        "layer": q["layer"],
        "question": q["question"],
        "expected_refusal": bool(q["expected_refusal"]),
        "expected_route": q.get("expected_route"),
        "trace_id": str(resp.trace_id),
        "route_type": resp.route_type,
        "is_refused": resp.is_refused,
        "refusal_layer": resp.refusal_layer,
        "answer_preview": resp.answer[:240],
        "fact_passed": fact_eval["passed"],
        "fact_hit_ratio": fact_eval["hit_ratio"],
        "missing_facts": fact_eval.get("missing_facts", []),
        "missing_numbers": fact_eval.get("missing_numbers", []),
        "verified_count": resp.verified_count,
        "dropped_count": resp.dropped_count,
        "uncited_answer": resp.uncited_answer,
        "steps_used": resp.steps_used,
        "fuse_triggered": resp.fuse_triggered,
        "latency_ms": resp.latency_ms,
        "total_tokens": resp.token_usage.total_tokens,
        "answer_full": resp.answer,
        "router_path": (resp.router_decision or {}).get("path"),
        "tool_names": [t.tool_name for t in resp.tool_calls],
        "error": None,
    }


def format_ablation_markdown_report(report: dict[str, Any]) -> str:
    meta = report["meta"]
    variants = report["variants"]
    lines = [
        "# M4 百题分层评测与 V1–V4 消融对比报告",
        "",
        (
            f"> **评测数据集**：`{meta['dataset']}`（总题库 {meta['dataset_total']} 题，"
            f"本次实测分层样本量 **{meta['sample_size']} 题**）  "
        ),
        (
            f"> **执行模式**：`{meta['execution_mode']}` | **模型栈**："
            f"Gemini `{meta['gemini_model']}` + Embedding `{meta['embedding_model']}` "
            f"+ Rerank `{meta['rerank_model']}`  "
        ),
        (
            f"> **Layer 1 拒答阈值**：`RAG_MIN_RERANK_SCORE = "
            f"{meta['rag_min_rerank_score']:.2f}` | **RPM 节流**：`{meta['rpm']}`"
        ),
        "",
        "## 1. V1–V4 核心指标横向对比表",
        "",
        (
            "| 消融版本 | L1 事实精准 | L2 表格数值 | L3 跨源推理 | L1–L3 总命中率 "
            "| 库内误拒率 | L4+L5 拒答率 | L4 零 LLM 短路率 | 引用核验通过率 "
            "| 无引用率 | P50 / P95 延迟 | 平均 Token |"
        ),
        (
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: "
            "| :---: | :---: | :---: | :---: |"
        ),
    ]
    for var_key in meta["evaluated_variants"]:
        m = variants[var_key]["metrics"]
        lines.append(
            f"| **{VARIANT_LABELS[var_key]}** "
            f"| {m['l1_accuracy'] * 100:.1f}% "
            f"| {m['l2_accuracy'] * 100:.1f}% "
            f"| {m['l3_accuracy'] * 100:.1f}% "
            f"| **{m['overall_answerable_accuracy'] * 100:.1f}%** "
            f"| {m['false_refusal_rate'] * 100:.1f}% "
            f"| **{m['refusal_accuracy'] * 100:.1f}%** "
            f"| {m['l4_layer1_short_circuit_rate'] * 100:.1f}% "
            f"| {m['citation_verified_rate'] * 100:.1f}% "
            f"| {m['uncited_rate'] * 100:.1f}% "
            f"| {m['p50_latency_ms']} / {m['p95_latency_ms']} ms "
            f"| {m['avg_total_tokens']:.0f} |"
        )

    lines.extend(
        [
            "",
            "## 2. 分层样本分布",
            "",
            "| 题型分层 | 本次样本量 | 考察重点 |",
            "| :---: | :---: | :--- |",
        ]
    )
    layer_desc = {
        "L1": "单文档条款/事实精准定位与 BM25 词面召回",
        "L2": "复杂财务表格与精确数值防篡改核验",
        "L3": "跨源联合推理（SQL 台账 + 制度检索 + AST 安全计算）",
        "L4": "库外无关问题 Layer 1 零 LLM 调用短路拒答",
        "L5": "库内高相似陷阱问题 Layer 2 `[UNANSWERABLE]` 零幻觉拒答",
    }
    for lyr in ("L1", "L2", "L3", "L4", "L5"):
        cnt = meta["layer_counts"].get(lyr, 0)
        lines.append(f"| **{lyr}** | {cnt} | {layer_desc[lyr]} |")

    lines.extend(
        [
            "",
            "## 3. 消融门禁结论",
            "",
        ]
    )
    if "v1" in variants and "v4" in variants:
        m1 = variants["v1"]["metrics"]
        m4 = variants["v4"]["metrics"]
        delta_acc = (m4["overall_answerable_accuracy"] - m1["overall_answerable_accuracy"]) * 100
        delta_l3 = (m4["l3_accuracy"] - m1["l3_accuracy"]) * 100
        delta_ref = (m4["refusal_accuracy"] - m1["refusal_accuracy"]) * 100
        lines.append(
            f"- **V4 vs V1 总命中率提升**：`{m1['overall_answerable_accuracy']*100:.1f}%` → "
            f"**`{m4['overall_answerable_accuracy']*100:.1f}%`**（`{delta_acc:+.1f} pp`）；"
        )
        lines.append(
            f"- **L3 跨源联合推理（SQL+RAG+Calc）**：`{m1['l3_accuracy']*100:.1f}%` → "
            f"**`{m4['l3_accuracy']*100:.1f}%`**（`{delta_l3:+.1f} pp`）；"
        )
        lines.append(
            f"- **L4+L5 拒答准确率**：`{m1['refusal_accuracy']*100:.1f}%` → "
            f"**`{m4['refusal_accuracy']*100:.1f}%`**（`{delta_ref:+.1f} pp`）；"
        )
    if "v41" in variants:
        m41 = variants["v41"]["metrics"]
        lines.append(
            f"- **V4.1（Auto 快慢双路）目标核查**：引用核验通过率 "
            f"`{m41['citation_verified_rate']*100:.1f}%`（目标 ≥ 85%）；"
            f"L4 零 LLM 短路率 `{m41['l4_layer1_short_circuit_rate']*100:.1f}%`（目标 100%）；"
            f"L4+L5 拒答率 `{m41['refusal_accuracy']*100:.1f}%`（目标 ≥ 95%）；"
            f"L1–L3 总命中率 `{m41['overall_answerable_accuracy']*100:.1f}%`（目标 ≥ 95%）；"
            f"P95 `{m41['p95_latency_ms']} ms`；平均 Token `{m41['avg_total_tokens']:.0f}`。"
        )
    if "v3" in variants:
        m3 = variants["v3"]["metrics"]
        sc_pct = m3["l4_layer1_short_circuit_rate"] * 100
        cv_pct = m3["citation_verified_rate"] * 100
        lines.append(
            f"- **V3（Full M2 RAG）Layer 1 库外短路率**：**`{sc_pct:.1f}%`**，"
            f"引用确定性核验通过率 **`{cv_pct:.1f}%`**。"
        )
    lines.append("")
    return "\n".join(lines)


async def run_ablation(
    *,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    variants: list[str] | tuple[str, ...] = VALID_VARIANTS,
    limit: int | None = None,
    rpm: float = 20.0,
    resume: bool = True,
    checkpoint_path: Path = DEFAULT_CHECKPOINT_PATH,
    json_output_path: Path | None = DEFAULT_JSON_REPORT_PATH,
    md_output_path: Path | None = DEFAULT_MD_REPORT_PATH,
    stub_mode: bool = False,
    settings: Settings | None = None,
    db_manager: DatabaseManager | None = None,
) -> dict[str, Any]:
    for v in variants:
        if v not in VALID_VARIANTS:
            raise ValueError(f"Unsupported variant: {v}. Expected one of {VALID_VARIANTS}")

    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    all_questions: list[dict[str, Any]] = dataset["questions"]
    sampled = stratified_sample_questions(all_questions, limit)

    completed_map: dict[tuple[str, str], dict[str, Any]] = (
        load_checkpoint(checkpoint_path) if resume else {}
    )
    if not resume and checkpoint_path.is_file():
        checkpoint_path.unlink(missing_ok=True)

    cfg = settings or get_settings()
    min_interval = (60.0 / rpm) if (rpm > 0 and not stub_mode) else 0.0

    own_manager = db_manager is None and not stub_mode
    manager: DatabaseManager | None = None
    rag_service: RAGService | None = None
    agent_runner: AgentRunner | None = None

    if not stub_mode:
        manager = db_manager or DatabaseManager(cfg)
        eff_emb = OpenAIEmbeddingClient.from_settings(cfg)
        eff_rr = HTTPRerankClient.from_settings(cfg)
        eff_chat = GeminiChatClient.from_settings(cfg)
        eff_tool = GeminiToolCallingClient.from_settings(cfg)
        index_manager = IndexManager(
            session_factory=manager.session_factory,
            settings=cfg,
            embedding_provider=eff_emb,
        )
        loaded = await index_manager.startup_load_bm25()
        if loaded == 0:
            raise RuntimeError("BM25 内存索引为空，请先运行演示语料导入与建索引。")

        retriever = HybridRetriever(
            index_manager=index_manager,
            embedding_provider=eff_emb,
            rerank_provider=eff_rr,
            settings=cfg,
        )
        verifier = CitationVerifier(min_fuzzy_score=cfg.rag_min_citation_fuzzy)
        rag_service = RAGService(
            session_factory=manager.session_factory,
            retriever=retriever,
            chat_client=eff_chat,
            settings=cfg,
            citation_verifier=verifier,
        )
        agent_runner = AgentRunner(
            session_factory=manager.session_factory,
            retriever=retriever,
            tool_client=eff_tool,
            settings=cfg,
            citation_verifier=verifier,
        )

    try:
        last_ts = 0.0
        for variant in variants:
            for idx, q in enumerate(sampled, start=1):
                key = (variant, str(q["id"]))
                if key in completed_map:
                    continue

                if min_interval > 0 and last_ts > 0:
                    wait_s = min_interval - (time.perf_counter() - last_ts)
                    if wait_s > 0:
                        await asyncio.sleep(wait_s)
                last_ts = time.perf_counter()

                if stub_mode:
                    stub = _build_stub_response(variant, q)
                    fact_eval = evaluate_answer_facts(
                        answer_text=stub["answer"],
                        expected_facts=list(q.get("expected_facts", [])),
                        expected_numbers=list(q.get("expected_numbers", [])),
                        is_refused=stub["is_refused"],
                    )
                    row = {
                        "variant": variant,
                        "id": q["id"],
                        "layer": q["layer"],
                        "question": q["question"],
                        "expected_refusal": bool(q["expected_refusal"]),
                        "expected_route": q.get("expected_route"),
                        "trace_id": None,
                        "route_type": stub["route_type"],
                        "is_refused": stub["is_refused"],
                        "refusal_layer": stub["refusal_layer"],
                        "answer_preview": stub["answer"][:240],
                        "fact_passed": fact_eval["passed"],
                        "fact_hit_ratio": fact_eval["hit_ratio"],
                        "missing_facts": fact_eval.get("missing_facts", []),
                        "missing_numbers": fact_eval.get("missing_numbers", []),
                        "verified_count": stub["verified_count"],
                        "dropped_count": stub["dropped_count"],
                        "uncited_answer": stub["uncited_answer"],
                        "steps_used": 0,
                        "fuse_triggered": None,
                        "latency_ms": stub["latency_ms"],
                        "total_tokens": stub["total_tokens"],
                        "error": None,
                    }
                else:
                    assert rag_service is not None and agent_runner is not None
                    req = ChatRequest(
                        question=q["question"],
                        mode={"v4": "agent", "v41": "auto"}.get(variant, "rag"),
                    )
                    try:
                        if variant == "v1":
                            resp = await rag_service.answer(
                                req,
                                enable_bm25=False,
                                enable_rerank=False,
                                enable_layer1_refusal=False,
                                enable_citation_verify=False,
                            )
                        elif variant == "v2":
                            resp = await rag_service.answer(
                                req,
                                enable_bm25=True,
                                enable_rerank=False,
                                enable_layer1_refusal=False,
                                enable_citation_verify=True,
                            )
                        elif variant == "v3":
                            resp = await rag_service.answer(
                                req,
                                enable_bm25=True,
                                enable_rerank=True,
                                enable_layer1_refusal=True,
                                enable_citation_verify=True,
                            )
                        elif variant == "v41":
                            resp = await dispatch_answer(
                                req, rag=rag_service, agent=agent_runner
                            )
                        else:
                            resp = await agent_runner.answer(req)
                        row = _record_from_chat_response(variant=variant, q=q, resp=resp)
                    except Exception as exc:
                        row = {
                            "variant": variant,
                            "id": q["id"],
                            "layer": q["layer"],
                            "question": q["question"],
                            "expected_refusal": bool(q["expected_refusal"]),
                            "expected_route": q.get("expected_route"),
                            "trace_id": None,
                            "route_type": "ERROR",
                            "is_refused": False,
                            "refusal_layer": None,
                            "answer_preview": "",
                            "fact_passed": False,
                            "fact_hit_ratio": 0.0,
                            "missing_facts": list(q.get("expected_facts", [])),
                            "missing_numbers": list(q.get("expected_numbers", [])),
                            "verified_count": 0,
                            "dropped_count": 0,
                            "uncited_answer": True,
                            "steps_used": 0,
                            "fuse_triggered": None,
                            "latency_ms": 0,
                            "total_tokens": 0,
                            "error": str(exc)[:240],
                        }
                    print(
                        f"[{variant.upper()} {idx}/{len(sampled)}] {q['id']} | "
                        f"route={row['route_type']} refused={row['is_refused']} "
                        f"fact={row['fact_passed']} "
                        f"cites={row['verified_count']}/{row['dropped_count']} "
                        f"ms={row['latency_ms']} tok={row['total_tokens']}",
                        flush=True,
                    )

                completed_map[key] = row
                append_checkpoint(checkpoint_path, row)
    finally:
        if own_manager and manager is not None:
            await manager.dispose()

    layer_counts: dict[str, int] = defaultdict(int)
    for q in sampled:
        layer_counts[str(q["layer"])] += 1

    variants_report: dict[str, Any] = {}
    for variant in variants:
        v_rows = [completed_map[(variant, str(q["id"]))] for q in sampled]
        variants_report[variant] = {
            "label": VARIANT_LABELS[variant],
            "metrics": compute_variant_metrics(v_rows),
            "records": v_rows,
        }

    report: dict[str, Any] = {
        "meta": {
            "dataset": dataset_path.name,
            "dataset_total": len(all_questions),
            "sample_size": len(sampled),
            "layer_counts": dict(layer_counts),
            "evaluated_variants": list(variants),
            "execution_mode": "offline_stub" if stub_mode else "live_api",
            "gemini_model": cfg.gemini_model,
            "embedding_model": cfg.embedding_model,
            "rerank_model": cfg.rerank_model,
            "rag_min_rerank_score": cfg.rag_min_rerank_score,
            "rpm": rpm,
        },
        "variants": variants_report,
    }

    if json_output_path is not None:
        json_output_path.parent.mkdir(parents=True, exist_ok=True)
        json_output_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if md_output_path is not None:
        md_output_path.parent.mkdir(parents=True, exist_ok=True)
        md_output_path.write_text(
            format_ablation_markdown_report(report),
            encoding="utf-8",
        )
    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="100 题分层评测与 V1–V4 消融门禁脚本")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument(
        "--variants",
        type=str,
        default="v1,v2,v3,v4",
        help="逗号分隔的消融版本列表（v1,v2,v3,v4,v41）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="可选：按 5 层等比例分层抽样题数（不填默认全量 100 题）",
    )
    parser.add_argument("--rpm", type=float, default=20.0, help="外部 API 节流上限（次/分钟）")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="启用 JSONL 断点续跑（跳过已完成题项）",
    )
    parser.add_argument("--checkpoint", type=Path, default=DEFAULT_CHECKPOINT_PATH)
    parser.add_argument("--json-output", type=Path, default=DEFAULT_JSON_REPORT_PATH)
    parser.add_argument("--md-output", type=Path, default=DEFAULT_MD_REPORT_PATH)
    parser.add_argument("--stub", action="store_true", help="离线确定性 Stub 验证模式")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    variants = [v.strip().lower() for v in args.variants.split(",") if v.strip()]
    report = asyncio.run(
        run_ablation(
            dataset_path=args.dataset,
            variants=variants,
            limit=args.limit,
            rpm=args.rpm,
            resume=args.resume,
            checkpoint_path=args.checkpoint,
            json_output_path=args.json_output,
            md_output_path=args.md_output,
            stub_mode=args.stub,
        )
    )
    print("\n" + format_ablation_markdown_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
