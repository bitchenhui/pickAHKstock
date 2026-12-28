"""命令行入口：发现候选 → 生成卡片草稿 → 校验 → 渲染。

用法：
  python -m research.cli discover --period 2026-09-30 --limit 8
  python -m research.cli new --period 2026-09-30 --codes 603991,002132
  python -m research.cli check A 002132
  python -m research.cli show A 002132
  python -m research.cli list
"""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path
import json
import sys
from datetime import date, timedelta

from .card import CARD_DIR, Card, blocking, validate
from .discover import Candidate, discover
from .ths import KEY_SUBJECTS
from .freshness import periods as open_periods
from .workflow import render_markdown, scaffold


def _print_candidates(candidates: list[Candidate]) -> None:
    if not candidates:
        print("没有符合筛选条件的候选。缺失不等于没有机会——先核对数据源与筛选口径。")
        return
    print(f"候选 {len(candidates)} 只（买不进／一次性因素／低基数在前，同档内按公告日新的"
          "先看；这是研究顺序，不是收益排序——完整池的检验里随机反而最好，"
          "见 docs/backtest-v5.md）\n")
    for candidate in candidates:
        cap = f"{candidate.market_cap / 1e8:.0f}亿" if candidate.market_cap else "—"
        print(f"{candidate.code} {candidate.name:8s} {candidate.headline:14s} "
              f"市值{cap:>7s} 成交{candidate.turnover / 1e8:>6.2f}亿 "
              f"价{candidate.price:>7.2f} 公告 {candidate.notice_date}")
        print(f"    指标 {candidate.metric}")
        print(f"    出处 {candidate.pdf_url or candidate.source_url}")
        if candidate.reason:
            print(f"    原因 {candidate.reason[:100]}")
        for note in candidate.notes:
            print(f"    ⚠ {note}")
        print()


def cmd_discover(args: argparse.Namespace) -> int:
    candidates, stats = discover(args.period, args.since_days, args.limit)
    _print_candidates(candidates)
    print(f"预告池 {stats.get('pool', '—')} 家｜其中幅度达标 {stats.get('strong', '—')} 家"
          f"｜通过可研究性筛选 {stats.get('passed', '—')} 只")
    print(f"低基数噪音标记（已降权不剔除）：{stats.get('small_amount', 0)} 条")
    return 0


