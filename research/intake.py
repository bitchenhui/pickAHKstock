"""扫描与深研分开。每次扫描独立保存，失败或超时也可见。"""
from collections import Counter
from datetime import datetime
import json

from . import hk, odds, workflow
from .discover import is_researchable
from .excluded import is_excluded
from .forecast_pool import pool_summary
from .freshness import periods, recent


def scan(market, args, cards, root, screen, discover):
    active = [c for c in cards if c.status not in ("降级", "淘汰")]
    room = max(0, args.max_cards - len(active))
    quota = min(room, args.a_limit if market == "A" else min(
        args.hk_limit, max(0, args.hk_max - sum(c.market == "HK" for c in active))))
    folder = root / "_intake" / market
    folder.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    path = folder / (now.strftime("%Y%m%d-%H%M%S-%f") + ".json")
    rows, created, errors, batches = [], [], [], []
    seen = set()
    previous = set()
    for old in sorted(folder.glob("*.json"), reverse=True):
        data = json.loads(old.read_text())
        if data.get("status") == "完成":
            previous = {r["code"] for r in data["rows"]}
            break

    def save(status="未完成"):
        payload = dict(market=market, at=now.isoformat(timespec="seconds"), quota=quota,
                       status=status, batches=batches, errors=errors, rows=rows,
                       counts=dict(Counter(r["reason"] for r in rows)))
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
        tmp.replace(path)

    save()
    for period in (([args.period] if args.period else periods()) if market == "A" else ["60日"]):
        batch = {"period": period}
        batches.append(batch)
        try:
            if market == "A":
                data = screen(period, odds.DEFAULT_CAP_MIN, odds.DEFAULT_CAP_MAX,
                              odds.DEFAULT_RUNUP_MAX, odds.DEFAULT_TARGET_PE)
                summary = pool_summary(period) if "rows" in data else {}
                batch.update(summary, primary=len(data.get("rows", [])), typed=len(data.get("typed", [])))
                selected = set(data.get("prefiltered", []))
                evaluated = data.get("evaluated", [])
                snapshots = data.get("snapshots", {})
                missing = [h.code for h in evaluated if h.code not in snapshots
                           or not getattr(snapshots[h.code], "market_cap", None)
                           or (h.code in selected and (h.cap_at is None or h.code in data.get("uncovered", [])))]
                rejected = Counter()
                for h in evaluated:
                    if h.code in missing:
                        rejected["快照或公告日价格缺失"] += 1
                    elif h.code not in selected:
                        rejected["当前市值预筛未通过"] += 1
                    elif h.failed:
                        rejected[h.failed[0]] += 1
                    elif h.short_lookback:
                        rejected["回看不足 250 个交易日"] += 1
                batch.update(rejected=dict(rejected), price_required=len(selected),
                             missing=[dict(code=c, reason="快照或公告日价格缺失") for c in missing],
                             sina_recovered=data.get("sina_recovered", []))
                if missing:
                    errors.append(f"{period} 快照或公告日价格缺失 {len(missing)} 条")
                if summary and (not 99 <= (summary.get("coverage_pct") or 0) <= 100
                                or len(data.get("rows", [])) == 0):
                    errors.append(period + " 预告覆盖异常")
                order = {"扭亏": 0, "减亏": 1, "预增": 2}
                hits = sorted(data["hits"], key=lambda h: (order.get(h.inflection, 9), -(h.cap_at or 0)))
            else:
                hits = hk.discover(since_days=60, limit=None, audit=batch)
            batch["hits"] = len(hits)
            for h in hits:
                code = h.code
                snap = data.get("snapshots", {}).get(code) if market == "A" else h
                row = dict(code=code, name=getattr(h, "name", ""), period=period,
                           event=h.inflection if market == "A" else h.event,
                           notice=getattr(h, "notice", "") if market == "A" else str(h.published or ""),
                           url=getattr(h, "pdf_url", ""), new=code not in previous,
                           cap=getattr(snap, "market_cap", None), turnover=getattr(snap, "turnover", None),
                           quote=getattr(snap, "as_of", ""), runup=getattr(h, "runup", None),
                           reason="待复核")
                if market == "A" and code in batch["sina_recovered"]:
                    row["price_source"] = "新浪前复权日线"
                rows.append(row)
                if code in seen:
                    row["reason"] = "重复"
                elif (root / f"{market}_{code}.json").exists():
                    row["reason"] = "已有卡片"
                elif is_excluded(market, code):
                    row["reason"] = "人工排除"
                elif market == "HK" and hk.blockers_of(h):
                    row["reason"] = "、".join(hk.blockers_of(h))
                elif snap and not recent(snap.as_of, 5):
                    row["reason"] = "行情过期"
                elif market == "A" and snap and not is_researchable(snap)[0]:
                    row["reason"] = is_researchable(snap)[1]
                elif errors:
                    row["reason"] = "数据不完整"
                elif len(created) >= quota:
                    row["reason"] = "无深研名额"
                else:
                    save()
                    try:
                        if market == "A":
                            found, _ = discover(period, 90, 1, only_codes=(code,))
                            if not found:
                                row["reason"] = "二筛未通过"
                                continue
                            card = workflow.scaffold(found[0])
                        else:
                            card = workflow.scaffold_hk(h)
                        card.save()
                        created.append(f"{market} {code} {card.name}")
                        row["reason"] = "新立项"
                    except Exception as exc:
                        row["reason"] = "立项失败 " + type(exc).__name__
                        print(market, code, row["reason"])
                        continue
                seen.add(code)
        except Exception as exc:
            errors.append(period + " " + type(exc).__name__)
            print(market, period, type(exc).__name__, exc)
        save()
    save("部分失败" if errors else "完成")
    print(market, batches, Counter(r["reason"] for r in rows), errors)
    return created, errors
