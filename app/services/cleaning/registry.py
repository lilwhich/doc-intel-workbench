from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import cn2an

CleanerFunc = Callable[[str], str]

_WHITESPACE_RE = re.compile(r"\s+")
_CURRENCY_PREFIX_RE = re.compile(
    r"^(?:人民币|人民幣|RMB|CNY|USD|EUR|HKD|JPY|US\$|HK\$|[¥￥$€])+\s*",
    re.IGNORECASE,
)
_CURRENCY_SUFFIX_RE = re.compile(
    r"(?:人民币|人民幣|RMB|CNY|元整|圆整|圓整|元正|圆正|圓正|元|圆|圓)$",
    re.IGNORECASE,
)
_NUMERIC_AMOUNT_RE = re.compile(
    r"^(?P<sign>[+-]?)\s*(?P<num>\d+(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
    r"(?P<scale>亿元|億元|亿|億|百万元|百萬元|百万|百萬|万元|萬元|万|萬|千元|千)?\s*"
    r"(?:元|圆|圓|人民币|人民幣|RMB|CNY)?$",
    re.IGNORECASE,
)

# 轻量零依赖金融高频繁简映射表（单字一对一 O(n) translate，常驻内存 < 50 KB）
_FINANCE_TRAD_TO_SIMP_PAIRS: tuple[tuple[str, str], ...] = (
    ("營", "营"), ("業", "业"), ("總", "总"), ("額", "额"), ("資", "资"), ("產", "产"),
    ("負", "负"), ("債", "债"), ("淨", "净"), ("潤", "润"), ("幣", "币"), ("萬", "万"),
    ("億", "亿"), ("單", "单"), ("併", "并"), ("團", "团"), ("銀", "银"), ("訊", "讯"),
    ("電", "电"), ("運", "运"), ("絡", "络"), ("網", "网"), ("銷", "销"), ("費", "费"),
    ("開", "开"), ("發", "发"), ("現", "现"), ("經", "经"), ("動", "动"), ("籌", "筹"),
    ("東", "东"), ("歸", "归"), ("屬", "属"), ("於", "于"), ("權", "权"), ("稅", "税"),
    ("損", "损"), ("減", "减"), ("計", "计"), ("數", "数"), ("據", "据"), ("報", "报"),
    ("貨", "货"), ("匯", "汇"), ("兌", "兑"), ("貸", "贷"), ("儲", "储"), ("備", "备"),
    ("撥", "拨"), ("應", "应"), ("帳", "账"), ("賬", "账"), ("預", "预"), ("無", "无"),
    ("長", "长"), ("遞", "递"), ("實", "实"), ("繳", "缴"), ("積", "积"), ("餘", "余"),
    ("當", "当"), ("歷", "历"), ("與", "与"), ("為", "为"), ("對", "对"), ("將", "将"),
    ("從", "从"), ("進", "进"), ("過", "过"), ("後", "后"), ("間", "间"), ("內", "内"),
    ("國", "国"), ("際", "际"), ("區", "区"), ("務", "务"), ("設", "设"), ("軟", "软"),
    ("線", "线"), ("機", "机"), ("構", "构"), ("體", "体"), ("標", "标"), ("準", "准"),
    ("調", "调"), ("變", "变"), ("較", "较"), ("號", "号"), ("碼", "码"), ("證", "证"),
    ("書", "书"), ("簽", "签"), ("約", "约"), ("條", "条"), ("項", "项"), ("類", "类"),
    ("別", "别"), ("關", "关"), ("聯", "联"), ("獨", "独"), ("監", "监"), ("審", "审"),
    ("師", "师"), ("會", "会"), ("財", "财"), ("績", "绩"), ("評", "评"), ("價", "价"),
    ("華", "华"), ("興", "兴"), ("寧", "宁"), ("時", "时"), ("廣", "广"), ("蘇", "苏"),
    ("閩", "闽"), ("粵", "粤"), ("魯", "鲁"), ("滬", "沪"), ("臺", "台"), ("灣", "湾"),
    ("專", "专"), ("採", "采"), ("購", "购"), ("競", "竞"), ("爭", "争"), ("協", "协"),
    ("議", "议"), ("補", "补"), ("違", "违"), ("賠", "赔"), ("償", "偿"), ("擔", "担"),
    ("質", "质"), ("處", "处"), ("罰", "罚"), ("終", "终"), ("紛", "纷"), ("訴", "诉"),
    ("訟", "讼"), ("轄", "辖"), ("頁", "页"), ("節", "节"), ("錄", "录"), ("註", "注"),
    ("說", "说"), ("釋", "释"), ("稱", "称"), ("簡", "简"), ("詳", "详"), ("見", "见"),
    ("結", "结"), ("顯", "显"), ("載", "载"), ("認", "认"), ("確", "确"), ("訂", "订"),
    ("頒", "颁"), ("佈", "布"), ("執", "执"), ("規", "规"), ("範", "范"), ("則", "则"),
    ("辦", "办"), ("統", "统"), ("綜", "综"), ("點", "点"), ("劃", "划"), ("轉", "转"),
    ("換", "换"), ("讓", "让"), ("賣", "卖"), ("買", "买"), ("贈", "赠"), ("賃", "赁"),
    ("築", "筑"), ("裝", "装"), ("飾", "饰"), ("維", "维"), ("護", "护"), ("輸", "输"),
    ("倉", "仓"), ("郵", "邮"), ("傳", "传"), ("醫", "医"), ("藥", "药"), ("衛", "卫"),
    ("農", "农"), ("漁", "渔"), ("礦", "矿"), ("鋼", "钢"), ("鐵", "铁"), ("鋁", "铝"),
    ("銅", "铜"), ("鋰", "锂"), ("車", "车"), ("輛", "辆"), ("橋", "桥"), ("樑", "梁"),
    ("廠", "厂"), ("園", "园"), ("館", "馆"), ("學", "学"), ("廳", "厅"), ("縣", "县"),
    ("鎮", "镇"), ("鄉", "乡"), ("環", "环"), ("綠", "绿"), ("藍", "蓝"), ("紅", "红"),
    ("黃", "黄"), ("寶", "宝"), ("龍", "龙"), ("鳳", "凤"), ("騰", "腾"), ("飛", "飞"),
    ("達", "达"), ("勝", "胜"), ("強", "强"), ("豐", "丰"), ("澤", "泽"), ("鴻", "鸿"),
    ("鵬", "鹏"), ("駿", "骏"), ("創", "创"), ("雲", "云"), ("聲", "声"), ("視", "视"),
    ("頻", "频"), ("圖", "图"), ("畫", "画"), ("寫", "写"), ("讀", "读"), ("聽", "听"),
    ("講", "讲"), ("論", "论"), ("談", "谈"), ("訪", "访"), ("問", "问"), ("題", "题"),
    ("驗", "验"), ("測", "测"), ("試", "试"), ("詢", "询"), ("檢", "检"), ("許", "许"),
    ("託", "托"), ("導", "导"), ("領", "领"), ("組", "组"), ("織", "织"), ("隊", "队"),
    ("員", "员"), ("職", "职"), ("勞", "劳"), ("獎", "奖"), ("勵", "励"), ("險", "险"),
    ("納", "纳"), ("貼", "贴"), ("飲", "饮"), ("頭", "头"), ("艙", "舱"), ("濟", "济"),
    ("賓", "宾"), ("飯", "饭"), ("雙", "双"), ("層", "层"), ("樓", "楼"), ("棟", "栋"),
    ("門", "门"), ("潔", "洁"), ("給", "给"), ("氣", "气"), ("場", "场"), ("養", "养"),
    ("輪", "轮"), ("慶", "庆"), ("禮", "礼"), ("遷", "迁"), ("毀", "毁"), ("檔", "档"),
    ("洩", "泄"), ("續", "续"), ("廢", "废"), ("屆", "届"), ("滿", "满"), ("遲", "迟"),
    ("滯", "滞"), ("複", "复"), ("優", "优"), ("還", "还"), ("沖", "冲"), ("攤", "摊"),
    ("舊", "旧"), ("壞", "坏"), ("譽", "誉"), ("週", "周"), ("庫", "库"), ("圓", "圆"),
    ("記", "记"), ("紀", "纪"), ("詞", "词"), ("語", "语"), ("該", "该"), ("請", "请"),
    ("諾", "诺"), ("識", "识"), ("譯", "译"), ("贊", "赞"), ("貢", "贡"), ("責", "责"),
    ("貴", "贵"), ("貿", "贸"), ("賺", "赚"), ("贏", "赢"), ("掛", "挂"), ("擴", "扩"),
    ("擇", "择"), ("舉", "举"), ("斷", "断"), ("曆", "历"), ("暫", "暂"), ("來", "来"),
    ("極", "极"), ("樣", "样"), ("橫", "横"), ("歐", "欧"), ("歲", "岁"), ("決", "决"),
    ("沒", "没"), ("漲", "涨"), ("漸", "渐"), ("獲", "获"), ("獻", "献"), ("異", "异"),
    ("盤", "盘"), ("盡", "尽"), ("眾", "众"), ("礎", "础"), ("離", "离"), ("種", "种"),
    ("穩", "稳"), ("筆", "笔"), ("糧", "粮"), ("係", "系"), ("純", "纯"), ("紙", "纸"),
    ("級", "级"), ("細", "细"), ("絕", "绝"), ("絲", "丝"), ("緊", "紧"), ("緒", "绪"),
    ("練", "练"), ("編", "编"), ("緩", "缓"), ("締", "缔"), ("緣", "缘"), ("縮", "缩"),
    ("縱", "纵"), ("繞", "绕"), ("繪", "绘"), ("繼", "继"), ("纖", "纤"), ("纜", "缆"),
    ("羅", "罗"), ("義", "义"), ("習", "习"), ("脫", "脱"), ("臨", "临"), ("艱", "艰"),
    ("榮", "荣"), ("葉", "叶"), ("蓋", "盖"), ("藝", "艺"), ("虛", "虚"), ("虧", "亏"),
    ("術", "术"), ("製", "制"), ("覽", "览"), ("覺", "觉"), ("觀", "观"), ("觸", "触"),
    ("誤", "误"), ("謀", "谋"), ("謂", "谓"), ("豎", "竖"), ("輕", "轻"), ("輔", "辅"),
    ("輝", "辉"), ("辭", "辞"), ("邊", "边"), ("遠", "远"), ("適", "适"), ("選", "选"),
    ("遺", "遗"), ("邁", "迈"), ("這", "这"), ("連", "连"), ("鄰", "邻"), ("錢", "钱"),
    ("錯", "错"), ("鍵", "键"), ("鏡", "镜"), ("鐘", "钟"), ("鑄", "铸"), ("鑑", "鉴"),
    ("鑒", "鉴"), ("鑽", "钻"), ("閉", "闭"), ("閒", "闲"), ("聞", "闻"), ("閣", "阁"),
    ("閱", "阅"), ("闊", "阔"), ("闡", "阐"), ("階", "阶"), ("陽", "阳"), ("陰", "阴"),
    ("陣", "阵"), ("陳", "陈"), ("陸", "陆"), ("隨", "随"), ("隱", "隐"), ("雜", "杂"),
    ("難", "难"), ("靜", "静"), ("響", "响"), ("頂", "顶"), ("順", "顺"), ("須", "须"),
    ("顧", "顾"), ("風", "风"), ("馬", "马"), ("駐", "驻"), ("駕", "驾"), ("驅", "驱"),
    ("鬥", "斗"), ("鮮", "鲜"), ("黨", "党"), ("齊", "齐"), ("齡", "龄"), ("龐", "庞"),
    ("個", "个"),
)
_FINANCE_TRAD_TO_SIMP_TABLE = str.maketrans(dict(_FINANCE_TRAD_TO_SIMP_PAIRS))


