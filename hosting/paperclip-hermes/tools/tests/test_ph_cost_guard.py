"""Authoritative cost queries and fail-closed configuration/authorization."""

from datetime import timedelta
import email.message
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error
import urllib.response

import cost_fixture
from test_ph_ops import Fixture, RESOURCE
from test_sfwf_config import FakeAPITestCase
from sfwf import alerts, azure, config, context, cost, deploy, ops, restore


REAL_RESOLVE = ops.Notifications.resolve


def response(value):
    return {"properties":{"columns":[{"name":"Currency"},{"name":"PreTaxCost"}],"rows":[["GBP",value]]}}


class CostTests(Fixture,unittest.TestCase):
    def setUp(self):
        self.setup_fixture()
        self.actual=1;self.rg=1;self.forecast=1
        self.query=self.patch(mock.patch.object(cost,"query",side_effect=lambda t,b:response(self.rg if "filter" in b["dataset"] else self.actual)))
        self.project=self.patch(mock.patch.object(cost,"forecast",side_effect=lambda t,b:cost_fixture.forecast(b,self.forecast)))

    def guard(self):
        try:return ops.cost_guard("primary",sleep=self.sleep)
        except context.WorkflowError as exc:
            self.assertEqual(exc.outcome,"ops-failed");return None

    def reversible(self):
        """The guard asks for a park only when this release can bring a parked host back into service."""
        self.patch(mock.patch.object(restore,"STAGED_FETCH",True))
        self.patch(mock.patch.object(deploy,"REAUTHORIZE_RESTORED",True))

    def output(self):
        return Path(os.environ["GITHUB_OUTPUT"]).read_text()

    def forecast_text(self):
        return next(v[1][4] for v in self.log if v[0]=="alert" and v[1][0]=="cost-forecast")

    def test_a_fenced_target_is_green_without_a_cost_check(self):
        self.forecast=951
        with mock.patch.object(config,"target",return_value={"status":"fenced"}):self.assertIsNotNone(self.guard())
        self.query.assert_not_called();self.assertNotIn(("deallocate",),self.log);self.assertFalse(self.alert_kinds())
        self.assertEqual(self.output(),"park=false\n");self.assertIn("fenced: cost checks skipped",self.status_text())

    def test_forecast_stops_the_vm_while_a_park_cannot_be_undone(self):
        self.forecast=950
        self.assertIsNotNone(self.guard())  # Exactly 95 % is not above it.
        self.assertNotIn(("deallocate",),self.log);self.assertNotIn("cost-forecast",self.alert_kinds())
        self.forecast=951;self.log.clear()
        self.assertIsNotNone(self.guard())
        self.assertTrue(any(v[1][:3]==["backup.sh","--reason","pre-stop"] for v in self.commands()))
        self.assertEqual(self.log.count(("deallocate",)),1);self.assertEqual(self.power_state,"deallocated")
        backup=next(v for name,v in self.writes if "/backup-" in name)
        stopped=next(v for name,v in self.writes if "/stop-" in name)
        self.assertTrue(ops.correlate(backup,stopped,15))
        self.assertEqual(self.output(),"park=false\n"*2)
        text=self.forecast_text()
        for part in ("951.00","(1000.00)","The VM is stopped","Nothing was deleted","monthly_credit in config/instance.tfvars.json",
                     "the next ph-ops run stops it again","Do not run ph-teardown mode=park"):self.assertIn(part,text)
        self.assertNotIn("park requested",self.status_text())
        self.assertFalse(any(v[0]=="resolve" and v[1][0]=="cost-forecast" for v in self.log[self.log.index(("deallocate",)):]))

    def test_a_park_needs_both_flags(self):
        # With one flag a parked host still cannot serve again: no restore, or a restored VM that every workflow refuses.
        for fetch,reauthorize in ((False,False),(True,False),(False,True),(True,True)):
            with self.subTest(fetch=fetch,reauthorize=reauthorize):
                self.forecast=951;self.power_state="running";self.log.clear();self.writes.clear()
                Path(os.environ["GITHUB_OUTPUT"]).write_text("")
                with mock.patch.object(restore,"STAGED_FETCH",fetch),mock.patch.object(deploy,"REAUTHORIZE_RESTORED",reauthorize):
                    self.assertIsNotNone(self.guard())
                park=fetch and reauthorize
                self.assertEqual(self.output(),"park=false\n"+"park=true\n"*park)
                self.assertEqual(self.log.count(("deallocate",)),int(not park))
                self.assertEqual("park requested" in self.forecast_text(),park)

    def test_an_answer_with_only_the_cost_so_far_is_not_a_low_forecast(self):
        def answer(*rows):
            return {"properties":{"columns":[{"name":n} for n in ("PreTaxCost","UsageDate","CostStatus","Currency")],
                                  "rows":[[value,20261101,status,"GBP"] for value,status in rows]}}
        for rows,failed,stopped in ((((10,"Actual"),),True,False),(((10,"Actual"),(5,"Forecast")),False,False),
                                    (((951,"Actual"),),False,True),(((900,"Actual"),(51,"Forecast")),False,True)):
            with self.subTest(rows=rows):
                self.power_state="running";self.log.clear();self.writes.clear()
                with mock.patch.object(cost,"forecast",return_value=answer(*rows)):
                    self.assertEqual(self.guard() is None,failed)
                self.assertEqual("cost-forecast" in self.alert_kinds(),failed or stopped)
                self.assertEqual(("deallocate",) in self.log,stopped)
                resolved=any(v[0]=="resolve" and v[1]==("cost-forecast","primary","ops") for v in self.log)
                self.assertEqual(resolved,not failed and not stopped)

    def test_forecast_stop_waits_for_maintenance_and_survives_an_alert_outage(self):
        self.forecast=951
        with mock.patch.dict(self.vm["tags"],{"sf-maintenance-until":(self.now+timedelta(hours=1)).isoformat()}):
            self.assertIsNone(self.guard())  # A deploy or restore left this lease: 20 minutes, then the stop is skipped.
        self.assertNotIn(("deallocate",),self.log);self.assertIn("stop-outstanding",self.alert_kinds())
        self.log.clear()
        with mock.patch.object(alerts,"open_or_update",side_effect=RuntimeError),mock.patch.object(alerts,"resolve",side_effect=RuntimeError):
            self.assertIsNone(self.guard())
        self.assertIn(("deallocate",),self.log);self.assertEqual(self.output(),"park=false\n"*2)

    def test_forecast_alert_for_a_vm_that_is_already_off(self):
        self.forecast=951;self.power_state="deallocated"
        self.assertIsNotNone(self.guard())
        self.assertNotIn(("deallocate",),self.log);self.assertFalse(self.writes)
        self.assertIn("The VM is stopped",self.forecast_text());self.assertEqual(self.output(),"park=false\n")

    def test_forecast_stop_survives_a_failed_backup(self):
        self.forecast=951;self.fail_command="backup.sh"
        self.assertIsNone(self.guard())
        self.assertIn("backup-failed",self.alert_kinds());self.assertIn(("deallocate",),self.log)
        self.assertIn("The VM is stopped",self.forecast_text())

    def test_forecast_and_threshold_stop_once(self):
        self.rg=100;self.forecast=951
        self.assertIsNotNone(self.guard())
        self.assertEqual(self.log.count(("deallocate",)),1);self.assertEqual(self.output(),"park=false\n")
        self.assertIn("The VM is stopped",self.forecast_text())

    def test_forecast_alert_when_the_stop_is_not_confirmed(self):
        for case in ("running","unreadable"):
            with self.subTest(case=case):
                self.forecast=951;self.log.clear();self.writes.clear()
                with (mock.patch.object(azure,"deallocate",side_effect=RuntimeError) if case=="running" else
                      mock.patch.object(azure,"vm_show",side_effect=RuntimeError)):
                    self.assertIsNone(self.guard())
                self.assertIn("NOT confirmed stopped",self.forecast_text())
                self.assertIn("ph-power with action=stop",self.forecast_text())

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
        self.reversible();self.forecast=951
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
        self.reversible();self.rg=100;self.forecast=951;self.fail_command="backup.sh"
        self.assertIsNotNone(self.guard())
        self.assertIn("park=true",Path(os.environ["GITHUB_OUTPUT"]).read_text())
        self.assertIn("backup-failed",self.alert_kinds())
        self.assertIn("dispatch pending",self.status_text())

    def test_r3_deallocated_threshold_has_no_receipt_or_dead_man(self):
        self.reversible();self.power_state="deallocated";self.rg=100;self.forecast=951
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
        self.reversible();self.forecast=951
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

    def test_a_target_without_a_vm_closes_its_cost_alerts(self):
        def issue(number,kind,key,target="primary"):
            return dict(number=number,state="open",user={"login":"github-actions[bot]"},body=alerts._marker(kind,target,key)+"\ntext")
        for name,vm,closed in (("no VM",dict(return_value=None),[1,2,3,4]),("the VM cannot be read",dict(side_effect=RuntimeError),[])):
            issues=[issue(1,"cost-forecast","ops"),issue(2,"cost-forecast","ph-ops"),issue(3,"cost-authz","ops"),
                    issue(4,"cost-authz","ph-ops"),issue(5,"cost-forecast","ops","other"),issue(6,"dead-man","runtime")]
            with (self.subTest(name),mock.patch.object(ops.Notifications,"resolve",REAL_RESOLVE),mock.patch.object(azure,"vm_show",**vm),
                  mock.patch.object(cost,"query",side_effect=RuntimeError),
                  mock.patch.object(alerts,"_issues",return_value=issues),mock.patch.object(alerts,"_patch") as patch):
                self.guard()
                self.assertEqual(sorted(call.args[0] for call in patch.call_args_list),closed)
                for call in patch.call_args_list:
                    self.assertEqual(call.args[1]["state"],"closed")
                    self.assertIn("Closed: this target has no VM",call.args[1]["body"])


