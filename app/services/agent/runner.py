from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.db.models import QueryTrace
from app.errors import AppError
from app.schemas.chat import (
    ChatRequest,
    ChatResponse,
    CitationsSummary,
    RefusalLayer,
    RouteType,
    SQLResultSnapshot,
    ToolCallTraceItem,
)
from app.schemas.extraction import TokenUsage
from app.services.agent.calc_tool import SafeASTCalculator, to_tool_payload
from app.services.agent.doc_search_tool import DocSearchTool, SharedEvidencePool
from app.services.agent.llm_tools_client import (
    AgentTurnResponse,
    GeminiToolCallingClient,
    ToolCallingProvider,
    ToolCallRequest,
)
from app.services.agent.sql_tool import SafeSQLTool, SQLAttemptRecord
from app.services.extraction.extractor import load_prompt_template
from app.services.retrieval.citation_verifier import (
    CitationVerifier,
    is_layer2_unanswerable,
    strip_unanswerable_markers,
    strip_unanswerable_prefix,
)
from app.services.retrieval.hybrid_retriever import HybridRetriever
from app.services.retrieval.pii_masker import (
    mask_citations_summary,
    mask_pii,
    mask_sql_results,
)
from app.services.retrieval.rag_service import (
    LAYER1_REFUSAL_MESSAGE,
    _build_citation_debug,
    format_sse_event,
)

logger = logging.getLogger(__name__)

# 严格限定 3 个高价值只读/安全工具（Gemini functionDeclarations 协议格式）
AGENT_TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": "sql_query",
        "description": (
            "对 PostgreSQL 只读业务台账视图与表（优先查 v_approved_contracts、"
            "v_approved_financial_metrics；仅在明确查待复核/全状态核对时查 "
            "contract_ledger、financial_metrics_ledger 及 documents）"
            "执行只读 SELECT 查询，用于金额筛选、统计汇总、排序与复核状态核对。"
            "严禁任何写操作、系统表访问或危险函数，最多返回 50 行。"
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "sql": {
                    "type": "STRING",
                    "description": "合法的 PostgreSQL 单条只读 SELECT 查询语句",
                },
                "intent": {
                    "type": "STRING",
                    "description": "本次查询的简短业务目的说明",
                },
            },
            "required": ["sql", "intent"],
        },
    },
    {
        "name": "doc_search",
        "description": (
            "对已索引的企业文档知识库（合同、审批制度、财务报表原文）执行混合检索与重排，"
            "返回带全局唯一引用编号 [C1]..[CK] 的原文片段，用于核对条款、制度规则与文字细节。"
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {
                    "type": "STRING",
                    "description": "面向文档内容的检索问题或关键词",
                },
                "doc_category": {
                    "type": "STRING",
                    "description": "可选文档类别过滤：contract / policy / financial_report / other",
                },
                "top_k": {
                    "type": "INTEGER",
                    "description": "期望返回的证据片段数（1-10，默认 5）",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "safe_calc",
        "description": (
            "使用精确 Decimal AST 安全计算器执行算术运算，支持 + - * / ** 及白名单函数 "
            "round、abs、min、max、sum、pct_change(current, previous)、ratio(part, total)。"
            "任何数值统计、占比、同比、差额与税额计算必须调用本工具，严禁心算。"
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "expression": {
                    "type": "STRING",
                    "description": (
                        "安全数学表达式，例如 'pct_change(2464511024.69, 2676505918.69)' "
                        "或 'ratio(1793140500.79, 2464511024.69)'"
                    ),
                },
            },
            "required": ["expression"],
        },
    },
]


_PURE_DECIMAL_CELL_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_CODE_CELL_RE = re.compile(
    r"^[A-Za-z]{1,6}[-_/][A-Za-z0-9\-_/]*\d+[A-Za-z0-9\-_/]*$"
)


