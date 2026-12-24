#!/usr/bin/python3
"""내가 보낸 Slack DM 메시지를 일괄 삭제하는 macOS용 CLI. 표준 라이브러리만 사용."""
import argparse
import getpass
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

API = "https://slack.com/api/"
SERVICE = "slack-dm-cleaner"
ACCOUNT = "user-token"
APP_DIR = Path.home() / "Library/Application Support/slack-dm-cleaner"
COUNTS_FILE = APP_DIR / "counts.json"
SCHEDULE_FILE = APP_DIR / "schedule.json"
LAST_RUN_FILE = APP_DIR / "last-run.json"
DELETE_INTERVAL = 1.2  # chat.delete 한도: 분당 약 50회
WORKERS = 4
BULK_USERS = 50  # DM 상대가 이보다 많으면 users.list로 한꺼번에 조회
DELETABLE_SUBTYPES = {None, "file_share", "thread_broadcast", "me_message"}
FATAL = {"invalid_auth", "not_authed", "token_revoked", "token_expired",
         "account_inactive", "missing_scope", "not_allowed_token_type"}
# 이 대화만 열 수 없고 다른 대화는 계속할 수 있는 오류
UNAVAILABLE = {"channel_not_found", "not_in_channel", "access_denied", "thread_not_found",
               "method_not_supported_for_channel_type"}


REQUIRED_SCOPES = ("chat:write", "im:read", "im:history", "mpim:read", "mpim:history", "users:read")
HINTS = {"invalid_auth": "키가 올바르지 않습니다", "token_revoked": "취소된 키입니다",
         "token_expired": "만료된 키입니다", "account_inactive": "비활성화된 계정의 키입니다"}


class KeychainError(Exception):
    pass


class ScheduleError(Exception):
    pass


class SlackError(Exception):
    def __init__(self, method, code, needed=None):
        self.code = code
        extra = f" (필요한 권한: {needed})" if needed else ""
        hint = f"{HINTS[code]} " if code in HINTS else ""
        super().__init__(f"{hint}[{method}: {code}]{extra}")


class Cancelled(Exception):
    pass


class Slack:
    """여러 스레드에서 함께 쓸 수 있다. cancel을 set하면 대기와 다음 요청이 중단된다."""

    def __init__(self, token):
        self.token = token
        self.cancel = threading.Event()
        self.blocked_until = {}  # 메서드별 429 대기 시각 (모든 스레드가 공유)

    def pause(self, seconds):
        if self.cancel.wait(max(0, seconds)):
            raise Cancelled()

    def call(self, method, **params):
        body = urllib.parse.urlencode(params).encode()
        failures = 0
        while True:
            self.pause(self.blocked_until.get(method, 0) - time.monotonic())
            req = urllib.request.Request(
                API + method, data=body,
                headers={"Authorization": f"Bearer {self.token}"})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = json.load(resp)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    wait = int(e.headers.get("Retry-After", 30)) + 1
                    self.blocked_until[method] = time.monotonic() + wait
                    continue
                if e.code < 500 or failures >= 4:
                    raise SlackError(method, f"http_{e.code}")
            except OSError as e:  # URLError, 타임아웃 포함
                if failures >= 4:
                    raise SlackError(method, f"네트워크 오류: {e}")
            else:
                if data.get("ok"):
                    data["_scopes"] = resp.headers.get("X-OAuth-Scopes")
                    return data
                raise SlackError(method, data.get("error", "unknown"), data.get("needed"))
            failures += 1
            self.pause(2 ** failures)

    def pages(self, method, key, limit=200, **params):
        cursor = ""
        while True:
            data = self.call(method, limit=limit, **params, **({"cursor": cursor} if cursor else {}))
            yield from data.get(key, [])
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return


def parallel(slack, fn, items):
    """items 순서대로 (item, 결과)를 내보낸다. 하나라도 실패하면 나머지를 중단한다."""
    pool = ThreadPoolExecutor(WORKERS)
    try:
        yield from zip(items, pool.map(fn, items))
    except BaseException:
        slack.cancel.set()
        raise
    finally:
        pool.shutdown(cancel_futures=True)


# ---- 토큰 (macOS 키체인) ----