def cmd_new(args: argparse.Namespace) -> int:
    wanted = tuple(c.strip() for c in args.codes.split(",") if c.strip())

    def exists(code: str) -> bool:
        return (CARD_DIR / f"{args.market}_{code}.json").exists()

    if args.market == "HK":
        from .hk import discover as hk_discover
        from .workflow import scaffold_hk

        # 点名时把窗口内的候选全部取出来再筛：原先只在前 N 名里找，
        # 排不进前 N 的代码永远建不出卡
        limit = max(args.limit, len(wanted) * 50) if wanted else args.limit
        candidates = hk_discover(since_days=args.since_days, limit=limit)
        picked = [c for c in candidates if c.code in wanted] if wanted else candidates[:args.limit]
        if not picked:
            print("没有匹配的港股候选。先跑 hk-discover 看有哪些。")
            return 1
        for candidate in picked:
            if exists(candidate.code):
                print(f"{candidate.code} {candidate.name} 已有卡片，不覆盖")
                continue
            card = scaffold_hk(candidate)
            path = card.save()
            print(f"{candidate.code} {candidate.name}（{candidate.direction}）→ {path}")
        return 0

    candidates, _stats = discover(args.period, args.since_days, args.limit,
                                  only_codes=wanted)
    picked = candidates if wanted else candidates[:args.limit]
    if not picked:
        print("没有匹配的候选。")
        return 1
    missing = [code for code in wanted if code not in {c.code for c in picked}]
    if missing:
        print(f"未建出：{'、'.join(missing)}（不在本报告期业绩预告的可研究候选里）")
    for candidate in picked:
        if exists(candidate.code):
            print(f"{candidate.code} {candidate.name} 已有卡片，不覆盖")
            continue
        card = scaffold(candidate)
        path = card.save()
        print(f"{candidate.code} {candidate.name} → {path}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    card = Card.load(args.market, args.code)
    findings = validate(card)
    level = card.derived_level()
    print(f"{card.name}（{card.market} {card.code}）状态={card.status} 结论等级={level}")
    if not findings:
        print("校验通过，没有阻塞项。")
        return 0
    for finding in findings:
        print(" ", finding)
    if blocking(findings):
        print(f"\n{len(blocking(findings))} 项阻塞：当前状态不可推进，也不能进入持仓研究。")
        return 2
    print(f"\n{len(findings)} 项警告，无阻塞。")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    card = Card.load(args.market, args.code)
    print(render_markdown(card))
    return 0


def cmd_financials(args: argparse.Namespace) -> int:
    """取财务序列写入卡片：A股走同花顺 F10，港股走东方财富数据中心。

    只取数，不下判断：path / recurring_judgment / cyclical_judgment 仍要人写。
    """
    from .deepdive import fill_financials

    card = Card.load(args.market, args.code)
    source = fill_financials(card, args.periods, args.quarter_periods)
    card.updated = date.today().isoformat()
    card.save()
    track = card.financials
    print(f"{card.name}（{card.market} {card.code}）财务轨迹已更新：{source}")
    print(f"报告期：{' | '.join(track.periods)}\n")
    for name, series in track.metrics.items():
        cells = [f"{period}={series.get(period, '-')}" for period in track.periods]
        print(f"{name:18s} " + " | ".join(cells))
    if track.quarter_metrics:
        print("\n单季度口径：")
        for name in ("营业总收入", "净利润", "扣非净利润", "销售毛利率", "每股经营现金流"):
            series = track.quarter_metrics.get(name)
            if not series:
                continue
            cells = [f"{period}={series.get(period, '-')}" for period in track.quarter_periods]
            print(f"{name:18s} " + " | ".join(cells))
    print("\n待人工判断（工具不代填）：")
    print(f"  路径 path                : {track.path or '（未填）'}  → 已盈利 / 未盈利")
    print("  recurring_judgment      : 收入/毛利/现金流的变化是否由可重复的业务带来")
    print("  cyclical_judgment       : 景气反弹还是长期竞争力提升")
    print("  working_capital_note    : 应收、库存、资本开支是否与增长匹配")
    print("  path_evidence           : （未盈利路径）现金续航、里程碑、融资情景")
    return 0


def cmd_risks(args: argparse.Namespace) -> int:
    """扫描某只标的的风险公告（法律、监管、治理、资产质量）。"""
    from .risk import scan_risks

    card = Card.load(args.market, args.code)
    events = scan_risks(card.code, card.name, since_days=args.days, market=card.market)
    if not events:
        print(f"{card.name}（{card.market} {card.code}）：近 {args.days} 天未发现风险类公告标题"
              "（不等于没有风险：关键词扫描会漏，也读不出公告正文里的问题）")
        return 0
    print(f"{card.name}（{card.market} {card.code}）风险类公告 {len(events)} 条：\n")
    for event in events:
        print(f"  {event}")
    return 0


def cmd_hk_discover(args: argparse.Namespace) -> int:
    """港股候选发现：盈警/盈喜（--source alerts）或业绩公告（--source results）。"""
    from .hk import discover, discover_by_financials, discover_by_results

    if args.source == "results":
        candidates = discover_by_results(since_days=args.days, limit=args.limit)
        source_note = "业绩公告（强制披露，覆盖全市场）"
    elif args.source == "financials":
        candidates = discover_by_financials(args.date or "2026-06-30", limit=args.limit)
        source_note = f"财务同比变化（报告期 {args.date or '2026-06-30'}，首次抓取约 8 分钟，落盘缓存）"
    else:
        candidates = discover(since_days=args.days, limit=args.limit)
        source_note = "盈利警告/正面盈利预告/业绩预告（港股不强制预告，但很多公司会主动发）"
    if not candidates:
        print("没有符合条件的港股候选。缺失不等于没有机会——先核对时间窗口与公告类别。")
        return 0
    print(f"港股候选 {len(candidates)} 只（近 {args.days} 天 · {source_note}，按公告时间倒序）\n")
    for c in candidates:
        cap = f"{c.market_cap / 1e8:.0f}亿" if c.market_cap else "—"
        arrow = {"正向": "▲", "负向": "▼", "混合": "◆", "待判读": "·"}.get(c.direction, "·")
        print(f"{arrow} {c.code} {c.name:10s} {c.direction:4s} {c.event[:24]:26s} "
              f"市值{cap:>7s} 价{c.price:>8.2f} 成交{c.turnover / 1e8:>6.2f}亿 每手{c.lot_size or '—'}")
        print(f"    {c.published}｜换手 {c.turnover_rate}%｜{c.direction_note}")
        print(f"    {c.detail_url}")
        for note in c.notes:
            print(f"    ⚠ {note}")
    print("\n每手股数已从行情取到，下单前仍需按交易所资料复核；"
          "业绩公告本身不是变化信号，数字要回原文或财务接口比对。")
    return 0


def cmd_governance(args: argparse.Namespace) -> int:
    """治理与筹码结构扫描：股东户数、股权质押、诉讼、担保。"""
    from .governance import scan

    card = Card.load(args.market, args.code)
    items = scan(card.code, card.name)
    if not items:
        print(f"{card.name}（{card.market} {card.code}）：未取到治理数据。"
              "缺口不等于没有风险——巨潮这几个接口只覆盖已归集的披露，"
              "仲裁、质押存量等要靠公告扫描补。")
        return 0
    print(f"{card.name}（{card.market} {card.code}）治理与筹码：\n")
    for item in items:
        print(f"  [{item.severity}] {item.category}：{item.detail}")
        print(f"      来源 {item.source}")
    print("\n口径提醒：巨潮接口为二手归集数据，结论前需回原始公告核对；"
          "诉讼统计不含仲裁，质押只覆盖已归集的新增记录。")
    return 0


def cmd_segments(args: argparse.Namespace) -> int:
    """分产品/行业收入与毛利：把「增长从哪来」拆成四象限。"""
    from .segments import compare, fetch_segments

    rows = fetch_segments(args.code, args.market)
    if not rows:
        print(f"{args.code}：没有取到主营构成数据。")
        return 0
    periods = sorted({r.report_date for r in rows}, reverse=True)
    print(f"{args.code} 主营构成：{len(rows)} 行，最近报告期 {periods[:3]}\n")
    for kind in ("按产品", "按行业"):
        changes = compare(rows, kind)
        if not changes:
            continue
        print(f"--- {kind}（最新报告期 vs 去年同期）")
        for change in sorted(changes, key=lambda c: -(c.income_yoy or 0))[:args.limit]:
            income = "—" if change.income_yoy is None else f"{change.income_yoy:+.1f}%"
            margin = "—" if change.margin_change is None else f"{change.margin_change:+.2f}pct"
            print(f"  {change.item[:16]:18s} 收入同比 {income:>10s}  毛利率变动 {margin:>10s} | {change.verdict}")
        print()
    print("这是代理判断，不是量价拆分：真正的单价×销量只在定期报告正文里，本工具拿不到，")
    print("结论前需回原文核对；主营构成只到半年报/年报频率。")
    return 0


def cmd_business(args: argparse.Namespace) -> int:
    """港股经营回顾逐期对比：港股没有分部数字，但经营回顾正文是中文可读的。"""
    from .hk_business import diff_reviews, fetch_reviews

    reviews = fetch_reviews(args.code, args.market)
    if not reviews:
        print(f"{args.code}：没有取到经营回顾。")
        return 0
    print(f"{args.code} 经营回顾 {len(reviews)} 期（最近 {reviews[0].period}）")
    diff = diff_reviews(reviews)
    if not diff:
        print("  没有去年同期可对比。")
        return 0
    print(f"  对比 {diff.prior_period} → {diff.period}，篇幅 {diff.length_change:+d} 字")
    changed = {k: v for k, v in diff.theme_delta.items() if v}
    print(f"  主题词频变化：{changed or '无明显变化'}")
    if diff.numbers:
        print("  本期数字：")
        for item in diff.numbers[:8]:
            print(f"    · {item}")
    if diff.new_phrases:
        print("  新增表述：")
        for phrase in diff.new_phrases[:5]:
            print(f"    + {phrase[:150]}")
    if diff.dropped_phrases:
        print("  消失表述：")
        for phrase in diff.dropped_phrases[:4]:
            print(f"    - {phrase[:150]}")
    print("\n这是管理层自述，不是第三方数据；数字要回原文核对。")
    return 0


def cmd_exclude(args: argparse.Namespace) -> int:
    """把一只候选标记为「不看了」，并记下理由（可撤销）。"""
    from .excluded import exclude, unexclude

    if args.remove:
        if unexclude(args.market, args.code):
            print(f"{args.market} {args.code} 已放回待立项")
        else:
            print(f"{args.market} {args.code} 不在排除清单里")
        return 0
    item = exclude(args.market, args.code, args.reason or "")
    print(f"{args.market} {args.code} 已排除（{item.day}）"
          + (f"｜理由：{item.reason}" if item.reason else ""))
    print("待立项清单下次不再出现它；改主意用 `unexclude` 放回。")
    return 0


def cmd_board(args: argparse.Namespace) -> int:
    """研究看板：谁该被研究，按优先级排好。

    到期必看 > 临近复核 > 观察池 > 待立项。前三类由卡片上的日期与状态定，
    最后一类由发现层提议、由人决定是否立项。
    """
    from .board import build_board, new_candidates

    cards = _load_all_cards()
    items = build_board(cards, horizon_days=args.horizon)
    fresh: list = []
    if args.new:
        from .discover import discover as a_discover
        from .hk import discover as hk_discover

        try:
            a_candidates, _stats = a_discover(args.period, args.days, args.limit)
        except Exception as exc:
            print(f"A 股发现层未取到候选：{exc}")
            a_candidates = []
        try:
            hk_candidates = hk_discover(since_days=args.days, limit=args.limit)
        except Exception as exc:
            print(f"港股发现层未取到候选：{exc}")
            hk_candidates = []
        fresh = new_candidates(a_candidates, hk_candidates)
        # 已经有卡片的票不该再出现在「待立项」里——它是待复核项，不是新对象
        existing = {(card.market, card.code) for card in cards}
        fresh = [item for item in fresh
                 if (item.market, item.code) not in existing]
    if not items and not fresh:
        print("看板是空的。没有卡片，也没有新候选。")
        return 0
    current = None
    for item in items + fresh:
        if item.bucket != current:
            current = item.bucket
            print(f"\n=== {current}")
        mark = "!" if item.overdue else " "
        print(f" {mark} {item.market} {item.code} {item.name:10s} "
              f"[{item.card_status or item.status}] {item.reason}")
        if item.due:
            print(f"      到期 {item.due}")
    counts: dict[str, int] = {}
    for item in items + fresh:
        counts[item.bucket] = counts.get(item.bucket, 0) + 1
    summary = "｜".join(f"{k} {v}" for k, v in counts.items())
    try:
        from .excluded import list_exclusions

        dropped = list_exclusions()
        if dropped:
            summary += f"｜已排除 {len(dropped)}"
    except Exception:
        pass
    print("\n小结：" + summary)
    print("「到期复核」里的条目不是建议，是已经欠下的功课；「待立项」由你决定要不要立项。")
    return 0


def cmd_backtest(args: argparse.Namespace) -> int:
    """§51 基线检验：强预告组相对对照组的持有期收益，以及参数敏感性。"""
    from .backtest import run_backtest, sensitivity

    result = run_backtest(args.period, hold_days=args.hold, threshold=args.threshold,
                          sample=args.sample, runup_filter=args.runup_filter)
    print(f"=== 事件研究｜报告期 {result.event_date}｜持有 {result.hold_days} 个交易日"
          f"｜门槛 {result.threshold:.0f}%｜池 {result.universe_size} 只")
    print("（事件日 = 各公司自己的业绩预告公告日，避免固定事件日带来的定价不对称）\n")
    for name, stats in result.groups.items():
        if not stats.get("n"):
            print(f"  {name:16s} 样本不足")
            continue
        print(f"  {name:16s} n={stats['n']:>3d} 中位 {stats['median']:>7}% 均值 {stats['mean']:>7}% "
              f"胜率 {stats['win_rate']:>5}% 最差十分位 {stats['p10']:>7}%")
    if result.excess:
        print("\n  超额：" + "｜".join(f"{k} {v}" for k, v in result.excess.items()))
    for note in result.notes:
        print(f"  注：{note}")
    if args.sensitivity:
        print("\n=== 参数敏感性（结论若在参数变动下翻转，就不算数）")
        print(f"  {'持有':>5s} {'门槛':>6s} | {'强预告 n/中位/胜率':>22s} | {'对照 n/中位/胜率':>22s} | 中位超额")
        for row in sensitivity(args.period, thresholds=(30.0, 50.0, 100.0),
                               holds=(10, 20, 60), sample=args.sample):
            strong = row["groups"].get("强预告组", {})
            control = row["groups"].get("非强预告（对照）", {})
            excess = row["excess"].get("强预告 − 对照（中位数）")
            print(f"  {row['hold_days']:>5d} {row['threshold']:>5.0f}% | "
                  f"{strong.get('n')}/{strong.get('median')}/{strong.get('win_rate')} | "
                  f"{control.get('n')}/{control.get('median')}/{control.get('win_rate')} | {excess}")
    return 0


def cmd_portfolio(args: argparse.Namespace) -> int:
    """§51 组合层检验：按交易约束跑组合，看净值、回撤、现金占比、错过率与费用。"""
    from .portfolio import PortfolioConfig, run_portfolio_test

    config = PortfolioConfig(initial_capital=args.capital, max_positions=args.max_positions,
                             position_pct=args.position_pct, cash_floor_pct=args.cash_floor,
                             hold_days=args.hold, max_drawdown=args.max_drawdown,
                             apply_drawdown_rule=not args.no_drawdown_rule,
                             force_exit_on_drawdown=args.force_exit)
    periods = ("2025-06-30", "2025-12-31", "2026-03-31", "2026-06-30")
    if args.per_period:
        print("分期拆解（每期独立起算 10 万）——合并数字会掩盖收益集中在单一市场环境\n")
        print(f"{'报告期':>12s} | {'总收益':>7s} {'最差回撤':>8s} {'交易':>4s} {'覆盖率':>7s} | "
              f"{'随机基线':>8s} {'基线回撤':>8s}")
        for period in periods:
            result = run_portfolio_test(periods=(period,), threshold=args.threshold,
                                        min_amount=args.min_amount, config=config)
            if "error" in result:
                continue
            event, base = result["event"], result["baseline"]
            print(f"{period:>12s} | {event['total_return']:>6}% {event['max_drawdown']:>7}% "
                  f"{event['trades']:>4d} {event['coverage']:>6}% | {base['total_return']:>7}% "
                  f"{base['max_drawdown']:>7}%")
        print()
    result = run_portfolio_test(periods=periods, threshold=args.threshold,
                                min_amount=args.min_amount, config=config,
                                market_baseline=args.market_baseline)
    if "error" in result:
        print(result["error"])
        return 1
    event, base = result["event"], result["baseline"]
    index_return = result.get("index_return")
    print(f"组合层检验｜事件 {result['events']} 个｜本金 {config.initial_capital:,.0f}"
          f"｜最多 {config.max_positions} 只｜单只 {config.position_pct:.0%}"
          f"｜现金下限 {config.cash_floor_pct:.0%}｜持有 {config.hold_days} 日")
    print("含佣金（万2.5，最低 5 元）、印花税（千1，卖出）、双边各 0.2% 滑点、100 股整手\n")
    header = (f"{'组合':>12s} {'交易':>4s} {'总收益':>8s} {'最差回撤':>8s} {'现金占比':>8s} {'胜率':>6s} "
              f"{'费用':>9s} {'覆盖率':>7s} {'选中中位':>9s} {'全池中位':>9s}")
    print(header)
    rows = [("强预告组合", event), ("池内随机基线", base)]
    market = result.get("market_baseline")
    if market:
        rows.append(("全市场随机基线", market))
    for label, item in rows:
        print(f"{label:>12s} {item['trades']:>4d} {item['total_return']:>7}% {item['max_drawdown']:>7}% "
              f"{item['cash_ratio']:>7}% {item['win_rate']:>5}% {item['fee_total']:>9,.0f} "
              f"{item['coverage']:>6}% {str(item['selection_median']):>9s} {str(item['pool_median']):>9s}")
    if index_return is not None:
        print(f"\n同期沪深300：{index_return * 100:+.2f}%")
    print(f"因整手或资金买不到的次数：强预告 {event['skipped_unaffordable']}｜"
          f"基线 {base['skipped_unaffordable']}")
    print("\n两条基线含义不同：**池内随机**是「发了预告但变动不达标」的公司，那批本身"
          "就是坏消息集合；**全市场随机**才是「有没有 alpha」该问的基线。")
    print("\n「覆盖率」= 买到的候选 / 候选总数（受最多持 5 只与资金约束限制）；"
          "「选中中位」= 买到的那些的持有期收益中位数，「全池中位」= 全体候选的中位数——"
          "两者的差才是「挑得准不准」。「现金占比」= 平均闲置现金占本金，小资金的真实约束会体现在这里。")
    print("局限：退市与停牌样本缺失（幸存者偏差）、池子未按市值区间过滤（前视）、"
          "预告本身有选择性、只有 4 个报告期。")
    return 0


def cmd_context(args: argparse.Namespace) -> int:
    """把资本轨迹与同业对照写进卡片。"""
    from .deepdive import fill_context

    card = Card.load(args.market, args.code)
    capital, peers = fill_context(card)
    card.updated = date.today().isoformat()
    card.save()
    capital_data = card.capital
    print(f"{card.name}（{card.market} {card.code}）资本轨迹与同业对照已更新")
    print(f"  报告期 {capital.periods[0] if capital.periods else '—'}"
          f"｜资本开支 {capital_data['capex_label']}"
          f"｜经营现金流 {capital_data['operating_cf_label']}"
          f"｜自由现金流 {capital_data['fcf_label']}")
    print(f"  在建工程 {capital_data['construction_label']}｜固定资产 {capital_data['fixed_assets_label']}")
    print(f"  同业排名 {peers.rank or '—'}｜PE-TTM {peers.rows.get('市盈率-TTM') or '—'}"
          f"｜26E {peers.rows.get('市盈率-26E') or '—'}｜PB {peers.rows.get('市净率-MRQ') or '—'}")
    for note in capital.notes + peers.notes:
        print(f"  ⚠ {note}")
    return 0


def cmd_expectations(args: argparse.Namespace) -> int:
    """把分析师预期写进卡片：与公司自述并排看。"""
    from .deepdive import fill_expectations

    card = Card.load(args.market, args.code)
    expectation = fill_expectations(card)
    card.updated = date.today().isoformat()
    card.save()
    print(f"{card.name}（{card.market} {card.code}）分析师预期已更新")
    print(f"  覆盖机构 {expectation.coverage} 家｜最新评级 {expectation.latest_rating or '—'}"
          f"｜目标价 {expectation.target_price or '—'}")
    for row in expectation.eps_forecast[:2]:
        print(f"  {row.get('年度')} 年 EPS 均值 {row.get('均值')}（区间 {row.get('最小值')}–{row.get('最大值')}），"
              f"行业平均 {row.get('行业平均数')}")
    for row in expectation.ratings[:3]:
        print(f"  研报 {row.get('日期')}：{row.get('标题')}")
    for note in expectation.notes:
        print(f"  ⚠ {note}")
    return 0


def cmd_industry(args: argparse.Namespace) -> int:
    """同业共振：判断这是行业性变化还是公司自己的变化。

    --map 只看某报告期全池子的行业共振地图；给了 --code 则算这只票的共振并写进卡片。
    """
    from datetime import date as _date

    from .backtest import forecasts_by_report_period, primary_rows
    from .deepdive import fill_industry
    from .industry import resonance_report

    if args.map:
        period = _date.fromisoformat(args.period)
        rows = primary_rows(forecasts_by_report_period(period))
        if not rows:
            print(f"{period} 报告期没有取到预告数据")
            return 1
        report = resonance_report(period, rows, threshold=args.threshold)
        print(f"报告期 {period}｜预告池 {report['pool']} 家"
              f"｜业绩改善 {report['up_pool']} 家（占 {report['market_up_rate']}%）"
              f"｜全市场预告渗透率 {report['market_penetration']}%\n")
        print("行业改善共振（相对倍数 = 行业改善率 / 全市场改善率）")
        print(f"{'行业':<14}{'发预告':>6}{'行业家数':>8}{'改善':>6}{'恶化':>6}"
              f"{'改善率%':>9}{'相对倍数':>9}{'渗透率%':>9}")
        for item in report["industries"][:15]:
            print(f"{item['industry']:<14}{item['with_forecast']:>6}{item['members']:>8}"
                  f"{item['up']:>6}{item['down']:>6}{item['up_rate']:>9}"
                  f"{item['lift']:>9}{item['penetration']:>9}")
        print(f"\n口径：业绩预告只对大幅变动的公司强制披露，所以池子里的每一家都已是一次自选择；"
              f"这里比较的是**方向是否一致**，不是幅度大小。"
              f"来源：{report['source']}")
        return 0

    card = Card.load(args.market, args.code)
    resonance = fill_industry(card, period=args.period,
                              threshold=args.threshold, level=args.level)
    card.updated = date.today().isoformat()
    card.save()
    print(f"{card.name}（{card.market} {card.code}）同业共振已更新")
    if isinstance(resonance, dict):        # 港股口径：字段少，只能内部横比
        print(f"  行业（东财口径）：{resonance['industry'] or '—'}")
        print(f"  同行业发预告 {resonance['peers_with_forecast']} 家，其中同向 "
              f"{resonance['peers_same_sign']} 家（正向 {resonance['peers_up']}／负向 {resonance['peers_down']}）")
        print(f"  判定：**{resonance['verdict']}**　{resonance['note']}")
        print(f"  {resonance['caveat']}")
        return 0
    print(f"  报告期 {resonance.report_period}｜申万{ {'first': '一级', 'second': '二级'}[args.level] }行业：{resonance.industry or '—'}"
          f"（行业 {resonance.industry_members} 家）")
    print(f"  同行业发预告 {resonance.peers_with_forecast} 家，其中同向 "
          f"{resonance.peers_same_sign} 家（改善 {resonance.peers_up}／恶化 {resonance.peers_down}）")
    print(f"  同向率 {resonance.same_sign_rate * 100:.1f}%｜全市场同向率 "
          f"{resonance.market_same_sign_rate * 100:.1f}%｜相对倍数 {resonance.lift:.2f}")
    print(f"  行业预告渗透率 {resonance.penetration * 100:.1f}%｜全市场 {resonance.market_penetration * 100:.1f}%"
          f"｜行业同向幅度中位 {resonance.median_change_industry}%／全市场 {resonance.median_change_market}%")
    print(f"  判定：**{resonance.verdict}**　{resonance.note}")
    if resonance.same_sign_peers:
        print("  同向的同业：" + "、".join(
            f"{p['code']}({p['change']:+.0f}%)" for p in resonance.same_sign_peers[:8]))
    return 0


def cmd_recommend(args: argparse.Namespace) -> int:
    """推荐清单：先看哪个、为什么、下一步做什么。"""
    from .analysts import fetch as fetch_expectations
    from .discover import discover
    from .recommend import build, render

    capital = args.capital
    position_pct = args.position_pct
    if not capital:
        # 账户规模是发现层的一等输入：不给数字就按 account.json 里的算，
        # 否则「买不买得进」这一栏永远是空的，等于没做
        account_file = Path(__file__).resolve().parent.parent / "account.json"
        if account_file.exists():
            try:
                account = json.loads(account_file.read_text(encoding="utf-8"))
                capital = float(account.get("capital_cny") or 0)
                position_pct = float(account.get("max_position_pct") or position_pct)
            except (ValueError, OSError):
                pass
    candidates, stats = discover(args.period, args.since_days, args.limit,
                                capital=capital, position_pct=position_pct)
    if not candidates:
        print("没有符合条件的候选。缺失不等于没有机会——先核对数据源与筛选口径。")
        return 0
    recommendations = build(candidates, with_analysts=not args.no_analysts)
    scope = f"账户本金 {capital:,.0f} 元、单只上限 {position_pct:.0%}" if capital else "未设账户"
    print(f"推荐清单 {len(recommendations)} 只（报告期 {args.period}｜{scope}）\n")
    print(render(recommendations))
    print("这是「该看哪几张卡片」的清单，不是买入名单，也不是「先买哪个」的排序——"
          "完整池上的检验里，候选内部的四种排序**随机反而最好**"
          "（见 docs/backtest-v5.md），排序只是可读性安排。")
    print("卡片状态、证据等级与账户检查才决定能否进入持仓研究；"
          "无机构覆盖与买不进的候选已单独标出。")
    return 0


def _odds_screen(period: str, cap_min: float, cap_max: float, runup_max: float,
                 target_pe: float) -> dict:
    """跑一遍 odds 的结构条件筛选，返回各层数量与通过集（cmd_odds 与 discover-new 共用）。"""
    from datetime import date as _date
    from datetime import timedelta as _timedelta

    from .backtest import (forecasts_by_report_period, load_prices,
                           prefetch_prices, primary_rows)
    from .odds import evaluate, inflection_type, load_snapshots, prefilter_cap

    report_date = _date.fromisoformat(period)
    rows = primary_rows(forecasts_by_report_period(report_date))
    typed = [row for row in rows if inflection_type(row) != "其他"]
    if not typed:
        return {"rows": rows, "typed": [], "hits": []}
    codes = sorted({str(row.get("SECURITY_CODE") or "").strip() for row in typed
                    if str(row.get("SECURITY_CODE") or "").strip()})
    notices = sorted({str(row.get("NOTICE_DATE") or "")[:10] for row in typed
                      if str(row.get("NOTICE_DATE") or "")[:10]})
    snapshots = load_snapshots([("A", code) for code in codes])
    prefiltered = prefilter_cap(snapshots, codes, cap_min, cap_max)
    start = _date.fromisoformat(notices[0]) - _timedelta(days=400)
    end = _date.fromisoformat(notices[-1]) + _timedelta(days=20)
    if prefiltered:
        prefetch_prices(prefiltered, start, end)
    prices_map = {code: load_prices(code, start, end) for code in prefiltered}
    from .odds import recover_screen_prices
    recovered = recover_screen_prices(prices_map, typed, start, min(end, _date.today()))
    evaluated = evaluate(typed, snapshots, prices_map, cap_min=cap_min,
                                    cap_max=cap_max, runup_max=runup_max,
                                    target_pe=target_pe)
    uncovered = [hit.code for hit in evaluated if hit.code in prices_map and
                 (not prices_map[hit.code] or not hit.notice or
                  not prices_map[hit.code][0]["day"] < hit.notice <= prices_map[hit.code][-1]["day"])]
    hits = [hit for hit in evaluated if hit.passes and not hit.short_lookback]
    return {"rows": rows, "typed": typed, "snapshots": snapshots,
            "prefiltered": prefiltered, "hits": hits, "evaluated": evaluated,
            "sina_recovered": recovered, "uncovered": uncovered}


def cmd_odds(args: argparse.Namespace) -> int:
    """高赔率候选清单：结构条件筛选 + 「10 倍需要什么为真」的拆解。

    结构条件 ≠ 上涨概率：这是把「1 年内 5-10 倍在结构上需要什么前提」摆到
    人面前，历史基础率见 docs/odds-v1.md。
    """
    from .excluded import is_excluded
    from .odds import DEFAULT_TARGET_PE

    data = _odds_screen(args.period, args.cap_min * 1e8, args.cap_max * 1e8,
                        args.runup_max, args.target_pe)
    rows, typed, hits = data["rows"], data["typed"], data["hits"]
    if not typed:
        print(f"{args.period} 报告期没有扭亏/减亏/预增类预告行。")
        return 0
    snapshots, prefiltered = data["snapshots"], data["prefiltered"]
    visible = [hit for hit in hits if not is_excluded("A", hit.code)]
    skipped = len(hits) - len(visible)

    print(f"高赔率候选 {len(visible)} 只（报告期 {args.period}｜公告日市值 "
          f"{args.cap_min:.0f}-{args.cap_max:.0f} 亿｜近一年涨幅 <{args.runup_max * 100:.0f}%"
          f"｜扭亏/减亏/预增）")
    print(f"池子 {len(rows)} 行 → 拐点有效 {len(typed)} → 快照 {len(snapshots)} → "
          f"预筛带内 {len(prefiltered)} → 通过 {len(hits)}"
          + (f"（另跳过已排除 {skipped}）" if skipped else ""))
    print("\n**这是结构条件筛选，不是上涨概率预测**：1 年内 5-10 倍是极小概率事件，"
          "历史基础率与两组对照见 docs/odds-v1.md。")
    print("「10x 需要什么为真」= 走完倍数所需的年化正常化利润（市值×10/目标PE），"
          "与当前预告轨迹的差距——差距是可核对的事实，不是预测。\n")

    order = {"扭亏": 0, "减亏": 1, "预增": 2}
    for hit in sorted(visible, key=lambda h: (order.get(h.inflection, 9),
                                              -(h.cap_at or 0)))[:args.limit]:
        cap = f"{hit.cap_at / 1e8:.0f}亿" if hit.cap_at else "—"
        runup = f"{(hit.runup or 0) * 100:+.0f}%" + ("（短窗口）" if hit.short_lookback else "")
        print(f"{hit.inflection} {hit.code} {hit.name:10s} 公告 {hit.notice}"
              f"｜市值 {cap}｜近一年 {runup}")
        if hit.predict_lower is not None:
            track = f"预告下限 {hit.predict_lower / 1e8:.2f} 亿"
            if hit.annualized:
                track += f"（年化 {hit.annualized / 1e8:.2f} 亿）"
            print(f"    {track}")
        if hit.needed_10x:
            needed = f"10x 需要年化利润 {hit.needed_10x / 1e8:.0f} 亿（{hit.target_pe:.0f}x PE）"
            if hit.gap_10x:
                needed += f"，当前轨迹差 {hit.gap_10x:.1f} 倍"
            else:
                needed += "；尚无正利润基准，须人工补盈利路径与融资情景"
            print(f"    {needed}")
    if len(visible) > args.limit:
        print(f"\n（还有 {len(visible) - args.limit} 只未展示；排序只是可读性安排，"
              "不是「先买哪个」——候选内部排序已被检验否定，见 docs/backtest-v5.md）")
    print("\n每只都要走卡片流程（单季拆解、行业共振、治理与风险、反证），"
          "仓位按账户层小仓多注（20×5%）执行；这一层不产生「先买哪个」。")
    return 0


def cmd_deep_dive(args: argparse.Namespace) -> int:
    """一键灌卡：一张卡片补齐全部数据面，人只做判断题。

    行情/财务/参考线/预期/资本轨迹/行业共振写进卡片；风险公告、增减持、
    治理（港股为经营回顾对比）作为原始扫描打印出来并留痕进卡片。
    每一面成功就立刻保存；哪一面失败会明确打出来——那张卡对应的这一块
    还是上一次的数据。判断字段工具不代填，check 会拦。
    """
    from .deepdive import deep_dive, scan_outputs

    result = deep_dive(args.market, args.code, period=args.period,
                       with_scan=not args.no_scan, days=args.days)
    card = result.card
    marks = {"ok": "✓", "fail": "✗", "skip": "·", "scan": "▸"}
    print(f"{card.name}（{card.market} {card.code}）deep-dive：")
    for step in result.steps:
        note = f" — {step.note}" if step.note else ""
        print(f"  {marks.get(step.status, ' ')} {step.face}{note}")
    if result.failed:
        print(f"\n{len(result.failed)} 个面失败：这些面在卡片里仍是上一次的数据。")
    if not args.no_scan:
        print("\n── 以下需要人工过目（原始扫描，不是结论）──\n")
        for title, lines in scan_outputs(card, days=args.days):
            print(title)
            for line in lines:
                print(line)
            print()
    track = card.financials
    print("待人工判断（工具不代填，check 会拦）：")
    print(f"  路径 path           : {track.path or '（未填）'}  → 已盈利 / 未盈利")
    print("  recurring_judgment  : 收入/毛利/现金流的变化是否由可重复的业务带来")
    print("  cyclical_judgment   : 景气反弹还是竞争力提升")
    print("  情景（基准/乐观/失败）与反证、失效条件：写不出来就说明这一关没过")
    print(f"\n下一步：python -m research.cli show {card.market} {card.code}"
          f" ｜ check {card.market} {card.code}")
    return 1 if result.failed else 0


def cmd_note(args: argparse.Namespace) -> int:
    """单张卡片 → 小红书笔记样式 HTML（只渲染卡片里已有的数据）。"""
    from .note import note_fragment, save_document

    card = Card.load(args.market, args.code)
    # 人话版结论每次重算：它读的是卡片上会变的东西（催化剂过没过期、大盘状态、
    # 新扫到的增减持），只在 analyze 时算一次会停在旧结论上
    from .plain import plain_conclusion

    fresh = plain_conclusion(card)
    if fresh != (card.plain or {}):
        card.plain = fresh
        card.save()
    fragment = note_fragment(card)
    from pathlib import Path as _Path

    default = _Path(__file__).resolve().parent.parent / "cards" / "notes" / \
        f"{card.market}_{card.code}.html"
    path = _Path(args.out) if args.out else default
    save_document(fragment, path, f"{card.name}（{card.market} {card.code}）研究笔记")
    print(f"{card.name}（{card.market} {card.code}）笔记 → {path}")
    print("只渲染卡片里已有的数据：缺的面（如未 deep-dive 的扫描留痕）不会编造。")
    return 0


def cmd_notebook(args: argparse.Namespace) -> int:
    """全部卡片 → 一页小红书信息流式汇总 HTML。"""
    from pathlib import Path as _Path

    from .note import notebook_fragment, save_document

    cards = _load_all_cards()
    if not cards:
        print("还没有卡片。")
        return 0
    fragment = notebook_fragment(cards)
    default = _Path(__file__).resolve().parent.parent / "cards" / "notes" / "index.html"
    path = _Path(args.out) if args.out else default
    save_document(fragment, path, "小资金研究台 · 观察池信息流", dark=True)
    order = {"持仓研究": 0, "观察": 1, "降级": 2, "淘汰": 3}
    ranked = sorted(cards, key=lambda c: (order.get(c.status, 9), c.code))
    print(f"研究台汇总 {len(ranked)} 张卡片 → {path}")
    for card in ranked:
        print(f"  {card.status:4s} {card.market} {card.code} {card.name}")
    return 0


def cmd_sentinel(args: argparse.Namespace) -> int:
    """哨兵：对照行动条件检查全部卡片，命中触发器则推通知。

    检查的是低频数据（快照/日线/盯价）。盘中由本机 launchd 每 30 分钟跑一次
    （scripts/install_sentinel.sh）；休市或还没开盘、没有新行情时自动跳过。
    未配置任何通知渠道时只打印不发——先把触发器摆到眼前。
    """
    from .sentinel import LIST_FINGERPRINT, check_cards, dedupe, notify_alerts

    cards = _load_all_cards()
    if not cards:
        print("还没有卡片。")
        return 0
    alerts, checked = check_cards(cards)
    if not checked:
        print("今天还没有新行情（休市或还没开盘），本轮不检查。")
        return 0
    # 清单变化自带对比状态，不走触发器的去重
    list_alerts = [a for a in alerts if a.fingerprint == LIST_FINGERPRINT]
    fresh, silent = dedupe([a for a in alerts if a.fingerprint != LIST_FINGERPRINT])
    fresh = list_alerts + fresh
    print(f"哨兵检查 {checked} 张卡片：命中 {len(alerts)} 条"
          f"（新触发 {len(fresh)}，持续状态静默 {len(silent)}）\n")
    for alert in fresh:
        print(f"  ▶ {alert.line()}")
    for alert in silent:
        print(f"  · 已提醒过，静默：{alert.line()}")
    if not alerts:
        print("  （无触发：异动线、相对强度、催化剂、盯价、清单都安静）")
        return 0
    results = notify_alerts(fresh) if fresh else []
    if results:
        print("\n通知：")
        for line in results:
            print(f"  {line}")
    elif not fresh:
        print("\n全部为持续状态，未推送（状态变化时才会再响）。")
    else:
        print("\n未配置通知渠道（环境变量），只打印未推送。")
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    """分析一只标的：人话版结论 +（配了 LLM）多空对辩。

    人话版只重组卡片里已有的事实，不引入新数字；专业分析过程原样保留
    在卡片里（show 命令看全文）。
    """
    from .llm import analyze
    from .plain import plain_conclusion

    card = Card.load(args.market, args.code)
    result = analyze(card)
    plain = result["plain"]
    card.plain = plain
    if result.get("debate"):
        card.debate = result["debate"]
        card.market_context.pop("debate_failed_at", None)
    card.updated = date.today().isoformat()
    card.save()

    print(f"=== {card.name}（{card.market} {card.code}）人话版 ===\n")
    print(f"结论：{plain['one_line']}\n")
    if plain["facts"]:
        print("事实（同一批数据的通俗说法）：")
        for fact in plain["facts"]:
            print(f"  · {fact}")
        print()
    if plain["watch"]:
        print("该看什么：")
        for line in plain["watch"]:
            print(f"  · {line}")
        print()
    if plain["decide"]:
        print("什么时候该改主意：")
        for line in plain["decide"]:
            print(f"  · {line}")
        print()
    if result.get("debate"):
        debate = result["debate"]
        print("--- 多空对辩（模型，只用卡片事实）---")
        print(f"多方：{debate['bull']}\n")
        print(f"空方：{debate['bear']}\n")
        print(f"合成：{debate['verdict']}")
        for check in debate["checks"]:
            print(f"  · {check}")
        print(f"（模型：{debate['source']}）")
    elif result.get("debate_error"):
        print(f"多空对辩未完成：{result['debate_error']}")
        print("（未配置 LLM_API_KEY 时只用规则人话版；配置后重跑本命令即可）")
    print(f"\n专业分析全文：python -m research.cli show {card.market} {card.code}")
    return 0


def _debate_one(card: Card, *, compact=False) -> tuple:
    """给一张卡跑多空对辩并写回卡片。返回（是否成功，结论或失败原因）。"""
    from .llm import analyze

    result = analyze(card, compact=True) if compact else analyze(card)
    card.plain = result["plain"]
    debate = result.get("debate") or {}
    # 结论为空的也算失败：不能用一次空结果覆盖卡片上原有的对辩
    if not str(debate.get("verdict") or "").strip():
        return False, f"对辩未完成：{result.get('debate_error') or '合成结论为空'}"
    card.debate = result["debate"]
    card.market_context.pop("debate_failed_at", None)
    card.updated = date.today().isoformat()
    card.save()
    return True, card.debate.get("verdict", "")


def retry_002044():
    """只恢复已核实的这次失败。生产工作流禁止重跑旧 SHA。"""
    import time
    from . import llm
    from .freshness import recent, source_problems

    card = Card.load("A", "002044")
    ctx = card.market_context
    if ((card.market, card.code) != ("A", "002044")
            or ctx.get("debate_failed_at") != "2026-12-28T13:58:20"
            or card.debate.get("as_of") != "2026-12-24"
            or llm.debate_state(card) != "stale"
            or not recent(ctx.get("as_of")) or source_problems(card)
            or not llm.configured()):
        raise SystemExit("拒绝补刷，失败记录、行情时点或模型配置已变化")
    token = llm.deadline.set(time.monotonic() + 360)
    try:
        ok, message = _debate_one(card, compact=True)
    finally:
        llm.deadline.reset(token)
    if not ok:
        for cause in ("多方论证为空", "空方论证为空", "合成结论是空的", "Timeout", "HTTPError"):
            if cause in message:
                raise SystemExit(f"A 002044 {cause}，保留旧判断")
        raise SystemExit("A 002044 补刷失败，保留旧判断")
    print("A 002044 已补刷", card.debate["as_of"])


def cmd_debate(args: argparse.Namespace) -> int:
    """给缺对辩、或对辩过期的卡片重跑多空对辩。

    卡片数据每天刷新，对辩结论读的是这些数，所以按日期重跑，不只是补缺。
    时间预算用完就停，剩下的下次再跑（先跑缺失的，再跑最旧的）。
    有卡片没跑成时返回 1，让流水线这一步显眼地失败，但不挡住后面的步骤。
    """
    import time

    from .llm import cards_needing_debate, configured

    if not configured():
        print("未配置 LLM_API_KEY，跳过多空对辩。")
        return 0
    todo = cards_needing_debate(_load_all_cards(), args.max_age_days)
    if not todo:
        print(f"在册卡片的对辩都在 {args.max_age_days} 天内，无需重跑。")
        return 0
    print(f"需要跑对辩的 {len(todo)} 张卡片（对辩缺失，或超过 {args.max_age_days} 天）：")
    for card in todo:
        print(f"  {card.market} {card.code} {card.name}")
    print(flush=True)
    from concurrent.futures import ThreadPoolExecutor
    from .llm import deadline

    end = time.monotonic() + args.budget_minutes * 60

    def process(card):
        now = time.monotonic()
        if end - now < 30:
            print(f"!! 预算不足，待补 {card.market} {card.code}")
            return False
        token = deadline.set(min(end, now + 360))
        try:
            print(f"== {card.name}（{card.market} {card.code}）", flush=True)
            ok, line = _debate_one(card)
            print(f"  {card.code} {'✓' if ok else '✗'} {line}", flush=True)
            if ok:
                return True
        except Exception as exc:
            print(f"  {card.code} ✗ {type(exc).__name__}")
        finally:
            deadline.reset(token)
        # 从原卡重新加载，只记失败时间，不能把未完成的判断写回去。
        from datetime import datetime
        saved = Card.load(card.market, card.code)
        saved.market_context["debate_failed_at"] = datetime.now().isoformat(timespec="seconds")
        saved.save()
        return False

    # 每个任务只写自己的卡，启动时重查总预算。默认仍串行。
    workers = getattr(args, "workers", 1)
    if workers == 1:
        results = list(map(process, todo))
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(process, todo))
    pending = [c.code for c, ok in zip(todo, results) if not ok]
    if pending:
        print("!! 对辩未完成：" + "、".join(pending))
        return 1
    return 0


