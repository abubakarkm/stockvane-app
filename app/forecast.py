"""Demand forecasting.

How it works (plain English):
1. Sales are added up per product per week (last 26 weeks).
2. With enough history (8+ weeks), a machine-learning model (gradient boosting, Poisson loss) is trained across
   all products on recent sales patterns. Otherwise each product uses exponential smoothing with a damped trend.
3. Both are back-tested on the last 4 weeks the model didn't see. Whichever is more accurate than the other is used,
   and the accuracy against a simple 4-week average is reported, so the forecast is never oversold.
4. From the weekly forecast and its uncertainty, Stockvane works out weeks of cover, an at-risk flag
   (will it run out before a delivery arrives?) and smart reorder point / target stock using the supplier lead time.
"""
import math
import random
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Product, Sale, SaleLine
from .services import shop_products

MAX_WEEKS = 26
Z = 1.28          # ~90% service level
REVIEW_WEEKS = 1  # orders are placed weekly


@dataclass
class ProductForecast:
    product: Product
    history: list[int]            # oldest -> newest weekly units
    weekly: float                 # forecast units per week
    low: float
    high: float
    next4: float
    last4: int
    prev4: int
    trend: float | None           # % change last 4 weeks vs previous 4
    weeks_cover: float | None
    label: str                    # fast / steady / slow / none
    at_risk: bool
    overstock: bool
    smart_min: int
    smart_target: int
    method: str
    sd: float = 0.0

    @property
    def needs_new_targets(self) -> bool:
        return (self.smart_min, self.smart_target) != (self.product.min_stock, self.product.target_stock)


@dataclass
class ForecastResult:
    items: list[ProductForecast]
    weeks: int
    method: str
    accuracy: dict = field(default_factory=dict)
    week_labels: list[str] = field(default_factory=list)


def _week_start(today: date) -> date:
    return today - timedelta(days=6)


def weekly_sales(db: Session, shop_id: str, weeks: int = MAX_WEEKS) -> tuple[dict[int, list[int]], int, list[str]]:
    """Units sold per product per week. Week -1 is the last 7 days. Returns (series, weeks_of_history, labels)."""
    today = date.today()
    start = datetime.combine(today - timedelta(days=7 * weeks - 1), time.min, tzinfo=timezone.utc)
    first = db.scalar(select(func.min(Sale.sold_at)).where(Sale.shop_id == shop_id))
    if first is None:
        return {}, 0, []
    first_d = first.date() if isinstance(first, datetime) else first
    n_weeks = max(1, min(weeks, math.ceil(((today - first_d).days + 1) / 7)))
    rows = db.execute(select(SaleLine.product_id, Sale.sold_at, SaleLine.qty).join(Sale)
                      .where(SaleLine.shop_id == shop_id, SaleLine.product_id.is_not(None), Sale.sold_at >= start))
    series: dict[int, list[int]] = defaultdict(lambda: [0] * n_weeks)
    for pid, sold_at, qty in rows:
        d = sold_at.date() if isinstance(sold_at, datetime) else sold_at
        idx = (today - d).days // 7          # 0 = last 7 days
        if 0 <= idx < n_weeks:
            series[pid][n_weeks - 1 - idx] += qty
    labels = [(today - timedelta(days=7 * (n_weeks - 1 - i) + 6)).strftime("%d %b") for i in range(n_weeks)]
    return dict(series), n_weeks, labels


# ------------------------------------------------------------------ statistical model

def smooth(series: list[float], alpha: float = 0.35, beta: float = 0.1, phi: float = 0.85) -> float:
    """Damped-trend exponential smoothing; returns next-week forecast."""
    if not series:
        return 0.0
    level, trend = float(series[0]), 0.0
    for y in series[1:]:
        prev = level
        level = alpha * y + (1 - alpha) * (level + phi * trend)
        trend = beta * (level - prev) + (1 - beta) * phi * trend
    return max(0.0, level + phi * trend)


# ------------------------------------------------------------------ machine-learning model

def _features(s: list[float], t: int, cat_mean: float, price: float) -> list[float]:
    """Features describing a product's sales up to (not including) week t."""
    past = s[:t]
    def m(k):
        w = past[-k:] if past else [0]
        return float(np.mean(w)) if w else 0.0
    lag = lambda k: float(past[-k]) if len(past) >= k else m(4)
    m4, m8 = m(4), m(8)
    prev4 = float(np.mean(past[-8:-4])) if len(past) >= 8 else m4
    return [lag(1), lag(2), lag(3), lag(4), m4, m8, m4 - prev4, cat_mean, price, float(np.std(past[-8:])) if past else 0.0]


