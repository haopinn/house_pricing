"""Model primitives for the frozen national resale protocol."""
import math

import numpy as np

RADIUS_M = 1000.0
MIN_VARIOGRAM_SITES = 20
RIDGE_ALPHA = 10.0
FEATURES = ("log_area", "rooms", "month_index", "midrise", "age_years")
RANGE_GRID = tuple(float(v) for v in np.geomspace(100.0, 3000.0, 30))
BIN_EDGES = np.linspace(0.0, RADIUS_M, 11)
BLOCK_M = 2000.0
HOLDOUT_MOD = 5  # about 20% of 2 km blocks are held out for spatial and joined holdouts


def krige(xy, residual, target, range_m, partial_sill, nugget) -> float:
    """Ordinary kriging with exponential covariance; nugget only on the diagonal. Raises ValueError to abstain."""
    points = np.asarray(xy, dtype=float).reshape(-1, 2)
    values = np.asarray(residual, dtype=float).reshape(-1)
    point = np.asarray(target, dtype=float).reshape(2)
    params = (range_m, partial_sill, nugget)
    if (len(points) < 2 or len(values) != len(points) or not np.isfinite(points).all()
            or not np.isfinite(values).all() or not np.isfinite(point).all()
            or not all(math.isfinite(p) for p in params) or range_m <= 0 or partial_sill <= 0 or nugget < 0):
        raise ValueError("invalid kriging input")
    n = len(points)
    distance = np.hypot(points[:, None, 0] - points[None, :, 0], points[:, None, 1] - points[None, :, 1])
    system = np.ones((n + 1, n + 1))
    system[:n, :n] = partial_sill * np.exp(-3.0 * distance / range_m)
    system[np.diag_indices(n)] = partial_sill + nugget
    system[n, n] = 0.0
    to_target = np.hypot(points[:, 0] - point[0], points[:, 1] - point[1])
    rhs = np.append(partial_sill * np.exp(-3.0 * to_target / range_m), 1.0)
    try:
        solution = np.linalg.solve(system, rhs)
    except np.linalg.LinAlgError:
        raise ValueError("singular kriging system") from None
    if not np.isfinite(solution).all():
        raise ValueError("non-finite kriging weights")
    return float(solution[:n] @ values)


def features(row: dict) -> np.ndarray | None:
    """Model inputs in FEATURES order; None when any input is missing or the area is not positive."""
    area, rooms, trade, age = row.get("area_ping"), row.get("rooms"), row.get("trade_date"), row.get("age_years")
    if row.get("market") == "presale":
        age = 0.0
    if None in (area, rooms, trade, age) or area <= 0:
        return None
    return np.array([math.log(area), float(rooms), float(trade.year * 12 + trade.month),
                     1.0 if row.get("building_type") == "midrise" else 0.0, float(age)])


def _ridge_fit(X: np.ndarray, y: np.ndarray) -> dict:
    mean, scale = X.mean(axis=0), X.std(axis=0)
    if not np.isfinite(scale).all():
        raise ValueError("invalid feature scale")
    scale[scale < 1e-9] = 1.0
    Z = (X - mean) / scale
    intercept = float(y.mean())
    coef = np.linalg.solve(Z.T @ Z + RIDGE_ALPHA * np.eye(Z.shape[1]), Z.T @ (y - intercept))
    return {"mean": mean.tolist(), "scale": scale.tolist(), "coef": coef.tolist(), "intercept": intercept}


def _ridge_log(ridge: dict, x: np.ndarray) -> float:
    z = (np.asarray(x, dtype=float) - np.asarray(ridge["mean"])) / np.asarray(ridge["scale"])
    return float(ridge["intercept"] + z @ np.asarray(ridge["coef"]))


def fit_variogram(xy, residual) -> tuple[dict | None, str | None]:
    """Exponential variogram gamma(h) = nugget + sill*(1 - exp(-3h/range)) by weighted LS over a fixed range grid."""
    points = np.asarray(xy, dtype=float).reshape(-1, 2)
    values = np.asarray(residual, dtype=float)
    if len(values) < MIN_VARIOGRAM_SITES:
        return None, "insufficient_sites"
    # shortcut: sample up to 2,000 sites for variogram pairs, revisit if regional fits lose coverage.
    if len(values) > 2000:
        keep = np.random.default_rng(0).choice(len(values), 2000, replace=False)
        points, values = points[keep], values[keep]
    i, j = np.triu_indices(len(values), k=1)
    distance = np.hypot(points[i, 0] - points[j, 0], points[i, 1] - points[j, 1])
    keep = distance <= RADIUS_M
    i, j, distance = i[keep], j[keep], distance[keep]
    gamma = 0.5 * (values[i] - values[j]) ** 2
    bins_n = len(BIN_EDGES) - 1
    bins = np.clip(np.searchsorted(BIN_EDGES, distance, side="right") - 1, 0, bins_n - 1)
    counts = np.bincount(bins, minlength=bins_n).astype(float)
    sums = np.bincount(bins, weights=gamma, minlength=bins_n)
    used = counts > 0
    if used.sum() < 3 or counts.sum() < 30:
        return None, "insufficient_pairs"
    centers = ((BIN_EDGES[:-1] + BIN_EDGES[1:]) / 2)[used]
    empirical, weight = sums[used] / counts[used], counts[used]
    root = np.sqrt(weight)
    best = None
    for r in RANGE_GRID:
        basis = 1.0 - np.exp(-3.0 * centers / r)
        design = np.column_stack([np.ones_like(basis), basis])
        solution = np.linalg.lstsq(design * root[:, None], empirical * root, rcond=None)[0]
        denominator = float(np.sum(weight * basis * basis))
        sill_only = float(np.sum(weight * basis * empirical) / denominator) if denominator > 0 else 0.0
        for nugget, sill in (tuple(solution), (0.0, sill_only)):
            if not (math.isfinite(nugget) and math.isfinite(sill)) or nugget < 0 or sill <= 0:
                continue
            sse = float(np.sum(weight * (nugget + sill * basis - empirical) ** 2))
            if best is None or sse < best[0]:
                best = (sse, r, float(nugget), float(sill))
    if best is None or best[3] <= 1e-12:
        return None, "degenerate_variogram"
    if best[1] in (RANGE_GRID[0], RANGE_GRID[-1]):
        return None, "range_at_grid_boundary"
    return {"range_m": best[1], "partial_sill": best[3], "nugget": best[2]}, None