@dataclass
class _AgentRunState:
    start_ts: float
    evidence_pool: SharedEvidencePool = field(default_factory=SharedEvidencePool)
    token_usage: TokenUsage = field(default_factory=TokenUsage)
    steps_used: int = 0
    fuse_triggered: str | None = None
    tool_calls: list[ToolCallTraceItem] = field(default_factory=list)
    sql_attempts: list[SQLAttemptRecord] = field(default_factory=list)
    sql_results: list[SQLResultSnapshot] = field(default_factory=list)
    semantic_warnings: list[dict[str, Any]] = field(default_factory=list)
    calc_results: list[dict[str, Any]] = field(default_factory=list)
    search_debugs: list[dict[str, Any]] = field(default_factory=list)
    sql_called: bool = False
    doc_search_called: bool = False
    all_doc_searches_refused: bool = True
    consecutive_sql_db_errors: int = 0
    final_answer: str = ""
    router_decision: dict[str, Any] | None = None

    def tool_derived_values(self) -> list[object]:
        """当次 Trace 中 sql_results 纯数值单元格与 safe_calc 的真实返回值。
        - 严禁将携带 semantic_warnings（疑似未复核或跨口径聚合）的 SQL 结果加入引用核验豁免池；
        - 严禁对 UUID / ID 列或普通文本字符串跑正则抽数，防止泄漏碎片数字绕过引用核验。
        """
        values: list[object] = []
        for snap in self.sql_results:
            if snap.semantic_warnings:
                continue
            for row in snap.rows:
                for col, v in row.items():
                    if v is None or isinstance(v, bool):
                        continue
                    col_l = col.strip().lower()
                    if col_l == "id" or col_l.endswith("_id"):
                        continue
                    if isinstance(v, (int, float, Decimal)):
                        values.append(v)
                    elif isinstance(v, str):
                        s = v.strip()
                        if _PURE_DECIMAL_CELL_RE.fullmatch(s):
                            values.append(Decimal(s))
                        elif _CODE_CELL_RE.fullmatch(s):
                            values.append(s)
        for calc in self.calc_results:
            if calc.get("ok"):
                res_val = calc.get("result")
                if isinstance(res_val, str) and _PURE_DECIMAL_CELL_RE.fullmatch(res_val.strip()):
                    values.append(Decimal(res_val.strip()))
                elif isinstance(res_val, (int, float, Decimal)) and not isinstance(res_val, bool):
                    values.append(res_val)
                pct_val = calc.get("formatted_percent")
                if isinstance(pct_val, str) and pct_val.strip().endswith("%"):
                    values.append(pct_val.strip())
        return values

    def add_usage(self, usage: TokenUsage) -> None:
        self.token_usage = TokenUsage(
            prompt_tokens=self.token_usage.prompt_tokens + usage.prompt_tokens,
            completion_tokens=self.token_usage.completion_tokens + usage.completion_tokens,
            total_tokens=self.token_usage.total_tokens + usage.total_tokens,
        )

    def build_sql_debug(
        self, *, sql_results_override: list[SQLResultSnapshot] | None = None
    ) -> dict[str, Any]:
        eff_sql_results = (
            sql_results_override if sql_results_override is not None else self.sql_results
        )
        return {
            "mode": "agent",
            **({"router_decision": self.router_decision} if self.router_decision else {}),
            "steps_used": self.steps_used,
            "fuse_triggered": self.fuse_triggered,
            "tool_calls": [t.model_dump(mode="json") for t in self.tool_calls],
            "sql_attempts": [a.model_dump(mode="json") for a in self.sql_attempts],
            "sql_results": [r.model_dump(mode="json") for r in eff_sql_results],
            "semantic_warnings": list(self.semantic_warnings),
            "calc_results": list(self.calc_results),
        }

    def build_retrieval_debug(self) -> dict[str, Any]:
        top_scores = [
            float(d["top_rerank_score"])
            for d in self.search_debugs
            if d.get("top_rerank_score") is not None
        ]
        return {
            "mode": "agent",
            "doc_search_calls": len(self.search_debugs),
            "total_evidences": len(self.evidence_pool),
            "top_rerank_score": max(top_scores) if top_scores else None,
            "searches": list(self.search_debugs),
        }


def _chunk_text_for_sse(text: str, chunk_size: int = 48) -> list[str]:
    if not text:
        return []
    return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]


