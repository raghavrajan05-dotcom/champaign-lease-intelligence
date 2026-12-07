"""Rent-per-bed model: how well can beds, location and manager predict a listing's price?

Usage (after bash scripts/sync_data.sh, or with data/ from the daily job):
    python -m src.model

Prints cross-validated error for three models and writes docs/model_results.md.

How it's evaluated
- Target: rent per bed per month (lowest listed price for that listing).
- Rows: listings with a per-bed price, a location and a bedroom count, from the
  newest scrape of each source (one snapshot, not a time series).
- 5-fold cross-validation grouped by building: every unit of a building is either
  all in training or all in testing. Without this, near-identical units of the same
  building leak between train and test and the error looks much better than it is
  (on the Dec 3, 2026 data: MAE $83 / R² 0.76 leaky vs $145 / 0.50 grouped).
- Repeated 20 times with a different random assignment of buildings to folds; the
  report gives the average and the range, so one lucky split can't set the number.
- Baseline: predict the median rent of the training listings. A model is only
  useful if it beats this.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import RidgeCV
from sklearn.metrics import mean_absolute_error, r2_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from src.geo.geocode import attach_distance, clean_address, load_cache
from src.normalize import load_all

NUMERIC = ["beds", "miles_to_quad", "lat", "lon"]
CATEGORICAL = ["manager", "price_basis"]
FOLDS = 5
REPEATS = 20
REPORT = Path("docs/model_results.md")


def model_table(df: pd.DataFrame) -> pd.DataFrame:
    """Rows usable for modelling, with the features and a building id for grouping."""
    d = df[df["rent_per_bed_min"].notna() & df["lat"].notna() & df["beds_min"].notna()].copy()
    d["beds"] = d["beds_min"].clip(upper=6)
    d["price_basis"] = d["price_basis"].fillna("unknown")
    d["building"] = [clean_address(str(n)).lower() for n in d["name"]]
    return d.reset_index(drop=True)


def _models() -> dict:
    def ridge():
        pre = ColumnTransformer([("num", StandardScaler(), NUMERIC),
                                 ("cat", OneHotEncoder(handle_unknown="ignore"), CATEGORICAL)])
        return make_pipeline(pre, RidgeCV(alphas=np.logspace(-2, 3, 20)))

    def boosting():
        pre = ColumnTransformer([("num", "passthrough", NUMERIC),
                                 ("cat", OneHotEncoder(handle_unknown="ignore", sparse_output=False),
                                  CATEGORICAL)])
        return make_pipeline(pre, HistGradientBoostingRegressor(
            max_iter=300, learning_rate=0.05, min_samples_leaf=15, random_state=0))

    return {"Baseline (median rent)": None, "Ridge regression": ridge,
            "Gradient boosting": boosting}


def evaluate(d: pd.DataFrame, folds: int = FOLDS, repeats: int = REPEATS,
             seed: int = 0) -> pd.DataFrame:
    """Repeated grouped cross-validation. Each repeat assigns buildings to folds at random,
    predicts every listing once from a model that never saw its building, and scores those
    predictions. Returns the mean and the min-max range of MAE and R² across repeats."""
    X, y = d[NUMERIC + CATEGORICAL], d["rent_per_bed_min"].to_numpy()
    buildings = d["building"].unique()
    rng = np.random.default_rng(seed)
    scores = {name: {"mae": [], "r2": []} for name in _models()}
    for _ in range(repeats):
        fold_of = dict(zip(buildings, rng.permutation(len(buildings)) % folds))
        fold = d["building"].map(fold_of).to_numpy()
        preds = {name: np.empty(len(y)) for name in scores}
        for f in range(folds):
            train, test = np.where(fold != f)[0], np.where(fold == f)[0]
            for name, make in _models().items():
                if make is None:
                    preds[name][test] = np.median(y[train])
                else:
                    preds[name][test] = make().fit(X.iloc[train], y[train]).predict(X.iloc[test])
        for name, p in preds.items():
            scores[name]["mae"].append(mean_absolute_error(y, p))
            scores[name]["r2"].append(r2_score(y, p))
    return pd.DataFrame([
        {"model": name, "mae": np.mean(v["mae"]), "mae_lo": np.min(v["mae"]),
         "mae_hi": np.max(v["mae"]), "r2": np.mean(v["r2"]), "r2_lo": np.min(v["r2"]),
         "r2_hi": np.max(v["r2"])}
        for name, v in scores.items()])


def write_report(results: pd.DataFrame, d: pd.DataFrame, path: Path = REPORT) -> None:
    lines = [
        "# Rent-per-bed model results",
        "",
        f"Generated {date.today()} by `python -m src.model` from the scrape of "
        f"{d['scraped_on'].max()}.",
        "",
        f"- Listings: {len(d):,} from {d['building'].nunique():,} buildings and "
        f"{d['manager'].nunique()} managers",
        f"- Median rent per bed: ${d['rent_per_bed_min'].median():,.0f}",
        f"- Evaluation: {FOLDS}-fold cross-validation grouped by building (no building in "
        f"both train and test), repeated {REPEATS} times with different splits",
        "",
        "| Model | MAE ($/bed/month) | R² |",
        "|---|---|---|",
    ]
    for r in results.itertuples():
        lines.append(f"| {r.model} | ${r.mae:,.0f} (range ${r.mae_lo:,.0f}–{r.mae_hi:,.0f}) "
                     f"| {r.r2:.2f} (range {r.r2_lo:.2f}–{r.r2_hi:.2f}) |")
    lines += ["", f"Average over {REPEATS} repeats; the range is the lowest and highest repeat. "
              "Features: bedrooms, distance to the Main Quad, latitude/longitude, manager, and "
              "how the price was listed. One day's listings, so this measures how well the "
              "model prices a building it hasn't seen, not how well it forecasts future rents.", ""]
    path.parent.mkdir(exist_ok=True)
    path.write_text("\n".join(lines))


def main() -> None:
    df = load_all()
    if df.empty:
        raise SystemExit("No data in data/. Run: bash scripts/sync_data.sh")
    d = model_table(attach_distance(df, load_cache()))
    results = evaluate(d)
    print(f"{len(d):,} listings, {d['building'].nunique():,} buildings\n")
    for r in results.itertuples():
        print(f"{r.model:24s} MAE ${r.mae:4.0f} (${r.mae_lo:.0f}-{r.mae_hi:.0f})   "
              f"R² {r.r2:5.2f} ({r.r2_lo:.2f} to {r.r2_hi:.2f})")
    write_report(results, d)
    print(f"\nWrote {REPORT}")


if __name__ == "__main__":
    main()