def to_simplified_finance(value: str) -> str:
    """轻量零依赖金融繁转简转换器（供规范化台账写入与 TIER2 简繁折叠比对）。"""
    if not value:
        return value
    return value.translate(_FINANCE_TRAD_TO_SIMP_TABLE)
_CHINESE_NUM_CHARS = set("零〇一二三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟萬億两")
_CHINESE_AMOUNT_RE = re.compile(
    r"^(?P<int_part>[零〇一二三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟萬億两]+)?"
    r"(?:(?:元|圆)(?:整|正)?)?"
    r"(?:零)?(?:(?P<jiao>[零〇一二三四五六七八九壹贰叁肆伍陆柒捌玖])角)?"
    r"(?:零)?(?:(?P<fen>[零〇一二三四五六七八九壹贰叁肆伍陆柒捌玖])分)?"
    r"(?:整|正)?$"
)
_CHINESE_DIGIT_MAP: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "壹": 1,
    "贰": 2,
    "叁": 3,
    "肆": 4,
    "伍": 5,
    "陆": 6,
    "柒": 7,
    "捌": 8,
    "玖": 9,
}

_DATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?$"),
    re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$"),
    re.compile(r"^(\d{4})(\d{2})(\d{2})$"),
)

_PERIOD_DATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(\d{4})年(\d{1,2})月(\d{1,2})[日号]?$"),
    re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$"),
)

