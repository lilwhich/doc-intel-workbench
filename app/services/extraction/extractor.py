from __future__ import annotations

import re
from pathlib import Path

from app.config import Settings, get_settings
from app.errors import ExtractionError
from app.schemas.extraction import (
    AnchoredFieldExtraction,
    ChunkSourceRef,
    DocumentExtractionResult,
    ExtractedRecordBundle,
    LLMContractExtractionOutput,
    LLMExtractedField,
    LLMReportExtractionOutput,
    TokenUsage,
)
from app.services.cleaning.registry import normalize_fiscal_period
from app.services.extraction.llm_client import StructuredLLMClient

_METRIC_UNIT_PAREN_RE = re.compile(
    r"[（(]\s*(?:人民币|港元|美元|CNY|RMB|USD)?\s*(?:亿元|万元|千元|元/股|元|%)\s*[）)]$"
)


def _normalize_match_text(value: str | None) -> str:
    return re.sub(r"\s+", "", (value or "").strip()).lower()


def _normalize_metric_name_key(value: str | None) -> str:
    cleaned = _normalize_match_text(value)
    return _METRIC_UNIT_PAREN_RE.sub("", cleaned).strip()


def _normalize_period_key(value: str | None) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    try:
        normalized = normalize_fiscal_period(raw)
        if normalized:
            return normalized.strip().lower()
    except ValueError:
        pass
    return _normalize_match_text(raw)

_CONTRACT_PRIORITY_KEYWORDS: tuple[str, ...] = (
    "合同编号",
    "合同名称",
    "甲方",
    "乙方",
    "采购方",
    "供应方",
    "金额",
    "价款",
    "费用",
    "人民币",
    "万元",
    "亿元",
    "大写",
    "税率",
    "增值税",
    "生效",
    "有效期",
    "起始",
    "终止",
    "到期",
    "付款",
    "结算",
    "签字",
    "盖章",
    "签章",
)

_REPORT_CORE_CONSOLIDATED_KEYWORDS: tuple[str, ...] = (
    "合并资产负债表",
    "合并利润表",
    "分部信息",
    "报告分部",
    "分部财务信息",
)

_REPORT_SECONDARY_STATEMENT_KEYWORDS: tuple[str, ...] = (
    "合并现金流量表",
    "母公司资产负债表",
    "母公司利润表",
    "主要会计数据",
    "主要财务指标",
)

_REPORT_PRIORITY_KEYWORDS: tuple[str, ...] = (
    "营业收入",
    "营业总收入",
    "净利润",
    "资产总计",
    "负债合计",
    "所有者权益",
    "合并",
    "主要会计数据",
    "主要财务指标",
    "分部",
    "合计",
    "总计",
    "单位：",
    "单位:",
)


def load_prompt_template(prompts_dir: Path, filename: str) -> str:
    prompt_path = prompts_dir / filename
    if not prompt_path.exists():
        raise ExtractionError(f"Prompt 模板文件不存在：{filename}")
    return prompt_path.read_text(encoding="utf-8")


def _format_chunk(chunk: ChunkSourceRef) -> str:
    # 严禁混入 context_prefix，仅保留显式编号与原始正文 content
    return f"[CHUNK_{chunk.chunk_index}]\n{chunk.content}"


