"""Log rent-model experiments to MLflow (Databricks, or a local ./mlruns folder).

One parent run per evaluation, with a child run per model (baseline, ridge, gradient
boosting) holding its cross-validated MAE and R² (mean and min-max over repeats).
The gradient-boosting run also stores the model refit on all listings, so it can be
loaded later with mlflow.sklearn.load_model.

Local usage (after bash scripts/sync_data.sh):
    python -m src.tracking            # then: mlflow ui, and open http://127.0.0.1:5000
"""

from __future__ import annotations

import inspect
import tempfile
from pathlib import Path

import mlflow
import mlflow.sklearn
import pandas as pd

from src.model import CATEGORICAL, FOLDS, NUMERIC, REPEATS, _models, evaluate, write_report

BEST_MODEL = "Gradient boosting"


# Newer MLflow saves sklearn models with skops, which asks you to name the internal types
# you trust. This model is one we just trained ourselves, so its tree type is safe to allow.
TRUSTED_TYPES = ["sklearn.ensemble._hist_gradient_boosting.predictor.TreePredictor"]


def _log_sklearn_model(model, X: pd.DataFrame) -> None:
    """mlflow.sklearn.log_model across MLflow 2 (artifact_path=) and 3 (name=, skops)."""
    params = inspect.signature(mlflow.sklearn.log_model).parameters
    kwargs = {"name" if "name" in params else "artifact_path": "model", "input_example": X.head(5)}
    if "skops_trusted_types" in params:
        kwargs["skops_trusted_types"] = TRUSTED_TYPES
    mlflow.sklearn.log_model(model, **kwargs)


def log_rent_models(d: pd.DataFrame, experiment: str, repeats: int = REPEATS,
                    log_model: bool = True) -> tuple[str, pd.DataFrame]:
    """Evaluate the models on `d` (from src.model.model_table) and log everything.

    Returns (parent run id, results table)."""
    mlflow.set_experiment(experiment)
    data_date = str(d["scraped_on"].max())
    results = evaluate(d, repeats=repeats)
    with mlflow.start_run(run_name=f"rent-model {data_date}") as parent:
        mlflow.log_params({
            "data_date": data_date, "listings": len(d), "buildings": d["building"].nunique(),
            "managers": d["manager"].nunique(), "folds": FOLDS, "repeats": repeats,
            "cv": "grouped by building", "features": ",".join(NUMERIC + CATEGORICAL),
        })
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "model_results.md"
            write_report(results, d, report)
            mlflow.log_artifact(str(report))
        for r in results.itertuples():
            with mlflow.start_run(run_name=r.model, nested=True):
                mlflow.log_param("model", r.model)
                mlflow.log_metrics({"mae": r.mae, "mae_lo": r.mae_lo, "mae_hi": r.mae_hi,
                                    "r2": r.r2, "r2_lo": r.r2_lo, "r2_hi": r.r2_hi})
                if log_model and r.model == BEST_MODEL:
                    X = d[NUMERIC + CATEGORICAL]
                    final = _models()[BEST_MODEL]().fit(X, d["rent_per_bed_min"])
                    _log_sklearn_model(final, X)
        best = results.set_index("model").loc[BEST_MODEL]
        mlflow.log_metrics({"best_mae": best["mae"], "best_r2": best["r2"]})
    return parent.info.run_id, results


def main() -> None:
    from src.geo.geocode import attach_distance, load_cache
    from src.model import model_table
    from src.normalize import load_all

    d = model_table(attach_distance(load_all(), load_cache()))
    run_id, results = log_rent_models(d, "champaign-rent-model")
    print(results.to_string(index=False))
    print(f"\nLogged MLflow run {run_id}. View it with: mlflow ui")


if __name__ == "__main__":
    main()
