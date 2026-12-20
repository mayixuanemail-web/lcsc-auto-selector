"""立创商城元器件检索、封装别名展开、参数范围表达式构建与阶梯价解析模块。"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any

from lcsc_mcp.coupons import BrandCouponIndex
from lcsc_mcp.models import (
    CatalogParameter,
    ComponentCandidate,
    PriceTier,
    normalize_brand_tokens,
)

# 常见元器件品类关键词到立创 catalogId 的快捷兜底映射（当全文检索遇到纯泛词或复杂组合词时兜底）
COMMON_CATEGORY_HINTS: tuple[tuple[tuple[str, ...], int], ...] = (
    (("内置ic", "幻彩灯珠", "幻彩led", "ws2812", "sk6812"), 13484),
    (("rgb灯珠", "rgb led", "全彩灯珠"), 13483),
    (("mosfet", "mos管", "场效应管", "n沟道", "p沟道"), 381),
    (("wifi模块", "wi-fi模块"), 939),
    (("蓝牙模块", "ble模块"), 11225),
    (("射频模块",), 941),
    (("贴片电阻",), 439),
    (("贴片电容", "mlcc"), 313),
    (("线性稳压器", "ldo"), 347),
    (("三极管", "bjt"), 326),
    (("功率电感",), 544),
    (("贴片电感",), 337),
)

_PRODUCT_CODE_RE = re.compile(r"\bC\d{4,12}\b", re.IGNORECASE)
_DFN_DIM_RE = re.compile(
    r"^(?:P?DFN|SON|WSON|LFPAK|PPAK|QFN)[-_]*(\d+(?:\.\d+)?)\s*[X\*×]\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_DFN_4DIGIT_RE = re.compile(r"^(?:P?DFN|DFN|LFPAK)(\d{2})(\d{2})\b", re.IGNORECASE)
_SMD_DIM_RE = re.compile(
    r"(?:^|[,(\s-])(\d+(?:\.\d+)?)\s*[xX\*×]\s*(\d+(?:\.\d+)?)(?:\s*[xX\*×]\s*\d+(?:\.\d+)?)?\s*(?:mm)?(?=$|[\s,)\-]|$)",
    re.IGNORECASE,
)
_SMD_4DIGIT_RE = re.compile(
    r"^(?:SMD|PLCC)[-_]?(\d{2})(\d{2})(?:[-_]\d+P?|\b)",
    re.IGNORECASE,
)
_BARE_METRIC_4DIGIT_RE = re.compile(r"^(\d{2})(\d{2})$")
_MM_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*mm", re.IGNORECASE)

# 常见被动器件 / 一体成型电感 / LED 英制 4 位代码及对应物理尺寸 (mm)
_IMPERIAL_CHIP_DIMS_MM: dict[str, tuple[float, float]] = {
    "01005": (0.4, 0.2),
    "0201": (0.6, 0.3),
    "0402": (1.0, 0.5),
    "0603": (1.6, 0.8),
    "0805": (2.0, 1.25),
    "0806": (2.0, 1.6),
    "0807": (2.0, 1.8),
    "1008": (2.5, 2.0),
    "1206": (3.2, 1.6),
    "1210": (3.2, 2.5),
    "1812": (4.5, 3.2),
    "2010": (5.0, 2.5),
    "2512": (6.3, 3.2),
}

# 常见公制封装码（含 6 位电感尺寸码前缀如 201610/252012）到英制码及物理尺寸 (mm) 的映射
_METRIC_TO_IMPERIAL_CHIP: dict[str, tuple[str, tuple[float, float]]] = {
    "1005": ("0402", (1.0, 0.5)),
    "1608": ("0603", (1.6, 0.8)),
    "2012": ("0805", (2.0, 1.25)),
    "2016": ("0806", (2.0, 1.6)),
    "2520": ("1008", (2.5, 2.0)),
    "3216": ("1206", (3.2, 1.6)),
    "3225": ("1210", (3.2, 2.5)),
    "4532": ("1812", (4.5, 3.2)),
}

_IMPERIAL_TO_METRIC_CHIP: dict[str, str] = {
    imp: met for met, (imp, _) in _METRIC_TO_IMPERIAL_CHIP.items()
}

# 常见中文工程参数简写到立创标准参数名片段的别名提示
_PARAM_NAME_ALIASES: dict[str, tuple[str, ...]] = {
    "耐压": ("漏源电压", "集射极击穿电压", "反向耐压", "额定电压"),
    "vdss": ("漏源电压",),
    "vds": ("漏源电压",),
    "电流": ("连续漏极电流", "额定电流", "输出电流", "集电极电流"),
    "id": ("连续漏极电流",),
    "内阻": ("导通电阻",),
    "rdson": ("导通电阻",),
    "rds(on)": ("导通电阻",),
    "沟道": ("类型",),
    "阈值电压": ("阈值电压",),
    "vgs(th)": ("阈值电压",),
    "栅极电荷": ("栅极电荷量",),
    "qg": ("栅极电荷量",),
}


def extract_product_codes(text: str) -> list[str]:
    """检测输入关键词是否直接是一组立创 C 编号（如 'C369599 C5807887'）。"""
    codes = [m.upper() for m in _PRODUCT_CODE_RE.findall(text or "")]
    if not codes:
        return []
    # 仅当去除 C 编号和分隔符后没有其他有效检索词时，才视为纯编号查询
    stripped = _PRODUCT_CODE_RE.sub("", text or "")
    stripped = re.sub(r"[\s,;，；、|/]+", "", stripped)
    return list(dict.fromkeys(codes)) if not stripped else []


def resolve_priority_catalog_hint(keyword: str) -> tuple[int, str] | None:
    """识别立创全文搜索容易路由偏差的高置信度细分品类（如含“灯珠”或“内置IC RGB LED”时易误归入 528 普通发光二极管）。"""
    low = (keyword or "").strip().lower()
    if not low:
        return None
    compact = re.sub(r"[\s_\-/+,，、;；|()（）的]+", "", low)
    if not compact:
        return None

    # 排除明确寻找驱动芯片/控制器/灯带/模组的查询
    if any(ex in compact for ex in ("驱动", "控制器", "灯带", "灯条", "模组", "模块")):
        return None

    has_builtin_ic = "内置ic" in compact
    has_led_or_rgb = any(
        tok in compact for tok in ("rgb", "led", "灯珠", "全彩", "幻彩", "三色", "发光二极管")
    )
    if (has_builtin_ic and has_led_or_rgb) or any(
        tok in compact
        for tok in (
            "幻彩灯珠",
            "幻彩rgb",
            "幻彩led",
            "可寻址rgb",
            "可寻址led",
            "可编程rgb",
            "ws2812",
            "ws2813",
            "ws2815",
            "ws2816",
            "sk6812",
            "sk6805",
            "apa102",
        )
    ):
        return (13484, "RGB LED(内置IC)")

    if any(tok in compact for tok in ("rgb灯珠", "全彩灯珠", "全彩led")):
        return (13483, "RGB LED")

    return None


def infer_fallback_catalog_id(keyword: str) -> int | None:
    """从关键词中推断常见元器件大类 ID（仅作为搜索接口未返回 groupCatalog 时的兜底）。"""
    priority = resolve_priority_catalog_hint(keyword)
    if priority is not None:
        return priority[0]
    low = (keyword or "").lower()
    for aliases, cid in COMMON_CATEGORY_HINTS:
        if any(a in low for a in aliases):
            return cid
    return None


def rank_search_catalogs(
    keyword: str,
    group_catalogs: list[dict[str, Any]] | None,
    product_list: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """结合立创相关性商品列表与类目名称匹配度对搜索聚合分类排序，避免盲取 SKU 数量最多的无关类目。

    典型案例：搜索“蓝牙”或“无线模块”时，立创 `groupCatalog[0]` 往往是 SKU 基数庞大的 `337 贴片电感`，
    而立创相关性排序最前的 `productList` 实际是 `11225 蓝牙模块` 或 `11223 LoRa模块` / `941 射频模块`。
    """
    kw_raw = (keyword or "").strip().lower()
    kw_compact = re.sub(r"[\s_\-/+,，、;；|]+", "", kw_raw)
    # 拆出有意义的英文/数字词和中文词段（同时提取“模块/芯片/电感/电容/电阻/开发板/天线”等核心后缀）
    kw_tokens = [
        t
        for t in re.split(r"[\s_\-/+,，、;；|或者和与]+", kw_raw)
        if len(t) >= 2
    ]
    core_suffixes = ("模块", "芯片", "电感", "电容", "电阻", "开发板", "天线", "传感器", "连接器", "二极管", "三极管")
    kw_suffixes = [s for s in core_suffixes if s in kw_compact]

    # 汇总所有候选类目（来自 groupCatalog 与 productList）
    candidates: dict[int, dict[str, Any]] = {}
    for item in group_catalogs or []:
        cid_str = str(item.get("value") or "").strip()
        if not cid_str.isdigit():
            continue
        cid = int(cid_str)
        candidates[cid] = {
            "catalog_id": cid,
            "catalog_name": str(item.get("label") or "").strip(),
            "in_stock_count": max(0, int(item.get("count") or 0)),
        }

    # 统计立创相关性前排商品的类目分布（越靠前权重越高）
    plist_score: dict[int, float] = defaultdict(float)
    for idx, prod in enumerate((product_list or [])[:12]):
        cid_raw = prod.get("catalogId")
        if cid_raw is None or not str(cid_raw).isdigit():
            continue
        cid = int(cid_raw)
        if cid not in candidates:
            candidates[cid] = {
                "catalog_id": cid,
                "catalog_name": str(prod.get("catalogName") or "").strip(),
                "in_stock_count": 0,
            }
        # 首条商品权重最高，递减累加
        plist_score[cid] += 45.0 / (1.0 + 0.45 * idx)

    if not candidates:
        return []

    scored: list[tuple[float, dict[str, Any]]] = []
    for cid, info in candidates.items():
        name_low = info["catalog_name"].lower()
        name_compact = re.sub(r"[\s_\-/()（）]+", "", name_low)
        score = plist_score.get(cid, 0.0)

        if kw_compact and name_compact:
            if kw_compact == name_compact:
                score += 180.0
            elif len(kw_compact) >= 2 and (kw_compact in name_compact or name_compact in kw_compact):
                score += 95.0
            else:
                for tok in kw_tokens:
                    if tok in name_low or tok in name_compact:
                        score += 55.0

            # 若用户明确要求“模块/芯片/开发板”等品类后缀，命中则加分，完全不匹配则小幅降权
            if kw_suffixes:
                if any(s in name_compact for s in kw_suffixes):
                    score += 35.0
                else:
                    score -= 20.0

        # SKU 数量仅作为温和的平局打破项（对数压缩，防止大类被动器件碾压精准类目）
        score += math.log1p(info["in_stock_count"]) * 2.0
        scored.append((score, info))

    scored.sort(key=lambda x: (-x[0], -x[1]["in_stock_count"], x[1]["catalog_id"]))
    return [info for _, info in scored]


def _extract_dfn_dims(pkg: str) -> tuple[str, str] | None:
    """识别形如 PDFN5x6、DFN5*6、DFN5060、LFPAK56 的尺寸宽x高。"""
    s = pkg.strip().upper()
    m = _DFN_DIM_RE.match(s)
    if m:
        return m.group(1), m.group(2)
    m4 = _DFN_4DIGIT_RE.match(s)
    if m4:
        # 如 5060 -> 5 x 6, 3333 -> 3.3 x 3.3
        def _fmt_2d(two: str) -> str:
            return two[0] if two[1] == "0" else f"{two[0]}.{two[1]}"

        return _fmt_2d(m4.group(1)), _fmt_2d(m4.group(2))
    if s in ("LFPAK56", "PDFN56", "DFN56"):
        return "5", "6"
    if s in ("LFPAK33", "PDFN33", "DFN33"):
        return "3.3", "3.3"
    return None


def _extract_smd_dims_mm(label: str) -> tuple[float, float] | None:
    """从 SMD,2.5x2mm / 4.1x4.1mm / SMD5050-4P / SMD2020-4P / 3535 等封装标签中提取 (长, 宽) 物理毫米尺寸。"""
    s = (label or "").strip()
    if not s:
        return None
    m = _SMD_DIM_RE.search(s)
    if m:
        try:
            w, h = float(m.group(1)), float(m.group(2))
        except ValueError:
            return None
        if 0 < w <= 100 and 0 < h <= 100:
            return (w, h)

    # 识别 LED / SMD 公制 4 位封装标签，如 SMD5050-4P (5.0x5.0mm)、SMD3535-6P (3.5x3.5mm)、SMD1615-4P (1.6x1.5mm)
    m4 = _SMD_4DIGIT_RE.match(s)
    if m4:
        code4 = m4.group(1) + m4.group(2)
        if code4 in _IMPERIAL_CHIP_DIMS_MM:
            return _IMPERIAL_CHIP_DIMS_MM[code4]
        if code4 in _METRIC_TO_IMPERIAL_CHIP:
            return _METRIC_TO_IMPERIAL_CHIP[code4][1]
        d1, d2 = int(m4.group(1)), int(m4.group(2))
        if d1 >= 10 and d2 >= 10:
            return (d1 / 10.0, d2 / 10.0)

    # 识别裸公制 4 位 LED 封装码，如 5050、3535、3528、2835、2020、1615、1515、1010、2427、4020
    # （排除已归属英制或公制被动器件映射表的 0603/0805/1206/1210/2016/2520 等编码）
    s_up = s.upper()
    if s_up not in _IMPERIAL_CHIP_DIMS_MM and s_up not in _METRIC_TO_IMPERIAL_CHIP:
        mb = _BARE_METRIC_4DIGIT_RE.match(s_up)
        if mb:
            d1, d2 = int(mb.group(1)), int(mb.group(2))
            if d1 >= 10 and d2 >= 10:
                return (d1 / 10.0, d2 / 10.0)

    return None


def _dims_match(a: tuple[float, float], b: tuple[float, float], tol: float = 0.11) -> bool:
    """判断两个 (长, 宽) 毫米尺寸是否等价（容忍 2.0 vs 2、4.0 vs 4.1 等微小标注差异）。"""
    a_s = (max(a), min(a))
    b_s = (max(b), min(b))
    return abs(a_s[0] - b_s[0]) <= tol and abs(a_s[1] - b_s[1]) <= tol


def _dims_match_for_exclusion(req_dims: tuple[float, float], lbl_dims: tuple[float, float]) -> bool:
    """排除封装时的尺寸匹配：额外兼容 5050 等大尺寸 SMD 因引脚外伸导致的 5.4x5mm 标注。"""
    if _dims_match(req_dims, lbl_dims):
        return True
    a_s = (max(req_dims), min(req_dims))
    b_s = (max(lbl_dims), min(lbl_dims))
    return a_s[1] >= 4.5 and abs(a_s[1] - b_s[1]) <= 0.15 and abs(a_s[0] - b_s[0]) <= 0.45


def _package_dims_mm(label: str) -> tuple[float, float] | None:
    """综合英制/公制被动编码与 SMD 尺寸提取任意封装标签的物理毫米尺寸。"""
    s = (label or "").strip().upper()
    if not s:
        return None
    if s in _IMPERIAL_CHIP_DIMS_MM:
        return _IMPERIAL_CHIP_DIMS_MM[s]
    if s in _METRIC_TO_IMPERIAL_CHIP:
        return _METRIC_TO_IMPERIAL_CHIP[s][1]
    return _extract_smd_dims_mm(s)


def estimate_package_footprint_mm2(label: str) -> float | None:
    """估算立创封装标签的 PCB 占板面积（mm²），用于“体积尽可能小”选型时快速发现最小封装。"""
    dims = _package_dims_mm(label)
    if dims is not None:
        return round(dims[0] * dims[1], 3)
    return None


def _resolve_chip_package_aliases(req_alnum: str) -> tuple[set[str], tuple[float, float] | None]:
    """将公制/英制被动器件及电感封装（如 2016/201612/0806/2520/252010/1008/3225/1210）解析为等价标签集与物理尺寸。"""
    aliases: set[str] = set()
    dims: tuple[float, float] | None = None

    # 支持 6 位电感封装码如 201610/201612/252010/252012/322512 或前导 0 形式 02016/02520
    code = req_alnum
    if len(code) == 5 and code.startswith("0") and code[1:] in _METRIC_TO_IMPERIAL_CHIP:
        code = code[1:]
    elif len(code) == 6 and code.isdigit() and code[:4] in _METRIC_TO_IMPERIAL_CHIP:
        code = code[:4]

    if code in _METRIC_TO_IMPERIAL_CHIP:
        imp, dims = _METRIC_TO_IMPERIAL_CHIP[code]
        aliases.update({code, imp})
    elif code in _IMPERIAL_CHIP_DIMS_MM:
        dims = _IMPERIAL_CHIP_DIMS_MM[code]
        aliases.add(code)
        if code in _IMPERIAL_TO_METRIC_CHIP:
            aliases.add(_IMPERIAL_TO_METRIC_CHIP[code])

    return aliases, dims


def expand_package_standards(
    requested_packages: list[str] | None,
    group_standards: list[dict[str, Any]] | None,
    max_expanded: int = 16,
) -> list[str]:
    """将用户输入的自然封装名（如 PDFN5x6、TO-252、SOT-23、2016、2520、4x4mm）映射为立创目录中真实存在的 standard 标签。"""
    if not requested_packages:
        return []

    clean_reqs = [p.strip() for p in requested_packages if p and p.strip()]
    if not clean_reqs:
        return []
    if not group_standards:
        return clean_reqs

    valid_stds: list[tuple[str, int]] = []
    for item in group_standards:
        label = str(item.get("label") or "").strip()
        if label:
            valid_stds.append((label, int(item.get("count") or 0)))

    if not valid_stds:
        return clean_reqs

    per_req_matches: list[list[tuple[str, int]]] = []
    for req in clean_reqs:
        req_up = req.upper()
        req_alnum = re.sub(r"[^A-Z0-9.]", "", req_up)
        if req_alnum == "DPAK":
            req_up = "TO-252"
            req_alnum = "TO252"
        elif req_alnum == "D2PAK":
            req_up = "TO-263"
            req_alnum = "TO263"

        dfn_dims = _extract_dfn_dims(req_up)
        dim_re: re.Pattern[str] | None = None
        if dfn_dims is not None:
            w_esc, h_esc = re.escape(dfn_dims[0]), re.escape(dfn_dims[1])
            # 负向断言防止 2.5x6 误匹配 5x6
            dim_re = re.compile(rf"(?<![\d.]){w_esc}\s*[X\*×]\s*{h_esc}(?![\d.])", re.IGNORECASE)

        chip_aliases, chip_dims = _resolve_chip_package_aliases(req_alnum)
        smd_req_dims = None if dfn_dims is not None else (_extract_smd_dims_mm(req_up) or chip_dims)

        matched: list[tuple[str, int]] = []
        for label, count in valid_stds:
            lbl_up = label.upper()
            lbl_alnum = re.sub(r"[^A-Z0-9.]", "", lbl_up)

            if lbl_up == req_up or lbl_alnum == req_alnum:
                matched.append((label, count))
                continue

            # 公制 <-> 英制贴片/电感封装别名匹配（如 2016 <-> 0806、2520 <-> 1008、3225 <-> 1210）
            if chip_aliases and (lbl_up in chip_aliases or lbl_alnum in chip_aliases):
                matched.append((label, count))
                continue

            # DFN / PDFN / LFPAK 尺寸族匹配（如 PDFN5x6 -> DFN-8(5x6)、DFN-5(5x6)）
            if dim_re is not None and any(
                fam in lbl_up for fam in ("DFN", "PDFN", "LFPAK", "PPAK", "SON")
            ):
                if dim_re.search(lbl_up):
                    matched.append((label, count))
                    continue
                if dfn_dims == ("5", "6") and ("5060" in lbl_up or "LFPAK56" in lbl_up):
                    matched.append((label, count))
                    continue

            # SMD 毫米尺寸匹配（如 2520 / 1008 / 2.5x2mm -> SMD,2.5x2mm；2020 -> SMD2020-4P / SMD,2x2mm；3535 -> SMD3535-4P）
            if smd_req_dims is not None and not any(
                fam in lbl_up for fam in ("DFN", "PDFN", "LFPAK", "PPAK", "SON", "QFN", "WLCSP")
            ):
                lbl_dims = _package_dims_mm(lbl_up)
                if lbl_dims is not None and _dims_match(smd_req_dims, lbl_dims):
                    matched.append((label, count))
                    continue

            # 括号或逗号尾缀别名匹配，如 SOT-23 -> SOT-23(TO-236)、插件 -> 插件,D=5mm（避免 SOT-23 误匹配 SOT-23-6）
            if lbl_up.startswith((req_up + "(", req_up + ",")):
                matched.append((label, count))
                continue

            # TO-252 等功率封装引脚尾缀匹配（TO-252-2L, TO-252-3 等）
            if req_up.startswith("TO-") and lbl_up.startswith(req_up + "-"):
                matched.append((label, count))
                continue

        matched.sort(key=lambda x: -x[1])
        if matched:
            per_req_matches.append(matched)
        else:
            per_req_matches.append([(req, 0)])

    # 轮询各请求封装的高频标签，保证每个请求封装都至少有代表项入选
    selected: list[str] = []
    seen: set[str] = set()
    round_idx = 0
    while len(selected) < max_expanded:
        added_any = False
        for bucket in per_req_matches:
            if round_idx < len(bucket):
                lbl = bucket[round_idx][0]
                if lbl not in seen:
                    seen.add(lbl)
                    selected.append(lbl)
                added_any = True
                if len(selected) >= max_expanded:
                    break
        if not added_any:
            break
        round_idx += 1

    return selected


def expand_excluded_package_standards(
    excluded_packages: list[str] | None,
    group_standards: list[dict[str, Any]] | None,
) -> set[str]:
    """将用户希望排除的封装名（如 ["5050", "插件"]）展开为立创目录中全部应排除的标准标签集合。"""
    if not excluded_packages:
        return set()
    clean_reqs = [p.strip() for p in excluded_packages if p and p.strip()]
    if not clean_reqs:
        return set()

    excluded: set[str] = {
        s.upper()
        for s in expand_package_standards(clean_reqs, group_standards, max_expanded=128)
    }
    req_dims_list = [d for req in clean_reqs if (d := _package_dims_mm(req)) is not None]
    for item in group_standards or []:
        label = str(item.get("label") or "").strip()
        if not label:
            continue
        lbl_up = label.upper()
        if lbl_up in excluded:
            continue
        lbl_dims = _package_dims_mm(lbl_up)
        if lbl_dims is not None and any(
            _dims_match_for_exclusion(rd, lbl_dims) for rd in req_dims_list
        ):
            excluded.add(lbl_up)
    return excluded


def matches_excluded_packages(
    candidate: ComponentCandidate,
    excluded_packages: list[str] | None,
    excluded_standards: set[str] | None = None,
) -> bool:
    """判断某个候选 SKU 是否命中用户的排除封装列表（覆盖具体封装标签、尺寸参数与泛型 SMD 型号兜底）。"""
    if not excluded_packages:
        return False
    clean_reqs = [p.strip() for p in excluded_packages if p and p.strip()]
    if not clean_reqs:
        return False

    pkg_raw = (candidate.package or "").strip()
    pkg_up = pkg_raw.upper()
    pkg_alnum = re.sub(r"[^A-Z0-9.]", "", pkg_up)

    if excluded_standards and pkg_up in excluded_standards:
        return True

    # 从封装标签或详情参数（长度/宽度）提取物理毫米尺寸
    cand_dims = _package_dims_mm(pkg_up)
    if cand_dims is None and candidate.specs:
        len_m = _MM_NUM_RE.search(str(candidate.specs.get("长度") or ""))
        wid_m = _MM_NUM_RE.search(str(candidate.specs.get("宽度") or ""))
        if len_m and wid_m:
            try:
                cand_dims = (float(len_m.group(1)), float(wid_m.group(1)))
            except ValueError:
                cand_dims = None

    is_generic_pkg = pkg_up in ("", "-", "SMD")
    model_and_name = f"{candidate.model} {candidate.name}".upper()

    for req in clean_reqs:
        req_up = req.upper()
        req_alnum = re.sub(r"[^A-Z0-9.]", "", req_up)
        if pkg_up == req_up or (req_alnum and pkg_alnum == req_alnum):
            return True
        if pkg_up.startswith((req_up + "(", req_up + ",")) or (
            req_up.startswith("TO-") and pkg_up.startswith(req_up + "-")
        ):
            return True

        req_dims = _package_dims_mm(req_up)
        if req_dims is not None and cand_dims is not None and _dims_match_for_exclusion(req_dims, cand_dims):
            return True

        # 当立创封装仅标注为泛词 SMD / - 时，通过型号与简称拦截显式包含被排除封装的 SKU（如 XL-5050RGBW-2812B-HM）
        if is_generic_pkg and req_alnum and len(req_alnum) >= 4:
            if req_alnum.isdigit():
                if re.search(rf"(?<!\d){re.escape(req_alnum)}(?!\d)", model_and_name):
                    return True
            elif req_up in model_and_name:
                return True

    return False


def parse_catalog_parameters(raw_param_list: list[dict[str, Any]] | None) -> list[CatalogParameter]:
    """解析立创分类接口返回的 paramList 结构化参数定义。"""
    if not raw_param_list:
        return []
    results: list[CatalogParameter] = []
    for item in raw_param_list:
        name = str(item.get("parameterName") or "").strip()
        code = str(item.get("parameterCode") or "").strip()
        if not name or not code:
            continue
        bounds = str(item.get("minNumAndMaxNum") or "").strip()
        supports_range = bool(
            item.get("parameterType") == "param_detail"
            or (bounds and bounds != "-1~-1")
            or code.endswith(("_n", "_nt"))
        )
        raw_vals = [
            str(v)
            for v in (item.get("parameterValueList") or [])
            if v not in (None, "", "-")
        ]
        results.append(
            CatalogParameter(
                name=name,
                name_en=str(item.get("parameterNameEn") or ""),
                code=code,
                unit=item.get("normUnit") or None,
                supports_range=supports_range,
                range_bounds="" if bounds == "-1~-1" else bounds,
                sample_values=raw_vals[:8],
            )
        )
    return results


def _normalize_unit_symbol(unit: str) -> str:
    """统一工程单位中的微符号（µ/μ -> u）与欧姆符号（\u2126 -> Ω）。"""
    return (unit or "").strip().replace("µ", "u").replace("μ", "u").replace("\u2126", "Ω")


def _si_prefix_scale(unit: str) -> float:
    """估算常见工程单位的 SI 前缀倍率（用于 unitConversionList 未命中时的相对 normUnit 兜底换算）。"""
    u = _normalize_unit_symbol(unit)
    if len(u) <= 1:
        return 1.0
    prefix_map = {
        "f": 1e-15,
        "p": 1e-12,
        "n": 1e-9,
        "u": 1e-6,
        "m": 1e-3,
        "k": 1e3,
        "K": 1e3,
        "M": 1e6,
        "G": 1e9,
    }
    return prefix_map.get(u[0], 1.0)


def _convert_value_with_unit(
    raw_token: str,
    unit_conversions: dict[str, float],
    norm_unit: str | None = None,
) -> str:
    """将带工程单位的数值（如 '15mΩ'、'60V'、'4.7μH'、'800Kbit/s'）转换为该参数 normUnit 下的纯数字字符串。"""
    token = raw_token.strip()
    if not token:
        return token
    m = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*([a-zA-ZμµΩ%/\u2126]*)$", token)
    if not m:
        return token
    num_val = float(m.group(1))
    unit_str = _normalize_unit_symbol(m.group(2))
    if not unit_str:
        return f"{num_val:g}"

    # 优先精确匹配，其次大小写不敏感匹配（注意区分 mΩ 与 MΩ！）
    factor = unit_conversions.get(unit_str)
    if factor is None:
        for u_key, u_fac in unit_conversions.items():
            if u_key.lower() == unit_str.lower() and u_key[0] not in ("m", "M"):
                factor = u_fac
                break
    if factor is None:
        norm_clean = _normalize_unit_symbol(norm_unit or "")
        if norm_clean and (
            unit_str == norm_clean
            or (unit_str.lower() == norm_clean.lower() and unit_str[0] not in ("m", "M"))
        ):
            factor = 1.0
        else:
            # 相对 normUnit 做国际单位制前缀换算（如 normUnit='uH' 时 4.7uH -> 4.7，470nH -> 0.47，1mH -> 1000）
            base_scale = _si_prefix_scale(norm_clean) if norm_clean else 1.0
            factor = _si_prefix_scale(unit_str) / base_scale

    converted = num_val * factor
    # 避免科学计数法如 8e-05，立创接口要求普通十进制小数格式如 0.00008
    formatted = f"{converted:.10f}".rstrip("0").rstrip(".")
    return formatted or "0"


def _match_param_def(
    query_key: str, raw_param_list: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """按参数代码、参数全名、英文名或常见工程简称匹配立创参数定义。"""
    q = query_key.strip()
    q_low = q.lower()

    for p in raw_param_list:
        if str(p.get("parameterCode") or "").strip() == q:
            return p
        if str(p.get("parameterName") or "").strip().lower() == q_low:
            return p

    alias_targets = _PARAM_NAME_ALIASES.get(q_low, (q_low,))
    for p in raw_param_list:
        pname = str(p.get("parameterName") or "").lower()
        pname_en = str(p.get("parameterNameEn") or "").lower()
        if any(t.lower() in pname or t.lower() in pname_en for t in alias_targets):
            return p
    return None


def build_param_expression(
    param_filters: dict[str, str] | None,
    raw_param_list: list[dict[str, Any]] | None,
) -> str:
    """将用户/LLM 友好的参数字典构建为立创接口的 `param` 查询表达式。

    支持：
    - 离散匹配：`{"类型": "N沟道"}` -> `"N沟道@param_31730"`
    - 区间匹配：`{"漏源电压(Vdss)": "60V~200V"}` -> `"60~200@param_11380_n#range"`
    - 单边比较：`{"漏源电压": ">=60V", "导通电阻": "<=15mΩ"}` -> 自动结合参数边界与单位换算
    """
    if not param_filters:
        return ""
    param_defs = raw_param_list or []
    clauses: list[str] = []

    for raw_k, raw_v in param_filters.items():
        val = str(raw_v or "").strip()
        if not raw_k or not val:
            continue

        pdef = _match_param_def(raw_k, param_defs)
        if pdef is None:
            if raw_k.startswith("param_"):
                if "~" in val and not val.endswith("#range"):
                    clauses.append(f"{val}@{raw_k}#range")
                else:
                    clauses.append(f"{val}@{raw_k}")
            continue

        code = str(pdef["parameterCode"])
        norm_unit = str(pdef.get("normUnit") or "") or None
        unit_map: dict[str, float] = {}
        for entry in pdef.get("unitConversionList") or []:
            s_entry = str(entry)
            if "-" in s_entry:
                u_name, u_fac_str = s_entry.split("-", 1)
                try:
                    unit_map[_normalize_unit_symbol(u_name)] = float(u_fac_str)
                except ValueError:
                    continue

        bounds_str = str(pdef.get("minNumAndMaxNum") or "-1~-1")
        b_min, b_max = "0", "999999999"
        if "~" in bounds_str and bounds_str != "-1~-1":
            b_min, b_max = bounds_str.split("~", 1)

        # 解析 >=X, >X, <=Y, <Y 或 X~Y
        ge_m = re.match(r"^>=?\s*(.+)$", val)
        le_m = re.match(r"^<=?\s*(.+)$", val)
        if ge_m:
            low_s = _convert_value_with_unit(ge_m.group(1), unit_map, norm_unit=norm_unit)
            clauses.append(f"{low_s}~{b_max}@{code}#range")
        elif le_m:
            high_s = _convert_value_with_unit(le_m.group(1), unit_map, norm_unit=norm_unit)
            low_bound = b_min if not b_min.startswith("-") else "0"
            clauses.append(f"{low_bound}~{high_s}@{code}#range")
        elif "~" in val:
            left_raw, right_raw = val.split("~", 1)
            left_s = (
                _convert_value_with_unit(left_raw, unit_map, norm_unit=norm_unit)
                if left_raw.strip()
                else b_min
            )
            right_s = (
                _convert_value_with_unit(right_raw, unit_map, norm_unit=norm_unit)
                if right_raw.strip()
                else b_max
            )
            clauses.append(f"{left_s}~{right_s}@{code}#range")
        else:
            clauses.append(f"{val}@{code}")

    return "$".join(clauses)


def parse_component_record(
    raw: dict[str, Any],
    coupon_index: BrandCouponIndex | None = None,
) -> ComponentCandidate | None:
    """将立创列表/详情接口返回的单条商品 JSON 解析为 ComponentCandidate。

    关键精度保证：
    - 立创 `list/product/list` 返回的 `priceList[].startNumber` 以 `splitRatio`（最小包装倍数）为单位，
      必须乘以 `splitRatio` 才能得到真实的“颗/个”阶梯门槛（如 splitRatio=5 时 startNumber=10 对应 50+ 颗）。
    - `productUnsealVendition == "no"`（整盘不拆售）时，起订量与步长对齐为整盘数量。
    """
    code = str(raw.get("code") or raw.get("productCode") or "").strip().upper()
    if not code:
        return None

    pid_raw = raw.get("id") or raw.get("productId")
    product_id = int(pid_raw) if isinstance(pid_raw, (int, float)) or str(pid_raw or "").isdigit() else None
    sign_id = str(raw.get("productSignId") or "").strip()
    brand_id = str(raw.get("brandId") or "").strip()
    brand_name = str(raw.get("brandName") or raw.get("productGradePlateName") or "未知品牌").strip()
    model = str(raw.get("model") or raw.get("productModel") or code).strip()
    name = str(raw.get("name") or raw.get("productName") or "").strip()

    cat_raw = raw.get("catalogId")
    catalog_id = int(cat_raw) if isinstance(cat_raw, (int, float)) or str(cat_raw or "").isdigit() else None
    catalog_name = str(raw.get("catalogName") or "").strip()
    package = str(raw.get("standard") or raw.get("encapsulationModel") or "").strip()

    split_ratio = max(1, int(raw.get("splitRatio") or raw.get("convesionRatio") or raw.get("theRatio") or 1))
    min_buy_packets = max(1, int(raw.get("minBuyNumber") or 1))
    unseal = str(raw.get("productUnsealVendition") or "yes").lower()
    pkg_num = int(raw.get("packageNumber") or raw.get("productMinEncapsulationNumber") or 0)
    min_whole = int(raw.get("minWholeNumber") or 0)

    if unseal == "no" and (pkg_num > 0 or min_whole > 0):
        step_qty = max(1, pkg_num or min_whole or split_ratio)
        min_order_qty = max(step_qty, min_whole or pkg_num)
    else:
        step_qty = split_ratio
        min_order_qty = max(step_qty, min_buy_packets * step_qty)

    gd_stock = max(0, int(raw.get("gdWarehouseStockNumber") or 0))
    js_stock = max(0, int(raw.get("jsWarehouseStockNumber") or 0))
    total_stock = int(raw.get("totalStockNumber") or raw.get("stockNumber") or 0)
    if total_stock <= 0 and (gd_stock > 0 or js_stock > 0):
        total_stock = gd_stock + js_stock
    total_stock = max(0, total_stock)

    # 解析阶梯价：startNumber 以 split_ratio 为单位，price 已是单颗人民币价格
    price_tiers: list[PriceTier] = []
    for p_item in raw.get("priceList") or []:
        raw_price = p_item.get("price") if p_item.get("price") is not None else p_item.get("productPrice")
        if raw_price is None:
            continue
        unit_price = float(raw_price)
        if unit_price <= 0:
            continue
        start_packets = max(1, int(p_item.get("startNumber") or p_item.get("spNumber") or 1))
        end_packets = int(p_item.get("endNumber") or p_item.get("epNumber") or -1)
        min_qty = start_packets * split_ratio
        max_qty = (end_packets * split_ratio + split_ratio - 1) if end_packets > 0 else None
        price_tiers.append(PriceTier(min_qty=min_qty, max_qty=max_qty, unit_price=unit_price))

    price_tiers.sort(key=lambda t: t.min_qty)

    # 从列表摘要字段提取基础电气特征（详情接口随后会进一步补充完整 param）
    specs: dict[str, str] = {}
    if isinstance(raw.get("param"), dict):
        for k, v in raw["param"].items():
            s_v = str(v).strip()
            if k and s_v and s_v != "-":
                specs[str(k).strip()] = s_v
    elif name and name != model:
        specs["摘要"] = name

    is_coupon_unavail = bool(raw.get("isCouponUnavailable"))
    is_mro = bool(raw.get("isMro"))
    matched_coupons = (
        coupon_index.match_for_product(
            brand_id=brand_id,
            brand_name=brand_name,
            catalog_id=catalog_id,
            product_code=code,
            is_mro=is_mro,
            is_coupon_unavailable=is_coupon_unavail,
        )
        if coupon_index is not None
        else []
    )

    item_url = f"https://item.szlcsc.com/{product_id}.html" if product_id else f"https://so.szlcsc.com/global.html?k={code}"
    pdf_raw = str(raw.get("pdfUrl") or "").strip()
    datasheet_url = (
        pdf_raw
        if pdf_raw.startswith("http")
        else (f"https://atta.szlcsc.com/{pdf_raw.lstrip('/')}" if pdf_raw else "")
    )

    return ComponentCandidate(
        product_code=code,
        product_id=product_id,
        product_sign_id=sign_id,
        brand_id=brand_id,
        brand_name=brand_name,
        model=model,
        name=name,
        catalog_id=catalog_id,
        catalog_name=catalog_name,
        package=package,
        stock=total_stock,
        gd_stock=gd_stock,
        js_stock=js_stock,
        min_order_qty=min_order_qty,
        step_qty=step_qty,
        is_coupon_unavailable=is_coupon_unavail,
        item_url=item_url,
        datasheet_url=datasheet_url,
        price_tiers=price_tiers,
        specs=specs,
        available_coupons=matched_coupons,
    )


def _can_reach_any_coupon_threshold(cand: ComponentCandidate) -> bool:
    """检查候选器件当前现货库存是否足以凑满至少一张匹配样品券的门槛。"""
    if not cand.available_coupons or not cand.price_tiers:
        return False
    if cand.stock <= 0:
        return False
    # 估算最大可买金额（使用第一档或最高库存对应档单价）
    top_price = cand.price_tiers[0].unit_price
    min_threshold = min(c.threshold for c in cand.available_coupons)
    return cand.stock >= cand.min_order_qty and (cand.stock * top_price) >= min_threshold


def select_diverse_candidates(
    coupon_pool: list[ComponentCandidate],
    baseline_pool: list[ComponentCandidate],
    *,
    limit: int = 20,
    prefer_coupon_brands: bool = True,
    diversify_brands: bool = True,
    include_no_coupon_baseline: bool = True,
    excluded_brands: list[str] | None = None,
    preferred_warehouses: list[str] | None = None,
) -> list[ComponentCandidate]:
    """跨品牌均衡挑选候选元器件：既覆盖尽可能多的有券厂家，又保留全场最低价无券基准型号。"""
    excluded_tokens: set[str] = set()
    for eb in excluded_brands or []:
        excluded_tokens |= normalize_brand_tokens(eb)

    def _is_excluded(c: ComponentCandidate) -> bool:
        if not excluded_tokens:
            return False
        return bool(normalize_brand_tokens(c.brand_name) & excluded_tokens) or (
            c.brand_id in excluded_tokens
        )

    def _warehouse_penalty(c: ComponentCandidate) -> int:
        if not preferred_warehouses:
            return 0
        # 若用户仅偏好某单一仓库，优先排有该仓库现货的 SKU
        want_gd = "广东仓" in preferred_warehouses
        want_js = "江苏仓" in preferred_warehouses
        if want_gd and not want_js and c.gd_stock <= 0:
            return 1
        if want_js and not want_gd and c.js_stock <= 0:
            return 1
        return 0

    def _first_price(c: ComponentCandidate) -> float:
        return c.price_tiers[0].unit_price if c.price_tiers else 999999.0

    filtered_coupon = [c for c in coupon_pool if not _is_excluded(c) and c.price_tiers]
    filtered_base = [c for c in baseline_pool if not _is_excluded(c) and c.price_tiers]

    if not prefer_coupon_brands:
        combined: list[ComponentCandidate] = []
        seen_codes: set[str] = set()
        for c in [*filtered_base, *filtered_coupon]:
            if c.product_code not in seen_codes:
                seen_codes.add(c.product_code)
                combined.append(c)
        combined.sort(key=lambda c: (_warehouse_penalty(c), _first_price(c)))
        return combined[:limit]

    # 预留 2~3 个名额给全场最低价无券基准型号，供凑单精算引擎做“真假优惠”横向对比
    baseline_slots = min(3, max(1, limit // 6)) if (include_no_coupon_baseline and limit >= 4) else 0
    coupon_target = max(1, limit - baseline_slots)

    selected: list[ComponentCandidate] = []
    seen_codes: set[str] = set()

    if diversify_brands:
        by_brand: dict[str, list[ComponentCandidate]] = defaultdict(list)
        for c in filtered_coupon:
            bkey = c.brand_id or c.brand_name.lower()
            if c.product_code not in {x.product_code for x in by_brand[bkey]}:
                by_brand[bkey].append(c)

        # 每个品牌内部：优先能凑满样品券库存的型号 -> 偏好仓库有货 -> 起始单价低
        for bucket in by_brand.values():
            bucket.sort(
                key=lambda c: (
                    0 if _can_reach_any_coupon_threshold(c) else 1,
                    _warehouse_penalty(c),
                    _first_price(c),
                )
            )

        # 品牌间排序：最优样品券折扣率高 -> 该品牌代表型号单价低
        ordered_brands = sorted(
            by_brand.keys(),
            key=lambda bk: (
                0 if _can_reach_any_coupon_threshold(by_brand[bk][0]) else 1,
                -max((cp.discount_rate for cp in by_brand[bk][0].available_coupons), default=0.0),
                _first_price(by_brand[bk][0]),
            ),
        )

        round_i = 0
        while len(selected) < coupon_target:
            added = False
            for bk in ordered_brands:
                bucket = by_brand[bk]
                if round_i < len(bucket):
                    cand = bucket[round_i]
                    if cand.product_code not in seen_codes:
                        seen_codes.add(cand.product_code)
                        selected.append(cand)
                    added = True
                    if len(selected) >= coupon_target:
                        break
            if not added:
                break
            round_i += 1
    else:
        filtered_coupon.sort(
            key=lambda c: (
                0 if _can_reach_any_coupon_threshold(c) else 1,
                _warehouse_penalty(c),
                _first_price(c),
            )
        )
        for c in filtered_coupon:
            if c.product_code not in seen_codes:
                seen_codes.add(c.product_code)
                selected.append(c)
                if len(selected) >= coupon_target:
                    break

    # 补充全场最低价基准型号（不限是否有券，只要还没入选即可）
    filtered_base.sort(key=lambda c: (_warehouse_penalty(c), _first_price(c)))
    for c in filtered_base:
        if len(selected) >= limit:
            break
        if c.product_code not in seen_codes:
            seen_codes.add(c.product_code)
            selected.append(c)

    return selected[:limit]
