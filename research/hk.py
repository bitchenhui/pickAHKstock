"""港股发现层（L1）：以「盈利警告 / 正面盈利预告」为事件源。

港股的经营变化预告是**强制披露**的：盈警与盈喜都挂在同一个机器字段
`column_name == "盈利警告"` 下，标题才是自由文本（正面盈利预告 / 盈利预警 /
盈利警告 / 内幕消息盈利警告）。所以判定要靠类别字段，不要靠标题猜。

数据来源（均为公开、免账号）：
- 东方财富公告接口 np-anotice-stock/np-anotice-pc，ann_type=H,H_Fund
  原文详情页 data.eastmoney.com/notices/detail/{code}/{art_code}.html
  原文 PDF   pdf.dfcfw.com/pdf/H2_{art_code}_1.pdf
- 腾讯行情 qt.gtimg.cn（港股 78 段字段，含每手股数与总市值）

已知坑：
- 该接口并发请求会触发 WAF（HTTP 567 + HTML），必须串行 + 间隔
- begin_time/end_time 才是日期过滤；start_time 无效
- HKEXnews 的 titleSearchServlet 实测取不到数据，不作为依赖
"""

from __future__ import annotations

from .freshness import cached_today

import json
import time
from dataclasses import dataclass, field
from datetime import date, timedelta, datetime
from pathlib import Path

import requests

from .quotes import Snapshot, fetch_snapshots

ANN_URL = "https://np-anotice-stock.eastmoney.com/api/security/ann"
DETAIL_URL = "https://data.eastmoney.com/notices/detail/{code}/{art_code}.html"
PDF_URL = "https://pdf.dfcfw.com/pdf/H2_{art_code}_1.pdf"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120 Safari/537.36"}

MIN_PRICE_HKD = 1.0
MIN_TURNOVER_HKD = 5e6
MIN_CAP_HKD = 1e9
MAX_CAP_HKD = 5e10

# 机器可判的公告类别（column_name），标题不可靠
CATEGORY_ALERT = "盈利警告"      # 盈警与盈喜共用
CATEGORY_RESULTS = ("季度業績", "中期業績", "年度業績", "半年度報告", "中期報告",
                    "年度業績公佈", "全年業績公佈")
# 盈警/盈喜共用「盈利警告」类别，方向只能从标题读。标题写法很杂：
# 正面盈利预告 / 盈利预喜 / 业绩预增 / 扭亏为盈 / 盈喜 … 对应负面的一批。
POSITIVE_TITLES = ("正面盈利预告", "盈利预喜", "盈喜", "业绩预增", "扭亏为盈",
                   "转亏为盈", "减亏", "亏损减少", "预增", "增长")
NEGATIVE_TITLES = ("盈利警告", "盈利预警", "溢利警告", "盈警", "预减", "预亏",
                   "预亏", "亏损扩大", "减值", "下修")
# 一眼看完的常见组合（供人工复核用）
DIRECTION_HINT = {
    "正面盈利预告": "正向预告：经营变化已由公司确认，但可能已被定价",
    "盈利预喜": "正向预告：同上",
    "扭亏为盈": "正向：由亏转盈，注意基数与一次性因素",
    "亏损减少": "正向：仍在亏损，只是亏得少",
    "盈利警告": "负向预告：经营低于预期，持有的假设面临证伪",
    "盈利预警": "负向预告：同上",
    "溢利警告": "负向预告：同上",
    "业绩预增": "正向：业绩增长已预告，注意基数与口径",
    "业绩预减": "负向：业绩下滑已预告",
}
# 基金与噪音：不是研究对象
NOISE = ("基金", "ETF", "3456", "債券", "债", "票据", "可换股", "貨幣市場基金")
# GEM（创业板）代码以 08 开头：主板研究里排除
GEM_PREFIX = "08"