_PERIOD_END_DATE_MAP: dict[tuple[int, int], str] = {
    (12, 31): "FY",
    (6, 30): "H1",
    (3, 31): "Q1",
    (9, 30): "Q3",
}

_CN_PERCENT_RE = re.compile(
    r"^百分之([零〇一二三四五六七八九十百千壹贰叁肆伍陆柒捌玖拾佰仟点\.0-9]+)$"
)
_PCT_NUMERIC_RE = re.compile(r"^(?P<sign>[+-]?)(?P<num>\d+(?:\.\d+)?)\s*%$")
_PLAIN_DECIMAL_RE = re.compile(r"^(?P<sign>[+-]?)(?P<num>\d+(?:\.\d+)?)$")

_QUARTER_MAP: dict[str, str] = {
    "1": "Q1",
    "一": "Q1",
    "壹": "Q1",
    "2": "Q2",
    "二": "Q2",
    "贰": "Q2",
    "3": "Q3",
    "三": "Q3",
    "叁": "Q3",
    "4": "Q4",
    "四": "Q4",
    "肆": "Q4",
}

_TWO_DECIMALS = Decimal("0.01")
_FOUR_DECIMALS = Decimal("0.0001")


def strip_whitespace(value: str) -> str:
    """去除首尾空白并将内部连续空白折叠为单个空格。"""
    return _WHITESPACE_RE.sub(" ", value).strip()


def normalize_cn_brackets(value: str) -> str:
    """将半角圆括号统一为中文全角括号，保持企业名称与条款表述一致。"""
    return value.replace("(", "（").replace(")", "）")


_BLANK_PLACEHOLDER_RE = re.compile(r"^[_＿\-—=~·/\\|\s（）()\[\]【】]+$")
_GENERIC_PARTY_ROLE_LABELS = frozenset(
    {
        "甲方",
        "乙方",
        "丙方",
        "丁方",
        "出卖人",
        "买受人",
        "采购方",
        "采购人",
        "供应方",
        "供应商",
        "委托方",
        "受托方",
        "发包方",
        "发包人",
        "承包方",
        "承包人",
        "消费者",
        "服务方",
        "空白",
        "待填",
        "待填写",
        "未填写",
        "无",
    }
)
_TEMPLATE_PARTY_ROLE_RE = re.compile(
    r"^(?:[^\s:：]{1,16}[（(](?:以下)?简称[甲乙丙丁]方[)）]|"
    r"[甲乙丙丁]方[（(][^）)]{1,16}[)）])$"
)


_GENERIC_FINANCIAL_ENTITY_BASES = frozenset(
    {
        "本集团",
        "本公司",
        "本行",
        "集团",
        "公司",
        "银行",
        "合并",
        "母公司",
        "单体",
        "发行人",
        "上市公司",
        "报告主体",
    }
)
_ENTITY_SCOPE_SUFFIX_RE = re.compile(
    r"([（(]\s*(?:合并|合併|母公司|单体|單體|公司口径|公司口徑|本行|集团|集團)\s*[)）])\s*$"
)
_LEGAL_ENTITY_LABELED_RE = re.compile(
    r"(?:公司中文名称|中文名称|公司全称|公司名称|发行人名称|报告主体)\s*[:：|]\s*"
    r"([\u4e00-\u9fffA-Za-z（）()]{2,36}?"
    r"(?:银行股份有限公司|集团股份有限公司|股份有限公司|有限责任公司|集团有限公司|有限公司))"
)
_LEGAL_ENTITY_GENERAL_RE = re.compile(
    r"([\u4e00-\u9fff]{2,26}"
    r"(?:银行股份有限公司|集团股份有限公司|股份有限公司|有限责任公司|集团有限公司))"
)
_THIRD_PARTY_ENTITY_HINT_RE = re.compile(
    r"会计师事务所|律师事务所|审计|评估|证券股份有限公司|保荐|资产管理|基金|评级"
)
_FILENAME_CLEAN_PREFIX_RE = re.compile(r"^\d+\s*[-_.\s]+\s*")
_FILENAME_REPORT_TAIL_RE = re.compile(
    r"(?:(?:19|20)\d{2}\s*年?|(?:H股|A股|港股|年度报告|年报|半年度报告|半年报|"
    r"一季报|三季报|季报|财务报告|财报|业绩公告|摘要|报告)).*$",
    re.IGNORECASE,
)