def select_chunks_for_extraction(
    chunks: list[ChunkSourceRef],
    *,
    doc_category: str,
    max_input_chars: int,
) -> list[ChunkSourceRef]:
    """
    长文档输入裁剪保护：
    - 未超预算时保持全部 chunk 按 chunk_index 顺序喂入；
    - 超预算时，合同类优先保留首部签约块 + 尾部签章块 + 命中金额/日期/税率关键词的块，
      报表类优先保留 table 类型块与关键财务摘要块。
    """
    ordered = sorted(chunks, key=lambda c: c.chunk_index)
    if not ordered:
        return []

    formatted = {c.chunk_index: _format_chunk(c) for c in ordered}
    total_chars = sum(len(text) + 2 for text in formatted.values())
    if total_chars <= max_input_chars:
        return ordered

    prioritized_indices: list[int] = []
    seen: set[int] = set()

    def _add(chunk: ChunkSourceRef) -> None:
        if chunk.chunk_index not in seen:
            seen.add(chunk.chunk_index)
            prioritized_indices.append(chunk.chunk_index)

    if doc_category == "contract":
        # 首部签约页（前 3 块）与尾部签章页（后 2 块）优先
        for c in ordered[:3]:
            _add(c)
        for c in ordered[-2:]:
            _add(c)
        # 命中金额/日期/税率/付款关键词的块
        for c in ordered:
            if any(kw in c.content for kw in _CONTRACT_PRIORITY_KEYWORDS):
                _add(c)
        # 剩余按顺序兜底填充
        for c in ordered:
            _add(c)
    else:
        # 报表类分层优先：优先核心财务主表/分部表及其紧邻短表头单位块（编制单位/单位：元）
        by_idx = {c.chunk_index: c for c in ordered}

        def _add_with_adjacent_unit_header(c: ChunkSourceRef) -> None:
            prev = by_idx.get(c.chunk_index - 1)
            if (
                prev is not None
                and prev.chunk_type != "table"
                and prev.section_title == c.section_title
                and len(prev.content) <= 450
            ):
                _add(prev)
            _add(c)

        def _matches_table_keywords(c: ChunkSourceRef, keywords: tuple[str, ...]) -> bool:
            if c.chunk_type != "table":
                return False
            haystack = f"{c.section_title}\n{c.content[:300]}"
            return any(kw in haystack for kw in keywords)

        # Tier 1A: 合并资产负债表 / 合并利润表 / 报告分部表（最高优先级，防止被杂项附注挤出预算）
        for c in ordered:
            if _matches_table_keywords(c, _REPORT_CORE_CONSOLIDATED_KEYWORDS):
                _add_with_adjacent_unit_header(c)
        # Tier 1B: 合并现金流量表 / 母公司主表 / 主要会计数据表
        for c in ordered:
            if _matches_table_keywords(c, _REPORT_SECONDARY_STATEMENT_KEYWORDS):
                _add_with_adjacent_unit_header(c)
        # Tier 2: 其余含核心财务关键词的 table 块
        for c in ordered:
            if c.chunk_type == "table" and any(kw in c.content for kw in _REPORT_PRIORITY_KEYWORDS):
                _add(c)
        # Tier 3: 其余 table 块
        for c in ordered:
            if c.chunk_type == "table":
                _add(c)
        # Tier 4: 含财务关键词的正文块
        for c in ordered:
            if any(kw in c.content for kw in _REPORT_PRIORITY_KEYWORDS):
                _add(c)
        # Tier 5: 剩余块兜底
        for c in ordered:
            _add(c)

    by_index = {c.chunk_index: c for c in ordered}
    selected: list[ChunkSourceRef] = []
    used_chars = 0
    for idx in prioritized_indices:
        chunk_text_len = len(formatted[idx]) + 2
        if selected and used_chars + chunk_text_len > max_input_chars:
            continue
        selected.append(by_index[idx])
        used_chars += chunk_text_len
        if used_chars >= max_input_chars:
            break

    return sorted(selected, key=lambda c: c.chunk_index)


def format_chunks_for_prompt(chunks: list[ChunkSourceRef]) -> str:
    return "\n\n".join(_format_chunk(c) for c in chunks)


def _anchor_fields(
    raw_fields: list[LLMExtractedField],
    chunk_map: dict[int, ChunkSourceRef],
) -> list[AnchoredFieldExtraction]:
    """确定性地根据 source_chunk_index 反查 document_chunks 中的 bbox 与 ocr_confidence。"""
    anchored: list[AnchoredFieldExtraction] = []
    for item in raw_fields:
        chunk = chunk_map.get(item.source_chunk_index)
        if chunk is not None:
            anchored.append(
                AnchoredFieldExtraction(
                    raw_key=item.raw_key,
                    raw_value=item.raw_value,
                    evidence_quote=item.evidence_quote,
                    source_chunk_index=item.source_chunk_index,
                    source_chunk_valid=True,
                    source_chunk_type=chunk.chunk_type,
                    source_section_title=chunk.section_title,
                    source_chunk_content=chunk.content,
                    evidence_bbox=list(chunk.bbox),
                    ocr_confidence=chunk.ocr_confidence,
                )
            )
        else:
            # 越界索引：显式标记定位缺失，不伪造坐标，交由门控降级全文档查找并触发告警
            anchored.append(
                AnchoredFieldExtraction(
                    raw_key=item.raw_key,
                    raw_value=item.raw_value,
                    evidence_quote=item.evidence_quote,
                    source_chunk_index=item.source_chunk_index,
                    source_chunk_valid=False,
                    source_chunk_content=None,
                    evidence_bbox=[],
                    ocr_confidence=None,
                )
            )
    return anchored


