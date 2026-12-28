"""Regression tests for reliability: no real network, push, workflow or state file."""
import datetime as dt
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor as m

def bj(day=18, hour=8, minute=1):
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=m.TZ)

def state(**kw):
    return {"products": {}, "week_log": [], "pending_events": [], "ann_queue": [],
            "upcoming_checked": {}, "edge_month_init": {}, "bootstrap": False, **kw}

def event(pid="1", typ="on_sale", **kw):
    return {"pid": pid, "type": typ, "name": f"演出 {pid}", "vname": "场馆",
            "date_range": "2027-01-15", **kw}

CFG = {"push_weekly_wechat": True, "venues": {k: k in ("ncpa", "bpac", "gtys", "xsd") for k in
                    ("ncpa", "bpac", "taihu", "cnto", "bjyt", "zsyt", "gtys", "clcn", "xsd")}}

class ReliabilityTests(unittest.TestCase):
    def test_alert_only_once_per_failed_source_until_recovery(self):
        s = state()
        with patch.object(m, "push", return_value=True) as send:
            for _ in range(4):
                m.source_failed(s, "gtys", "timeout", bj())
                self.assertFalse(m.send_source_alerts(CFG, s, bj()))
            m.source_failed(s, "gtys", "timeout", bj())
            self.assertTrue(m.send_source_alerts(CFG, s, bj()))
            self.assertIn("国图艺术中心", send.call_args.args[0])
            for _ in range(10):
                m.source_failed(s, "gtys", "timeout", bj(19))
                self.assertFalse(m.send_source_alerts(CFG, s, bj(19)))
            self.assertEqual(send.call_count, 1)
            for _ in range(5):
                m.source_failed(s, "xsd", "502", bj(19))
            self.assertTrue(m.send_source_alerts(CFG, s, bj(19)))
            self.assertIn("朝阳", send.call_args.args[0])
            m.source_succeeded(s, "gtys", bj(20))
            self.assertEqual(s["gtys_fail"], 0)
            for _ in range(5):
                m.source_failed(s, "gtys", "502", bj(20))
            self.assertTrue(m.send_source_alerts(CFG, s, bj(20)))
            self.assertEqual(send.call_count, 3)

    def test_alerts_wait_for_quota_or_failed_transport(self):
        s = state(gtys_fail=5, push_daily={"date":"2026-12-18","count":4})
        with patch.object(m, "push", return_value=True) as send:
            self.assertFalse(m.send_source_alerts(CFG, s, bj()))
            send.assert_not_called()
            self.assertFalse(s["source_alerted"].get("gtys"))
            s["push_daily"]["count"] = 0
            send.return_value = False
            self.assertFalse(m.send_source_alerts(CFG, s, bj()))
            self.assertFalse(s["source_alerted"].get("gtys"))
            self.assertEqual(s["push_daily"]["count"], 0)
            send.return_value = True
            self.assertTrue(m.send_source_alerts(CFG, s, bj()))

    def test_early_warning_does_not_prevent_morning_retry(self):
        s = state(pending_events=[event("1", queued_date="2026-12-17"),
                                  event("2", "new_on_sale", queued_date="2026-12-17"),
                                  event("3", "new_on_sale", queued_date="2026-12-17")],
                  push_daily={"date":"2026-12-17","count":5}, gtys_fail=5)
        with patch.object(m, "push", return_value=True) as send:
            self.assertTrue(m.send_source_alerts(CFG, s, bj(18, 5, 16)))
            self.assertEqual(s["push_daily"]["date"], "2026-12-18")
            self.assertFalse(m.dispatch_events(s, [], bj(18, 5, 16)))
            self.assertTrue(m.dispatch_events(s, [], bj()))
            self.assertEqual(s["pending_events"], [])
            self.assertEqual(s["push_daily"]["count"], 2)
            self.assertEqual(send.call_count, 2)
            self.assertIn("3 场", send.call_args.args[0])
            self.assertFalse(m.dispatch_events(s, [], bj(18, 8, 15)))
            self.assertEqual(send.call_count, 2)

    def test_pending_sale_can_use_last_slot_not_announcements(self):
        s = state(pending_events=[event()],
                  push_daily={"date":"2026-12-18","count":4})
        with patch.object(m, "push", return_value=True) as send:
            self.assertTrue(m.dispatch_events(s, [], bj()))
            self.assertEqual(s["push_daily"]["count"], 5)
            self.assertEqual(s["pending_events"], [])
            send.assert_called_once()
            s["push_daily"]["count"] = 4
            s["pending_events"] = [event("2", "upcoming")]
            self.assertFalse(m.dispatch_events(s, [], bj()))
            self.assertEqual(s["pending_events"][0]["pid"], "2")
            self.assertEqual(s["push_daily"]["count"], 4)

    def test_transport_false_exception_and_retry(self):
        s = state(pending_events=[event(queued_date="2026-12-17")])
        with patch.object(m, "push", side_effect=[False, RuntimeError("timeout"), True]) as send:
            self.assertFalse(m.dispatch_events(s, [], bj()))
            self.assertEqual(s["pending_events"][0]["queued_date"], "2026-12-17")
            self.assertFalse(m.dispatch_events(s, [], bj(18, 8, 16)))
            self.assertEqual(s["push_daily"]["count"], 0)
            self.assertTrue(m.dispatch_events(s, [], bj(18, 8, 31)))
            self.assertEqual(s["pending_events"], [])
            self.assertEqual(s["push_daily"]["count"], 1)
            self.assertEqual(send.call_count, 3)

    def test_stale_preview_and_duplicate_drop(self):
        s = state(products={"1":{"status":m.STATUS_ONSALE}},
                  pending_events=[event("1","upcoming"),event("2"),event("2")])
        with patch.object(m, "push", return_value=True) as send:
            self.assertTrue(m.dispatch_events(s, [], bj()))
            self.assertNotIn("演出 1", send.call_args.args[1])
            self.assertEqual(send.call_args.args[1].count("演出 2"), 1)
            self.assertEqual(s["pending_events"], [])

    def test_announcement_grouping_kept(self):
        s = state()
        with patch.object(m,"push",return_value=True) as send:
            self.assertFalse(m.dispatch_events(s,[event("1","upcoming")],bj(18,9,30)))
            send.assert_not_called()
            self.assertTrue(m.dispatch_events(s,[],bj(18,10,1)))
            send.assert_called_once()

    def test_same_day_sales_retry_when_transport_recovers(self):
        s=state()
        with patch.object(m,"push",side_effect=[False, True]) as send:
            self.assertFalse(m.dispatch_events(s,[event()],bj(18,9,30)))
            self.assertTrue(m.dispatch_events(s,[],bj(18,9,45)))
            self.assertEqual(send.call_count,2)

    def test_report_week_bounds_and_source_health(self):
        today = bj(21,15,3)
        entries = [dict(ts=x,type="on_sale",name=x,vname="场馆",dates="某日")
                   for x in ("2026-12-13 23:59","2026-12-14 00:00",
                             "2026-12-20 23:59","2026-12-21 00:00")]
        s = state(week_log=entries, gtys_fail=6, xsd_init="2026-12-20",
                  products={"past":{"status":m.STATUS_ONSALE,"dates":["2026-12-20"]},
                            "today":{"status":m.STATUS_ONSALE,"dates":["2026-12-21"]},
                            "mixed":{"status":m.STATUS_ONSALE,"dates":["2026-12-20","2026-12-22"]},
                            "future":{"status":m.STATUS_UPCOMING,"dates":["2027-01-01"]},
                            "unknown":{"status":m.STATUS_ONSALE,"dates":[]}})
        report = m.build_weekly_report(CFG,s,today)
        self.assertIn("12-14 ~ 12-20",report)
        self.assertIn("上周共 2 条",report)
        self.assertIn("连续失败 6 次",report)
        self.assertIn("2026-12-20",report)
        self.assertIn("在售 2 个，待开票 1 个",report)
        self.assertNotIn("中山公园音乐堂",report)
        self.assertIn("Actions 总体统计暂不可用",report)

    def test_disabled_weekly_never_uses_wechat_or_budget(self):
        for cfg in ({**CFG, "push_weekly_wechat": False},
                    {k: v for k, v in CFG.items() if k != "push_weekly_wechat"}):
            self.assertFalse(m.DEFAULT_CONFIG["push_weekly_wechat"])
            s = state(push_daily={"date":"2026-12-20","count":4},
                      weekly_pending_period="2026-12-21")
            with patch.object(m,"push",return_value=True) as send, \
                 patch.object(m,"try_send") as try_send, \
                 patch.object(m,"collect_weekly_stats",return_value=None) as stats, \
                 patch("builtins.print") as preview:
                self.assertFalse(m.weekly(cfg,s,bj(21,9,1)))
                stats.assert_not_called()
                self.assertFalse(m.weekly(cfg,s,bj(22,9,1),manual=True))
                send.assert_not_called()
                try_send.assert_not_called()
                self.assertNotIn("weekly_pending_period",s)
                self.assertNotIn("weekly_sent_period",s)
                self.assertEqual(s["push_daily"],{"date":"2026-12-20","count":4})
                stats.assert_called_once()
                self.assertIn("开票监控周报",preview.call_args.args[0])

    def test_production_config_disables_weekly_in_both_entry_points(self):
        self.assertFalse(m.load_config()["push_weekly_wechat"])
        s = state(push_daily={"date":"2026-12-21","count":2})
        with tempfile.TemporaryDirectory() as td, \
             patch.object(m,"STATE_FILE",Path(td)/"state.json"), \
             patch.object(m,"now_bj",return_value=bj(21,9,1)), \
             patch.object(m,"monitor") as poll, \
             patch.object(m,"push") as send, \
             patch.object(m,"collect_weekly_stats",return_value=None), \
             patch("builtins.print"):
            m.save_state(s)
            with patch.object(m.sys,"argv",["monitor.py"]):
                m.main()
            poll.assert_called_once()
            with patch.object(m.sys,"argv",["monitor.py","--weekly"]):
                m.main()
            send.assert_not_called()
            self.assertEqual(m.load_state()["push_daily"],s["push_daily"])
            self.assertNotIn("weekly_sent_period",m.load_state())

    def test_weekly_retry_dedupe_and_reserve(self):
        s=state(push_daily={"date":"2026-12-21","count":4})
        with patch.object(m,"push",side_effect=[False,True]) as send, \
             patch.object(m,"collect_weekly_stats",return_value=None) as stats:
            self.assertFalse(m.weekly(CFG,s,bj(21,8,59)))
            self.assertFalse(m.weekly(CFG,s,bj(21,9,1)))
            send.assert_not_called()
            stats.assert_not_called()
            self.assertEqual(s["weekly_pending_period"],"2026-12-21")
            self.assertFalse(m.weekly(CFG,s,bj(22,9,1)))
            self.assertNotIn("weekly_sent_period",s)
            self.assertTrue(m.weekly(CFG,s,bj(22,9,16)))
            self.assertEqual(s["weekly_sent_period"],"2026-12-21")
            self.assertFalse(m.weekly(CFG,s,bj(23,9,1),manual=True))
            self.assertEqual(send.call_count,2)

    def test_weekly_no_backfill_on_first_saturday(self):
        with patch.object(m,"push",return_value=True) as send:
            self.assertFalse(m.weekly(CFG,state(),bj(26,21,1)))
            send.assert_not_called()

    def test_delayed_weekly_first_run_next_tuesday(self):
        s=state(weekly_first_seen_period="2026-12-21")
        with patch.object(m,"push",return_value=True) as send, \
             patch.object(m,"collect_weekly_stats",return_value=None):
            self.assertTrue(m.weekly(CFG,s,bj(29,9,1)))
            self.assertEqual(s["weekly_sent_period"],"2026-12-28")
            send.assert_called_once()

    def test_stats_use_actual_workflow_and_fail_open(self):
        with patch.dict(os.environ,{"GH_TOKEN":"test"}), \
             patch.object(m.subprocess,"run",side_effect=subprocess.CalledProcessError(1,"gh")) as run:
            self.assertIsNone(m.collect_weekly_stats(*m.week_period(bj(21))))
            self.assertIn("monitor.yml",run.call_args.args[0])
        raw=json.dumps([
            {"createdAt":"2026-12-13T16:00:00Z","status":"completed","conclusion":"success"},
            {"createdAt":"2026-12-20T15:59:59Z","status":"completed","conclusion":"failure"},
            {"createdAt":"2026-12-20T16:00:00Z","status":"completed","conclusion":"success"}])
        with patch.dict(os.environ,{"GH_TOKEN":"test"}), \
             patch.object(m.subprocess,"run",return_value=subprocess.CompletedProcess([],0,raw,"")):
            self.assertEqual(m.collect_weekly_stats(*m.week_period(bj(21))),(2,1))

    def test_main_entry_point_with_no_network(self):
        # normal monitor entry with no new products, healthy stub fetchers, due weekly.
        s=state(edge_month_init={"2027-02":"2026-12-01"})
        cfg={**CFG,"months_ahead":2,"push_upcoming":True}
        with tempfile.TemporaryDirectory() as td, \
             patch.object(m,"STATE_FILE",Path(td)/"state.json"), \
             patch.object(m,"load_config",return_value=cfg), \
             patch.object(m,"now_bj",return_value=bj(21,9,1)), \
             patch.object(m,"collect_products",return_value=({},[])), \
             patch.object(m,"fetch_gtys_products",return_value=[]), \
             patch.object(m,"fetch_xsd_articles",return_value=[]), \
             patch.object(m,"collect_weekly_stats",return_value=None), \
             patch.object(m,"push",return_value=True) as send, \
             patch.object(m.sys,"argv",["monitor.py"]):
            m.save_state(s)
            m.main()
            persisted=m.load_state()
            self.assertEqual(persisted["weekly_sent_period"],"2026-12-21")
            self.assertEqual(persisted["gtys_fail"],0)
            self.assertEqual(send.call_count,1)

if __name__=="__main__":
    unittest.main()