def extract_entity_scope_suffix(value: str | None) -> str:
    """提取实体名末尾的口径括号（如（合并）/（母公司）/（单体）），统一为简体全角括号。"""
    if not value:
        return ""
    norm = normalize_cn_brackets(to_simplified_finance(strip_whitespace(value)))
    m = _ENTITY_SCOPE_SUFFIX_RE.search(norm)
    return re.sub(r"\s+", "", m.group(1)) if m else ""


def is_generic_financial_entity(value: str | None) -> bool:
    """判断财报 entity_name 是否命中泛称代词黑名单（本集团/本公司/本行等）。"""
    if not value:
        return True
    norm = normalize_cn_brackets(to_simplified_finance(strip_whitespace(value)))
    base = _ENTITY_SCOPE_SUFFIX_RE.sub("", norm).strip()
    compact = re.sub(r"\s+", "", base)
    return (not compact) or (compact in _GENERIC_FINANCIAL_ENTITY_BASES)


def reject_generic_financial_entity(value: str) -> str:
    """拦截未成功回填法定主体名的泛称实体（如本集团/本公司/本行），路由至 TIER1 复核。"""
    text = strip_whitespace(value)
    if is_generic_financial_entity(text):
        raise ValueError(
            f"检测到泛称报告主体“{text}”，禁止以本集团/本公司/本行等代称直接入库"
        )
    return text


def infer_document_legal_entity(file_name: str, chunks: list[object]) -> str | None:
    """
    当 LLM 将财报 entity_name 抽为“本集团/本公司/本行”等泛称时，
    确定性尝试从前 3 页法定全称或文件名提取公司法定名称用于自动回填。
    """
    # 1. 从文件名提取候选公司关键词（用于偏好匹配与兜底）
    stem = re.sub(r"\.[^.]+$", "", (file_name or "").strip())
    stem = to_simplified_finance(stem)
    stem = _FILENAME_CLEAN_PREFIX_RE.sub("", stem)
    stem = _FILENAME_REPORT_TAIL_RE.sub("", stem)
    stem = re.sub(r"[\s_\-()（）]+", "", stem)
    file_hint = (
        stem
        if (
            len(stem) >= 2
            and re.search(r"[\u4e00-\u9fff]{2,}", stem)
            and not is_generic_financial_entity(stem)
            and stem not in {"年报", "财报", "报告", "财务报表", "合并报表", "测试", "样本"}
        )
        else None
    )

    # 2. 扫描前 3 页切片查找法定全称
    front_texts: list[str] = []
    for ch in chunks:
        page_num = getattr(ch, "page_num", 999)
        content = getattr(ch, "content", "")
        if isinstance(page_num, int) and page_num <= 3 and isinstance(content, str) and content:
            front_texts.append(normalize_cn_brackets(to_simplified_finance(content)))

    front_blob = "\n".join(front_texts)
    if front_blob:
        # 2a. 优先匹配显式“公司中文名称/公司名称”栏位
        for m in _LEGAL_ENTITY_LABELED_RE.finditer(front_blob):
            cand = re.sub(r"\s+", "", m.group(1))
            if (
                cand
                and not is_generic_financial_entity(cand)
                and not _THIRD_PARTY_ENTITY_HINT_RE.search(cand)
            ):
                return cand

        # 2b. 扫描前 3 页全部公司法定名称，优先命中文件名关键词者
        candidates: list[str] = []
        for m in _LEGAL_ENTITY_GENERAL_RE.finditer(front_blob):
            cand = re.sub(r"\s+", "", m.group(1))
            if (
                cand
                and not is_generic_financial_entity(cand)
                and not _THIRD_PARTY_ENTITY_HINT_RE.search(cand)
                and cand not in candidates
            ):
                candidates.append(cand)
        if candidates:
            if file_hint:
                for cand in candidates:
                    if file_hint in cand:
                        return cand
            return candidates[0]

    return file_hint


def reject_blank_template_label(value: str) -> str:
    """
    拦截空白示范合同模板中仅提取到角色栏位标签/下划线占位符的伪主体名称
    （如“消费者（以下简称甲方）：”、“甲方（买受人）”、“______”），触发 TIER1 人工复核。
    """
    text = strip_whitespace(value)
    if not text:
        raise ValueError("合同主体名称为空")
    if text.endswith((":", "：")):
        raise ValueError(f"检测到以冒号结尾的空白模板栏位标签，缺少实际主体名称：{text}")
    if _BLANK_PLACEHOLDER_RE.fullmatch(text):
        raise ValueError(f"检测到空白占位符，缺少实际主体名称：{text}")
    compact = re.sub(r"\s+", "", text)
    if compact in _GENERIC_PARTY_ROLE_LABELS or _TEMPLATE_PARTY_ROLE_RE.fullmatch(compact):
        raise ValueError(f"检测到空白示范合同角色标签，缺少实际主体名称：{text}")
    return text


def to_upper_ascii(value: str) -> str:
    """去除内部空格并将 ASCII 字母转为大写（用于合同编号等）。"""
    return re.sub(r"\s+", "", value).upper()


def reject_incomplete_contract_no(value: str) -> str:
    """拒绝空白合同范本中未填写完整的编号前缀（如“ZCB2024-”），防止脏编号落入台账。"""
    cleaned = strip_whitespace(value)
    if not cleaned:
        raise ValueError("合同编号为空")
    if cleaned.endswith(("-", "_", "/", "—")):
        raise ValueError(f"合同编号不完整（疑似空白范本前缀）：{value}")
    return cleaned