class BusyTests(Fixture,unittest.TestCase):
    """HTTP 429 through the real transport: the run asks again, and a 429 that stays is never a run within the budget."""

    def setUp(self):
        self.setup_fixture()
        self.actual=self.rg=1;self.busy={};self.requests=[];self.waited=[]
        self.patch(mock.patch.object(config,"host",return_value={"resource_group_name":"rg-example","subscription_id":"fixture-subscription"}))
        self.patch(mock.patch.object(azure,"az",return_value={"accessToken":"fixture"}))
        self.patch(mock.patch.object(cost,"forecast",side_effect=lambda t,b:cost._management(t,"forecast",b)))
        self.patch(mock.patch.object(cost.urllib.request.OpenerDirector,"open",lambda _,request,timeout:self.answer(request)))
        self.patch(mock.patch.object(cost,"waits",getattr(cost,"waits",None),create=True))  # each Run sets its own
        self.patch(mock.patch("sys.stderr",io.StringIO()))

    def answer(self,request):
        body=json.loads(request.data)
        kind="forecast" if "/forecast?" in request.full_url else "rg" if "filter" in body["dataset"] else "subscription"
        self.requests.append(kind)
        if self.busy.get(kind,0):
            self.busy[kind]-=1
            headers=email.message.Message();headers["x-ms-ratelimit-microsoft.costmanagement-entity-retry-after"]="20"
            raise urllib.error.HTTPError(request.full_url,429,"Too Many Requests",headers,io.BytesIO(b"{}"))
        value=cost_fixture.forecast(body,self.forecast) if kind=="forecast" else response(self.rg if kind=="rg" else self.actual)
        return urllib.response.addinfourl(io.BytesIO(json.dumps(value).encode()),email.message.Message(),request.full_url,200)

    def wait(self,seconds):
        self.waited.append(seconds)
        self.now+=timedelta(seconds=seconds)

    def guard(self,**kw):
        self.log.clear();self.writes.clear();self.requests.clear();self.waited.clear();self.power_state="running"
        try:return ops.cost_guard("primary",sleep=self.wait,**kw)
        except context.WorkflowError as exc:
            self.assertEqual(exc.outcome,"ops-failed");return None

    def cleared(self):
        return [v[1] for v in self.log if v[0]=="resolve" and v[1][0]=="cost-forecast"]

    def test_a_busy_api_delays_the_cost_check_and_changes_no_result(self):
        for kind in ("subscription","rg","forecast"):
            for high in (False,True):
                with self.subTest(kind=kind,high=high):
                    self.busy={kind:2};self.rg=100 if high and kind!="forecast" else 1;self.forecast=951 if high and kind=="forecast" else 1
                    self.assertIsNotNone(self.guard())
                    self.assertEqual((self.requests.count(kind),self.waited[:2]),(3,[20,20]))
                    self.assertEqual(("deallocate",) in self.log,high)
                    self.assertEqual("cost-forecast" in self.alert_kinds(),high and kind=="forecast")

    def test_an_api_that_stays_busy_is_never_a_run_within_the_budget(self):
        for kind in ("subscription","rg","forecast"):
            with self.subTest(kind=kind):
                self.busy={kind:99}
                self.assertIsNone(self.guard())  # The run fails.
                self.assertEqual((self.requests.count(kind),self.waited),(7,[20]*6))
                self.assertIn("cost-forecast",self.alert_kinds());self.assertEqual(self.cleared(),[])
                self.assertIn("evaluation failed closed",self.status_text())
                self.assertRegex(self.status_text(),"why the cost (forecast failed|could not be read): HTTP 429")
                self.assertNotIn(("deallocate",),self.log)
                self.assertNotIn("park=true",Path(os.environ["GITHUB_OUTPUT"]).read_text())

    def test_a_forecast_that_stays_busy_does_not_stop_the_threshold_from_stopping_the_vm(self):
        self.busy={"forecast":99};self.rg=100
        self.assertIsNone(self.guard())
        self.assertIn(("deallocate",),self.log);self.assertIn("cost-forecast",self.alert_kinds())

    def test_one_run_waits_two_minutes_for_all_its_requests_and_the_next_run_starts_again(self):
        self.busy={"subscription":3,"rg":3,"forecast":1}
        self.assertIsNone(self.guard());self.assertEqual(self.waited,[20]*6)
        self.busy={"subscription":3,"rg":3}
        self.assertIsNotNone(self.guard());self.assertEqual(self.waited,[20]*6)

    def test_the_known_deadline_of_the_run_ends_the_waits(self):
        self.busy={"subscription":99}
        self.assertIsNone(self.guard(deadline=self.now+timedelta(seconds=50)))
        self.assertEqual(self.waited,[20,20]);self.assertIn("cost-forecast",self.alert_kinds())

    def test_ops_reports_a_forecast_that_stays_busy(self):
        self.busy={"forecast":99};self.power_state="running"
        with self.assertRaises(context.WorkflowError):ops.ops("primary",sleep=self.wait)
        self.assertEqual(self.waited,[20]*6);self.assertIn("cost-forecast",self.alert_kinds());self.assertEqual(self.cleared(),[])
        self.assertIn("why the cost forecast failed: HTTP 429",self.status_text())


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
