"""
多类演示语料生成与一键幂等初始化脚本（M4 Module A）。

功能：
1. 确定性生成轻量、自包含、字节级可复现的演示 PDF 到 data/demo_corpus/：
   - 制度政策类（policy）：《企业合同分级审批与差旅报销管理办法（2026修订版）.pdf》
   - 合同类（contract）× 3：
     * HT-2026-0101（128.5万元，正常合规 -> AUTO_APPROVED -> INDEXED）
     * HT-2026-0205（260万元，最高级审批 -> AUTO_APPROVED -> INDEXED）
     * HT-2026-0309（88万元 vs 大写捌拾陆万元，受控脏数据 -> NEEDS_REVIEW + OPEN 复核项）
   - 财务报表类（financial_report）：
     * 优先复用本地《黑芝麻年报-精华版11页.pdf》（可通过 --annual-report-path 指定），
     * 若无外部文件，自动回退到仓库内确定性生成的《南方黑芝麻2024年年度报告_精简财报样本.pdf》。
2. 基于文件 SHA-256 幂等写入 PostgreSQL 与索引管线，重复执行绝不产生重复记录。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pymupdf as fitz
from sqlalchemy import select

from app.config import PROJECT_ROOT, Settings, get_settings
from app.db.migrate import apply_migrations
from app.db.models import Document
from app.db.session import DatabaseManager
from app.services.extraction.llm_client import StructuredLLMClient
from app.services.extraction.pipeline import ExtractionPipeline
from app.services.ingestion.file_validator import build_safe_storage_path, validate_upload_bytes
from app.services.ingestion.ocr_router import OCRProvider
from app.services.ingestion.pipeline import IngestionPipeline
from app.services.retrieval.clients import (
    EmbeddingProvider,
    OpenAIEmbeddingClient,
)
from app.services.retrieval.index_manager import IndexManager

logger = logging.getLogger(__name__)

DEMO_CORPUS_DIR = PROJECT_ROOT / "data" / "demo_corpus"

POLICY_FILENAME = "企业合同分级审批与差旅报销管理办法（2026修订版）.pdf"
CONTRACT_1_FILENAME = "HT-2026-0101_企业云数据平台升级服务合同.pdf"
CONTRACT_2_FILENAME = "HT-2026-0205_智能仓储自动化产线采购合同.pdf"
CONTRACT_3_FILENAME = "HT-2026-0309_年度品牌营销全案代理合同.pdf"
FALLBACK_REPORT_FILENAME = "南方黑芝麻2024年年度报告_精简财报样本.pdf"

DEFAULT_LOCAL_ANNUAL_REPORT_CANDIDATES: tuple[Path, ...] = (
    PROJECT_ROOT / "data" / "samples" / "黑芝麻年报-精华版11页.pdf",
    Path(r"C:\Users\l\Downloads\黑芝麻年报-精华版11页.pdf"),
)


@dataclass(frozen=True)
class CorpusSpecItem:
    file_path: Path
    doc_category: str
    display_name: str
    description: str


class _DeterministicPDFBuilder:
    """基于 PyMuPDF 内置 china-s 中文字体构建确定性、跨平台、带原生线条表格的轻量 PDF。"""

    def __init__(self, *, title: str) -> None:
        self._doc = fitz.open()
        self._title = title
        self._page = self._doc.new_page(width=595, height=842)
        self._y = 54.0
        self._margin_x = 46.0
        self._max_x = 549.0
        self._bottom_y = 792.0

    def _ensure_space(self, needed_height: float) -> None:
        if self._y + needed_height > self._bottom_y:
            self._page = self._doc.new_page(width=595, height=842)
            self._y = 54.0

    def add_title(self, text: str) -> None:
        self._ensure_space(34)
        self._page.insert_text(
            (self._margin_x, self._y),
            text,
            fontname="china-s",
            fontsize=15.5,
            color=(0.08, 0.12, 0.2),
        )
        self._y += 24.0

    def add_subtitle(self, text: str) -> None:
        self._ensure_space(20)
        self._page.insert_text(
            (self._margin_x, self._y),
            text,
            fontname="china-s",
            fontsize=9.5,
            color=(0.35, 0.4, 0.48),
        )
        self._y += 18.0

    def add_heading(self, text: str) -> None:
        self._ensure_space(28)
        self._y += 6.0
        self._page.insert_text(
            (self._margin_x, self._y),
            text,
            fontname="china-s",
            fontsize=12.0,
            color=(0.1, 0.15, 0.25),
        )
        self._y += 18.0

    def add_paragraph(
        self, text: str, *, max_chars_per_line: int = 46, fontsize: float = 10.0
    ) -> None:
        """按标点与完整数字/英文词边界折行，避免把金额、日期或条款编号从中间硬拆断。"""
        lines: list[str] = []
        for raw_para in text.split("\n"):
            stripped = raw_para.strip()
            if not stripped:
                continue
            current = ""
            idx = 0
            n = len(stripped)
            while idx < n:
                ch = stripped[idx]
                # 连续 ASCII 数字/字母/小数点/逗号/百分号/连字符作为不可拆原子 token
                if ch.isascii() and (ch.isalnum() or ch in ".,%-_/"):
                    end = idx + 1
                    while end < n and stripped[end].isascii() and (
                        stripped[end].isalnum() or stripped[end] in ".,%-_/"
                    ):
                        end += 1
                    token = stripped[idx:end]
                    idx = end
                else:
                    token = ch
                    idx += 1

                if current and len(current) + len(token) > max_chars_per_line:
                    lines.append(current)
                    current = token
                else:
                    current += token
            if current:
                lines.append(current)

        line_h = fontsize * 1.55
        for line in lines:
            self._ensure_space(line_h + 4)
            self._page.insert_text(
                (self._margin_x, self._y),
                line,
                fontname="china-s",
                fontsize=fontsize,
                color=(0.1, 0.1, 0.12),
            )
            self._y += line_h
        self._y += 4.0

    def add_table(
        self,
        headers: list[str],
        rows: list[list[str]],
        col_widths: list[float],
        *,
        row_height: float = 22.0,
        fontsize: float = 9.0,
    ) -> None:
        all_rows = [headers, *rows]
        total_h = row_height * len(all_rows) + 8.0
        self._ensure_space(min(total_h, 220.0))

        for r_idx, row in enumerate(all_rows):
            if self._y + row_height > self._bottom_y:
                self._page = self._doc.new_page(width=595, height=842)
                self._y = 54.0
            x = self._margin_x
            y0 = self._y - 14.0
            y1 = y0 + row_height
            for cell_text, w in zip(row, col_widths, strict=True):
                rect = fitz.Rect(x, y0, x + w, y1)
                self._page.draw_rect(rect, color=(0.25, 0.28, 0.34), width=0.6)
                self._page.insert_text(
                    (x + 4.0, y0 + row_height * 0.66),
                    cell_text,
                    fontname="china-s",
                    fontsize=fontsize,
                    color=(0.08, 0.08, 0.1) if r_idx == 0 else (0.14, 0.14, 0.16),
                )
                x += w
            self._y += row_height
        self._y += 8.0

    def to_deterministic_bytes(self) -> bytes:
        self._doc.set_metadata(
            {
                "title": self._title,
                "author": "doc-intel-workbench",
                "subject": "demo-corpus",
                "creator": "doc-intel-workbench",
                "producer": "PyMuPDF",
                "creationDate": "D:20260101000000Z",
                "modDate": "D:20260101000000Z",
            }
        )
        # 固定 PDF trailer ID 确保字节级可复现
        data = self._doc.tobytes(garbage=4, deflate=True, clean=True, no_new_id=True)
        self._doc.close()
        return data


def _build_policy_pdf_bytes() -> bytes:
    b = _DeterministicPDFBuilder(title="企业合同分级审批与差旅报销管理办法（2026修订版）")
    b.add_title("企业合同分级审批与差旅报销管理办法（2026修订版）")
    b.add_subtitle(
        "制度编号：FIN-POL-2026-01 | 生效日期：2026年01月01日 | 发布部门：财务管理部、法务合规部"
    )

    b.add_heading("第一章 总则")
    b.add_paragraph(
        "1.1 为规范公司合同签署审批权限及员工国内差旅报销管理，防范资金与合规风险，特制定本办法。"
        "本办法适用于集团总部及下属全部全资子公司，自2026年1月1日起正式施行，解释权归集团财务管理部与法务合规部联合所有。"
    )

    b.add_heading("第二章 合同分级审批权限")
    b.add_paragraph(
        "2.1 公司各类采购、服务、销售及代理合同实行按合同总金额（含税人民币元）分级审批制度，"
        "具体审批权限矩阵如下表所示："
    )
    b.add_table(
        headers=["合同金额区间", "最终审批权限", "审批时限", "法务与风控要求"],
        rows=[
            [
                "合同金额 <= 50万元（含50万元）",
                "部门总监审批",
                "2个工作日",
                "标准模板免预审",
            ],
            [
                "50万元 < 合同金额 <= 200万元",
                "财务总监与分管副总裁联签",
                "3个工作日",
                "必须法务复核",
            ],
            [
                "合同金额 > 200万元",
                "总经理办公会审批",
                "5个工作日",
                "必须法务与风控双复核",
            ],
        ],
        col_widths=[165.0, 145.0, 75.0, 118.0],
    )
    b.add_paragraph(
        "2.2 反拆分与预付款红线：严禁将同一业务或采购项目人为拆分为多份小额合同以规避高级别审批。"
        "单笔预付款比例超过合同总金额30%的，无论合同总金额大小，均须追加财务总监特别书面批准。"
    )
    b.add_paragraph(
        "2.3 人工复核阻断规则：凡在合同台账系统中处于PENDING_REVIEW（待人工复核）状态、"
        "或存在大小写金额不一致等校验异常的合同，财务共享系统自动冻结其付款审批流程，"
        "须由复核专员在人工复核工作台核销并转为MANUALLY_APPROVED后方可进入支付环节。"
    )

    b.add_heading("第三章 国内差旅住宿与交通报销标准")
    b.add_paragraph(
        "3.1 国内因公出差住宿费实行按城市等级与职级分档限额报销（单位：元/人/晚，超标部分自理）："
    )
    b.add_table(
        headers=["城市等级", "适用城市范围", "普通员工", "经理及总监", "公司高管"],
        rows=[
            ["一线城市", "北京、上海、广州、深圳", "600元/晚", "800元/晚", "1,200元/晚"],
            [
                "二线城市",
                "杭州、南京、成都、武汉、重庆、西安、苏州、南宁",
                "450元/晚",
                "600元/晚",
                "900元/晚",
            ],
        ],
        col_widths=[72.0, 215.0, 72.0, 72.0, 72.0],
    )
    b.add_paragraph(
        "3.2 伙食与市内交通包干补贴：国内出差期间，伙食补助标准为100元/人/天，"
        "市内交通补助标准为80元/人/天。已由接待方或主办会议统一安排餐饮的，不再重复发放伙食补助。"
    )
    b.add_paragraph(
        "3.3 城际交通工具标准：普通员工及经理出差原则上乘坐高铁二等座或飞机经济舱；"
        "部门总监及以上单程飞行时间超过4小时且经事前批准可乘坐公务舱。未经审批超标购票的，差额由个人承担。"
    )

    b.add_heading("第四章 发票核验与报销时限")
    b.add_paragraph(
        "4.1 员工须在差旅返程后的15个工作日内提交电子报销单及合规数电发票；"
        "逾期超过30天未提交的，须附部门总监签字的书面延期说明方可受理。"
    )
    b.add_paragraph(
        "4.2 合同付款报销须同步关联已过审的合同编号、业务验收单以及对应法定税率"
        "（现代服务业6%或货物销售13%）的增值税专用发票，严禁无合同或无验收单提前放款。"
    )
    return b.to_deterministic_bytes()


def _build_contract_1_pdf_bytes() -> bytes:
    b = _DeterministicPDFBuilder(title="HT-2026-0101 企业云数据平台升级服务合同")
    b.add_title("企业云数据平台升级服务合同")
    b.add_subtitle("合同编号：HT-2026-0101 | 签订地点：广西南宁市")

    b.add_heading("一、合同核心要素")
    b.add_table(
        headers=["字段名称", "约定内容"],
        rows=[
            ["合同编号", "HT-2026-0101"],
            ["合同名称", "企业云数据平台升级服务合同"],
            ["甲方（采购方）", "南方智算科技有限公司"],
            ["乙方（供应方）", "华东云脉信息服务有限公司"],
            ["合同金额", "人民币 1,285,000.00 元"],
            ["大写金额", "人民币壹佰贰拾捌万伍仟元整"],
            ["结算币种", "CNY"],
            ["增值税税率", "6%"],
            ["生效日期", "2026年01月15日"],
            ["到期日期", "2026年12月31日"],
        ],
        col_widths=[140.0, 363.0],
    )

    b.add_heading("二、服务内容与交付里程碑")
    b.add_paragraph(
        "2.1 乙方负责为甲方实施企业级云数据仓库扩容、实时湖仓同步链路升级及多源数据治理看板建设，"
        "确保核心业务日终跑批耗时降低不低于40%，系统全年可用性不低于99.95%。"
    )

    b.add_heading("三、付款条款与开票要求")
    b.add_paragraph(
        "3.1 付款条款：合同签订后10个工作日内支付预付款20%（257,000.00元）；"
        "系统上线并经甲方书面终验合格后15个工作日内支付70%（899,500.00元）；"
        "12个月质保期满无未决故障后支付尾款10%（128,500.00元）。"
        "乙方须在每次收款前开具税率6%的增值税专用发票。"
    )

    b.add_heading("五、违约责任与保密条款")
    b.add_paragraph(
        "5.1 违约条款：乙方因自身原因逾期交付超过10个工作日的，"
        "每逾期一日须按合同总金额的千分之二（0.2%）向甲方支付违约金，"
        "违约金累计上限为合同总金额的10%。"
    )
    b.add_paragraph(
        "6.1 保密期限：双方对履行本合同过程中知悉的对方商业秘密与技术资料负有严格保密义务，"
        "保密期限自本合同生效之日起至合同终止后3年内持续有效。"
    )
    return b.to_deterministic_bytes()


def _build_contract_2_pdf_bytes() -> bytes:
    b = _DeterministicPDFBuilder(title="HT-2026-0205 智能仓储自动化产线采购合同")
    b.add_title("智能仓储自动化产线采购合同")
    b.add_subtitle("合同编号：HT-2026-0205 | 签订地点：广西南宁市")

    b.add_heading("一、合同核心要素")
    b.add_table(
        headers=["字段名称", "约定内容"],
        rows=[
            ["合同编号", "HT-2026-0205"],
            ["合同名称", "智能仓储自动化产线采购合同"],
            ["甲方（采购方）", "南方智算科技有限公司"],
            ["乙方（供应方）", "深蓝精密装备制造股份有限公司"],
            ["合同金额", "人民币 2,600,000.00 元"],
            ["大写金额", "人民币贰佰陆拾万元整"],
            ["结算币种", "CNY"],
            ["增值税税率", "13%"],
            ["生效日期", "2026年02月01日"],
            ["到期日期", "2027年01月31日"],
        ],
        col_widths=[140.0, 363.0],
    )

    b.add_heading("二、设备供货与付款条款")
    b.add_paragraph(
        "3.1 付款条款：合同生效后7个工作日内支付定金30%（780,000.00元）；"
        "自动化产线设备到货安装调试并通过甲方终验合格后15个工作日内支付60%（1,560,000.00元）；"
        "稳定运行满12个月无重大故障后支付质保金10%（260,000.00元）。乙方须开具税率13%的货物销售增值税专用发票。"
    )

    b.add_heading("四、质保与违约责任")
    b.add_paragraph(
        "4.3 质保条款：整套智能仓储自动化产线免费质保期为终验合格之日起24个月，"
        "其中核心伺服电机与高精密传感器享受36个月免费质保，乙方须提供7×24小时远程响应及24小时现场维修服务。"
    )
    b.add_paragraph(
        "5.2 违约条款：设备关键吞吐量指标未达验收标准的，乙方须在15个工作日内免费整改；"
        "逾期仍不合格的，甲方有权单方解除合同，并要求乙方退还全部已付款项及支付合同总额15%的违约金。"
    )
    return b.to_deterministic_bytes()


def _build_contract_3_dirty_pdf_bytes() -> bytes:
    """受控脏数据合同：小写 880,000.00 元 vs 大写 捌拾陆万元整，稳定触发 TIER1_RULE 进复核队列。"""
    b = _DeterministicPDFBuilder(title="HT-2026-0309 年度品牌营销全案代理合同")
    b.add_title("年度品牌营销全案代理合同")
    b.add_subtitle("合同编号：HT-2026-0309 | 签订地点：广西南宁市")

    b.add_heading("一、合同核心要素")
    b.add_table(
        headers=["字段名称", "约定内容"],
        rows=[
            ["合同编号", "HT-2026-0309"],
            ["合同名称", "年度品牌营销全案代理合同"],
            ["甲方（委托方）", "南方智算科技有限公司"],
            ["乙方（受托方）", "星辰全域传媒有限公司"],
            ["合同金额", "人民币 880,000.00 元"],
            ["大写金额", "人民币捌拾陆万元整"],
            ["结算币种", "CNY"],
            ["增值税税率", "6%"],
            ["生效日期", "2026年03月01日"],
            ["到期日期", "2026年12月31日"],
        ],
        col_widths=[140.0, 363.0],
    )

    b.add_heading("二、结算方式与违约条款")
    b.add_paragraph(
        "3.1 付款条款：本合同实行按季度结算，"
        "每季度末经甲方验收品牌投放结案报告后10个工作日内支付当季服务费25%。"
    )
    b.add_paragraph(
        "5.1 违约条款：乙方未经甲方事先书面同意，不得将核心媒介采购或内容制作业务转包给任何第三方，"
        "违者须向甲方支付合同总额20%的违约金，且甲方有权立即终止合同。"
    )
    return b.to_deterministic_bytes()


def _build_compact_report_fallback_pdf_bytes() -> bytes:
    """离线/容器无本地 9.62MB 年报时的轻量兜底财报样本（保留黑芝麻 2024 年报核心数据）。"""
    b = _DeterministicPDFBuilder(
        title="南方黑芝麻集团股份有限公司2024年年度报告（精简财报样本）"
    )
    b.add_title("南方黑芝麻集团股份有限公司 2024年年度财务报告")
    b.add_subtitle("离线精简演示样本（数据摘自2024年年度报告全文核心页）")

    b.add_heading("一、审计报告")
    b.add_table(
        headers=["审计项目", "具体内容"],
        rows=[
            ["审计意见类型", "带强调事项段的无保留意见"],
            ["审计报告签署日期", "2025年04月24日"],
            ["审计机构名称", "永拓会计师事务所（特殊普通合伙）"],
            ["审计报告文号", "永证审字（2025）第110019号"],
            ["注册会计师姓名", "史绍禹、韦淞宝"],
        ],
        col_widths=[140.0, 363.0],
    )
    b.add_paragraph(
        "关键审计事项1：收入确认。如财务报表附注五、36所述，南方黑芝麻公司2024年度实现营业收入246,451.10万元，金额重大。"
        "关键审计事项2：商誉减值。截至2024年12月31日，南方黑芝麻公司商誉账面原值金额56,840.87万元，已计提减值准备23,061.26万元。"
    )

    b.add_heading("二、财务报表")
    b.add_heading("1、合并资产负债表与利润表摘要（2024年12月31日 / 2024年度，单位：元）")
    b.add_table(
        headers=["项目", "2024年期末/本期", "2023年期初/上期"],
        rows=[
            ["货币资金", "230,736,071.85", "149,397,653.74"],
            ["应收账款", "386,305,449.84", "443,575,899.12"],
            ["存货", "452,488,880.69", "427,534,771.93"],
            ["固定资产", "1,366,279,391.47", "1,305,789,229.55"],
            ["商誉", "337,796,072.69", "348,316,452.80"],
            ["资产总计", "4,608,467,567.08", "4,445,660,520.05"],
            ["负债合计", "1,895,813,832.84", "1,794,608,709.43"],
            ["所有者权益合计", "2,712,653,734.24", "2,651,051,810.62"],
            ["营业总收入", "2,464,511,024.69", "2,676,505,918.69"],
            ["营业利润", "119,251,683.26", "69,304,169.04"],
            ["利润总额", "114,983,838.83", "69,057,610.85"],
            ["综合收益总额", "91,668,066.60", "56,678,302.50"],
            ["基本每股收益（元/股）", "0.104", "0.058"],
            ["母公司营业收入", "659,268,120.27", "615,807,996.97"],
        ],
        col_widths=[183.0, 160.0, 160.0],
    )
    b.add_paragraph("法定代表人：李玉珺    主管会计工作负责人：王炳波    会计机构负责人：王炳波")

    b.add_heading("6、分部信息")
    b.add_paragraph(
        "（1）报告分部的确定依据与会计政策：根据本公司的内部组织结构、管理要求及内部报告制度，"
        "本公司的经营业务划分为2个报告分部，分别为：食品业、电商业。"
        "公司的管理层定期评价这些报告分部的经营成果，以决定向其分配资源及评价其业绩。"
        "分部报告信息采用的会计政策及计量基础与编制财务报表时的会计政策及计量基础保持一致。"
    )
    b.add_table(
        headers=["项目（单位：元）", "食品业", "电商业", "分部间抵销", "合计"],
        rows=[
            [
                "营业收入",
                "1,793,140,500.79",
                "699,379,566.36",
                "28,009,042.46",
                "2,464,511,024.69",
            ],
            [
                "营业成本",
                "1,276,101,014.02",
                "628,713,305.67",
                "29,038,468.96",
                "1,875,775,850.73",
            ],
            [
                "资产总额",
                "4,507,276,892.96",
                "513,483,972.59",
                "412,293,298.47",
                "4,608,467,567.08",
            ],
            [
                "负债总额",
                "1,772,240,176.20",
                "161,872,555.94",
                "38,298,899.30",
                "1,895,813,832.84",
            ],
        ],
        col_widths=[103.0, 100.0, 100.0, 100.0, 100.0],
        fontsize=8.3,
    )
    b.add_heading("7、其他对投资者决策有影响的重要交易和事项")
    b.add_paragraph(
        "（1）上海若凯电子商务有限公司股权转让：公司下属全资子公司上海礼多多与刘世红签署《股权转让协议》，"
        "以7,500万元价格转让持有上海若凯100%股权；同时签署《债务重组协议》，将48,640,010.44元债权以4,860万元价格转让给刘世红。"
        "刘世红应付价款合计为12,360万元，截至报告日已收到股权款3,800万元。"
    )
    return b.to_deterministic_bytes()


def generate_demo_corpus_files(corpus_dir: Path = DEMO_CORPUS_DIR) -> dict[str, Path]:
    """
    确定性生成（或核验更新）data/demo_corpus/ 下的 5 份轻量合成 PDF 文件，
    确保字节级可复现且总体积轻量化。
    """
    corpus_dir.mkdir(parents=True, exist_ok=True)
    builders: dict[str, tuple[str, bytes]] = {
        "policy": (POLICY_FILENAME, _build_policy_pdf_bytes()),
        "contract_1": (CONTRACT_1_FILENAME, _build_contract_1_pdf_bytes()),
        "contract_2": (CONTRACT_2_FILENAME, _build_contract_2_pdf_bytes()),
        "contract_3": (CONTRACT_3_FILENAME, _build_contract_3_dirty_pdf_bytes()),
        "report_fallback": (FALLBACK_REPORT_FILENAME, _build_compact_report_fallback_pdf_bytes()),
    }
    output_paths: dict[str, Path] = {}
    for key, (filename, content_bytes) in builders.items():
        path = corpus_dir / filename
        if not path.exists() or path.read_bytes() != content_bytes:
            path.write_bytes(content_bytes)
        output_paths[key] = path
    return output_paths


def resolve_demo_corpus_specs(
    *,
    corpus_dir: Path = DEMO_CORPUS_DIR,
    annual_report_path: Path | None = None,
    prefer_local_annual_report: bool = True,
) -> list[CorpusSpecItem]:
    """返回本次初始化待导入的 5 份跨类型演示语料清单（年报 + 制度 + 3 份合同）。"""
    generated = generate_demo_corpus_files(corpus_dir)

    report_path = generated["report_fallback"]
    if annual_report_path is not None and annual_report_path.is_file():
        report_path = annual_report_path
    elif prefer_local_annual_report:
        for candidate in DEFAULT_LOCAL_ANNUAL_REPORT_CANDIDATES:
            if candidate.is_file():
                report_path = candidate
                break

    return [
        CorpusSpecItem(
            file_path=report_path,
            doc_category="financial_report",
            display_name=report_path.name,
            description="财务报表类：2024 年年度报告核心页（审计报告、三张主表与分部信息）",
        ),
        CorpusSpecItem(
            file_path=generated["policy"],
            doc_category="policy",
            display_name=POLICY_FILENAME,
            description="制度政策类：合同分级审批矩阵与一/二线城市差旅住宿标准",
        ),
        CorpusSpecItem(
            file_path=generated["contract_1"],
            doc_category="contract",
            display_name=CONTRACT_1_FILENAME,
            description="合同 1（正常合规，128.5 万元 -> AUTO_APPROVED）",
        ),
        CorpusSpecItem(
            file_path=generated["contract_2"],
            doc_category="contract",
            display_name=CONTRACT_2_FILENAME,
            description="合同 2（正常合规，260 万元 -> 最高级审批）",
        ),
        CorpusSpecItem(
            file_path=generated["contract_3"],
            doc_category="contract",
            display_name=CONTRACT_3_FILENAME,
            description="合同 3（受控脏数据，大小写金额差 2 万元 -> 常驻 OPEN 复核项）",
        ),
    ]


async def seed_demo_corpus(
    *,
    settings: Settings | None = None,
    db_manager: DatabaseManager | None = None,
    corpus_dir: Path = DEMO_CORPUS_DIR,
    annual_report_path: Path | None = None,
    prefer_local_annual_report: bool = True,
    ocr_provider: OCRProvider | None = None,
    llm_client: StructuredLLMClient | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    enable_extraction: bool | None = None,
    enable_indexing: bool | None = None,
    run_migrations: bool = True,
) -> list[dict[str, Any]]:
    """
    幂等导入 5 份演示语料并依次跑完解析 -> 抽取 -> 索引闭环。
    若同 SHA-256 文档已存在且非 FAILED，直接跳过不产生重复文档或台账。
    """
    cfg = settings or get_settings()
    cfg.resolved_upload_dir.mkdir(parents=True, exist_ok=True)
    cfg.resolved_chroma_dir.mkdir(parents=True, exist_ok=True)

    if run_migrations:
        await apply_migrations(cfg.effective_database_url, cfg.migrations_dir)

    own_manager = db_manager is None
    manager = db_manager or DatabaseManager(cfg)

    try:
        specs = resolve_demo_corpus_specs(
            corpus_dir=corpus_dir,
            annual_report_path=annual_report_path,
            prefer_local_annual_report=prefer_local_annual_report,
        )

        should_extract = (
            enable_extraction
            if enable_extraction is not None
            else (
                llm_client is not None
                or (cfg.extraction_enabled and bool(cfg.gemini_api_key.strip()))
            )
        )
        should_index = (
            enable_indexing
            if enable_indexing is not None
            else (
                embedding_provider is not None
                or (
                    cfg.rag_auto_index_on_extract
                    and bool(cfg.embedding_api_base_url.strip())
                    and bool(cfg.embedding_api_key.strip())
                )
            )
        )

        eff_embedding = embedding_provider or OpenAIEmbeddingClient.from_settings(cfg)
        index_manager = IndexManager(
            session_factory=manager.session_factory,
            settings=cfg,
            embedding_provider=eff_embedding,
        )
        await index_manager.startup_load_bm25()

        post_parse_hook = None
        if should_extract:
            extraction_pipeline = ExtractionPipeline(
                session_factory=manager.session_factory,
                settings=cfg,
                llm_client=llm_client,
                post_extract_hook=(
                    index_manager.auto_index_after_extract if should_index else None
                ),
            )
            post_parse_hook = extraction_pipeline.process_document

        ingestion_pipeline = IngestionPipeline(
            session_factory=manager.session_factory,
            settings=cfg,
            ocr_provider=ocr_provider,
            post_parse_hook=post_parse_hook,
        )

        results: list[dict[str, Any]] = []
        for item in specs:
            raw_bytes = item.file_path.read_bytes()
            validated = validate_upload_bytes(
                item.display_name,
                raw_bytes,
                max_size_bytes=max(cfg.max_upload_size_bytes, len(raw_bytes) + 1024),
            )
            file_hash = hashlib.sha256(raw_bytes).hexdigest()

            async with manager.session_factory() as session:
                existing = (
                    await session.execute(select(Document).where(Document.file_hash == file_hash))
                ).scalar_one_or_none()

            if existing is not None and existing.status != "FAILED":
                # 若此前仅停在 EXTRACTED 且当前启用了索引，补齐一次建索引
                final_status = existing.status
                if existing.status == "EXTRACTED" and should_index:
                    idx_res = await index_manager.index_document(existing.id)
                    final_status = idx_res.status
                results.append(
                    {
                        "doc_id": str(existing.id),
                        "file_name": existing.file_name,
                        "doc_category": existing.doc_category,
                        "file_hash": file_hash,
                        "status": final_status,
                        "deduplicated": True,
                    }
                )
                continue

            if existing is not None and existing.status == "FAILED":
                doc_id = existing.id
                storage_path = build_safe_storage_path(
                    cfg.resolved_upload_dir, doc_id, validated.file_type
                )
                storage_path.write_bytes(raw_bytes)
                async with manager.session_factory() as session, session.begin():
                    db_doc = (
                        await session.execute(select(Document).where(Document.id == doc_id))
                    ).scalar_one()
                    db_doc.file_name = validated.display_name
                    db_doc.doc_category = item.doc_category
                    db_doc.storage_path = str(storage_path)
                    db_doc.status = "PENDING"
                    db_doc.error_message = None
                    db_doc.version += 1
            else:
                doc_id = uuid.uuid4()
                storage_path = build_safe_storage_path(
                    cfg.resolved_upload_dir, doc_id, validated.file_type
                )
                storage_path.write_bytes(raw_bytes)
                async with manager.session_factory() as session, session.begin():
                    session.add(
                        Document(
                            id=doc_id,
                            file_name=validated.display_name,
                            file_type=validated.file_type,
                            file_hash=file_hash,
                            doc_category=item.doc_category,
                            file_size_bytes=validated.file_size_bytes,
                            page_count=0,
                            is_scanned=False,
                            status="PENDING",
                            error_message=None,
                            storage_path=str(storage_path),
                            version=1,
                        )
                    )

            await ingestion_pipeline.process_document(doc_id)

            async with manager.session_factory() as session:
                refreshed = (
                    await session.execute(select(Document).where(Document.id == doc_id))
                ).scalar_one()
                final_status = refreshed.status

            results.append(
                {
                    "doc_id": str(doc_id),
                    "file_name": validated.display_name,
                    "doc_category": item.doc_category,
                    "file_hash": file_hash,
                    "status": final_status,
                    "deduplicated": False,
                }
            )
        return results
    finally:
        if own_manager:
            await manager.dispose()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="生成多类演示语料并幂等导入数据库与检索索引")
    parser.add_argument(
        "--generate-only",
        action="store_true",
        help="仅生成 data/demo_corpus/ 下的合成 PDF，不连接数据库",
    )
    parser.add_argument(
        "--corpus-dir",
        type=Path,
        default=DEMO_CORPUS_DIR,
        help="合成演示语料存放目录（默认 data/demo_corpus）",
    )
    parser.add_argument(
        "--annual-report-path",
        type=Path,
        default=None,
        help="可选：显式指定真实《黑芝麻年报-精华版11页.pdf》路径",
    )
    parser.add_argument(
        "--offline-fallback-only",
        action="store_true",
        help="强制使用仓库内精简财报样本，不查找本机外部年报路径",
    )
    parser.add_argument(
        "--no-extract",
        action="store_true",
        help="仅执行解析切分，不调用外部 LLM 抽取",
    )
    parser.add_argument(
        "--no-index",
        action="store_true",
        help="仅解析/抽取，不调用外部 Embedding 建索引",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)

    if args.generate_only:
        paths = generate_demo_corpus_files(args.corpus_dir)
        for key, path in paths.items():
            print(f"[GENERATED] {key}: {path.name} ({path.stat().st_size} bytes)")
        return 0

    results = asyncio.run(
        seed_demo_corpus(
            corpus_dir=args.corpus_dir,
            annual_report_path=args.annual_report_path,
            prefer_local_annual_report=not args.offline_fallback_only,
            enable_extraction=False if args.no_extract else None,
            enable_indexing=False if args.no_index else None,
        )
    )
    for row in results:
        tag = "SKIP(DEDUP)" if row["deduplicated"] else "SEEDED"
        print(
            f"[{tag}] {row['doc_category']:16s} | {row['status']:12s} | "
            f"{row['file_name']} (doc_id={row['doc_id']})"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