def cmd_auto_judge(args: argparse.Namespace) -> int:
    """AI 自动补全判断：对判断未写完的卡片调 LLM 生成 view/情景/反证/失效条件。

    不覆盖已写的字段；log 留痕「AI 自动判断，用户可改可否决」。
    补完后 check 自动判定是否过质量门 → 过门即进推荐清单。
    """
    from .llm import fill_judgment

    cards = _load_all_cards()
    pending = [c for c in cards
               if not (c.view.strip() and c.scenarios and c.counter.strongest_failure
                       and c.invalidation)]
    if not pending:
        print("全部卡片判断已完整，无需自动补全。")
        return 0
    print(f"待补全 {len(pending)} 张卡片：")
    for card in pending:
        print(f"  {card.market} {card.code} {card.name}")
    print()
    failed = False
    for card in pending:
        print(f"== {card.name}（{card.market} {card.code}）")
        ok = fill_judgment(card)
        if ok:
            findings = validate(card)
            blocks = blocking(findings)
            level = card.derived_level()
            print(f"  ✓ 判断已写入，结论等级={level}，阻塞={len(blocks)}")
            if blocks:
                for f in blocks[:3]:
                    print(f"    阻塞：{f}")
        else:
            failed = True
            print(f"  ✗ 补全失败")
    return int(failed)