def check_token(token):
    """Slack에 연결해 계정 정보와 부족한 권한을 확인한다. 형식이 틀리면 ValueError."""
    if not re.fullmatch(r"xox[pe][A-Za-z0-9.\-]+", token):
        raise ValueError("사용자 토큰(xoxp-)이 아닙니다. 봇 토큰(xoxb-)으로는 내 DM을 지울 수 없습니다.")
    who = Slack(token).call("auth.test")
    scopes = who["_scopes"]
    granted = {x.strip() for x in scopes.split(",")} if scopes else None
    who["missing"] = [x for x in REQUIRED_SCOPES if granted is not None and x not in granted]
    return who


def save_token(token):
    # 토큰이 프로세스 목록에 보이지 않도록 인자가 아닌 stdin으로 전달
    cmd = f"add-generic-password -U -s {SERVICE} -a {ACCOUNT} -w {token}\n"
    subprocess.run(["/usr/bin/security", "-i"], input=cmd, text=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if load_token() != token:
        raise KeychainError("키체인에 토큰을 저장하지 못했습니다.")


def load_token():
    r = subprocess.run(["/usr/bin/security", "find-generic-password",
                        "-s", SERVICE, "-a", ACCOUNT, "-w"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def delete_token():
    """저장된 토큰이 있어서 지웠으면 True."""
    r = subprocess.run(["/usr/bin/security", "delete-generic-password",
                        "-s", SERVICE, "-a", ACCOUNT], capture_output=True)
    if load_token():
        raise KeychainError("키체인에서 토큰을 삭제하지 못했습니다.")
    return r.returncode == 0


# ---- 대화별 개수 (참고용, 메시지 내용은 저장하지 않음) ----

def account_id(who):
    return f"{who['team_id']}:{who['user_id']}"


def load_counts(who):
    """{채널 ID: {"n", "after", "before", "at"}}. 다른 계정의 파일이거나 읽을 수 없으면 빈 값."""
    try:
        data = json.loads(COUNTS_FILE.read_text(encoding="utf-8"))
        if data["account"] == account_id(who):
            return {str(k): {"n": int(v["n"]), "after": v["after"], "before": v["before"],
                             "at": int(v["at"])} for k, v in data["counts"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return {}


def save_counts(who, counts):
    write_private(COUNTS_FILE, {"account": account_id(who), "counts": counts})


def drop_counts(who, channels):
    """개수가 더는 맞지 않게 된 대화를 저장 목록에서 뺀다."""
    counts = load_counts(who)
    if counts.keys() & channels:
        save_counts(who, {k: v for k, v in counts.items() if k not in channels})


def write_private(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def remove(path):
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def account_changed(who):
    """키를 바꾸거나(who) 지웠을 때(None) 이전 계정의 데이터를 정리한다."""
    remove(COUNTS_FILE)
    cfg = load_schedule()
    if who is None or (cfg and cfg["account"] != account_id(who)):
        remove_schedule()


# ---- 자동 삭제 (ui가 켜져 있는 동안 프로그램이 직접 실행) ----

def load_schedule():
    """저장된 예약 또는 None. next_at이 None이면 한 번 실행하는 예약이 끝난 상태."""
    try:
        cfg = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
        if (not isinstance(cfg["account"], str)
                or not (cfg["next_at"] is None or type(cfg["next_at"]) is int)):
            raise ValueError("잘못된 값")
        [(d["id"], d["label"]) for d in cfg["dms"]]
        next_run(cfg, 0)
        message_range(cfg, 0)
        return cfg
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise ScheduleError(f"자동 삭제 설정을 읽지 못했습니다. 끄고 다시 설정하세요: {e}")


def load_last_run():
    try:
        return json.loads(LAST_RUN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def date_range(after, before):
    """YYYY-MM-DD 날짜(둘 다 그날 포함, None이면 제한 없음)를 [시작, 끝) 시각으로 바꾼다."""
    lo = datetime.strptime(after, "%Y-%m-%d").timestamp() if after else None
    hi = (datetime.strptime(before, "%Y-%m-%d") + timedelta(days=1)).timestamp() if before else None
    if lo is not None and hi is not None and lo >= hi:
        raise ValueError("시작일이 종료일보다 늦습니다.")
    return lo, hi


def message_range(cfg, now):
    """삭제할 메시지의 [시작, 끝) 시각. days가 있으면 N일 지난 것, 없으면 지정한 날짜 범위."""
    if cfg["days"] is not None:
        if type(cfg["days"]) is not int or cfg["days"] < 1:
            raise ValueError("잘못된 보관 기간")
        return None, now - cfg["days"] * 86400
    if not cfg["before"]:  # 끝이 없으면 앞으로 쓸 메시지까지 계속 지워지므로 허용하지 않는다
        raise ValueError("메시지 종료일이 없습니다.")
    return date_range(cfg["after"], cfg["before"])


def next_run(cfg, now):
    """now 이후의 다음 실행 시각. 한 번 실행하는 예약은 지정한 시각 그대로."""
    if cfg["repeat"] == "once":
        return int(datetime.strptime(f"{cfg['date']} {cfg['time']}", "%Y-%m-%d %H:%M").timestamp())
    if cfg["repeat"] not in ("daily", "weekly"):
        raise ValueError("잘못된 주기")
    hour, minute = map(int, cfg["time"].split(":"))
    base = datetime.fromtimestamp(now).replace(hour=hour, minute=minute, second=0, microsecond=0)
    for i in range(9):
        t = base + timedelta(days=i)
        right_day = cfg["repeat"] == "daily" or (t.weekday() + 1) % 7 == cfg["weekday"]  # 0 = 일요일
        if right_day and t.timestamp() > now:
            return int(t.timestamp())
    raise ValueError("잘못된 요일")


def save_schedule(who, dms, days, at, repeat="daily", weekday=None, date=None, after=None, before=None):
    cfg = {"account": account_id(who), "dms": [{"id": d["id"], "label": d["label"]} for d in dms],
           "days": days, "time": at, "repeat": repeat, "weekday": weekday, "date": date,
           "after": after, "before": before}
    message_range(cfg, time.time())
    cfg["next_at"] = next_run(cfg, time.time())
    if cfg["next_at"] <= time.time():
        raise ValueError("이미 지난 날짜와 시각입니다.")
    remove(LAST_RUN_FILE)
    write_private(SCHEDULE_FILE, cfg)


def remove_schedule():
    """켜져 있던 자동 삭제를 껐으면 True."""
    existed = SCHEDULE_FILE.exists()
    remove(SCHEDULE_FILE)
    remove(LAST_RUN_FILE)
    return existed


def finish_schedule(cfg, result):
    """결과를 남기고 다음 실행을 잡는다. 실행 중에 바뀌거나 꺼진 예약은 건드리지 않는다."""
    if load_schedule() == cfg:
        write_private(LAST_RUN_FILE, result)
        write_private(SCHEDULE_FILE, {
            **cfg, "next_at": None if cfg["repeat"] == "once" else next_run(cfg, time.time())})


def run_schedule(slack, cfg, result, on_found, on_done):
    """예약된 대화를 하나씩 조회해 삭제하고 result를 채운다."""
    who = slack.call("auth.test")
    if account_id(who) != cfg["account"]:
        raise ScheduleError("자동 삭제를 설정한 계정과 저장된 키의 계정이 다릅니다.")
    after, before = message_range(cfg, time.time())
    for d in cfg["dms"]:
        try:
            msgs = find_messages(slack, d["id"], who["user_id"], after, before)
        except SlackError as e:
            if e.code in FATAL:
                raise
            result["errors"].append(f"{d['label']}: {e}")  # 나머지 대화는 계속 진행
            continue
        if msgs:
            drop_counts(who, {d["id"]})
        on_found(d, msgs)
        for _, m, error in delete_messages(slack, [(d, m) for m in msgs]):
            result["failed" if error else "deleted"] += 1
            on_done(d, m, error)


# ---- 대화 / 메시지 조회 ----

def fetch_users(slack, ids):
    ids = set(ids)
    users = {}
    if len(ids) > BULK_USERS:
        users = {u["id"]: u for u in slack.pages("users.list", "members", limit=1000)
                 if u["id"] in ids}

    def one(uid):
        try:
            return slack.call("users.info", user=uid)["user"]
        except SlackError as e:
            if e.code in FATAL:
                raise
            return {}

    # users.list에 없는 외부 조직 사용자 등은 개별 조회
    users.update(parallel(slack, one, sorted(ids - users.keys())))
    return users


def describe(slack, channels):
    users = fetch_users(slack, [c["user"] for c in channels if c.get("is_im")])
    dms = []
    for c in channels:
        if c.get("is_im"):
            uid = c["user"]
            u = users.get(uid, {})
            p = u.get("profile", {})
            found = [n for n in (p.get("display_name"), p.get("real_name"), u.get("name")) if n]
            dms.append({"id": c["id"], "label": found[0] if found else uid,
                        "names": {uid, *found}, "kind": "DM",
                        "deactivated": bool(c.get("is_user_deleted") or u.get("deleted"))})
        else:
            name = c.get("name", c["id"])
            dms.append({"id": c["id"], "label": name, "names": {name}, "kind": "그룹DM",
                        "deactivated": False})
    return dms


def list_dms(slack):
    return describe(slack, list(slack.pages("conversations.list", "channels", types="im,mpim")))


def resolve_targets(slack, wanted):
    """ID로 지정한 대상은 전체 목록 조회 없이 바로 찾는다."""
    direct, rest = [], []
    for w in wanted:
        c = {}
        if re.fullmatch(r"[DCG][A-Z0-9]{8,}", w):
            try:
                c = slack.call("conversations.info", channel=w)["channel"]
            except SlackError as e:
                if e.code not in ("channel_not_found", "missing_scope"):
                    raise
        # 일반 채널 ID를 넣어도 삭제 대상이 되지 않도록 DM인지 확인
        if c.get("is_im") or c.get("is_mpim"):
            direct.append(c)
        else:
            rest.append(w)
    chosen = describe(slack, direct)
    if rest:
        chosen += select_dms(list_dms(slack), rest)
    return list({d["id"]: d for d in chosen}.values())


def select_dms(dms, wanted):
    chosen = {}
    for w in wanted:
        key = w.lstrip("@").casefold()
        hits = [d for d in dms
                if d["id"].casefold() == key or key in {n.casefold() for n in d["names"]}]
        if not hits:
            sys.exit(f"'{w}'에 해당하는 DM이 없습니다. list 명령으로 확인하세요.")
        if len(hits) > 1:
            ids = ", ".join(d["id"] for d in hits)
            sys.exit(f"'{w}'에 해당하는 DM이 여러 개입니다. ID로 지정하세요: {ids}")
        chosen[hits[0]["id"]] = hits[0]
    return list(chosen.values())


def may_have_my_reply(parent, me, after):
    """스레드 요약만으로 내 답글이 없다고 확실할 때만 False."""
    if after is not None and parent.get("latest_reply") and float(parent["latest_reply"]) < after:
        return False
    # reply_users는 일부만 올 수 있으므로 전체일 때만 믿는다
    repliers = parent.get("reply_users")
    complete = repliers and len(repliers) == parent.get("reply_users_count")
    return not complete or me in repliers


def find_messages(slack, channel, me, after=None, before=None):
    """기간 내 내가 쓴 메시지를 스레드 답글까지 포함해 오래된 순으로 반환."""
    found = {}

    def consider(m):
        ts = float(m["ts"])
        if (m.get("user") == me and m.get("subtype") in DELETABLE_SUBTYPES
                and (after is None or ts >= after) and (before is None or ts < before)):
            found[m["ts"]] = m

    # 오래된 스레드에 최근 답글이 있을 수 있어 after는 API가 아닌 여기서 거른다
    params = {"latest": f"{before:.6f}"} if before is not None else {}
    for m in slack.pages("conversations.history", "messages", channel=channel, **params):
        consider(m)
        if m.get("reply_count") and may_have_my_reply(m, me, after):
            for r in slack.pages("conversations.replies", "messages", channel=channel, ts=m["ts"]):
                consider(r)
    return [found[k] for k in sorted(found, key=float)]


def scan(slack, dms, me, after=None, before=None):
    """(dm, 메시지 목록)을 내보낸다. 열 수 없는 대화는 목록 대신 SlackError를 내보내고 계속한다."""
    def find(d):
        try:
            return find_messages(slack, d["id"], me, after, before)
        except SlackError as e:
            if e.code not in UNAVAILABLE:
                raise
            return e

    return parallel(slack, find, dms)


def delete_messages(slack, plan):
    """(dm, 메시지) 목록을 삭제하며 하나마다 (dm, 메시지, 오류 또는 None)을 내보낸다."""
    next_at = 0
    for d, m in plan:
        slack.pause(next_at - time.monotonic())
        next_at = time.monotonic() + DELETE_INTERVAL
        error = None
        try:
            slack.call("chat.delete", channel=d["id"], ts=m["ts"])
        except SlackError as e:
            if e.code in FATAL:
                raise
            if e.code != "message_not_found":  # 이미 삭제된 것은 성공으로 본다
                error = e
        yield d, m, error


# ---- 명령 ----

def cmd_login(_args):
    token = getpass.getpass("Slack User OAuth Token (xoxp-...): ").strip()
    try:
        who = check_token(token)
    except ValueError as e:
        sys.exit(str(e))
    save_token(token)
    account_changed(who)
    print(f"로그인 완료: {who['user']} @ {who['team']} (토큰은 키체인에 저장됨)")
    if who["missing"]:
        print("부족한 권한: " + ", ".join(who["missing"]))


def cmd_logout(_args):
    deleted = delete_token()
    account_changed(None)
    print("키체인에서 토큰을 삭제했습니다." if deleted else "저장된 토큰이 없습니다.")


def connect():
    token = load_token()
    if not token:
        sys.exit("먼저 login 명령을 실행하세요.")
    slack = Slack(token)
    return slack, slack.call("auth.test")


def cmd_list(_args):
    slack, _ = connect()
    for d in list_dms(slack):
        mark = "\t(비활성)" if d["deactivated"] else ""
        print(f"{d['id']}\t{d['kind']}\t{d['label']}{mark}")


def cmd_delete(args):
    before, after = args.before, args.after
    if args.older_than is not None:
        before = (datetime.now() - timedelta(days=args.older_than)).timestamp()
    if before is not None and after is not None and after >= before:
        sys.exit("--after는 --before보다 이전이어야 합니다.")

    slack, who = connect()
    print(f"계정: {who['user']} @ {who['team']}")
    if args.to:
        dms = resolve_targets(slack, args.to)
    else:
        dms = list_dms(slack)
    if args.deactivated:
        dms = [d for d in dms if d["deactivated"]]
        print(f"비활성 계정과의 DM: {len(dms)}개")

    plan, skipped = [], 0
    for d, msgs in scan(slack, dms, who["user_id"], after, before):
        if isinstance(msgs, SlackError):
            skipped += 1
            print(f"\n건너뜀 {d['label']} ({d['id']}): Slack에서 열 수 없는 대화입니다. {msgs}", file=sys.stderr)
            continue
        if not msgs:
            continue
        print(f"\n[{d['kind']}] {d['label']} ({d['id']}): {len(msgs)}개")
        for m in msgs if args.verbose else msgs[:3]:
            when = datetime.fromtimestamp(float(m["ts"])).strftime("%Y-%m-%d %H:%M")
            text = " ".join(m.get("text", "").split())[:60] or "(파일/내용 없음)"
            print(f"  {when}  {text}")
        if not args.verbose and len(msgs) > 3:
            print(f"  ... 외 {len(msgs) - 3}개 (-v로 전체 보기)")
        plan += [(d, m) for m in msgs]

    if not plan:
        print("\n삭제할 메시지가 없습니다.")
        return 1 if skipped else 0
    minutes = len(plan) * DELETE_INTERVAL / 60
    print(f"\n총 {len(plan)}개, 삭제에 최소 {minutes:.1f}분")
    if not args.execute:
        print("미리보기입니다. 실제로 삭제하려면 --execute를 붙이세요.")
        return 0
    if not args.yes:
        if input(f"되돌릴 수 없습니다. 계속하려면 개수({len(plan)})를 입력하세요: ").strip() != str(len(plan)):
            print("취소했습니다.")
            return 1

    done, failed = 0, 0
    # 여기서 지우면 ui에 저장된 개수가 맞지 않게 되므로 해당 대화의 개수는 버린다
    drop_counts(who, {d["id"] for d, _ in plan})
    try:
        for d, m, error in delete_messages(slack, plan):
            if error:
                failed += 1
                print(f"\n  실패 {d['label']} {m['ts']}: {error}", file=sys.stderr)
            else:
                done += 1
            print(f"\r진행 {done + failed}/{len(plan)}", end="", flush=True)
    except (SlackError, KeyboardInterrupt):
        print(f"\n{done}개 삭제 후 중단")
        raise
    print(f"\n완료: 삭제 {done}개, 실패 {failed}개" + (f", 건너뛴 대화 {skipped}개" if skipped else ""))
    return 1 if failed or skipped else 0


def cmd_schedule(args):
    if args.off:
        print("자동 삭제를 껐습니다." if remove_schedule() else "자동 삭제가 꺼져 있습니다.")
        return 0
    cfg = load_schedule()
    if not cfg:
        print("자동 삭제가 꺼져 있습니다. ui 화면의 '자동 삭제'에서 켤 수 있습니다.")
        return 0
    if cfg["next_at"]:
        print(f"자동 삭제 적용 중, 다음 실행 {datetime.fromtimestamp(cfg['next_at']):%Y-%m-%d %H:%M} (ui가 켜져 있어야 실행됨)")
    else:
        print("예약한 삭제가 끝났습니다.")
    what = (f"{cfg['days']}일 지난" if cfg["days"] is not None
            else f"{cfg['after'] or '처음'}부터 {cfg['before']}까지 보낸")
    print(f"{what} 내 메시지 삭제, 대상:")
    for d in cfg["dms"]:
        print(f"  {d['id']}\t{d['label']}")
    last = load_last_run()
    if last:
        print(f"마지막 실행 {datetime.fromtimestamp(last['at']):%Y-%m-%d %H:%M}: "
              f"삭제 {last['deleted']}개, 실패 {last['failed']}개")
        for e in last["errors"]:
            print(f"  {e}")
    return 0


def cmd_ui(args):
    import slack_dm_ui
    slack_dm_ui.serve(load_token(), open_browser=not args.no_open)


def day(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").timestamp()
    except ValueError:
        raise argparse.ArgumentTypeError("YYYY-MM-DD 형식이어야 합니다")


def days(s):
    if not s.isdigit():
        raise argparse.ArgumentTypeError("0 이상의 정수여야 합니다")
    return int(s)


def build_parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login", help="토큰을 키체인에 저장").set_defaults(fn=cmd_login)
    sub.add_parser("logout", help="키체인에서 토큰 삭제").set_defaults(fn=cmd_logout)
    sub.add_parser("list", help="DM 목록 보기").set_defaults(fn=cmd_list)
    ui = sub.add_parser("ui", help="브라우저 화면으로 골라서 삭제")
    ui.add_argument("--no-open", action="store_true", help="브라우저를 자동으로 열지 않음")
    ui.set_defaults(fn=cmd_ui)
    sc = sub.add_parser("schedule", help="자동 삭제 상태 보기, 끄기")
    sc.add_argument("--off", action="store_true", help="자동 삭제 끄기")
    sc.set_defaults(fn=cmd_schedule)
    d = sub.add_parser("delete", help="내 메시지 삭제 (기본은 미리보기)")
    target = d.add_mutually_exclusive_group(required=True)
    target.add_argument("--to", action="append", metavar="이름|ID", help="대상 DM (여러 번 지정 가능)")
    target.add_argument("--all", action="store_true", help="모든 DM과 그룹DM")
    target.add_argument("--deactivated", action="store_true",
                        help="비활성화된 계정과의 1:1 DM 전부")
    d.add_argument("--after", type=day, metavar="YYYY-MM-DD", help="이 날짜부터 (포함)")
    end = d.add_mutually_exclusive_group()
    end.add_argument("--before", type=day, metavar="YYYY-MM-DD", help="이 날짜 전까지 (미포함)")
    end.add_argument("--older-than", type=days, metavar="일수", help="N일보다 오래된 것만")
    d.add_argument("--execute", action="store_true", help="실제로 삭제")
    d.add_argument("--yes", action="store_true", help="확인 질문 생략 (자동 실행용)")
    d.add_argument("-v", "--verbose", action="store_true", help="대상 메시지 전부 출력")
    d.set_defaults(fn=cmd_delete)
    return p


def main():
    args = build_parser().parse_args()
    try:
        return args.fn(args)
    except SlackError as e:
        sys.exit(f"Slack 오류 - {e}")
    except (KeychainError, ScheduleError) as e:
        sys.exit(str(e))
    except (KeyboardInterrupt, EOFError):
        sys.exit("\n중단했습니다.")


if __name__ == "__main__":
    sys.exit(main())