def _train_predict(series: dict[int, list[float]], products: dict[int, Product], horizon_start: int):
    """Train on weeks before horizon_start; predict each product's weekly rate for horizon_start onwards."""
    from sklearn.ensemble import HistGradientBoostingRegressor
    cat_means = _category_means(series, products, horizon_start)
    X, y = [], []
    for pid, s in series.items():
        p = products[pid]
        for t in range(4, horizon_start):
            X.append(_features(s, t, cat_means.get(p.category, 0.0), float(p.sell_price or 0)))
            y.append(s[t])
    if len(X) < 150 or sum(y) < 30:
        return None
    model = HistGradientBoostingRegressor(loss="poisson", max_iter=200, learning_rate=0.06, max_leaf_nodes=15,
                                          min_samples_leaf=20, random_state=7)
    model.fit(np.array(X), np.array(y))
    out = {}
    for pid, s in series.items():
        p = products[pid]
        f = _features(s, horizon_start, cat_means.get(p.category, 0.0), float(p.sell_price or 0))
        out[pid] = max(0.0, float(model.predict(np.array([f]))[0]))
    return out


def _category_means(series, products, upto):
    tot, cnt = defaultdict(float), defaultdict(int)
    for pid, s in series.items():
        c = products[pid].category
        tot[c] += float(np.mean(s[max(0, upto - 4):upto])) if upto else 0.0
        cnt[c] += 1
    return {c: tot[c] / cnt[c] for c in tot}


def _backtest(series, products, n_weeks) -> dict:
    """Hide the last 4 weeks, forecast them, compare with what actually sold."""
    if n_weeks < 8 or not series:
        return {}
    h = n_weeks - 4
    actual = {pid: float(np.mean(s[h:])) for pid, s in series.items()}
    base = {pid: float(np.mean(s[h - 4:h])) for pid, s in series.items()}
    stat = {pid: smooth(s[:h]) for pid, s in series.items()}
    res = {"baseline": _mae(base, actual), "smoothing": _mae(stat, actual)}
    if n_weeks >= 12:
        ml = _train_predict(series, products, h)
        if ml:
            res["ml"] = _mae(ml, actual)
    return res


def _mae(pred: dict, actual: dict) -> float:
    return float(np.mean([abs(pred[k] - actual[k]) for k in actual])) if actual else 0.0


# ------------------------------------------------------------------ main entry

_BACKTEST_CACHE: dict = {}


def forecast(db: Session, shop_id: str) -> ForecastResult:
    products = {p.id: p for p in shop_products(db, shop_id)}
    raw, n_weeks, labels = weekly_sales(db, shop_id)
    series = {pid: [float(x) for x in raw.get(pid, [0] * n_weeks)] for pid in products} if n_weeks else {}
    key = (shop_id, n_weeks, len(series), round(sum(sum(v) for v in series.values()), 2))
    accuracy = _BACKTEST_CACHE.get(key)
    if accuracy is None:  # the back-test is the slow part; it only changes when sales history changes
        accuracy = _backtest(series, products, n_weeks)
        if len(_BACKTEST_CACHE) > 200:
            _BACKTEST_CACHE.clear()
        _BACKTEST_CACHE[key] = accuracy
    method = "smoothing"
    if "ml" in accuracy and accuracy["ml"] <= accuracy["smoothing"]:
        method = "ml"
    preds = {}
    if method == "ml":
        preds = _train_predict(series, products, n_weeks) or {}
        if not preds:
            method = "smoothing"
    if method == "smoothing":
        preds = {pid: smooth(s) for pid, s in series.items()}
    if n_weeks and n_weeks < 4:
        method = "early"
        preds = {pid: float(np.mean(s)) for pid, s in series.items()}
    if accuracy:
        best = accuracy.get(method if method != "early" else "smoothing", accuracy["smoothing"])
        accuracy["used"] = best
        accuracy["improvement"] = round(100 * (accuracy["baseline"] - best) / accuracy["baseline"]) if accuracy["baseline"] else 0

    # per-category speed thresholds
    cat_rates = defaultdict(list)
    for pid, f in preds.items():
        if f > 0:
            cat_rates[products[pid].category].append(f)
    fast_cut = {c: float(np.percentile(v, 75)) for c, v in cat_rates.items() if v}

    items = []
    for pid, p in products.items():
        s = series.get(pid, [])
        f = float(preds.get(pid, 0.0))
        recent = s[-8:] if s else []
        sd = max(math.sqrt(f), float(np.std(recent)) if len(recent) >= 3 else math.sqrt(f))
        lead = max(1, (p.supplier.lead_time_days if p.supplier else 7)) / 7
        safety = Z * sd * math.sqrt(lead + REVIEW_WEEKS)
        last4 = int(sum(s[-4:])) if s else 0
        prev4 = int(sum(s[-8:-4])) if len(s) >= 8 else 0
        trend = round(100 * (last4 - prev4) / prev4) if prev4 else None
        sold_ever = sum(s) > 0
        if not sold_ever:
            label = "none"
        elif f >= max(2.0, fast_cut.get(p.category, 99)):
            label = "fast"
        elif f < 0.5:
            label = "slow"
        else:
            label = "steady"
        cover = (max(p.stock, 0) / f) if f > 0.05 else None
        at_risk = f > 0.05 and p.stock < f * (lead + 0.5)
        overstock = p.stock > 0 and ((cover is not None and cover > 8) or (n_weeks >= 8 and not sold_ever))
        if f > 0.05:
            smin = max(1, math.ceil(f * lead + safety))
            starg = max(smin + 1, math.ceil(f * (lead + REVIEW_WEEKS) + safety))
        else:
            smin, starg = (1, 2) if sold_ever else (0, 1)
        items.append(ProductForecast(product=p, history=[int(x) for x in s], weekly=round(f, 2),
                                     low=round(max(0.0, f - Z * sd), 1), high=round(f + Z * sd, 1),
                                     next4=round(f * 4, 1), last4=last4, prev4=prev4, trend=trend,
                                     weeks_cover=round(cover, 1) if cover is not None else None, label=label,
                                     at_risk=at_risk, overstock=overstock, smart_min=smin, smart_target=starg,
                                     method=method, sd=sd))
    items.sort(key=lambda x: (-x.weekly, x.product.name))
    return ForecastResult(items=items, weeks=n_weeks, method=method, accuracy=accuracy, week_labels=labels)


