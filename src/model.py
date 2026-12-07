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
  building leak between train and test and the error looks much better than it is.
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
from sklearn.model_selection import GroupKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from src.geo.geocode import attach_distance, clean_address, load_cache
from src.normalize import load_all

NUMERIC = ["beds", "miles_to_quad", "lat", "lon"]
CATEGORICAL = ["manager", "price_basis"]
FOLDS = 5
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


def evaluate(d: pd.DataFrame, folds: int = FOLDS) -> pd.DataFrame:
    """Grouped cross-validation: mean and spread of MAE and R² across folds."""
    X, y, groups = d[NUMERIC + CATEGORICAL], d["rent_per_bed_min"].to_numpy(), d["building"]
    rows = []
    for name, make in _models().items():
        maes, r2s = [], []
        for train, test in GroupKFold(n_splits=folds).split(X, y, groups):
            if make is None:
                pred = np.full(len(test), np.median(y[train]))
            else:
                model = make().fit(X.iloc[train], y[train])
                pred = model.predict(X.iloc[test])
            maes.append(mean_absolute_error(y[test], pred))
            r2s.append(r2_score(y[test], pred))
        rows.append({"model": name, "mae": np.mean(maes), "mae_sd": np.std(maes),
                     "r2": np.mean(r2s), "r2_sd": np.std(r2s)})
    return pd.DataFrame(rows)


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
        f"- Evaluation: {FOLDS}-fold cross-validation grouped by building "
        "(no building in both train and test)",
        "",
        "| Model | MAE ($/bed/month) | R² |",
        "|---|---|---|",
    ]
    for r in results.itertuples():
        lines.append(f"| {r.model} | ${r.mae:,.0f} ± {r.mae_sd:,.0f} | {r.r2:.2f} ± {r.r2_sd:.2f} |")
    lines += ["", "± is the standard deviation across folds. Features: bedrooms, distance to "
              "the Main Quad, latitude/longitude, manager, and how the price was listed.", ""]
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
        print(f"{r.model:26s} MAE ${r.mae:5.0f} ± {r.mae_sd:3.0f}   R² {r.r2:5.2f} ± {r.r2_sd:4.2f}")
    write_report(results, d)
    print(f"\nWrote {REPORT}")


if __name__ == "__main__":
    main()
