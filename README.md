# ecommerce-data-pipeline

I built this to practice the full data flow — not just writing SQL in a notebook, but getting data from raw files into a warehouse, modeling it, and actually answering business questions from it.

It's a fake e-commerce store: Python generates CSVs, loads them into SQLite, SQL builds a star schema (staging → dims + fact), then a few analytics queries write out an insights report and SVG charts. Everything runs on the **Python standard library** — no `pip install` to run the pipeline, no API keys, no cloud account.

The data is **synthetic** (fixed seed in `generate_data.py`), so the numbers aren't real business metrics. But anyone can clone this and reproduce the exact same output with one command, which was kind of the point for a portfolio piece.

---

## Architecture

```mermaid
flowchart LR
  Gen["generate_data.py<br/>raw CSVs"] --> Ingest["ingest.py<br/>warehouse.sqlite (raw_*)"]
  Ingest --> Staging["sql/staging/*<br/>stg_* (clean + typecast)"]
  Staging --> Marts["sql/marts/*<br/>star schema"]
  Marts --> Quality["sql/quality/*<br/>stop on bad rows"]
  Quality --> Analysis["analysis.py<br/>SQL + charts"]
  Analysis --> Outputs["outputs/<br/>insights.md + SVG charts"]
```

Classic ELT setup: land raw data untyped, clean it in staging, model into a star schema, check the marts, then query them. The one-command path reloads the raw tables every time. A batch that arrives later can merge in through `src/incremental.py` instead — see [Incremental loading](#incremental-loading).

### Star schema (marts)

```
            dim_customers                         dim_products
        (customer_id PK)                        (product_id PK)
        name, country, segment,                 product_name, category,
        signup_date, cohort_month               price, cost, unit_margin
                  \                                   /
                   \                                 /
                    \            fct_orders          /
                     \   grain: one row per order    /
                      ----  line item  --------------
                         order_item_id, order_id,
                         customer_id (FK), product_id (FK),
                         order_date, order_month, status,
                         quantity, unit_price,
                         revenue, cost_amount, gross_profit
```

- **`fct_orders`** — fact table at order-item grain. Measures: `revenue`, `cost_amount`, `gross_profit`. FKs to both dims.
- **`dim_customers`** / **`dim_products`** — conformed dimensions. `cohort_month` on customers is what I used for retention analysis.

---

## What the pipeline found

These come from the last run of `src/analysis.py` — see [`outputs/insights.md`](outputs/insights.md) for the full write-up. Re-running the pipeline reproduces the same numbers.

**Dataset:** 2,000 customers · 200 products · 20,002 orders · 51,892 line items · Jan 2024 → Dec 2025 · **$17.26M** completed revenue.

### Revenue grew +312% over 24 months

Monthly revenue went from **$341,713** (Jan 2024) to **$1,409,233** (Dec 2025). There's a clear Q4 bump in the synthetic data — I baked seasonality into the generator.

![Monthly revenue](outputs/charts/monthly_revenue_line.svg)

### Top products are all Electronics

The top 10 by revenue are Electronics SKUs (high ticket). #1 alone did **$570,884**.

![Top products](outputs/charts/top_products_bar.svg)

### Enterprise is ~10% of customers but half the revenue

| Segment | Revenue | % of revenue | AOV |
| --- | --- | --- | --- |
| Enterprise | $8.67M | **50.2%** | $2,749 |
| SMB | $4.46M | 25.9% | $752 |
| Consumer | $4.13M | 23.9% | $605 |

Enterprise AOV is about 4.5× Consumer. Small customer count, big spend — the kind of segment you'd want to keep happy.

![Revenue by segment](outputs/charts/revenue_by_segment_bar.svg)

### Overall AOV is $1,085

15,912 completed orders, average **$1,085**. US is the biggest market at **$6.57M**.

### Cohort retention flattens around ~42%

Signup cohorts: **48.7%** reorder within a month, **45.5%** still active at 3 months, then it levels off near **~42%** by month 6. I used window functions to pool cohorts — details in `src/analysis.py`.

---

## Questions the SQL answers

1. Monthly revenue trend (MoM change with `LAG()`, running total with windowed `SUM()`)
2. Top 10 products by revenue (`RANK()`)
3. Revenue split by segment and country (`SUM() OVER ()` for share-of-total)
4. AOV overall and by segment
5. Signup cohort retention over time

---

## Run it

**Needs:** Python 3.8+. That's it.

```bash
git clone <this-repo>
cd ecommerce-data-pipeline
python3 run_pipeline.py
```

Steps:

```
[1/6] Generate raw data         -> data/raw/*.csv
[2/6] Ingest raw CSVs           -> warehouse.sqlite (raw_* tables)
[3/6] Staging (clean + typecast)-> stg_* views
[4/6] Marts (star schema)       -> dim_customers, dim_products, fct_orders
[5/6] Data quality              -> sql/quality checks (stops here on failure)
[6/6] Analysis (SQL + charts)   -> outputs/insights.md + outputs/charts/*.svg
```

When it finishes, check `outputs/insights.md` and the SVGs in `outputs/charts/`.

---

## Incremental loading

Reloading every CSV is the right full refresh for the seeded demo. It is a waste once orders arrive as a batch: almost all of those rows are already in the warehouse, and appending the file would insert them a second time.

`src/incremental.py` merges one batch into `raw_orders` and `raw_order_items`. Each source has a row in `load_watermarks` (`source`, `watermark`, `rows_applied`, `loaded_at`). A row is applied only when its `updated_at` is strictly newer than that watermark. `updated_at` is an extract timestamp, `YYYY-MM-DDTHH:MM:SS`, so a text comparison is chronological. `order_date` stays the business date.

The write is an upsert on `order_id` or `order_item_id`:

- With no watermark yet, the first run loads the whole batch and stores the latest `updated_at`.
- Running that same batch again applies nothing. `updated_at` is already stored, so a stale copy cannot overwrite the warehouse, and the row count stays the same.
- A correction (same id, newer `updated_at`) overwrites the stored row in place.
- A late order — an `order_date` from before the rows already loaded — still lands when the extract that carried it is newer than the watermark.

The upserts and the watermark update commit in one transaction. If the process stops before that commit, the watermark stays put and the next run tries the batch again.

`generate_data.py` does not write `updated_at`. Those CSVs stay on the full refresh in `ingest.py`. An incremental batch is a directory with `orders.csv`, `order_items.csv`, or both, using the landing columns plus `updated_at`.

```bash
python3 src/incremental.py --batch-dir data/samples/incremental/batch_1
python3 src/incremental.py --batch-dir data/samples/incremental/batch_2
```

`batch_1` inserts orders 1001 and 1002 (1002 is still pending) and two line items. Both watermarks are `2024-06-02T00:00:00`. `batch_2` marks 1002 completed and adds order 1003, placed on 2024-05-18 and extracted at `2024-06-04T08:00:00`, plus that order's line item. The landing tables then hold 3 orders and 3 line items, and both watermarks are `2024-06-04T08:00:00`. Running either directory again prints `applied 0`.

`run_pipeline.py` still drops the raw tables and reloads the generated CSVs, so it wipes an incremental load in `warehouse.sqlite`. The mart quality checks are unchanged and this path does not run a second copy of them.

One file at a time:

```bash
python3 src/incremental.py --source orders --csv data/samples/incremental/batch_1/orders.csv
```

---

## Data quality checks

A null key, a duplicated order line, or a price that went negative used to flow straight into the revenue chart. After the marts are built, `src/quality.py` runs the SQL in `sql/quality/` and the pipeline stops if any check returns rows. Analysis only runs when that gate is clean.

```mermaid
flowchart TD
  Marts["Marts<br/>dim_customers, dim_products, fct_orders"] --> Gate["src/quality.py"]
  Gate --> Nulls["Nulls"]
  Gate --> Dupes["Duplicates"]
  Gate --> Ranges["Ranges and domains"]
  Gate --> FKs["Foreign keys"]
  Gate --> Math["Measure consistency"]
  Nulls --> Ok{"Any failing rows?"}
  Dupes --> Ok
  Ranges --> Ok
  FKs --> Ok
  Math --> Ok
  Ok -->|no| Analysis["analysis.py"]
  Ok -->|yes| Stop["exit 1"]
```

Each file under `sql/quality/` is one check. The SELECT lists the bad rows, and an empty result is a pass.

| Category | What it covers |
| --- | --- |
| Nulls | Required columns on both dimensions and `fct_orders`. Blank strings count as missing. |
| Duplicates | `dim_customers.customer_id`, `dim_products.product_id`, and the fact grain `order_item_id`. |
| Ranges | Segment, country, category, and order status; dates outside Jan 2024–Dec 2025 or not a real calendar day; `quantity < 1`; `price <= 0`; `cost < 0`; `cost > price`. |
| Referential | Fact `customer_id` / `product_id` missing from the dimensions, and an order month earlier than the customer's signup month. |
| Consistency | `cohort_month` vs signup date, margins vs price and cost, `revenue` / `cost_amount` / `gross_profit`, `order_month` vs `order_date`. |

SQLite's `date()` rolls impossible days forward (`2024-02-31` becomes `2024-03-02`), so the date checks require the stored value to equal `date(value)`.

On the seeded warehouse this is quiet: 17 checks, 0 violations, then the insights run as usual. The tests also load a small mart with planted problems (null keys, duplicated ids, a negative price, an orphan customer, revenue that doesn't match quantity × price). That fixture fails 16 checks and reports **48 violations** — 24 nulls, 3 duplicate keys, 11 range issues, 7 consistency issues, 3 broken references.

Check a warehouse you already built:

```bash
python3 src/quality.py
```

Run the tests (pytest is only used here; `run_pipeline.py` and the incremental load still have no third-party packages). The suite covers the quality gate and the watermark load: first run, a replay that inserts nothing, and a late-arriving order.

```bash
pip install -r requirements-dev.txt
pytest -q
```

GitHub Actions runs that same pytest command on push and on pull requests.

---

## Project layout

```
ecommerce-data-pipeline/
├── run_pipeline.py          # orchestrator
├── requirements.txt         # stdlib only — nothing to install
├── requirements-dev.txt     # pytest
├── src/
│   ├── generate_data.py     # synthetic CSVs (seed 42)
│   ├── ingest.py            # CSV → warehouse.sqlite (full refresh)
│   ├── incremental.py       # watermark merge of order batches
│   ├── quality.py           # run sql/quality checks
│   ├── svg_charts.py        # minimal SVG chart helper
│   └── analysis.py          # business SQL → insights.md + charts
├── sql/
│   ├── staging/             # stg_* views
│   ├── marts/               # dim_* + fct_orders
│   └── quality/             # null / duplicate / range / FK checks
├── tests/                   # pytest for quality and incremental load
├── .github/workflows/       # CI: pytest on push and pull request
├── data/
│   ├── raw/                 # generated CSVs (git-ignored)
│   └── samples/incremental/ # two batches for the incremental load
└── outputs/
    ├── insights.md
    └── charts/
```

---

## What I was practicing

- **SQL** — joins, aggregations, window functions (`LAG`, `RANK`, `SUM() OVER`)
- **Modeling** — staging → marts, star schema, picking the right grain for the fact table
- **Python (stdlib)** — data generation, ingestion, orchestration without pulling in pandas/etc.
- **Cohort analysis** — retention curve from signup month
- **Charts** — wrote a tiny SVG renderer instead of matplotlib (mostly to keep deps at zero)
- **Data quality** — SQL checks for nulls, duplicate keys, ranges, and foreign keys, with a hard stop before the charts if they fail
- **Incremental load** — watermark on `updated_at`, upsert on the order key, late rows included when their extract is new

---

## About the data

All fake. `src/generate_data.py` uses `random.seed(42)` and tries to mimic realistic patterns — growth over time, Q4 seasonality, segment-based order sizes, occasional discounts. No real customer data anywhere.

If I were taking this further I'd probably swap SQLite for Postgres, add dbt for the SQL layer, and hook up a real BI tool. For now it does what I needed: something I could explain end-to-end in an interview.
