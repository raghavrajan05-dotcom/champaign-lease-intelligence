"""The PySpark port must give exactly what the pandas normalizers give.

Skipped unless pyspark is installed (pip install pyspark; needs Java 17+)."""

import pandas as pd
import pytest

pytest.importorskip("pyspark")

from src import lakehouse as L  # noqa: E402
from src import normalize as N  # noqa: E402


@pytest.fixture(scope="module")
def spark():
    from pyspark.sql import SparkSession
    s = (SparkSession.builder.master("local[1]").appName("tests")
         .config("spark.sql.shuffle.partitions", "1").config("spark.ui.enabled", "false")
         .getOrCreate())
    yield s
    s.stop()


APPFOLIO = pd.DataFrame({
    "manager": ["R"] * 6, "external_id": list("abcdef"), "scraped_on": ["2026-12-01"] * 6,
    "title": ["Nice 2BR", "Individual Leases in 4BR", "Big house", "Studio", None, "Odd"],
    "address": ["1 A St", "2 B St", "3 C St", "4 D St", "5 E St", None],
    "rent": [1401, 515, 450, 900, None, 1000], "beds": [2, 4, 4, 0, 3, None],
    "available_raw": ["Now"] * 6, "url": ["u"] * 6,
    "description": ["", "", "", "", "", "each tenant pays"],
})  # normal split (incl. a .5 to round), says per person, split too low, studio, no rent, no beds


def run_both(spark, raw: pd.DataFrame, prefix: str, tmp_path):
    path = tmp_path / f"{prefix}_2026-12-01.csv"
    raw.to_csv(path, index=False)
    bronze = {prefix: L.to_spark(spark, L.read_raw([str(path)]))}
    return L.silver(bronze), str(tmp_path)


def test_appfolio_port_matches_pandas(spark, tmp_path):
    silver, d = run_both(spark, APPFOLIO, "ramshaw-real-estate", tmp_path)
    assert L.check_parity(silver, d)["mismatched_records"] == 0
    got = {r.listing_id: (r.rent_per_bed_min, r.price_basis) for r in silver.collect()}
    assert got["a"] == (700.0, N.BASIS_SPLIT)          # 1401 / 2 = 700.5 -> 700 (half to even)
    assert got["b"] == (515.0, N.BASIS_PER_PERSON)
    assert got["c"] == (450.0, N.BASIS_ASSUMED)
    assert got["d"] == (900.0, N.BASIS_ONE_BED)
    assert got["e"] == (None, None)


def test_older_files_without_a_column(spark, tmp_path):
    silver, d = run_both(spark, APPFOLIO.drop(columns="description"), "weiner-companies", tmp_path)
    assert L.check_parity(silver, d)["mismatched_records"] == 0


def test_jsm_and_standard_match_pandas(spark, tmp_path):
    jsm = pd.DataFrame({"manager": ["JSM Living"] * 3, "external_id": ["x", "y", "z"],
                        "scraped_on": ["2026-12-01"] * 3, "name": ["A", "B", "C"],
                        "beds": [2, 1, 3], "baths": [1, 1, 2],
                        "rent_unit_min": [1800, 900, 2400], "rent_unit_max": [1900, 900, 2700],
                        "rent_person_min": [None, None, 805], "rent_person_max": [None, None, 985],
                        "terms": ["Fall"] * 3, "url": ["u"] * 3})
    silver, d = run_both(spark, jsm, "jsm-living", tmp_path)
    assert L.check_parity(silver, d)["mismatched_records"] == 0


def test_parity_check_catches_a_difference(spark, tmp_path):
    from pyspark.sql import functions as F
    silver, d = run_both(spark, APPFOLIO, "ramshaw-real-estate", tmp_path)
    broken = silver.withColumn("rent_per_bed_min",
                               F.when(F.col("listing_id") == "a", F.lit(1.0))
                                .otherwise(F.col("rent_per_bed_min")))
    assert L.check_parity(broken, d)["mismatched_records"] == 2  # one row on each side


def test_price_changes_and_latest(spark, tmp_path):
    for day, price in [("2026-12-01", 900), ("2026-12-02", 900), ("2026-12-03", 950)]:
        pd.DataFrame({"manager": ["Seven07"], "external_id": ["4BR"], "scraped_on": [day],
                      "name": ["707 S 4th St"], "beds": [4], "baths": [4],
                      "rent_per_bed_min": [price], "rent_per_bed_max": [price], "rent_unit": [None],
                      "status": ["Available"], "available": [None], "url": ["u"],
                      "price_basis": [N.BASIS_PER_PERSON], "fees_per_bed": [None],
                      "listed_price": [price]}).to_csv(tmp_path / f"seven07_{day}.csv", index=False)
    bronze = {"seven07": L.to_spark(spark, L.read_raw(L.files_for(str(tmp_path), "seven07")))}
    silver = L.silver(bronze)
    (change,) = L.gold_price_changes(silver).collect()
    assert (str(change.scraped_on), change.previous_price, change.change) == ("2026-12-03", 900, 50)
    assert [str(r.scraped_on) for r in L.gold_latest(silver).collect()] == ["2026-12-03"]
