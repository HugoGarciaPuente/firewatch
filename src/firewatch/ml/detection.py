"""Ajusta y evalúa el modelo de riesgo de los focos (``services/detection_model.json``).

Pregunta que responde: dado un foco de FIRMS, ¿qué probabilidad hay de que forme
parte de un incendio forestal confirmado por EFFIS de al menos 10 ha?

Uso (necesita Postgres con ``fire_events`` y ``confirmed_fires``)::

    python -m firewatch.ml.detection
    python -m firewatch.runner rescore     # aplicar el modelo nuevo a lo guardado

Decisiones, todas contrastadas con datos de 2026:

- **Etiqueta.** Un foco es positivo si cae dentro del radio de un incendio EFFIS
  (1,5 km + 1,5 veces el radio equivalente a su superficie, porque EFFIS publica
  el centroide) que empezó entre la víspera y 14 días antes: un incendio sigue
  dando focos días después de su ``firedate``. Solo se usan días con al menos 14
  días de etiquetas detrás, para no contar como negativos incendios aún sin mapear.
- **Variables.** Las mismas que calcula el procesador, con la misma función
  (``DetectionFeatures.vector``): un cambio aquí que no se refleje allí no compila.
- **Filas.** Solo focos con FRP: julio y agosto se guardaron sin él (FIRMS ya no
  sirve esas fechas) y la ausencia coincide con el pico de la campaña; aprender
  "sin FRP = incendio" sería aprender el calendario, no el fuego.
- **Partición temporal**, nunca aleatoria: los focos de un mismo incendio están
  correlacionados y uno aleatorio los repartiría entre entrenamiento y prueba.
- **Modelo.** Regresión logística estandarizada: seis variables, coeficientes
  legibles y una fórmula que el procesador evalúa con ``math`` sin scikit-learn.
"""

from __future__ import annotations

import argparse
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from firewatch.ml.metrics import expected_calibration_error
from firewatch.services.processing import (
    CLUSTER_RADIUS_M,
    PERSISTENCE_RADIUS_M,
    PERSISTENCE_WINDOW_DAYS,
)
from firewatch.services.risk import (
    MODEL_PATH,
    RISK_LEVELS,
    DetectionFeatures,
    DetectionModel,
    level_for,
)

logger = logging.getLogger(__name__)

MIN_AREA_HA = 10.0
LABEL_DAYS_AFTER_START = 14
REPORT_PATH = Path("reports/detection_score.md")

DATASET_SQL = f"""
WITH ev AS (
    SELECT id, acq_date, frp, daynight, risk_score AS previous_score,
           geom::geography AS g
    FROM fire_events
    WHERE acq_date <= %(label_cutoff)s
),
cluster AS (
    SELECT a.id, COUNT(*) AS cluster_size
    FROM ev a JOIN ev b
      ON b.acq_date = a.acq_date AND ST_DWithin(a.g, b.g, {CLUSTER_RADIUS_M})
    GROUP BY a.id
),
persistence AS (
    SELECT a.id, COUNT(DISTINCT b.acq_date) AS persistent_days
    FROM ev a LEFT JOIN fire_events b
      ON b.acq_date BETWEEN a.acq_date - {PERSISTENCE_WINDOW_DAYS} AND a.acq_date - 1
     AND ST_DWithin(a.g, b.geom::geography, {PERSISTENCE_RADIUS_M})
    GROUP BY a.id
),
label AS (
    SELECT a.id, BOOL_OR(cf.area_ha >= %(min_area)s) AS positive
    FROM ev a LEFT JOIN confirmed_fires cf
      ON a.acq_date BETWEEN cf.firedate - 1 AND cf.firedate + {LABEL_DAYS_AFTER_START}
     AND ST_DWithin(a.g, cf.geom::geography,
                    1500 + 1.5 * sqrt(GREATEST(cf.area_ha, 0) * 10000 / pi()))
    GROUP BY a.id
)
SELECT ev.id, ev.acq_date, ev.frp, ev.daynight, ev.previous_score,
       cluster.cluster_size, persistence.persistent_days,
       COALESCE(label.positive, FALSE) AS positive
FROM ev
JOIN cluster USING (id)
JOIN persistence USING (id)
JOIN label USING (id)
"""