def cmd_evolve(args: argparse.Namespace) -> int:
    """AI 迭代进化：记录今日清单 → 到期的对照实际收益 → 归因因子 → 调整权重。"""
    from .evolution import WEIGHT_EVIDENCE, Evolution, Prediction, current_weights
    from .shortlist import build_shortlist

    evo = Evolution()
    from .observations import freeze
    cards = _load_all_cards()
    freeze(cards)
    shortlist = build_shortlist(cards)
    today = date.today().isoformat()
    if shortlist:
        predictions = []
        for rank, entry in enumerate(shortlist, 1):
            card = entry.card
            predictions.append(Prediction(
                day=today, code=card.code, name=card.name, market=card.market,
                rank=rank, total_score=entry.score,
                factors={factor.name: factor.signal for factor in entry.factors},
                price_at_call=float((card.market_context or {}).get("price") or 0),
                status=card.status))
        evo.log_predictions(predictions)
        print(f"今日清单已记录：{len(predictions)} 只 → cards/_journal/{today}.json")
        for prediction in predictions:
            print(f"  #{prediction.rank} {prediction.name} {prediction.total_score:+g}")
    else:
        print("今日清单为空，不记录。")

    journal = evo.load_journal()
    outcomes = evo.compute_outcomes(journal)
    print(f"\n预测日志 {len(journal)} 条，其中已持有满 60 个交易日的 {len(outcomes)} 条")
    if outcomes:
        attribution = evo.attribute(outcomes)
        if "error" in attribution:
            print(attribution["error"])
        else:
            print("\n因子归因（组间差为后续 60 日相对指数的超额收益，百分点）：")
            for name, result in attribution.items():
                if result.get("status") == "样本少":
                    print(f"  {name}: 样本少（正 {result['n_pos']}／负 {result['n_neg']}／中性 {result['n_neu']}）")
                else:
                    print(f"  {name}: {result['status']}（{result['compare']} {result['diff']:+.2f}）")
            print("只记录归因，未启用自动调权。")
    weights, generation = current_weights()
    print(f"\n当前权重（第 {generation} 代）：")
    for name, weight in weights.items():
        print(f"  {name:4s} {weight:+.1f}  {WEIGHT_EVIDENCE.get(name, '')}")
    return 0