def _parse_chinese_integer_to_decimal(text: str) -> Decimal:
    """借助 cn2an 将中文大写/小写整数安全转为精确 Decimal（严禁使用 float）。"""
    normalized = text.replace("〇", "零").replace("萬", "万").replace("億", "亿")
    if not normalized or not all(ch in _CHINESE_NUM_CHARS for ch in normalized):
        raise ValueError(f"无法解析中文金额整数部分：{text}")
    try:
        converted = cn2an.cn2an(normalized, "smart")
    except Exception as exc:
        raise ValueError(f"中文数字解析失败：{text}") from exc
    if isinstance(converted, int):
        return Decimal(converted)
    # 若返回小数，先通过精确字符串转换
    try:
        return Decimal(str(converted))
    except InvalidOperation as exc:
        raise ValueError(f"中文数字转换 Decimal 失败：{text}") from exc


def _parse_amount_to_decimal(
    raw: str,
    *,
    allow_negative: bool,
    quantize_exp: Decimal,
) -> Decimal:
    text = strip_whitespace(raw)
    if not text:
        raise ValueError("金额文本为空")

    # 会计括号表示负数，例如 (1,234.56) 或 （1,234.56）
    is_accounting_neg = False
    if (text.startswith("(") and text.endswith(")")) or (
        text.startswith("（") and text.endswith("）")
    ):
        is_accounting_neg = True
        text = text[1:-1].strip()

    # 剥离币种前缀与常见装饰词
    text = re.sub(r"^(?:大写|小写|计|合计|总计)[:：]?\s*", "", text)
    text = _CURRENCY_PREFIX_RE.sub("", text).strip()
    if not text:
        raise ValueError(f"无法解析金额：{raw}")

    # 严禁多个符号或非法负号（如 --100, +-50, 100-50）
    if re.search(r"[+-]{2,}", text):
        raise ValueError(f"金额包含非法符号：{raw}")

    if is_accounting_neg:
        if text.startswith(("+", "-")):
            raise ValueError(f"金额符号重复冲突：{raw}")
        text = f"-{text}"

    # 1. 尝试阿拉伯数字（支持千分位 + 万元/亿元换算）
    num_match = _NUMERIC_AMOUNT_RE.match(text)
    if num_match:
        sign = num_match.group("sign")
        if sign == "-" and not allow_negative:
            raise ValueError(f"金额不允许为负数：{raw}")
        num_str = num_match.group("num").replace(",", "")
        try:
            amount = Decimal(num_str)
        except InvalidOperation as exc:
            raise ValueError(f"无法解析数字金额：{raw}") from exc

        scale = (num_match.group("scale") or "").strip()
        if scale in {"亿", "亿元", "億", "億元"}:
            amount *= Decimal("100000000")
        elif scale in {"百万", "百万元", "百萬", "百萬元"}:
            amount *= Decimal("1000000")
        elif scale in {"万", "万元", "萬", "萬元"}:
            amount *= Decimal("10000")
        elif scale in {"千", "千元"}:
            amount *= Decimal("1000")

        if sign == "-":
            amount = -amount
        return amount.quantize(quantize_exp, rounding=ROUND_HALF_UP)

    # 2. 尝试中文大写/小写金额（如 人民币壹佰贰拾捌万伍仟元整、壹佰元伍角叁分）
    cn_sign = Decimal("1")
    cn_text = re.sub(r"\s+", "", text)
    if cn_text.startswith(("负", "-")):
        if not allow_negative:
            raise ValueError(f"金额不允许为负数：{raw}")
        cn_sign = Decimal("-1")
        cn_text = cn_text[1:]

    # 去掉“万元整”里的特殊组合：例如 “壹佰贰拾捌万伍仟元整” -> 正常进正则；
    # 若为 “伍佰万元整” -> int_part="伍佰万"，也能正常进正则
    cn_match = _CHINESE_AMOUNT_RE.match(cn_text)
    if cn_match and (
        cn_match.group("int_part") or cn_match.group("jiao") or cn_match.group("fen")
    ):
        total = Decimal("0")
        int_part = cn_match.group("int_part")
        if int_part:
            total += _parse_chinese_integer_to_decimal(int_part)
        jiao = cn_match.group("jiao")
        if jiao:
            total += Decimal(_CHINESE_DIGIT_MAP[jiao]) * Decimal("0.1")
        fen = cn_match.group("fen")
        if fen:
            total += Decimal(_CHINESE_DIGIT_MAP[fen]) * Decimal("0.01")
        total *= cn_sign
        return total.quantize(quantize_exp, rounding=ROUND_HALF_UP)

    raise ValueError(f"无法解析金额文本：{raw}")


def parse_cn_or_numeric_amount(value: str) -> str:
    """
    合同金额纯函数清洗器：
    兼容千分位、币种符号、万/亿单位换算与中文大写金额，输出精确到 0.01 元的 Decimal 字符串。
    严禁负数、非法负号或乱码。
    """
    dec = _parse_amount_to_decimal(value, allow_negative=False, quantize_exp=_TWO_DECIMALS)
    return format(dec, "f")


_METRIC_PERCENT_RE = re.compile(
    r"^(?P<sign>[+-]?)\s*(?P<num>\d+(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*[%％]$"
)


def parse_metric_number(value: str) -> str:
    """
    财务报表指标数值清洗器：
    兼容千分位、负数、会计括号负数、万/亿/千换算以及百分比比率指标（如 11.16%、-3.46%），
    输出精确到 0.0001 的 Decimal 字符串。
    """
    text = strip_whitespace(value)
    if text:
        is_acct_neg = (text.startswith("(") and text.endswith(")")) or (
            text.startswith("（") and text.endswith("）")
        )
        inner = text[1:-1].strip() if is_acct_neg else text
        pct_m = _METRIC_PERCENT_RE.match(inner)
        if pct_m:
            if is_acct_neg and pct_m.group("sign"):
                raise ValueError(f"比率符号重复冲突：{value}")
            try:
                dec = Decimal(pct_m.group("num").replace(",", ""))
            except InvalidOperation as exc:
                raise ValueError(f"无法解析百分比指标：{value}") from exc
            if is_acct_neg or pct_m.group("sign") == "-":
                dec = -dec
            return format(dec.quantize(_FOUR_DECIMALS, rounding=ROUND_HALF_UP), "f")
    dec = _parse_amount_to_decimal(value, allow_negative=True, quantize_exp=_FOUR_DECIMALS)
    return format(dec, "f")


