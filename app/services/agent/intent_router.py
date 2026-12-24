"""
轻量确定性快慢双路路由器（零 LLM 调用、纯规则 + 特征打分，通常 < 1ms）。

- 慢路径（Agent）：台账统计/聚合/筛选、跨源联动（对照制度/审批级别/复核状态）、明确计算诉求；
- 快路径（V3 RAG）：单文档条款查证、单表查值、库外无关题与库内陷阱题（享受 Layer 1 零 LLM 短路）。

决策原因会随 Trace 写入 ``query_traces.sql_debug.router_decision``。
"""

from __future__ import annotations

import re
import time
from typing import Any, Literal

ROUTER_VERSION = "rule-v1"
RoutePath = Literal["fast", "slow"]

# ---- 强特征：命中任一即走 Agent 慢路径 ----
_STRONG_PATTERNS: dict[str, re.Pattern[str]] = {
    "calc_explicit": re.compile(
        r"计算器|算一下|算出|折算|同比|环比|差额|增幅|降幅|增长率|增长额|增长了多少"
        r"|变动额|变动率|毛利|资产负债率|高出|多出|相差"
    ),
    "stat_aggregate": re.compile(
        r"排名|降序|升序|多少份|多少家|统计|筛选|汇总|各类别|各状态|最大的合同|最高的合同"
    ),
    "ledger_lookup": re.compile(
        r"查询.{0,12}台账|查台账|台账中|台账里|从台账|财务台账|documents\s*表"
    ),
    "cross_source": re.compile(
        r"对照(?:《|制度|审批|管理办法)|核对制度|审批级别|复核状态|未过复核|未完成复核|待复核|已过审"
        r"|是否触发"
    ),
    "scenario_calc": re.compile(
        r"\d+\s*(?:晚|天|人|份|台)[^。？?]{0,60}(?:总计|合计|共计|总共|一共|最高可报销)"
    ),
}
# ---- 弱特征：累计 >= 3 分才走慢路径 ----
_WEAK_PATTERNS: dict[str, tuple[re.Pattern[str], int]] = {
    "ledger_term": (
        re.compile(r"台账|PENDING_REVIEW|AUTO_APPROVED|MANUALLY_APPROVED|NEEDS_REVIEW"),
        2,
    ),
    "amount_threshold": (
        re.compile(r"(?:超过|大于|小于|高于|低于|不超过|不少于|不低于)\s*\d+(?:\.\d+)?\s*(?:亿元|万元|元)"),
        2,
    ),
    "which_contracts": (re.compile(r"哪份合同|哪些合同|哪几份|合同有哪些|哪个合同"), 2),
    "ratio_or_avg": (re.compile(r"占比|平均|总数"), 2),
    "sum_term": (re.compile(r"合计|总计|总金额|总额"), 1),
}
# ---- 负特征：单条款/单表查证 ----
_CLAUSE_RE = re.compile(
    r"(?:根据|依据|按照)[^，。？?]{0,40}条款\s*\d|条款\s*\d+\.\d+|第\s*\d+\s*条"
)
_WEAK_THRESHOLD = 3


def decide_route(question: str) -> dict[str, Any]:
    """返回可 JSON 序列化的路由决策：{path, score, matched, reason, router_version, latency_us}。"""
    start = time.perf_counter()
    text = (question or "").strip()

    strong = [name for name, pat in _STRONG_PATTERNS.items() if pat.search(text)]
    weak_hits: list[str] = []
    weak_score = 0
    for name, (pat, weight) in _WEAK_PATTERNS.items():
        if pat.search(text):
            weak_hits.append(name)
            weak_score += weight
    clause_penalty = 2 if _CLAUSE_RE.search(text) else 0
    weak_net = max(0, weak_score - clause_penalty)

    if strong:
        path: RoutePath = "slow"
        reason = "命中强特征：" + "、".join(strong)
        score = 10 + len(strong)
    elif weak_net >= _WEAK_THRESHOLD:
        path = "slow"
        reason = f"弱特征累计 {weak_net} 分（{'、'.join(weak_hits)}）≥ {_WEAK_THRESHOLD}"
        score = weak_net
    else:
        path = "fast"
        score = weak_net
        reason = (
            "单文档条款/单表查值/库外或陷阱题，走 V3 快路径（Layer 1 零 LLM 短路）"
            if not weak_hits
            else f"弱特征不足（{'、'.join(weak_hits)}，净分 {weak_net} < {_WEAK_THRESHOLD}）"
        )

    return {
        "path": path,
        "score": score,
        "matched": [*strong, *weak_hits],
        "clause_penalty": clause_penalty,
        "reason": reason,
        "router_version": ROUTER_VERSION,
        "latency_us": int((time.perf_counter() - start) * 1_000_000),
    }