def _as_of_day(text) -> date | None:
    """行情时间戳 → 日期。A 股是 20261123161430，港股是 2026/11/11 16:08:14。"""
    match = re.match(r"(\d{4})[/-]?(\d{2})[/-]?(\d{2})", str(text or ""))
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def cmd_health(args: argparse.Namespace) -> int:
    """数据新鲜度检查：每张卡的行情日期、各项输入有没有取到、有没有阻塞。

    给云端流水线在最后一步用：发现过期或缺失就返回 1，让这次运行显示为失败——
    以前数据面失败只会淹没在日志里，页面照常发布，看起来一切正常。
    所有活跃卡都要求 AI 对辩在有效期内：排序因子都没通过检验，对辩是清单里
    唯一区分彼此的依据，它静默停跑了十天没人知道（见 DebateTests）。
    """
    from .llm import configured, debate_stamp, debate_state
    from .shortlist import passes_gate
    from .freshness import source_problems

    cards = _load_all_cards()
    if not cards:
        print("还没有卡片。")
        return 0
    # 生产运行缺密钥也必须告警，离线检查不要求配置模型。
    # 所有环境都校验已存对辩，离线不调用模型。
    today = date.today()
    cutoff = today - timedelta(days=args.stale_days)
    problems: list[str] = []
    if os.environ.get("GITHUB_ACTIONS") == "true" and not configured():
        problems.append("生产对辩未配置模型密钥")
    print(f"{'卡片':<16}{'行情日':<12}{'状态':<6}{'RSI':>5}{'量能':>6}{'估值':>6}{'增减持':>7}"
          f"{'扫描日':<12}{'对辩':<8}{'清单'}")
    for card in sorted(cards, key=lambda c: (c.market, c.code)):
        context = card.market_context or {}
        execution = card.execution or {}
        inputs = card.inputs or {}
        scans = card.scans or {}
        quote_day = _as_of_day(context.get("as_of"))
        quote = quote_day.isoformat() if quote_day else "无"
        if quote_day is None or not cutoff <= quote_day <= today:
            problems.append(f"{card.market} {card.code} {card.name}：行情停在 {quote}")
        rsi = execution.get("rsi")
        volume = (inputs.get("volume") or {}).get("trend") or ""
        valuation = (inputs.get("valuation") or {}).get("status") or ""
        holders = inputs.get("holders")
        scanned = scans.get("as_of") or ""
        # 这两面的数据天天变，取数日期落后太久说明连续几天都没取到（偶发失败保留上一次的
        # 数据，不算问题）。线上出过：两张卡的面因接口 502 失败，旧值还在，检查没发现。
        for label, section in (("执行层（流动性/RSI）", execution), ("输入补全（估值/量能）", inputs)):
            stamp = _as_of_day(section.get("as_of"))
            if stamp is None or not cutoff <= stamp <= today:
                problems.append(f"{card.market} {card.code} {card.name}：{label}的数据停在 "
                                f"{section.get('as_of') or '从未'}")
        if card.market == "A":
            if rsi is None:
                problems.append(f"{card.market} {card.code} {card.name}：RSI 没取到")
            if not volume:
                problems.append(f"{card.market} {card.code} {card.name}：成交量趋势没取到")
            if valuation != "有数据":
                problems.append(f"{card.market} {card.code} {card.name}：估值分位{valuation or '缺失'}")
            if holders is None:
                problems.append(f"{card.market} {card.code} {card.name}：股东增减持没取到")
            if not _as_of_day(scanned) or _as_of_day(scanned) < cutoff:
                problems.append(f"{card.market} {card.code} {card.name}：公告扫描停在 {scanned or '从未'}")
        if card.market == "A":
            for label, face in (("分析师", card.expectations), ("资本轨迹", card.capital)):
                stamp = _as_of_day((face or {}).get("as_of"))
                if not stamp or not cutoff <= stamp <= today:
                    problems.append(f"{card.code} {label}抓取时间过期或缺失")
        for reason in source_problems(card):
            problems.append(f"{card.market} {card.code} {card.name}：{reason}")
        in_list = passes_gate(card)
        debate_cell = "—"
        if card.status not in ("降级", "淘汰"):
            state = debate_state(card)
            stamp = debate_stamp(card.debate)
            debate_cell = {"missing": "无", "stale": f"旧{stamp or '?'}"}.get(state, stamp)
            if state != "fresh":
                what = "没有 AI 对辩" if state == "missing" else "AI 对辩已过期"
                problems.append(f"{card.market} {card.code} {card.name}：{what}")
        print(f"{card.market} {card.code}   {quote:<12}{card.status:<6}"
              f"{(f'{rsi:.0f}' if rsi is not None else '—'):>5}{(volume[:4] or '—'):>6}"
              f"{(valuation[:4] or '—'):>6}{('有' if holders is not None else '—'):>7}"
              f"{scanned:<12}{debate_cell:<8}{'在' if in_list else '不在'}")
    for market in ("A", "HK"):
        latest = max((CARD_DIR / "_intake" / market).glob("*.json"), default=None)
        if latest:
            scan = json.loads(latest.read_text())
            if scan["status"] != "完成" or scan["at"][:10] < cutoff.isoformat():
                problems.append(f"{market} 扫描异常 {scan['at']} {scan['errors']}")
    if problems:
        print(f"\n发现 {len(problems)} 处问题：")
        for line in problems:
            print(f"  · {line}")
        return 1
    print(f"\n{len(cards)} 张卡片全部正常（行情与扫描都在 {cutoff.isoformat()} 之后）。")
    return 0


