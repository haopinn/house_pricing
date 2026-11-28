# PyCaret regression baseline POC

**Date:** 2026-11-24
**Status:** Initial local experiment; not production or a reliable all-market valuation result.

## Result

Using the same six monthly holdouts and three-month availability-gap assumption, PyCaret's best point regressor reduced pooled MAE relative to the empirical comparable-sales property baseline:

| Method | Test rows | MAE (TWD/ping) | Median absolute error (TWD/ping) | Bias (TWD/ping) |
|---|---:|---:|---:|---:|
| Comparable-sales property median | 5,723 | 75,335 | 43,580 | -5,733 |
| PyCaret-selected Extra Trees | 5,723 | 59,831 | 34,971 | -2,002 |

The observed MAE is **20.6% lower** for PyCaret on this holdout. This is an encouraging result to investigate, not evidence of general superiority: it is one time window, with no hyperparameter tuning or external validation, and the most recent month is sparse.

| Test month | Rows | Selected estimator | CV MAE (TWD/ping) | Holdout MAE (TWD/ping) |
|---|---:|---|---:|---:|
| 2026-03 | 1,298 | Extra Trees | 62,271 | 64,364 |
| 2026-04 | 1,278 | Extra Trees | 63,456 | 61,568 |
| 2026-05 | 1,257 | Extra Trees | 63,364 | 57,322 |
| 2026-06 | 985 | Extra Trees | 63,452 | 61,810 |
| 2026-07 | 698 | Extra Trees | 63,486 | 52,762 |
| 2026-08 | 207 | Extra Trees | 63,650 | 50,330 |

2026-08 has only 207 cohort records; treat it as potentially incomplete and do not interpret its score as a stable full-month estimate.

## Data and evaluation design

- **Cohort:** 2023-01 through 2026-08; `交易標的=房地(土地+建物)`, `主要用途=住家用`, `建物型態=住宅大樓(11層含以上有電梯)`, positive `單價元平方公尺` and positive building-transfer area. The resulting cohort has 69,661 rows over 44 observed months.
- **Target:** source `單價元平方公尺`; metrics are reported in TWD/ping using 3.305785 sqm per ping. No outlier trimming was done.
- **Features:** county parsed from the source-area label, township, building area, derived building age plus an invalid/missing flag, bedroom count, month index and month-of-year. No address, parcel number, point/polygon, transaction ID, or target-derived feature is supplied to the model.
- **Outer test:** six chronological monthly holdouts, 2026-03 through 2026-08. For each test month, train only on transactions with `trade_date < test_month_start - 3 calendar months`.
- **Model selection:** for each outer month, PyCaret compares Ridge, Extra Trees and LightGBM. Internal CV uses the final six training months in three rolling two-month validation blocks; each fold's training rows end at least three calendar months before its validation block. The estimator is selected by CV MAE and evaluated on that outer month. Extra Trees was selected in all six folds.
- **Comparable baseline:** same month-specific availability cutoff; empirical P10/P50/P90 from comparable groups using geography, 20-sqm area bands, 10-year age bands and bedroom bands, with broader-area/history fallback and a 20-comparable minimum.
- **Availability caveat:** historical first-publication timestamps are unavailable. The three-month gap is an explicit approximation, not a replay of the exact information available to buyers at the time.
- **Snapshot caveat:** `編號` was not used as a cross-release key or used for deduplication. One identical non-ID row payload appeared in two training snapshots; it was retained because cross-release identity is not verified, and does not occur in the six test months. Small training-sample reweighting cannot be ruled out.
- **Intervals:** PyCaret's evaluated models produced point predictions only. Their results do not provide calibrated P10/P90 intervals; the comparable baseline's empirical quantiles are not calibrated guarantees either.

## Runtime and reproduction

- Python 3.11.18, PyCaret 3.3.2, Polars 2.1.0, pandas 2.1.4, scikit-learn 1.4.2, LightGBM 4.7.0; CPU, single process, no experiment logger.
- PyCaret 3.4.0 could not be installed because that release is not present on official PyPI. The user approved fallback to PyCaret 3.3.2. Its initial import also required explicitly adding `six` to the isolated environment.
- The PyCaret environment is isolated under `/tmp/house-pricing-pycaret-3.3.2`; project dependencies and `pyproject.toml` were not changed.
- Re-run from the repo root:

```bash
PYTHONPATH="$PWD" OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
  /tmp/house-pricing-pycaret-3.3.2/bin/python research/pycaret_ml_poc.py
```

- Scripts: `research/baseline_valuation_poc.py` (empirical baseline) and `research/pycaret_ml_poc.py` (PyCaret comparison). No row-level predictions or temporary model datasets are saved.

## Next validation

Before treating this as a model result, repeat on later complete releases, verify source-version/revision handling and transaction-level duplicates, and compare against additional time origins and market-density strata. If interval estimates are required, add explicit quantile models and evaluate their coverage separately.
