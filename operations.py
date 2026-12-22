"""Bounded operational retries and honest failure publication. No broker writes."""
import json
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path

from mxz6_monitor import main as calculate, MSK
from moex_transport import resolve_mix_contract


def run(out=Path("site"), state_dir=Path("data"), *, calculator=calculate,
        clock=lambda: datetime.now(MSK), pause=time.sleep, resolver=None):
    out, state_dir = Path(out), Path(state_dir)
    out.mkdir(parents=True, exist_ok=True)
    # Preserve separately computed audit output; never run a backtest on the hot path.
    for name in ("stage_a_backtest.json", "stage_a_audit.json"):
        if (state_dir/name).exists():
            shutil.copy2(state_dir/name, out/name)
    old = json.loads((state_dir/"signals.json").read_text())
    failure = None
    ticker = old.get("instrument", "MXZ6")
    attempts = 0
    for attempt in range(3):
        attempts += 1
        with tempfile.TemporaryDirectory(prefix="mxz6-attempt-") as temp:
            root = Path(temp)
            try:
                if resolver is not None:
                    ticker = resolver(clock(), old.get("instrument"))
            except Exception as error:
                failure = {"phase": "fetch", "error": f"Active contract discovery: {error}",
                           "attempted_msk": clock().isoformat()}
            else:
                result = calculator(["--source", "moex", "--ticker", ticker, "--out", str(root),
                                     "--state-dir", str(state_dir), "--no-backtest"])
                if result == 0:
                    signals = json.loads((root/"signals.json").read_text())
                    status = signals["stage_a"]["health"]["status"]
                    health = signals["stage_a"]["health"]
                    # Outside scheduled hours a recent completed session may be
                    # shown, but never refresh last_success using multi-day stale data.
                    off_hours_too_old = (status == "OFF_HOURS" and
                                         health.get("candle_end_age_minutes", float("inf")) > 4 * 24 * 60)
                    if signals.get("instrument") != ticker or status == "STALE" or off_hours_too_old:
                        failure = {"phase": "fetch", "error": "Calculated candles stale or wrong instrument",
                                   "attempted_msk": clock().isoformat()}
                    else:
                        for path in root.iterdir():
                            if path.is_file() and path.name != "failure.json":
                                shutil.copy2(path, out/path.name)
                        runtime = {"status": status, "attempted_msk": clock().isoformat(),
                                   "last_successful_calculation_msk": signals["generated_msk"],
                                   "instrument": ticker, "attempts": attempts, "failure": None}
                        signals["runtime"] = runtime
                        (out/"signals.json").write_text(json.dumps(signals, ensure_ascii=False, indent=2))
                        (out/"runtime_status.json").write_text(json.dumps(runtime, ensure_ascii=False, indent=2))
                        return 0
                else:
                    failure_file = root/"failure.json"
                    failure = json.loads(failure_file.read_text()) if failure_file.exists() else {"phase":"unknown","error":"Calculation failed"}
        # Never hide state/calculation errors with a retry or reuse partial state.
        if failure["phase"] != "fetch":
            break
        if attempt < 2:
            pause(2 ** attempt)
    for name in ("report.md", "transitions.jsonl", "stage_a_state.json"):
        if (state_dir/name).exists():
            shutil.copy2(state_dir/name, out/name)
    stage = old["stage_a"]
    stage["health"]["status"] = "STALE"
    stage["health"]["new_signals_allowed"] = False
    stage["new_signals_allowed"] = False
    stage["entry_gate"] = "CALCULATION_FAILED"
    runtime = {"status":"STALE", "attempted_msk":clock().isoformat(),
               "last_successful_calculation_msk":old["generated_msk"],
               "attempts": attempts, "attempted_instrument": ticker, "failure":failure}
    old["runtime"] = runtime
    # Keep generated_msk and checkpoint at the last successful calculation.
    (out/"signals.json").write_text(json.dumps(old, ensure_ascii=False, indent=2))
    (out/"runtime_status.json").write_text(json.dumps(runtime, ensure_ascii=False, indent=2))
    print("STALE: last successful calculation", old["generated_msk"], "failure", failure)
    return 1


if __name__ == "__main__":
    raise SystemExit(run(resolver=resolve_mix_contract))
