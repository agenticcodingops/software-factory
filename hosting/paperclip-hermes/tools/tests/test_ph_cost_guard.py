"""Authoritative cost queries and fail-closed configuration/authorization."""

from datetime import timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

from test_ph_ops import Fixture, RESOURCE
from test_sfwf_config import FakeAPITestCase
from sfwf import alerts, azure, config, context, cost, ops


def response(value):
    return {"properties":{"columns":[{"name":"Currency"},{"name":"PreTaxCost"}],"rows":[["GBP",value]]}}


class CostTests(Fixture,unittest.TestCase):
    def setUp(self):
        self.setup_fixture()
        self.actual=1;self.rg=1;self.forecast=1
        self.query=self.patch(mock.patch.object(cost,"query",side_effect=lambda t,b:response(self.rg if "filter" in b["dataset"] else self.actual)))
        self.project=self.patch(mock.patch.object(cost,"forecast",side_effect=lambda t,b:response(self.forecast)))

    def guard(self):
        try:return ops.cost_guard("primary",clock=lambda:self.now,sleep=self.sleep)
        except context.WorkflowError as exc:
            self.assertEqual(exc.outcome,"ops-failed");return None

    def test_thresholds(self):
        # Solve subscription actual >= fraction*credit - 4*actual/days.
        days=29.5
        for key,fraction in (("rg80",.8),("rg100",1),("subscription85",.85),("subscription100",1)):
            boundary=(fraction*100-4*10/days if key.startswith("rg") else fraction*1000/(1+4/days))
            for delta,hit in ((-.006,False),(-.004,True),(.006,True)):
                with self.subTest(key=key,delta=delta):
                    subscription=10 if key.startswith("rg") else boundary+delta
                    rg=boundary+delta if key.startswith("rg") else 0
                    result=ops.thresholds(subscription,rg,1000,100,days)
                    self.assertEqual(result[key],hit)
        self.assertTrue(ops.thresholds(1,81,1000,100,30)["rg80"])
        self.assertFalse(ops.thresholds(1,81,1000,100,30)["subscription85"])
        self.assertTrue(ops.thresholds(900,0,1000,1000,30)["subscription85"])
        self.assertFalse(ops.thresholds(900,0,1000,1000,30)["rg80"])

    def test_budget_and_period(self):
        for override,cap,headroom,expected in ((False,100,25.9,25),(False,2,1,5),(True,50,1,50),(False,29.9,100,29)):
            with self.subTest(override=override,cap=cap,headroom=headroom):
                self.values.update(override_cost=override,pilot_monthly_cap=cap,headroom=headroom)
                start,end,credit,budget=ops.cost_settings("primary",self.now)
                self.assertEqual(budget,expected);self.assertEqual(start.day,1);self.assertEqual(end.month,12)
        self.values["billing_period_start_day"]=28
        start,end,*_=ops.cost_settings("primary",self.now.replace(day=1,month=1))
        self.assertEqual((start.year,start.month,start.day),(2025,12,28))
        self.assertEqual((end.year,end.month,end.day),(2026,1,28))

    def test_queries_and_plane_receipts(self):
        self.rg=95
        with mock.patch.object(ops,"host_initialized",wraps=ops.host_initialized) as initialized:self.guard();self.assertTrue(initialized.called)
        self.assertEqual(self.query.call_count,2);self.project.assert_called_once()
        body=self.query.call_args_list[1].args[1]
        self.assertEqual(body["dataset"]["filter"],{"dimensions":{"name":"ResourceGroupName","operator":"In","values":["rg-example"]}})
        self.assertIn(("deallocate",),self.log)
        for entry in self.log:
            if entry[0]=="write":self.assertEqual((entry[2],entry[3]),("examplebackups",{"identity":"ops"}))

    def test_maintenance_even_at_100_percent(self):
        self.rg=100;self.actual=1000
        self.vm["tags"]["sf-maintenance-until"]=(self.now+timedelta(hours=1)).isoformat()
        self.guard();self.assertNotIn(("deallocate",),self.log)
        self.assertIn("after 20 minutes",self.status_text())

    def test_missing_settings_fail_closed(self):
        for key in ("billing_period_start_day","monthly_credit","pilot_monthly_cap","headroom"):
            with self.subTest(key=key):
                value=self.values.pop(key);self.log.clear()
                self.assertIsNone(self.guard());self.assertIn("cost-forecast",self.alert_kinds())
                self.assertIn("configuration",self.status_text());self.values[key]=value
        for key,value in (("billing_period_start_day",True),("billing_period_start_day",29),("monthly_credit",float("nan")),("headroom",float("inf")),("override_cost","true"),("override_cost",None),("pilot_monthly_cap",0)):
            with self.subTest(key=key,value=value):
                saved=self.values.get(key);self.values[key]=value
                self.assertIsNone(self.guard())
                if saved is None:self.values.pop(key)
                else:self.values[key]=saved

    def test_cost_authz(self):
        for code in (401,403):
            with self.subTest(code=code):
                self.log.clear()
                # The base transport converts each HTTP status to CostAuthz.
                with mock.patch.object(cost,"query",side_effect=cost.CostAuthz(str(code))):self.assertIsNone(self.guard())
                self.assertIn("cost-authz",self.alert_kinds())
        for columns in (("Cost","TotalCost"),("Currency",)):
            with self.subTest(columns=columns):
                with self.assertRaises(ValueError):ops.amount({"properties":{"columns":[{"name":n} for n in columns],"rows":[]}})

    def test_forecast_park_output(self):
        self.forecast=951
        with mock.patch.object(ops,"gate_window_open",return_value=True):self.guard()
        self.assertIn("cost-forecast",self.alert_kinds())
        self.assertIn("park requested",self.status_text())
        self.assertEqual(Path(os.environ["GITHUB_OUTPUT"]).read_text(),"park=false\npark=true\n")
        self.assertIn("park is blocked by merge-gate-missing",self.status_text())
        self.assertFalse(any("dispatches" in str(call) for call in context.github.call_args_list))

    def test_no_park_output_for_safe_failed_or_drill_evaluations(self):
        for case in ("safe", "missing", "authz", "drill"):
            with self.subTest(case=case):
                output=Path(os.environ["GITHUB_OUTPUT"])
                output.write_text("")
                if case=="missing":self.values.pop("billing_period_start_day")
                with mock.patch.object(config,"is_drill",return_value=case=="drill"), mock.patch.object(cost,"query",side_effect=cost.CostAuthz() if case=="authz" else self.query.side_effect):
                    self.guard()
                self.values["billing_period_start_day"]=1
                self.assertEqual(output.read_text(),"park=false\n")

    def test_cost_dispatch_uses_resolved_target(self):
        with mock.patch.dict(os.environ,SF_TARGET="primary"),mock.patch.object(ops,"park_dispatch") as dispatch:
            ops.cost_dispatch()
        dispatch.assert_called_once_with("primary")

    def test_park_dispatch(self):
        with mock.patch.object(context,"github") as github:
            ops.park_dispatch("primary")
            github.assert_called_once_with("/repos/example-org/example-instance/actions/workflows/ph-teardown.yml/dispatches","POST",{"ref":"main","inputs":{"target":"primary","mode":"park","confirm":"rg-example"}})
        for code in (404,422):
            with self.subTest(code=code),mock.patch.object(context,"github",side_effect=urllib.error.HTTPError("http://example.test",code,"fixture",{},None)):
                with self.assertRaises(context.WorkflowError):ops.park_dispatch("primary")
        self.assertIn("cost-forecast",self.alert_kinds())

    def test_drill_skips(self):
        with mock.patch.object(config,"is_drill",return_value=True):self.guard()
        self.query.assert_not_called();azure.vm_show.assert_not_called()
        self.assertIn("drill: cost checks skipped",self.status_text())

    def test_uninitialized_no_backup(self):
        self.vm["timeCreated"]=(self.now-timedelta(minutes=30)).isoformat()
        self.kit["last-backup"]["completed_at"]=(self.now-timedelta(days=1)).isoformat();self.rg=100
        self.guard();self.assertFalse(self.commands());self.assertIn(("deallocate",),self.log)


    def test_r3_park_survives_unrelated_stop_failure(self):
        self.rg=100;self.forecast=951;self.fail_command="backup.sh"
        self.assertIsNotNone(self.guard())
        self.assertIn("park=true",Path(os.environ["GITHUB_OUTPUT"]).read_text())
        self.assertIn("backup-failed",self.alert_kinds())
        self.assertIn("dispatch pending",self.status_text())

    def test_r3_deallocated_threshold_has_no_receipt_or_dead_man(self):
        self.power_state="deallocated";self.rg=100;self.forecast=951
        self.assertIsNotNone(self.guard())
        self.assertNotIn(("deallocate",),self.log)
        self.assertFalse(self.writes)
        self.assertNotIn("dead-man",self.alert_kinds())
        self.assertIn("already deallocated",self.status_text())

    def test_r3_refuse_stop_does_not_raise_dead_man(self):
        self.rg=100;self.sha="b"*40
        self.guard()
        self.assertIn(("deallocate",),self.log)
        self.assertNotIn("dead-man",self.alert_kinds())

    def test_r3_forecast_failure_does_not_disable_actual_stop(self):
        self.rg=100
        with mock.patch.object(cost,"forecast",side_effect=RuntimeError):self.guard()
        self.assertIn(("deallocate",),self.log)
        self.assertIn("cost-forecast",self.alert_kinds())

    def test_r3_forecast_daily_and_unavailable_is_not_zero(self):
        self.guard()
        self.assertEqual(self.project.call_args.args[1]["dataset"]["granularity"],"Daily")
        for props in (dict(response(1)["properties"],rows=[]),dict(response(1)["properties"],nextLink="https://example.test/page")):
            with self.subTest(props=props):
                self.log.clear()
                with mock.patch.object(cost,"forecast",return_value={"properties":props}):self.guard()
                self.assertIn("cost-forecast",self.alert_kinds())
                self.assertFalse(any(v[0]=="resolve" and v[1][0]=="cost-forecast" for v in self.log))


    def test_r3_park_survives_host_and_notification_outages(self):
        self.forecast=951
        with mock.patch.object(azure,"vm_show",side_effect=RuntimeError), mock.patch.object(alerts,"resolve",side_effect=RuntimeError), mock.patch.object(alerts,"open_or_update",side_effect=RuntimeError):
            self.assertIsNotNone(self.guard())
        self.assertIn("park=true",Path(os.environ["GITHUB_OUTPUT"]).read_text())
        self.assertIn("duty failures",self.status_text())

    def test_r3_intentional_stop_does_not_become_observed_or_dead_man(self):
        self.rg=100;self.sha="b"*40
        self.records=[("start-old.json",dict(target="primary",vm_id=RESOURCE,
            started_at=(self.now-timedelta(hours=2)).isoformat()))]
        run=self.guard()
        ops.dead_man(run)
        self.assertNotIn("dead-man",self.alert_kinds())
        self.assertFalse(any("stop-observed-" in name for name,_ in self.writes))


    def test_r3_absent_vm_succeeds_without_cost_evaluation(self):
        with mock.patch.object(azure,"vm_show",return_value=None):
            self.assertIsNotNone(self.guard())
        self.query.assert_not_called();self.project.assert_not_called()
        self.assertIn("no VM",self.status_text())