def _build_alias_lookup(field_aliases: dict[str, list[str]]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for canonical, aliases in field_aliases.items():
        lookup[canonical.strip().lower()] = canonical
        for alias in aliases:
            normalized = alias.strip().lower()
            if normalized:
                lookup[normalized] = canonical
    return lookup


def _canonicalize_key(raw_key: str, alias_lookup: dict[str, str]) -> str:
    key = raw_key.strip().lower()
    return alias_lookup.get(key, raw_key.strip())


class StructuredExtractor:
    """
    结构化字段抽取服务：
    - 按文档类型从 configs/prompts/ 加载版本化 Prompt；
    - 严禁 LLM 输出 bbox 或 confidence，全部由后端按 source_chunk_index 确定性反查；
    - 针对扫描件或开启开关时，对 dual_sample_fields 使用换词 Prompt 在 temperature=0 下二次抽取。
    """

    def __init__(
        self,
        llm_client: StructuredLLMClient,
        *,
        settings: Settings | None = None,
    ) -> None:
        self._llm_client = llm_client
        self._settings = settings or get_settings()

    async def extract_document(
        self,
        *,
        doc_category: str,
        chunks: list[ChunkSourceRef],
        is_scanned: bool = False,
        dual_sample_fields: list[str] | None = None,
        field_aliases: dict[str, list[str]] | None = None,
        doc_fiscal_period: str | None = None,
        file_name: str | None = None,
    ) -> DocumentExtractionResult:
        if doc_category not in {"contract", "financial_report"}:
            raise ExtractionError(f"文档类别 {doc_category} 不支持结构化台账抽取")

        if not chunks:
            return DocumentExtractionResult(doc_category=doc_category, records=[])

        selected_chunks = select_chunks_for_extraction(
            chunks,
            doc_category=doc_category,
            max_input_chars=self._settings.extraction_max_input_chars,
        )
        chunks_text = format_chunks_for_prompt(selected_chunks)
        chunk_map = {c.chunk_index: c for c in chunks}
        alias_lookup = _build_alias_lookup(field_aliases or {})
        dual_targets = set(dual_sample_fields or [])
        force_dual_sample = bool(dual_targets) and self._settings.extraction_force_dual_sample
        doc_has_ocr_chunks = any(c.chunk_type == "ocr_block" for c in chunks)

        total_usage = TokenUsage()
        total_latency_ms = 0

        if doc_category == "contract":
            primary_template = load_prompt_template(
                self._settings.prompts_dir, self._settings.contract_prompt_file
            )
            primary_prompt = primary_template.format(chunks_text=chunks_text)
            first_call = await self._llm_client.generate_structured(
                prompt=primary_prompt,
                response_model=LLMContractExtractionOutput,
                temperature=0.0,
            )
            total_usage = total_usage.add(first_call.token_usage)
            total_latency_ms += first_call.latency_ms

            anchored_fields = _anchor_fields(first_call.data.fields, chunk_map)
            # 仅当强制开启双采样，或抽取来源块实际包含 OCR 切片（纯电子页不因封面/插图页被误触发）
            contract_uses_ocr = (
                any(f.source_chunk_type == "ocr_block" for f in anchored_fields)
                if doc_has_ocr_chunks
                else is_scanned
            )
            should_dual_sample = bool(dual_targets) and (force_dual_sample or contract_uses_ocr)

            if should_dual_sample:
                dual_template = load_prompt_template(
                    self._settings.prompts_dir, self._settings.contract_dual_sample_prompt_file
                )
                dual_prompt = dual_template.format(
                    target_fields=", ".join(sorted(dual_targets)),
                    chunks_text=chunks_text,
                )
                second_call = await self._llm_client.generate_structured(
                    prompt=dual_prompt,
                    response_model=LLMContractExtractionOutput,
                    temperature=0.0,
                )
                total_usage = total_usage.add(second_call.token_usage)
                total_latency_ms += second_call.latency_ms

                second_map: dict[str, str] = {}
                for item in second_call.data.fields:
                    canonical = _canonicalize_key(item.raw_key, alias_lookup)
                    if canonical in dual_targets and canonical not in second_map:
                        second_map[canonical] = item.raw_value

                for field in anchored_fields:
                    canonical = _canonicalize_key(field.raw_key, alias_lookup)
                    if canonical in dual_targets:
                        field.dual_sampled = True
                        field.second_sample_value = second_map.get(canonical)

            return DocumentExtractionResult(
                doc_category=doc_category,
                records=[ExtractedRecordBundle(fields=anchored_fields)],
                token_usage=total_usage,
                latency_ms=total_latency_ms,
                dual_sample_triggered=should_dual_sample,
            )

        # financial_report
        primary_template = load_prompt_template(
            self._settings.prompts_dir, self._settings.report_prompt_file
        )
        prompt_chunks_text = chunks_text
        if doc_fiscal_period:
            anchor_note = (
                f"【文档基准报告期锚点】基准报告期：{doc_fiscal_period}"
                + (f"（文件名：{file_name}）" if file_name else "")
                + "。若表格列头仅写“本报告期 / 本报告期末 / 上年同期 / 上年度末”且未显式标注年份，"
                "请优先原样照录表头相对期间词面（严禁凭记忆猜错年份）。\n\n"
            )
            prompt_chunks_text = anchor_note + chunks_text
        primary_prompt = primary_template.format(chunks_text=prompt_chunks_text)
        first_call = await self._llm_client.generate_structured(
            prompt=primary_prompt,
            response_model=LLMReportExtractionOutput,
            temperature=0.0,
        )
        total_usage = total_usage.add(first_call.token_usage)
        total_latency_ms += first_call.latency_ms

        record_bundles = [
            ExtractedRecordBundle(fields=_anchor_fields(rec.fields, chunk_map))
            for rec in first_call.data.metrics
        ]

        # 按记录判定哪些指标实际来源于 OCR 切片；电子年报若仅封面/插图触发 OCR，
        # 电子财务主表记录不触发无意义双采样，彻底消除全篇误报风暴。
        bundle_needs_dual: list[bool] = []
        for bundle in record_bundles:
            if force_dual_sample:
                bundle_needs_dual.append(True)
            elif not dual_targets or not is_scanned:
                bundle_needs_dual.append(False)
            elif doc_has_ocr_chunks:
                bundle_needs_dual.append(
                    any(f.source_chunk_type == "ocr_block" for f in bundle.fields)
                )
            else:
                bundle_needs_dual.append(True)

        should_dual_sample = any(bundle_needs_dual)

        if should_dual_sample and record_bundles:
            dual_template = load_prompt_template(
                self._settings.prompts_dir, self._settings.report_dual_sample_prompt_file
            )
            dual_prompt = dual_template.format(
                target_fields=", ".join(sorted(dual_targets)),
                chunks_text=chunks_text,
            )
            second_call = await self._llm_client.generate_structured(
                prompt=dual_prompt,
                response_model=LLMReportExtractionOutput,
                temperature=0.0,
            )
            total_usage = total_usage.add(second_call.token_usage)
            total_latency_ms += second_call.latency_ms

            # 多级确定性对齐索引：
            # 1) (norm_entity, norm_period, norm_metric)
            # 2) (norm_metric, norm_period)
            # 3) 唯一 norm_metric（避免跨会计期间错配）
            second_by_full: dict[tuple[str, str, str], dict[str, str]] = {}
            second_by_metric_period: dict[tuple[str, str], dict[str, str]] = {}
            second_by_metric_list: dict[str, list[dict[str, str]]] = {}

            for rec in second_call.data.metrics:
                rec_map: dict[str, str] = {}
                for item in rec.fields:
                    canonical = _canonicalize_key(item.raw_key, alias_lookup)
                    rec_map[canonical] = item.raw_value
                norm_entity = _normalize_match_text(rec_map.get("entity_name"))
                norm_period = _normalize_period_key(rec_map.get("fiscal_period"))
                norm_metric = _normalize_metric_name_key(rec_map.get("metric_name"))

                if norm_metric:
                    second_by_full[(norm_entity, norm_period, norm_metric)] = rec_map
                    if norm_period:
                        second_by_metric_period.setdefault(
                            (norm_metric, norm_period), rec_map
                        )
                    second_by_metric_list.setdefault(norm_metric, []).append(rec_map)

            for bundle, needs_dual in zip(record_bundles, bundle_needs_dual, strict=True):
                if not needs_dual:
                    continue
                rec_map = {
                    _canonicalize_key(f.raw_key, alias_lookup): f.raw_value
                    for f in bundle.fields
                }
                norm_entity = _normalize_match_text(rec_map.get("entity_name"))
                norm_period = _normalize_period_key(rec_map.get("fiscal_period"))
                norm_metric = _normalize_metric_name_key(rec_map.get("metric_name"))

                matched_second = second_by_full.get((norm_entity, norm_period, norm_metric))
                if matched_second is None and norm_metric and norm_period:
                    matched_second = second_by_metric_period.get((norm_metric, norm_period))
                if matched_second is None and norm_metric:
                    candidates = second_by_metric_list.get(norm_metric, [])
                    if len(candidates) == 1:
                        matched_second = candidates[0]

                for field in bundle.fields:
                    canonical = _canonicalize_key(field.raw_key, alias_lookup)
                    if canonical in dual_targets:
                        field.dual_sampled = True
                        field.second_sample_value = (
                            matched_second.get(canonical) if matched_second is not None else None
                        )

        return DocumentExtractionResult(
            doc_category=doc_category,
            records=record_bundles,
            token_usage=total_usage,
            latency_ms=total_latency_ms,
            dual_sample_triggered=should_dual_sample,
        )
