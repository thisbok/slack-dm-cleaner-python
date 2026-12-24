import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qsl

import slack_dm_cleaner as s
import slack_dm_ui as ui

HISTORY = [
    {"ts": "400.0", "user": "ME", "text": "new"},
    {"ts": "300.0", "user": "YOU", "text": "theirs"},
    {"ts": "250.0", "user": "ME", "subtype": "channel_join"},
    {"ts": "100.0", "user": "YOU", "text": "parent", "reply_count": 2},
    {"ts": "50.0", "user": "ME", "text": "old"},
]


class HISTORY_BOX:  # 테스트에서 바꿔 끼울 수 있는 D1의 대화 기록
    D1 = HISTORY


REPLIES = [HISTORY[3], {"ts": "350.0", "user": "ME", "text": "reply"},
           {"ts": "360.0", "user": "YOU", "text": "their reply"}]


class Fake(BaseHTTPRequestHandler):
    deleted, calls, throttled = [], [], False
    broken = {}  # 대화 내용을 조회하면 돌려줄 오류 {대화: 오류 코드}

    def log_message(self, *a):
        pass

    def do_POST(self):
        q = dict(parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
        m = self.path.strip("/")
        Fake.calls.append(m)
        if m == "chat.delete" and not Fake.throttled:
            Fake.throttled = True
            self.send_response(429)
            self.send_header("Retry-After", "0")
            self.end_headers()
            return
        out = {"ok": True}
        if m == "auth.test":
            out.update(user="me", user_id="ME", team="T", team_id="T1")
        elif m == "conversations.list":
            out["channels"] = [{"id": "D1", "is_im": True, "user": "YOU"},
                               {"id": "D2", "is_im": True, "user": "GONE"},
                               {"id": "G1", "is_mpim": True, "name": "mpdm-a--b-1"}]
        elif m == "conversations.info":
            out["channel"] = {"D0000000001": {"id": "D1", "is_im": True, "user": "YOU"}}.get(
                q["channel"], {"id": q["channel"], "is_channel": True, "name": "general"})
        elif m == "users.list":
            out["members"] = [{"id": "GONE", "name": "lee", "deleted": True, "profile": {}}]
        elif m == "users.info":
            if q["user"] == "GONE":
                out["user"] = {"name": "lee", "deleted": True, "profile": {"display_name": "Lee"}}
            else:
                out["user"] = {"name": "you", "profile": {"display_name": "Kim"}}
        elif m == "conversations.history":
            msgs = {"D1": HISTORY_BOX.D1, "D2": [{"ts": "70.0", "user": "ME", "text": "bye"}]}.get(q["channel"], [])
            msgs = [x for x in msgs if float(x["ts"]) < float(q.get("latest", "inf"))]
            half = 2
            out["messages"] = msgs[half:] if q.get("cursor") else msgs[:half]
            if not q.get("cursor") and len(msgs) > half:
                out["response_metadata"] = {"next_cursor": "c"}
        elif m == "conversations.replies":
            out["messages"] = REPLIES
        elif m == "chat.delete":
            Fake.deleted.append((q["channel"], q["ts"]))
        if m == "conversations.history" and q["channel"] in Fake.broken:
            out = {"ok": False, "error": Fake.broken[q["channel"]]}
        if self.headers["Authorization"] == "Bearer xoxp-bad":
            out = {"ok": False, "error": "invalid_auth"}
        body = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("X-OAuth-Scopes", "chat:write,im:read,im:history,mpim:read,mpim:history"
                         + ("" if self.headers["Authorization"] == "Bearer xoxp-few" else ",users:read"))
        self.end_headers()
        self.wfile.write(body)


class CleanerTest(unittest.TestCase):
    def setUp(self):
        Fake.deleted, Fake.calls, Fake.throttled, Fake.broken = [], [], False, {}
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = Path(tmp.name) / "app"
        for name, val in (("COUNTS_FILE", app / "counts.json"), ("SCHEDULE_FILE", app / "schedule.json"),
                          ("LAST_RUN_FILE", app / "last-run.json"), ("API", f"http://127.0.0.1:{srv.server_port}/"),
                          ("load_token", lambda: "xoxp-test"), ("DELETE_INTERVAL", 0)):
            p = mock.patch.object(s, name, val)
            p.start()
            self.addCleanup(p.stop)

    def run_cli(self, *argv):
        args = s.build_parser().parse_args(argv)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return args.fn(args)

    def test_preview_deletes_nothing(self):
        self.run_cli("delete", "--all")
        self.assertEqual(Fake.deleted, [])

    def test_deletes_only_mine_with_replies_and_429(self):
        self.assertEqual(self.run_cli("delete", "--to", "kim", "--execute", "--yes"), 0)
        self.assertEqual(Fake.deleted, [("D1", "50.0"), ("D1", "350.0"), ("D1", "400.0")])
        self.assertTrue(Fake.throttled)

    def test_wrong_confirmation_cancels(self):
        with mock.patch("builtins.input", return_value="y"):
            self.assertEqual(self.run_cli("delete", "--all", "--execute"), 1)
        self.assertEqual(Fake.deleted, [])

    def test_unavailable_conversation_is_skipped(self):
        Fake.broken = {"D2": "channel_not_found"}
        self.assertEqual(self.run_cli("delete", "--all", "--execute", "--yes"), 1)
        self.assertEqual({c for c, _ in Fake.deleted}, {"D1"})
        Fake.broken, Fake.deleted = {"D2": "token_revoked"}, []  # 모든 대화에 해당하는 오류는 멈춘다
        with self.assertRaises(s.SlackError):
            self.run_cli("delete", "--all", "--execute", "--yes")
        self.assertEqual(Fake.deleted, [])

    def test_date_range_includes_new_reply_on_old_thread(self):
        got = s.find_messages(s.Slack("x"), "D1", "ME", after=200, before=380)
        self.assertEqual([m["ts"] for m in got], ["350.0"])

    def test_deactivated_only(self):
        self.assertEqual(self.run_cli("delete", "--deactivated", "--execute", "--yes"), 0)
        self.assertEqual(Fake.deleted, [("D2", "70.0")])

    def test_id_target_skips_full_listing(self):
        self.run_cli("delete", "--to", "D0000000001", "--execute", "--yes")
        self.assertEqual(len(Fake.deleted), 3)
        self.assertNotIn("conversations.list", Fake.calls)

    def test_ordinary_channel_id_is_refused(self):
        with self.assertRaises(SystemExit):
            self.run_cli("delete", "--to", "C0000000001", "--execute", "--yes")
        self.assertEqual(Fake.deleted, [])

    def test_bulk_users_falls_back_for_missing(self):
        with mock.patch.object(s, "BULK_USERS", 1):
            dms = {d["id"]: d for d in s.list_dms(s.Slack("x"))}
        self.assertEqual((dms["D1"]["label"], dms["D2"]["deactivated"]), ("Kim", True))
        self.assertEqual((Fake.calls.count("users.list"), Fake.calls.count("users.info")), (1, 1))

    def test_thread_skipped_only_when_certain(self):
        f = s.may_have_my_reply
        self.assertTrue(f({"reply_count": 2}, "ME", None))
        self.assertTrue(f({"reply_users": ["A"], "reply_users_count": 2}, "ME", None))
        self.assertTrue(f({"reply_users": ["ME"], "reply_users_count": 1}, "ME", None))
        self.assertFalse(f({"reply_users": ["A"], "reply_users_count": 1}, "ME", None))
        self.assertFalse(f({"latest_reply": "10.0"}, "ME", 20))

    def test_unknown_target(self):
        with self.assertRaises(SystemExit):
            self.run_cli("delete", "--to", "nobody", "--execute", "--yes")
        self.assertEqual(Fake.deleted, [])

    # ---- 웹 화면 ----

    def start_ui(self, token="xoxp-test"):
        srv, self.app, url = ui.make_server(token)
        threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.base, self.key = url.split("#")
        self.api("check", {})

    def api(self, path, body=None, **headers):
        req = urllib.request.Request(self.base + "api/" + path, headers={"X-Key": self.key, **headers},
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def finish(self):
        for _ in range(200):
            job = self.api("job")[1]
            if not job["running"]:
                return job
            time.sleep(0.02)
        self.fail("작업이 끝나지 않음")

    def test_ui_scan_and_delete_selected(self):
        self.start_ui()
        self.assertEqual(len(self.api("dms")[1]["dms"]), 3)
        self.assertEqual(self.api("scan", {"ids": ["D1", "D2"]})[0], 200)
        self.assertIsNone(self.finish()["error"])
        self.assertEqual({g["id"]: len(g["msgs"]) for g in self.api("results")[1]}, {"D1": 3, "D2": 1})
        # 남의 메시지가 섞이면 전부 거부
        self.assertEqual(self.api("delete", {"items": [["D1", "50.0"], ["D1", "300.0"]]})[0], 400)
        self.assertEqual(Fake.deleted, [])
        self.assertEqual(self.api("delete", {"items": [["D1", "50.0"]]})[0], 200)
        self.assertEqual(self.finish()["done"], 1)
        self.assertEqual(Fake.deleted, [("D1", "50.0")])
        self.assertEqual({g["id"]: len(g["msgs"]) for g in self.api("results")[1]}, {"D1": 2, "D2": 1})

    def test_ui_cancel_stops_deleting(self):
        self.start_ui()
        self.api("dms")
        self.api("scan", {"ids": ["D1"]})
        self.finish()
        Fake.throttled = True
        with mock.patch.object(s, "DELETE_INTERVAL", 30):
            self.api("delete", {"items": [["D1", "50.0"], ["D1", "350.0"]]})
            while not Fake.deleted:
                time.sleep(0.01)
            self.assertEqual(self.api("scan", {"ids": ["D1"]})[0], 400)  # 동시 작업 불가
            self.api("cancel", {})
            self.assertTrue(self.finish()["cancelled"])
        self.assertEqual(Fake.deleted, [("D1", "50.0")])

    def test_ui_key_setup(self):
        self.start_ui(token=None)
        self.assertEqual(self.api("check", {})[1], {"saved": False})
        self.assertEqual(self.api("dms")[0], 400)
        with mock.patch.object(s, "save_token") as save, mock.patch.object(s, "delete_token") as delete:
            for bad in ("xoxb-bot", "xoxp-a\nxoxp-b", "", 5):
                self.assertEqual(self.api("login", {"token": bad})[0], 400)
            self.assertEqual(self.api("login", {"token": "xoxp-bad"})[0], 502)
            # 확인만 하면 저장하지 않는다
            status, r = self.api("check", {"token": "xoxp-few"})
            self.assertEqual((status, r["saved"], r["missing"]), (200, False, ["users:read"]))
            save.assert_not_called()
            status, r = self.api("login", {"token": " xoxp-good "})
            self.assertEqual((status, r["saved"], r["user"], r["missing"]), (200, True, "me", []))
            self.assertNotIn("xoxp", json.dumps(r))
            save.assert_called_once_with("xoxp-good")
            self.api("dms")
            self.api("scan", {"ids": ["D1"]})
            self.finish()
            self.assertEqual(self.api("logout", {})[1], {"saved": False})
            delete.assert_called_once_with()
        self.assertEqual(self.api("results")[1], [])
        self.assertEqual(self.api("dms")[0], 400)

    def test_ui_key_locked_while_running(self):
        self.start_ui()
        self.api("dms")
        self.api("scan", {"ids": ["D1"]})
        self.finish()
        with mock.patch.object(s, "DELETE_INTERVAL", 30), mock.patch.object(s, "save_token") as save:
            self.api("delete", {"items": [["D1", "50.0"], ["D1", "350.0"]]})
            self.assertEqual(self.api("login", {"token": "xoxp-other"})[0], 400)
            save.assert_not_called()
            self.api("cancel", {})
            self.finish()

    def scan(self, **body):
        self.assertEqual(self.api("scan", body)[0], 200)
        self.assertIsNone(self.finish()["error"])

    def counts(self):
        return {k: v["n"] for k, v in self.api("counts")[1].items()}

    def test_counts_persist_and_merge(self):
        self.start_ui()
        self.api("dms")
        self.scan(ids=["D1", "G1"])
        self.assertEqual(self.counts(), {"D1": 3, "G1": 0})
        self.start_ui()  # 다시 실행
        self.assertEqual(self.counts(), {"D1": 3, "G1": 0})
        self.api("dms")
        # 저장된 개수만으로는 삭제할 수 없다
        self.assertEqual(self.api("delete", {"items": [["D1", "50.0"]]})[0], 400)
        self.scan(ids=["D2"], before="2020-01-01")
        self.assertEqual(self.counts(), {"D1": 3, "G1": 0, "D2": 1})
        self.assertEqual(self.api("counts")[1]["D2"]["before"], "2020-01-01")
        self.api("delete", {"items": [["D2", "70.0"]]})
        self.finish()
        self.start_ui()
        self.assertEqual(self.counts(), {"D1": 3, "G1": 0, "D2": 0})
        self.assertEqual(s.COUNTS_FILE.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("bye", s.COUNTS_FILE.read_text())

    def test_ui_skips_unavailable_conversation(self):
        self.start_ui()
        self.api("dms")
        Fake.broken = {"D2": "channel_not_found"}
        self.scan(ids=["D1", "D2", "G1"])
        job = self.api("job")[1]
        self.assertEqual((job["error"], job["done"]), (None, 3))
        self.assertIn("1개는 건너뛰었습니다", job["warning"])
        self.assertIn("- Lee [channel_not_found]", job["warning"])
        self.assertEqual([r["id"] for r in self.api("results")[1]], ["D1"])
        self.assertEqual(set(self.api("counts")[1]), {"D1", "G1"})  # 모르는 개수를 0으로 적지 않는다

    def test_counts_cleared_or_ignored(self):
        me = {"team_id": "T1", "user_id": "ME"}
        one = {"n": 1, "after": None, "before": None, "at": 1}
        s.save_counts(me, {"D1": one, "D2": one})
        self.assertEqual(s.load_counts({"team_id": "T1", "user_id": "OTHER"}), {})
        self.run_cli("delete", "--to", "kim")  # 미리보기는 영향 없음
        self.assertEqual(set(s.load_counts(me)), {"D1", "D2"})
        self.run_cli("delete", "--to", "kim", "--execute", "--yes")
        self.assertEqual(set(s.load_counts(me)), {"D2"})
        self.start_ui()
        with mock.patch.object(s, "save_token"):
            self.api("login", {"token": "xoxp-new"})
        self.assertFalse(s.COUNTS_FILE.exists())
        self.assertEqual(self.counts(), {})
        s.COUNTS_FILE.write_text("{broken")
        self.assertEqual(s.load_counts(me), {})

    def test_count_save_failure_is_only_a_warning(self):
        self.start_ui()
        self.api("dms")
        with mock.patch.object(s, "save_counts", side_effect=OSError("disk full")):
            self.api("scan", {"ids": ["D1"]})
            job = self.finish()
        self.assertIsNone(job["error"])
        self.assertIn("disk full", job["warning"])
        self.assertEqual(self.counts(), {"D1": 3})

    # ---- 자동 삭제 ----

    ME = {"team_id": "T1", "user_id": "ME"}

    DM = [{"id": "D1", "label": "Kim"}]

    def due(self, dms=None, who=None, **kw):
        """이미 실행 시각이 지난 예약을 만든다."""
        s.save_schedule(who or self.ME, dms or self.DM, 1, "10:00", **kw)
        cfg = s.load_schedule()
        s.write_private(s.SCHEDULE_FILE, {**cfg, "next_at": 1000})

    def test_next_run(self):
        ts = lambda *a: int(s.datetime(*a).timestamp())
        now = ts(2026, 12, 23, 10, 0)  # 수요일
        f = lambda **k: s.next_run({"time": "10:00", "weekday": None, "date": None, **k}, now)
        self.assertEqual(f(repeat="daily"), ts(2026, 12, 24, 10, 0))
        self.assertEqual(f(repeat="daily", time="10:01"), ts(2026, 12, 23, 10, 1))
        self.assertEqual(f(repeat="weekly", weekday=0), ts(2026, 12, 27, 10, 0))
        self.assertEqual(f(repeat="weekly", weekday=3), ts(2026, 12, 30, 10, 0))
        self.assertEqual(f(repeat="once", date="2027-01-05"), ts(2027, 1, 5, 10, 0))

    def test_schedule_from_ui(self):
        self.start_ui()
        self.api("dms")
        good = {"ids": ["D1", "D2"], "days": 90, "time": "04:30", "repeat": "once", "date": "2999-01-05"}
        for bad in ({"ids": []}, {"ids": ["C9"]}, {"ids": None}, {"days": 0}, {"days": "90"}, {"days": True},
                    {"time": "24:00"}, {"time": None}, {"repeat": "x"}, {"repeat": "weekly", "weekday": 7},
                    {"date": None}, {"date": "2999-02-30"}, {"date": "2020-01-01"}):
            self.assertEqual(self.api("schedule", {**good, **bad})[0], 400, bad)
        self.assertFalse(s.SCHEDULE_FILE.exists())
        status, r = self.api("schedule", good)
        self.assertEqual((status, r["last"], r["schedule"]["date"]), (200, None, "2999-01-05"))
        self.assertEqual([d["label"] for d in r["schedule"]["dms"]], ["Kim", "Lee"])
        self.app.tick()  # 아직 시각 전
        self.assertFalse(self.finish()["running"])
        self.assertEqual(Fake.deleted, [])
        self.assertIsNone(self.api("schedule/off", {})[1]["schedule"])

    def test_schedule_deletes_only_targets_and_old(self):
        self.start_ui()
        self.api("dms")
        self.app.tick()  # 예약 없음
        self.scan(ids=["D1", "D2"])
        self.due()
        with mock.patch.object(s.time, "time", return_value=86400 + 380):  # 380초 이전 메시지만 대상
            self.app.tick()
            job = self.finish()
        self.assertEqual((job["kind"], job["done"], job["error"]), ("auto", 2, None))
        self.assertEqual(Fake.deleted, [("D1", "50.0"), ("D1", "350.0")])
        self.assertEqual(self.counts(), {"D2": 1})
        self.assertEqual({g["id"]: len(g["msgs"]) for g in self.api("results")[1]}, {"D1": 1, "D2": 1})
        self.assertEqual(s.load_last_run()["deleted"], 2)
        self.assertGreater(s.load_schedule()["next_at"], 86400)

    def test_schedule_by_message_date(self):
        self.start_ui()
        self.api("dms")
        good = {"ids": ["D1"], "days": None, "time": "10:00", "repeat": "once", "date": "2999-01-05",
                "after": "2026-01-01", "before": "2026-06-30"}
        for bad in ({"before": None}, {"before": ""}, {"before": "2025-12-31"}, {"before": "2026-02-30"},
                    {"after": "x"}, {"after": 1}):
            self.assertEqual(self.api("schedule", {**good, **bad})[0], 400, bad)
        self.assertFalse(s.SCHEDULE_FILE.exists())
        r = self.api("schedule", good)[1]["schedule"]
        self.assertEqual((r["days"], r["after"], r["before"]), (None, "2026-01-01", "2026-06-30"))
        self.assertEqual(self.api("schedule", {**good, "after": None})[0], 200)
        # 시작일 0시부터 종료일 24시 직전까지만 삭제
        lo, hi = (s.datetime(2026, 1, 1).timestamp(), s.datetime(2026, 7, 1).timestamp())
        msgs = [{"ts": f"{x:.6f}", "user": "ME", "text": "m"} for x in (hi, hi - 1, lo, lo - 1)]
        self.api("schedule", good)
        s.write_private(s.SCHEDULE_FILE, {**s.load_schedule(), "next_at": 1000})
        with mock.patch.object(HISTORY_BOX, "D1", msgs):
            self.app.tick()
            self.finish()
        self.assertEqual(Fake.deleted, [("D1", f"{lo:.6f}"), ("D1", f"{hi - 1:.6f}")])

    def test_schedule_file_from_previous_version(self):
        s.save_schedule(self.ME, self.DM, 90, "10:00")
        cfg = s.load_schedule()
        del cfg["after"], cfg["before"]
        s.write_private(s.SCHEDULE_FILE, cfg)
        self.assertEqual(s.message_range(s.load_schedule(), 90 * 86400), (None, 0))

    def test_schedule_once_runs_once(self):
        self.start_ui()
        self.due(repeat="once", date="2999-01-01")
        self.app.tick()
        self.finish()
        self.assertIsNone(s.load_schedule()["next_at"])
        n = len(Fake.deleted)
        self.assertEqual(n, 3)
        self.app.tick()
        self.finish()
        self.assertEqual(len(Fake.deleted), n)

    def test_schedule_errors_are_recorded(self):
        self.start_ui()
        self.due(who={"team_id": "T1", "user_id": "OTHER"})
        self.app.tick()
        self.assertIn("계정", self.finish()["error"])
        self.assertEqual(Fake.deleted, [])
        real = s.find_messages

        def find(slack, channel, *a):
            if channel == "BAD":
                raise s.SlackError("conversations.history", "channel_not_found")
            return real(slack, channel, *a)

        self.due([{"id": "BAD", "label": "x"}, {"id": "D2", "label": "Lee"}])
        with mock.patch.object(s, "find_messages", find):
            self.app.tick()
            self.finish()
        self.assertEqual(Fake.deleted, [("D2", "70.0")])  # 한 대화의 오류가 나머지를 막지 않는다
        self.assertIn("channel_not_found", s.load_last_run()["errors"][0])
        s.SCHEDULE_FILE.write_text("{}")
        with self.assertRaises(s.ScheduleError):
            self.app.tick()

    def test_schedule_interrupted(self):
        self.start_ui()
        Fake.throttled = True
        for closing in (True, False):
            Fake.deleted = []
            self.due()
            with mock.patch.object(s, "DELETE_INTERVAL", 30):
                self.app.tick()
                while not Fake.deleted:
                    time.sleep(0.01)
                if closing:
                    self.app.closing.set()
                self.app.cancel()
                self.finish()
            self.app.closing.clear()
            # 프로그램 종료면 다음에 이어서, 사용자가 중지했으면 다음 주기에
            self.assertEqual(s.load_schedule()["next_at"] == 1000, closing)

    def test_schedule_follows_account(self):
        self.start_ui()
        with mock.patch.object(s, "save_token"), mock.patch.object(s, "delete_token"):
            s.save_schedule(self.ME, self.DM, 90, "10:00")
            self.api("login", {"token": "xoxp-rotated"})  # 같은 계정이면 유지
            self.assertTrue(s.SCHEDULE_FILE.exists())
            self.api("logout", {})
            self.assertFalse(s.SCHEDULE_FILE.exists())
            s.save_schedule({"team_id": "T1", "user_id": "OTHER"}, self.DM, 90, "10:00")
            self.api("login", {"token": "xoxp-new"})
            self.assertFalse(s.SCHEDULE_FILE.exists())

    def test_ui_rejects_foreign_requests(self):
        self.start_ui()
        self.assertEqual(self.api("dms", **{"X-Key": "wrong"})[0], 403)
        self.assertEqual(self.api("dms", Host="evil.example")[0], 403)


if __name__ == "__main__":
    unittest.main()