class CostHTTPTests(FakeAPITestCase):
    def test_cost_http_authorization_and_amount_columns(self):
        for code in (401,403):
            with self.subTest(code=code):
                self.respond=lambda *args:(code,{"error":"fixture"})
                with self.assertRaises(cost.CostAuthz):cost._request(os.environ["GITHUB_API_URL"]+"/cost")

    def test_dispatch_http_errors_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            event=Path(directory)/"event.json"
            event.write_text(json.dumps({"repository":{"default_branch":"main"}}))
            with mock.patch.dict(os.environ,GITHUB_EVENT_PATH=str(event)),mock.patch.object(config,"host",return_value={"resource_group_name":"rg-example"}),mock.patch.object(alerts,"open_or_update") as alert:
                self.respond=lambda *args:(204,{})
                ops.park_dispatch("primary")
                method,path,body,_=self.calls[-1]
                self.assertEqual(method,"POST")
                self.assertEqual(path,"/repos/example-org/example-instance/actions/workflows/ph-teardown.yml/dispatches")
                self.assertEqual(body,{"ref":"main","inputs":{"target":"primary","mode":"park","confirm":"rg-example"}})
                for code in (404,422):
                    with self.subTest(code=code):
                        self.respond=lambda *args:(code,{"message":"fixture"})
                        with self.assertRaises(context.WorkflowError):ops.park_dispatch("primary")
                        self.assertEqual(alert.call_args.args[0],"cost-forecast")


    def test_r3_dispatch_notification_403_preserves_outcome(self):
        with tempfile.TemporaryDirectory() as directory:
            event=Path(directory)/"event.json"
            event.write_text(json.dumps({"repository":{"default_branch":"main"}}))
            def respond(method,path,body):
                if "/issues?" in path:return 200,[]
                return (403 if path.endswith("/issues") else 404), {"message":"fixture"}
            self.respond=respond
            with mock.patch.dict(os.environ,GITHUB_EVENT_PATH=str(event)),mock.patch.object(config,"host",return_value={"resource_group_name":"rg-example"}):
                with self.assertRaises(context.WorkflowError) as failure:ops.park_dispatch("primary")
                self.assertEqual(failure.exception.outcome,"park-dispatch-failed")
            self.assertTrue(any(path.endswith("/issues") for _,path,_,_ in self.calls))
