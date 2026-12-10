"""Local MLflow tracking and registry for the pin valuation model, plus aggregate serving monitoring.

Stores (under data/mlflow, not in Git):
  mlflow.db      MLflow tracking and registry (SQLite), separate from the MOA database
  artifacts/     MLflow artifact root
  monitor.db     aggregate request counts only (no coordinates, identifiers or values)

Commands (run from the repo root):
  python -m scripts.pin_mlflow status
  python -m scripts.pin_mlflow promote --market resale --version N
  python -m scripts.pin_mlflow rollback --market resale
  python -m scripts.pin_mlflow monitor-sync [--today YYYY-MM-DD]

Runs are written by python -m scripts.pin_valuation_model (add --no-mlflow to skip).
Serving reads only the structured JSON artifact of a champion; no pyfunc model is loaded and nothing is unpickled.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "mlflow"
MLFLOW_DB = DATA / "mlflow.db"
ARTIFACTS = DATA / "artifacts"
MONITOR_DB = DATA / "monitor.db"
TRACKING_URI = f"sqlite:///{MLFLOW_DB}"
EXPERIMENT = "pin-valuation"
MONITOR_EXPERIMENT = "pin-monitor"
MARKETS = ("resale", "presale")
MODEL_NAMES = {"resale": "pin-valuation-resale", "presale": "pin-valuation-presale"}
ALIAS = "champion"
PAYLOAD_NAME = "pin_model.json"
SCHEMA_VERSION = 1
TAIPEI = ZoneInfo("Asia/Taipei")

try:  # the mlflow extra is optional; the serving path must still import without it
    from mlflow.models import set_model as _set_model
    from mlflow.pyfunc import PythonModel as _PythonModel
except Exception:  # noqa: BLE001
    _set_model = None
    _PythonModel = None

_BASE = _PythonModel or object


class PinJsonModel(_BASE):
    """Pyfunc wrapper around the structured JSON artifact. Logged as models-from-code: no pickle is stored."""

    def load_context(self, context):
        with open(context.artifacts["pin_model_json"], encoding="utf-8") as handle:
            self.entry = json.load(handle)

    def predict(self, context, model_input, params=None):
        # Identity only; pricing is done by app.pin_investigation from the same JSON.
        return {"market": self.entry["market"], "as_of": self.entry["as_of"],
                "transactions_sha256": self.entry["transactions_sha256"]}


if _set_model is not None:
    _set_model(PinJsonModel())


class RegistryError(Exception):
    """Carries a fixed, value-free reason."""


def _mlflow():
    import mlflow

    DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    ARTIFACTS.mkdir(parents=True, exist_ok=True, mode=0o700)
    mlflow.set_tracking_uri(TRACKING_URI)
    mlflow.set_registry_uri(TRACKING_URI)
    return mlflow


def _client():
    from mlflow.tracking import MlflowClient

    return MlflowClient(tracking_uri=TRACKING_URI, registry_uri=TRACKING_URI)


def _use_experiment(mlflow, name: str = EXPERIMENT) -> str:
    if mlflow.get_experiment_by_name(name) is None:
        mlflow.create_experiment(name, artifact_location=ARTIFACTS.as_uri())
    return mlflow.set_experiment(name).experiment_id


def git_commit() -> str:
    try:
        done = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                              timeout=10, check=True)
        return done.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _manifest_sha(data_dir: Path) -> str:
    try:
        return str(json.loads((Path(data_dir) / "manifest.json").read_text(encoding="utf-8"))["transactions_sha256"])
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown"


def _metrics(diagnostics: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    for key in ("usable_rows", "fit_rows", "calibration_rows", "test_rows"):
        if key in diagnostics:
            out[f"count.{key}"] = float(diagnostics[key])
    for name, hold in diagnostics.get("holdouts", {}).items():
        out[f"holdout.{name}.fit_rows"] = float(hold["fit_rows"])
        out[f"holdout.{name}.eval_rows"] = float(hold["eval_rows"])
        if hold.get("n_common") is not None:
            out[f"holdout.{name}.n_common"] = float(hold["n_common"])
        for method, mae in (hold.get("mae_wan_ping") or {}).items():
            if mae is not None:
                out[f"holdout.{name}.mae.{method}"] = float(mae)
    for stratum, check in diagnostics.get("calibration", {}).items():
        for key, value in check.items():
            if value is not None:
                out[f"calibration.{stratum}.{key}"] = float(value)
    return out


def _log_published(mlflow, market: str, payload: dict, entry: dict) -> None:
    model = entry["model"]
    for key, value in model["variogram"].items():  # variance parameters
        mlflow.log_metric(f"variogram.{key}", float(value))
    structured = {"schema_version": SCHEMA_VERSION, "market": market, "status": "published",
                  "as_of": entry["as_of"], "transactions_sha256": payload["transactions_sha256"],
                  "radius_m": payload["radius_m"], "model": model, "calibration": entry["calibration"]}
    text = json.dumps(structured, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")
    sha = hashlib.sha256(text).hexdigest()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / PAYLOAD_NAME
        path.write_bytes(text)
        mlflow.log_artifact(str(path))
        mlflow.pyfunc.log_model(
            name="model",
            python_model=str(Path(__file__).resolve()),
            artifacts={"pin_model_json": str(path)},
            registered_model_name=MODEL_NAMES[market],
            pip_requirements=["mlflow"],
        )
    mlflow.set_tags({"payload_sha256": sha, "qualified": "true"})


def _record_market(mlflow, payload: dict, market: str, entry: dict, base: dict, params: dict) -> str:
    status = entry["status"]
    with mlflow.start_run(run_name=f"{market}-{payload['as_of']}-{status}") as run:
        mlflow.set_tags({**base, "market": market, "status": status, "reason": entry.get("reason") or "none",
                         "qualified": "false"})
        mlflow.log_params({"as_of": payload["as_of"], "radius_m": str(payload["radius_m"]), **params})
        mlflow.log_metrics(_metrics(entry.get("diagnostics", {})))
        if status == "published":
            _log_published(mlflow, market, payload, entry)
        return run.info.run_id


def record_payload(payload: dict, *, output_name: str, params: dict) -> list[str]:
    """One MLflow run per market for a completed build, including unavailable markets."""
    mlflow = _mlflow()
    _use_experiment(mlflow)
    base = {"dataset_sha256": payload["transactions_sha256"], "git_commit": git_commit(), "output": output_name}
    return [_record_market(mlflow, payload, market, payload["markets"][market], base, params) for market in MARKETS]


def record_failure(data_dir: Path, reason: str, output_name: str) -> list[str]:
    """One failed run per market when the build itself raised. Only the exception class name is stored."""
    mlflow = _mlflow()
    _use_experiment(mlflow)
    commit, sha = git_commit(), _manifest_sha(data_dir)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    run_ids = []
    for market in MARKETS:
        with mlflow.start_run(run_name=f"{market}-failed-{stamp}") as run:
            mlflow.set_tags({"status": "failed", "reason": reason, "market": market, "dataset_sha256": sha,
                             "git_commit": commit, "output": output_name, "qualified": "false"})
            run_ids.append(run.info.run_id)
    return run_ids


def _check_payload(payload: dict, market: str) -> None:
    if (not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION
            or payload.get("market") != market or payload.get("status") != "published"
            or not isinstance(payload.get("model"), dict) or not isinstance(payload.get("calibration"), dict)
            or not isinstance(payload.get("as_of"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", str(payload.get("transactions_sha256", "")))):
        raise RegistryError("payload is not a qualified published model")


def _verified_payload(client, run_id: str, expected_sha: str | None, market: str) -> dict:
    """Fetch the JSON artifact from the version's source run and check it against the logged hash."""
    if not expected_sha:
        raise RegistryError("source run has no payload hash")
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(client.download_artifacts(run_id, PAYLOAD_NAME, tmp)).read_bytes()
    if hashlib.sha256(data).hexdigest() != expected_sha:
        raise RegistryError("artifact hash does not match the run")
    payload = json.loads(data.decode("utf-8"))
    _check_payload(payload, market)
    return payload


