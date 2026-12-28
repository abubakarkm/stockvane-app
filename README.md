# Stockvane

Stock control and reordering for independent shops. Stockvane is a web app that can be installed on a computer or phone like a normal app.

**Version 0.3:** accounts and logins, products, suppliers, stock counts with barcode scanning, stock adjustments, full stock history, purchase orders, goods in with delivery checks, supplier performance, and sales from Epos Now, SumUp or imported reports.

> The original portfolio demo with simulated data and AI forecasting lives at [stockvane.streamlit.app](https://stockvane.streamlit.app) ([repo](https://github.com/abubakarkm/stockvane-inventory-system)). This repository is the production version that real shops can use.

## Features

| Area | What it does |
|---|---|
| Accounts | Sign up, log in, password reset by email (Supabase Auth). Each shop sees only its own data. |
| Dashboard | Out of stock, low stock, overstock and stock value at a glance, plus recent stock activity |
| Products | Add, edit and remove products with barcode, SKU, category, supplier, cost and price, reorder point and target stock |
| Import / export | Upload a CSV or Excel export from a till or supplier; columns are recognised automatically |
| Stock count | Type shelf counts or scan items with a USB barcode scanner; differences are shown live |
| Adjustments | Goods in, damaged, expired, returned to supplier, customer returns and sales, each recorded with a reason |
| Stock history | Every stock change, with who made it, when and why |
| Suppliers | Contacts, lead times, linked products and how many are running low |
| Purchase orders | Suggested order from low stock (one draft per supplier, minus anything already on order), manual orders, mark as sent, email text, CSV and print |
| Goods in | Receive deliveries four ways: upload the supplier's Excel/CSV note, type quantities, scan items, or read a photo of the paper note with AI. Each line is checked against the order (complete, short, missing, over, not ordered) before stock is added |
| Supplier claims | Differences become a ready-to-send message to the supplier |
| Supplier performance | Fill rate, lines delivered in full and on-time rate per supplier, built from real deliveries |
| Sales | Sales reduce stock automatically. Sales page with period and source filters, units per day, top sellers and filtered export |
| Till connections | Epos Now (REST API) and SumUp (Sales API) connectors: encrypted credentials, test connection, sync now, automatic catch-up, duplicate protection by sale ID, and sales from before connecting are skipped |
| Sales import | Upload any till's sales report (CSV/Excel) with a preview before anything changes; the same file can't be imported twice |
| Item matching | Till items are matched by barcode, SKU, then name; anything unmatched waits for a one-time match that is remembered and applied to past sales |
| Demo till | Rings up realistic sales for demonstrations |
| Installable | Works in any browser and can be installed to the desktop or home screen |

## Coming next

- AI demand forecasting and smart reorder targets from real sales
- Always-on syncing and webhooks once Epos Now's webhook API supports sales events
- Live sales from Epos Now and SumUp

## Tech stack

Python · FastAPI · Jinja templates · SQLAlchemy · PostgreSQL (Supabase) · Supabase Auth · hosted on Render

## Run it on your computer

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000. Without Supabase keys the app uses a local SQLite database and a local test login. Copy `.env.example` to `.env` to connect it to Supabase.

Run the tests with `pytest`.

## Deploy

See [SETUP.md](SETUP.md) for step-by-step instructions to put Stockvane online with Supabase and Render.

## Author

**Muhammad Abu Bakar**, MSc Procurement and Supply Chain, Griffith College Dublin · [LinkedIn](https://www.linkedin.com/in/muhammad-abu-bakar-85954713b)

## License

MIT

## AI forecast (v0.4)
- Weekly sales history per product from the till, imports or demo history.
- Two models are back-tested on the last 4 weeks against a simple 4-week average: exponential smoothing with a damped trend, and a gradient-boosting model (scikit-learn, Poisson loss) trained across all products. The more accurate one is used, and the page shows the error figures.
- Products labelled Fast / Steady / Slow / No sales within their own category, plus At risk (stock runs out before a delivery could arrive) and Overstock (more than 8 weeks of cover).
- Category summary with trend, and filters by category and label; export follows the filters.
- Smart targets: reorder point = forecast × (supplier lead time + review week) + safety stock at a 90% service level. Apply to ticked products and the suggested purchase order uses them.