def category_summary(items: list[ProductForecast]) -> list[dict]:
    cats = defaultdict(lambda: {"products": 0, "last4": 0, "prev4": 0, "weekly": 0.0, "fast": 0, "slow": 0,
                                "at_risk": 0, "overstock": 0})
    for it in items:
        c = cats[it.product.category]
        c["products"] += 1
        c["last4"] += it.last4
        c["prev4"] += it.prev4
        c["weekly"] += it.weekly
        c["fast"] += it.label == "fast"
        c["slow"] += it.label in ("slow", "none")
        c["at_risk"] += it.at_risk
        c["overstock"] += it.overstock
    out = []
    for name, c in cats.items():
        c["name"] = name
        c["trend"] = round(100 * (c["last4"] - c["prev4"]) / c["prev4"]) if c["prev4"] else None
        out.append(c)
    return sorted(out, key=lambda c: -c["weekly"])


# ------------------------------------------------------------------ demo history

def demo_history(db: Session, shop_id: str, weeks: int = 12) -> int:
    """Creates ~12 weeks of realistic past sales (labelled Demo till) so the forecast has something to learn from.
    Past sales are history only: current stock is not changed."""
    from .sales import Matcher, record_sale
    exists = db.scalars(select(Sale.id).where(Sale.shop_id == shop_id, Sale.source == "demo",
                                             Sale.external_id.like("hist-%"))).first()
    if exists:
        return -1
    prods = shop_products(db, shop_id)
    if not prods:
        return 0
    rng = random.Random(42)
    matcher = Matcher(db, shop_id, "demo")
    today = date.today()
    # each product gets a base weekly rate, a trend and some products are seasonal
    fast_words = ("strawberry kiwi", "blue sour raspberry", "pineapple ice", "menthol", "peach strawberry watermelon",
                  "pineapple mango", "peach ice", "triple berry", "double apple")
    profile = {}
    for p in prods:
        name = p.name.lower()
        base = max(0.2, p.target_stock * rng.uniform(0.35, 0.8))
        if any(w in name for w in fast_words):
            base *= 2.2           # the shop's best sellers
        if name.startswith(("elux", "bar juice")) or p.stock > p.target_stock * 2:
            base *= 0.25          # slow movers
        profile[p.id] = (base, rng.uniform(-0.03, 0.05))
    made = 0
    for w in range(weeks, 0, -1):
        for day in range(7):
            d = today - timedelta(days=7 * w - day)
            season = 1.35 if (d.month == 12 and d.day >= 10) else 1.0
            weekend = 1.4 if d.weekday() >= 4 else 0.85
            lines = []
            for p in prods:
                base, trend = profile[p.id]
                rate = base * (1 + trend) ** (weeks - w) * season * weekend / 7
                q = int(np.random.default_rng(rng.randint(0, 10**9)).poisson(rate))
                if q:
                    lines.append({"key": p.barcode or str(p.id), "name": p.name, "codes": [p.barcode, p.sku],
                                  "qty": q, "amount": str((p.sell_price or 0) * q)})
            if lines:
                stamp = datetime.combine(d, time(17, 0), tzinfo=timezone.utc)
                if record_sale(db, shop_id, "demo", f"hist-{d.isoformat()}", stamp, lines, matcher, "Demo history",
                               apply_stock=False):
                    made += 1
    db.commit()
    return made
