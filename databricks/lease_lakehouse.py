# Databricks notebook source
# MAGIC %md
# MAGIC # Champaign Lease Intelligence: lakehouse
# MAGIC
# MAGIC Loads every daily scrape into Delta tables, normalizes prices with PySpark, checks the
# MAGIC PySpark output against the original pandas code, and logs the rent model to MLflow.
# MAGIC
# MAGIC | Layer | Table | What it holds |
# MAGIC |---|---|---|
# MAGIC | Bronze | `bronze_<source>` | Every scraped row as text, plus its source file (append-only) |
# MAGIC | Silver | `silver_listings_daily` | One row per listing per day, per-bed prices normalized (PySpark) |
# MAGIC | Gold | `gold_latest` | Newest scrape of each source (what the website shows) |
# MAGIC | Gold | `gold_daily_summary` | Listings, open listings, median rent per bed by manager and day |
# MAGIC | Gold | `gold_price_changes` | Each day a listing's price changed (window function) |
# MAGIC
# MAGIC **Setup (once):** this repo as a Git folder on `main` (this notebook), and a second Git folder
# MAGIC of the same repo on the `data` branch named `champaign-lease-data`. Then Run all.

# COMMAND ----------

# MAGIC %pip install -q "mlflow>=2.16" scikit-learn

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

import os
import sys

CATALOG, SCHEMA = "workspace", "lease"
USER = spark.sql("SELECT current_user()").first()[0]

dbutils.widgets.text("data_root", f"/Workspace/Users/{USER}/champaign-lease-data",
                     "Data Git folder (data branch)")
dbutils.widgets.dropdown("refresh_data", "yes", ["yes", "no"], "Pull latest data first")
DATA_ROOT = dbutils.widgets.get("data_root").rstrip("/")
DATA_DIR = f"{DATA_ROOT}/data"

# This notebook lives in <repo>/databricks/, so the repo root (with src/) is one level up.
REPO_ROOT = os.path.dirname(os.getcwd())
if not os.path.exists(f"{REPO_ROOT}/src/lakehouse.py"):
    raise RuntimeError(f"Can't find src/ at {REPO_ROOT}. Open this notebook from the repo's Git folder.")
sys.path.insert(0, REPO_ROOT)

spark.sql(f"CREATE SCHEMA IF NOT EXISTS {CATALOG}.{SCHEMA}")
T = lambda name: f"{CATALOG}.{SCHEMA}.{name}"  # noqa: E731
print("Code:", REPO_ROOT, "\nData:", DATA_DIR)

# COMMAND ----------

# MAGIC %md ## 1. Get the newest data
# MAGIC Pulls the `data` Git folder to the latest commit (the daily GitHub Action adds a file per
# MAGIC source each morning). If this fails, click the branch name on the Git folder and **Pull**.

# COMMAND ----------

if dbutils.widgets.get("refresh_data") == "yes":
    try:
        from databricks.sdk import WorkspaceClient
        w = WorkspaceClient()
        status = w.workspace.get_status(DATA_ROOT.removeprefix("/Workspace"))
        w.repos.update(repo_id=status.object_id, branch="data")
        print("Pulled the latest data branch.")
    except Exception as e:  # noqa: BLE001
        print(f"Couldn't pull automatically ({type(e).__name__}: {e}).\n"
              "Using the files already in the Git folder; pull it by hand for newer data.")

if not os.path.isdir(DATA_DIR):
    raise RuntimeError(f"No data folder at {DATA_DIR}. Create the data-branch Git folder (see top).")
print(len(os.listdir(DATA_DIR)), "daily files available")

# COMMAND ----------

# MAGIC %md ## 2. Bronze: raw rows into Delta (only files not loaded before)

# COMMAND ----------

from src import lakehouse as L

loaded = []
for prefix in L.LAYOUTS:
    files = L.files_for(DATA_DIR, prefix)
    if not files:
        continue
    table = T(L.bronze_table_name(prefix))
    done = (set() if not spark.catalog.tableExists(table) else
            {r[0] for r in spark.table(table).select("_source_file").distinct().collect()})
    new = [f for f in files if os.path.basename(f) not in done]
    if new:
        (L.to_spark(spark, L.read_raw(new)).write.mode("append")
          .option("mergeSchema", "true").saveAsTable(table))
    loaded.append({"source": prefix, "files_total": len(files), "files_added": len(new)})
display(loaded)

# COMMAND ----------

# MAGIC %md ## 3. Silver: normalize per-bed prices in PySpark

# COMMAND ----------

bronze = {p: spark.table(T(L.bronze_table_name(p))) for p in L.LAYOUTS
          if spark.catalog.tableExists(T(L.bronze_table_name(p)))}
(L.silver(bronze).write.mode("overwrite").option("overwriteSchema", "true")
  .saveAsTable(T("silver_listings_daily")))
silver = spark.table(T("silver_listings_daily"))
print(silver.count(), "listing-days in silver")

checks = L.silver_checks(silver)
display(checks)
if checks["failing_rows"].sum():
    raise ValueError("Silver data-quality checks failed: see the table above.")

# COMMAND ----------

# MAGIC %md ### Parity: does the PySpark port match the original pandas code exactly?

# COMMAND ----------

parity = L.check_parity(silver, DATA_DIR)
print(f"PySpark rows: {parity['spark_rows']:,}   pandas rows: {parity['pandas_rows']:,}   "
      f"mismatched records: {parity['mismatched_records']}")
if parity["mismatched_records"]:
    display(parity["examples"].reset_index())
    raise ValueError("PySpark and pandas disagree: see the examples above.")

# COMMAND ----------

# MAGIC %md ## 4. Gold tables

# COMMAND ----------

for name, build in [("gold_latest", L.gold_latest), ("gold_daily_summary", L.gold_daily_summary),
                    ("gold_price_changes", L.gold_price_changes)]:
    build(silver).write.mode("overwrite").option("overwriteSchema", "true").saveAsTable(T(name))
    print(f"{name}: {spark.table(T(name)).count():,} rows")

# COMMAND ----------

# MAGIC %sql
# MAGIC -- Today's market by manager
# MAGIC SELECT manager, open_listings, median_rent_per_bed
# MAGIC FROM workspace.lease.gold_daily_summary
# MAGIC WHERE scraped_on = (SELECT max(scraped_on) FROM workspace.lease.gold_daily_summary)
# MAGIC ORDER BY median_rent_per_bed DESC

# COMMAND ----------

# MAGIC %md ## 5. Rent model, tracked in MLflow

# COMMAND ----------

import pandas as pd

from src.geo.geocode import attach_distance
from src.model import model_table
from src.tracking import log_rent_models

geocodes = pd.read_csv(f"{DATA_ROOT}/reference/geocodes.csv")
latest = spark.table(T("gold_latest")).toPandas()
d = model_table(attach_distance(latest, geocodes))
run_id, results = log_rent_models(d, experiment=f"/Users/{USER}/champaign-rent-model")
display(results.round(3))
print(f"MLflow run {run_id}: open Experiments in the left sidebar > champaign-rent-model")

# COMMAND ----------

# MAGIC %md ## 6. Delta history (every write is versioned)

# COMMAND ----------

# MAGIC %sql
# MAGIC DESCRIBE HISTORY workspace.lease.silver_listings_daily
