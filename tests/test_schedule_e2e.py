"""End-to-end tests for the schedule planner wired into the orchestrator, HTTP API and CLI,
plus the compatibility alias import surface."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from anechoic_lab_index.cli import main as cli_main
from anechoic_lab_index.http_server import create_http_server
from anechoic_lab_index.scheduler import AnechoicLabOrchestrator

SCENARIO = Path(__file__).resolve().parents[1] / "sample_data" / "schedule_scenario.json"


class TestScheduleOrchestratorDemo(unittest.TestCase):
    def test_run_schedule_demo_failure_retention_and_idempotent_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orch = AnechoicLabOrchestrator(
                db_path=Path(tmp) / "schedule.sqlite",
                export_dir=Path(tmp) / "exports",
            )
            out = orch.run_schedule_demo()
            self.assertEqual(out["mode"], "schedule")

            baseline = out["baseline_sheet"]
            self.assertEqual(baseline["version"], 1)
            self.assertEqual(baseline["decision"]["decision"], "KEEP")
            self.assertEqual(baseline["recommended"]["start_min"], 600)
            self.assertEqual(baseline["recommended"]["end_min"], 780)

            during = out["plan_during_fault"]
            self.assertEqual(during["decision"]["decision"], "SHIFT")
            self.assertEqual(during["decision"]["recommended_start_min"], 840)
            self.assertEqual(during["decision"]["recommended_end_min"], 1020)
            self.assertEqual(during["decision"]["shift_min"], 240)

            failed = out["withdrawal_failed_attempt"]
            self.assertEqual(failed["status"], "FAILED")
            self.assertEqual(failed["reason_code"], "SCHEDULE_PUBLISH_FAILED")
            self.assertEqual(failed["active_version_after"], 1)

            retained = out["retained_sheet_after_failure"]
            self.assertEqual(retained["version"], 1)
            self.assertEqual(retained["decision"]["decision"], "KEEP")
            self.assertEqual(retained["recommended"]["start_min"], 600)

            retried = out["withdrawal_retry"]
            self.assertEqual(retried["status"], "WITHDRAWAL_APPLIED")
            self.assertTrue(retried["applied_once"])
            self.assertEqual(retried["version"], 2)
            self.assertEqual(retried["sheet"]["decision"]["decision"], "SHIFT")

            replayed = out["withdrawal_replay"]
            self.assertEqual(replayed["status"], "WITHDRAWAL_ALREADY_APPLIED")
            self.assertTrue(replayed["replay"])
            self.assertEqual(replayed["version"], 2)

            self.assertEqual(out["final_active_version"], 2)
            self.assertEqual(out["final_sheet"]["version"], 2)
            self.assertEqual(out["final_sheet"]["decision"]["decision"], "SHIFT")
            tomb_ids = [t["tombstone_id"] for t in out["tombstones"]]
            self.assertEqual(tomb_ids.count("TS-PA-20261207-MID"), 1)
            self.assertEqual(out["idempotent_withdrawal_ids"], ["WD-20261207-EVX1-01"])

            active = orch.retrieve_schedule()
            self.assertTrue(active["active"])
            self.assertEqual(active["active_version"], 2)

    def test_orchestrator_plan_and_withdraw_dict_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orch = AnechoicLabOrchestrator(
                db_path=Path(tmp) / "s2.sqlite", export_dir=Path(tmp) / "ex"
            )
            plan = orch.plan_schedule({
                "request_id": "Q1", "chamber_id": "C1",
                "window_start": 480, "window_end": 900, "duration_min": 120,
                "planned_start_min": 600,
                "changeovers": [{"changeover_id": "CO1", "chamber_id": "C1",
                                 "start_min": 720, "end_min": 780}],
            })
            self.assertEqual(plan["decision"]["decision"], "KEEP")
            pub = orch.publish_schedule({
                "request_id": "Q1", "chamber_id": "C1",
                "window_start": 480, "window_end": 900, "duration_min": 120,
                "planned_start_min": 600,
            })
            self.assertEqual(pub["version"], 1)
            wd = orch.withdraw_schedule({
                "withdrawal_id": "WD-X", "chamber_id": "C1",
                "fault": {"tombstone_id": "TS-X", "chamber_id": "C1",
                          "start_min": 600, "end_min": 720},
                "request": {"request_id": "Q1", "chamber_id": "C1",
                            "window_start": 480, "window_end": 900, "duration_min": 120,
                            "planned_start_min": 600},
            })
            self.assertEqual(wd["status"], "WITHDRAWAL_APPLIED")
            self.assertEqual(wd["version"], 2)
            again = orch.retry_schedule_withdrawal({"withdrawal_id": "WD-X"})
            self.assertEqual(again["status"], "WITHDRAWAL_ALREADY_APPLIED")


class TestScheduleHttpApi(unittest.TestCase):
    def test_schedule_routes_plan_publish_active_withdraw(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orch = AnechoicLabOrchestrator(
                db_path=Path(tmp) / "http_sched.sqlite", export_dir=Path(tmp) / "ex"
            )
            srv = create_http_server(host="127.0.0.1", port=0, orchestrator=orch)
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                def post(path: str, payload: dict) -> dict:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                def get(path: str) -> dict:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                plan = post("/api/schedule/plan", {
                    "request_id": "HTTP-1", "chamber_id": "C1",
                    "window_start": 0, "window_end": 600, "duration_min": 120,
                    "planned_start_min": 120,
                })
                self.assertEqual(plan["decision"]["decision"], "KEEP")
                self.assertEqual(plan["recommended"]["start"], "02:00")
                self.assertEqual(plan["recommended"]["end"], "04:00")

                active0 = get("/api/schedule/active")
                self.assertFalse(active0["active"])

                pub = post("/api/schedule/publish", {
                    "request_id": "HTTP-1", "chamber_id": "C1",
                    "window_start": 0, "window_end": 600, "duration_min": 120,
                    "planned_start_min": 120,
                })
                self.assertEqual(pub["version"], 1)
                active1 = get("/api/schedule/active")
                self.assertTrue(active1["active"])
                self.assertEqual(active1["active_version"], 1)

                wd = post("/api/schedule/withdraw", {
                    "withdrawal_id": "WD-HTTP-1", "chamber_id": "C1",
                    "fault": {"tombstone_id": "TS-H1", "chamber_id": "C1",
                              "start_min": 120, "end_min": 240},
                    "request": {"request_id": "HTTP-1", "chamber_id": "C1",
                                "window_start": 0, "window_end": 600, "duration_min": 120,
                                "planned_start_min": 120},
                })
                self.assertEqual(wd["status"], "WITHDRAWAL_APPLIED")
                self.assertEqual(wd["version"], 2)
                wd2 = post("/api/schedule/withdraw", {"withdrawal_id": "WD-HTTP-1"})
                self.assertEqual(wd2["status"], "WITHDRAWAL_ALREADY_APPLIED")

                routes = get("/routes")
                paths = {r["path"] for r in routes["routes"]}
                self.assertIn("/api/schedule/plan", paths)
                self.assertIn("/api/schedule/withdraw", paths)
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=3)


class TestScheduleCliAndAliases(unittest.TestCase):
    def test_cli_schedule_demo_and_plan_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "cli_sched.sqlite")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--db-path", db, "schedule-demo", "--json"])
            self.assertEqual(rc, 0)
            demo = json.loads(buf.getvalue())
            self.assertEqual(demo["mode"], "schedule")
            self.assertEqual(demo["withdrawal_replay"]["status"],
                             "WITHDRAWAL_ALREADY_APPLIED")

            req_file = Path(tmp) / "req.json"
            req_file.write_text(json.dumps({
                "request_id": "CLI-1", "chamber_id": "C1",
                "window_start": 480, "window_end": 1080, "duration_min": 120,
                "planned_start_min": 900,
            }, ensure_ascii=False), encoding="utf-8")
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = cli_main(["--db-path", db, "schedule-plan", "--file", str(req_file), "--json"])
            self.assertEqual(rc2, 0)
            plan = json.loads(buf2.getvalue())
            self.assertEqual(plan["decision"]["decision"], "KEEP")
            self.assertEqual(plan["recommended"]["start_min"], 900)

            buf3 = io.StringIO()
            with contextlib.redirect_stdout(buf3):
                rc3 = cli_main(["--db-path", db, "schedule-plan", "--file", str(SCENARIO), "--json"])
            self.assertEqual(rc3, 0)
            scenario_plan = json.loads(buf3.getvalue())
            # The scenario file's first usable request is recovery_request (with the mid fault).
            self.assertEqual(scenario_plan["decision"]["decision"], "SHIFT")

    def test_compatibility_alias_packages_share_implementation(self) -> None:
        import importlib

        canonical = importlib.import_module("anechoic_lab_index.schedule_planner.service")
        for alias in (
            "anechoic_lab_index.schedule_search.service",
            "anechoic_lab_index.schedule_sheet.contracts",
            "anechoic_lab_index.schedule_withdrawal.service",
            "anechoic_lab_index.booking_planner",
            "anechoic_lab_index.chamber_schedule",
            "anechoic_lab_index.schedule",
        ):
            mod = importlib.import_module(alias)
            self.assertIsNotNone(mod)
        ss = importlib.import_module("anechoic_lab_index.schedule_search.service")
        self.assertIs(ss.SchedulePlannerService, canonical.SchedulePlannerService)
        pkg = importlib.import_module("anechoic_lab_index.chamber_schedule")
        self.assertIs(pkg.SchedulePlanner, canonical.SchedulePlannerService)
        self.assertIs(pkg.SchedulePublishService, canonical.ScheduleWithdrawalService)


if __name__ == "__main__":
    unittest.main()
