"""웹 푸시(Web Push / VAPID) — 구독 저장, 알림 설정, 중복 방지 발송, 시작 30분 전 스케줄러.

비밀 키는 환경변수 VAPID_PRIVATE_KEY (없으면 .vapid_private_key 파일)에서만 읽는다. 코드·프론트에는 공개키만 나간다.
"""
import tz_kst  # noqa: F401  (한국 시각 고정 — 가장 먼저)
import base64, json, os, sqlite3, threading, time, urllib.parse
from typing import Optional
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid
from pywebpush import webpush, WebPushException

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "suplay.db")

KINDS = ("confirmed", "cancelled", "reminder", "approved", "message", "manner", "vote", "community", "friend")
REMIND_MIN = 30
# 구독 endpoint 는 사용자가 보내는 값이라, 서버가 임의 주소로 요청하지 않도록 실제 푸시 서비스 도메인만 허용한다 (SSRF 방지)
# (.googleapis.com 전체를 허용하면 누구나 만들 수 있는 *.storage.googleapis.com 같은 주소도 통과하므로 푸시 서버 주소만 정확히 허용한다)
ALLOWED_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com")
ALLOWED_HOST_SUFFIX = (".push.services.mozilla.com", ".push.apple.com", ".notify.windows.com")

_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="push")


def conn():
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    return c


