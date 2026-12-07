import numpy as np
import pandas as pd

from src.model import evaluate, model_table


def fake_listings(n_buildings=60, units=4, seed=0):
    """Rent rises with closeness to campus and falls with bedrooms, plus noise."""
    rng = np.random.default_rng(seed)
    rows = []
    for b in range(n_buildings):
        miles = rng.uniform(0.1, 3)
        lat, lon = 40.1075 + miles / 69, -88.2272
        for u in range(units):
            beds = int(rng.integers(1, 5))
            rent = 1300 - 200 * miles - 60 * beds + rng.normal(0, 40)
            rows.append({"manager": f"M{b % 3}", "name": f"{100 + b} Main St - unit {u}",
                         "rent_per_bed_min": rent, "beds_min": beds, "lat": lat, "lon": lon,
                         "miles_to_quad": miles, "price_basis": "Per person, as listed",
                         "scraped_on": "2026-12-03"})
    return pd.DataFrame(rows)


def test_units_of_a_building_share_a_group():
    d = model_table(fake_listings(n_buildings=3, units=2))
    assert d["building"].nunique() == 3  # "100 Main St - unit 0" and "- unit 1" -> one building


def test_models_beat_the_baseline_on_learnable_data():
    res = evaluate(model_table(fake_listings()), repeats=3).set_index("model")
    base = res.loc["Baseline (median rent)", "mae"]
    assert res.loc["Ridge regression", "mae"] < base / 2
    assert res.loc["Gradient boosting", "mae"] < base
    assert abs(res.loc["Baseline (median rent)", "r2"]) < 0.2
