"""One command for Mistral metrics: check the key, pick the best model it can use, run drills, print the metrics.

    .venv/bin/python scripts/mistral_eval.py --n 6

1. Reads MISTRAL_API_KEY from this project's .env, or ../.env if newer there (copies it here, never prints it).
2. Tries mistral-large-latest, then mistral-medium-latest, for the large role; mistral-small-latest for the small one.
3. Runs scripts/run_drills.py with LLM_PROVIDER=mistral, then scripts/presentation_metrics.py on those drills.
"""
import argparse
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


def sync_key():
    here, parent = ROOT / ".env", ROOT.parent / ".env"
    key = dotenv_values(parent).get("MISTRAL_API_KEY") if parent.exists() else None
    if key and key != dotenv_values(here).get("MISTRAL_API_KEY"):
        lines = [ln for ln in here.read_text().splitlines() if not ln.startswith("MISTRAL_API_KEY=")]
        here.write_text("\n".join([f"MISTRAL_API_KEY={key}", *lines]) + "\n")
        print("MISTRAL_API_KEY copied from ../.env")
    return key or dotenv_values(here).get("MISTRAL_API_KEY")


def works(client, model):
    try:
        client.chat.complete(model=model, messages=[{"role": "user", "content": "Say ok"}], max_tokens=3)
        return True, ""
    except Exception as exc:  # 402/403 -> billing or tier
        return False, str(exc)[:140]


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--n", type=int, default=6)
    p.add_argument("--origin", default="2026-10-24 00:31:00")
    a = p.parse_args()
    from mistralai.client import Mistral
    client = Mistral(api_key=sync_key())
    large = next((m for m in ("mistral-large-latest", "mistral-medium-latest") if works(client, m)[0]), None)
    small_ok, why = works(client, "mistral-small-latest")
    if not large or not small_ok:
        sys.exit(f"Mistral is not usable with this key yet: {why}\n"
                 "Fix in console.mistral.ai: Billing -> set a monthly API budget > 0 on the workspace that owns the key.")
    print(f"Mistral OK: large role = {large}, small role = mistral-small-latest")
    env = {**os.environ, "LLM_PROVIDER": "mistral", "MISTRAL_LARGE_MODEL": large,
           "MISTRAL_SMALL_MODEL": "mistral-small-latest"}
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    subprocess.run([PY, str(ROOT / "scripts/run_drills.py"), "--origin", a.origin, "--horizon", "120",
                    "--n", str(a.n)], env=env, check=True, cwd=ROOT)
    subprocess.run([PY, str(ROOT / "scripts/presentation_metrics.py"), "--since", since, "--label", "mistral"],
                   env=env, check=True, cwd=ROOT)


if __name__ == "__main__":
    main()