def event_direction(title: str) -> tuple[str, str]:
    """从标题判定预告方向，返回 (方向, 说明)。

    方向判不准时返回「待判读」——宁可说不准，也不要猜。
    """
    positive = [word for word in POSITIVE_TITLES if word in title]
    negative = [word for word in NEGATIVE_TITLES if word in title]
    if positive and not negative:
        for key, note in DIRECTION_HINT.items():
            if key in title:
                return "正向", note
        return "正向", "标题含利好表述，方向仍需回原文确认"
    if negative and not positive:
        for key, note in DIRECTION_HINT.items():
            if key in title:
                return "负向", note
        return "负向", "标题含利空表述，方向仍需回原文确认"
    if positive and negative:
        return "混合", "标题同时含正负表述（如盈喜与盈警并存），需回原文判断"
    return "待判读", "标题未含明确方向词，需回原文判断"


class HkError(RuntimeError):
    pass


@dataclass
class HkEvent:
    code: str
    name: str
    title: str
    published: date
    category: str
    art_code: str
    detail_url: str = ""
    pdf_url: str = ""

    def to_dict(self) -> dict:
        return {"code": self.code, "name": self.name, "title": self.title,
                "published": self.published.isoformat(), "category": self.category,
                "art_code": self.art_code, "detail_url": self.detail_url,
                "pdf_url": self.pdf_url}


@dataclass
class HkCandidate:
    code: str
    name: str
    market: str = "HK"
    event: str = ""
    category: str = ""
    direction: str = ""           # 正向 / 负向 / 混合 / 待判读
    direction_note: str = ""
    published: date | None = None
    detail_url: str = ""
    pdf_url: str = ""
    price: float = 0.0
    turnover: float = 0.0
    market_cap: float | None = None
    turnover_rate: float | None = None
    lot_size: int | None = None
    as_of: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def headline(self) -> str:
        return self.event[:40]

    def to_dict(self) -> dict:
        return {"code": self.code, "name": self.name, "market": self.market,
                "headline": self.headline, "category": self.category,
                "direction": self.direction, "direction_note": self.direction_note,
                "published": self.published.isoformat() if self.published else None,
                "detail_url": self.detail_url, "pdf_url": self.pdf_url,
                "price": self.price, "turnover": self.turnover,
                "market_cap": self.market_cap, "turnover_rate": self.turnover_rate,
                "lot_size": self.lot_size, "as_of": self.as_of, "notes": self.notes}


ANN_TYPE = "H"                 # 只取港股股票。原先带的 H_Fund 会混进大量内地互认基金
                               # 的公告（实测占七成以上），与个股无关却把翻页额度耗光
DAY_CACHE_TTL = timedelta(hours=3)   # 当天的公告还在增加，缓存只管这么久


def _slim(item: dict) -> dict:
    """只留 _to_event 用得到的字段：原始一条约 950 字节，精简后不到 200。"""
    codes = [{"stock_code": (code or {}).get("stock_code"),
              "short_name": (code or {}).get("short_name")}
             for code in (item.get("codes") or [])[:1]]
    return {"art_code": item.get("art_code"),
            "notice_date": item.get("notice_date"),
            "title": item.get("title"),
            "codes": codes,
            "columns": [{"column_name": (column or {}).get("column_name")}
                        for column in (item.get("columns") or [])]}


def _notice_day(item: dict) -> str:
    return str(item.get("notice_date") or "")[:10]


