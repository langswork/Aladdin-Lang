"""年报/半年报深度解析(需求文档 7.6,季度触发)。

流程:巨潮资讯公告接口查询 -> 下载 PDF -> pypdf 提取"管理层讨论与分析"
与"面临的风险"章节 -> LLM(report_risk 任务)按四个关注点提取结构化
风险信号 -> 存入 report_extracts 表。

提取结果的用途(pipeline.py 中接线):
- 风险面:整体风险信号强(negative 且 score>=70)时对风险分做小幅减分,作为
  "业绩地雷概率"的加分证据;
- 基本面:章节中正则提取"研发投入占营收比"数值,与财务接口的研发强度交叉验证。

用法:uv run python -m mini_aladdin.data.annual_report [--codes 002230,688256] [--limit 1]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import re
import time
from pathlib import Path

import requests

from ..config import PROJECT_ROOT, load_config
from ..db import get_db, init_db

log = logging.getLogger(__name__)

CNINFO_QUERY_URL = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_STOCK_JSON = "http://www.cninfo.com.cn/new/data/szse_stock.json"
CNINFO_PDF_BASE = "http://static.cninfo.com.cn/"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
PDF_DIR = PROJECT_ROOT / "data" / "reports"

# 四个结构化关注点(需求 7.6)+ 定位关键词(用于从章节中截取相关段落)
ASPECTS = {
    "capacity": ("在建产能与扩产计划", ["在建", "产能", "扩产", "募投", "投产", "建设项目"]),
    "customer": ("大客户依赖度", ["大客户", "前五名客户", "客户集中", "单一客户", "第一大客户"]),
    "inventory": ("存货与应收账款异常", ["存货", "应收账款", "坏账", "减值", "账龄", "周转"]),
    "lawsuit": ("诉讼与对外担保", ["诉讼", "仲裁", "担保", "质押", "冻结", "立案"]),
}

_org_id_cache: dict[str, str] | None = None


def _org_id_map() -> dict[str, str]:
    """巨潮股票代码 -> orgId 映射(查询接口必需),含沪深两市。"""
    global _org_id_cache
    if _org_id_cache is None:
        resp = requests.get(CNINFO_STOCK_JSON, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        rows = resp.json()["stockList"]
        _org_id_cache = {r["code"]: r["orgId"] for r in rows}
    return _org_id_cache


def _column(code: str) -> str:
    return "sse" if code.startswith(("6", "9")) else "szse"


def period_from_title(title: str, ann_date: str) -> str | None:
    """公告标题 -> 报告期。'2025年年度报告'->2025-12-31,'2025年半年度报告'->2025-06-30。"""
    m = re.search(r"(\d{4})\s*年.*半年度报告", title)
    if m:
        return f"{m.group(1)}-06-30"
    m = re.search(r"(\d{4})\s*年.*年度报告", title)
    if m:
        return f"{m.group(1)}-12-31"
    return None


def fetch_report_list(code: str, org_id: str, years_back: int = 2,
                      today: dt.date | None = None) -> list[dict]:
    """查询年报+半年报正文公告(剔除摘要/英文版/已取消),按公告日期降序。"""
    today = today or dt.date.today()
    # 用年初而非 today.replace(year-2):闰日(2-29)运行会 ValueError;
    # 从 (year-2)-01-01 起算,窗口只宽不窄,不丢公告。
    start = dt.date(today.year - years_back, 1, 1)
    out = []
    page_num, max_pages = 1, 10
    while page_num <= max_pages:
        resp = requests.post(
            CNINFO_QUERY_URL, headers=HEADERS, timeout=30,
            data={
                "pageNum": page_num, "pageSize": 30, "column": _column(code),
                "tabName": "fulltext",
                "stock": f"{code},{org_id}",
                "category": "category_ndbg_szsh;category_bndbg_szsh",
                "seDate": f"{start.isoformat()}~{today.isoformat()}",
                "isHLtitle": "true",
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        anns = payload.get("announcements") or []
        for a in anns:
            title = re.sub(r"<[^>]+>", "", a.get("announcementTitle") or "")
            if re.search(r"摘要|英文|已取消|更正前|披露前", title):
                continue
            try:
                # 巨潮公告时间戳按北京时间(UTC+8)解读;本机时区不定,固定东八区避免偏一天
                ann_dt = dt.datetime.fromtimestamp(
                    float(a["announcementTime"]) / 1000, tz=dt.timezone(dt.timedelta(hours=8)))
                ann_date = ann_dt.date().isoformat()
            except (KeyError, TypeError, ValueError, OSError):
                log.warning("公告时间戳缺失/异常,跳过: %s %s", code, title)
                continue
            period = period_from_title(title, ann_date)
            if not period:
                continue
            out.append({"title": title, "adjunct_url": a.get("adjunctUrl") or "",
                        "ann_date": ann_date, "period": period})
        if not payload.get("hasMore"):
            break
        page_num += 1
    out.sort(key=lambda r: r["period"], reverse=True)
    return out


def download_pdf(adjunct_url: str, code: str, period: str) -> Path:
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    dest = PDF_DIR / f"{code}_{period}.pdf"
    if dest.exists() and dest.stat().st_size > 10000 and dest.read_bytes()[:5] == b"%PDF-":
        return dest
    # 先写临时文件再原子改名:中断/失败不留下半截 PDF 被上面的存在性检查复用;
    # 巨潮限流/异常时可能返回错误 JSON/HTML,魔数校验兜底。
    resp = requests.get(CNINFO_PDF_BASE + adjunct_url.lstrip("/"), headers=HEADERS, timeout=120)
    resp.raise_for_status()
    if resp.content[:5] != b"%PDF-":
        raise ValueError(f"下载内容不是有效 PDF(前5字节 {resp.content[:5]!r})")
    tmp = dest.with_suffix(".pdf.tmp")
    tmp.write_bytes(resp.content)
    tmp.replace(dest)
    return dest


# ---------- 章节提取(纯文本函数,便于测试) ----------

# 章节标题必须独占行首。正文里的交叉引用同样含"第X节"字样,例如
# "详见本报告"第五节 重要事项之"七"、…",若按任意位置匹配,会被误判为章节边界,
# 使 MDA 窗口提前截断,风险小节落到窗口外,最终以"没有风险"的形式进入评分。
_SECTION_HEAD = re.compile(r"(?m)^[ \t]*第[一二三四五六七八九十]+节")
_MDA_HEAD = re.compile(r"(?m)^[ \t]*第[一二三四五六七八九十]+节\s*管理层讨论与分析")
_RISK_HEAD = re.compile(r"(可能面对的风险|面临的风险[和与及]应对|风险因素|重大风险提示)")


def extract_sections_from_text(text: str) -> dict[str, str]:
    """从全文提取 mda(管理层讨论与分析)与 risk(风险小节)。

    标题在目录和正文各出现一次,取"到下一节标题距离最远"的匹配作为正文起点。
    """
    best_start, best_span = None, 0
    for m in _MDA_HEAD.finditer(text):
        nxt = _SECTION_HEAD.search(text, m.end())
        span = (nxt.start() if nxt else len(text)) - m.end()
        if span > best_span:
            best_start, best_span = m.end(), span
    if best_start is None:
        return {"mda": "", "risk": ""}
    mda = text[best_start:best_start + best_span][:120_000]

    risk = ""
    rm = _RISK_HEAD.search(mda)
    if rm:
        # 风险小节到下一个"十X、"级标题或章节尾
        tail = mda[rm.start():]
        nm = re.search(r"\n\s*十[一二三四五六]?、", tail[50:])
        risk = tail[:nm.start() + 50] if nm else tail
        risk = risk[:20_000]
    return {"mda": mda, "risk": risk}


def extract_pdf_sections(pdf_path: Path, max_pages: int = 200) -> dict[str, str]:
    from pypdf import PdfReader
    reader = PdfReader(str(pdf_path))
    text = "\n".join((p.extract_text() or "") for p in reader.pages[:max_pages])
    return extract_sections_from_text(text)


def _excerpt(text: str, keywords: list[str], width: int = 600, max_len: int = 4000) -> str:
    """截取关键词上下文窗口拼接,无命中返回空。"""
    spans: list[tuple[int, int]] = []
    for kw in keywords:
        for m in re.finditer(re.escape(kw), text):
            s, e = max(0, m.start() - width // 2), min(len(text), m.end() + width)
            if spans and s <= spans[-1][1]:
                spans[-1] = (spans[-1][0], max(spans[-1][1], e))
            else:
                spans.append((s, e))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return "\n…\n".join(text[s:e] for s, e in merged)[:max_len]


_RD_PAT = re.compile(r"研发投入[^\n%]{0,40}?占营业收入[^\n%]{0,15}?(\d{1,2}(?:\.\d{1,2})?)\s*%")


def extract_rd_intensity(text: str) -> float | None:
    """从章节文本正则提取"研发投入占营业收入比例",用于交叉验证财务接口。"""
    m = _RD_PAT.search(text)
    return float(m.group(1)) if m else None


# ---------- LLM 结构化信号 ----------

def analyze_report(code: str, name: str, period: str, sections: dict[str, str], scorer) -> dict:
    """对四个关注点 + 整体各打一次 report_risk 分,返回结构化提取结果。"""
    risk_found = bool(sections["risk"])
    # 风险小节未定位到时退回 MDA 节选,但 prompt 里必须写明来源:否则模型会把
    # "没看到风险章节"当成"年报没有风险",给出 15 分中性结论并免掉风险扣分。
    material_base = sections["risk"] or sections["mda"][:8000]
    aspects_out: dict[str, dict] = {}
    texts, keys = [], []
    for key, (label, kws) in ASPECTS.items():
        excerpt = _excerpt(sections["mda"], kws) or material_base[:3000]
        texts.append(f"【年报风险审查·关注点:{label}】{name}({code}){period} 报告节选:\n{excerpt}")
        keys.append(key)
    source = "风险章节" if risk_found else "未定位到风险章节,以下为管理层讨论与分析节选(不代表无风险)"
    texts.append(f"【年报风险审查·整体】{name}({code}){period} {source}:\n{material_base[:6000]}")

    scores = scorer.score_batch(texts, "report_risk")
    for key, s in zip(keys, scores[:-1]):
        aspects_out[key] = {"label_cn": ASPECTS[key][0], "score": s.score,
                            "label": s.label, "confidence": s.confidence, "reason": s.reason}
    overall = scores[-1]
    return {
        "aspects": aspects_out,
        "overall": {"score": overall.score, "label": overall.label,
                    "confidence": overall.confidence, "reason": overall.reason},
        "rd_intensity_reported": extract_rd_intensity(sections["mda"]),
        "mda_chars": len(sections["mda"]), "risk_chars": len(sections["risk"]),
        "risk_section_found": risk_found,   # False 表示风险结论来自 MDA 节选,可信度低
        "model": overall.model, "prompt_version": overall.prompt_version,
    }


def report_risk_adjustment(extract: dict | None) -> tuple[float, str | None]:
    """年报信号 -> 风险面减分(业绩地雷加分证据)。返回 (分数增量<=0, 说明)。"""
    if not extract:
        return 0.0, None
    triggers = []
    ov = extract.get("overall", {})
    if ov.get("label") == "negative" and ov.get("score", 0) >= 70:
        triggers.append(f"整体风险信号强({ov['score']:.0f})")
    for k, a in extract.get("aspects", {}).items():
        if a.get("label") == "negative" and a.get("score", 0) >= 80:
            triggers.append(f"{a.get('label_cn', k)}({a['score']:.0f})")
    if not triggers:
        return 0.0, None
    delta = -min(5.0 + 3.0 * (len(triggers) - 1), 12.0)
    return delta, "年报风险信号:" + "、".join(triggers)


# ---------- 入库与读取 ----------

def save_extract(code: str, period: str, extract: dict) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO report_extracts(code, report_date, extract_json, model, prompt_version) "
            "VALUES(?,?,?,?,?)",
            (code, period, json.dumps(extract, ensure_ascii=False),
             extract.get("model", ""), extract.get("prompt_version", "")),
        )
        conn.commit()


def load_extract(code: str) -> dict | None:
    """最新一期年报/半年报提取结果(含 report_date),无则 None。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT report_date, extract_json FROM report_extracts "
            "WHERE code=? ORDER BY report_date DESC LIMIT 1", (code,)).fetchone()
    if not row:
        return None
    d = json.loads(row["extract_json"] or "{}")
    d["report_date"] = row["report_date"]
    return d