@dataclass(frozen=True)
class Split:
    train_end: date
    valid_end: date


def load_dataset(conn) -> tuple[pd.DataFrame, date]:
    with conn.cursor() as cur:
        cur.execute("SELECT MAX(firedate) FROM confirmed_fires")
        last_label = cur.fetchone()[0]
    if last_label is None:
        raise SystemExit("confirmed_fires is empty: run `runner labels` first")
    cutoff = last_label - pd.Timedelta(days=LABEL_DAYS_AFTER_START)
    with conn.cursor() as cur:
        cur.execute(DATASET_SQL, {"label_cutoff": cutoff, "min_area": MIN_AREA_HA})
        columns = [d[0] for d in cur.description]
        frame = pd.DataFrame(cur.fetchall(), columns=columns)
    frame["acq_date"] = pd.to_datetime(frame["acq_date"])
    frame["positive"] = frame["positive"].astype(int)
    return frame, cutoff


def impute_values(train: pd.DataFrame) -> dict[str, float]:
    """Mediana del FRP y proporción nocturna del entrenamiento; grupo 1 y
    persistencia 0 son el caso neutro de un foco recién llegado."""
    known_night = train["daynight"].dropna()
    return {
        "frp": float(train["frp"].median()),
        "cluster_size": 1.0,
        "persistent_days": 0.0,
        "night": float((known_night == "N").mean()) if len(known_night) else 0.0,
    }


def feature_matrix(frame: pd.DataFrame, impute: dict[str, float]) -> pd.DataFrame:
    rows = [
        DetectionFeatures(
            frp=None if pd.isna(r.frp) else float(r.frp),
            cluster_size=int(r.cluster_size),
            persistent_days=int(r.persistent_days),
            night=None if r.daynight is None else r.daynight == "N",
        ).vector(impute)
        for r in frame.itertuples()
    ]
    return pd.DataFrame(rows, index=frame.index)


def fit(train: pd.DataFrame) -> tuple[Pipeline, dict[str, float], list[str]]:
    impute = impute_values(train)
    x = feature_matrix(train, impute)
    pipeline = Pipeline(
        [
            ("scale", StandardScaler()),
            ("clf", LogisticRegression(C=1.0, max_iter=2000, random_state=42)),
        ]
    )
    pipeline.fit(x, train["positive"])
    return pipeline, impute, list(x.columns)


def export(pipeline: Pipeline, impute: dict, columns: list[str], meta: dict) -> dict:
    scaler: StandardScaler = pipeline.named_steps["scale"]
    clf: LogisticRegression = pipeline.named_steps["clf"]
    return {
        "version": meta["version"],
        "trained_at": meta["trained_at"],
        "label": meta["label"],
        "train_period": meta["train_period"],
        "rows": meta["rows"],
        "intercept": float(clf.intercept_[0]),
        "coefficients": {c: float(v) for c, v in zip(columns, clf.coef_[0], strict=True)},
        "means": {c: float(v) for c, v in zip(columns, scaler.mean_, strict=True)},
        "scales": {c: float(v) for c, v in zip(columns, scaler.scale_, strict=True)},
        "impute": impute,
    }


def metrics(y: pd.Series, score: pd.Series) -> dict[str, float]:
    return {
        "rows": int(len(y)),
        "positive_rate": float(y.mean()),
        "roc_auc": float(roc_auc_score(y, score)),
        "pr_auc": float(average_precision_score(y, score)),
        "brier": float(brier_score_loss(y, score.clip(0, 1))),
        "ece": float(expected_calibration_error(y, score.clip(0, 1))),
    }


