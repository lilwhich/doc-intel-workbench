"""
只读诊断脚本：解析 eval/reports/ablation_report.json 中 V3 与 V4
全部被拦截及无引用样本，基于实际工具轨迹与通用特征输出 4 类归因报告。

数据来源：
- eval/reports/ablation_report.json（V3 / V4 全量实测记录）
- PG document_chunks 与 query_traces（严格仅 SELECT，不写库）

归因分类（互斥，按优先级）：
  A：真实调用了 safe_calc / sql_query 后，工具派生数值混写进带 [C#] 句引起的误杀
     （严禁将零工具调用的纯 RAG_ONLY 样本误归入 A 类）
  B：金额/百分比单位等价换算（万元 vs 元、% vs 小数、合理四舍五入）引起的误杀
  C：模型跨块汇总、角标错位、导语冒号句挂角标或条款首行被标题吞并导致的错位
  D：模型真实编造错误数字/编号/原文未载日期，或纯 RAG 自行口算衍生值，或陷阱题未拒答拼凑
  U：上游报错导致空答或未输出角标（非核验拦截）
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import text

from app.config import PROJECT_ROOT, get_settings
from app.db.session import DatabaseManager

ABLATION_REPORT = PROJECT_ROOT / "eval" / "reports" / "ablation_report.json"
OUT_MD = PROJECT_ROOT / "docs" / "reports" / "v1.1-citation-root-cause.md"
OUT_JSON = PROJECT_ROOT / "eval" / "reports" / "citation_root_cause.json"

_CITE_RE = re.compile(r"\[C\d+(?:\s*[,，]\s*C\d+)*\]", re.IGNORECASE)
_NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_REASON_NUM_RE = re.compile(r"关键数值\s*([+-]?[\d,\.]+)\s*(亿元|万元|亿|万|元)?")
_REASON_PCT_RE = re.compile(r"百分比\s*([+-]?[\d\.]+)%")
_REASON_DATE_RE = re.compile(r"日期\s*(\S+)")
_WAN_AND_YUAN_RE = re.compile(r"\d[\d,]*(?:\.\d+)?\s*万元.*\d[\d,]*(?:\.\d+)?\s*元")
_YUAN_AND_WAN_RE = re.compile(r"\d[\d,]*(?:\.\d+)?\s*元.*\d[\d,]*(?:\.\d+)?\s*万元")
_FOUR_DEC_AND_TWO_DEC_RE = re.compile(r"\d+\.\d{4}\b")
_ARITH_EXPR_RE = re.compile(r"(?:\d[\d,]*(?:\.\d+)?\s*[×xX*/+-]\s*\d[\d,]*(?:\.\d+)?\s*=|=)")
_COLON_INTRO_CITE_RE = re.compile(r"(?:如下|分别为|包括|明细)\s*\[C\d+\]\s*[：:]")

CATEGORY_LABELS = {
    "A": "工具派生数值（safe_calc / sql_results）混写进带 [C#] 句误杀",
    "B": "金额/百分比单位等价换算（万元/元、%/小数、四舍五入）误杀",
    "C": "跨块汇总/角标错位/导语挂标/条款首行被 section_title 吞并",
    "D": "模型编造或推断原文未载数字/日期、纯 RAG 自行口算或陷阱题未拒答（必须拦截）",
    "U": "上游 API 报错或未输出任何 [C#] 角标",
}


def _dec(raw: str) -> Decimal | None:
    try:
        return Decimal(raw.replace(",", ""))
    except InvalidOperation:
        return None


def _extract_decimals(raw: str) -> list[Decimal]:
    out: list[Decimal] = []
    for m in _NUM_RE.finditer(raw):
        val = _dec(m.group(0))
        if val is not None:
            out.append(val)
    return out


def _has_heading_swallowed_clause(
    question: str,
    answer: str,
    chunks: list[tuple[str, str, str]],
) -> str | None:
    """检查回答所涉条款是否因旧版 chunker 将首行误吞进 section_title 而从 content 消失。"""
    clause_hits = re.findall(r"(?<!\d)条款\s*(\d{1,2}\.\d{1,2})(?!\d)", question + " " + answer)
    for num in dict.fromkeys(clause_hits):
        for fname, sec, content in chunks:
            if num in sec and num not in content:
                if "：" in sec or len(sec.split("/")[-1].strip()) > 30:
                    return f"{fname} 的条款 {num} 首行被误写入 section_title，未进入 content"
                return f"{fname} 的条款编号 {num} 仅存于 section_title，表格 content 未包含"
    return None


def _extract_tool_numbers_from_sql_debug(sql_debug: dict[str, Any] | None) -> list[Decimal]:
    """仅从真实落盘的 sql_results 与 calc_results 中提取数值。"""
    if not sql_debug:
        return []
    nums: list[Decimal] = []
    for snap in sql_debug.get("sql_results") or []:
        for row in snap.get("rows") or []:
            if not isinstance(row, dict):
                continue
            for col, val in row.items():
                if val is None or isinstance(val, bool):
                    continue
                if str(col).lower() == "id" or str(col).lower().endswith("_id"):
                    continue
                if isinstance(val, (int, float)):
                    d = _dec(str(val))
                    if d is not None:
                        nums.append(d)
                elif isinstance(val, str) and re.fullmatch(r"[+-]?\d+(?:\.\d+)?", val.strip()):
                    d = _dec(val.strip())
                    if d is not None:
                        nums.append(d)
    for calc in sql_debug.get("calc_results") or []:
        if not isinstance(calc, dict) or not calc.get("ok"):
            continue
        for key in ("result", "formatted_percent"):
            raw = calc.get(key)
            if isinstance(raw, str):
                cleaned = raw.strip().rstrip("%")
                d = _dec(cleaned)
                if d is not None:
                    nums.append(d)
                    if raw.strip().endswith("%"):
                        nums.append(d / Decimal("100"))
    return nums


def _has_real_tool_execution(rec: dict[str, Any], sql_debug: dict[str, Any] | None) -> bool:
    """判定该样本是否真实执行了 SQL 或安全计算器工具（纯 RAG_ONLY 一律返回 False）。"""
    route = str(rec.get("route_type") or "").upper()
    if route == "RAG_ONLY":
        return False
    if sql_debug:
        has_sql = bool(sql_debug.get("sql_results"))
        has_calc = any(
            isinstance(c, dict) and c.get("ok") for c in (sql_debug.get("calc_results") or [])
        )
        if has_sql or has_calc:
            return True
    return route in {"HYBRID_AGENT", "SQL_ONLY"}


def _classify_from_trace_reason(
    reason: str,
    *,
    has_tools: bool,
    tool_numbers: list[Decimal],
    chunk_text: str,
    corpus_numbers: list[Decimal],
    section_title: str,
) -> tuple[str, str]:
    if reason.startswith("LOW_SOURCE_GROUNDING"):
        if "：" in section_title or len(section_title.split("/")[-1].strip()) > 30:
            return "C", f"条款首行被吞入 section_title 导致原文词面不足（{reason}）"
        return "C", f"导语/跨块改写导致句级词面锚定不足（{reason}）"
    if reason.startswith("CHUNK_ID"):
        return "D", f"编造越界引用编号（{reason}）"
    if _REASON_DATE_RE.search(reason):
        return "D", f"日期未在引用原文中出现（{reason}）"

    m_pct = _REASON_PCT_RE.search(reason)
    m_num = _REASON_NUM_RE.search(reason)
    if m_pct:
        val = _dec(m_pct.group(1))
        if val is not None:
            ratio = val / Decimal("100")
            if has_tools and any(
                abs(val - t) <= Decimal("0.01") or abs(ratio - t) <= Decimal("0.0005")
                for t in tool_numbers
            ):
                return "A", f"计算/台账派生百分比混写进 [C#] 句（{reason}）"
            if any(abs(ratio - c) <= Decimal("0.0005") for c in _extract_decimals(chunk_text)):
                return "B", f"百分比与原文小数等价换算误杀（{reason}）"
            if f"{m_pct.group(1)}%" in section_title:
                return "C", f"税率/比例位于被吞入 section_title 的首行（{reason}）"
            return ("C" if val in corpus_numbers else "D"), reason

    if m_num:
        val = _dec(m_num.group(1))
        unit = m_num.group(2) or ""
        if val is not None:
            cands = [val]
            if unit in {"万元", "万"}:
                cands.append(val * Decimal(10000))
            elif unit in {"亿元", "亿"}:
                cands.append(val * Decimal(100000000))
            elif val >= Decimal(10000):
                cands.append(val / Decimal(10000))

            if has_tools and any(
                abs(c - t) <= Decimal("0.01") for c in cands for t in tool_numbers
            ):
                return "A", f"工具派生数值混写进 [C#] 句（{reason}）"

            chunk_nums = _extract_decimals(chunk_text)
            if any(
                abs(c - p) <= max(Decimal("0.01"), abs(c) * Decimal("0.0005"))
                for c in cands
                for p in chunk_nums
            ):
                return "B", f"万元/元单位等价或精度差异误杀（{reason}）"
            if m_num.group(1) in section_title:
                return "C", f"条款编号/首行数值位于 section_title（{reason}）"
            return ("C" if any(c in corpus_numbers for c in cands) else "D"), reason

    return "C", reason


def _classify_record_offline(
    rec: dict[str, Any],
    *,
    chunks: list[tuple[str, str, str]],
    corpus_numbers: list[Decimal],
    matched_trace: tuple[dict[str, Any], dict[str, Any]] | None,
) -> tuple[str, str]:
    """
    通用数据驱动归因（无题号/具体字面硬编码，且严禁把零工具调用的 RAG_ONLY 误归入 A 类）。
    """
    if rec.get("error"):
        return "U", f"上游 API 报错（{rec['error']}），未生成回答"

    ans = rec.get("answer_preview") or ""
    q = rec.get("question") or ""

    if not _CITE_RE.search(ans) and rec.get("dropped_count", 0) == 0:
        return "U", "回答未输出任何 [C#] 角标"

    cdebug, sdebug = matched_trace if matched_trace else (None, None)
    has_tools = _has_real_tool_execution(rec, sdebug)
    tool_numbers = _extract_tool_numbers_from_sql_debug(sdebug) if has_tools else []

    # 1. 若有真实 PG Trace 的逐条 drop_reason，优先按实际核验日志与工具返回值精确分类
    if cdebug:
        dropped_items = [
            c
            for c in (cdebug.get("citations") or [])
            if isinstance(c, dict) and not c.get("verified")
        ]
        if dropped_items:
            first_drop = dropped_items[0]
            reason = str(first_drop.get("drop_reason") or "")
            sec = str(first_drop.get("section_title") or "")
            quote = str(first_drop.get("quote") or "")
            return _classify_from_trace_reason(
                reason,
                has_tools=has_tools,
                tool_numbers=tool_numbers,
                chunk_text=quote,
                corpus_numbers=corpus_numbers,
                section_title=sec,
            )

    # 2. L5 陷阱题未拒答：强行拼凑无关条款或超纲数值
    if rec.get("layer") == "L5" and not rec.get("is_refused"):
        return "D", "库内陷阱题未触发 Layer 2 拒答，拼凑原文未载档位或无关条款"

    # 3. 通用单位/精度等价换算特征（万元 <-> 元、4 位小数 <-> 2 位小数）
    if (
        _WAN_AND_YUAN_RE.search(ans)
        or _YUAN_AND_WAN_RE.search(ans)
        or _FOUR_DEC_AND_TWO_DEC_RE.search(ans)
    ):
        return "B", "金额单位换算（万元/元）或小数精度差异导致的数值等价误杀"

    # 4. 仅真实调用了 SQL / safe_calc 的 Agent 样本才允许归类为 A（工具派生值混写）
    if has_tools and (rec.get("layer") == "L3" or _ARITH_EXPR_RE.search(ans)):
        return (
            "A",
            "台账查询值（sql_results）或安全计算器结果（safe_calc）混写进带 [C#] 句导致误杀",
        )

    # 5. 纯 RAG 零工具调用却自行心算推导等式 -> 归入 D 类（严禁伪归因为工具派生误杀）
    if not has_tools and _ARITH_EXPR_RE.search(ans):
        return "D", "纯 RAG（零工具调用）模式下模型自行心算/推导原文未载数值并挂 [C#] 触发拦截"

    # 6. 切分错位：条款首行被 section_title 吞并
    swallowed = _has_heading_swallowed_clause(q, ans, chunks)
    if swallowed:
        return "C", f"切分错位：{swallowed}"

    # 7. 导语冒号句挂 [C#] 拖累 cite_key 聚合失败
    if _COLON_INTRO_CITE_RE.search(ans):
        return "C", "导语冒号句挂 [C#] 触发 LOW_SOURCE_GROUNDING，连带影响同 cite_key 聚合结果"

    return "C", "跨块汇总、角标错位或句级词面改写幅度较大导致锚定不足"


async def analyze_ablation_report(report_path: Path = ABLATION_REPORT) -> dict[str, Any]:
    data = json.loads(report_path.read_text(encoding="utf-8"))
    mgr = DatabaseManager(get_settings())
    chunks: list[tuple[str, str, str]] = []
    traces_by_id: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    traces_by_q: dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]] = {}
    try:
        async with mgr.session_factory() as s:
            chunk_rows = (
                await s.execute(
                    text(
                        "SELECT d.file_name, c.section_title, c.content "
                        "FROM document_chunks c JOIN documents d ON d.id = c.doc_id"
                    )
                )
            ).all()
            chunks = [(str(r[0]), str(r[1] or ""), str(r[2] or "")) for r in chunk_rows]
            tr_rows = (
                await s.execute(
                    text(
                        "SELECT trace_id::text, question, route_type, citation_debug, sql_debug "
                        "FROM query_traces"
                    )
                )
            ).all()
            for tid, q_text, r_type, cdebug, sdebug in tr_rows:
                pair = (cdebug or {}, sdebug or {})
                traces_by_id[str(tid)] = pair
                traces_by_q[(str(q_text), str(r_type or ""))] = pair
    finally:
        await mgr.dispose()

    corpus_numbers = _extract_decimals("\n".join(c[2] for c in chunks))

    out: dict[str, Any] = {
        "source_report": str(report_path.relative_to(PROJECT_ROOT)).replace("\\", "/"),
        "variants": {},
    }

    for var in ("v3", "v4"):
        vdata = data["variants"][var]
        metrics = vdata["metrics"]
        records = vdata["records"]

        record_counts: Counter[str] = Counter()
        citation_counts: Counter[str] = Counter()
        samples: list[dict[str, Any]] = []

        for rec in records:
            if rec.get("is_refused"):
                continue
            dropped = int(rec.get("dropped_count") or 0)
            uncited = bool(rec.get("uncited_answer"))
            if dropped == 0 and not uncited and not rec.get("error"):
                continue

            tid = str(rec.get("trace_id") or "")
            matched_trace = traces_by_id.get(tid) or traces_by_q.get(
                (str(rec.get("question") or ""), str(rec.get("route_type") or ""))
            )
            cat, detail = _classify_record_offline(
                rec,
                chunks=chunks,
                corpus_numbers=corpus_numbers,
                matched_trace=matched_trace,
            )
            record_counts[cat] += 1
            citation_counts[cat] += dropped if dropped > 0 else 0
            samples.append(
                {
                    "id": rec["id"],
                    "layer": rec["layer"],
                    "route_type": rec["route_type"],
                    "verified_count": rec["verified_count"],
                    "dropped_count": dropped,
                    "uncited_answer": uncited,
                    "category": cat,
                    "detail": detail,
                }
            )

        out["variants"][var] = {
            "label": vdata["label"],
            "citation_verified_rate": metrics["citation_verified_rate"],
            "verified_citations_total": metrics["verified_citations_total"],
            "dropped_citations_total": metrics["dropped_citations_total"],
            "uncited_rate": metrics["uncited_rate"],
            "affected_records": len(samples),
            "record_counts": dict(record_counts),
            "dropped_citation_counts": dict(citation_counts),
            "samples": samples,
        }

    return out


def render_markdown(result: dict[str, Any]) -> str:
    lines = [
        "# v1.1 引用核验根因归因报告（只读离线分析）",
        "",
        f"> **分析对象**：`{result['source_report']}` 中 V3 与 V4 "
        "全部被拦截及无引用非拒答样本  ",
        "> **辅助事实源**：PostgreSQL `document_chunks` 与 `query_traces`（严格只读 SELECT）  ",
        "> **诊断脚本**：`scripts/analyze_citation_failures.py`",
        "",
        "## 1. 四类根因分类标准与处置红线",
        "",
        "| 类别 | 根因定义 | 处置策略（严守反幻觉红线） |",
        "| :-: | :-- | :-- |",
        f"| **A** | {CATEGORY_LABELS['A']} | "
        "仅限真实执行了 SQL/计算器的样本；传入当次真实纯数值 `tool_derived_numbers`，"
        "并由 Prompt 约束统计结论单独成句不与 `[C#]` 混写 |",
        f"| **B** | {CATEGORY_LABELS['B']} | "
        "基于 `Decimal` 实现确定性单位/百分比等价比对与严格容差校验；"
        "改错任意一位或符号反向仍 100% 拦截 |",
        f"| **C** | {CATEGORY_LABELS['C']} | "
        "修复 `chunker.py` 防止长条款首行被误吞入 `section_title`、"
        "修复编码边界与条款号校验；Prompt 禁止导语冒号句挂 `[C#]`；**真错位不放水** |",
        f"| **D** | {CATEGORY_LABELS['D']} | "
        "**绝不放水**：保持 100% 拦截，通过路由回流与 Prompt 强化拒答、禁心算、禁自补日期 |",
        f"| **U** | {CATEGORY_LABELS['U']} | "
        "非核验误杀；通过快慢路由降频减少 429 与 Prompt 约束角标 |",
        "",
        "## 2. V3 / V4 归因汇总统计",
        "",
        "### 2.1 按被拦截引用条数（`dropped_citations_total`）统计",
        "",
        "| 版本 | 基线核验通过率 | 通过/拦截引用数 | A 工具派生 | B 单位等价 "
        "| C 跨块/切分/导语 | D 真编造/心算/超纲 |",
        "| :-: | :-: | :-: | :-: | :-: | :-: | :-: |",
    ]
    for var in ("v3", "v4"):
        v = result["variants"][var]
        dc = v["dropped_citation_counts"]
        rate = f"{v['citation_verified_rate'] * 100:.1f}%"
        ratio = f"{v['verified_citations_total']} / {v['dropped_citations_total']}"
        lines.append(
            f"| **{var.upper()}** | {rate} | {ratio} | {dc.get('A', 0)} | "
            f"{dc.get('B', 0)} | {dc.get('C', 0)} | {dc.get('D', 0)} |"
        )

    lines += [
        "",
        "### 2.2 按受影响问题样本数（含无引用/报错）统计",
        "",
        "| 版本 | 受影响题数 | A 工具派生 | B 单位等价 | C 跨块/切分/导语 "
        "| D 真编造/心算/超纲 | U 报错/无角标 |",
        "| :-: | :-: | :-: | :-: | :-: | :-: | :-: |",
    ]
    for var in ("v3", "v4"):
        v = result["variants"][var]
        rc = v["record_counts"]
        lines.append(
            f"| **{var.upper()}** | {v['affected_records']} | {rc.get('A', 0)} | "
            f"{rc.get('B', 0)} | {rc.get('C', 0)} | {rc.get('D', 0)} | {rc.get('U', 0)} |"
        )

    lines += [
        "",
        "## 3. 逐样本精确归因明细",
        "",
    ]

    for var in ("v3", "v4"):
        v = result["variants"][var]
        lines += [
            f"### {var.upper()}（{v['label']}）",
            "",
            "| 题号 | 分层 | 路由 | 通过/拦截 | 无引用 | 类别 | 根因说明 |",
            "| :-: | :-: | :-: | :-: | :-: | :-: | :-- |",
        ]
        for s in v["samples"]:
            detail = str(s["detail"]).replace("|", "/")
            unc = "是" if s["uncited_answer"] else "否"
            vc, dc_val = s["verified_count"], s["dropped_count"]
            lines.append(
                f"| {s['id']} | {s['layer']} | `{s['route_type']}` | "
                f"{vc} / {dc_val} | {unc} | **{s['category']}** | {detail} |"
            )
        lines.append("")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="离线只读分析 V3/V4 引用核验失败根因")
    parser.add_argument("--report", type=Path, default=ABLATION_REPORT)
    args = parser.parse_args()

    result = asyncio.run(analyze_ablation_report(args.report))
    OUT_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    OUT_MD.parent.mkdir(parents=True, exist_ok=True)
    OUT_MD.write_text(render_markdown(result), encoding="utf-8")
    for var in ("v3", "v4"):
        v = result["variants"][var]
        print(
            f"[{var.upper()}] rate={v['citation_verified_rate']:.4f} "
            f"ver={v['verified_citations_total']} drop={v['dropped_citations_total']} "
            f"by_cite={v['dropped_citation_counts']} by_rec={v['record_counts']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
