"""
轻量确定性快慢双路路由器（零 LLM 调用、纯规则 + 特征打分，通常 < 1ms）。

- 慢路径（Agent）：台账统计/聚合/筛选、跨源联动（对照制度/审批级别/复核状态）、
  明确或隐式比较/计算诉求；
- 快路径（V3 RAG）：单文档条款原文查证、单表查值、库外无关题与库内陷阱题
  （享受 Layer 1 零 LLM 短路）。

v1.2 (`rule-v2`) 升级：
1. 引入「条款原文/制度规定查询抑制信号」，降低含“审批/复核/计算/超过”词面的纯条款查询误路由；
2. 泛化中文口语化比较、算术、情景试算（含中文数字）、多单聚合与待审状态句式特征；
3. 对落入灰区（borderline）的样本输出显式标记，支持按需启用可选轻量 LLM 二次确认开关
   （默认关闭以保持 0ms）。

决策原因会随 Trace 写入 ``query_traces.sql_debug.router_decision``。
"""

from __future__ import annotations

import re
import time
from typing import Any, Literal

ROUTER_VERSION = "rule-v2"
RoutePath = Literal["fast", "slow"]
BorderlinePolicy = Literal["fast", "conservative_slow"]

# ---- 强特征：明确/隐式计算、聚合排序、台账查询、跨源合规与口语化待审状态 ----
# 注意：计算/聚合类强特征（_COMPUTE_STRONG_KEYS）不受“制度原文查询”抑制；
# 而涉及政策/状态词面的强特征（_POLICY_SENSITIVE_STRONG_KEYS）在纯条款原文查询中会被抑制。
_STRONG_PATTERNS: dict[str, re.Pattern[str]] = {
    "calc_explicit": re.compile(
        r"计算器|算一下|算出|折算|换算|同比|环比|差额|增幅|降幅|增长率|增长额|增长了多少"
        r"|变动额|变动率|毛利率|资产负债率|杠杆率|高出|多出|相差|多少倍|几倍|倍数"
    ),
    "multi_entity_compare": re.compile(
        r"(?:对比|比较|横向对比|横向比较)[^。？?]{0,60}"
        r"(?:营业收入|营收|净利润|归母|扣非|总资产|净资产|股东权益|总负债|现金流"
        r"|合同金额|中标金额|预算金额|最高限价|毛利率|净利率|ROE|EPS|每股收益|财务指标|业绩)"
    ),
    "colloquial_math": re.compile(
        r"乘以|除以|加上|减去|加起来|相加|相减|相乘|相除|占几成|占百分之多少|均价|平均每"
    ),
    "implicit_comparison": re.compile(
        r"比.{1,15}(?:多|少|高|低|贵|便宜|大|小).{0,8}(?:多少|几倍|几成|百分之|万)"
        r"|(?:谁|哪个|哪份|哪笔).{0,6}(?:贵|便宜|高|低|大|小|多|少).{0,10}(?:多少|几倍|万|元)"
        r"|(?:跟|与|和)(?:去年|上年|上一年|同期).{0,6}比.{0,18}(?:涨|跌|增|减|多|少|变化|差)"
    ),
    "stat_aggregate": re.compile(
        r"降序|升序|从[多高低大小少]到[多高低大小少]|排序"
        r"|(?:按|进行|列出).{0,10}排名|排名.{0,6}(?:前|列表|展示|对比)"
        r"|多少份|多少家|统计|筛选|汇总|各类别|各状态|最大的合同|最高的合同"
        r"|(?:哪份|哪笔|哪个).{0,8}(?:最大|最小|最高|最低|最贵|最便宜)"
    ),
    "ledger_lookup": re.compile(
        r"查询.{0,12}台账|查台账|台账中|台账里|从台账|财务台账|documents\s*表"
    ),
    "cross_source": re.compile(
        r"对照(?:《|制度|审批|管理办法)|核对制度|审批级别|复核状态|未过复核|未完成复核|待复核|已过审"
        r"|是否触发"
        r"|(?:按|照|依据|根据).{0,12}(?:制度|审批流程|管理办法|公司规定)"
        r".{0,25}(?:归谁|谁管|谁签|由谁审批|需要谁|要不要)"
    ),
    "colloquial_status": re.compile(
        r"还没审完|未审完|未过审|待审核|待确认|没审批完"
    ),
    "scenario_calc": re.compile(
        r"(?:[一二三四五六七八九十两百千\d]+)\s*(?:晚|天|人|份|台|个)"
        r"[^。？?]{0,60}(?:总计|合计|共计|总共|一共|最高可报销|报销上限)"
    ),
}

_COMPUTE_STRONG_KEYS: frozenset[str] = frozenset(
    {
        "calc_explicit",
        "multi_entity_compare",
        "colloquial_math",
        "implicit_comparison",
        "stat_aggregate",
        "scenario_calc",
    }
)
_POLICY_SENSITIVE_STRONG_KEYS: frozenset[str] = frozenset(
    {"ledger_lookup", "cross_source", "colloquial_status"}
)