def raw_amount_has_scale_unit(raw_value: str | None) -> bool:
    """判断原始数值字符串自身是否已内嵌 万/百万/亿/千 量级后缀（含繁体），避免二次乘数放大。"""
    if not raw_value:
        return False
    return bool(re.search(r"[万萬亿億千]|百万|百萬", raw_value))


def detect_monetary_unit_multiplier(raw_unit: str | None) -> tuple[Decimal, str] | None:
    """
    识别财务报表计量单位对应的基准换算倍数（覆盖简繁 5 级量级，统一折算 CNY）。
    返回 (multiplier, normalized_unit)；若非金额型单位返回 None。
    """
    if not raw_unit:
        return None
    compact = re.sub(r"\s+", "", to_simplified_finance(raw_unit)).upper()
    if compact in {"亿元", "亿", "亿元人民币", "亿RMB", "亿CNY", "人民币亿元"}:
        return Decimal("100000000"), "CNY"
    if compact in {
        "百万元",
        "百万",
        "百万元人民币",
        "百万RMB",
        "百万CNY",
        "人民币百万元",
        "人民币百万",
    }:
        return Decimal("1000000"), "CNY"
    if compact in {"万元", "万", "万元人民币", "万RMB", "万CNY", "人民币万元"}:
        return Decimal("10000"), "CNY"
    if compact in {"千元", "千元人民币", "千RMB", "千CNY", "人民币千元"}:
        return Decimal("1000"), "CNY"
    if compact in {"元", "圆", "人民币", "人民币元", "RMB", "CNY", "¥", "￥"}:
        return Decimal("1"), "CNY"
    return None


_TABLE_UNIT_HEADER_RE = re.compile(
    r"(?:(?:计量|計量|金额|金額|货币|貨幣)?[单單]位\s*[:：]\s*(?:人民[币幣]\s*)?|"
    r"[（(]\s*(?:(?:货币|貨幣|金额|金額)?[单單]位\s*[:：]\s*)?(?:人民[币幣]\s*)?)"
    r"(亿元|億元|百万元|百萬元|万元|萬元|千元|元)(?!\s*/)"
)
_METRIC_NAME_UNIT_SUFFIX_RE = re.compile(
    r"[（(]\s*(?:人民[币幣]\s*)?(亿元|億元|百万元|百萬元|万元|萬元|千元)\s*[)）]"
)


def detect_table_context_monetary_unit(text: str | None) -> tuple[Decimal, str] | None:
    """
    从表格表头、紧邻短表头块或指标名称中确定性识别唯一显式金额量级单位（兼容简繁体）。
    返回 (multiplier, raw_unit_label)，如 (Decimal('1000000'), '百万元')；
    若文本同时出现互相冲突的显式单位（如同时含“单位：元”和“单位：万元”）则返回 None。
    """
    if not text:
        return None
    found_labels: set[str] = set()
    for m in _TABLE_UNIT_HEADER_RE.finditer(text):
        found_labels.add(to_simplified_finance(m.group(1)))
    for m in _METRIC_NAME_UNIT_SUFFIX_RE.finditer(text):
        found_labels.add(to_simplified_finance(m.group(1)))
    if len(found_labels) != 1:
        return None
    label = next(iter(found_labels))
    mult_info = detect_monetary_unit_multiplier(label)
    if mult_info is None:
        return None
    return mult_info[0], label


_DOC_HALF_YEAR_RE = re.compile(r"(20\d{2})\s*年?\s*(?:半年度报告|半年报|半年度|中报|中期报告|H1)")
_DOC_QUARTER_RE = re.compile(
    r"(20\d{2})\s*年?\s*(?:第?([1-4一二三四])季(?:度|报)|[-_]?Q([1-4]))",
    re.IGNORECASE,
)
_DOC_ANNUAL_RE = re.compile(r"(20\d{2})\s*年?\s*(?:年度报告|年报|年度|FY)", re.IGNORECASE)

_RELATIVE_CURRENT_PERIODS = frozenset(
    {"本报告期", "本报告期末", "报告期", "报告期末", "本期", "本期末"}
)
_RELATIVE_YTD_PERIODS = frozenset(
    {
        "年初至报告期末",
        "年初至本报告期末",
        "本年初至报告期末",
        "年初至报告期期末",
        "前三季度",
        "首三季度",
    }
)
_RELATIVE_PRIOR_FY_PERIODS = frozenset({"上年度末", "上年期末", "上年末", "上年度"})
_RELATIVE_PRIOR_SAME_PERIODS = frozenset(
    {"上年同期", "去年同期", "上期同期", "上一年同期", "上一年度同期"}
)


def infer_document_fiscal_period(file_name: str) -> str | None:
    """从财报文件名确定性推断唯一基准报告期（兼容繁简体及一季报/三季报；半年度/季度优先于年度）。"""
    compact = re.sub(r"\s+", "", to_simplified_finance(file_name or ""))
    if not compact:
        return None
    m_h1 = _DOC_HALF_YEAR_RE.search(compact)
    if m_h1:
        return f"{m_h1.group(1)}-H1"
    m_q = _DOC_QUARTER_RE.search(compact)
    if m_q:
        q_raw = m_q.group(2) or m_q.group(3)
        if q_raw and q_raw in _QUARTER_MAP:
            return f"{m_q.group(1)}-{_QUARTER_MAP[q_raw]}"
    m_fy = _DOC_ANNUAL_RE.search(compact)
    if m_fy:
        return f"{m_fy.group(1)}-FY"
    return None


