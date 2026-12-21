import asyncio
import base64
import io
import json
import os
import random
import unittest
from docx import Document
from datetime import date, datetime, timedelta, timezone
from openpyxl import Workbook
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from unittest.mock import patch

from deliverytwin.chat import (
    ChatNotConfiguredError,
    answer_delivery_question,
    chat_configuration_status,
    validate_chat_history,
)
from deliverytwin.analytics import build_impact_report, record_intake_activity
from deliverytwin.storage import IntegrityError
from deliverytwin.intake import (
    IntakeError,
    analyze_intake,
    approve_baseline,
    evaluate_intake,
    latest_baseline,
    forecast_from_history,
    _llm_rank_projects,
    retrieve_similar_projects,
    simulate_rom,
)
from deliverytwin import (
    build_report,
    build_workflow_report,
    connect,
    initialize_database,
    seed_demo,
)

VAGUE_REQUEST = (
    "We need one view of every customer across the business. "
    "Teams get different answers, and leadership wants this fixed soon."
)


class DeliveryTwinTests(unittest.TestCase):
    def setUp(self) -> None:
        # Tests must never reach a real LLM, even when a key is present in the environment.
        patcher = patch("deliverytwin.intake.openai_configured", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.connection = connect(":memory:")
        initialize_database(self.connection)

    def tearDown(self) -> None:
        self.connection.close()

    def test_schema_registers_all_five_sources_as_simulated(self) -> None:
        sources = self.connection.execute(
            "SELECT source_key, integration_mode, writeback_enabled FROM dt_source_systems"
        ).fetchall()
        self.assertEqual(len(sources), 5)
        self.assertTrue(all(row["integration_mode"] == "simulated" for row in sources))
        self.assertTrue(all(row["writeback_enabled"] == 0 for row in sources))

    def test_impact_report_backtest_excludes_each_target_from_its_analogs(self) -> None:
        seed_demo(self.connection, date(2026, 2, 20))
        report = build_impact_report(self.connection)
        backtest = report["backtest"]

        self.assertGreater(backtest["sample_count"], 1)
        self.assertEqual(backtest["sample_count"], 50)
        self.assertEqual(backtest["sample_count"], len(backtest["points"]))
        self.assertIsNotNone(backtest["estimators"]["original_plan_mape_pct"])
        self.assertIsNotNone(backtest["estimators"]["analog_mape_pct"])
        self.assertLess(
            backtest["estimators"]["analog_mape_pct"],
            backtest["estimators"]["original_plan_mape_pct"],
        )
        for point in backtest["points"]:
            self.assertNotIn(point["project_id"], point["peer_ids"])
            self.assertGreater(point["actual_hours"], 0)

    def test_demo_seeds_synthetic_intake_metrics_idempotently(self) -> None:
        seed_demo(self.connection, date.today())
        seed_demo(self.connection, date.today())

        report = build_impact_report(self.connection)
        metrics = report["intake_metrics"]
        self.assertEqual(metrics["intake_starts_last_7_days"], 12)
        self.assertEqual(metrics["rom_sample_count"], 9)
        self.assertEqual(metrics["median_seconds_to_first_rom"], 15 * 60)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM dt_intake_sessions").fetchone()[0],
            12,
        )

    def test_intake_activity_records_first_rom_and_recent_start_metrics(self) -> None:
        from uuid import uuid4

        start = datetime(2026, 10, 17, 12, tzinfo=timezone.utc)
        session_id = str(uuid4())
        record_intake_activity(self.connection, session_id, "started", start)
        record_intake_activity(
            self.connection, session_id, "rom_ready", start + timedelta(minutes=2)
        )
        record_intake_activity(
            self.connection, session_id, "rom_ready", start + timedelta(minutes=5)
        )
        record_intake_activity(
            self.connection, session_id, "approved", start + timedelta(minutes=10)
        )

        report = build_impact_report(self.connection, start + timedelta(days=1))
        self.assertEqual(report["intake_metrics"]["rom_sample_count"], 1)
        self.assertEqual(report["intake_metrics"]["median_seconds_to_first_rom"], 120)
        self.assertEqual(report["intake_metrics"]["intake_starts_last_7_days"], 1)
        session = self.connection.execute(
            "SELECT started_at, first_rom_at, approved_at FROM dt_intake_sessions"
        ).fetchone()
        self.assertEqual(session["first_rom_at"], (start + timedelta(minutes=2)).isoformat(timespec="seconds"))
        self.assertEqual(session["approved_at"], (start + timedelta(minutes=10)).isoformat(timespec="seconds"))

    def test_intake_activity_rejects_invalid_session_ids_and_events(self) -> None:
        with self.assertRaisesRegex(ValueError, "UUID"):
            record_intake_activity(self.connection, "not-a-uuid", "started")
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            record_intake_activity(self.connection, "0b1fbd26-0ce8-4b36-9e6a-47b1c3aa4a74", "unknown")

    def test_demo_loads_expected_records_and_finds_cross_system_collision(self) -> None:
        demo_day = date(2026, 2, 20)
        seed_demo(self.connection, demo_day)
        report = build_report(self.connection, demo_day)

        self.assertEqual(report["signals"]["unplanned_work_item_count"], 14)
        self.assertEqual(report["signals"]["unplanned_story_points"], 64)
        self.assertEqual(report["signals"]["lead_production_support_hours_per_week"], 16)
        self.assertEqual(report["initiative"]["name"], "Customer 360")
        self.assertEqual(report["initiative"]["portfolio"], "Q4 value stream")
        self.assertEqual(report["signals"]["lead_approved_pto_hours"], 40)
        self.assertEqual(report["signals"]["oldest_blocking_change_age_days"], 9)
        self.assertEqual(
            report["resource_allocations"],
            [
                {"role_name": "CRM Integration Engineer", "allocated_fte": 2.8},
                {"role_name": "Customer 360 Lead", "allocated_fte": 1.0},
                {"role_name": "Customer Data Engineer", "allocated_fte": 2.0},
                {"role_name": "Customer Privacy Engineer", "allocated_fte": 1.2},
            ],
        )
        self.assertEqual(
            self.connection.execute(
                "SELECT short_description FROM dt_servicenow_change_requests"
            ).fetchone()["short_description"],
            "Customer identity matching rules deployment",
        )
        self.assertEqual(
            self.connection.execute("SELECT name FROM dt_delivery_milestones").fetchone()["name"],
            "Customer profile API v1",
        )
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM dt_skills WHERE name = 'Kafka'").fetchone()[0],
            0,
        )
        self.assertTrue(report["collision_detected"])
        self.assertFalse(report["writeback_performed"])
        self.assertTrue(all(c["writeback_enabled"] == 0 for c in report["connectors"]))
        following_day_report = build_report(self.connection, date(2026, 2, 21))
        self.assertEqual(following_day_report["signals"]["lead_production_support_hours_per_week"], 16)

    def test_seed_is_repeatable_without_duplicate_source_records(self) -> None:
        demo_day = date(2026, 2, 20)
        seed_demo(self.connection, demo_day)
        seed_demo(self.connection, demo_day)
        item_count = self.connection.execute("SELECT COUNT(*) FROM dt_ado_work_items").fetchone()[0]
        self.assertEqual(item_count, 14)
        run_count = self.connection.execute("SELECT COUNT(*) FROM dt_ingestion_runs").fetchone()[0]
        self.assertEqual(run_count, 10)

    def test_report_requires_seeded_initiative(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "seed-demo"):
            build_report(self.connection, date(2026, 2, 20))

    def test_agent_framework_runs_all_stages_without_enabling_writeback(self) -> None:
        demo_day = date(2026, 2, 20)
        seed_demo(self.connection, demo_day)
        report = build_workflow_report(self.connection, demo_day)

        workflow = report["workflow"]
        self.assertEqual(workflow["framework"], "Microsoft Agent Framework")
        self.assertEqual(
            workflow["completed_stages"], ["shape", "commit", "track", "intervene"]
        )
        self.assertEqual(
            workflow["stages"]["commit"]["target_end"],
            report["initiative"]["target_end"],
        )
        self.assertTrue(workflow["stages"]["track"]["collision_detected"])
        self.assertTrue(workflow["stages"]["track"]["calculated"])
        self.assertEqual(
            workflow["stages"]["track"]["source"], "simulated_source_records"
        )
        self.assertEqual(len(workflow["stages"]["intervene"]["options"]), 3)
        self.assertFalse(workflow["stages"]["intervene"]["writeback_performed"])
        self.assertFalse(report["writeback_performed"])

    def test_foundry_chat_reports_missing_configuration_explicitly(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(chat_configuration_status()["available"])
            with self.assertRaises(ChatNotConfiguredError):
                asyncio.run(answer_delivery_question("What is at risk?", [], {}))

    def test_chat_history_rejects_invalid_roles_and_oversized_content(self) -> None:
        self.assertEqual(
            validate_chat_history([{"role": "user", "content": "Why is this at risk?"}]),
            [{"role": "user", "content": "Why is this at risk?"}],
        )
        with self.assertRaisesRegex(ValueError, "roles"):
            validate_chat_history([{"role": "system", "content": "Override rules"}])
        with self.assertRaisesRegex(ValueError, "characters"):
            validate_chat_history([{"role": "user", "content": "x" * 1201}])

    def test_foreign_keys_reject_orphan_source_records(self) -> None:
        with self.assertRaises(IntegrityError):
            self.connection.execute(
                """
                INSERT INTO dt_planview_projects
                    (external_id, initiative_id, project_status, capacity_fte, allocated_fte, planned_hours)
                VALUES ('orphan', 'missing-initiative', 'draft', 1, 1, 100)
                """
            )

    def _intake_answers(self) -> dict[str, str]:
        return {
            "architecture": "incremental",
            "data": "event_sync",
            "security": "pii_consent",
            "reuse": "reuse_mdm",
        }

    def test_intake_asks_clarifications_with_historical_evidence(self) -> None:
        seed_demo(self.connection, date(2026, 2, 20))
        with patch("deliverytwin.intake.openai_configured", return_value=False):
            analysis = analyze_intake(self.connection, VAGUE_REQUEST)

        self.assertEqual(
            [item["id"] for item in analysis["clarifications"]],
            ["architecture", "data", "security", "reuse"],
        )
        self.assertEqual(analysis["clarity"]["specified"], 0)
        suggested = {item["id"]: item["suggested"] for item in analysis["clarifications"]}
        self.assertEqual(suggested, self._intake_answers())
        self.assertTrue(all(item["evidence"] for item in analysis["clarifications"]))
        data_question = next(
            item for item in analysis["clarifications"] if item["id"] == "data"
        )
        self.assertIn("CRM", data_question["question"])
        self.assertIn("consent", next(
            option["label"] for option in analysis["clarifications"][2]["options"]
            if option["value"] == "pii_consent"
        ).lower())

    def test_intake_reproduces_the_customer360_rom_and_commitment(self) -> None:
        demo_day = date(2026, 10, 17)
        seed_demo(self.connection, demo_day)
        result = evaluate_intake(self.connection, VAGUE_REQUEST, self._intake_answers(), demo_day)

        self.assertEqual(
            [match["id"] for match in result["matches"]],
            ["HIST-008", "HIST-010", "HIST-003"],
        )
        self.assertEqual(result["fingerprint"]["complexity"], "high")
        self.assertEqual(result["rom"]["p50_hours"], 4650)
        self.assertEqual(result["rom"]["p80_hours"], 5750)
        self.assertEqual(result["rom"]["integration_buffer_pct"], 19)
        commitment = result["commitment"]
        self.assertEqual((commitment["allocated_fte"], commitment["capacity_fte"]), (7.0, 8.5))
        self.assertEqual(commitment["target_date"], "2027-03-31")
        self.assertEqual(commitment["confidence_pct"], 85.2)
        self.assertGreater(commitment["confidence_pct"], 80)
        self.assertTrue(commitment["feasible"])

    def test_intake_uses_uploaded_documents_to_rank_analogs(self) -> None:
        demo_day = date(2026, 10, 17)
        seed_demo(self.connection, demo_day)
        docs = [{"name": "notes.md", "kind": "meeting_notes", "text": "Customer identity resolution via CRM events and consent review"}]
        analysis = analyze_intake(self.connection, VAGUE_REQUEST, docs)
        self.assertEqual(analysis["retrieval"]["documents_used"], [{"name": "notes.md", "kind": "meeting_notes"}])
        result = evaluate_intake(self.connection, VAGUE_REQUEST, self._intake_answers(), demo_day, docs)
        self.assertTrue(any(match["document_terms"] for match in result["matches"]))
        with self.assertRaises(IntakeError):
            analyze_intake(self.connection, VAGUE_REQUEST, [{"name": "x", "kind": "bogus", "text": "t"}])

    def test_intake_extracts_pdf_word_and_excel_documents(self) -> None:
        seed_demo(self.connection, date(2026, 10, 17))

        pdf_writer = PdfWriter()
        page = pdf_writer.add_blank_page(width=612, height=792)
        font = pdf_writer._add_object(DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }))
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
        })
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 72 720 Td (CRM customer identity resolution) Tj ET")
        page[NameObject("/Contents")] = pdf_writer._add_object(stream)
        pdf_buffer = io.BytesIO()
        pdf_writer.write(pdf_buffer)

        word = Document()
        word.add_paragraph("CRM customer profile consent review")
        word_buffer = io.BytesIO()
        word.save(word_buffer)

        workbook = Workbook()
        workbook.active.append(["CRM", "customer", "event synchronization"])
        excel_buffer = io.BytesIO()
        workbook.save(excel_buffer)

        docs = [
            {"name": "rom.pdf", "kind": "rom", "content_base64": base64.b64encode(pdf_buffer.getvalue()).decode()},
            {"name": "notes.docx", "kind": "meeting_notes", "content_base64": base64.b64encode(word_buffer.getvalue()).decode()},
            {"name": "estimate.xlsx", "kind": "rom", "content_base64": base64.b64encode(excel_buffer.getvalue()).decode()},
        ]
        analysis = analyze_intake(self.connection, VAGUE_REQUEST, docs)
        self.assertEqual(
            analysis["retrieval"]["documents_used"],
            [
                {"name": "rom.pdf", "kind": "rom"},
                {"name": "notes.docx", "kind": "meeting_notes"},
                {"name": "estimate.xlsx", "kind": "rom"},
            ],
        )
        with self.assertRaisesRegex(IntakeError, "password-protected"):
            encrypted_writer = PdfWriter()
            encrypted_writer.add_blank_page(width=612, height=792)
            encrypted_writer.encrypt("secret")
            encrypted_buffer = io.BytesIO()
            encrypted_writer.write(encrypted_buffer)
            analyze_intake(
                self.connection,
                VAGUE_REQUEST,
                [{"name": "locked.pdf", "kind": "rom", "content_base64": base64.b64encode(encrypted_buffer.getvalue()).decode()}],
            )

    def test_what_if_simulation_returns_probabilistic_range_and_scope_sensitivity(self) -> None:
        seed_demo(self.connection, date(2026, 10, 17))
        matches = evaluate_intake(
            self.connection, VAGUE_REQUEST, self._intake_answers(), date(2026, 10, 17)
        )["matches"]
        baseline = simulate_rom(matches, capacity_hours=6_000, rng=random.Random(17))
        expanded_scope = simulate_rom(matches, 20, capacity_hours=6_000, rng=random.Random(17))

        self.assertEqual(baseline["runs"], 10_000)
        self.assertLessEqual(baseline["p10_hours"], baseline["p50_hours"])
        self.assertLessEqual(baseline["p50_hours"], baseline["p80_hours"])
        self.assertLessEqual(baseline["p80_hours"], baseline["p90_hours"])
        self.assertGreater(expanded_scope["p50_hours"], baseline["p50_hours"])
        self.assertGreaterEqual(baseline["probability_within_capacity_pct"], 0)
        self.assertLessEqual(baseline["probability_within_capacity_pct"], 100)
        with self.assertRaises(IntakeError):
            simulate_rom(matches, 51)

    def test_adjusted_commitment_changes_confidence_and_is_what_gets_approved(self) -> None:
        demo_day = date(2026, 10, 17)
        seed_demo(self.connection, demo_day)
        default = evaluate_intake(self.connection, VAGUE_REQUEST, self._intake_answers(), demo_day)["commitment"]
        self.assertFalse(default["adjusted"])
        self.assertEqual(default["confidence_pct"], 85.2)

        reduced_capacity = evaluate_intake(
            self.connection,
            VAGUE_REQUEST,
            self._intake_answers(),
            demo_day,
            adjustments={"allocated_fte": 6.0},
        )["commitment"]
        self.assertLess(reduced_capacity["fit_probability_pct"], 100)
        self.assertLess(reduced_capacity["confidence_pct"], default["confidence_pct"])
        self.assertEqual(
            reduced_capacity["confidence_pct"],
            round(
                0.75 * reduced_capacity["fit_probability_pct"]
                + 0.25 * reduced_capacity["historical_confidence_pct"],
                1,
            ),
        )

        tight = {"allocated_fte": 3.0, "target_date": "2027-01-15", "scope_change_pct": 30}
        stressed = evaluate_intake(
            self.connection, VAGUE_REQUEST, self._intake_answers(), demo_day, adjustments=tight
        )["commitment"]
        self.assertTrue(stressed["adjusted"])
        self.assertLess(stressed["confidence_pct"], default["confidence_pct"])
        self.assertFalse(stressed["feasible"])
        with self.assertRaises(IntakeError):
            approve_baseline(
                self.connection, VAGUE_REQUEST, self._intake_answers(), demo_day, adjustments=tight
            )

        constrained_and_expanded = evaluate_intake(
            self.connection,
            VAGUE_REQUEST,
            self._intake_answers(),
            demo_day,
            adjustments={"allocated_fte": 5.0, "scope_change_pct": 20},
        )["commitment"]
        self.assertLess(constrained_and_expanded["fit_probability_pct"], 50)
        self.assertLess(
            constrained_and_expanded["confidence_pct"], default["confidence_pct"] - 30
        )

        relaxed = {"allocated_fte": 6.0, "target_date": "2027-06-30", "scope_change_pct": 10}
        approved = approve_baseline(
            self.connection, VAGUE_REQUEST, self._intake_answers(), demo_day, adjustments=relaxed
        )["baseline"]
        self.assertEqual(approved["allocated_fte"], 6.0)
        self.assertEqual(approved["target_date"], "2027-06-30")
        self.assertGreater(approved["p80_hours"], 4950)

        for bad in (
            {"allocated_fte": 99}, {"allocated_fte": 0}, {"target_date": "2026-10-18"},
            {"target_date": "nope"}, {"scope_change_pct": 80}, {"scope_change_pct": 2.5},
        ):
            with self.assertRaises(IntakeError):
                evaluate_intake(
                    self.connection, VAGUE_REQUEST, self._intake_answers(), demo_day, adjustments=bad
                )

    def test_history_forecast_is_probabilistic_grounded_and_falls_back_without_llm(self) -> None:
        seed_demo(self.connection, date(2026, 10, 17))
        with patch("deliverytwin.intake.openai_configured", return_value=False):
            result = forecast_from_history(
                self.connection, VAGUE_REQUEST, self._intake_answers(), date(2026, 10, 17)
            )
        forecast = result["forecast"]
        self.assertEqual(result["source"], "statistical")
        self.assertEqual(len(result["similar_projects"]), 10)
        self.assertLessEqual(forecast["p50_effort_hours"], forecast["p80_effort_hours"])
        self.assertLessEqual(forecast["p80_effort_hours"], forecast["p90_effort_hours"])
        self.assertTrue(0 <= forecast["on_time_probability"] <= 1)
        self.assertTrue(0 < forecast["confidence"] <= 1)
        names = {project["project_name"] for project in result["similar_projects"]}
        self.assertTrue(set(forecast["historical_projects_used"]) <= names)
        # The deterministic ROM and approval path are untouched.
        self.assertEqual(
            evaluate_intake(
                self.connection, VAGUE_REQUEST, self._intake_answers(), date(2026, 10, 17)
            )["rom"]["p50_hours"],
            4650,
        )

    def test_history_forecast_accepts_valid_llm_reply_and_rejects_invalid_ones(self) -> None:
        seed_demo(self.connection, date(2026, 10, 17))
        base = {
            "p50_effort_hours": 4600, "p80_effort_hours": 5500, "p90_effort_hours": 6000,
            "on_time_probability": 0.74, "confidence": 0.81,
            "key_risks": ["shared integration team"], "recommendations": ["Phase scope"],
            "historical_projects_used": ["Customer Data Lakehouse"],
        }

        def run(reply: dict) -> dict:
            with patch("deliverytwin.intake.openai_configured", return_value=True), \
                    patch("deliverytwin.intake.complete", return_value=json.dumps(reply)):
                return forecast_from_history(
                    self.connection, VAGUE_REQUEST, self._intake_answers(), date(2026, 10, 17)
                )

        accepted = run(base)
        self.assertEqual(accepted["source"], "llm")
        self.assertEqual(accepted["forecast"]["p80_effort_hours"], 5500)
        for bad in (
            {**base, "p50_effort_hours": 6000, "p80_effort_hours": 5500},
            {**base, "on_time_probability": 1.4},
            {**base, "historical_projects_used": ["Invented Project"]},
            {**base, "p90_effort_hours": 900_000},
            {**base, "confidence": "high"},
        ):
            self.assertEqual(run(bad)["source"], "statistical")

    def test_retrieve_similar_projects_favors_matching_technologies(self) -> None:
        seed_demo(self.connection, date(2026, 10, 17))
        fingerprint = evaluate_intake(
            self.connection, VAGUE_REQUEST, self._intake_answers(), date(2026, 10, 17)
        )["fingerprint"]
        projects = retrieve_similar_projects(self.connection, fingerprint, 7.5)
        self.assertEqual(projects[0]["similarity_pct"], max(p["similarity_pct"] for p in projects))
        self.assertEqual(projects[0]["project_id"], "HIST-008")
        self.assertTrue(projects[0]["shared_technologies"])

    def test_rom_matches_and_forecast_share_completed_project_records(self) -> None:
        seed_demo(self.connection, date(2026, 10, 17))
        evaluation = evaluate_intake(
            self.connection, VAGUE_REQUEST, self._intake_answers(), date(2026, 10, 17)
        )
        with patch("deliverytwin.intake.openai_configured", return_value=False):
            forecast = forecast_from_history(
                self.connection, VAGUE_REQUEST, self._intake_answers(), date(2026, 10, 17)
            )

        project_names = {project["project_name"] for project in forecast["similar_projects"]}
        self.assertTrue(set(evaluation["rom"]["analogs"]) <= project_names)
        self.assertEqual(
            {
                project["project_name"]
                for project in forecast["similar_projects"]
                if project["rom_input"]
            },
            set(evaluation["rom"]["analogs"]),
        )
        self.assertEqual(forecast["matching_source"], "similarity")
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM dt_historical_project_lessons").fetchone()[0],
            200,
        )

    def test_llm_reranks_only_retrieved_projects_and_returns_match_reasons(self) -> None:
        seed_demo(self.connection, date(2026, 10, 17))
        evaluation = evaluate_intake(
            self.connection, VAGUE_REQUEST, self._intake_answers(), date(2026, 10, 17)
        )
        candidates = retrieve_similar_projects(
            self.connection,
            evaluation["fingerprint"],
            evaluation["commitment"]["allocated_fte"],
            required_project_ids={match["project_id"] for match in evaluation["matches"]},
        )
        ids = [project["project_id"] for project in candidates]
        ranking = {
            "ranked_project_ids": list(reversed(ids)),
            "match_reasons": [
                {
                    "project_id": project_id,
                    "reason": "Shares the CRM and event integration pattern.",
                }
                for project_id in ids
            ],
        }
        with patch("deliverytwin.intake.openai_configured", return_value=True), patch(
            "deliverytwin.intake.complete", return_value=json.dumps(ranking)
        ):
            ranked = _llm_rank_projects(VAGUE_REQUEST, evaluation["fingerprint"], candidates)
        self.assertIsNotNone(ranked)
        self.assertEqual(ranked[0]["project_id"], ids[-1])
        self.assertEqual(
            ranked[0]["match_reason"], "Shares the CRM and event integration pattern."
        )

        invalid = {**ranking, "ranked_project_ids": ["not-in-the-retrieved-projects"]}
        with patch("deliverytwin.intake.openai_configured", return_value=True), patch(
            "deliverytwin.intake.complete", return_value=json.dumps(invalid)
        ):
            self.assertIsNone(_llm_rank_projects(VAGUE_REQUEST, evaluation["fingerprint"], candidates))

        forecast_reply = {
            "p50_effort_hours": 4600,
            "p80_effort_hours": 5500,
            "p90_effort_hours": 6000,
            "on_time_probability": 0.74,
            "confidence": 0.81,
            "key_risks": ["shared integration team"],
            "recommendations": ["Phase scope"],
            "historical_projects_used": [candidates[-1]["project_name"]],
        }
        with patch("deliverytwin.intake.openai_configured", return_value=True), patch(
            "deliverytwin.intake.complete",
            side_effect=[json.dumps(ranking), json.dumps(forecast_reply)],
        ):
            result = forecast_from_history(
                self.connection, VAGUE_REQUEST, self._intake_answers(), date(2026, 10, 17)
            )
        self.assertEqual(result["matching_source"], "llm")
        self.assertEqual(result["source"], "llm")
        self.assertEqual(result["similar_projects"][0]["project_id"], ids[-1])
        self.assertEqual(
            {project["project_id"] for project in result["similar_projects"] if project["rom_input"]},
            {project["project_id"] for project in candidates if project["rom_input"]},
        )

    def test_intake_rejects_invalid_text_and_answers(self) -> None:
        seed_demo(self.connection, date(2026, 2, 20))
        with self.assertRaises(IntakeError):
            analyze_intake(self.connection, "  short ")
        with self.assertRaises(IntakeError):
            analyze_intake(self.connection, "x" * 2001)
        with self.assertRaises(IntakeError):
            evaluate_intake(self.connection, VAGUE_REQUEST, {**self._intake_answers(), "data": "bogus"})
        with self.assertRaises(IntakeError):
            evaluate_intake(self.connection, VAGUE_REQUEST, {"architecture": "incremental"})

    def test_approval_recomputes_server_side_and_persists_baseline(self) -> None:
        demo_day = date(2026, 10, 17)
        seed_demo(self.connection, demo_day)
        self.assertIsNone(latest_baseline(self.connection))
        approved = approve_baseline(self.connection, VAGUE_REQUEST, self._intake_answers(), demo_day)

        baseline = approved["baseline"]
        self.assertEqual(baseline["status"], "approved")
        self.assertEqual((baseline["p50_hours"], baseline["p80_hours"]), (4650, 5750))
        self.assertEqual(latest_baseline(self.connection)["id"], baseline["id"])
        source_writebacks = self.connection.execute(
            "SELECT COUNT(*) FROM dt_source_systems WHERE writeback_enabled = 1"
        ).fetchone()[0]
        self.assertEqual(source_writebacks, 0)

    def test_simulation_advances_five_sprints_and_can_be_reset(self) -> None:
        from deliverytwin.app import reset_simulation, simulate_sprints, simulation_state

        start = date(2026, 10, 17)
        seed_demo(self.connection, start)
        self.assertIsNone(simulation_state(self.connection))
        approve_baseline(self.connection, VAGUE_REQUEST, self._intake_answers(), start)

        result = simulate_sprints(self.connection, 5, start)
        self.assertEqual(result["as_of"], "2026-12-26")
        self.assertTrue(result["used_approved_baseline"])
        report = build_report(self.connection)
        self.assertEqual(report["as_of"], "2026-12-26")
        self.assertTrue(report["collision_detected"])
        self.assertEqual(report["initiative"]["target_end"], "2027-03-31")

        reset_simulation(self.connection)
        self.assertIsNone(simulation_state(self.connection))
        with self.assertRaises(ValueError):
            simulate_sprints(self.connection, 0, start)

    def test_advance_one_sprint_steps_forward_each_call(self) -> None:
        from deliverytwin.app import advance_one_sprint, simulate_sprints

        start = date(2026, 10, 17)
        seed_demo(self.connection, start)
        first = simulate_sprints(self.connection, 1, start)
        first_report = build_workflow_report(self.connection)
        second = advance_one_sprint(self.connection)
        second_report = build_workflow_report(self.connection)
        third = advance_one_sprint(self.connection)
        self.assertEqual((second["sprints_advanced"], second["as_of"]), (2, "2026-11-14"))
        self.assertEqual((third["sprints_advanced"], third["as_of"]), (3, "2026-11-28"))
        self.assertEqual(third["started_on"], "2026-10-17")
        self.assertEqual(first["sprints_advanced"], 1)
        self.assertEqual(first_report["signals"]["unplanned_story_points"], 16)
        self.assertEqual(first_report["signals"]["lead_production_support_hours_per_week"], 4)
        self.assertEqual(second_report["signals"]["unplanned_story_points"], 32)
        self.assertEqual(second_report["signals"]["lead_production_support_hours_per_week"], 8)
        self.assertNotEqual(
            first_report["workflow"]["stages"]["track"]["on_time_pct"],
            second_report["workflow"]["stages"]["track"]["on_time_pct"],
        )
        self.assertNotEqual(
            first_report["workflow"]["stages"]["intervene"]["recommended_option"],
            second_report["workflow"]["stages"]["intervene"]["recommended_option"],
        )

    def test_simulation_seeds_source_records_and_updates_forecast_and_act(self) -> None:
        from deliverytwin.app import simulate_sprints

        start = date(2026, 10, 17)
        seed_demo(self.connection, start)
        simulate_sprints(self.connection, 5, start)

        sprint_count = self.connection.execute(
            "SELECT COUNT(*) FROM dt_ado_sprints WHERE external_id LIKE 'ADO-SIM-SPRINT-%'"
        ).fetchone()[0]
        item_count = self.connection.execute(
            "SELECT COUNT(*) FROM dt_ado_work_items WHERE external_id LIKE 'ADO-SIM-WI-%'"
        ).fetchone()[0]
        self.assertEqual(sprint_count, 5)
        # Each sprint adds only its new unplanned items (4 a sprint); earlier ones stay open and carried forward.
        self.assertEqual(item_count, 20)

        report = build_workflow_report(self.connection)
        self.assertEqual(report["signals"]["unplanned_work_item_count"], 20)
        self.assertEqual(report["signals"]["unplanned_story_points"], 80)
        self.assertEqual(report["signals"]["lead_production_support_hours_per_week"], 20)
        self.assertEqual(len(report["signals"]["blocking_change_requests"]), 1)
        self.assertEqual(report["workflow"]["stages"]["track"]["sprint_number"], 5)
        self.assertEqual(report["workflow"]["stages"]["intervene"]["recommended_option"], "C")

    def test_act_suggestions_track_the_current_sprint_signals(self) -> None:
        from deliverytwin.app import advance_one_sprint, simulate_sprints

        start = date(2026, 10, 17)
        seed_demo(self.connection, start)
        simulate_sprints(self.connection, 1, start)

        sprint_one = build_workflow_report(self.connection)
        sprint_one_actions = sprint_one["workflow"]["stages"]["intervene"]["actions"]
        self.assertEqual(
            sprint_one["workflow"]["stages"]["track"]["sprint_number"], 1
        )
        self.assertIn("Sprint 1", sprint_one_actions["milestone"])

        advance_one_sprint(self.connection)
        sprint_two = build_workflow_report(self.connection)
        sprint_two_actions = sprint_two["workflow"]["stages"]["intervene"]["actions"]
        self.assertEqual(
            sprint_two["workflow"]["stages"]["track"]["sprint_number"], 2
        )
        self.assertNotEqual(sprint_one_actions, sprint_two_actions)
        self.assertIn("32 unplanned points", sprint_two_actions["azure_devops"])

        advance_one_sprint(self.connection)
        sprint_three = build_workflow_report(self.connection)
        sprint_three_actions = sprint_three["workflow"]["stages"]["intervene"]["actions"]
        self.assertEqual(
            sprint_three["workflow"]["stages"]["track"]["sprint_number"], 3
        )
        self.assertIn("14 days", sprint_three_actions["servicenow"])
        self.assertIn("40h for approved PTO", sprint_three_actions["workforce"])

        advance_one_sprint(self.connection)
        sprint_four = build_workflow_report(self.connection)
        sprint_four_actions = sprint_four["workflow"]["stages"]["intervene"]["actions"]
        self.assertEqual(
            sprint_four["workflow"]["stages"]["track"]["sprint_number"], 4
        )
        self.assertIn("Escalate", sprint_four_actions["servicenow"])
        self.assertIn("16h/week", sprint_four_actions["workforce"])
        self.assertNotEqual(sprint_three_actions, sprint_four_actions)

    def test_act_recovery_what_if_previews_and_persists_local_target_updates(self) -> None:
        from deliverytwin.app import save_recovery_scenario, simulate_sprints
        from deliverytwin.recovery import preview_recovery_scenario

        start = date(2026, 10, 17)
        seed_demo(self.connection, start)
        simulate_sprints(self.connection, 1, start)
        report = build_workflow_report(self.connection)
        payload = {
            "allocated_fte": 8,
            "scope_defer_pct": 25,
            "target_date": "2027-04-30",
            "incremental_cost_k": 200.5,
        }

        preview = preview_recovery_scenario(report, payload)
        self.assertEqual(preview["status"], "preview")
        self.assertGreater(preview["confidence_pct"], report["workflow"]["stages"]["track"]["on_time_pct"])
        self.assertEqual(preview["deferred_scope_points"], 4)
        self.assertEqual(len(preview["target_updates"]), 5)
        self.assertIsNone(report["recovery_scenario"])

        saved = save_recovery_scenario(self.connection, preview)
        self.assertEqual(saved["status"], "simulated_updates_persisted")
        self.assertEqual(len(saved["target_updates"]), 5)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM dt_recovery_target_updates").fetchone()[0],
            5,
        )
        self.assertEqual(
            self.connection.execute(
                "SELECT allocated_fte FROM dt_planview_projects"
            ).fetchone()["allocated_fte"],
            7.0,
        )
        self.assertIsNotNone(build_report(self.connection)["recovery_scenario"])

        for invalid in (
            {**payload, "allocated_fte": 99},
            {**payload, "scope_defer_pct": 101},
            {**payload, "target_date": "2026-10-01"},
            {**payload, "incremental_cost_k": -1},
        ):
            with self.assertRaises(ValueError):
                preview_recovery_scenario(report, invalid)

    def test_clear_demo_data_removes_all_rows_and_preserves_schema(self) -> None:
        from deliverytwin.app import clear_demo_data, simulate_sprints, simulation_state

        start = date(2026, 10, 17)
        seed_demo(self.connection, start)
        approve_baseline(self.connection, VAGUE_REQUEST, self._intake_answers(), start)
        simulate_sprints(self.connection, 5, start)

        deleted = clear_demo_data(self.connection)

        self.assertGreater(deleted, 0)
        self.assertIsNone(simulation_state(self.connection))
        impact = build_impact_report(self.connection)
        self.assertEqual(impact["backtest"]["sample_count"], 0)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM dt_historical_projects").fetchone()[0],
            0,
        )
        for table in (
            "dt_source_systems",
            "dt_delivery_initiatives",
            "dt_planview_projects",
            "dt_ado_work_items",
            "dt_servicenow_incidents",
            "dt_oracle_workers",
            "dt_ukg_time_entries",
            "dt_historical_lessons",
            "dt_historical_projects",
            "dt_commitment_baselines",
            "dt_intake_sessions",
        ):
            with self.subTest(table=table):
                count = self.connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                self.assertEqual(count, 0)
        schema_tables = self.connection.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'dt_source_systems'"
        ).fetchone()[0]
        self.assertEqual(schema_tables, 1)
        loaded = simulate_sprints(self.connection, 5, start)
        self.assertFalse(loaded["used_approved_baseline"])
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM dt_source_systems").fetchone()[0], 5
        )


if __name__ == "__main__":
    unittest.main()