# 降级/淘汰的卡片攒到这个数就提醒人工清理。不自动删：降级的记录要留着回答
# 「当时说不行的那几只，后来是不是真的不行」。
PARKED_WARN = 20
# 在册卡片（没降级、没淘汰）的上限。账户最多同时持 5 只（每只 20%），每个位置留
# 2–3 个候选就够看；没有通过检验的排序，卡越多越分散注意力。
MAX_ACTIVE_CARDS = 12


def cmd_discover_new(args: argparse.Namespace) -> int:
    """发现新候选并立项：每天最多几张、总数不超过在册上限，已有卡片或已被排除的跳过。

    这一步以前是在云端用 grep 从命令输出里抠代码再去建卡：排不进发现层前几名
    的代码永远建不出卡，8 只候选天天重试、每天白跑四十多分钟。
    """
    created: list[str] = []
    # 上限只数「在册」的卡（没降级、没淘汰）。降级的卡已经不在清单里，不该占着
    # 名额——按全部卡片数的话，卡片一满清单就只会缩、永远进不了新票。
    every = _load_all_cards()
    active = [card for card in every if card.status not in ("降级", "淘汰")]
    parked = len(every) - len(active)
    if parked >= PARKED_WARN:
        print(f"!! 降级/淘汰的卡片已有 {parked} 张：它们仍每天刷新、占流水线时间。"
              f"建议人工清理：把卡片移到 cards/_archive/（快照和预测日志里仍有记录）")
    from .intake import scan
    failed = False
    for market in ([args.market] if getattr(args, "market", None) else ["A", "HK"]):
        made, errors = scan(market, args, _load_all_cards(), CARD_DIR, _odds_screen, discover)
        created.extend(made)
        failed |= bool(errors)
    for line in created:
        print(f"新立项 {line}（下一步会自动补数据与判断）")
    if not created:
        print("没有需要新立项的候选。")
    return int(failed)


def cmd_backtest_report(args: argparse.Namespace) -> int:
    """定期回测报告：跑八期事件研究 + 组合层 + 分期拆解。"""
    import runpy

    script = Path(__file__).resolve().parent.parent / "scripts" / "backtest_report.py"
    runpy.run_path(str(script), run_name="__main__")
    return 0


def cmd_card_snapshot(args: argparse.Namespace) -> int:
    """给所有卡片打快照——卡片检验集的起点。

    「卡片状态 vs 后续表现」是前瞻检验，卡片建了多久就有多少数据可评。
    """
    from datetime import date

    from .backtest import load_prices
    from .tracking import record

    cards = _load_all_cards()
    if not cards:
        print("还没有卡片。")
        return 0
    today = date.today()

    def price_lookup(code: str, market: str):
        series = load_prices(code, today - __import__("datetime").timedelta(days=40),
                             today + __import__("datetime").timedelta(days=10))
        return series[-1]["close"] if series else None

    snapshots = record(cards, today, price_lookup)
    print(f"已记录 {len(snapshots)} 张卡片快照（{today.isoformat()}）→ cards/_snapshots/")
    from .analysts import snapshot as expectation_snapshot
    for card in cards:
        try:
            expectation_snapshot(card.code, card.name, card.market)
        except Exception:
            continue
    print("已同时记录分析师预期快照（预期变化要靠积累，快照不足两份时不会硬算）")
    for snapshot in snapshots:
        price = "—" if snapshot.price is None else f"{snapshot.price:.2f}"
        print(f"  {snapshot.market} {snapshot.code} {snapshot.name:10s} [{snapshot.status}] "
              f"价 {price} 证据 {snapshot.evidence_count} 条 哈希 {snapshot.card_hash}")
    print("\n检验集从今天开始积累。到 60 个交易日后运行 card-score 即可回看"
          "「标记为观察/降级的那些，后来表现如何」。")
    return 0


def cmd_card_score(args: argparse.Namespace) -> int:
    """回看卡片检验集：快照时的状态 vs 后续 20/60 日表现。"""
    from datetime import date, timedelta

    from .backtest import index_bars, load_prices
    from .tracking import load_snapshots, score

    snapshots = load_snapshots()
    if not snapshots:
        print("还没有快照。先运行 card-snapshot 开始积累。")
        return 0
    today = date.today()
    price_series: dict[str, list] = {}
    for snapshot in snapshots:
        if snapshot.code not in price_series:
            start = date.fromisoformat(snapshot.day) - timedelta(days=40)
            price_series[snapshot.code] = load_prices(snapshot.code, start,
                                                      today + timedelta(days=10))
    from .backtest import hk_index_bars
    first_day = min(date.fromisoformat(s.day) for s in snapshots)
    index_series = {m: (hk_index_bars if m == "HK" else index_bars)(first_day, today)
                    for m in {s.market for s in snapshots}}
    result = score(snapshots, price_series, index_series=index_series)
    print(f"快照 {len(result['rows'])} 个（快照日 {min(s.day for s in snapshots)} 起）"
          f"｜基准：A 沪深300 / HK 恒生指数\n")
    print(f"{'状态':>8s} {'n':>4s} {'可评':>4s} {'60日中位':>9s} {'60日胜率':>9s} "
          f"{'超额中位':>9s} {'跑赢':>6s}")
    for status, item in result["summary"].items():
        median = "—" if item.get("median_60") is None else f"{item['median_60']}%"
        win = "—" if item.get("win_rate_60") is None else f"{item['win_rate_60']}%"
        excess = "—" if item.get("excess_60") is None else f"{item['excess_60']}%"
        beat = item.get("beat_market_60")
        scored = item.get("scored_60", 0)
        print(f"{status:>8s} {item['n']:>4d} {scored:>4d} {median:>9s} {win:>9s} "
              f"{excess:>9s} {'—' if beat is None else f'{beat}/{scored}':>6s}")
    if index_series:
        print("\n「超额中位」= 相对同期沪深300；「跑赢」= 跑赢基准的卡片数/可评卡片数。"
              "\n样本极小，这里给的是可数的读数，不是统计结论——检验集要靠卡片自己长大。")
    print("\n逐张卡片（样本小的时候，逐条比分组有意义）：")
    print(f"{'卡片':>16s} {'快照日':>12s} {'状态':>6s} {'20日':>8s} {'超额':>8s} "
          f"{'60日':>8s} {'超额':>8s}")
    for row in sorted(result["rows"], key=lambda r: (r["day"], r["code"])):
        def fmt(key):
            value = row.get(key)
            return "—" if value is None else f"{value:+.2f}%"
        print(f"{row['name'][:15]:>16s} {row['day']:>12s} {row['status']:>6s} "
              f"{fmt('return_20'):>8s} {fmt('excess_20'):>8s} "
              f"{fmt('return_60'):>8s} {fmt('excess_60'):>8s}")
    pending = [r for r in result["rows"] if r["return_60"] is None]
    if pending:
        print(f"\n尚有 {len(pending)} 个快照未满 60 个交易日——检验集还没长成。"
              "这正是它需要时间的原因：卡片建了两天，就只能评两天。")
    return 0


