"""Lakehouse version of the pipeline, for Databricks (also runs on a local Spark).

    bronze_<source>        every scraped row as text, plus the file it came from (append-only)
    silver_listings_daily  one row per listing per day in the common columns: the per-bed price
                           normalization from src/normalize.py, ported to PySpark
    gold_latest            newest scrape of each source (what the website shows)
    gold_daily_summary     listings, open listings and median rent per bed, per manager per day
    gold_price_changes     every day a listing's lowest per-bed price changed

The notebook databricks/lease_lakehouse.py runs these steps and saves each as a Delta table.
check_parity() re-runs the original pandas code on the same files and confirms the PySpark
port gives the same answer row for row, so the two can't silently drift apart.
"""

from __future__ import annotations

import glob
import os
from datetime import datetime, timezone

import pandas as pd
from pyspark.sql import DataFrame, SparkSession, Window
from pyspark.sql import functions as F
from pyspark.sql.types import StringType, StructField, StructType

from src import normalize as N

# Which normalizer each source uses, read from src/normalize.py so the two stay in step.
LAYOUTS = {
    prefix: {"from_appfolio": "appfolio", "from_greenstreet": "greenstreet",
             "from_jsm": "jsm", "from_standard": "standard"}[fn.__name__]
    for prefix, fn in N.SOURCES.items()
}
NUMERIC_COLUMNS = ["rent_per_bed_min", "rent_per_bed_max", "beds_min", "beds_max",
                   "fees_per_bed", "listed_price"]


def bronze_table_name(prefix: str) -> str:
    return "bronze_" + prefix.replace("-", "_")


# ---------------------------------------------------------------- bronze

def files_for(data_dir: str, prefix: str) -> list[str]:
    return sorted(glob.glob(os.path.join(data_dir, f"{prefix}_*.csv")))


