import re

from conftest import csrf, signup


def _sample(client):
    signup(client)
    tok = csrf(client, "/dashboard")
    client.post("/products/sample", data={"csrf": tok})
    return tok


def test_forecast_empty_then_demo_history(client):
    tok = _sample(client)
    page = client.get("/forecast").text
    assert "No sales history yet" in page
    stock_before = client.get("/dashboard").text.count("units on shelf")
    r = client.post("/forecast/demo-history", data={"csrf": tok}, follow_redirects=True)
    assert "Loaded 12 weeks of demo sales history" in r.text
    assert "By category" in r.text and "E-liquid" in r.text and "Back-test" in r.text
    assert "Fast" in r.text and "Smart min" in r.text
    # loading twice is refused, and stock was not changed by history
    r = client.post("/forecast/demo-history", data={"csrf": tok}, follow_redirects=True)
    assert "already loaded" in r.text
    assert client.get("/dashboard").text.count("units on shelf") == stock_before


def test_category_and_status_filters_and_export(client):
    tok = _sample(client)
    client.post("/forecast/demo-history", data={"csrf": tok})
    page = client.get("/forecast?category=Pod%20kit&show=at_risk").text
    rows = re.findall(r'<div class="tiny muted">([^<]+)</div>\s*</td>\s*<td>', page)
    assert rows and all(r == "Pod kit" for r in rows)
    assert all("At risk" in seg for seg in page.split('<tr>')[2:] if 'name="pid"' in seg or 'class="spark"' in seg)
    exp = client.get("/forecast/export.csv?category=E-liquid&show=fast")
    lines = exp.text.strip().splitlines()
    assert len(lines) > 1 and all(",E-liquid," in l and ",fast," in l for l in lines[1:])
    assert "stockvane-forecast-e-liquid-fast" in exp.headers["content-disposition"]


def test_apply_smart_targets_changes_suggested_order(client):
    tok = _sample(client)
    client.post("/forecast/demo-history", data={"csrf": tok})
    page = client.get("/forecast?show=retarget").text
    pids = re.findall(r'name="pid" value="(\d+)"', page)
    assert pids
    data = {"csrf": tok, "pid": pids[:5]}
    r = client.post("/forecast/apply", data=data, follow_redirects=True)
    assert "Smart targets applied to 5 products" in r.text
    after = client.get("/forecast?show=retarget").text
    assert len(re.findall(r'name="pid" value="(\d+)"', after)) == len(pids) - 5
    assert "Suggested order" in client.get("/orders/suggest").text


def test_engine_backtest_and_ranges():
    import os
    from app import forecast as fc
    from app import services
    from app.db import SessionLocal
    from app.models import User
    db = SessionLocal()
    u = User(id="eng", email="eng@x.ie")
    db.add(u)
    db.flush()
    services.create_shop(db, u, "Engine")
    services.load_sample_data(db, u)
    fc.demo_history(db, u.shop_id)
    res = fc.forecast(db, u.shop_id)
    assert res.weeks >= 12 and res.method in ("ml", "smoothing")
    assert {"baseline", "smoothing", "used"} <= set(res.accuracy)
    assert res.accuracy["used"] <= res.accuracy["baseline"] * 1.2
    for i in res.items:
        assert i.low <= i.weekly <= i.high
        assert i.smart_target > i.smart_min or i.weekly <= 0.05
    fast = [i for i in res.items if i.label == "fast"]
    slow = [i for i in res.items if i.label == "slow"]
    assert fast and slow and min(f.weekly for f in fast) > max(s.weekly for s in slow)
    db.close()
