import io
import re

from openpyxl import Workbook

from conftest import csrf, signup


def _sample(client):
    signup(client)
    tok = csrf(client, "/dashboard")
    client.post("/products/sample", data={"csrf": tok})
    return tok


def _suggest_and_create(client):
    page = client.get("/orders/suggest").text
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    data = {"csrf": tok}
    for pid, qty in re.findall(r'name="qty_(\d+)" value="(\d+)"', page):
        data[f"qty_{pid}"] = qty
        data[f"inc_{pid}"] = "1"
    return client.post("/orders/suggest", data=data, follow_redirects=True), data


def test_suggested_order_creates_one_po_per_supplier(client):
    _sample(client)
    assert "need ordering" in client.get("/dashboard").text
    r, data = _suggest_and_create(client)
    assert "draft orders created" in r.text or "Draft PO-00001 created" in r.text
    orders = client.get("/orders?status=draft").text
    n = len(set(re.findall(r"PO-\d{5}", orders)))
    assert n >= 2
    # everything is now on order, so the suggestion is empty
    assert "Nothing needs ordering" in client.get("/orders/suggest").text


def _first_draft(client):
    return int(re.search(r'/orders/(\d+)\'', client.get("/orders?status=draft").text).group(1))


def test_edit_send_and_receive_typed_with_shortage(client):
    _sample(client)
    _suggest_and_create(client)
    po_id = _first_draft(client)
    page = client.get(f"/orders/{po_id}").text
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    lines = re.findall(r'name="qty_(\d+)" value="(\d+)"', page)
    # bump the first line to 5
    first_line = lines[0][0]
    client.post(f"/orders/{po_id}/update", data={"csrf": tok, f"qty_{first_line}": "5"})
    r = client.post(f"/orders/{po_id}/send", data={"csrf": tok}, follow_redirects=True)
    assert "marked as sent" in r.text and "Receive delivery" in r.text
    assert "Deliveries due" in client.get("/dashboard").text
    # typed receive: prefilled with ordered quantities
    page = client.get(f"/goods-in/new?po_id={po_id}&method=typed").text
    recv = dict(re.findall(r'name="recv_(\d+)" value="(\d+)"', page))
    assert recv
    pids = list(recv)
    recv[pids[0]] = str(int(recv[pids[0]]) - 1)       # one short
    if len(pids) > 1:
        recv[pids[1]] = "0"                            # one missing
    data = {"csrf": tok, "stage": "input", "method": "typed", "po_id": str(po_id), "reference": "DN-1001"}
    data.update({f"recv_{k}": v for k, v in recv.items()})
    r = client.post("/goods-in/check", data=data)
    assert "Short" in r.text and "Check delivery" in r.text
    if len(pids) > 1:
        assert "Missing" in r.text
    conf = {k: v for k, v in data.items() if k != "stage"}
    r = client.post("/goods-in/confirm", data=conf, follow_redirects=True)
    assert "Delivery confirmed" in r.text and "Message to supplier" in r.text and "DN-1001" in r.text
    po_page = client.get(f"/orders/{po_id}").text
    assert "Part received" in po_page
    hist = client.get("/stock/history?type=goods_in").text
    assert "PO-0000" in hist
    assert "Fill rate" in client.get("/suppliers").text


def test_upload_sample_note_and_extra_lines(client):
    _sample(client)
    _suggest_and_create(client)
    po_id = _first_draft(client)
    tok = csrf(client, f"/orders/{po_id}")
    client.post(f"/orders/{po_id}/send", data={"csrf": tok})
    note = client.get(f"/orders/{po_id}/sample-note.csv").text
    assert note.startswith("Item Code,Description,Qty Delivered")
    note += "9999999999999,MYSTERY ITEM,2\n"
    r = client.post("/goods-in/check", data={"csrf": tok, "stage": "input", "method": "upload", "po_id": str(po_id)},
                    files={"file": ("note.csv", note.encode(), "text/csv")})
    assert r.status_code == 200 and "Couldn't match 1 line" in r.text and "MYSTERY ITEM" in r.text
    form = dict(re.findall(r'name="(recv_\d+)" value="(\d+)"', r.text))
    form.update({"csrf": tok, "method": "upload", "po_id": str(po_id), "reference": "INV-77",
                 "unm_text_0": "MYSTERY ITEM", "unm_code_0": "9999999999999", "unm_qty_0": "2", "unm_map_0": ""})
    r = client.post("/goods-in/confirm", data=form, follow_redirects=True)
    assert "Delivery confirmed" in r.text


