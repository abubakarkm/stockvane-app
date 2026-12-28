import json
import re
from datetime import datetime, timedelta, timezone

import httpx

from app import connectors as cx
from conftest import csrf, signup


def _sample(client):
    signup(client)
    tok = csrf(client, "/dashboard")
    client.post("/products/sample", data={"csrf": tok})
    return tok


def _product(client, q):
    page = client.get(f"/products?q={q}").text
    m = re.search(r"/products/(\d+)'\">\s*<td><a href=\"/products/\d+\">([^<]+)</a>.*?<td class=\"r b\">(-?\d+)</td>", page, re.S)
    return int(m.group(1)), m.group(2), int(m.group(3))


def _stock(client, pid):
    page = client.get(f"/products/{pid}").text
    return int(re.search(r'<span class="lbl">In stock</span><span class="val">(-?\d+)</span>', page).group(1))


def test_csv_sales_import_preview_mapping_and_duplicates(client):
    tok = _sample(client)
    pid, name, _ = _product(client, "Maryliq Peach Ice")
    page = client.get(f"/products/{pid}").text
    barcode = re.search(r"<dt>Barcode</dt><dd>(\d+)</dd>", page).group(1)
    before = _stock(client, pid)
    body = ("Date,Barcode,Description,Qty Sold,Net Sales\n"
            f"21/12/2026,{barcode},{name},2,10.00\n"
            f"22/12/2026,{barcode},{name},1,5.00\n"
            "22/12/2026,,Gift bag,3,1.50\n")
    r = client.post("/sales/import", data={"csrf": tok}, files={"file": ("week.csv", body.encode(), "text/csv")})
    assert r.status_code == 200 and "Check before importing" in r.text and "Gift bag" in r.text
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    key = re.search(r'name="key_(\d+)" value="([^"]+)"', r.text)
    r = client.post("/sales/import/confirm", data={"csrf": tok, "token": token, f"key_{key.group(1)}": key.group(2),
                                                   f"map_{key.group(1)}": "0"}, follow_redirects=True)
    assert "Imported 6 units sold" in r.text and "Stock reduced for 3 units" in r.text
    assert _stock(client, pid) == before - 3
    # same file again is refused
    r = client.post("/sales/import", data={"csrf": tok}, files={"file": ("week.csv", body.encode(), "text/csv")},
                    follow_redirects=True)
    assert "already imported" in r.text
    assert "File import" in client.get("/sales?period=30d").text


def test_unmatched_items_linked_later_reduce_stock(client):
    tok = _sample(client)
    pid, name, _ = _product(client, "Elfliq Strawberry Kiwi 20mg")
    before = _stock(client, pid)
    body = "product,qty\nELF STRAW KIWI 20MG (TILL NAME),4\n"
    r = client.post("/sales/import", data={"csrf": tok}, files={"file": ("x.csv", body.encode(), "text/csv")})
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    client.post("/sales/import/confirm", data={"csrf": tok, "token": token})
    assert _stock(client, pid) == before
    page = client.get("/sales/unmatched").text
    assert "TILL NAME" in page
    key = re.search(r'name="key" value="([^"]+)"', page).group(1)
    r = client.post("/sales/unmatched", data={"csrf": tok, "source": "csv", "key": key, "product_id": str(pid)},
                    follow_redirects=True)
    assert "Stock reduced by 4" in r.text and "Everything sold is matched" in r.text
    assert _stock(client, pid) == before - 4


def test_demo_till_and_filtered_export(client):
    tok = _sample(client)
    r = client.post("/connections/demo/simulate", data={"csrf": tok}, follow_redirects=True)
    assert "Demo till rang up" in r.text and "Top sellers" in r.text
    exp = client.get("/sales/export.csv?period=today&source=demo")
    rows = exp.text.strip().splitlines()
    assert len(rows) > 5 and all(",Demo till," in l for l in rows[1:])
    assert "Sold today" in client.get("/dashboard").text
    assert "stockvane-sales-today-demo" in exp.headers["content-disposition"]


def _epos_transport(calls):
    now = datetime.now(timezone.utc)

    def handler(request: httpx.Request):
        calls.append(str(request.url))
        if request.headers.get("authorization") != "Basic " + __import__("base64").b64encode(b"KEY:SECRET").decode():
            return httpx.Response(401, json={})
        page = int(request.url.params.get("page", "1"))
        if request.url.path.endswith("/Product"):
            return httpx.Response(200, json=[{"Id": 11, "Name": "Till Elfliq SK", "Barcode": calls_barcode[0]},
                                             {"Id": 12, "Name": "Mystery till item", "Barcode": ""}] if page == 1 else [])
        if request.url.path.endswith("/Transaction/GetByDate"):
            if page > 1:
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[
                {"Id": 9001, "DateTime": (now - timedelta(minutes=5)).isoformat(), "StatusId": 1,
                 "TransactionItems": [{"ProductId": 11, "Quantity": 2, "UnitPrice": 5.0},
                                      {"ProductId": 12, "Quantity": 1, "UnitPrice": 1.0}]},
                {"Id": 9000, "DateTime": (now - timedelta(days=3)).isoformat(), "StatusId": 1,
                 "TransactionItems": [{"ProductId": 11, "Quantity": 7, "UnitPrice": 5.0}]},
                {"Id": 9002, "DateTime": (now - timedelta(minutes=2)).isoformat(), "StatusId": 7,
                 "TransactionItems": [{"ProductId": 11, "Quantity": 1, "UnitPrice": 5.0}]},
            ])
        return httpx.Response(404)
    return httpx.MockTransport(handler)


