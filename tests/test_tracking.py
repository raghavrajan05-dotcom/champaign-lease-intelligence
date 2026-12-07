"""MLflow logging. Skipped unless mlflow is installed."""

import pytest

mlflow = pytest.importorskip("mlflow")

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from src.model import model_table  # noqa: E402
from src.tracking import log_rent_models  # noqa: E402


def fake_listings(n_buildings=40, units=4, seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for b in range(n_buildings):
        miles = rng.uniform(0.1, 3)
        for u in range(units):
            beds = int(rng.integers(1, 5))
            rows.append({"manager": f"M{b % 3}", "name": f"{100 + b} Main St - unit {u}",
                         "rent_per_bed_min": 1300 - 200 * miles - 60 * beds + rng.normal(0, 40),
                         "beds_min": beds, "lat": 40.1075 + miles / 69, "lon": -88.2272,
                         "miles_to_quad": miles, "price_basis": "Per person, as listed",
                         "scraped_on": "2026-12-03"})
    return pd.DataFrame(rows)


def test_runs_metrics_and_model_are_logged(tmp_path):
    mlflow.set_tracking_uri(f"sqlite:///{tmp_path}/mlflow.db")
    d = model_table(fake_listings())
    run_id, results = log_rent_models(d, "test-experiment", repeats=2)
    client = mlflow.tracking.MlflowClient()
    exp = client.get_experiment_by_name("test-experiment")
    runs = {r.info.run_name: r for r in client.search_runs(exp.experiment_id)}
    assert set(runs) >= {"Baseline (median rent)", "Ridge regression", "Gradient boosting"}
    assert runs["Gradient boosting"].data.metrics["mae"] < runs["Baseline (median rent)"].data.metrics["mae"]
    model = mlflow.sklearn.load_model(f"runs:/{runs['Gradient boosting'].info.run_id}/model")
    assert len(model.predict(d.head(3))) == 3