def _fetch_events_raw(start: date, end: date, max_pages: int = 400,
                      stock: str = "", pad_end: bool = True) -> list[dict]:
    """抓 [start, end] 的港股公告原始行，不带缓存。给了 stock 就只取这一只股票的。

    接口的 begin_time / end_time **两端都含**（2026-11-24 实测：begin=end=11-19 回当天
    414 条；begin=11-19、end=11-20 回两天共 962 条）。以前当成「end_time 不含当天」而
    多传一天，结果每个按天缓存文件装了两天、每条公告出现两次。这里默认仍把 end_time
    多传一天（pad_end）——不论接口把 end_time 当含还是不含，都取得到 [start, end]——
    所以调用方要按公告日期再筛一遍；按天取数时传 pad_end=False，只查这一天。

    取不全就抛错。这个接口每页最多 100 条，而港股一天有一千多条公告——
    以前一次要 120 天、上限 400 页，实际只拿得到最近约 28 天，却没有任何提示：
    「120 天的共振窗口」「240 天的风险扫描」其实都只有四个星期的数据。
    现在按天调用（一天十几页），并用接口返回的总数核对有没有取全。
    """
    session = requests.Session()
    session.headers.update(HEADERS)
    raw: list[dict] = []
    exclusive_end = end + timedelta(days=1)
    total = None
    for page in range(1, max_pages + 1):
        params = {"page_size": "100", "page_index": str(page),
                  "ann_type": ANN_TYPE, "client_source": "web",
                  "begin_time": start.strftime("%Y-%m-%d"),
                  "end_time": (exclusive_end if pad_end else end).strftime("%Y-%m-%d")}
        if stock:
            # 按股票过滤要三个参数一起给（实测少任何一个都还是返回全市场）
            params.update({"f_node": "0", "s_node": "0", "stock_list": stock})
        try:
            response = session.get(ANN_URL, params=params, timeout=60)
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise HkError(f"港股公告获取失败：{exc}") from exc
        data = payload.get("data") or {}
        items = data.get("list") or []
        if total is None:
            try:
                total = int(data.get("total_hits"))
            except (TypeError, ValueError):
                total = None
        if not items:
            break
        raw.extend(_slim(item) for item in items)
        if total is not None and len(raw) >= total:
            break                      # 这个区间的公告已经全部拿到
        oldest = min(str(item.get("notice_date") or "")[:10] for item in items)
        if oldest and oldest < start.strftime("%Y-%m-%d"):
            break
        time.sleep(0.3)                # 串行加间隔：并发会被服务端限流
    if total is not None and len(raw) < total:
        raise HkError(f"港股公告没取全：{start} 至 {end}"
                      f"{f'（{stock}）' if stock else ''} 应有 {total} 条，"
                      f"只拿到 {len(raw)} 条（上限 {max_pages} 页）")
    return raw


def fetch_stock_events(code: str, start: date, end: date,
                       max_pages: int = 50) -> list[HkEvent]:
    """只取某一只港股自己的公告（全部类别），用接口的按股票过滤。

    给单张卡的公告扫描用。原来走全市场按天的公告流再按代码筛：冷缓存时
    240 天要翻一千多页，云端二十分钟都跑不完一张卡；按股票取只要一两次请求
    （实测中国建材三周内全市场 9157 条公告里它自己的只有 2 条）。
    取不全同样抛错。
    """
    raw = _fetch_events_raw(start, end, max_pages, stock=code)
    events, seen = [], set()
    for item in raw:
        event = _to_event(item)
        if event is None or event.code != code or not start <= event.published <= end:
            continue                      # end_time 多传了一天，去掉次日及以后、以及窗口之前的
        if item.get("art_code") in seen:
            continue
        seen.add(item.get("art_code"))
        events.append(event)
    return events


