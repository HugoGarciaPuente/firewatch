"""Score de los focos: el modelo empaquetado y su evaluación sin scikit-learn."""

import json
import math

import pytest

from firewatch.services.risk import (
    MODEL_PATH,
    DetectionFeatures,
    DetectionModel,
    assess,
    calculate_fuel_moisture,
    level_for,
    load_model,
    weather_factors,
)


@pytest.fixture(scope="module")
def model():
    return load_model()


def test_shipped_model_matches_the_features_the_processor_builds():
    """detection_model.json y DetectionFeatures.vector deben hablar de las mismas variables."""
    data = json.loads(MODEL_PATH.read_text(encoding="utf-8"))
    expected = set(DetectionFeatures().vector(data["impute"]))
    assert set(data["coefficients"]) == expected
    assert set(data["means"]) == expected
    assert set(data["scales"]) == expected


def test_a_model_for_other_features_is_rejected():
    data = json.loads(MODEL_PATH.read_text(encoding="utf-8"))
    data["coefficients"]["brightness"] = 1.0
    with pytest.raises(ValueError, match="features"):
        DetectionModel.from_dict(data)


def test_probability_is_the_standardised_logistic():
    model = DetectionModel(
        version="t",
        intercept=-1.0,
        coefficients={"log_frp": 2.0, "log_cluster": 0.0, "log_persistent": 0.0, "night": 0.0},
        means={"log_frp": 1.0, "log_cluster": 0.0, "log_persistent": 0.0, "night": 0.0},
        scales={"log_frp": 0.5, "log_cluster": 1.0, "log_persistent": 1.0, "night": 1.0},
        impute={"frp": 1.0, "cluster_size": 1.0, "persistent_days": 0.0, "night": 0.0},
    )
    frp = math.e**2 - 1  # log1p(frp) = 2
    z = -1.0 + 2.0 * (2.0 - 1.0) / 0.5
    expected = 1 / (1 + math.exp(-z))
    assert model.probability(DetectionFeatures(frp=frp, cluster_size=1)) == pytest.approx(expected)


def test_extreme_inputs_do_not_overflow(model):
    huge = DetectionFeatures(frp=1e12, cluster_size=10**9, persistent_days=0, night=True)
    tiny = DetectionFeatures(frp=0, cluster_size=1, persistent_days=10**6, night=False)
    assert 0.0 <= model.probability(tiny) < model.probability(huge) <= 1.0


def test_a_large_cluster_is_riskier_than_an_isolated_pixel(model):
    isolated = DetectionFeatures(frp=5, cluster_size=1, persistent_days=0, night=False)
    front = DetectionFeatures(frp=5, cluster_size=40, persistent_days=0, night=False)
    assert model.probability(front) > model.probability(isolated) + 0.2


def test_a_site_that_burns_every_week_is_flagged_as_persistent_not_as_fire(model):
    """Una industria o una antorcha dan focos casi a diario y nunca son incendio."""
    new_fire = DetectionFeatures(frp=10, cluster_size=3, persistent_days=0, night=False)
    chimney = DetectionFeatures(frp=10, cluster_size=3, persistent_days=40, night=False)
    assert model.probability(chimney) < 0.25 <= model.probability(new_fire)


def test_persistence_saturates_at_the_cap(model):
    a = DetectionFeatures(frp=10, cluster_size=3, persistent_days=20)
    b = DetectionFeatures(frp=10, cluster_size=3, persistent_days=59)
    assert model.probability(a) == model.probability(b)


def test_missing_values_use_the_training_imputation(model):
    explicit = DetectionFeatures(
        frp=model.impute["frp"],
        cluster_size=4,
        persistent_days=0,
        night=None,
    )
    assert model.probability(explicit) == model.probability(
        DetectionFeatures(frp=None, cluster_size=4, persistent_days=0, night=None)
    )
    # night=None no es "de día": usa la proporción nocturna del entrenamiento.
    day = model.probability(DetectionFeatures(frp=5, cluster_size=4, night=False))
    night = model.probability(DetectionFeatures(frp=5, cluster_size=4, night=True))
    unknown = model.probability(DetectionFeatures(frp=5, cluster_size=4, night=None))
    assert min(day, night) < unknown < max(day, night)


def test_assess_reports_level_score_and_model_version(model):
    result = assess(DetectionFeatures(frp=50, cluster_size=30, persistent_days=0), model)
    assert result["score_version"] == model.version
    assert result["risk_level"] == level_for(result["score"])
    assert result["score"] == round(result["score"], 4)


@pytest.mark.parametrize(
    ("probability", "level"),
    [(0.0, "low"), (0.2499, "low"), (0.25, "moderate"), (0.5, "high"), (0.75, "extreme"), (1.0, "extreme")],
)
def test_level_thresholds(probability, level):
    assert level_for(probability) == level


def test_fuel_moisture_is_lower_when_hot_and_dry():
    dry = calculate_fuel_moisture(temperature_c=38.0, relative_humidity=15.0)
    moist = calculate_fuel_moisture(temperature_c=18.0, relative_humidity=75.0)
    assert dry < 10.0 < 15.0 < moist


def test_weather_factors_are_context_and_tolerate_missing_weather():
    assert weather_factors(None) is None
    assert weather_factors({"temperature_c": 30.0}) is None
    factors = weather_factors(
        {"temperature_c": 35.0, "relative_humidity": 20.0, "wind_speed_kmh": 25.0}
    )
    assert factors["wind_speed_kmh"] == 25.0
    assert factors["fuel_moisture_pct"] == pytest.approx(calculate_fuel_moisture(35.0, 20.0))