def init():
    c = conn()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS push_subs(
      endpoint TEXT PRIMARY KEY, user_id INTEGER NOT NULL, p256dh TEXT NOT NULL, auth TEXT NOT NULL,
      ua TEXT DEFAULT '', created TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS push_subs_user ON push_subs(user_id);
    CREATE TABLE IF NOT EXISTS push_prefs(
      user_id INTEGER PRIMARY KEY, confirmed INTEGER DEFAULT 1, cancelled INTEGER DEFAULT 1,
      reminder INTEGER DEFAULT 1, approved INTEGER DEFAULT 1);
    -- (사용자, 모집글, 종류) 당 1번만 발송: 먼저 INSERT 에 성공한 쪽만 보낸다
    CREATE TABLE IF NOT EXISTS notif_log(
      user_id INTEGER, post_id INTEGER, kind TEXT, created TEXT NOT NULL, PRIMARY KEY(user_id,post_id,kind));
    -- 앱 안에서 볼 수 있는 알림 내역 (푸시를 못 받는 기기·알림을 안 켠 사용자도 볼 수 있다)
    CREATE TABLE IF NOT EXISTS notifications(
      id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, kind TEXT NOT NULL, tag TEXT NOT NULL,
      title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '#/', created TEXT NOT NULL, read INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS notifications_user ON notifications(user_id, id);
    """)
    cols = [r[1] for r in c.execute("PRAGMA table_info(push_prefs)")]
    for k in KINDS:  # 알림 종류가 늘어난 경우 설정 컬럼을 추가 (기존 사용자는 기본 켜짐)
        if k not in cols:
            c.execute(f"ALTER TABLE push_prefs ADD COLUMN {k} INTEGER DEFAULT 1")
    c.commit()
    c.close()


# ---------- VAPID 키 ----------
_vapid = None


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def vapid():
    """(Vapid 객체, 공개키 문자열) — 키가 없으면 (None, None)"""
    global _vapid
    if _vapid is None:
        raw = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
        if not raw:
            try:
                raw = open(os.path.join(BASE, ".vapid_private_key"), encoding="utf-8").read().strip()
            except OSError:
                raw = ""
        if not raw:
            _vapid = (None, None)
        else:
            v = Vapid.from_raw(raw.encode())
            pub = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
            _vapid = (v, _b64(pub))
    return _vapid


def subject():
    # 푸시 서비스(구글·애플 등)에 전달되는 연락처. 개인 이메일을 쓰지 않도록 공개 주소를 기본값으로 한다.
    s = os.environ.get("VAPID_SUBJECT", "").strip()
    if s:
        return s
    # (py_vapid 는 https 주소를 경로·포트 없이 호스트만 허용한다)
    return "https://ahnbi4.suwon.ac.kr"


def endpoint_ok(url):
    try:
        u = urllib.parse.urlparse(url)
        port = u.port
    except ValueError:
        return False
    h = (u.hostname or "").lower()
    return (u.scheme == "https" and len(url) <= 1000 and bool(h) and port in (None, 443)
            and (h in ALLOWED_HOSTS or any(h.endswith(s) for s in ALLOWED_HOST_SUFFIX)))


# ---------- 구독 / 설정 ----------
def save_sub(uid, endpoint, p256dh, auth, ua=""):
    c = conn()
    c.execute("INSERT INTO push_subs(endpoint,user_id,p256dh,auth,ua,created) VALUES(?,?,?,?,?,?) "
              "ON CONFLICT(endpoint) DO UPDATE SET user_id=excluded.user_id,p256dh=excluded.p256dh,auth=excluded.auth,ua=excluded.ua",
              (endpoint, uid, p256dh, auth, (ua or "")[:200], datetime.now().isoformat()))
    c.execute("INSERT OR IGNORE INTO push_prefs(user_id) VALUES(?)", (uid,))
    c.commit()
    c.close()


def drop_sub(uid, endpoint):
    c = conn()
    c.execute("DELETE FROM push_subs WHERE endpoint=? AND user_id=?", (endpoint, uid))
    c.commit()
    c.close()


def get_prefs(uid):
    c = conn()
    r = c.execute("SELECT * FROM push_prefs WHERE user_id=?", (uid,)).fetchone()
    n = c.execute("SELECT COUNT(*) FROM push_subs WHERE user_id=?", (uid,)).fetchone()[0]
    c.close()
    return {"devices": n, "prefs": {k: bool(r[k]) if r else True for k in KINDS}}


def set_prefs(uid, d):
    c = conn()
    c.execute("INSERT OR IGNORE INTO push_prefs(user_id) VALUES(?)", (uid,))
    for k in KINDS:
        if k in d:
            c.execute(f"UPDATE push_prefs SET {k}=? WHERE user_id=?", (1 if d[k] else 0, uid))
    c.commit()
    c.close()


def forget_post(post_id, kinds=None):
    """모집글이 삭제됐거나 상태가 되돌아갔을 때 발송 기록을 지운다 (글 번호 재사용·재확정 시 다시 알리기 위해)."""
    c = conn()
    if kinds:
        c.execute(f"DELETE FROM notif_log WHERE post_id=? AND kind IN ({','.join('?' * len(kinds))})", (post_id, *kinds))
    else:
        c.execute("DELETE FROM notif_log WHERE post_id=?", (post_id,))
    c.commit()
    c.close()


def forget_user(post_id, uid, kind):
    c = conn()
    c.execute("DELETE FROM notif_log WHERE post_id=? AND user_id=? AND kind=?", (post_id, uid, kind))
    c.commit()
    c.close()


# ---------- 발송 ----------
def _send_one(sub, payload, ttl, urgency):
    """True=전달 / False=영구 실패(구독 삭제) / None=일시 실패(재시도 가능)"""
    v, _ = vapid()
    try:
        webpush(subscription_info={"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
                data=json.dumps(payload, ensure_ascii=False), vapid_private_key=v,
                vapid_claims={"sub": subject()}, ttl=ttl, headers={"Urgency": urgency}, timeout=10)
        return True
    except WebPushException as e:
        st = e.response.status_code if e.response is not None else None
        if st in (404, 410):
            c = conn()
            c.execute("DELETE FROM push_subs WHERE endpoint=?", (sub["endpoint"],))
            c.commit()
            c.close()
            return False
        print(f"[push] 실패 status={st} {str(e)[:200]}", flush=True)
        return None if (st is None or st >= 500 or st == 429) else False
    except Exception as e:  # 네트워크 오류 등
        print(f"[push] 오류 {type(e).__name__}: {str(e)[:200]}", flush=True)
        return None


def _record(uid, kind, tag, title, body, url):
    """알림 내역 저장. 쪽지는 같은 상대의 '안 읽은' 알림을 한 줄로 합친다(도배 방지). 사용자당 최근 200개만 보관."""
    c = conn()
    now = datetime.now().isoformat(timespec="seconds")
    row = c.execute("SELECT id FROM notifications WHERE user_id=? AND tag=? AND read=0", (uid, tag)).fetchone() if kind == "message" else None
    if row:
        c.execute("UPDATE notifications SET title=?,body=?,url=?,created=? WHERE id=?", (title, body, url, now, row[0]))
    else:
        c.execute("INSERT INTO notifications(user_id,kind,tag,title,body,url,created) VALUES(?,?,?,?,?,?,?)", (uid, kind, tag, title, body, url, now))
        c.execute("DELETE FROM notifications WHERE user_id=? AND id NOT IN (SELECT id FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 200)", (uid, uid))
    c.commit()
    c.close()


def _deliver(uid, post_id, kind, payload, dedup, ttl, urgency):
    c = conn()
    try:
        if kind in KINDS:
            r = c.execute("SELECT * FROM push_prefs WHERE user_id=?", (uid,)).fetchone()
            if r is not None and not r[kind]:   # 사용자가 이 종류를 껐다 → 푸시도 내역도 없음
                return 0
        subs = c.execute("SELECT * FROM push_subs WHERE user_id=?", (uid,)).fetchall()
        if dedup:  # 원자적으로 '내가 보낸다'를 선점 — 동시에 두 번 호출돼도 한 번만 발송·기록
            cur = c.execute("INSERT OR IGNORE INTO notif_log(user_id,post_id,kind,created) VALUES(?,?,?,?)",
                            (uid, post_id, kind, datetime.now().isoformat()))
            c.commit()
            if cur.rowcount == 0:
                return 0
    finally:
        c.close()
    ok, transient = 0, 0
    if subs and vapid()[0] is not None:
        for s in subs:
            res = _send_one(s, payload, ttl, urgency)
            if res:
                ok += 1
            elif res is None:
                transient += 1
    if dedup and ok == 0 and transient:  # 전부 일시 실패면 선점을 풀어 다음에 다시 시도할 수 있게 한다 (내역도 그때 남긴다)
        forget_user(post_id, uid, kind)
        return ok
    if kind != "test":
        _record(uid, kind, payload["tag"], payload["title"], payload.get("body", ""), payload.get("url", "#/"))
    return ok


def notify(uid, post_id, kind, title, body, url="#/", dedup=True, ttl=86400, urgency="normal", wait=False):
    """한 사용자의 모든 기기로 알림. 기본은 백그라운드 스레드에서 발송해 API 응답을 늦추지 않는다."""
    payload = {"title": title, "body": body, "url": url, "tag": f"{kind}-{post_id}", "kind": kind}
    job = lambda: _deliver(uid, post_id, kind, payload, dedup, ttl, urgency)
    if wait:
        return job()
    _pool.submit(lambda: _safe(job))


def _safe(fn):
    try:
        return fn()
    except Exception as e:
        print(f"[push] 예외 {type(e).__name__}: {e}", flush=True)


# ---------- 이벤트별 알림 ----------
def _when(p):
    return f'{p["date"]} {p["time"]} · {p["place"]}'


def on_join(post, joiner_id, member_ids, host_id):
    """참가 신청 직후. member_ids = 신청자 포함 전원(모집자 제외)."""
    url = f'#/post/{post["id"]}'
    notify(joiner_id, post["id"], "approved", "참가 신청이 승인됐어요",
           f'‘{post["title"]}’ 참가가 확정됐어요. {_when(post)}', url)
    if len(member_ids) + 1 >= post["capacity"]:
        for u in [host_id, *member_ids]:
            notify(u, post["id"], "confirmed", "매칭이 확정됐어요 🎉",
                   f'‘{post["title"]}’ 매치가 확정되었어요. {_when(post)}\n늦을 것 같으면 지각을 알려주세요 ⏰', url)


def on_cancel(post, member_ids):
    """모집글 삭제(매칭 취소). 글이 없어졌으니 목록으로 보낸다. 글 번호가 재사용될 수 있어 중복 방지 기록은 쓰지 않는다."""
    for u in member_ids:
        notify(u, post["id"], "cancelled", "매칭이 취소됐어요",
               f'‘{post["title"]}’ ({post["date"]} {post["time"]}) 매칭이 모집자에 의해 취소됐어요.', "#/", dedup=False)


# ---------- 시작 30분 전 스케줄러 ----------
def remind_due():
    now = datetime.now()
    lo = now.strftime("%Y-%m-%d %H:%M")
    hi = (now + timedelta(minutes=REMIND_MIN)).strftime("%Y-%m-%d %H:%M")
    c = conn()
    posts = c.execute("SELECT * FROM posts WHERE date||' '||time > ? AND date||' '||time <= ?", (lo, hi)).fetchall()
    jobs = []
    for p in posts:
        ids = [r[0] for r in c.execute("SELECT user_id FROM joins WHERE post_id=?", (p["id"],))]
        if not ids:  # 모집자 혼자면 성사된 매칭이 아니므로 알리지 않는다
            continue
        start = datetime.strptime(f'{p["date"]} {p["time"]}', "%Y-%m-%d %H:%M")
        mins = max(1, -(-int((start - now).total_seconds()) // 60))
        jobs.append((p, [p["host_id"], *ids], mins))
    c.close()
    for p, users, mins in jobs:
        title = f"운동 시작 {REMIND_MIN if mins >= REMIND_MIN - 5 else mins}분 전"
        for u in users:
            notify(u, p["id"], "reminder", title, f'‘{p["title"]}’ · {_when(p)}', f'#/post/{p["id"]}',
                   ttl=REMIND_MIN * 60, urgency="high")


def _loop():
    while True:
        _safe(remind_due)
        time.sleep(30)


_started = False


def start_scheduler():
    global _started
    if not _started:
        _started = True
        threading.Thread(target=_loop, name="push-scheduler", daemon=True).start()


# ---------- 알림 내역 API ----------
from fastapi import APIRouter, Depends, Header, HTTPException  # noqa: E402

inbox = APIRouter(prefix="/api/notifications")


def _uid(x_token: Optional[str] = Header(None)):
    import auth
    return auth.session_uid(x_token, write=False)


def _need(uid):
    if not uid:
        raise HTTPException(401, "로그인이 필요합니다")
    return uid


@inbox.get("")
def inbox_list(uid=Depends(_uid)):
    _need(uid)
    c = conn()
    rows = c.execute("SELECT id,kind,title,body,url,created,read FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 100", (uid,)).fetchall()
    n = c.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND read=0", (uid,)).fetchone()[0]
    c.close()
    return {"unread": n, "items": [dict(r) for r in rows]}


@inbox.get("/unread")
def inbox_unread(uid=Depends(_uid)):
    if not uid:
        return {"count": 0}
    c = conn()
    n = c.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND read=0", (uid,)).fetchone()[0]
    c.close()
    return {"count": n}


@inbox.post("/read")
def inbox_read_all(uid=Depends(_uid)):
    _need(uid)
    c = conn()
    c.execute("UPDATE notifications SET read=1 WHERE user_id=? AND read=0", (uid,))
    c.commit()
    c.close()
    return {"ok": True}


@inbox.post("/{nid}/read")
def inbox_read_one(nid: int, uid=Depends(_uid)):
    _need(uid)
    c = conn()
    c.execute("UPDATE notifications SET read=1 WHERE id=? AND user_id=?", (nid, uid))
    c.commit()
    c.close()
    return {"ok": True}


@inbox.delete("")
def inbox_clear(uid=Depends(_uid)):
    _need(uid)
    c = conn()
    c.execute("DELETE FROM notifications WHERE user_id=?", (uid,))
    c.commit()
    c.close()
    return {"ok": True}
