"""Regression tests for the six code-review fixes the decision metrics depend on.

1. Approvals use the server's stored forecast, questions, prediction and review, never the browser's echo.
2. TRACK keeps counting open unplanned scope from earlier sprints, and reports a burn-up when planned work exists.
3. Recovery cost charges added people once, not again inside a date extension (tested in test_hackathon_features).
5. An AI on-time figure far from the capacity model is rejected, and ranking uses the model (test_recovery_ai).
-  Projected slip can reach 0 instead of a 2-day floor from the 95% cap.
-  Recovery odds no longer jump to 95% once the current target date is near or past.
"""
import http.client
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from deliverytwin import build_workflow_report, connect, initialize_database, seed_demo
from deliverytwin.app import INITIATIVE_ID, build_report, serve_dashboard, simulate_sprints
from deliverytwin.portfolio import build_option
from deliverytwin.recovery import capacity_confidence, predict_scenario, preview_recovery_scenario
from deliverytwin.workflow import _stage_result, slip_days

START = date(2026, 10, 17)
REQUEST = "We need one view of every customer across the business. Teams get different answers."


def _report(as_of: str, target_end: str, on_time_pct: int = 34, fte: float = 7.0) -> dict:
    return {
        "as_of": as_of, "initiative": {"target_end": target_end},
        "signals": {"allocated_fte": fte, "unplanned_story_points": 0},
        "workflow": {"stages": {"track": {"on_time_pct": on_time_pct}}},
    }


class SlipFloorTests(unittest.TestCase):
    def test_slip_reads_the_uncapped_on_time_figure(self) -> None:
        self.assertEqual(slip_days(34), 30)  # unchanged below the cap: the P0 demo's 66 x 0.45 = 29.7 days
        self.assertEqual(slip_days(95), 2)
        self.assertEqual(slip_days(100), 0)
        self.assertEqual(slip_days(130), 0)
        self.assertEqual(slip_days(-40), 43)  # floored at 5%, like the shown figure

    def test_a_track_forecast_above_the_cap_shows_no_slip(self) -> None:
        report = {
            "initiative": {"initial_confidence_pct": 100, "target_end": "2027-03-31"},
            "signals": {"unplanned_story_points": 0, "lead_production_support_hours_per_week": 0,
                        "oldest_blocking_change_age_days": 0},
            "collision_detected": False,
        }
        track = _stage_result("track", report)
        self.assertEqual((track["on_time_pct"], track["projected_slip_days"]), (95, 0))

    def test_a_recovery_plan_the_model_rates_at_the_cap_can_reach_zero_slip(self) -> None:
        connection = connect(":memory:")
        initialize_database(connection)
        seed_demo(connection, START)
        simulate_sprints(connection, 3, START)
        report = build_workflow_report(connection)
        connection.close()
        target = date.fromisoformat(report["initiative"]["target_end"])
        generous = preview_recovery_scenario(report, {
            "allocated_fte": report["signals"]["capacity_fte"],
            "target_date": (target + timedelta(weeks=52)).isoformat(), "scope_defer_pct": 100,
        })
        self.assertEqual((generous["confidence_pct"], generous["model_slip_days"]), (95, 0))
        # The rules prediction used when no AI answers carries the same deterministic slip.
        self.assertEqual(predict_scenario(report, {
            "allocated_fte": report["signals"]["capacity_fte"],
            "target_date": (target + timedelta(weeks=52)).isoformat(), "scope_defer_pct": 100,
        }, [])["projected_slip_days"], 0)

    def test_a_portfolio_option_covering_the_whole_loss_has_no_slip_floor(self) -> None:
        report = {"signals": {"allocated_fte": 7.0}, "initiative": {"target_end": "2027-03-31"},
                  "as_of": "2026-12-01"}
        plan = {"deferred_hours": 0, "borrowed_fte": 0, "backfill_fte": 0, "reclaimed_hours": 400,
                "residual_hours": 0, "cost_usd": 0}
        option = build_option(report, "backfill", plan, base_without_preemption=104)
        self.assertEqual((option["predicted_on_time_pct"], option["model_slip_days"]), (95, 0))


class RecoveryOddsNearTheTargetTests(unittest.TestCase):
    def test_a_passed_target_no_longer_turns_any_new_date_into_95_percent(self) -> None:
        report = _report("2027-04-10", "2027-03-31")  # the current target passed ten days ago
        new_date = date(2027, 5, 1)  # three weeks out
        # Measured against one sprint of remaining time: 21 / 14 days on the log-odds scale from 34%.
        self.assertEqual(capacity_confidence(report, 7.0, new_date, 0), 63)

    def test_days_before_the_target_the_date_lever_is_bounded(self) -> None:
        report = _report("2027-03-28", "2027-03-31")  # three days left
        two_weeks_later = capacity_confidence(report, 7.0, date(2027, 4, 14), 0)
        self.assertLess(two_weeks_later, 95)
        self.assertEqual(two_weeks_later, 48)
        # Further out still helps more: the lever keeps its direction.
        self.assertGreater(capacity_confidence(report, 7.0, date(2027, 5, 31), 0), two_weeks_later)

    def test_far_from_the_target_nothing_changes(self) -> None:
        report = _report("2026-12-01", "2027-03-31")
        self.assertEqual(capacity_confidence(report, 7.0, date(2027, 3, 31), 0), 34)
        self.assertEqual(capacity_confidence(report, 7.0, date(2027, 4, 30), 0), 50)


class CumulativeScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.connection = connect(":memory:")
        initialize_database(self.connection)
        seed_demo(self.connection, START)

    def tearDown(self) -> None:
        self.connection.close()

    def test_scope_added_in_an_earlier_sprint_still_counts_while_open(self) -> None:
        simulate_sprints(self.connection, 4, START)
        signals = build_report(self.connection)["signals"]
        # Collision adds 4 unplanned items (16 points) a sprint; all 16 items are still open in Sprint 4.
        self.assertEqual((signals["unplanned_work_item_count"], signals["unplanned_story_points"]), (16, 64))
        self.assertEqual(signals["sprint_unplanned_story_points"], 16)
        with self.connection:
            self.connection.execute(
                "UPDATE dt_ado_work_items SET state = 'Done' WHERE sprint_external_id = 'ADO-SIM-SPRINT-001'"
            )
        signals = build_report(self.connection)["signals"]
        self.assertEqual(signals["unplanned_story_points"], 48)  # delivered scope stops counting; the rest stays

    def test_the_forecast_does_not_bounce_back_when_a_new_sprint_starts(self) -> None:
        on_time = []
        for sprint in (3, 4):
            simulate_sprints(self.connection, sprint, START)
            on_time.append(build_workflow_report(self.connection)["workflow"]["stages"]["track"]["on_time_pct"])
        self.assertLessEqual(on_time[1], on_time[0])

    def test_a_burn_up_is_reported_from_planned_work_items(self) -> None:
        simulate_sprints(self.connection, 2, START)
        self.assertIsNone(build_workflow_report(self.connection)["workflow"]["stages"]["track"]["burn_up"])
        with self.connection:
            self.connection.execute(
                "UPDATE dt_delivery_initiatives SET planned_start = ?, target_end = ? WHERE id = ?",
                (START.isoformat(), (START + timedelta(days=112)).isoformat(), INITIATIVE_ID),
            )
            for index, state in enumerate(("Done", "Done", "Active", "New"), start=1):
                self.connection.execute(
                    "INSERT INTO dt_ado_work_items (external_id, project_external_id, sprint_external_id, title, "
                    "work_item_type, state, story_points, is_unplanned) VALUES (?, 'ADO-AUTO', ?, ?, 'User Story', ?, 10, 0)",
                    (f"ADO-PLAN-{index}", "ADO-SIM-SPRINT-001", f"Planned item {index}", state),
                )
        burn_up = build_workflow_report(self.connection)["workflow"]["stages"]["track"]["burn_up"]
        # 28 of the plan's 112 days have passed (25%) and 20 of 40 planned points are done (50%).
        self.assertEqual(burn_up, {
            "planned_points": 40, "done_points": 20, "remaining_points": 20, "done_pct": 50.0,
            "time_elapsed_pct": 25.0, "behind_pct": 0.0,
        })


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ServerCopyTests(unittest.TestCase):
    """Approvals, applied plans and the decision pack use the server's stored copies, never the browser's echo."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.port = _free_port()
        database = os.path.join(tempfile.mkdtemp(), "copies.db")
        with patch.dict(os.environ, {"DELIVERYTWIN_DEMO_MODE": "1"}):
            threading.Thread(target=serve_dashboard, args=(database, "127.0.0.1", cls.port), daemon=True).start()
            deadline = time.time() + 10
            while time.time() < deadline:
                try:
                    socket.create_connection(("127.0.0.1", cls.port), timeout=0.2).close()
                    break
                except OSError:
                    time.sleep(0.05)
        cls.patches = [patch(f"deliverytwin.{module}.openai_configured", return_value=False)
                       for module in ("intake", "recovery", "ai_common")]
        for active in cls.patches:
            active.start()

    @classmethod
    def tearDownClass(cls) -> None:
        for active in cls.patches:
            active.stop()

    def post(self, route: str, body: dict) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        connection.request("POST", route, json.dumps(body), {"Content-Type": "application/json"})
        response = connection.getresponse()
        data = json.loads(response.read() or b"{}")
        connection.close()
        return response.status, data

    def estimate(self) -> tuple[dict, dict, dict]:
        status, analysis = self.post("/api/intake/analyze", {"text": REQUEST})
        self.assertEqual(status, 200)
        self.assertTrue(analysis["questions_id"])
        answers = {item["id"]: item["suggested"] for item in analysis["clarifications"]}
        status, estimate = self.post("/api/intake/estimate", {
            "text": REQUEST, "answers": answers, "questions_id": analysis["questions_id"],
        })
        self.assertEqual(status, 200)
        self.assertTrue(estimate["basis_id"])
        body = {
            "text": REQUEST, "answers": answers, "questions_id": analysis["questions_id"],
            "basis_id": estimate["basis_id"],
            "adjustments": {"target_date": (date.today() + timedelta(days=400)).isoformat()},
        }
        return analysis, estimate, body

    def test_a_baseline_is_approved_from_the_stored_forecast_only(self) -> None:
        analysis, estimate, body = self.estimate()
        forged = {**estimate["basis"], "source": "llm", "p50_hours": 1000, "p80_hours": 1100, "p90_hours": 1200}
        status, error = self.post("/api/intake/approve", {**{k: v for k, v in body.items() if k != "basis_id"},
                                                          "basis": forged})
        self.assertEqual(status, 400)
        self.assertIn("basis_id", error["error"])
        status, _error = self.post("/api/intake/approve", {**body, "basis_id": "made-up"})
        self.assertEqual(status, 400)
        status, _error = self.post("/api/intake/approve", {**body, "basis_id": analysis["questions_id"]})
        self.assertEqual(status, 400)  # an id of another kind is not a forecast
        echoed = {**{k: v for k, v in body.items() if k != "questions_id"}, "questions": analysis["clarifications"]}
        self.assertEqual(self.post("/api/intake/approve", echoed)[0], 400)

        status, approved = self.post("/api/intake/approve", body)
        self.assertEqual(status, 200)
        self.assertEqual(approved["basis"], estimate["basis"])
        self.assertEqual(approved["basis_id"], estimate["basis_id"])
        self.assertEqual(approved["baseline"]["p80_hours"], approved["commitment"]["p80_hours"])

    def test_the_decision_pack_takes_only_the_stored_review(self) -> None:
        _analysis, _estimate, body = self.estimate()
        status, review = self.post("/api/intake/challenge", body)
        self.assertEqual(status, 200)
        self.assertEqual(self.post("/api/intake/approve", body)[0], 200)
        self.assertEqual(self.post("/api/commit/backlog", {})[0], 200)
        forged = {**review, "source": "llm", "model": "gpt-forged", "summary": "Approved by the AI."}
        status, error = self.post("/api/commit/pack", {"review": forged})
        self.assertEqual(status, 400)
        status, pack = self.post("/api/commit/pack", {"review_id": review["review_id"]})
        self.assertEqual(status, 200)
        self.assertTrue(pack["includes_review"])
        self.assertIn(review["summary"].split(".")[0], pack["markdown"])
        self.assertNotIn("gpt-forged", pack["markdown"])

    def test_an_applied_plan_uses_the_stored_prediction_for_the_same_levers(self) -> None:
        _analysis, _estimate, body = self.estimate()
        self.assertEqual(self.post("/api/intake/approve", body)[0], 200)
        self.assertEqual(self.post("/api/simulate", {"next_sprint": True})[0], 200)
        status, analysis = self.post("/api/act/analyze", {})
        self.assertEqual(status, 200)
        self.assertTrue(all(scenario["prediction_id"] for scenario in analysis["scenarios"]))

        scenario = analysis["scenarios"][0]
        levers = {key: scenario[key] for key in ("allocated_fte", "target_date", "scope_defer_pct", "incremental_cost_k")}
        status, preview = self.post("/api/act/what-if", {**levers, "prediction_id": scenario["prediction_id"]})
        self.assertEqual(status, 200)
        self.assertEqual(preview["confidence_pct"], scenario["predicted_on_time_pct"])

        forged = {**preview["prediction"], "predicted_on_time_pct": 99, "source": "llm", "model": "gpt-forged"}
        status, error = self.post("/api/act/apply", {**levers, "prediction": forged})
        self.assertEqual(status, 400)
        self.assertIn("prediction_id", error["error"])
        changed = {**levers, "scope_defer_pct": 0 if levers["scope_defer_pct"] else 10}
        status, error = self.post("/api/act/apply", {**changed, "prediction_id": preview["prediction_id"]})
        self.assertEqual(status, 400)
        self.assertIn("preview it again", error["error"])

        status, applied = self.post("/api/act/apply", {**levers, "prediction_id": preview["prediction_id"]})
        self.assertEqual(status, 200)
        self.assertEqual(applied["status"], "simulated_updates_persisted")
        self.assertEqual(applied["confidence_pct"], scenario["predicted_on_time_pct"])


if __name__ == "__main__":
    unittest.main()