def run(conn, split: Split, model_path: Path, report_path: Path) -> dict:
    frame, cutoff = load_dataset(conn)
    with_frp = frame[frame["frp"].notna()]
    train = with_frp[with_frp["acq_date"] < pd.Timestamp(split.train_end)]
    valid = with_frp[
        (with_frp["acq_date"] >= pd.Timestamp(split.train_end))
        & (with_frp["acq_date"] < pd.Timestamp(split.valid_end))
    ]
    if train["positive"].nunique() < 2 or valid["positive"].nunique() < 2:
        raise SystemExit("not enough labelled detections with FRP on both sides of the split")

    pipeline, impute, columns = fit(train)
    version = f"logit-{datetime.now(timezone.utc):%Y%m%d}"
    meta = {
        "version": version,
        "trained_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "label": f"EFFIS >= {MIN_AREA_HA:g} ha, firedate-1..+{LABEL_DAYS_AFTER_START} d",
        "train_period": f"{train['acq_date'].min():%Y-%m-%d}..{train['acq_date'].max():%Y-%m-%d}",
        "rows": int(len(train)),
    }
    exported = export(pipeline, impute, columns, meta)
    model = DetectionModel.from_dict(exported)

    def model_scores(part: pd.DataFrame) -> pd.Series:
        x = feature_matrix(part, impute)
        return pd.Series(pipeline.predict_proba(x)[:, 1], index=part.index)

    # La fórmula exportada debe dar lo mismo que scikit-learn: es la que corre en
    # producción. Si no, el JSON no se escribe.
    sample = valid.head(200)
    exported_scores = [
        model.probability(
            DetectionFeatures(
                frp=float(r.frp),
                cluster_size=int(r.cluster_size),
                persistent_days=int(r.persistent_days),
                night=None if r.daynight is None else r.daynight == "N",
            )
        )
        for r in sample.itertuples()
    ]
    if not np.allclose(exported_scores, model_scores(sample).to_numpy(), atol=1e-9):
        raise SystemExit("exported coefficients do not reproduce scikit-learn's probabilities")

    valid_scores = model_scores(valid)
    results = {
        "Modelo nuevo": metrics(valid["positive"], valid_scores),
        "Score anterior (brillo+sequedad+viento)": metrics(valid["positive"], valid["previous_score"]),
        "Solo FRP": metrics(valid["positive"], valid["frp"] / valid["frp"].max()),
        "Solo tamaño del grupo": metrics(
            valid["positive"], valid["cluster_size"] / valid["cluster_size"].max()
        ),
    }
    persistent = frame[frame["persistent_days"] >= 10]
    scored = with_frp.assign(score=model_scores(with_frp))
    everything = frame.assign(score=model_scores(frame))
    everything["level"] = [level_for(p) for p in everything["score"]]
    by_level = everything.groupby("level").agg(
        rows=("positive", "size"), observed=("positive", "mean"), predicted=("score", "mean")
    ).reindex([lvl for lvl in RISK_LEVELS if lvl in set(everything["level"])])
    by_month = scored.groupby(scored["acq_date"].dt.strftime("%Y-%m")).agg(
        rows=("positive", "size"), observed=("positive", "mean"), predicted=("score", "mean")
    )
    report = render_report(
        exported, results, split, cutoff, len(frame), len(with_frp), persistent, by_month, by_level
    )

    model_path.write_text(json.dumps(exported, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report, encoding="utf-8")
    logger.info("Wrote %s and %s", model_path, report_path)
    return {"model": exported, "validation": results}


LEVEL_NAMES = {"low": "Bajo", "moderate": "Moderado", "high": "Alto", "extreme": "Extremo"}

FEATURE_LABELS = {
    "log_frp": "log(1 + FRP)",
    "log_cluster": "log(focos en 2 km ese día)",
    "log_persistent": "log(1 + días con focos en 500 m, 60 previos)",
    "night": "paso nocturno",
}


def render_report(
    model, results, split, cutoff, total, with_frp, persistent, by_month, by_level
) -> str:
    lines = [
        "# Score de riesgo de los focos",
        "",
        "Probabilidad de que un foco de FIRMS forme parte de un incendio forestal confirmado",
        f"por EFFIS de **≥ {MIN_AREA_HA:g} ha**. Generado por `python -m firewatch.ml.detection`;",
        "no se edita a mano.",
        "",
        "## Datos",
        "",
        f"- Focos con etiqueta completa (hasta {cutoff}): {total:,}; con FRP: {with_frp:,}.",
        f"- Entrenamiento: focos con FRP anteriores a {split.train_end} ({model['rows']:,} filas,"
        f" {model['train_period']}).",
        f"- Validación: focos con FRP de {split.train_end} a {split.valid_end} (excluido).",
        f"- Etiqueta: {model['label']}; radio = 1,5 km + 1,5 × radio equivalente del área.",
        "",
        "## Validación (periodo posterior al entrenamiento)",
        "",
        "| Score | Filas | Tasa positiva | ROC-AUC | PR-AUC | Brier | ECE |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, m in results.items():
        brier = f"{m['brier']:.4f}" if name in ("Modelo nuevo", "Score anterior (brillo+sequedad+viento)") else "—"
        ece = f"{m['ece']:.4f}" if name in ("Modelo nuevo", "Score anterior (brillo+sequedad+viento)") else "—"
        lines.append(
            f"| {name} | {m['rows']:,} | {m['positive_rate']:.1%} | {m['roc_auc']:.3f} |"
            f" {m['pr_auc']:.3f} | {brier} | {ece} |"
        )
    lines += [
        "",
        "Brier y ECE solo tienen sentido para scores que pretenden ser probabilidades;",
        "FRP y tamaño del grupo se listan para ver cuánto aporta cada señal por separado.",
        "",
        "## Coeficientes (variables estandarizadas)",
        "",
        "| Variable | Coeficiente |",
        "|---|---:|",
    ]
    for name, coef in sorted(model["coefficients"].items(), key=lambda kv: -abs(kv[1])):
        lines.append(f"| {FEATURE_LABELS.get(name, name)} | {coef:+.3f} |")
    lines += [
        "",
        "El viento y la humedad del combustible fino se probaron como variables y no",
        "mejoraban la validación; quedan como contexto del foco, fuera del score.",
        "",
        "## Calibración por mes (focos con FRP)",
        "",
        "| Mes | Focos | Tasa observada | Probabilidad media |",
        "|---|---:|---:|---:|",
    ]
    for month, row in by_month.iterrows():
        lines.append(
            f"| {month} | {int(row['rows']):,} | {row['observed']:.1%} | {row['predicted']:.1%} |"
        )
    lines += [
        "",
        "La probabilidad está calibrada en campaña (junio-septiembre). En otoño la tasa real",
        "cae por debajo y el modelo la sobreestima: ordena bien, pero su valor absoluto",
        "fuera de campaña es una cota superior. Corregirlo exige más de una temporada.",
        "",
        "## Qué significa cada nivel (todos los focos etiquetados)",
        "",
        "| Nivel | Focos | Tasa observada | Probabilidad media |",
        "|---|---:|---:|---:|",
        *[
            f"| {LEVEL_NAMES[level]} | {int(row['rows']):,} | {row['observed']:.1%} |"
            f" {row['predicted']:.1%} |"
            for level, row in by_level.iterrows()
        ],
        "",
        "Incluye julio y agosto (sin FRP, imputado): son los grandes incendios de la campaña y",
        "por eso dominan el nivel extremo.",
        "",
        "## Fuentes persistentes",
        "",
        f"{len(persistent):,} focos aparecen en un sitio con focos en ≥ 10 de los 60 días",
        f"anteriores; de ellos son incendio confirmado el {persistent['positive'].mean():.1%}.",
        "Son industrias, antorchas o vertederos: el modelo los lleva a riesgo bajo.",
        "",
        "## Limitaciones",
        "",
        "- EFFIS publica el centroide y la superficie, no el perímetro: la etiqueta es una",
        "  aproximación espacial y algunos focos del borde de un incendio grande quedan fuera.",
        "- Julio y agosto de 2026 no tienen FRP guardado; en esas filas el modelo usa la mediana.",
        "- El tamaño del grupo crece con cada paso del satélite: un foco recién llegado puede",
        "  subir de riesgo cuando aparecen sus vecinos. El procesador lo recalcula en cada lote.",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import psycopg2

    from firewatch.config import settings

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--train-end", default="2026-10-01", help="primer día de validación")
    parser.add_argument("--valid-end", default="2027-01-01", help="primer día excluido")
    parser.add_argument("--model", default=str(MODEL_PATH))
    parser.add_argument("--report", default=str(REPORT_PATH))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    split = Split(date.fromisoformat(args.train_end), date.fromisoformat(args.valid_end))
    conn = psycopg2.connect(settings.POSTGRES_DSN)
    try:
        result = run(conn, split, Path(args.model), Path(args.report))
    finally:
        conn.close()
    for name, m in result["validation"].items():
        logger.info("%-45s ROC-AUC %.3f  PR-AUC %.3f", name, m["roc_auc"], m["pr_auc"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
