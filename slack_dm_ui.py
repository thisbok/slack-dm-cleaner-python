"""slack_dm_cleaner의 로컬 웹 화면. 127.0.0.1에서만 열리고 실행마다 새 접속 키를 쓴다."""
import json
import re
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import slack_dm_cleaner as core

PAGE = Path(__file__).resolve().parent / "ui.html"
CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class BadRequest(Exception):
    pass


class App:
    def __init__(self, token, who):
        self.token, self.who = token, who
        self.lock = threading.Lock()
        self.dms_lock = threading.Lock()
        self.dms = None
        self.results = {}  # 채널 ID -> {"dm": dm, "msgs": {ts: 메시지}}
        self.counts = None  # 채널 ID -> 마지막으로 조회한 개수
        self.slack = None
        self.closing = threading.Event()
        self.job = {"kind": None, "running": False}

    def check(self, token=None):
        """입력한 키(저장하지 않음) 또는 저장된 키의 연결을 확인한다. 키 자체는 돌려주지 않는다."""
        if token is not None and not isinstance(token, str):
            raise BadRequest("잘못된 요청입니다.")
        target = (token or "").strip() or self.token
        if not target:
            return {"saved": False}
        who = core.check_token(target)
        if target == self.token:
            self.who = who
            if self.counts is None:
                self.counts = core.load_counts(who)
        return {"saved": self.token is not None, "user": who["user"], "team": who["team"],
                "missing": who["missing"]}

    def login(self, token):
        if not isinstance(token, str) or not token.strip():
            raise BadRequest("키를 입력하세요.")
        token = token.strip()
        who = core.check_token(token)
        self._switch(token, who, lambda: core.save_token(token))
        return self.check()

    def logout(self):
        self._switch(None, None, core.delete_token)
        return {"saved": False}

    def _switch(self, token, who, store):
        with self.dms_lock, self.lock:
            if self.job["running"]:
                raise BadRequest("작업이 끝난 뒤에 키를 바꾸세요.")
            store()
            core.account_changed(who)
            self.counts = None
            # 이전 계정의 목록과 조회 결과를 새 키로 다루지 않도록 비운다
            self.token, self.who, self.dms, self.results = token, who, None, {}
            self.job = {"kind": None, "running": False}

    def get_dms(self, refresh=False):
        with self.dms_lock:
            if not self.token:
                raise BadRequest("먼저 설정에서 Slack 키를 입력하세요.")
            if self.dms is None or refresh:
                self.dms = {d["id"]: d for d in core.list_dms(core.Slack(self.token))}
            return [{k: d[k] for k in ("id", "label", "kind", "deactivated")}
                    for d in self.dms.values()]

    def start(self, kind, total, work):
        with self.lock:
            if self.job["running"]:
                raise BadRequest("다른 작업이 진행 중입니다.")
            self.slack = core.Slack(self.token)
            self.job = job = {"kind": kind, "running": True, "done": 0, "total": total,
                              "failed": [], "cancelled": False, "error": None, "warning": None}
        threading.Thread(target=self._run, args=(job, self.slack, work), daemon=True).start()

    @staticmethod
    def _run(job, slack, work):
        try:
            work(job, slack)
        except core.Cancelled:
            job["cancelled"] = True
        except Exception as e:
            job["error"] = str(e) or type(e).__name__
        finally:
            job["running"] = False

    def get_schedule(self):
        cfg = core.load_schedule()
        return {"schedule": cfg, "last": core.load_last_run() if cfg else None,
                "running": self.job["running"]}

    def tick(self):
        """예약 시각이 지났으면 실행한다. 프로그램이 꺼져 있던 동안 지난 예약도 여기서 1회 실행된다."""
        cfg = core.load_schedule()
        if not cfg or cfg["next_at"] is None or time.time() < cfg["next_at"]:
            return
        result = {"at": int(time.time()), "deleted": 0, "failed": 0, "errors": []}

        def found(d, msgs):
            job = self.job
            job["total"] += len(msgs)
            if msgs and self.counts:
                self.counts = {k: v for k, v in self.counts.items() if k != d["id"]}

        def done(d, m, error):
            self.job["done"] += 1
            if error:
                self.job["failed"].append({"label": d["label"], "text": m.get("text", "")[:80],
                                           "error": error.code})
            elif d["id"] in self.results:
                self.results[d["id"]]["msgs"].pop(m["ts"], None)

        def work(job, slack):
            try:
                if not self.token:
                    raise core.ScheduleError("키체인에서 Slack 키를 읽지 못했습니다.")
                core.run_schedule(slack, cfg, result, found, done)
            except core.Cancelled:
                if self.closing.is_set():
                    raise  # 프로그램 종료로 끊긴 것은 다음에 켤 때 이어서 실행
                result["errors"].append("사용자가 중지했습니다.")
                core.finish_schedule(cfg, result)
                raise
            except Exception as e:
                result["errors"].append(str(e) or type(e).__name__)
            core.finish_schedule(cfg, result)
            job["error"] = "\n".join(result["errors"]) or None

        try:
            self.start("auto", 0, work)
        except BadRequest:
            pass  # 다른 작업이 끝난 뒤 다음 확인 때 실행

    def run_scheduler(self):
        while not self.closing.wait(5):
            try:
                self.tick()
            except (core.ScheduleError, OSError) as e:
                print(f"자동 삭제 오류: {e}")
                self.closing.wait(60)

    def set_schedule(self, ids, days, at, repeat, weekday, date, after, before):
        if not self.who:
            raise BadRequest("먼저 설정에서 연결을 확인하세요.")
        try:
            dms = [self.dms[i] for i in dict.fromkeys(ids)]
        except (KeyError, TypeError):
            raise BadRequest("알 수 없는 대화입니다. 목록을 새로고침하세요.")
        if not dms:
            raise BadRequest("자동 삭제할 대화를 선택하세요.")
        if days is None:
            is_date = lambda v: isinstance(v, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", v)
            if not is_date(before) or not (after is None or is_date(after)):
                raise BadRequest("삭제할 메시지의 날짜를 지정하세요.")
        elif type(days) is not int or not 1 <= days <= 3650:
            raise BadRequest("보관 기간은 1일에서 3650일 사이여야 합니다.")
        if not isinstance(at, str) or not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", at):
            raise BadRequest("실행 시각이 잘못되었습니다.")
        if repeat not in ("once", "daily", "weekly"):
            raise BadRequest("주기가 잘못되었습니다.")
        if repeat == "weekly" and (type(weekday) is not int or not 0 <= weekday <= 6):
            raise BadRequest("요일이 잘못되었습니다.")
        if repeat == "once" and not (isinstance(date, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date)):
            raise BadRequest("실행할 날짜를 지정하세요.")
        core.save_schedule(self.who, dms, days, at, repeat, weekday if repeat == "weekly" else None,
                           date if repeat == "once" else None,
                           *((after, before) if days is None else (None, None)))
        return self.get_schedule()

    def schedule_off(self):
        core.remove_schedule()
        if self.job["running"] and self.job["kind"] == "auto":
            self.cancel()
        return self.get_schedule()

    def _save_counts(self, job):
        try:
            core.save_counts(self.who, self.counts)
        except OSError as e:
            job["warning"] = f"대화별 개수를 파일에 저장하지 못했습니다: {e}"

    def start_scan(self, ids, after, before):
        if not self.who:
            raise BadRequest("먼저 설정에서 연결을 확인하세요.")
        try:
            dms = [self.dms[i] for i in ids]
        except (KeyError, TypeError):
            raise BadRequest("알 수 없는 대화입니다. 목록을 새로고침하세요.")
        if not dms:
            raise BadRequest("대화를 선택하세요.")
        try:
            lo, hi = core.date_range(after, before)
        except TypeError:
            raise BadRequest("날짜 형식이 잘못되었습니다.")

        def work(job, slack):
            self.results = {}
            found, skipped = {}, {}
            for d, msgs in core.scan(slack, dms, self.who["user_id"], lo, hi):
                if isinstance(msgs, core.SlackError):
                    skipped[d["id"]] = f"- {d['label']} [{msgs.code}]"
                elif msgs:
                    found[d["id"]] = {"dm": d, "msgs": {m["ts"]: m for m in msgs}}
                job["done"] += 1
            self.results = found
            now = int(time.time())
            self.counts = {**self.counts, **{
                d["id"]: {"n": len(found[d["id"]]["msgs"]) if d["id"] in found else 0,
                          "after": after or None, "before": before or None, "at": now}
                for d in dms if d["id"] not in skipped}}  # 열 수 없는 대화는 개수를 알 수 없다
            self._save_counts(job)
            if skipped:
                lines = [f"Slack에서 열 수 없는 대화 {len(skipped)}개는 건너뛰었습니다:", *skipped.values()]
                job["warning"] = "\n".join(([job["warning"]] if job["warning"] else []) + lines)

        self.start("scan", len(dms), work)

    def start_delete(self, items):
        # 직전 조회에서 확인된 내 메시지만 삭제할 수 있다
        try:
            keys = dict.fromkeys((c, ts) for c, ts in items)
            plan = [(self.results[c]["dm"], self.results[c]["msgs"][ts]) for c, ts in keys]
        except (KeyError, TypeError, ValueError):
            raise BadRequest("조회 결과에 없는 메시지입니다. 다시 조회하세요.")
        if not plan:
            raise BadRequest("삭제할 메시지를 선택하세요.")

        def work(job, slack):
            try:
                for d, m, error in core.delete_messages(slack, plan):
                    if error:
                        job["failed"].append({"label": d["label"], "text": m.get("text", "")[:80],
                                              "error": error.code})
                    else:
                        self.results[d["id"]]["msgs"].pop(m["ts"], None)
                        self.counts[d["id"]]["n"] = len(self.results[d["id"]]["msgs"])
                    job["done"] += 1
            finally:
                self._save_counts(job)

        self.start("delete", len(plan), work)

    def get_results(self):
        return [{"id": cid, "label": r["dm"]["label"], "kind": r["dm"]["kind"],
                 "msgs": [{"ts": ts, "text": m.get("text", ""), "files": len(m.get("files") or []),
                           "reply": m.get("thread_ts", ts) != ts}
                          for ts, m in r["msgs"].items()]}
                for cid, r in self.results.items() if r["msgs"]]

    def cancel(self):
        if self.slack:
            self.slack.cancel.set()


def make_server(token, who=None):
    app = App(token, who)
    key = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            for k, v in (("Content-Type", ctype + "; charset=utf-8"),
                         ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
                         ("Content-Security-Policy", CSP), ("X-Content-Type-Options", "nosniff"),
                         ("Referrer-Policy", "no-referrer")):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def handle_request(self, routes):
            # Host 검사는 DNS 리바인딩, 접속 키는 다른 웹사이트와 프로그램의 호출을 막는다
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                return self.reply(403, {"error": "forbidden"})
            if self.command == "GET" and self.path == "/":
                return self.reply(200, PAGE.read_bytes(), "text/html")
            given = self.headers.get("X-Key", "").encode()
            if not secrets.compare_digest(given, key.encode()):
                return self.reply(403, {"error": "접속 키가 없습니다. 터미널에 표시된 주소로 여세요."})
            route = routes.get(self.path)
            if not route:
                return self.reply(404, {"error": "not found"})
            try:
                body = {}
                if self.command == "POST":
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                    if not isinstance(body, dict):
                        raise BadRequest("잘못된 요청입니다.")
                result = route(body)
            except (BadRequest, ValueError) as e:
                return self.reply(400, {"error": str(e)})
            except core.SlackError as e:
                return self.reply(502, {"error": f"Slack 오류 - {e}"})
            except (core.KeychainError, core.ScheduleError) as e:
                return self.reply(500, {"error": str(e)})
            self.reply(200, {} if result is None else result)

        def do_GET(self):
            self.handle_request({
                "/api/dms": lambda _: {"dms": app.get_dms()},
                "/api/job": lambda _: app.job,
                "/api/schedule": lambda _: app.get_schedule(),
                "/api/counts": lambda _: app.counts or {},
                "/api/results": lambda _: app.get_results(),
            })

        def do_POST(self):
            self.handle_request({
                "/api/refresh": lambda _: {"dms": app.get_dms(refresh=True)},
                "/api/check": lambda b: app.check(b.get("token")),
                "/api/login": lambda b: app.login(b.get("token")),
                "/api/logout": lambda _: app.logout(),
                "/api/scan": lambda b: app.start_scan(b.get("ids"), b.get("after"), b.get("before")),
                "/api/delete": lambda b: app.start_delete(b.get("items")),
                "/api/schedule": lambda b: app.set_schedule(b.get("ids"), b.get("days"), b.get("time"),
                                                            b.get("repeat"), b.get("weekday"), b.get("date"),
                                                            b.get("after"), b.get("before")),
                "/api/schedule/off": lambda _: app.schedule_off(),
                "/api/cancel": lambda _: app.cancel(),
            })

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    # 키는 # 뒤에 두어 HTTP 요청에 실리지 않게 한다
    return server, app, f"http://127.0.0.1:{server.server_port}/#{key}"


def serve(token, open_browser=True):
    server, app, url = make_server(token)
    print(f"화면 주소: {url}\n끝내려면 Ctrl+C를 누르세요. 삭제 중에 끝내면 거기서 멈춥니다.")
    threading.Thread(target=app.run_scheduler, daemon=True).start()
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        app.closing.set()
        app.cancel()
        deadline = time.monotonic() + 5  # 삭제한 만큼의 개수가 저장될 때까지 잠시 기다린다
        while app.job["running"] and time.monotonic() < deadline:
            time.sleep(0.05)
        print("\n종료했습니다.")
    finally:
        server.server_close()
