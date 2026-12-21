import unittest
from datetime import date
from unittest.mock import patch

from deliverytwin import connect, initialize_database, seed_demo
from deliverytwin.app import simulate_sprints
from deliverytwin.recovery import analyze_intervention, predict_scenario, prediction_record, validate_prediction
from deliverytwin import build_workflow_report

try:
    from tests.llm_stub import ScriptedLLM
except ImportError:  # discovery with -s tests
    from llm_stub import ScriptedLLM

START = date(2026, 10, 17)


class RecoveryAiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.connection = connect(":memory:")
        initialize_database(self.connection)
        seed_demo(self.connection, START)
        simulate_sprints(self.connection, 3, START)
        self.report = build_workflow_report(self.connection)
        self.late = [{"project_name": "Late One", "planned_effort_hours": 3000, "actual_effort_hours": 4000,
                      "planned_duration_weeks": 20, "actual_duration_weeks": 28, "outcome": "late",
                      "lessons_learned": "Blockers were escalated too late."}]

    def tearDown(self) -> None:
        self.connection.close()

    def with_llm(self, llm):
        return (patch("deliverytwin.recovery.openai_configured", return_value=True),
                patch("deliverytwin.recovery.complete", side_effect=llm))

    def test_ai_writes_diagnosis_and_concrete_validated_scenarios(self) -> None:
        llm = ScriptedLLM()
        configured, complete = self.with_llm(llm)
        with configured, complete:
            analysis = analyze_intervention(self.report, self.late)
        self.assertEqual((analysis["source"], analysis["fallback_reason"]), ("llm", None))
        self.assertEqual(analysis["recommended"], "extend_date")
        self.assertEqual(analysis["ai_recommended"], "phase_scope")
        self.assertIn("highest predicted on-time", analysis["recommendation_basis"])
        # Ranked by the capacity model's check, not by the AI's own figures (which would put phase_scope second).
        self.assertEqual([s["id"] for s in analysis["scenarios"]], ["extend_date", "add_contractors", "phase_scope"])
        checks = [s["model_check_pct"] for s in analysis["scenarios"]]
        self.assertEqual(checks, sorted(checks, reverse=True))
        phase = analysis["scenarios"][2]
        base = self.report["workflow"]["stages"]["track"]["on_time_pct"]
        self.assertEqual((phase["predicted_on_time_pct"], phase["scope_defer_pct"]), (base + 8, 40))
        self.assertIsInstance(phase["model_check_pct"], int)
        self.assertLessEqual(abs(phase["predicted_on_time_pct"] - phase["model_check_pct"]), 15)
        self.assertEqual(set(phase["actions"]), {"milestone", "azure_devops", "servicenow", "workforce"})
        self.assertIn("Late One", llm.prompts[0])
        self.assertEqual(llm.calls, ["recovery_analysis"])

    def test_unusable_ai_output_falls_back_to_labeled_rules_scenarios(self) -> None:
        cases = {
            "invalid": ScriptedLLM(recovery="invalid"),
            "failed": ScriptedLLM(fail=("recovery",)),
        }
        codes = {}
        for name, llm in cases.items():
            configured, complete = self.with_llm(llm)
            with configured, complete:
                analysis = analyze_intervention(self.report, self.late)
            self.assertEqual(analysis["source"], "rules")
            self.assertEqual([s["id"] for s in analysis["scenarios"]], ["contractors", "phase_and_unblock", "squad_reallocation"])
            self.assertEqual(analysis["recommended"], analysis["scenarios"][0]["id"])
            codes[name] = analysis["fallback_reason"]
        self.assertEqual(codes["invalid"]["code"], "invalid_response")
        self.assertEqual(codes["failed"]["code"], "request_failed")
        self.assertIn("HTTP 503", codes["failed"]["detail"])
        with patch("deliverytwin.recovery.openai_configured", return_value=False):
            self.assertEqual(analyze_intervention(self.report, self.late)["fallback_reason"], {"code": "not_configured"})

    def test_an_out_of_bounds_scenario_is_dropped_without_discarding_the_rest(self) -> None:
        configured, complete = self.with_llm(ScriptedLLM(recovery="one_bad"))
        with configured, complete:
            analysis = analyze_intervention(self.report, self.late)
        self.assertEqual((analysis["source"], analysis["dropped_scenarios"]), ("llm", 1))
        self.assertEqual([s["id"] for s in analysis["scenarios"]], ["extend_date", "phase_scope"])
        self.assertEqual(analysis["recommended"], "extend_date")

    def test_an_ai_figure_far_from_the_capacity_model_is_dropped_not_ranked(self) -> None:
        configured, complete = self.with_llm(ScriptedLLM(recovery="overconfident"))
        with configured, complete:
            analysis = analyze_intervention(self.report, self.late)
        # add_contractors claimed 95% on-time where the capacity model gives far less, so it is removed.
        self.assertEqual((analysis["source"], analysis["dropped_scenarios"]), ("llm", 1))
        self.assertEqual([s["id"] for s in analysis["scenarios"]], ["extend_date", "phase_scope"])
        for scenario in analysis["scenarios"]:
            self.assertLessEqual(abs(scenario["predicted_on_time_pct"] - scenario["model_check_pct"]), 15)

    def test_an_overconfident_what_if_prediction_falls_back_to_the_capacity_model(self) -> None:
        payload = {"allocated_fte": 7.5, "target_date": self.report["initiative"]["target_end"],
                   "scope_defer_pct": 20, "incremental_cost_k": 50}
        configured, complete = self.with_llm(ScriptedLLM(recovery="overconfident"))
        with configured, complete:
            result = predict_scenario(self.report, payload, self.late)
        self.assertEqual(result["prediction"]["source"], "rules")
        self.assertEqual(result["prediction"]["fallback_reason"]["code"], "out_of_bounds")
        self.assertIn("95%", result["prediction"]["fallback_reason"]["detail"])
        self.assertEqual(result["confidence_pct"], result["model_check_pct"])
        self.assertEqual(result["projected_slip_days"], result["model_slip_days"])

    def test_what_if_prediction_is_ai_driven_with_a_rules_cross_check(self) -> None:
        llm = ScriptedLLM()
        configured, complete = self.with_llm(llm)
        payload = {"allocated_fte": 7.5, "target_date": self.report["initiative"]["target_end"],
                   "scope_defer_pct": 20, "incremental_cost_k": 50}
        with configured, complete:
            result = predict_scenario(self.report, payload, self.late)
        self.assertEqual(result["prediction"]["source"], "llm")
        self.assertIsInstance(result["model_check_pct"], int)
        predicted = result["model_check_pct"] + 4
        self.assertEqual((result["confidence_pct"], result["projected_slip_days"]),
                         (predicted, round((100 - predicted) * 0.45)))
        updates = {u["source_key"]: u["payload"] for u in result["target_updates"]}
        self.assertIn("CAB blocker", updates["servicenow"]["change_request_action"])
        self.assertIn("production support", updates["ukg_wfm"]["workforce_action"])
        self.assertFalse(result["writeback_performed"])

        # The server's stored copy is reused for the same levers without asking again.
        before = len(llm.calls)
        with configured, complete:
            reused = predict_scenario(self.report, payload, self.late, prediction_record(result))
        self.assertEqual(len(llm.calls), before)
        self.assertEqual((reused["confidence_pct"], reused["prediction"]["source"]), (predicted, "llm"))
        # A prediction echoed by the browser is refused, even a plausible one, and so is a stored one for other levers.
        with self.assertRaises(ValueError):
            predict_scenario(self.report, {**payload, "prediction": result["prediction"]}, self.late)
        with self.assertRaises(ValueError):
            predict_scenario(self.report, {**payload, "scope_defer_pct": 30}, self.late, prediction_record(result))
        with self.assertRaises(ValueError):
            predict_scenario(self.report, {**payload, "allocated_fte": 99}, self.late)

    def test_what_if_without_a_usable_prediction_uses_the_capacity_model(self) -> None:
        payload = {"allocated_fte": 7.5}
        for llm in (ScriptedLLM(recovery="invalid"), ScriptedLLM(fail=("recovery",))):
            configured, complete = self.with_llm(llm)
            with configured, complete:
                result = predict_scenario(self.report, payload, self.late)
            self.assertEqual(result["prediction"]["source"], "rules")
            self.assertEqual(result["confidence_pct"], result["model_check_pct"])
            self.assertIsNotNone(result["prediction"]["fallback_reason"])

    def test_prediction_validation_rejects_out_of_range_or_incomplete_output(self) -> None:
        good = {"predicted_on_time_pct": 70, "predicted_slip_days": 3, "commentary": "ok", "trade_offs": [], "risks": [],
                "actions": {k: "x" for k in ("milestone", "azure_devops", "servicenow", "workforce")}}
        self.assertEqual(validate_prediction(good)["predicted_on_time_pct"], 70)
        for bad in ({**good, "predicted_on_time_pct": 101}, {**good, "predicted_slip_days": -1},
                    {**good, "commentary": ""}, {**good, "actions": {"milestone": "x"}},
                    {**good, "risks": "no"}, "text", None):
            self.assertIsNone(validate_prediction(bad))


if __name__ == "__main__":
    unittest.main()