def _fetch_day(day: date) -> list[dict]:
    """公告日期为 day 的港股公告（只含这一天）。过去的日子抓一次就永久复用；当天缓存几个小时。

    只查 [day, day]，再按公告日期筛一遍。以前查的是 [day, day+1]，而接口两端都含，
    于是每个文件装了两天：每条公告在相邻两个文件里各有一份，全市场窗口里每条都出现
    两次，请求数也翻倍。旧的 ann_day_*.json 文件是那种两天混合的，不再读。
    """
    cache_file = CACHE_DIR / f"ann_day_v2_{day.isoformat()}.json"
    if cache_file.exists():
        try:
            age = datetime.now() - datetime.fromtimestamp(cache_file.stat().st_mtime)
            if day < date.today() or age < DAY_CACHE_TTL:
                return json.loads(cache_file.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            pass
    wanted = day.isoformat()
    data = [item for item in _fetch_events_raw(day, day, pad_end=False) if _notice_day(item) == wanted]
    if not data and day.weekday() < 5:
        # 工作日一条都没有：可能是假期，也可能接口把 end_time 当成了不含当天。
        # 用 [day, day+1] 再取一次、只留当天的，免得整天的公告悄悄丢掉
        data = [item for item in _fetch_events_raw(day, day) if _notice_day(item) == wanted]
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


_EVENTS_MEM: dict = {}


def fetch_events(start: date, end: date, max_pages: int = 400,
                 categories: tuple[str, ...] = (CATEGORY_ALERT,)) -> list[HkEvent]:
    """抓取区间内的港股公告，只保留指定机器类别（默认盈利警告）。

    分页机制（实测，踩过坑）：
    - `page_size` 硬上限 100，传 200/500 都只回 100 条
    - `begin_time` / `end_time` **两端都含**（2026-11-24 实测；以前文档写的「end_time
      不含当天」是错的，照那个理解多传一天，会让每条公告出现两次，见 _fetch_day）
    - 没有服务端类别过滤，只能按 columns[].column_name 在客户端筛
      （按股票过滤倒是可以：f_node=0、s_node=0、stock_list=代码，见 fetch_stock_events）
    - 返回按公告日期倒序，所以翻到早于 start 的记录就可以停

    **按天缓存**：每天几百到一千条、几页到十几页，过去的日子抓一次就不再抓，
    当天每三小时最多重抓一次。原先按 (start, end) 整段缓存，窗口每天在变，
    等于每天把整段重抓一遍——云端抓 60 天要十几分钟。现在发现新候选才走这条
    全市场的流；单张卡的公告扫描用 fetch_stock_events，不依赖这份缓存。
    同一次运行里相同的窗口只抓一次。
    """
    if end < start:
        return []
    key = (start.isoformat(), end.isoformat())
    if key not in _EVENTS_MEM:
        raw: list[dict] = []
        day = start
        while day <= min(end, date.today()):
            raw.extend(_fetch_day(day))
            day += timedelta(days=1)
        _EVENTS_MEM[key] = raw
    events: list[HkEvent] = []
    seen: set = set()
    for item in _EVENTS_MEM[key]:
        event = _to_event(item)
        if event is None or event.published < start or event.published > end:
            continue
        key = item.get("art_code")
        if key and key in seen:
            continue                  # 防御：同一条公告不该因为缓存文件的重叠出现两次
        seen.add(key)
        events.append(event)
    if categories:
        events = [e for e in events if e.category in categories]
    return events


def _to_event(item: dict) -> HkEvent | None:
    codes = item.get("codes") or []
    if not codes:
        return None
    code = str(codes[0].get("stock_code") or "").strip()
    if not code:
        return None
    title = str(item.get("title") or "").strip()
    if any(noise in title for noise in NOISE):
        return None
    column_names = [str(c.get("column_name") or "") for c in (item.get("columns") or [])]
    category = next((c for c in column_names if c), "")
    if not category:
        return None
    stamp = str(item.get("notice_date") or "")[:10]
    try:
        published = date.fromisoformat(stamp)
    except ValueError:
        published = date.min
    art_code = str(item.get("art_code") or "").strip()
    return HkEvent(code=code, name=str(codes[0].get("short_name") or "").strip(),
                   title=title, published=published, category=category,
                   art_code=art_code,
                   detail_url=DETAIL_URL.format(code=code, art_code=art_code),
                   pdf_url=PDF_URL.format(art_code=art_code) if art_code else "")


def build_candidates(events: list[HkEvent], quotes: dict[str, Snapshot]) -> list[HkCandidate]:
    candidates: list[HkCandidate] = []
    for event in events:
        if event.code.startswith(GEM_PREFIX):
            continue
        snapshot = quotes.get(event.code)
        if not snapshot:
            continue
        notes: list[str] = []
        if snapshot.price < MIN_PRICE_HKD:
            notes.append(f"股价 < {MIN_PRICE_HKD} 港元")
        if snapshot.turnover < MIN_TURNOVER_HKD:
            notes.append(f"成交额 < {MIN_TURNOVER_HKD / 1e6:.0f} 百万港元")
        if snapshot.market_cap is None:
            notes.append("总市值未能从行情核对（总股本×价格与市值字段不符），暂不判断体量")
        else:
            if snapshot.market_cap < MIN_CAP_HKD:
                notes.append("总市值 < 10 亿港元，流动性与治理风险高")
            if snapshot.market_cap > MAX_CAP_HKD:
                notes.append("总市值 > 500 亿港元，超出小资金研究体量")
        if not snapshot.lot_size:
            notes.append("每手股数缺失，仓位将按 0 处理")
        direction, direction_note = event_direction(event.title)
        candidates.append(HkCandidate(
            code=event.code, name=event.name or snapshot.name,
            event=event.title, category=event.category, published=event.published,
            direction=direction, direction_note=direction_note,
            detail_url=event.detail_url, pdf_url=event.pdf_url,
            price=snapshot.price, turnover=snapshot.turnover,
            market_cap=snapshot.market_cap, turnover_rate=snapshot.turnover_rate,
            lot_size=snapshot.lot_size, as_of=snapshot.as_of, notes=notes))
    return candidates


def fetch_industry(code: str) -> str:
    """港股的所属行业（东方财富公司资料）。

    港股没有申万那样的行业分类可用，这是目前能拿到的：行业口径与 A 股不同，
    所以港股的共振结论**不能和 A 股直接比**，只在自己内部横向比较。
    """
    import akshare as ak

    cache_dir = Path.home() / ".cache" / "pickahkstock" / "hk_industry"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"{code}.txt"
    if cached_today(cache_file):
        try:
            return cache_file.read_text(encoding="utf-8").strip()
        except OSError:
            pass
    try:
        frame = ak.stock_hk_company_profile_em(symbol=code)
    except Exception:
        return ""
    industry = ""
    if frame is not None and len(frame) > 0:
        industry = str(frame.iloc[0].to_dict().get("所属行业") or "").strip()
    cache_file.write_text(industry, encoding="utf-8")
    return industry


def discover(since_days: int = 60, limit: int = 20,
             categories: tuple[str, ...] = (CATEGORY_ALERT,), audit=None) -> list[HkCandidate]:
    end = date.today()
    start = end - timedelta(days=since_days)
    events = fetch_events(start, end, categories=categories)
    codes = sorted({e.code for e in events})
    quotes = fetch_snapshots([("HK", code) for code in codes])
    if audit is not None:
        audit["events"] = len(events)
        audit["missing"] = [{"code": e.code, "reason": "创业板" if e.code.startswith(GEM_PREFIX)
                             else "缺行情"} for e in events if e.code.startswith(GEM_PREFIX)
                             or e.code not in quotes]
    return build_candidates(events, quotes)[:limit]


def discover_by_results(since_days: int = 60, limit: int = 20) -> list[HkCandidate]:
    """以**业绩公告**为事件源。

    盈警/盈喜是预告，业绩公告是强制披露、覆盖全市场。
    但业绩公告本身不是「变化」信号，它是一张披露日历——所以这里的排序用
    **流动性**而不是公告时间：先看谁同时满足可投资性与披露时点。
    """
    end = date.today()
    start = end - timedelta(days=since_days)
    events = fetch_events(start, end, categories=CATEGORY_RESULTS)
    # 同一家公司同一报告期只留一条，避免重复
    seen: set[tuple[str, str]] = set()
    unique: list[HkEvent] = []
    for event in events:
        key = (event.code, event.title[:24])
        if key in seen:
            continue
        seen.add(key)
        unique.append(event)
    codes = sorted({e.code for e in unique})
    quotes = fetch_snapshots([("HK", code) for code in codes])
    candidates = build_candidates(unique, quotes)
    candidates.sort(key=lambda c: (len(blockers_of(c)) > 0, -c.turnover))
    return candidates[:limit]


# ---------- 财务变化信号（结构化，比 PDF 抽文可靠） ----------

DC = "https://datacenter-web.eastmoney.com/api/data/v1/get"
CACHE_DIR = Path.home() / ".cache" / "pickahkstock" / "hk"
DC_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120 Safari/537.36"}

MIN_REVENUE_YOY = 30.0
MIN_PROFIT_YOY = 50.0


def fetch_financial_snapshot(report_date: str, page_size: int = 500,
                             max_pages: int = 8) -> list[dict]:
    """港股市场级财务快照（东方财富数据中心）。

    带日期过滤的查询每次要 60–150 秒（服务端全表扫描），所以结果按报告期
    落盘缓存：第一次跑几分钟，之后是秒开。
    """
    cache_file = CACHE_DIR / f"RPT_HKF10_FN_MAININDICATOR_{report_date}.json"
    if cached_today(cache_file):
        try:
            return json.loads(cache_file.read_text(encoding="utf-8"))
        except ValueError:
            pass
    rows: list[dict] = []
    for page in range(1, max_pages + 1):
        params = {"reportName": "RPT_HKF10_FN_MAININDICATOR", "columns": "ALL",
                  "pageSize": str(page_size), "pageIndex": str(page), "client": "WEB",
                  "sortColumns": "REPORT_DATE", "sortTypes": "-1",
                  "filter": f"(REPORT_DATE='{report_date}')"}
        try:
            response = requests.get(DC, headers=DC_HEADERS, params=params, timeout=180)
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise HkError(f"港股财务快照获取失败：{exc}") from exc
        data = (payload.get("result") or {}).get("data") or []
        if not data:
            break
        rows.extend(data)
        if len(data) < page_size:
            break
    meta = payload.get("result") or {}
    if int(meta.get("count") or 0) > len(rows) or int(meta.get("pages") or 0) > page:
        raise HkError("港股财务快照截断")
    if rows:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    return rows


def _num(value) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _dedupe(rows: list[dict], report_date: str) -> list[dict]:
    """同一只股票同一报告期可能有多行（重述版本），收敛成一行。"""
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        code = str(row.get("SECURITY_CODE") or "").strip()
        if code:
            grouped.setdefault(code, []).append(row)
    best: list[dict] = []
    for code, items in grouped.items():
        exact = [r for r in items if str(r.get("REPORT_DATE", ""))[:10] == report_date]
        pool = exact or items
        pool.sort(key=lambda r: str(r.get("REPORT_DATE") or ""), reverse=True)
        best.append(pool[0])
    return best


def discover_by_financials(report_date: str, limit: int = 20) -> list[HkCandidate]:
    """按已披露财务数据的同比变化找港股候选。

    这是港股更贴近 A 股「业绩预告」的等效信号：与盈警公告不同，它覆盖
    全市场（含流动性好的标的），且数字来自结构化接口而不是 PDF 抽文
    ——港股公告 PDF 的中文是 CID 字体，pypdf 抽不出可读文本。
    """
    rows = _dedupe(fetch_financial_snapshot(report_date), report_date)
    picked: list[dict] = []
    for row in rows:
        code = str(row.get("SECURITY_CODE") or "").strip()
        if not code or code.startswith(GEM_PREFIX):
            continue
        revenue_yoy = _num(row.get("OPERATE_INCOME_YOY"))
        profit_yoy = _num(row.get("HOLDER_PROFIT_YOY"))
        if revenue_yoy is None and profit_yoy is None:
            continue
        if not (abs(revenue_yoy or 0) >= MIN_REVENUE_YOY
                or abs(profit_yoy or 0) >= MIN_PROFIT_YOY):
            continue
        picked.append(row)
    picked.sort(key=lambda r: -max(abs(_num(r.get("OPERATE_INCOME_YOY")) or 0),
                                    abs(_num(r.get("HOLDER_PROFIT_YOY")) or 0)))
    picked = picked[:limit * 2]
    quotes = fetch_snapshots([("HK", str(r.get("SECURITY_CODE")).strip()) for r in picked])
    candidates: list[HkCandidate] = []
    for row in picked:
        code = str(row.get("SECURITY_CODE")).strip()
        snapshot = quotes.get(code)
        if not snapshot:
            continue
        revenue_yoy = _num(row.get("OPERATE_INCOME_YOY"))
        profit_yoy = _num(row.get("HOLDER_PROFIT_YOY"))
        revenue_abs = _num(row.get("OPERATE_INCOME"))
        profit_abs = _num(row.get("HOLDER_PROFIT"))
        notes: list[str] = []
        # 可投资性硬约束：这些决定能不能买，排序时优先把它们排掉
        blockers: list[str] = []
        # 同比幅度大但绝对额小 = 低基数或扭亏，不是经营改善
        small_base = profit_abs is not None and abs(profit_abs) < 5e8
        if abs(profit_yoy or 0) >= 1000 and small_base:
            notes.append(f"归母同比 {profit_yoy:.0f}% 但归母绝对额仅 "
                         f"{abs(profit_abs) / 1e8:.2f} 亿港元：低基数或扭亏，不是经营改善")
        elif abs(profit_yoy or 0) >= 1000:
            notes.append(f"归母同比 {profit_yoy:.0f}% 由上年低基数造成（绝对额 "
                         f"{abs(profit_abs or 0) / 1e8:.2f} 亿港元），看绝对额不看倍数")
        prior = _num(row.get("HOLDER_PROFIT_SQ"))
        if profit_abs is not None and profit_abs > 0 and prior is not None and prior < 0:
            notes.append("上年同期为亏损，本次为扭亏：性质与持续增长不同")
        if snapshot.price < MIN_PRICE_HKD:
            blockers.append(f"股价 < {MIN_PRICE_HKD} 港元")
        if snapshot.turnover < MIN_TURNOVER_HKD:
            blockers.append(f"成交额 < {MIN_TURNOVER_HKD / 1e6:.0f} 百万港元")
        cap = snapshot.market_cap
        if cap is not None and cap > MAX_CAP_HKD:
            blockers.append("总市值 > 500 亿港元，超出小资金研究体量")
        if cap is not None and cap < MIN_CAP_HKD:
            blockers.append("总市值 < 10 亿港元，流动性与治理风险高")
        if not snapshot.lot_size:
            blockers.append("每手股数缺失，仓位将按 0 处理")
        notes = blockers + notes
        candidates.append(HkCandidate(
            code=code, name=snippet_name(row) or snapshot.name,
            event=f"收入同比 {revenue_yoy:.0f}%、归母同比 {profit_yoy:.0f}%"
            if revenue_yoy is not None and profit_yoy is not None
            else f"收入同比 {revenue_yoy}%、归母同比 {profit_yoy}",
            category="财务变化", published=report_date,
            detail_url=f"{DC}?reportName=RPT_HKF10_FN_MAININDICATOR&filter=(REPORT_DATE='{report_date}')",
            pdf_url="",
            price=snapshot.price, turnover=snapshot.turnover, market_cap=cap,
            turnover_rate=snapshot.turnover_rate, lot_size=snapshot.lot_size,
            as_of=snapshot.as_of, notes=notes))
    # 排序：先按可投资性硬约束（有条目的排后面），再按变化幅度。
    # 大幅变化常常来自小基数，所以不能只看倍数排序。
    magnitude = {}
    for row in picked:
        code = str(row.get("SECURITY_CODE")).strip()
        magnitude[code] = max(abs(_num(row.get("OPERATE_INCOME_YOY")) or 0),
                              abs(_num(row.get("HOLDER_PROFIT_YOY")) or 0))
    candidates.sort(key=lambda c: (len(blockers_of(c)) > 0, -magnitude.get(c.code, 0.0)))
    return candidates[:limit]


def blockers_of(candidate: HkCandidate) -> list[str]:
    """从候选的标记里挑出可投资性硬约束（其余是解读性提示）。"""
    keys = ("股价 <", "成交额 <", "总市值 >", "总市值 <", "每手股数缺失")
    return [n for n in candidate.notes if any(k in n for k in keys)]


def snippet_name(row: dict) -> str:
    return str(row.get("SECURITY_NAME_ABBR") or "").strip()


HK_METRICS = ("OPERATE_INCOME", "OPERATE_INCOME_YOY", "HOLDER_PROFIT", "HOLDER_PROFIT_YOY",
              "GROSS_PROFIT_RATIO", "NET_PROFIT_RATIO", "ROE_AVG", "ROA", "DEBT_ASSET_RATIO",
              "NETCASH_OPERATE", "BASIC_EPS", "BPS", "TOTAL_ASSETS", "TOTAL_LIABILITIES",
              "TOTAL_PARENT_EQUITY", "TOTAL_MARKET_CAP", "PE_TTM", "PB_TTM",
              "ACCOUNTS_RECE_TDAYS", "INVENTORY_TDAYS", "DIVIDEND_RATE")

# 卡片与渲染都按中文科目名取，港股接口给的是英文字段，这里做一层映射
HK_METRIC_LABELS = {
    "OPERATE_INCOME": "营业总收入", "OPERATE_INCOME_YOY": "营业总收入同比",
    "HOLDER_PROFIT": "归母净利润", "HOLDER_PROFIT_YOY": "归母净利润同比",
    "GROSS_PROFIT_RATIO": "销售毛利率", "NET_PROFIT_RATIO": "净利率",
    "ROE_AVG": "净资产收益率", "ROA": "总资产收益率",
    "DEBT_ASSET_RATIO": "资产负债率", "NETCASH_OPERATE": "经营活动现金流净额",
    "BASIC_EPS": "每股收益", "BPS": "每股净资产",
    "TOTAL_ASSETS": "总资产", "TOTAL_LIABILITIES": "总负债",
    "TOTAL_PARENT_EQUITY": "归母净资产", "TOTAL_MARKET_CAP": "总市值",
    "PE_TTM": "市盈率TTM", "PB_TTM": "市净率",
    "ACCOUNTS_RECE_TDAYS": "应收账款周转天数", "INVENTORY_TDAYS": "存货周转天数",
    "DIVIDEND_RATE": "股息率",
}


def fetch_stock_financials(code: str, periods: int = 8) -> dict:
    """单只港股的财务序列（东方财富数据中心）。

    单只查询同样要 60–150 秒（服务端全表扫描），但只返回这一只的全部报告期，
    可以看到最新的季度。
    """
    params = {"reportName": "RPT_HKF10_FN_MAININDICATOR", "columns": "ALL",
              "pageSize": "120", "pageIndex": "1", "client": "WEB",
              "sortColumns": "REPORT_DATE", "sortTypes": "-1",
              "filter": f"(SECURITY_CODE=\"{code}\")"}
    try:
        response = requests.get(DC, headers=DC_HEADERS, params=params, timeout=200)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise HkError(f"港股财务序列获取失败 {code}：{exc}") from exc
    rows = (payload.get("result") or {}).get("data") or []
    if not rows:
        raise HkError(f"没有取到 {code} 的财务数据")
    rows.sort(key=lambda r: str(r.get("REPORT_DATE") or ""), reverse=True)
    kept = rows[:periods]
    period_list = [str(r.get("REPORT_DATE") or "")[:10] for r in kept]
    metrics: dict[str, dict[str, str]] = {}
    for name in HK_METRICS:
        series = {}
        for row, period in zip(kept, period_list):
            value = row.get(name)
            if value is not None:
                series[period] = value
        if series:
            metrics[name] = series
    return {"periods": period_list, "metrics": metrics, "name": snippet_name(rows[0]),
            "source": f"{DC}?reportName=RPT_HKF10_FN_MAININDICATOR&filter=(SECURITY_CODE=\"{code}\")"}