def cmd_reference(args: argparse.Namespace) -> int:
    """用同花顺日线算 ATR 与 2ATR 参考失效线，写入卡片的市场数据段。

    这是参考线，不是止损保证：跳空、停牌、涨跌停都可能让参考价无法成交。
    """
    from .deepdive import fill_reference

    card = Card.load(args.market, args.code)
    levels = fill_reference(card)
    card.updated = date.today().isoformat()
    card.save()
    print(f"{card.name}（{card.market} {card.code}）参考线已更新")
    print(f"  收盘 {levels['close']}｜ATR {levels['atr']}（{levels['atr_pct']}%）"
          f"｜2ATR 参考失效线 {levels['stop_reference']}")
    print(f"  样本 {levels['bars']} 根日线，截至 {levels['last_day']}（{levels['source']}）")
    return 0


def _load_all_cards() -> list[Card]:
    if not CARD_DIR.exists():
        return []
    cards = []
    for path in sorted(CARD_DIR.glob("*.json")):
        # 下划线开头的是辅助文件（_excluded.json 等），不是卡片
        if path.name.startswith("_"):
            continue
        cards.append(Card.from_dict(json.loads(path.read_text(encoding="utf-8"))))
    return cards


def cmd_account_show(args: argparse.Namespace) -> int:
    from .account import Account, AccountError

    try:
        account = Account.load()
    except AccountError as exc:
        print_error(str(exc))
        return 1
    print(f"权益合计（人民币口径）{account.equity():,.0f}｜持仓市值 {account.position_value():,.0f}")
    print(f"A 股可用现金 {account.cash('A'):,.0f} CNY｜港股可用现金 {account.cash('HK'):,.0f} HKD（两地资金不自动换汇）")
    print(f"回撤 {account.drawdown() * 100:.1f}%（上限 {account.max_drawdown_pct * 100:.0f}%）"
          f" → 风险状态：{account.drawdown_state()}")
    if not account.positions:
        print("持仓：无")
    for position in account.positions:
        print(f"  {position.market} {position.code} {position.name} "
              f"{position.shares} 股 @ {position.cost} {position.currency}"
              f"{'｜' + position.sector if position.sector else ''}")
    if not account.confirmed_by_user:
        print("\n⚠ 参数尚未确认（confirmed_by_user=false）：单笔风险、仓位上限等仍是占位值。")
    return 0


def cmd_account_plan(args: argparse.Namespace) -> int:
    from .account import Account, AccountError, portfolio_plan

    try:
        account = Account.load()
    except AccountError as exc:
        print_error(str(exc))
        return 1
    cards = _load_all_cards()
    if not cards:
        print("还没有卡片。")
        return 0
    from .account import account_summary

    summary = account_summary(cards, account)
    print(f"账户状态：回撤 {summary['drawdown'] * 100:.1f}% → {summary['drawdown_state']}；"
          f"A 股可用现金 {summary['cash_cny']:,.0f} CNY｜港股可用现金 {summary['cash_hkd']:,.0f} HKD")
    print(f"卡片状态分布：{summary['card_states']}｜本轮计划新增名义金额 {summary['planned_additions']:,.0f}")
    try:
        from .regime import market_regime

        regime = market_regime()
        print(f"市场状态：**{regime.state}**（{regime.note}）")
        if regime.down:
            print("  ⚠ 下行市里高 beta 标的的下跌日弹性是随机的 1.1–1.3 倍，"
                  "仓位建议按 0.5× 折算（工具不自动改账户参数）")
    except Exception:
        pass
    print()
    plans = portfolio_plan(cards, account)
    for plan in plans:
        print(f"{plan.code} {plan.name:8s} → {plan.action}")
        if plan.lots:
            print(f"    参考 {plan.lots} 手 / {plan.shares} 股 / 金额 {plan.notional:,.0f}")
        for reason in plan.reasons:
            print(f"    · {reason}")
    print("\n这是账户级动作，不是股票名单，也不构成下单指令。"
          "卡片仍在「观察」时不出手，是纪律，不是没找到机会。")
    return 0


def print_error(message: str) -> None:
    print(f"错误：{message}")


def cmd_list(args: argparse.Namespace) -> int:
    if not CARD_DIR.exists():
        print("还没有卡片。")
        return 0
    from .card import quality_grade

    for card in _load_all_cards():
        findings = validate(card)
        grade, thin = quality_grade(card)
        mark = "✗" if blocking(findings) else "✓"
        print(f"{mark} {card.market} {card.code} {card.name:8s} "
              f"状态={card.status:6s} 等级={card.derived_level():6s} 质量={grade:6s} "
              f"阻塞={len(blocking(findings))} 警告={len(findings) - len(blocking(findings))}")
        for reason in thin[:2]:
            print(f"      · {reason}")
    return 0