def _qualified_version(client, market: str, version: str):
    mv = client.get_model_version(MODEL_NAMES[market], str(version))
    tags = client.get_run(mv.run_id).data.tags
    if tags.get("qualified") != "true" or tags.get("status") != "published" or tags.get("market") != market:
        raise RegistryError("version is not a qualified published model")
    return mv, tags


def _alias_version(client, name: str) -> str | None:
    from mlflow.exceptions import MlflowException

    try:
        return str(client.get_model_version_by_alias(name, ALIAS).version)
    except MlflowException:
        return None


def promote(market: str, version: str) -> str | None:
    """Point champion at a qualified version. Rejects absent, unqualified or tampered artifacts."""
    client = _client()
    name = MODEL_NAMES[market]
    mv, tags = _qualified_version(client, market, version)
    _verified_payload(client, mv.run_id, tags.get("payload_sha256"), market)
    previous = _alias_version(client, name)
    if previous == str(version):
        return previous
    client.set_model_version_tag(name, str(version), "previous_champion", previous or "")
    client.set_model_version_tag(name, str(version), "promoted_at", datetime.now(UTC).isoformat(timespec="seconds"))
    client.set_registered_model_alias(name, ALIAS, str(version))
    return previous


def rollback(market: str) -> str:
    """Restore the champion recorded on the current champion's previous_champion tag."""
    client = _client()
    name = MODEL_NAMES[market]
    current = client.get_model_version_by_alias(name, ALIAS)
    target = current.tags.get("previous_champion")
    if not target:
        raise RegistryError("no previous champion recorded")
    mv, tags = _qualified_version(client, market, target)
    _verified_payload(client, mv.run_id, tags.get("payload_sha256"), market)
    client.set_model_version_tag(name, target, "rolled_back_from", str(current.version))
    client.set_registered_model_alias(name, ALIAS, target)
    return target