_YEARLESS_QUARTER_RE = re.compile(
    r"^(?:第?([1-4一二三四壹贰叁肆])季度?|Q([1-4]))$",
    re.IGNORECASE,
)


def resolve_relative_fiscal_period(raw_period: str | None, doc_period: str | None) -> str | None:
    """
    将“本报告期/本报告期末/年初至报告期末/上年度末/上年同期”及无年份季度标签（“第一季度”..“第四季度”、“Q1”..“Q4”）
    基于文档基准报告期做确定性归一化（兼容繁体输入）。
    """
    if not raw_period or not doc_period:
        return None
    compact = re.sub(r"\s+", "", to_simplified_finance(raw_period))
    if compact in _RELATIVE_CURRENT_PERIODS:
        return doc_period
    m_year = re.match(r"^(\d{4})-(.+)$", doc_period)
    if m_year:
        year_num = int(m_year.group(1))
        period_suffix = m_year.group(2)
        if compact in _RELATIVE_YTD_PERIODS:
            if period_suffix == "Q3":
                return f"{year_num}-9M"
            if period_suffix in {"H1", "Q1", "FY"}:
                return f"{year_num}-{period_suffix}"
        if compact in _RELATIVE_PRIOR_FY_PERIODS:
            return f"{year_num - 1}-FY"
        if compact in _RELATIVE_PRIOR_SAME_PERIODS:
            return f"{year_num - 1}-{period_suffix}"
        m_q = _YEARLESS_QUARTER_RE.fullmatch(compact)
        if m_q:
            q_raw = m_q.group(1) or m_q.group(2)
            if q_raw and q_raw in _QUARTER_MAP:
                return f"{year_num}-{_QUARTER_MAP[q_raw]}"
    return None


def parse_cn_date(value: str) -> str:
    """解析常见中文与分隔符日期为标准 ISO YYYY-MM-DD，拒绝不存在的日历日期。"""
    text = strip_whitespace(value)
    if not text:
        raise ValueError("日期文本为空")

    for pattern in _DATE_PATTERNS:
        m = pattern.match(text)
        if m:
            year = int(m.group(1))
            month = int(m.group(2))
            day = int(m.group(3))
            try:
                parsed = date(year, month, day)
            except ValueError as exc:
                raise ValueError(f"非法日历日期：{value}") from exc
            return parsed.isoformat()

    raise ValueError(f"无法解析日期格式：{value}")


def parse_percentage_to_decimal(value: str) -> str:
    """
    税率/比率纯函数清洗器：
    兼容 6%、13.0%、百分之六、百分之十三、0.06 等写法，统一标准化为 4 位小数 Decimal。
    """
    text = re.sub(r"\s+", "", value)
    if not text:
        raise ValueError("税率/比率文本为空")

    pct_match = _PCT_NUMERIC_RE.match(text)
    if pct_match:
        if pct_match.group("sign") == "-":
            raise ValueError(f"税率不能为负数：{value}")
        raw_num = Decimal(pct_match.group("num"))
        dec = raw_num / Decimal("100")
        if dec < Decimal("0") or dec > Decimal("1"):
            raise ValueError(f"税率超出 [0, 1] 合法范围：{value}")
        return format(dec.quantize(_FOUR_DECIMALS, rounding=ROUND_HALF_UP), "f")

    cn_match = _CN_PERCENT_RE.match(text)
    if cn_match:
        body = cn_match.group(1).replace("〇", "零")
        if "点" in body:
            int_s, frac_s = body.split("点", 1)
            int_val = _parse_chinese_integer_to_decimal(int_s) if int_s else Decimal("0")
            frac_digits = "".join(
                str(_CHINESE_DIGIT_MAP[c]) for c in frac_s if c in _CHINESE_DIGIT_MAP
            )
            if len(frac_digits) != len(frac_s):
                raise ValueError(f"无法解析中文百分比小数部分：{value}")
            raw_num = Decimal(f"{int_val}.{frac_digits}")
        elif re.fullmatch(r"\d+(?:\.\d+)?", body):
            raw_num = Decimal(body)
        else:
            raw_num = _parse_chinese_integer_to_decimal(body)
        dec = raw_num / Decimal("100")
        if dec < Decimal("0") or dec > Decimal("1"):
            raise ValueError(f"税率超出 [0, 1] 合法范围：{value}")
        return format(dec.quantize(_FOUR_DECIMALS, rounding=ROUND_HALF_UP), "f")

    plain_match = _PLAIN_DECIMAL_RE.match(text)
    if plain_match:
        if plain_match.group("sign") == "-":
            raise ValueError(f"税率不能为负数：{value}")
        dec = Decimal(plain_match.group("num"))
        if dec < Decimal("0") or dec > Decimal("1"):
            raise ValueError(f"小数字面税率超出 [0, 1] 合法范围：{value}")
        return format(dec.quantize(_FOUR_DECIMALS, rounding=ROUND_HALF_UP), "f")

    raise ValueError(f"无法解析税率/比率：{value}")


def normalize_currency(value: str) -> str:
    text = re.sub(r"\s+", "", value).upper()
    if text in {"人民币", "RMB", "CNY", "元", "圆", "¥", "￥"}:
        return "CNY"
    if text in {"美元", "美金", "USD", "$", "US$"}:
        return "USD"
    if text in {"欧元", "EUR", "€"}:
        return "EUR"
    if text in {"港币", "港元", "HKD", "HK$"}:
        return "HKD"
    if text in {"日元", "JPY"}:
        return "JPY"
    return text