def main(argv: list[str] | None = None) -> int:
    # 所有命令都从这里进：先让网络请求优先走 IPv4（到数据源的 IPv6 线路时好时坏，
    # 每个请求会把超时耗在 IPv6 上，见 research/netpref.py）
    from .netpref import prefer_ipv4

    prefer_ipv4()
    parser = argparse.ArgumentParser(prog="research.cli")
    sub = parser.add_subparsers(dest="command", required=True)

    p_discover = sub.add_parser("discover", help="按经营变化发现候选")
    p_discover.add_argument("--period", default=open_periods()[0])
    p_discover.add_argument("--since-days", type=int, default=90)
    p_discover.add_argument("--limit", type=int, default=10)
    p_discover.set_defaults(func=cmd_discover)

    p_new = sub.add_parser("new", help="从候选生成卡片草稿")
    p_new.add_argument("--market", default="A", choices=("A", "HK"))
    p_new.add_argument("--period", default=open_periods()[0])
    p_new.add_argument("--since-days", type=int, default=90)
    p_new.add_argument("--codes", default="", help="逗号分隔的代码；留空则取前 N 只")
    p_new.add_argument("--limit", type=int, default=3)
    p_new.set_defaults(func=cmd_new)

    p_check = sub.add_parser("check", help="校验卡片")
    p_check.add_argument("market")
    p_check.add_argument("code")
    p_check.set_defaults(func=cmd_check)

    p_show = sub.add_parser("show", help="渲染卡片")
    p_show.add_argument("market")
    p_show.add_argument("code")
    p_show.set_defaults(func=cmd_show)

    p_list = sub.add_parser("list", help="列出所有卡片")
    p_list.set_defaults(func=cmd_list)

    p_fin = sub.add_parser("financials", help="取财务序列写入卡片（A股同花顺 F10 / 港股东方财富；只取数，不下判断）")
    p_fin.add_argument("market")
    p_fin.add_argument("code")
    p_fin.add_argument("--periods", type=int, default=8, help="保留最近几个报告期")
    p_fin.add_argument("--quarter-periods", type=int, default=8, help="保留最近几个单季度")
    p_fin.set_defaults(func=cmd_financials)

    p_ctx = sub.add_parser("context", help="把资本轨迹与同业对照写进卡片")
    p_ctx.add_argument("market")
    p_ctx.add_argument("code")
    p_ctx.set_defaults(func=cmd_context)

    p_exp = sub.add_parser("expectations", help="把分析师预期写进卡片（第三方证据）")
    p_exp.add_argument("market")
    p_exp.add_argument("code")
    p_exp.set_defaults(func=cmd_expectations)

    p_rec = sub.add_parser("recommend", help="推荐清单：先看哪个、为什么、下一步做什么")
    p_rec.add_argument("--period", default=open_periods()[0], help="业绩预告的报告期")
    p_rec.add_argument("--since-days", type=int, default=90)
    p_rec.add_argument("--limit", type=int, default=10)
    p_rec.add_argument("--capital", type=float, default=0.0,
                       help="账户本金（用于算可买性）；不给则读 account.json")
    p_rec.add_argument("--position-pct", type=float, default=0.05, help="单只仓位上限")
    p_rec.add_argument("--no-analysts", action="store_true", help="不取分析师预期（更快）")
    p_rec.set_defaults(func=cmd_recommend)

    p_dd = sub.add_parser("deep-dive", help="一键灌卡：行情/财务/参考线/预期/资本/共振 + 风险扫描")
    p_dd.add_argument("market")
    p_dd.add_argument("code")
    p_dd.add_argument("--period", default="", help="行业共振报告期（默认从卡片财务序列推断）")
    p_dd.add_argument("--days", type=int, default=240, help="风险公告回看天数")
    p_dd.add_argument("--no-scan", action="store_true", help="跳过风险/治理扫描（只灌卡）")
    p_dd.set_defaults(func=cmd_deep_dive)

    p_note = sub.add_parser("note", help="单张卡片 → 小红书笔记样式 HTML")
    p_note.add_argument("market")
    p_note.add_argument("code")
    p_note.add_argument("--out", default="", help="输出路径（默认 cards/notes/市场_代码.html）")
    p_note.set_defaults(func=cmd_note)

    p_nb = sub.add_parser("notebook", help="全部卡片 → 一页小红书信息流汇总 HTML")
    p_nb.add_argument("--out", default="", help="输出路径（默认 cards/notes/index.html）")
    p_nb.set_defaults(func=cmd_notebook)

    p_an = sub.add_parser("analyze", help="人话版结论 +（配了 LLM）多空对辩")
    p_an.add_argument("market")
    p_an.add_argument("code")
    p_an.set_defaults(func=cmd_analyze)

    p_evo = sub.add_parser("evolve", help="AI 迭代进化：记录清单 → 到期归因 → 调整权重")
    p_evo.set_defaults(func=cmd_evolve)

    p_dn = sub.add_parser("discover-new", help="发现新候选并立项（每个市场每天最多几张）")
    p_dn.add_argument("--market", choices=("A", "HK"))
    p_dn.add_argument("--period", default="", help="A 股业绩预告的报告期")
    p_dn.add_argument("--a-limit", type=int, default=1, help="A 股每天最多新立几张卡")
    p_dn.add_argument("--hk-limit", type=int, default=1, help="港股每天最多新立几张卡")
    p_dn.add_argument("--max-cards", type=int, default=MAX_ACTIVE_CARDS,
                      help="在册卡片（没降级、没淘汰）到了这个数就不再自动立项（默认 12）")
    p_dn.add_argument("--hk-max", type=int, default=6, help="在册港股卡片数的上限")
    p_dn.set_defaults(func=cmd_discover_new)

    p_health = sub.add_parser("health", help="数据新鲜度检查：过期或缺失返回 1")
    p_health.add_argument("--stale-days", type=int, default=4,
                          help="行情/扫描日期早于今天这么多天就算过期")
    p_health.set_defaults(func=cmd_health)

    p_sent = sub.add_parser("sentinel", help="哨兵：触发器命中检查 + 多渠道通知")
    p_sent.set_defaults(func=cmd_sentinel)

    p_j = sub.add_parser("auto-judge", help="AI 自动补全未写完的判断字段（不覆盖已写的）")
    p_j.set_defaults(func=cmd_auto_judge)

    p_db = sub.add_parser("debate", help="多空对辩：缺的补上，超过几天的重跑")
    from .llm import DEBATE_MAX_AGE_DAYS
    p_db.add_argument("--max-age-days", type=int, default=DEBATE_MAX_AGE_DAYS,
                      help="对辩超过这么多天就算过期（默认 3）")
    p_db.add_argument("--budget-minutes", type=float, default=20,
                      help="总时长预算，用完就停、剩下的下次再跑（默认 20）")
    p_db.add_argument("--workers", type=int, choices=(1, 2),
                      default=2 if os.environ.get("GITHUB_ACTIONS") == "true" else 1,
                      help="同一时间处理的卡片数（本机 1，Actions 2）")
    p_db.set_defaults(func=cmd_debate)

    p_odds = sub.add_parser("odds", help="高赔率候选：结构条件筛选 + 10x 需要什么为真")
    p_odds.add_argument("--period", default=open_periods()[0], help="业绩预告的报告期")
    p_odds.add_argument("--cap-min", type=float, default=30.0, help="公告日市值下限（亿）")
    p_odds.add_argument("--cap-max", type=float, default=150.0, help="公告日市值上限（亿）")
    p_odds.add_argument("--runup-max", type=float, default=0.8, help="公告前近一年涨幅上限")
    p_odds.add_argument("--target-pe", type=float, default=25.0, help="10x 情景的目标 PE")
    p_odds.add_argument("--limit", type=int, default=20, help="最多展示几只")
    p_odds.set_defaults(func=cmd_odds)

    p_ind = sub.add_parser("industry", help="同业共振：行业 beta 还是公司特有")
    p_ind.add_argument("--map", action="store_true", help="看整个报告期的行业共振地图")
    p_ind.add_argument("market", nargs="?", default="A")
    p_ind.add_argument("code", nargs="?")
    p_ind.add_argument("--period", default="2026-06-30", help="报告期")
    p_ind.add_argument("--threshold", type=float, default=30.0, help="强预告门槛（%%）")
    p_ind.add_argument("--level", choices=["first", "second"], default="second",
                       help="行业层级：申万一级／二级")
    p_ind.set_defaults(func=cmd_industry)

    p_rep = sub.add_parser("backtest-report", help="生成定期回测报告（--append 追加进日志）")
    p_rep.add_argument("--append", action="store_true")
    p_rep.set_defaults(func=cmd_backtest_report)

    p_snap = sub.add_parser("card-snapshot", help="给所有卡片打快照（卡片检验集的起点）")
    p_snap.set_defaults(func=cmd_card_snapshot)

    p_score = sub.add_parser("card-score", help="回看卡片检验集：状态 vs 后续 20/60 日表现")
    p_score.set_defaults(func=cmd_card_score)

    p_ref = sub.add_parser("reference", help="用日线算 ATR 与 2ATR 参考失效线")
    p_ref.add_argument("market")
    p_ref.add_argument("code")
    p_ref.set_defaults(func=cmd_reference)

    p_seg = sub.add_parser("segments", help="分产品收入与毛利的四象限拆分")
    p_seg.add_argument("market")
    p_seg.add_argument("code")
    p_seg.add_argument("--limit", type=int, default=6)
    p_seg.set_defaults(func=cmd_segments)

    p_bus = sub.add_parser("business", help="港股经营回顾逐期对比")
    p_bus.add_argument("market")
    p_bus.add_argument("code")
    p_bus.set_defaults(func=cmd_business)

    p_board = sub.add_parser("board", help="研究看板：谁该被研究（按优先级排）")
    p_board.add_argument("--horizon", type=int, default=30, help="临近多少天算临近复核")
    p_board.add_argument("--new", action="store_true", help="附上发现层的新候选（待立项）")
    p_board.add_argument("--days", type=int, default=60, help="新候选的回看窗口")
    p_board.add_argument("--period", default=open_periods()[0], help="A 股新候选的报告期")
    p_board.add_argument("--limit", type=int, default=10, help="每个市场取几个新候选")
    p_board.set_defaults(func=cmd_board)

    p_exc = sub.add_parser("exclude", help="把候选标记为「不看了」（可撤销）")
    p_exc.add_argument("market")
    p_exc.add_argument("code")
    p_exc.add_argument("--reason", default="", help="为什么排除（留痕用）")
    p_exc.add_argument("--remove", action="store_true", help="撤销排除")
    p_exc.set_defaults(func=cmd_exclude)

    p_bt = sub.add_parser("backtest", help="§51 基线检验：强预告组 vs 对照组")
    p_bt.add_argument("--period", default="2026-06-30", help="业绩预告的报告期")
    p_bt.add_argument("--hold", type=int, default=60, help="持有交易日数")
    p_bt.add_argument("--threshold", type=float, default=50.0, help="强预告的同比变动门槛（%%）")
    p_bt.add_argument("--sample", type=int, default=150, help="抽样上限（×3）")
    p_bt.add_argument("--runup-filter", type=float, default=None,
                      help="按公告前涨幅过滤（如 0.15 表示剔除公告前涨超 15%% 的）")
    p_bt.add_argument("--sensitivity", action="store_true", help="附参数敏感性")
    p_bt.set_defaults(func=cmd_backtest)

    p_pf = sub.add_parser("portfolio", help="§51 组合层检验：净值/回撤/现金占比/错过率")
    p_pf.add_argument("--threshold", type=float, default=30.0, help="强预告同比门槛（%%）")
    p_pf.add_argument("--min-amount", type=float, default=5e7, help="预告净利润下限门槛（元，0 表示不过滤）")
    p_pf.add_argument("--capital", type=float, default=100000.0)
    p_pf.add_argument("--max-positions", type=int, default=5)
    p_pf.add_argument("--position-pct", type=float, default=0.2)
    p_pf.add_argument("--cash-floor", type=float, default=0.2)
    p_pf.add_argument("--hold", type=int, default=60)
    p_pf.add_argument("--max-drawdown", type=float, default=0.20, help="账户回撤边界")
    p_pf.add_argument("--no-drawdown-rule", action="store_true", help="不启用回撤触发的停止新增")
    p_pf.add_argument("--force-exit", action="store_true", help="触及回撤边界时强制平仓")
    p_pf.add_argument("--per-period", action="store_true", help="附分期拆解（每期独立起算）")
    p_pf.add_argument("--market-baseline", action="store_true",
                      help="加一条全市场随机基线（当期没发预告的 A 股随机抽）")
    p_pf.set_defaults(func=cmd_portfolio)

    p_acc = sub.add_parser("account", help="账户层：查看账户状态或给出账户级动作")
    acc_sub = p_acc.add_subparsers(dest="account_command", required=True)
    a_show = acc_sub.add_parser("show", help="账户权益、现金、持仓与回撤状态")
    a_show.set_defaults(func=cmd_account_show)
    a_plan = acc_sub.add_parser("plan", help="对所有卡片给出账户级动作")
    a_plan.set_defaults(func=cmd_account_plan)
    p_acc.set_defaults(func=lambda a: p_acc.print_help())

    p_risk = sub.add_parser("risks", help="扫描某只标的的风险类公告")
    p_risk.add_argument("market")
    p_risk.add_argument("code")
    p_risk.add_argument("--days", type=int, default=240)
    p_risk.set_defaults(func=cmd_risks)

    p_gov = sub.add_parser("governance", help="治理与筹码扫描（股东户数/质押/诉讼/担保）")
    p_gov.add_argument("market")
    p_gov.add_argument("code")
    p_gov.set_defaults(func=cmd_governance)

    p_hk = sub.add_parser("hk-discover", help="港股候选发现")
    p_hk.add_argument("--days", type=int, default=60, help="回看天数")
    p_hk.add_argument("--limit", type=int, default=15)
    p_hk.add_argument("--source", choices=("alerts", "results", "financials"), default="alerts",
                      help="alerts=盈警/盈喜公告；results=业绩公告；financials=财务同比变化")
    p_hk.add_argument("--date", default="", help="财务同比模式的报告期 YYYY-MM-DD")
    p_hk.set_defaults(func=cmd_hk_discover)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