def load_champions() -> dict[str, dict]:
    """Champion per market for serving. A missing alias or failed check drops only that market."""
    if not MLFLOW_DB.exists():
        print("WARNING: MLflow registry not found; all markets abstain", file=sys.stderr)
        return {}
    client = _client()
    champions: dict[str, dict] = {}
    for market in MARKETS:
        try:
            mv = client.get_model_version_by_alias(MODEL_NAMES[market], ALIAS)
            tags = client.get_run(mv.run_id).data.tags
            if tags.get("qualified") != "true" or tags.get("status") != "published" or tags.get("market") != market:
                raise RegistryError("champion is not qualified")
            payload = _verified_payload(client, mv.run_id, tags.get("payload_sha256"), market)
        except Exception as error:  # abstain for this market only; the reason is a type name
            print(f"WARNING: {market} champion unavailable ({type(error).__name__}); abstaining", file=sys.stderr)
            continue
        champions[market] = {"version": str(mv.version), "run_id": mv.run_id,
                             "payload_sha256": tags["payload_sha256"], "payload": payload}
    return champions


MONITOR_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS pin_daily (day TEXT NOT NULL, market TEXT NOT NULL, "
    "model_version TEXT NOT NULL, status TEXT NOT NULL, n INTEGER NOT NULL, width_sum REAL NOT NULL, "
    "elapsed_ms_sum REAL NOT NULL, PRIMARY KEY (day, market, model_version, status))",
    "CREATE TABLE IF NOT EXISTS synced_day (day TEXT NOT NULL, market TEXT NOT NULL, run_id TEXT NOT NULL, "
    "PRIMARY KEY (day, market))",
    "CREATE TABLE IF NOT EXISTS monitor_run (market TEXT PRIMARY KEY, run_id TEXT NOT NULL)",
)
MONITOR_UPSERT = (
    "INSERT INTO pin_daily (day, market, model_version, status, n, width_sum, elapsed_ms_sum) "
    "VALUES (?, ?, ?, ?, 1, ?, ?) ON CONFLICT (day, market, model_version, status) DO UPDATE SET "
    "n = n + 1, width_sum = width_sum + excluded.width_sum, elapsed_ms_sum = elapsed_ms_sum + excluded.elapsed_ms_sum"
)


