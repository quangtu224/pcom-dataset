#!/usr/bin/env python3
"""PCOM prediction function.

Usage:  python predict.py input.csv output.csv

input.csv  : records in the course record schema (header row required), usually several
             versions of one package
output.csv : exactly one row with the five target_ghsa_*_count_90d columns, holding for each
             severity the PROBABILITY THAT NO advisory is published in the 90 days, for the
             highest semantic version in the input (taken from purl; by publication date if no
             purl has a parsable version)

Each model predicts the expected count lambda; with a Poisson model P(no advisory) = exp(-lambda).
Model per severity: the LightGBM Poisson model in models/<severity>.json if train.py saved one
(evaluated here in plain Python, no LightGBM import needed),
otherwise the historical-rate baseline = advisories in the last 12 months (ghsa_<sev>_count_M0..M11)
scaled to 90 days, falling back to the lifetime rate when that is zero. If a model file is unreadable or a row
cannot be processed, the baseline (or 0) is used, so a prediction is always produced.
"""
import csv, json, math, os, re, sys
from urllib.parse import unquote
from datetime import datetime
from course_schema import MONTHS, SEVERITIES, TARGET_COLUMNS

MODELS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models")

WINDOW_DAYS = 90


def num(row, col):
    """Float value of a cell, or None for missing / empty / non-numeric."""
    v = (row.get(col) or "").strip()
    try:
        return float(v)
    except ValueError:
        return None


def days_between(row, start_col, end_col):
    try:
        a = datetime.fromisoformat(row[start_col].strip().replace("Z", "+00:00"))
        b = datetime.fromisoformat(row[end_col].strip().replace("Z", "+00:00"))
        return (b - a).total_seconds() / 86400
    except (KeyError, ValueError, AttributeError):
        return None


def baseline(row, sev):
    monthly = [num(row, f"ghsa_{sev}_count_M{m}") for m in MONTHS]
    seen = [x for x in monthly if x is not None]
    if seen and sum(seen) > 0:
        return sum(seen) * WINDOW_DAYS / (30.4375 * len(seen))  # rate over the observed months
    # none in the last 12 months (or no monthly data): use the lifetime rate instead of predicting exactly 0
    total, age = num(row, f"ghsa_{sev}_count"), days_between(row, "package_created_at", "published_at")
    if total is not None and age and age > 0:
        return total * WINDOW_DAYS / max(age, 365)  # shortcut: young packages treated as 1 year old to avoid huge rates
    return 0.0


def load_models():
    models = {}
    for s in SEVERITIES:
        path = os.path.join(MODELS, f"{s}.json")
        if os.path.exists(path):
            try:
                with open(path) as f:
                    models[s] = [t["tree_structure"] for t in json.load(f)["tree_info"]]
            except Exception as e:
                print(f"model {path} unreadable ({e}), using the baseline for {s}")
    return models


def tree_value(node, x):
    """Walk one LightGBM tree (JSON dump) with LightGBM's missing-value rules."""
    while "leaf_value" not in node:
        v = x[node["split_feature"]]
        missing = node["missing_type"]
        if (missing == "NaN" and math.isnan(v)) or (missing == "Zero" and (math.isnan(v) or abs(v) <= 1e-35)):
            left = node["default_left"]
        else:
            left = (0.0 if math.isnan(v) else v) <= node["threshold"]  # missing_type None: NaN counts as 0
        node = node["left_child"] if left else node["right_child"]
    return node["leaf_value"]


def model_predict(trees, x):
    """Poisson objective: the trees sum to log(expected count)."""
    return math.exp(sum(tree_value(t, x) for t in trees))


def predict_row(row, models):
    out = {}
    for sev, col in zip(SEVERITIES, TARGET_COLUMNS):
        try:
            if sev in models:
                from features import vector
                out[col] = model_predict(models[sev], vector(row))
            else:
                out[col] = baseline(row, sev)
        except Exception:
            try:
                out[col] = baseline(row, sev)
            except Exception:
                out[col] = 0.0  # never fail the whole prediction because of one bad cell
        out[col] = max(out[col], 0.0)
    return out


SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+.*)?$")


def purl_version(row):
    """Sortable semver tuple from the purl (pkg:npm/name@1.2.3), or None. A release sorts above its prereleases."""
    v = unquote((row.get("purl") or "").rsplit("@", 1)[-1].split("?")[0].split("#")[0]).strip()
    m = SEMVER.match(v)
    if not m:
        return None
    pre = m.group(4)
    # shortcut: prerelease ids compared as plain strings, fine for choosing the highest version
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 1 if pre is None else 0, pre or "")


def select_version(rows):
    """The row of the highest semantic version; by publication date when no purl has a version. None if empty."""
    if not rows:
        return None
    indexed = list(enumerate(rows))
    versioned = [(purl_version(r), i, r) for i, r in indexed if purl_version(r)]
    if versioned:
        return max(versioned, key=lambda t: (t[0], (t[2].get("published_at") or "").strip(), t[1]))[2]
    return max(indexed, key=lambda t: ((t[1].get("published_at") or "").strip(), t[0]))[1]


def prob_none(pred):
    """Expected counts -> probability of no advisory per column: Poisson P(0) = exp(-lambda)."""
    return {c: round(math.exp(-v), 4) for c, v in pred.items()}


def predict_csv_rows(rows, models):
    """Input records -> the one output row (probabilities of no advisory)."""
    return prob_none(predict_row(select_version(rows) or {}, models))  # empty input: model prior


def main(argv):
    if len(argv) != 2:
        sys.exit(__doc__)
    with open(argv[0], newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    with open(argv[1], "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=TARGET_COLUMNS)
        w.writeheader()
        w.writerow(predict_csv_rows(rows, load_models()))
    print(f"wrote the prediction for {len(rows)} input row(s) to {argv[1]}")


if __name__ == "__main__":
    main(sys.argv[1:])