def test_excel_note_matches_by_description(client):
    _sample(client)
    _suggest_and_create(client)
    po_id = _first_draft(client)
    tok = csrf(client, f"/orders/{po_id}")
    client.post(f"/orders/{po_id}/send", data={"csrf": tok})
    po_page = client.get(f"/orders/{po_id}").text
    names = re.findall(r'<td><a href="/products/\d+">([^<]+)</a>', po_page)
    wb = Workbook(); ws = wb.active
    ws.append(["Description", "Qty Shipped"])
    for nm in names:
        ws.append([nm.upper(), 1])
    buf = io.BytesIO(); wb.save(buf)
    r = client.post("/goods-in/check", data={"csrf": tok, "stage": "input", "method": "upload", "po_id": str(po_id)},
                    files={"file": ("note.xlsx", buf.getvalue(), "application/octet-stream")})
    assert r.status_code == 200 and "Couldn't match" not in r.text


def test_scan_and_delivery_without_order(client):
    _sample(client)
    sup = client.get("/suppliers").text
    sid = int(re.search(r'/suppliers/(\d+)"', sup).group(1))
    page = client.get(f"/goods-in/new?supplier_id={sid}&method=scan").text
    assert "gi-catalogue" in page
    cat_json = re.search(r'id="gi-catalogue" type="application/json">(.*?)</script>', page, re.S).group(1)
    import json
    cat = json.loads(cat_json)
    code, item = next(iter(cat.items()))
    tok = csrf(client, "/goods-in")
    r = client.post("/goods-in/check", data={"csrf": tok, "stage": "input", "method": "scan", "supplier_id": str(sid),
                                             f"recv_{item['id']}": "3", "unk_code": "123", "unk_qty": "1"})
    assert "Unknown" not in r.text and "123" in r.text
    r = client.post("/goods-in/confirm", data={"csrf": tok, "method": "scan", "supplier_id": str(sid),
                                               f"recv_{item['id']}": "3"}, follow_redirects=True)
    assert "3 units added" in r.text


def test_photo_mode_without_key_explains(client, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    _sample(client)
    sid = int(re.search(r'/suppliers/(\d+)"', client.get("/suppliers").text).group(1))
    assert "isn't switched on yet" in client.get(f"/goods-in/new?supplier_id={sid}&method=photo").text


def test_photo_mode_with_fake_ai(client, monkeypatch):
    from app import vision
    _sample(client)
    _suggest_and_create(client)
    po_id = _first_draft(client)
    tok = csrf(client, f"/orders/{po_id}")
    client.post(f"/orders/{po_id}/send", data={"csrf": tok})
    names = re.findall(r'<td><a href="/products/\d+">([^<]+)</a>', client.get(f"/orders/{po_id}").text)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(vision, "read_delivery_note",
                        lambda img, mt: ("DN-55", [{"name": n, "stock": "1", "barcode": "", "sku": ""} for n in names]))
    r = client.post("/goods-in/check", data={"csrf": tok, "stage": "input", "method": "photo", "po_id": str(po_id)},
                    files={"file": ("p.jpg", b"fakejpeg", "image/jpeg")})
    assert "DN-55" in r.text


def test_other_shop_cannot_open_orders(client):
    _sample(client)
    _suggest_and_create(client)
    po_id = _first_draft(client)
    client.cookies.clear()
    signup(client, email="b@shop.ie", shop="Shop B")
    assert "Order not found" in client.get(f"/orders/{po_id}", follow_redirects=True).text
    assert "Choose an open order" in client.get(f"/goods-in/new?po_id={po_id}", follow_redirects=True).text
