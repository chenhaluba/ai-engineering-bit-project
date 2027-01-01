"""Train, choose, freeze and evaluate the fraud model. TEST is read once, after every choice was made on TRAIN and VALIDATION."""
from __future__ import annotations

import hashlib
import json

import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, precision_recall_curve
from sklearn.pipeline import Pipeline, make_pipeline
from sklearn.preprocessing import FunctionTransformer, StandardScaler

from .config import DATA_DIR
from .fraud import BASE_FEATURES, CARD_FILE, CONTACTS, FEATURE_SCHEMA, FEATURES, MODEL_FILE, TARGET, derive

SEED = 20261226
MISSED_FRAUD_COST, REVIEW_COST = 10, 1  # a missed fraud is taken to cost ten manual reviews
BLOCK_PRECISION, BLOCK_MINIMUM_CASES = 0.8, 5
NEVER = 1.01  # above any score: no automatic block
BOOTSTRAP_ROUNDS = 1000
VARIANTS = {"without_contacts": BASE_FEATURES, "with_contacts": FEATURES}
CONTACT_GROUPS = {"missing": lambda count: count.isna(), "zero": lambda count: count == 0, "1-10": lambda count: count.between(1, 10),
                  "11-100": lambda count: count.between(11, 100), "over 100": lambda count: count > 100}


def load_splits() -> dict[str, pd.DataFrame]:
    frame = pd.read_csv(DATA_DIR / "fraud_data" / "fraud_training.csv", encoding="utf-8-sig")

    return {name: part.reset_index(drop=True) for name, part in frame.groupby("split")}


def candidates() -> dict[str, Pipeline]:
    """Every step that learns (imputation, scaling, the model) is fitted on TRAIN only, inside the pipeline."""
    prepare = lambda: FunctionTransformer(derive)  # noqa: E731
    impute = lambda: SimpleImputer(strategy="median", add_indicator=True)  # noqa: E731

    return {
        **{f"logistic_alpha{alpha}": make_pipeline(prepare(), impute(), StandardScaler(), LogisticRegression(alpha=alpha, max_iter=2000)) for alpha in (30, 3, 0.3)},
        **{f"boosting_leaf{leaf}": make_pipeline(prepare(), HistGradientBoostingClassifier(max_iter=150, learning_rate=0.05, min_samples_leaf=leaf, max_depth=4, l2_regularization=1.0,
                                                                                         random_state=SEED)) for leaf in (20, 60)},
        "forest": make_pipeline(prepare(), impute(), RandomForestClassifier(n_estimators=400, min_samples_leaf=8, random_state=SEED, n_jobs=4)),
    }


def choose_thresholds(truth: np.ndarray, score: np.ndarray) -> dict[str, float]:
    """One rule for both variants, applied to VALIDATION: least expected cost for review, then a precise zone for blocking."""
    levels = np.unique(score)
    costs = [MISSED_FRAUD_COST * np.sum((score < level) & (truth == 1)) + REVIEW_COST * np.sum(score >= level) for level in levels]
    review = float(levels[int(np.argmin(costs))])
    precise = [float(level) for level in levels if level > review and np.sum(score >= level) >= BLOCK_MINIMUM_CASES and truth[score >= level].mean() >= BLOCK_PRECISION]

    return {"review": review, "block": min(precise, default=NEVER)}


def measure(truth: np.ndarray, score: np.ndarray, thresholds: dict[str, float]) -> dict:
    """An alert is REVIEW or BLOCK. PR-AUC is average precision: the sum of precision times each step in recall."""
    alert, block = score >= thresholds["review"], score >= thresholds["block"]
    hits, false_alerts = int(np.sum(alert & (truth == 1))), int(np.sum(alert & (truth == 0)))
    missed, clean = int(np.sum(~alert & (truth == 1))), int(np.sum(~alert & (truth == 0)))

    return {"rows": len(truth), "prevalence": float(truth.mean()), "pr_auc": float(average_precision_score(truth, score)), "brier": float(brier_score_loss(truth, score)),
            "confusion": {"true_alert": hits, "false_alert": false_alerts, "missed_fraud": missed, "correct_allow": clean}, "precision": hits / max(1, hits + false_alerts),
            "recall": hits / max(1, hits + missed), "false_positive_rate": false_alerts / max(1, false_alerts + clean), "alert_rate": float(alert.mean()),
            "sent_to_review": int(np.sum(alert & ~block)), "blocked": int(block.sum()), "false_blocks": int(np.sum(block & (truth == 0)))}


def contact_groups(part: pd.DataFrame, scores: dict[str, np.ndarray], thresholds: dict[str, dict]) -> list[dict]:
    """How each variant treats HONEST customers, by what is known about their contacts."""
    honest, groups = part[TARGET] == 0, []

    for name, belongs in CONTACT_GROUPS.items():
        members = (belongs(part[CONTACTS]) & honest).to_numpy()
        groups.append({"contacts": name, "honest_customers": int(members.sum()), "fraud_cases": int((belongs(part[CONTACTS]) & ~honest).sum()),
                       **{f"false_alert_rate_{variant}": float(np.mean(score[members] >= thresholds[variant]["review"])) for variant, score in scores.items()}})

    return groups


