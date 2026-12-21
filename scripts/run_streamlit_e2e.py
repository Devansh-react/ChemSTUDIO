r"""Live end-to-end smoke test through the Streamlit UI using AppTest.

Requires the API (python -m api) and model endpoint to be running.

Usage (PowerShell):
    .\.venv\Scripts\python.exe scripts\run_streamlit_e2e.py --cleanup
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, text
from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Config.settings import get_settings


APP_PATH = ROOT / "frontend" / "streamlit_app.py"


def find_button(at: AppTest, label: str):
    for button in at.button:
        if button.label == label:
            return button
    raise AssertionError(
        f"button {label!r} not found; available={[b.label for b in at.button]}"
    )


def run_until(at: AppTest, predicate, attempts: int = 4) -> None:
    for _ in range(attempts):
        at.run()
        if predicate():
            return
    raise AssertionError("UI did not reach expected state")


def cleanup_user(email: str) -> str:
    settings = get_settings()
    engine = create_engine(settings.database_url, pool_pre_ping=True)
    try:
        with engine.begin() as connection:
            row = connection.execute(
                text("SELECT id FROM users WHERE email = :email"),
                {"email": email},
            ).first()
            if row is None:
                return "no user row to clean"
            user_id = row[0]
            connection.execute(
                text("DELETE FROM audit_logs WHERE user_id = :user_id"),
                {"user_id": user_id},
            )
            connection.execute(
                text("DELETE FROM workflow_runs WHERE user_id = :user_id"),
                {"user_id": user_id},
            )
            connection.execute(
                text("DELETE FROM users WHERE id = :user_id"),
                {"user_id": user_id},
            )
            return f"removed user {user_id}"
    finally:
        engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cleanup", action="store_true")
    parser.add_argument("--timeout", type=float, default=300.0)
    args = parser.parse_args()

    email = f"e2e_ui_{uuid4().hex[:12]}@example.com"
    password = "UiE2ePass!2345"
    results: list[tuple[str, str, str]] = []

    def record(name: str, status: str, detail: str) -> None:
        results.append((name, status, detail))
        print(f"{status:4} {name:32} {detail}")

    at = AppTest.from_file(str(APP_PATH), default_timeout=args.timeout)
    try:
        at.run()
        if at.exception:
            raise AssertionError(f"initial render failed: {at.exception}")
        labels = [widget.label for widget in at.text_input]
        assert "Confirm Password" in labels, labels
        record("ui.auth_page", "PASS", "login and register forms rendered")

        at.text_input[2].input(email)
        at.text_input[3].input("UI E2E")
        at.text_input[4].input("ChemStudio")
        at.text_input[5].input(password)
        at.text_input[6].input(password)
        find_button(at, "Create Account").click()
        run_until(at, lambda: bool(at.session_state.api_key))
        user = at.session_state.user_info or {}
        assert user.get("email") == email, user
        record("ui.register", "PASS", f"user={user.get('id')}")

        at.run()
        if at.exception:
            raise AssertionError(f"predict page failed: {at.exception}")
        assert any(w.label == "Reactant SMILES" for w in at.text_area)
        record("ui.predict_page", "PASS", "prediction form rendered")

        at.text_area[0].input("CCO")
        at.selectbox[0].select("Oxidation")
        find_button(at, "🚀 Run Prediction").click()
        at.run()
        if at.exception:
            raise AssertionError(f"prediction failed: {at.exception}")
        errors = [e.value for e in at.error]
        successes = [s.value for s in at.success]
        warnings = [w.value for w in at.warning]
        outcome = (successes or errors or ["<no outcome>"])[0]
        assert successes or errors, "no prediction outcome rendered"
        record(
            "ui.prediction",
            "PASS",
            f"outcome={outcome[:60]!r}; warnings={len(warnings)}",
        )

        find_button(at, "🚪 Logout").click()
        at.run()
        if at.exception:
            raise AssertionError(f"logout failed: {at.exception}")
        assert not at.session_state.api_key
        assert any(w.label == "Password" for w in at.text_input)
        record("ui.logout", "PASS", "session cleared and auth form shown")
    except Exception as error:
        record("ui.flow", "FAIL", f"{type(error).__name__}: {error}")
    finally:
        if args.cleanup:
            try:
                record("ui.cleanup", "PASS", cleanup_user(email))
            except Exception as error:
                record("ui.cleanup", "WARN", f"{type(error).__name__}: {error}")

    passed = sum(1 for _, status, _ in results if status == "PASS")
    failed = sum(1 for _, status, _ in results if status == "FAIL")
    print(f"\nSummary: {passed} passed, {failed} failed")
    output = {
        "email": email,
        "passed": passed,
        "failed": failed,
        "checks": [
            {"name": name, "status": status, "detail": detail}
            for name, status, detail in results
        ],
    }
    report = ROOT / "test-results" / "e2e-streamlit-report.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(output, indent=2), encoding="utf-8")
    print(f"Report: {report}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