def _existing_periods(code: str) -> set[str]:
    with get_db() as conn:
        rows = conn.execute("SELECT report_date FROM report_extracts WHERE code=?", (code,)).fetchall()
    return {r["report_date"] for r in rows}


def _select_todo(reports: list[dict], existing: set[str], limit: int, force: bool) -> list[dict]:
    """选择待解析报告(纯函数,便于测试)。force 忽略已入库期间取最新 N 期。"""
    if force:
        return reports[:limit]
    return [r for r in reports if r["period"] not in existing][:limit]


def sync_pool_reports(cfg: dict | None = None, scorer=None, codes: list[str] | None = None,
                      limit_per_stock: int = 1, force: bool | None = None) -> dict[str, str]:
    """检查股票池新披露的年报/半年报并解析(幂等:已入库报告期跳过)。

    force=True 忽略已入库期间重新解析:错误提取(坏 JSON/章节定位失败后
    仍入库)一旦落库就永远不会自我纠正,这是给坏数据留的逃生口。
    默认读 config.reports.force_reparse,CLI --force 显式覆盖。
    """
    cfg = cfg or load_config()
    init_db()
    if force is None:
        force = bool(cfg["reports"].get("force_reparse", False))
    if scorer is None:
        from ..llm.claude_scorer import build_scorer
        scorer = build_scorer(cfg)
    pool = cfg["stock_pool"]
    if codes:
        pool = [s for s in pool if s["code"] in set(codes)]
    try:
        org_map = _org_id_map()
    except Exception as e:  # noqa: BLE001
        log.error("巨潮 orgId 映射获取失败,本轮跳过: %s", e)
        return {}

    status: dict[str, str] = {}
    for s in pool:
        code, name = s["code"], s["name"]
        org_id = org_map.get(code)
        if not org_id:
            status[code] = "无orgId"
            continue
        try:
            reports = fetch_report_list(code, org_id)
            existing = set() if force else _existing_periods(code)
            todo = _select_todo(reports, existing, limit_per_stock, force)
            if not todo:
                status[code] = "无新报告"
                continue
            for r in todo:
                pdf = download_pdf(r["adjunct_url"], code, r["period"])
                sections = extract_pdf_sections(pdf)
                if not sections["mda"]:
                    status[code] = f"{r['period']} 章节提取失败"
                    log.warning("%s %s 未定位到管理层讨论与分析章节", code, r["title"])
                    continue
                extract = analyze_report(code, name, r["period"], sections, scorer)
                extract["title"] = r["title"]
                extract["ann_date"] = r["ann_date"]
                save_extract(code, r["period"], extract)
                status[code] = f"{r['period']} 已解析"
                log.info("%s %s -> 整体风险 %.0f(%s)", code, r["title"],
                         extract["overall"]["score"], extract["overall"]["label"])
            time.sleep(1.0)  # 巨潮接口限速礼貌间隔
        except Exception as e:  # noqa: BLE001
            status[code] = f"失败: {e}"
            log.warning("%s 年报解析失败: %s", code, e)
    return status


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", help="逗号分隔的股票代码,默认全池")
    ap.add_argument("--limit", type=int, default=1, help="每只股票最多解析几期报告")
    ap.add_argument("--force", action="store_true", help="忽略已入库期间,强制重新解析")
    args = ap.parse_args()
    codes = args.codes.split(",") if args.codes else None
    st = sync_pool_reports(codes=codes, limit_per_stock=args.limit, force=args.force)
    for c, msg in st.items():
        print(f"{c}: {msg}")


if __name__ == "__main__":
    main()