class AgentRunner:
    """
    受控单 Agent 跨源编排器（手写透明工具循环，零黑盒编排框架）：
    - 串联只读 Text-to-SQL（sqlglot AST + PG READ ONLY）、混合文档检索与 AST 安全计算器；
    - 三道硬熔断器：max_steps / max_total_tokens / timeout_seconds；
    - 精确落盘 route_type（RAG_ONLY / SQL_ONLY / HYBRID_AGENT / REFUSED）与 sql_debug；
    - 共享文档证据池流尾统一走 CitationVerifier 确定性核验。
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        retriever: HybridRetriever,
        tool_client: ToolCallingProvider | None = None,
        settings: Settings | None = None,
        citation_verifier: CitationVerifier | None = None,
        sql_tool: SafeSQLTool | None = None,
        calc_tool: SafeASTCalculator | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings or get_settings()
        self._tool_client = tool_client or GeminiToolCallingClient.from_settings(self._settings)
        self._sql_tool = sql_tool or SafeSQLTool(
            session_factory=session_factory,
            max_rows=self._settings.sql_guard_max_rows,
            statement_timeout_ms=self._settings.sql_statement_timeout_ms,
            readonly_role=self._settings.sql_readonly_role,
        )
        self._doc_search_tool = DocSearchTool(retriever)
        self._calc_tool = calc_tool or SafeASTCalculator(
            max_expr_length=self._settings.calc_max_expr_length,
            max_ast_depth=self._settings.calc_max_ast_depth,
            max_exponent=self._settings.calc_max_exponent,
        )
        self._verifier = citation_verifier or CitationVerifier(
            min_fuzzy_score=self._settings.rag_min_citation_fuzzy
        )

    def _build_system_instruction(self) -> str:
        schema_ctx = load_prompt_template(
            self._settings.prompts_dir,
            self._settings.sql_schema_context_file,
        )
        system_tpl = load_prompt_template(
            self._settings.prompts_dir,
            self._settings.agent_system_prompt_file,
        )
        return system_tpl.format(sql_schema_context=schema_ctx)

    def _check_pre_turn_fuse(self, state: _AgentRunState) -> str | None:
        elapsed = time.perf_counter() - state.start_ts
        if elapsed >= self._settings.agent_timeout_seconds:
            return "TIMEOUT"
        if state.token_usage.total_tokens >= self._settings.agent_max_total_tokens:
            return "MAX_TOKENS"
        if state.steps_used >= self._settings.agent_max_steps:
            return "MAX_STEPS"
        return None

    async def _execute_single_tool(
        self,
        *,
        call: ToolCallRequest,
        step_num: int,
        request: ChatRequest,
        state: _AgentRunState,
    ) -> tuple[dict[str, Any], ToolCallTraceItem]:
        name = call.name
        args = dict(call.args or {})

        if name == "sql_query":
            state.sql_called = True
            raw_sql = str(args.get("sql") or "").strip()
            intent = str(args.get("intent") or "").strip()

            # 限制连续数据库执行错误自修复重试上限（安全拦截不计入语法自修复配额）
            if state.consecutive_sql_db_errors >= self._settings.sql_max_self_corrections:
                max_retries = self._settings.sql_max_self_corrections
                msg = (
                    f"SQL 报错自修复已达到最大重试次数（{max_retries}），"
                    "请基于已有信息直接作答或说明无法查询。"
                )
                trace_item = ToolCallTraceItem(
                    step=step_num,
                    tool_name="sql_query",
                    arguments={"intent": intent, "sql": raw_sql[:200]},
                    status="ERROR",
                    latency_ms=0,
                    summary=msg,
                    sql_preview=raw_sql[:200],
                    row_count=0,
                    blocked_by_guard=False,
                )
                state.tool_calls.append(trace_item)
                return {"ok": False, "error": msg, "retry_exhausted": True}, trace_item

            sql_res = await self._sql_tool.execute(raw_sql)
            attempt_no = len(state.sql_attempts) + 1
            if sql_res.ok:
                state.consecutive_sql_db_errors = 0
                status_str = "SUCCESS"
                warnings_dicts = [w.model_dump(mode="json") for w in sql_res.semantic_warnings]
                if warnings_dicts:
                    warn_codes = ", ".join(w.code for w in sql_res.semantic_warnings)
                    summary = f"查询成功，返回 {sql_res.row_count} 行（语义告警：{warn_codes}）"
                    for wd in warnings_dicts:
                        state.semantic_warnings.append(
                            {
                                "attempt": attempt_no,
                                "step": step_num,
                                **wd,
                            }
                        )
                else:
                    summary = f"查询成功，返回 {sql_res.row_count} 行"

                snapshot = SQLResultSnapshot(
                    intent=intent,
                    sql=sql_res.rewritten_sql or raw_sql,
                    columns=sql_res.columns,
                    rows=sql_res.rows,
                    row_count=sql_res.row_count,
                    truncated=sql_res.row_count >= self._sql_tool.max_rows,
                    semantic_warnings=warnings_dicts,
                )
                state.sql_results.append(snapshot)
                # 返回给模型的精简紧凑载荷：存在语义告警时置顶注入显式提示，再附列序数组
                resp_payload: dict[str, Any] = {}
                if sql_res.semantic_warning_notice:
                    resp_payload["semantic_warning_notice"] = sql_res.semantic_warning_notice
                    resp_payload["semantic_warnings"] = warnings_dicts
                resp_payload.update(
                    {
                        "ok": True,
                        "columns": snapshot.columns,
                        "rows": [[row.get(c) for c in snapshot.columns] for row in snapshot.rows],
                        "row_count": snapshot.row_count,
                        **({"truncated": True} if snapshot.truncated else {}),
                    }
                )
            elif sql_res.blocked_by_guard:
                status_str = "BLOCKED"
                summary = sql_res.error or "SQL 被 AST 安全护栏拦截"
                resp_payload = {
                    "ok": False,
                    "blocked_by_guard": True,
                    "error_code": sql_res.error_code,
                    "error": summary,
                    "instruction": "该语句被只读安全护栏拦截，严禁执行写操作或访问非白名单表。",
                }
            else:
                state.consecutive_sql_db_errors += 1
                status_str = "ERROR"
                remaining = max(
                    0, self._settings.sql_max_self_corrections - state.consecutive_sql_db_errors
                )
                summary = sql_res.error or "SQL 执行报错"
                resp_payload = {
                    "ok": False,
                    "blocked_by_guard": False,
                    "error_code": sql_res.error_code,
                    "error": summary,
                    "remaining_retries": remaining,
                    "instruction": (
                        "请根据数据库报错修正列名或语法后重试只读 SELECT 查询。"
                        if remaining > 0
                        else "已达自修复上限，请停止重试并总结结果。"
                    ),
                }

            state.sql_attempts.append(
                SQLAttemptRecord(
                    attempt=attempt_no,
                    intent=intent,
                    raw_sql=raw_sql,
                    rewritten_sql=sql_res.rewritten_sql,
                    status=status_str,
                    blocked_by_guard=sql_res.blocked_by_guard,
                    error=sql_res.error,
                    row_count=sql_res.row_count,
                    latency_ms=sql_res.latency_ms,
                    semantic_warnings=list(sql_res.semantic_warnings),
                )
            )
            trace_item = ToolCallTraceItem(
                step=step_num,
                tool_name="sql_query",
                arguments={"intent": intent, "sql": raw_sql[:240]},
                status=status_str,
                latency_ms=sql_res.latency_ms,
                summary=summary,
                sql_preview=(sql_res.rewritten_sql or raw_sql)[:240],
                row_count=sql_res.row_count,
                blocked_by_guard=sql_res.blocked_by_guard,
            )
            state.tool_calls.append(trace_item)
            return resp_payload, trace_item

        if name == "doc_search":
            state.doc_search_called = True
            query_text = str(args.get("query") or "").strip()
            cat = args.get("doc_category")
            eff_cat = str(cat).strip() if isinstance(cat, str) and cat.strip() else None
            if eff_cat is None and request.doc_category is not None:
                eff_cat = request.doc_category
            raw_top_k = args.get("top_k")
            top_k = (
                int(raw_top_k)
                if isinstance(raw_top_k, (int, float))
                else (request.top_k or self._settings.rag_rerank_top_k)
            )

            search_res = await self._doc_search_tool.search(
                query=query_text,
                evidence_pool=state.evidence_pool,
                doc_ids=request.doc_ids,
                doc_category=eff_cat,
                top_k=top_k,
            )
            state.search_debugs.append(
                {
                    "query": query_text,
                    "doc_category": eff_cat,
                    "layer1_refused": search_res.layer1_refused,
                    "top_rerank_score": search_res.top_rerank_score,
                    "hit_count": len(search_res.evidences),
                    **search_res.retrieval_debug,
                }
            )
            if not search_res.layer1_refused and search_res.evidences:
                state.all_doc_searches_refused = False

            status_str = "SUCCESS" if search_res.ok else "ERROR"
            summary = (
                f"命中 {len(search_res.evidences)} 条高相关证据"
                if not search_res.layer1_refused
                else "未命中高相关文档片段（Layer 1 阈值过滤）"
            )
            trace_item = ToolCallTraceItem(
                step=step_num,
                tool_name="doc_search",
                arguments={"query": query_text[:200], "doc_category": eff_cat, "top_k": top_k},
                status=status_str,
                latency_ms=search_res.latency_ms,
                summary=summary,
                row_count=len(search_res.evidences),
                blocked_by_guard=False,
            )
            state.tool_calls.append(trace_item)
            return (
                (
                    {
                        "ok": search_res.ok,
                        "layer1_refused": True,
                        "message": search_res.formatted_context,
                    }
                    if search_res.layer1_refused
                    else {"ok": search_res.ok, "evidences_text": search_res.formatted_context}
                ),
                trace_item,
            )

        if name == "safe_calc":
            expr_str = str(args.get("expression") or "").strip()
            t0 = time.perf_counter()
            calc_res = self._calc_tool.evaluate(expr_str)
            elapsed = max(0, int((time.perf_counter() - t0) * 1000))
            payload = to_tool_payload(calc_res)
            state.calc_results.append(payload)
            model_payload = {k: v for k, v in payload.items() if k != "expression"}

            status_str = "SUCCESS" if calc_res.ok else "BLOCKED"
            summary = (
                f"计算结果：{calc_res.result}"
                + (f"（{calc_res.formatted_percent}）" if calc_res.formatted_percent else "")
                if calc_res.ok
                else (calc_res.error or "计算表达式被拦截")
            )
            trace_item = ToolCallTraceItem(
                step=step_num,
                tool_name="safe_calc",
                arguments={"expression": expr_str[:200]},
                status=status_str,
                latency_ms=elapsed,
                summary=summary,
                blocked_by_guard=not calc_res.ok,
            )
            state.tool_calls.append(trace_item)
            return model_payload, trace_item

        # 未知工具名安全拒执行
        err_msg = f"安全拦截：不允许调用未注册工具 {name}"
        trace_item = ToolCallTraceItem(
            step=step_num,
            tool_name=name,
            arguments=args,
            status="BLOCKED",
            latency_ms=0,
            summary=err_msg,
            blocked_by_guard=True,
        )
        state.tool_calls.append(trace_item)
        return {"ok": False, "error": err_msg}, trace_item

    async def _execute_tool_batch(
        self,
        *,
        calls: list[ToolCallRequest],
        step_num: int,
        request: ChatRequest,
        state: _AgentRunState,
    ) -> list[tuple[dict[str, Any], ToolCallTraceItem]]:
        """同一轮多个工具调用并行执行（如 sql_query + doc_search），保持结果与调用顺序一致。"""
        if len(calls) == 1:
            return [
                await self._execute_single_tool(
                    call=calls[0], step_num=step_num, request=request, state=state
                )
            ]
        return list(
            await asyncio.gather(
                *(
                    self._execute_single_tool(
                        call=c, step_num=step_num, request=request, state=state
                    )
                    for c in calls
                )
            )
        )

    async def _finalize_on_fuse(
        self,
        *,
        contents: list[dict[str, Any]],
        system_instruction: str,
        state: _AgentRunState,
    ) -> str:
        """
        熔断触发后的受控收敛：
        - 若为 MAX_STEPS 且仍有剩余耗时与 Token 预算，尝试一次无工具收敛总结；
        - 若为 MAX_TOKENS / TIMEOUT 或收敛调用失败，直接基于已收集工具结果输出降级摘要，绝不抛 500。
        """
        if (
            state.fuse_triggered == "MAX_STEPS"
            and (time.perf_counter() - state.start_ts) < self._settings.agent_timeout_seconds
            and state.token_usage.total_tokens < self._settings.agent_max_total_tokens
        ):
            try:
                synthesis_contents = [
                    *contents,
                    {
                        "role": "user",
                        "parts": [
                            {
                                "text": (
                                    "已达到最大工具调用步数上限，请立即停止调用工具，"
                                    "仅基于以上已获取的查询结果和证据片段给出最终简洁答复。"
                                )
                            }
                        ],
                    },
                ]
                turn: AgentTurnResponse = await self._tool_client.generate_turn(
                    contents=synthesis_contents,
                    tools=None,
                    system_instruction=system_instruction,
                    temperature=0.0,
                )
                state.add_usage(turn.token_usage)
                if turn.text.strip():
                    return turn.text.strip()
            except Exception as exc:
                logger.warning("Agent fuse synthesis fallback triggered: %s", exc)

        parts: list[str] = [f"已触发受控熔断（{state.fuse_triggered}），基于已收集结果收敛如下："]
        if state.sql_results:
            last_sql = state.sql_results[-1]
            parts.append(f"- 已完成只读 SQL 查询（返回 {last_sql.row_count} 行记录）。")
        if state.calc_results:
            ok_calcs = [c for c in state.calc_results if c.get("ok")]
            if ok_calcs:
                parts.append(f"- 安全计算器最新结果：{ok_calcs[-1].get('result')}。")
        if len(state.evidence_pool) > 0:
            parts.append(f"- 已检索到 {len(state.evidence_pool)} 条相关文档证据片段。")
        if not state.sql_results and not state.calc_results and len(state.evidence_pool) == 0:
            parts.append("- 尚未获取足够的有效工具结果，请缩小问题范围后重试。")
        return "\n".join(parts)

    def _determine_route_and_verify(
        self,
        *,
        state: _AgentRunState,
    ) -> tuple[str, RouteType, CitationsSummary]:
        answer_text = state.final_answer.strip()

        # 1. 判断是否拒答
        if is_layer2_unanswerable(answer_text):
            refusal_layer: RefusalLayer | None = "LAYER2_LLM_ABSTAIN"
            clean_answer = strip_unanswerable_prefix(answer_text)
            summary = self._verifier.verify(
                answer_text=clean_answer,
                evidences=[],
                is_refused=True,
                refusal_layer=refusal_layer,
            )
            return clean_answer, "REFUSED", summary

        if (
            state.doc_search_called
            and not state.sql_called
            and state.all_doc_searches_refused
            and len(state.evidence_pool) == 0
        ):
            answer_text = LAYER1_REFUSAL_MESSAGE
            summary = self._verifier.verify(
                answer_text=answer_text,
                evidences=[],
                is_refused=True,
                refusal_layer="LAYER1_RERANK_GATE",
            )
            return answer_text, "REFUSED", summary

        # 2. 精确路由分类：HYBRID_AGENT / SQL_ONLY / RAG_ONLY
        # 调用了跨源 SQL+检索，或检索+安全计算器均记为 HYBRID_AGENT，避免计算轨迹被误标为纯 RAG_ONLY
        has_successful_calc = any(
            bool(item.get("ok")) for item in state.calc_results if isinstance(item, dict)
        )
        if (state.sql_called and state.doc_search_called) or (
            state.doc_search_called and has_successful_calc
        ):
            route_type: RouteType = "HYBRID_AGENT"
        elif state.sql_called:
            route_type = "SQL_ONLY"
        else:
            route_type = "RAG_ONLY"

        # 3. 共享文档证据池确定性引用核验；纯 SQL_ONLY 无文档块时不误报 uncited_answer
        answer_text = strip_unanswerable_markers(answer_text)
        if len(state.evidence_pool) > 0:
            summary = self._verifier.verify(
                answer_text=answer_text,
                evidences=state.evidence_pool.all_evidences(),
                is_refused=False,
                refusal_layer=None,
                tool_derived_numbers=state.tool_derived_values(),
            )
        else:
            summary = CitationsSummary(
                citations=[],
                is_refused=False,
                refusal_layer=None,
                verified_count=0,
                dropped_count=0,
                uncited_answer=False,
                sentence_verified_count=0,
                sentence_dropped_count=0,
            )

        return answer_text, route_type, summary

    async def answer(
        self,
        request: ChatRequest,
        *,
        router_decision: dict[str, Any] | None = None,
    ) -> ChatResponse:
        trace_id = uuid.uuid4()
        state = _AgentRunState(start_ts=time.perf_counter(), router_decision=router_decision)

        try:
            system_instruction = self._build_system_instruction()
            contents: list[dict[str, Any]] = [
                {"role": "user", "parts": [{"text": request.question}]}
            ]

            while True:
                fuse = self._check_pre_turn_fuse(state)
                if fuse is not None:
                    state.fuse_triggered = fuse
                    break

                turn = await self._tool_client.generate_turn(
                    contents=contents,
                    tools=AGENT_TOOL_DECLARATIONS,
                    system_instruction=system_instruction,
                    temperature=0.0,
                )
                state.add_usage(turn.token_usage)
                contents.append(turn.raw_model_content)

                if not turn.function_calls:
                    state.final_answer = turn.text.strip()
                    break

                state.steps_used += 1
                response_parts: list[dict[str, Any]] = []
                batch = await self._execute_tool_batch(
                    calls=list(turn.function_calls),
                    step_num=state.steps_used,
                    request=request,
                    state=state,
                )
                for call, (resp_payload, _trace_item) in zip(
                    turn.function_calls, batch, strict=True
                ):
                    response_parts.append(
                        {
                            "functionResponse": {
                                "name": call.name,
                                "response": resp_payload,
                            }
                        }
                    )
                contents.append({"role": "user", "parts": response_parts})

                # 工具执行后立即检查 Token 与耗时熔断
                if state.token_usage.total_tokens >= self._settings.agent_max_total_tokens:
                    state.fuse_triggered = "MAX_TOKENS"
                    break
                if (time.perf_counter() - state.start_ts) >= self._settings.agent_timeout_seconds:
                    state.fuse_triggered = "TIMEOUT"
                    break

            if not state.final_answer:
                if state.fuse_triggered is None:
                    state.fuse_triggered = "EMPTY_RESPONSE"
                state.final_answer = await self._finalize_on_fuse(
                    contents=contents,
                    system_instruction=system_instruction,
                    state=state,
                )

            answer_text, route_type, summary = self._determine_route_and_verify(state=state)
            pii_res = mask_pii(answer_text, enabled=self._settings.pii_masking_enabled)
            answer_text = pii_res.text
            summary = mask_citations_summary(
                summary, enabled=self._settings.pii_masking_enabled
            )
            masked_sql_results = mask_sql_results(
                state.sql_results, enabled=self._settings.pii_masking_enabled
            )
            latency_ms = max(0, int((time.perf_counter() - state.start_ts) * 1000))

            await self._persist_trace(
                trace_id=trace_id,
                question=request.question,
                route_type=route_type,
                retrieval_debug=state.build_retrieval_debug(),
                sql_debug=state.build_sql_debug(sql_results_override=masked_sql_results),
                citation_debug=_build_citation_debug(
                    summary,
                    pii_redacted_count=pii_res.redacted_count,
                    pii_redacted_by_type=pii_res.counts_by_type,
                ),
                latency_ms=latency_ms,
                token_usage=state.token_usage,
            )

            return ChatResponse(
                trace_id=trace_id,
                answer=answer_text,
                mode="agent",
                route_type=route_type,
                is_refused=summary.is_refused,
                refusal_layer=summary.refusal_layer,
                citations=summary.citations,
                verified_count=summary.verified_count,
                dropped_count=summary.dropped_count,
                uncited_answer=summary.uncited_answer,
                tool_calls=state.tool_calls,
                sql_results=masked_sql_results,
                steps_used=state.steps_used,
                fuse_triggered=state.fuse_triggered,
                latency_ms=latency_ms,
                ttft_ms=latency_ms,
                token_usage=state.token_usage,
                router_decision=router_decision,
            )
        except Exception as exc:
            latency_ms = max(0, int((time.perf_counter() - state.start_ts) * 1000))
            safe_err = self._sanitize_error(exc)
            await self._persist_trace_safe(
                trace_id=trace_id,
                question=request.question,
                route_type="REFUSED",
                retrieval_debug={**state.build_retrieval_debug(), "error": safe_err},
                sql_debug={**state.build_sql_debug(), "error": safe_err},
                citation_debug={"error": safe_err},
                latency_ms=latency_ms,
                token_usage=state.token_usage,
            )
            raise

    async def stream_answer(
        self,
        request: ChatRequest,
        *,
        router_decision: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        """
        Agent 模式分阶段 SSE 协议：
        stage(planning) -> [stage(tool_calling) -> tool_call*]* -> stage(generating) ->
        delta* -> stage(verifying) -> citations -> trace -> done
        """
        trace_id = uuid.uuid4()
        state = _AgentRunState(start_ts=time.perf_counter(), router_decision=router_decision)

        try:
            yield format_sse_event("stage", {"stage": "planning"})
            system_instruction = self._build_system_instruction()
            contents: list[dict[str, Any]] = [
                {"role": "user", "parts": [{"text": request.question}]}
            ]

            while True:
                fuse = self._check_pre_turn_fuse(state)
                if fuse is not None:
                    state.fuse_triggered = fuse
                    break

                turn = await self._tool_client.generate_turn(
                    contents=contents,
                    tools=AGENT_TOOL_DECLARATIONS,
                    system_instruction=system_instruction,
                    temperature=0.0,
                )
                state.add_usage(turn.token_usage)
                contents.append(turn.raw_model_content)

                if not turn.function_calls:
                    state.final_answer = turn.text.strip()
                    break

                state.steps_used += 1
                yield format_sse_event("stage", {"stage": "tool_calling"})
                response_parts: list[dict[str, Any]] = []
                batch = await self._execute_tool_batch(
                    calls=list(turn.function_calls),
                    step_num=state.steps_used,
                    request=request,
                    state=state,
                )
                for call, (resp_payload, trace_item) in zip(
                    turn.function_calls, batch, strict=True
                ):
                    yield format_sse_event(
                        "tool_call",
                        {
                            "step": trace_item.step,
                            "tool_name": trace_item.tool_name,
                            "status": trace_item.status,
                            "latency_ms": trace_item.latency_ms,
                            "summary": trace_item.summary,
                            "sql_preview": trace_item.sql_preview,
                            "row_count": trace_item.row_count,
                            "blocked_by_guard": trace_item.blocked_by_guard,
                        },
                    )
                    response_parts.append(
                        {
                            "functionResponse": {
                                "name": call.name,
                                "response": resp_payload,
                            }
                        }
                    )
                contents.append({"role": "user", "parts": response_parts})

                if state.token_usage.total_tokens >= self._settings.agent_max_total_tokens:
                    state.fuse_triggered = "MAX_TOKENS"
                    break
                if (time.perf_counter() - state.start_ts) >= self._settings.agent_timeout_seconds:
                    state.fuse_triggered = "TIMEOUT"
                    break

            if not state.final_answer:
                if state.fuse_triggered is None:
                    state.fuse_triggered = "EMPTY_RESPONSE"
                state.final_answer = await self._finalize_on_fuse(
                    contents=contents,
                    system_instruction=system_instruction,
                    state=state,
                )

            answer_text, route_type, summary = self._determine_route_and_verify(state=state)
            pii_res = mask_pii(answer_text, enabled=self._settings.pii_masking_enabled)
            answer_text = pii_res.text
            summary = mask_citations_summary(
                summary, enabled=self._settings.pii_masking_enabled
            )
            masked_sql_results = mask_sql_results(
                state.sql_results, enabled=self._settings.pii_masking_enabled
            )

            yield format_sse_event("stage", {"stage": "generating"})
            ttft_ms: int | None = None
            for piece in _chunk_text_for_sse(answer_text):
                if ttft_ms is None:
                    ttft_ms = max(0, int((time.perf_counter() - state.start_ts) * 1000))
                yield format_sse_event("delta", {"content": piece})
            if ttft_ms is None:
                ttft_ms = max(0, int((time.perf_counter() - state.start_ts) * 1000))

            yield format_sse_event("stage", {"stage": "verifying"})
            latency_ms = max(0, int((time.perf_counter() - state.start_ts) * 1000))

            await self._persist_trace(
                trace_id=trace_id,
                question=request.question,
                route_type=route_type,
                retrieval_debug=state.build_retrieval_debug(),
                sql_debug=state.build_sql_debug(sql_results_override=masked_sql_results),
                citation_debug=_build_citation_debug(
                    summary,
                    pii_redacted_count=pii_res.redacted_count,
                    pii_redacted_by_type=pii_res.counts_by_type,
                ),
                latency_ms=latency_ms,
                token_usage=state.token_usage,
            )

            citations_payload = summary.model_dump(mode="json")
            citations_payload["sql_results"] = [
                r.model_dump(mode="json") for r in masked_sql_results
            ]
            yield format_sse_event("citations", citations_payload)
            yield format_sse_event(
                "trace",
                {
                    "trace_id": str(trace_id),
                    "mode": "agent",
                    "router_decision": router_decision,
                    "route_type": route_type,
                    "steps_used": state.steps_used,
                    "fuse_triggered": state.fuse_triggered,
                    "sql_results": [r.model_dump(mode="json") for r in masked_sql_results],
                    "latency_ms": latency_ms,
                    "ttft_ms": ttft_ms,
                    "token_usage": state.token_usage.model_dump(),
                },
            )
            yield format_sse_event("done", {"trace_id": str(trace_id)})
        except Exception as exc:
            safe_msg = self._sanitize_error(exc)
            err_code = exc.code if isinstance(exc, AppError) else "AGENT_STREAM_ERROR"
            latency_ms = max(0, int((time.perf_counter() - state.start_ts) * 1000))
            await self._persist_trace_safe(
                trace_id=trace_id,
                question=request.question,
                route_type="REFUSED",
                retrieval_debug={**state.build_retrieval_debug(), "error": safe_msg},
                sql_debug={**state.build_sql_debug(), "error": safe_msg},
                citation_debug={"error": safe_msg},
                latency_ms=latency_ms,
                token_usage=state.token_usage,
            )
            yield format_sse_event(
                "error",
                {
                    "trace_id": str(trace_id),
                    "code": err_code,
                    "message": safe_msg,
                },
            )

    async def _persist_trace(
        self,
        *,
        trace_id: uuid.UUID,
        question: str,
        route_type: str,
        retrieval_debug: dict[str, Any],
        sql_debug: dict[str, Any],
        citation_debug: dict[str, Any],
        latency_ms: int,
        token_usage: TokenUsage,
    ) -> None:
        async with self._session_factory() as session, session.begin():
            session.add(
                QueryTrace(
                    trace_id=trace_id,
                    question=question,
                    route_type=route_type,
                    retrieval_debug=retrieval_debug,
                    sql_debug=sql_debug,
                    citation_debug=citation_debug,
                    latency_ms=latency_ms,
                    token_usage=token_usage.model_dump(),
                )
            )

    async def _persist_trace_safe(
        self,
        *,
        trace_id: uuid.UUID,
        question: str,
        route_type: str,
        retrieval_debug: dict[str, Any],
        sql_debug: dict[str, Any],
        citation_debug: dict[str, Any],
        latency_ms: int,
        token_usage: TokenUsage,
    ) -> None:
        try:
            await self._persist_trace(
                trace_id=trace_id,
                question=question,
                route_type=route_type,
                retrieval_debug=retrieval_debug,
                sql_debug=sql_debug,
                citation_debug=citation_debug,
                latency_ms=latency_ms,
                token_usage=token_usage,
            )
        except Exception:
            logger.exception("Failed to persist agent error trace %s", trace_id)

    @staticmethod
    def _sanitize_error(exc: Exception) -> str:
        if isinstance(exc, AppError):
            return exc.message
        return "Agent 问答服务处理失败，请稍后重试"