def record_pin(market: str, version: str, status: str, width: float, elapsed_ms: float, day: date,
               path: Path = MONITOR_DB) -> None:
    """Add one request to its day aggregate. Never raises: on lock contention or any failure the count is dropped."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        con = sqlite3.connect(path, timeout=0.2, isolation_level=None)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            for statement in MONITOR_SCHEMA:
                con.execute(statement)
            con.execute("BEGIN IMMEDIATE")
            con.execute(MONITOR_UPSERT, (day.isoformat(), market, str(version), status, float(width),
                                         float(elapsed_ms)))
            con.execute("COMMIT")
        finally:
            con.close()
    except Exception:  # noqa: BLE001 - monitoring must never block or fail a request
        return


def _monitor_run(client, con: sqlite3.Connection, experiment_id: str, market: str) -> str:
    row = con.execute("SELECT run_id FROM monitor_run WHERE market = ?", (market,)).fetchone()
    if row:
        return row[0]
    run = client.create_run(experiment_id, run_name=f"pin-monitor-{market}",
                            tags={"market": market, "kind": "aggregate-monitor"})
    con.execute("INSERT INTO monitor_run (market, run_id) VALUES (?, ?)", (market, run.info.run_id))
    return run.info.run_id


def monitor_sync(today: date, path: Path = MONITOR_DB) -> int:
    """Log each completed (day, market) aggregate once. Steps are day ordinals, so they increase per run."""
    if not path.exists():
        return 0
    mlflow = _mlflow()
    client = _client()
    experiment_id = _use_experiment(mlflow, MONITOR_EXPERIMENT)
    logged = 0
    con = sqlite3.connect(path, timeout=5, isolation_level=None)
    try:
        for statement in MONITOR_SCHEMA:
            con.execute(statement)
        pending = con.execute(
            "SELECT DISTINCT day, market FROM pin_daily WHERE day < ? AND NOT EXISTS ("
            "SELECT 1 FROM synced_day s WHERE s.day = pin_daily.day AND s.market = pin_daily.market) "
            "ORDER BY day, market", (today.isoformat(),)).fetchall()
        for day, market in pending:
            run_id = _monitor_run(client, con, experiment_id, market)
            step = date.fromisoformat(day).toordinal()
            rows = con.execute("SELECT model_version, status, n, width_sum, elapsed_ms_sum FROM pin_daily "
                               "WHERE day = ? AND market = ? ORDER BY model_version, status",
                               (day, market)).fetchall()
            for version, status, n, width, elapsed in rows:
                prefix = f"{status}.{version}"
                for key, value in ((f"{prefix}.n", n), (f"{prefix}.width_sum", width),
                                   (f"{prefix}.elapsed_ms_sum", elapsed)):
                    client.log_metric(run_id, key, float(value), step=step)
                    logged += 1
            con.execute("INSERT INTO synced_day (day, market, run_id) VALUES (?, ?, ?)", (day, market, run_id))
    finally:
        con.close()
    return logged


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="show the champion per market")
    p = sub.add_parser("promote", help="point champion at a qualified version")
    p.add_argument("--market", choices=MARKETS, required=True)
    p.add_argument("--version", required=True)
    r = sub.add_parser("rollback", help="restore the previous champion")
    r.add_argument("--market", choices=MARKETS, required=True)
    m = sub.add_parser("monitor-sync", help="log completed-day monitoring aggregates to MLflow")
    m.add_argument("--today", type=date.fromisoformat, help="default: today in Asia/Taipei")
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            champions = load_champions()
            print(json.dumps({k: {"version": v["version"], "run_id": v["run_id"],
                                  "payload_sha256": v["payload_sha256"], "as_of": v["payload"]["as_of"]}
                              for k, v in champions.items()}, indent=2, sort_keys=True))
        elif args.command == "promote":
            previous = promote(args.market, args.version)
            print(f"{args.market} champion -> {args.version} (previous: {previous or 'none'})")
        elif args.command == "rollback":
            print(f"{args.market} champion -> {rollback(args.market)}")
        elif args.command == "monitor-sync":
            today = args.today or datetime.now(TAIPEI).date()
            print(f"logged {monitor_sync(today)} monitor values")
    except RegistryError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # type name only; messages may contain local paths
        print(f"ERROR: {args.command} failed ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
