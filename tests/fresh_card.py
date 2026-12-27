from datetime import date


def fresh(card):
    day = date.today().isoformat()
    card.market_context.update(as_of=day, bars_as_of=day, refreshed={"财务序列": day, "行业共振": day})
    card.market_context.setdefault("market_regime", {"state": "上行"})["day"] = day
    card.execution.setdefault("strength", {})["as_of"] = day
    card.inputs.setdefault("volume", {})["as_of"] = day
    card.capital["as_of"] = day
    card.inputs.setdefault("valuation", {})["as_of"] = day
    card.scans["segment_as_of"] = {"risks": day, "holders": day, "governance": day, "business": day}
    card.execution["as_of"] = day
    liq = card.execution.setdefault("liquidity", {})
    liq.setdefault("level", "无忧")
    liq.update(as_of=day, verified=True)
    from research.commodity import WATCHLIST
    card.commodities = {"items": {item["symbol"]: dict(day=day, latest=1)
                                  for item in WATCHLIST.get(card.code, [])}}
    card.debate.setdefault("verdict", "中性")
    card.debate["as_of"] = day
    return card
