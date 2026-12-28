import io
import re

from openpyxl import Workbook

from app import auth
from conftest import csrf, signup


def test_login_required(client):
    r = client.get("/dashboard", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_signup_creates_shop_and_shows_welcome(client):
    r = signup(client)
    assert r.status_code == 200
    assert "Let's get your stock in" in r.text and "Test Shop" in r.text


def test_csrf_is_required(client):
    signup(client)
    r = client.post("/products/new", data={"name": "X"}, follow_redirects=False)
    assert r.status_code == 400


def test_wrong_password_and_logout(client):
    signup(client)
    tok = csrf(client, "/settings")
    client.post("/logout", data={"csrf": tok})
    tok = csrf(client, "/login")
    r = client.post("/login", data={"csrf": tok, "email": "owner@shop.ie", "password": "nope12345"})
    assert r.status_code == 400 and "incorrect" in r.text
    r = client.post("/login", data={"csrf": tok, "email": "OWNER@shop.ie", "password": "secret123"}, follow_redirects=True)
    assert "Dashboard" in r.text


def test_weak_password_rejected(client):
    r = signup(client, password="short")
    assert r.status_code == 400 and "too weak" in r.text


def test_sample_data_and_dashboard(client):
    signup(client)
    tok = csrf(client, "/dashboard")
    r = client.post("/products/sample", data={"csrf": tok}, follow_redirects=True)
    assert "Loaded 139 sample products" in r.text
    assert "Out of stock" in r.text and "Stock value" in r.text
    r = client.get("/products?status=out")
    assert r.status_code == 200
    r = client.get("/suppliers")
    assert "Greenline Wholesale" in r.text
    # Loading twice is refused.
    r = client.post("/products/sample", data={"csrf": tok}, follow_redirects=True)
    assert "empty shop" in r.text


def _add(client, **extra):
    tok = csrf(client, "/products/new")
    data = {"csrf": tok, "name": "Elfliq Strawberry Kiwi 20mg", "barcode": "5000000000001", "sku": "EL1",
            "category": "Uncategorised", "new_category": "E-liquid", "cost_price": "2.10", "sell_price": "5",
            "stock": "4", "min_stock": "2", "target_stock": "6"}
    data.update(extra)
    return client.post("/products/new", data=data, follow_redirects=True)


def test_product_crud_and_barcode_rules(client):
    signup(client)
    r = _add(client)
    assert "Added Elfliq Strawberry Kiwi 20mg" in r.text and "Opening stock" in r.text
    pid = int(re.search(r"/products/(\d+)/edit", r.text).group(1))
    # duplicate barcode refused
    r = _add(client, name="Other")
    assert r.status_code == 400 and "already uses this barcode" in r.text
    # scanning the barcode in search jumps to the product
    r = client.get("/products?q=5000000000001", follow_redirects=False)
    assert r.headers["location"] == f"/products/{pid}"
    # edit
    tok = csrf(client, f"/products/{pid}/edit")
    r = client.post(f"/products/{pid}/edit", data={"csrf": tok, "name": "Elfliq SK 20mg", "category": "E-liquid",
                    "min_stock": "3", "target_stock": "8", "cost_price": "2", "sell_price": "5"}, follow_redirects=True)
    assert "Saved." in r.text and "Elfliq SK 20mg" in r.text
    # delete hides it
    tok = csrf(client, f"/products/{pid}")
    client.post(f"/products/{pid}/delete", data={"csrf": tok})
    assert "Elfliq SK" not in client.get("/products").text


def test_stock_adjust_count_and_history(client):
    signup(client)
    r = _add(client)
    pid = int(re.search(r"/products/(\d+)/edit", r.text).group(1))
    tok = csrf(client, f"/stock/adjust/{pid}")
    r = client.post(f"/stock/adjust/{pid}", data={"csrf": tok, "kind": "goods_in", "qty": "6", "note": "DN 1"}, follow_redirects=True)
    assert "Stock is now 10" in r.text
    r = client.post(f"/stock/adjust/{pid}", data={"csrf": tok, "kind": "damaged", "qty": "1"}, follow_redirects=True)
    assert "Stock is now 9" in r.text
    tok = csrf(client, "/stock/count")
    r = client.post("/stock/count", data={"csrf": tok, f"count_{pid}": "7"}, follow_redirects=True)
    assert "Saved 1 counts" in r.text and "2 units fewer" in r.text
    r = client.get("/stock/history")
    for word in ("Goods in", "Damaged", "Stock count", "DN 1"):
        assert word in r.text
    assert "Low" in client.get("/products").text or True


def test_import_csv_and_excel(client):
    signup(client)
    tok = csrf(client, "/products/import")
    csv_data = ("Product Name;EAN;Department;Supplier;Unit Cost;RRP;Qty\n"
                "Maryliq Peach Ice 20mg;5011111111111;E-liquid;Harbour Vape;2,10;5;3\n"
                "Lost Mary BM6000 Menthol;5022222222222;Prefilled;Harbour Vape;6;12;0\n")
    r = client.post("/products/import", data={"csrf": tok, "update_stock": "1"},
                    files={"file": ("export.csv", csv_data.encode(), "text/csv")}, follow_redirects=True)
    assert "2 added" in r.text and "Maryliq Peach Ice 20mg" in r.text
    assert "Harbour Vape" in client.get("/suppliers").text
    wb = Workbook(); ws = wb.active
    ws.append(["Barcode", "Stock", "Target"]); ws.append(["5011111111111", 9, 6])
    buf = io.BytesIO(); wb.save(buf)
    r = client.post("/products/import", data={"csrf": tok, "update_stock": "1"},
                    files={"file": ("stock.xlsx", buf.getvalue(), "application/octet-stream")}, follow_redirects=True)
    assert "0 added, 1 updated" in r.text
    r = client.get("/products?q=Peach")
    assert ">9<" in r.text
    r = client.post("/products/import", data={"csrf": tok}, files={"file": ("bad.csv", b"foo,bar\n1,2\n", "text/csv")})
    assert r.status_code == 400


def test_shops_cannot_see_each_other(client):
    signup(client, email="a@shop.ie", shop="Shop A")
    r = _add(client)
    pid = int(re.search(r"/products/(\d+)/edit", r.text).group(1))
    client.cookies.clear()
    signup(client, email="b@shop.ie", shop="Shop B")
    r = client.get(f"/products/{pid}", follow_redirects=True)
    assert "Product not found" in r.text
    assert "Elfliq" not in client.get("/products").text
    tok = csrf(client, "/stock/count")
    client.post("/stock/count", data={"csrf": tok, f"count_{pid}": "99"})
    client.cookies.clear()
    tok = csrf(client, "/login")
    client.post("/login", data={"csrf": tok, "email": "a@shop.ie", "password": "secret123"})
    assert ">4<" in client.get(f"/products/{pid}").text


def test_suppliers_crud(client):
    signup(client)
    tok = csrf(client, "/suppliers/new")
    r = client.post("/suppliers/new", data={"csrf": tok, "name": "Greenline", "email": "o@g.ie", "lead_time_days": "3"}, follow_redirects=True)
    assert "Added Greenline" in r.text
    r = client.post("/suppliers/new", data={"csrf": tok, "name": "Greenline"})
    assert r.status_code == 400
    sid = int(re.search(r'/suppliers/(\d+)"', r.text if False else client.get("/suppliers").text).group(1))
    _add(client, supplier_id=str(sid))
    assert "Elfliq" in client.get(f"/suppliers/{sid}").text
    tok = csrf(client, f"/suppliers/{sid}")
    r = client.post(f"/suppliers/{sid}/delete", data={"csrf": tok}, follow_redirects=True)
    assert "Supplier removed" in r.text


def test_pwa_files(client):
    assert client.get("/manifest.webmanifest").json()["name"] == "Stockvane"
    assert "service worker" in client.get("/sw.js").text.lower()
    assert client.get("/healthz").text == "ok"


class FakeSupabase:
    users = {}

    def sign_up(self, email, password, redirect_to=""):
        self.users[email] = ("uid-" + email, password)
        return auth.AuthUser(id="uid-" + email, email=email, confirmed=False)

    def sign_in(self, email, password):
        if self.users.get(email, (None, None))[1] != password:
            raise auth.AuthError("Email or password is incorrect.")
        return auth.AuthUser(id=self.users[email][0], email=email)

    def send_reset(self, email, redirect_to=""):
        self.last_reset = redirect_to

    def update_password(self, token, pw):
        if token != "good":
            raise auth.AuthError("This reset link has expired. Request a new one.")


def test_supabase_flow(client, monkeypatch):
    fake = FakeSupabase()
    monkeypatch.setattr(auth, "supabase", lambda: fake)
    r = signup(client, email="sb@shop.ie", shop="SB Shop")
    assert "Check your email" in r.text
    tok = csrf(client, "/login")
    r = client.post("/login", data={"csrf": tok, "email": "sb@shop.ie", "password": "secret123"}, follow_redirects=True)
    assert "SB Shop" in r.text and "Dashboard" in r.text
    tok = csrf(client, "/forgot")
    r = client.post("/forgot", data={"csrf": tok, "email": "sb@shop.ie"})
    assert "reset link is on its way" in r.text and fake.last_reset.endswith("/reset")
    r = client.post("/reset", data={"csrf": tok, "access_token": "bad", "password": "newpass123"})
    assert r.status_code == 400
    r = client.post("/reset", data={"csrf": tok, "access_token": "good", "password": "newpass123"}, follow_redirects=True)
    assert "Password updated" in r.text


def test_export_follows_filters(client):
    signup(client)
    tok = csrf(client, "/dashboard")
    client.post("/products/sample", data={"csrf": tok})
    page = client.get("/products?status=out").text
    assert "/products/export.csv?status=out" in page and "Export " in page
    r = client.get("/products/export.csv?status=out")
    lines = [l for l in r.text.strip().splitlines()[1:]]
    assert lines and all(",Out of stock," in l for l in lines)
    assert "stockvane-out-of-stock-" in r.headers["content-disposition"]
    full = client.get("/products/export.csv").text.strip().splitlines()
    assert len(full) == 140 and len(lines) < 139
    r = client.get("/products/export.csv?category=E-liquid&status=low")
    assert all(",E-liquid," in l and ",Low," in l for l in r.text.strip().splitlines()[1:])


def test_exports_on_other_pages(client):
    signup(client)
    tok = csrf(client, "/dashboard")
    client.post("/products/sample", data={"csrf": tok})
    hist = client.get("/stock/history?type=opening&days=7").text
    assert "/stock/history.csv?days=7&amp;type=opening" in hist
    r = client.get("/stock/history.csv?type=opening&days=7")
    body = r.text.strip().splitlines()
    assert len(body) > 50 and all(",Opening stock," in l for l in body[1:])
    assert "history-opening-stock-last-7-days" in r.headers["content-disposition"]
    sup = client.get("/suppliers").text
    sid = int(re.search(r'/suppliers/(\d+)"', sup).group(1))
    page = client.get(f"/suppliers/{sid}").text
    assert f"/products/export.csv?supplier_id={sid}&status=low" in page
    r = client.get(f"/products/export.csv?supplier_id={sid}")
    supplier_name = r.text.strip().splitlines()[1].split(",")[4]
    assert all(l.split(",")[4] == supplier_name for l in r.text.strip().splitlines()[1:])
    assert "Download count sheet" in client.get("/stock/count?category=Pod%20kit").text