def read_raw(files: list[str]) -> pd.DataFrame:
    """Read daily CSVs exactly as scraped: every value as text, nothing parsed yet.

    Files are combined by column name, so a column added later (e.g. AppFolio's
    description) is simply empty for older days instead of shifting other columns."""
    frames = []
    for path in files:
        df = pd.read_csv(path, dtype=str, keep_default_na=False, na_values=[""])
        df["_source_file"] = os.path.basename(path)
        frames.append(df)
    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames, ignore_index=True)
    out["_ingested_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return out.astype(object).where(out.notna(), None)


def to_spark(spark: SparkSession, pdf: pd.DataFrame) -> DataFrame:
    schema = StructType([StructField(c, StringType(), True) for c in pdf.columns])
    return spark.createDataFrame(pdf.to_dict("records"), schema=schema)


# ---------------------------------------------------------------- silver (the PySpark port)

def _col(df: DataFrame, name: str, cast: str | None = None):
    """Column if this source has it, else null (older files lack some columns)."""
    c = F.col(name) if name in df.columns else F.lit(None)
    return c.cast(cast) if cast else c.cast("string")


def _ids(df: DataFrame, fallback: str):
    return F.col("external_id") if "external_id" in df.columns else F.col(fallback)


def _clip1(beds):
    """beds with studios (0) counted as 1; null stays null (F.greatest alone would skip it)."""
    return F.when(beds.isNotNull(), F.greatest(beds, F.lit(1.0)))


def _one_bed(beds):
    return F.coalesce(beds, F.lit(99.0)) <= 1


def _appfolio(df: DataFrame) -> DataFrame:
    """Single units, usually whole-unit rent: split by bedrooms unless the listing says
    it's a room rented individually, or the split would be implausibly low."""
    rent, beds = _col(df, "rent", "double"), _col(df, "beds", "double")
    text = F.coalesce(_col(df, "title"), F.lit(""))
    if "description" in df.columns:
        text = F.concat_ws(" ", text, F.coalesce(F.col("description"), F.lit("")))
    split_price = F.bround(rent / _clip1(beds), 0)
    basis = (F.when(_one_bed(beds), N.BASIS_ONE_BED)
             .when(text.rlike("(?i)" + N.PER_PERSON_RE), N.BASIS_PER_PERSON)
             .when(F.coalesce(rent / _clip1(beds) < N.MIN_PLAUSIBLE_PER_BED, F.lit(False)),
                   N.BASIS_ASSUMED)
             .otherwise(N.BASIS_SPLIT))
    per_bed = F.when(basis == N.BASIS_SPLIT, split_price).otherwise(rent)
    return df.select(
        F.col("manager"), _ids(df, "address").alias("listing_id"),
        F.coalesce(_col(df, "address"), _col(df, "title")).alias("name"),
        per_bed.alias("rent_per_bed_min"), per_bed.alias("rent_per_bed_max"),
        beds.alias("beds_min"), beds.alias("beds_max"),
        _col(df, "available_raw").alias("available"), F.col("url"), F.col("scraped_on"),
        F.lit("Available").alias("status"),
        F.when(rent.isNotNull(), basis).alias("price_basis"),
        F.lit(None).cast("double").alias("fees_per_bed"),
        F.lit(None).cast("double").alias("listed_price"),
        F.col("_source_file"))


def _greenstreet(df: DataFrame) -> DataFrame:
    """Buildings that already list a per-bed price range."""
    return df.select(
        F.col("manager"), _ids(df, "name").alias("listing_id"), F.col("name"),
        _col(df, "rent_per_bed_min", "double").alias("rent_per_bed_min"),
        _col(df, "rent_per_bed_max", "double").alias("rent_per_bed_max"),
        _col(df, "beds_min", "double").alias("beds_min"),
        _col(df, "beds_max", "double").alias("beds_max"),
        _col(df, "available_raw").alias("available"), F.col("url"), F.col("scraped_on"),
        F.lit("Available").alias("status"), F.lit(N.BASIS_RANGE).alias("price_basis"),
        F.lit(None).cast("double").alias("fees_per_bed"),
        F.lit(None).cast("double").alias("listed_price"),
        F.col("_source_file"))


def _jsm(df: DataFrame) -> DataFrame:
    """Unit types: per-person price when listed, else unit price split by bedrooms."""
    beds = _col(df, "beds", "double")
    person_lo = _col(df, "rent_person_min", "double")
    person_hi = _col(df, "rent_person_max", "double")
    split = lambda c: F.bround(_col(df, c, "double") / _clip1(beds), 0)  # noqa: E731
    basis = (F.when(person_lo.isNotNull(), N.BASIS_PER_PERSON)
             .when(_one_bed(beds), N.BASIS_ONE_BED).otherwise(N.BASIS_SPLIT))
    return df.select(
        F.col("manager"), _ids(df, "name").alias("listing_id"), F.col("name"),
        F.coalesce(person_lo, split("rent_unit_min")).alias("rent_per_bed_min"),
        F.coalesce(person_hi, split("rent_unit_max")).alias("rent_per_bed_max"),
        beds.alias("beds_min"), beds.alias("beds_max"),
        _col(df, "terms").alias("available"), F.col("url"), F.col("scraped_on"),
        F.lit("Available").alias("status"), basis.alias("price_basis"),
        F.lit(None).cast("double").alias("fees_per_bed"),
        F.lit(None).cast("double").alias("listed_price"),
        F.col("_source_file"))


def _standard(df: DataFrame) -> DataFrame:
    """Newer scrapers already write per-bed prices, a status and how the price was derived."""
    beds = _col(df, "beds", "double")
    return df.select(
        F.col("manager"), _ids(df, "name").alias("listing_id"), F.col("name"),
        _col(df, "rent_per_bed_min", "double").alias("rent_per_bed_min"),
        _col(df, "rent_per_bed_max", "double").alias("rent_per_bed_max"),
        beds.alias("beds_min"), beds.alias("beds_max"),
        _col(df, "available").alias("available"), F.col("url"), F.col("scraped_on"),
        F.coalesce(_col(df, "status"), F.lit("Available")).alias("status"),
        _col(df, "price_basis").alias("price_basis"),
        _col(df, "fees_per_bed", "double").alias("fees_per_bed"),
        _col(df, "listed_price", "double").alias("listed_price"),
        F.col("_source_file"))


NORMALIZERS = {"appfolio": _appfolio, "greenstreet": _greenstreet, "jsm": _jsm,
               "standard": _standard}


def normalize_source(df: DataFrame, prefix: str) -> DataFrame:
    return NORMALIZERS[LAYOUTS[prefix]](df).withColumn("source", F.lit(prefix))


def silver(bronze: dict[str, DataFrame]) -> DataFrame:
    """All sources in the common columns, one row per listing per day."""
    parts = [normalize_source(df, prefix) for prefix, df in bronze.items()]
    out = parts[0]
    for p in parts[1:]:
        out = out.unionByName(p)
    return (out.withColumn("scraped_on", F.to_date("scraped_on"))
               .withColumn("is_open", F.col("status").isin(*N.OPEN_STATUSES)))


def silver_checks(df: DataFrame) -> pd.DataFrame:
    """Row-level data-quality checks on the silver table (counts of failing rows)."""
    lo, hi = 200, 3000
    priced = F.col("rent_per_bed_min").isNotNull()
    exprs = {
        "missing manager / listing id / date": (F.col("manager").isNull()
                                                | F.col("listing_id").isNull()
                                                | F.col("scraped_on").isNull()),
        f"per-bed price outside ${lo}-{hi}": priced & ~F.col("rent_per_bed_min").between(lo, hi),
        "min price above max price": F.col("rent_per_bed_min") > F.col("rent_per_bed_max"),
        "priced but no price basis": priced & F.col("price_basis").isNull(),
    }
    row = df.select([F.sum(e.cast("int")).alias(k) for k, e in exprs.items()]).first()
    dupes = (df.groupBy("source", "listing_id", "scraped_on").count()
               .filter("count > 1").count())
    rows = [{"check": k, "failing_rows": int(row[k] or 0)} for k in exprs]
    rows.append({"check": "duplicate listing on the same day", "failing_rows": dupes})
    return pd.DataFrame(rows)


# ---------------------------------------------------------------- gold

def gold_latest(silver_df: DataFrame) -> DataFrame:
    """Newest scrape of each source: the same rows the website shows."""
    newest = Window.partitionBy("source")
    return (silver_df.withColumn("_newest", F.max("scraped_on").over(newest))
                     .filter(F.col("scraped_on") == F.col("_newest")).drop("_newest"))


def gold_daily_summary(silver_df: DataFrame) -> DataFrame:
    return (silver_df.groupBy("scraped_on", "manager")
            .agg(F.count("*").alias("listings"),
                 F.sum(F.col("is_open").cast("int")).alias("open_listings"),
                 F.median(F.when(F.col("is_open"), F.col("rent_per_bed_min")))
                  .alias("median_rent_per_bed"))
            .orderBy("scraped_on", "manager"))


def gold_price_changes(silver_df: DataFrame) -> DataFrame:
    """Each day a listing's lowest per-bed price differs from the previous scrape (LAG)."""
    daily = (silver_df.filter(F.col("rent_per_bed_min").isNotNull())
             .groupBy("manager", "listing_id", "name", "scraped_on")
             .agg(F.min("rent_per_bed_min").alias("price")))
    w = Window.partitionBy("manager", "listing_id").orderBy("scraped_on")
    return (daily.withColumn("previous_price", F.lag("price").over(w))
                 .withColumn("previous_date", F.lag("scraped_on").over(w))
                 .filter(F.col("previous_price").isNotNull()
                         & (F.col("price") != F.col("previous_price")))
                 .withColumn("change", F.col("price") - F.col("previous_price"))
                 .orderBy("scraped_on", "manager"))


# ---------------------------------------------------------------- parity with pandas

def pandas_reference(data_dir: str) -> pd.DataFrame:
    """The original pandas normalizers, run on every daily file."""
    frames = []
    for prefix, normalize in N.SOURCES.items():
        for path in files_for(data_dir, prefix):
            frames.append(normalize(pd.read_csv(path)).assign(source=prefix))
    return pd.concat(frames, ignore_index=True)


def _canonical(df: pd.DataFrame) -> pd.DataFrame:
    cols = ["source"] + N.COLUMNS
    out = df[cols].copy()
    for c in NUMERIC_COLUMNS:
        out[c] = pd.to_numeric(out[c], errors="coerce").astype(float).round(2)  # 2 == 2.0
    for c in cols:
        if c not in NUMERIC_COLUMNS:
            out[c] = out[c].map(lambda v: None if v is None or (isinstance(v, float) and pd.isna(v))
                                else str(v))
    out["scraped_on"] = out["scraped_on"].str[:10]
    return out.astype(object).where(out.notna(), "<null>").astype(str)


def check_parity(silver_df: DataFrame, data_dir: str) -> dict:
    """Compare the PySpark silver rows with the pandas output for the same files.

    Rows are compared as whole records (every common column), counted with duplicates,
    so any difference in any value shows up as a mismatch."""
    spark_rows = _canonical(silver_df.drop("_source_file", "is_open").toPandas())
    pandas_rows = _canonical(pandas_reference(data_dir))
    key = list(spark_rows.columns)
    a = spark_rows.value_counts(subset=key).rename("spark")
    b = pandas_rows.value_counts(subset=key).rename("pandas")
    both = pd.concat([a, b], axis=1).fillna(0)
    diff = both[both["spark"] != both["pandas"]]
    return {"spark_rows": len(spark_rows), "pandas_rows": len(pandas_rows),
            "mismatched_records": int(len(diff)), "examples": diff.head(10)}