# ---- 弱特征：累计净分 >= 3 才走慢路径 ----
_WEAK_PATTERNS: dict[str, tuple[re.Pattern[str], int]] = {
    "ledger_term": (
        re.compile(r"台账|PENDING_REVIEW|AUTO_APPROVED|MANUALLY_APPROVED|NEEDS_REVIEW"),
        2,
    ),
    "amount_threshold": (
        re.compile(
            r"(?:超过|大于|小于|高于|低于|不超过|不少于|不低于)\s*\d+(?:\.\d+)?\s*(?:亿元|万元|元|万)"
            r"|(?:百万|千万|十万|万元|亿元)(?:以上|以下)"
        ),
        2,
    ),
    "which_deals": (
        re.compile(
            r"哪份合同|哪些合同|哪几份|合同有哪些|哪个合同|哪几家"
            r"|几单|几笔|有几个|有几份|有几笔|有几单|多少个|多少笔|多少单"
        ),
        2,
    ),
    "ratio_or_avg": (re.compile(r"占比|平均|总数"), 2),
    "sum_term": (re.compile(r"合计|总计|总金额|总额|一共多少钱|总共多少钱"), 1),
}

# ---- 负特征 / 抑制信号：单文档条款原文、制度定义与条款位置查询 ----
_CLAUSE_RE = re.compile(
    r"(?:根据|依据|按照)[^，。？?]{0,40}条款\s*\d|条款\s*\d+\.\d+|第\s*\d+\s*条"
    r"|(?:超过|达到|以上|以下|低于|高于)[^，。？?]{0,12}时[^，。？?]{0,20}(?:审批权限|审批流程|审批时限|审批层级|标准|规定|要求)"
)
_DOC_QUOTE_SUPPRESS_RE = re.compile(
    r"条款原文|原文(?:是)?怎么写|原文(?:是)?怎么约定|原文中直接写明"
    r"|怎么规定的|是如何规定的|具体怎么规定|在文档第几条|在第几条|划分原则"
    r"|制度原文|什么情况下.{0,20}(?:标记|触发|进入)|条款.{0,6}是怎么写的"
)
_WEAK_THRESHOLD = 3


def decide_route(
    question: str,
    *,
    borderline_policy: BorderlinePolicy = "fast",
) -> dict[str, Any]:
    """返回可 JSON 序列化的路由决策 dict。

    包含审计字段：
    - raw_decision: 规则快筛原始判定（'fast' | 'slow'）
    - borderline: 是否落入规则灰区
    - policy_applied: 本次生效的灰区策略（'fast' | 'conservative_slow'）
    - final_route / path: 最终执行路径（'fast' | 'slow'）
    """
    start = time.perf_counter()
    text = (question or "").strip()

    strong_raw = [name for name, pat in _STRONG_PATTERNS.items() if pat.search(text)]
    has_doc_quote_suppress = bool(_DOC_QUOTE_SUPPRESS_RE.search(text))
    has_clause_ref = bool(_CLAUSE_RE.search(text))

    # 纯条款原文/制度规定查询时，仅保留明确计算/聚合类强特征，抑制政策/台账词面误触发
    suppressed_features: list[str] = []
    if has_doc_quote_suppress and not any(k in _COMPUTE_STRONG_KEYS for k in strong_raw):
        strong = [k for k in strong_raw if k not in _POLICY_SENSITIVE_STRONG_KEYS]
        suppressed_features = [k for k in strong_raw if k in _POLICY_SENSITIVE_STRONG_KEYS]
    else:
        strong = strong_raw

    weak_hits: list[str] = []
    weak_score = 0
    for name, (pat, weight) in _WEAK_PATTERNS.items():
        if pat.search(text):
            weak_hits.append(name)
            weak_score += weight

    clause_penalty = 3 if has_doc_quote_suppress else (2 if has_clause_ref else 0)
    weak_net = max(0, weak_score - clause_penalty)

    if strong:
        raw_decision: RoutePath = "slow"
        reason = "命中强特征：" + "、".join(strong)
        score = 10 + len(strong)
        borderline = False
    elif weak_net >= _WEAK_THRESHOLD:
        raw_decision = "slow"
        reason = f"弱特征累计 {weak_net} 分（{'、'.join(weak_hits)}）≥ {_WEAK_THRESHOLD}"
        score = weak_net
        borderline = weak_net == _WEAK_THRESHOLD
    else:
        raw_decision = "fast"
        score = weak_net
        # 灰区定义：触发了强特征抑制，或弱特征净分紧贴阈值（差 1 分即达慢路径）
        borderline = bool(suppressed_features) or (weak_net == _WEAK_THRESHOLD - 1)
        if suppressed_features:
            reason = (
                f"命中条款原文/制度规定查询抑制信号，已抑制词面特征（{'、'.join(suppressed_features)}），"
                "走 V3 快路径"
            )
        elif not weak_hits:
            reason = "单文档条款/单表查值/库外或陷阱题，走 V3 快路径（Layer 1 零 LLM 短路）"
        else:
            reason = f"弱特征不足（{'、'.join(weak_hits)}，净分 {weak_net} < {_WEAK_THRESHOLD}）"

    policy_applied: BorderlinePolicy = (
        "conservative_slow" if borderline_policy == "conservative_slow" else "fast"
    )
    if raw_decision == "fast" and borderline and policy_applied == "conservative_slow":
        final_route: RoutePath = "slow"
        reason = f"{reason}；命中灰区保守策略（conservative_slow），升级至 Agent 慢路径"
    else:
        final_route = raw_decision

    return {
        "path": final_route,
        "raw_decision": raw_decision,
        "final_route": final_route,
        "policy_applied": policy_applied,
        "score": score,
        "matched": [*strong, *weak_hits],
        "suppressed": suppressed_features,
        "clause_penalty": clause_penalty,
        "borderline": borderline,
        "reason": reason,
        "router_version": ROUTER_VERSION,
        "latency_us": int((time.perf_counter() - start) * 1_000_000),
    }