def compare(truth: np.ndarray, scores: dict[str, np.ndarray]) -> dict:
    """The PR-AUC difference on the same rows, with a bootstrap interval that shows how uncertain it is."""
    generator, differences = np.random.default_rng(SEED), []

    for _ in range(BOOTSTRAP_ROUNDS):
        rows = generator.integers(0, len(truth), len(truth))
        differences.append(average_precision_score(truth[rows], scores["with_contacts"][rows]) - average_precision_score(truth[rows], scores["without_contacts"][rows]))

    low, high = np.percentile(differences, [2.5, 97.5])
    difference = average_precision_score(truth, scores["with_contacts"]) - average_precision_score(truth, scores["without_contacts"])

    return {"pr_auc_difference": float(difference), "interval_95": [float(low), float(high)], "conclusion": "HELPED" if low > 0 else "HURT" if high < 0 else "NO_CLEAR_EFFECT"}


def example_errors(part: pd.DataFrame, score: np.ndarray, thresholds: dict[str, float]) -> list[dict]:
    """The most confident mistake of each kind."""
    truth = part[TARGET].to_numpy()
    missed = np.where((truth == 1) & (score < thresholds["review"]), score, np.inf)
    false_alert = np.where((truth == 0) & (score >= thresholds["review"]), score, -np.inf)
    worst = {"MISSED_FRAUD": int(np.argmin(missed)), "FALSE_ALERT": int(np.argmax(false_alert))}

    return [{"kind": kind, "attempt_id": part.loc[row, "attempt_id"], "score": float(score[row]),
             **{name: None if pd.isna(part.loc[row, name]) else int(part.loc[row, name]) for name in FEATURES}} for kind, row in worst.items()]


def reliability(truth: np.ndarray, score: np.ndarray) -> list[dict]:
    bands = pd.cut(score, [0, 0.05, 0.1, 0.2, 0.4, 1], include_lowest=True)
    table = pd.DataFrame({"band": bands.astype(str), "score": score, "truth": truth}).groupby("band").agg(rows=("truth", "size"), mean_score=("score", "mean"), fraud_rate=("truth", "mean"))

    return table.reset_index().to_dict("records")


def _curve(truth: np.ndarray, score: np.ndarray) -> dict[str, list[float]]:
    precision, recall, _ = precision_recall_curve(truth, score)

    return {"precision": [round(float(point), 4) for point in precision], "recall": [round(float(point), 4) for point in recall]}


def train() -> dict:
    splits = load_splits()
    truth = {name: part[TARGET].to_numpy() for name, part in splits.items()}
    selection = {name: float(average_precision_score(truth["VALIDATION"], model.fit(splits["TRAIN"][list(FEATURES)], truth["TRAIN"]).predict_proba(splits["VALIDATION"][list(FEATURES)])[:, 1]))
                 for name, model in candidates().items()}
    chosen = max(selection, key=selection.get)
    pipelines, variants, scores = {}, {}, {}

    for variant, names in VARIANTS.items():
        pipelines[variant] = candidates()[chosen].fit(splits["TRAIN"][list(names)], truth["TRAIN"])
        part_scores = {name: pipelines[variant].predict_proba(part[list(names)])[:, 1] for name, part in splits.items()}
        thresholds = choose_thresholds(truth["VALIDATION"], part_scores["VALIDATION"])
        scores[variant] = part_scores["TEST"]
        variants[variant] = {"features": list(names), "thresholds": thresholds, "validation": measure(truth["VALIDATION"], part_scores["VALIDATION"], thresholds),
                             "test": measure(truth["TEST"], part_scores["TEST"], thresholds), "test_curve": _curve(truth["TEST"], part_scores["TEST"])}

    return _save(pipelines, {
        "origin": "Trained from scratch in this project on data/fraud_data/fraud_training.csv. No external model.", "algorithm": chosen, "selection_validation_pr_auc": selection,
        "feature_schema_version": FEATURE_SCHEMA, "feature_order": list(FEATURES), "target": TARGET, "seed": SEED, "scikit_learn": sklearn.__version__,
        "missing_contact_count": "stays missing; see derive() and the pipeline", "threshold_rule": {
            "chosen_on": "VALIDATION", "missed_fraud_cost": MISSED_FRAUD_COST, "review_cost": REVIEW_COST, "block_precision": BLOCK_PRECISION, "block_minimum_cases": BLOCK_MINIMUM_CASES},
        "variants": variants, "comparison_on_test": compare(truth["TEST"], scores),
        "honest_customers_by_contacts": contact_groups(splits["TEST"], scores, {variant: content["thresholds"] for variant, content in variants.items()}),
        "example_errors": example_errors(splits["TEST"], scores["with_contacts"], variants["with_contacts"]["thresholds"]),
        "reliability": reliability(truth["TEST"], scores["with_contacts"])})


def _save(pipelines: dict[str, Pipeline], card: dict) -> dict:
    MODEL_FILE.parent.mkdir(exist_ok=True)
    joblib.dump(pipelines, MODEL_FILE, compress=3)
    digest = hashlib.sha256(MODEL_FILE.read_bytes()).hexdigest()
    card = {"model_version": f"fraud-{card['algorithm']}-{digest[:8]}", "model_sha256": digest, **card}
    CARD_FILE.write_text(json.dumps(card, ensure_ascii=False, indent=1), encoding="utf-8")

    return card