calls_barcode = [""]


def test_epos_now_connect_sync_dedupe(client, monkeypatch):
    tok = _sample(client)
    pid, name, _ = _product(client, "Elfliq Strawberry Kiwi 20mg")
    calls_barcode[0] = re.search(r"<dt>Barcode</dt><dd>(\d+)</dd>", client.get(f"/products/{pid}").text).group(1)
    before = _stock(client, pid)
    calls = []

    class FakeEpos(cx.EposNow):
        def __init__(self, creds, client=None):
            super().__init__(creds, httpx.Client(transport=_epos_transport(calls)))
    monkeypatch.setitem(cx.PROVIDERS, "eposnow", FakeEpos)
    # wrong secret
    r = client.post("/connections/eposnow", data={"csrf": tok, "api_key": "KEY", "api_secret": "NOPE"}, follow_redirects=True)
    assert "rejected the credentials" in r.text
    r = client.post("/connections/eposnow", data={"csrf": tok, "api_key": "KEY", "api_secret": "SECRET", "start": "today"},
                    follow_redirects=True)
    assert "Connected to Epos Now" in r.text
    # sale from 3 days ago (before connecting) and held sale are skipped; mystery item needs matching
    r = client.post("/connections/eposnow/sync", data={"csrf": tok}, follow_redirects=True)
    assert "1 new sale" in r.text and "1 units need matching" in r.text
    assert _stock(client, pid) == before - 2
    r = client.post("/connections/eposnow/sync", data={"csrf": tok}, follow_redirects=True)
    assert "0 new sales" in r.text
    assert _stock(client, pid) == before - 2
    assert "Mystery till item" in client.get("/sales/unmatched").text
    # credentials are stored encrypted
    from app.db import SessionLocal
    from app.models import Connection
    db = SessionLocal()
    c = db.query(Connection).filter_by(provider="eposnow").first()
    assert "SECRET" not in c.secret and cx.unseal(c.secret)["api_secret"] == "SECRET"
    db.close()
    r = client.post("/connections/eposnow/disconnect", data={"csrf": tok}, follow_redirects=True)
    assert "Disconnected" in r.text and "Connect Epos Now" in r.text


def test_sumup_sync_with_pagination(client, monkeypatch):
    tok = _sample(client)
    pid, name, _ = _product(client, "Maryliq Peach Ice")
    sku = "SV-SUMUP-1"
    page = client.get(f"/products/{pid}/edit").text
    t2 = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    cat = re.search(r'<option selected>([^<]+)</option>', page).group(1)
    client.post(f"/products/{pid}/edit", data={"csrf": t2, "name": name, "sku": sku, "category": cat,
                                                "min_stock": "2", "target_stock": "6", "cost_price": "2", "sell_price": "5",
                                                "barcode": re.search(r'name="barcode" value="([^"]*)"', page).group(1)})
    before = _stock(client, pid)
    now = datetime.now(timezone.utc)

    def handler(request: httpx.Request):
        assert request.headers.get("user-agent")
        if request.headers.get("authorization") != "Bearer sk_test":
            return httpx.Response(401, json={})
        if request.method == "GET":
            return httpx.Response(200, json={"items": []})
        body = json.loads(request.content)
        sale = lambda i: {"id": f"s{i}", "closed_at": (now - timedelta(minutes=i)).isoformat().replace("+00:00", "Z"),
                          "currency": {"code": "EUR", "scale": 2},
                          "items": [{"name": "Peach Ice", "quantity": 1, "total_gross_amount_final": 500,
                                     "references": {"sku": sku}}]}
        if "pagination_token" not in body:
            return httpx.Response(200, json={"items": [sale(1), sale(2)], "next_page_token": "abc"})
        return httpx.Response(200, json={"items": [sale(3)]})

    class FakeSumUp(cx.SumUp):
        def __init__(self, creds, client=None):
            super().__init__(creds, httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setitem(cx.PROVIDERS, "sumup", FakeSumUp)
    r = client.post("/connections/sumup", data={"csrf": tok, "api_key": "sk_test", "merchant_code": "MC123", "start": "today"},
                    follow_redirects=True)
    assert "Connected to SumUp" in r.text
    r = client.post("/connections/sumup/sync", data={"csrf": tok}, follow_redirects=True)
    assert "3 new sales" in r.text
    assert _stock(client, pid) == before - 3
    assert "SumUp" in client.get("/sales?period=today").text


def test_hook_endpoint_is_safe(client):
    assert client.post("/hooks/eposnow/not-a-token").json() == {"ok": True}