def normalize_fiscal_period(value: str) -> str:
    """
    报表周期标准化：
    - 2025年度 / 2025年报 / 2025年 / 2025-FY / FY2025 -> 2025-FY
    - 2026年第一季度 / 2026Q1 / 2026-Q1 -> 2026-Q1
    - 2025年半年度 / 2025年中报 / 2025H1 -> 2025-H1
    - 资产负债表期末时点日期（仅允许标准季末/半年度末/年末合法日历日期）：
      YYYY年12月31日 -> YYYY-FY, YYYY年6月30日 -> YYYY-H1,
      YYYY年3月31日 -> YYYY-Q1, YYYY年9月30日 -> YYYY-Q3（兼容 - / .）
    - 2026年03月 / 2026-03 -> 2026-03
    """
    text = re.sub(r"\s+", "", to_simplified_finance(value)).upper()
    if not text:
        raise ValueError("会计期间为空")

    # 资产负债表期末时点日期（先校验合法日历日期，且仅放行标准季末/半年度末/年末）
    for period_date_pat in _PERIOD_DATE_PATTERNS:
        dm = period_date_pat.fullmatch(text)
        if dm:
            year = int(dm.group(1))
            month = int(dm.group(2))
            day = int(dm.group(3))
            try:
                date(year, month, day)
            except ValueError as exc:
                raise ValueError(f"非法会计期间日期：{value}") from exc
            period_suffix = _PERIOD_END_DATE_MAP.get((month, day))
            if period_suffix is None:
                raise ValueError(f"非季末/半年度末/年末普通日期不能作为会计期间：{value}")
            return f"{year}-{period_suffix}"

    # 前三季度 / 9M（含 2025年前三季度、2025年1-9月、2025-9M、2025Q1-Q3、截至2025年9月30日止九个月）
    ytd9 = re.fullmatch(
        r"(?:(\d{4})(?:年前三季度|年首三季度|年1[-~至到]9月|年截至9月30日止九个月|[-_/]?9M|[-_/]?Q1[-~_]Q3)"
        r"|截至(\d{4})年9月30日止九个月)",
        text,
    )
    if ytd9:
        year = ytd9.group(1) or ytd9.group(2)
        return f"{year}-9M"

    # 季度：2026年第一季度 / 2026年1季度 / 2026Q1 / 2026-Q1
    q_cn = re.fullmatch(r"(\d{4})年?第?([1-4一二三四壹贰叁肆])季度?", text)
    if q_cn:
        return f"{q_cn.group(1)}-{_QUARTER_MAP[q_cn.group(2)]}"
    q_en = re.fullmatch(r"(\d{4})[-_/]?Q([1-4])", text)
    if q_en:
        return f"{q_en.group(1)}-Q{q_en.group(2)}"

    # 半年度（含半年度末/上半年末/年中报末）
    h1 = re.fullmatch(
        r"(\d{4})(?:年半年度末|年半年度|年中报末|年中报|年上半年末|年上半年|年中期|上半年末|上半年|半年度末|半年度|[-_/]?H1)",
        text,
    )
    if h1:
        return f"{h1.group(1)}-H1"
    h2 = re.fullmatch(r"(\d{4})(?:年下半年|下半年|[-_/]?H2)", text)
    if h2:
        return f"{h2.group(1)}-H2"

    # 月度
    m_match = re.fullmatch(r"(\d{4})(?:年|[-/.])(\d{1,2})月?", text)
    if m_match:
        month = int(m_match.group(2))
        if 1 <= month <= 12:
            return f"{m_match.group(1)}-{month:02d}"
        raise ValueError(f"非法月份期间：{value}")

    # 年度（含资产负债表常见“YYYY年末/年底/年期末”）
    fy = re.fullmatch(
        r"(?:(\d{4})(?:年年度|年度|年报|年末|年底|年期末|年|[-_/]?FY)|FY[-_/]?(\d{4}))",
        text,
    )
    if fy:
        year = fy.group(1) or fy.group(2)
        return f"{year}-FY"

    raise ValueError(f"无法解析会计期间：{value}")


def normalize_metric_unit(value: str) -> str:
    """报表计量单位归一化：人民币金额型单位统一映射为基准单位 CNY。"""
    text = strip_whitespace(value)
    if not text:
        return "CNY"
    monetary = detect_monetary_unit_multiplier(text)
    if monetary is not None:
        return monetary[1]

    compact = re.sub(r"\s+", "", text)
    if compact in {"%", "％", "百分比", "百分点"}:
        return "%"
    if compact in {"元/股", "人民币元/股"}:
        return "CNY/SHARE"
    if compact in {"股", "万股"}:
        return "SHARES"
    if compact in {"人", "名"}:
        return "HEADCOUNT"
    return compact.upper()


CLEANER_REGISTRY: dict[str, CleanerFunc] = {
    "strip_whitespace": strip_whitespace,
    "normalize_cn_brackets": normalize_cn_brackets,
    "to_simplified_finance": to_simplified_finance,
    "reject_blank_template_label": reject_blank_template_label,
    "reject_incomplete_contract_no": reject_incomplete_contract_no,
    "reject_generic_financial_entity": reject_generic_financial_entity,
    "to_upper_ascii": to_upper_ascii,
    "parse_cn_or_numeric_amount": parse_cn_or_numeric_amount,
    "parse_metric_number": parse_metric_number,
    "parse_cn_date": parse_cn_date,
    "parse_percentage_to_decimal": parse_percentage_to_decimal,
    "normalize_currency": normalize_currency,
    "normalize_fiscal_period": normalize_fiscal_period,
    "normalize_metric_unit": normalize_metric_unit,
}


def get_cleaner(name: str) -> CleanerFunc:
    func = CLEANER_REGISTRY.get(name)
    if func is None:
        raise KeyError(f"未注册的清洗器：{name}")
    return func
