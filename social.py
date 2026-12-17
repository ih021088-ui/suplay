"""쪽지(1:1 대화) · 매너 점수(노쇼 신고, 경기 후 매너 투표) · 사용자 프로필 통계.

매너 점수 = 기본 50점 + 변동 기록(manner_log)의 합계, 0~100 으로 제한.
변동은 발생 시점의 점수를 기록으로 남기므로(원장) 규칙을 바꿔도 과거 기록은 그대로다.
"""
import tz_kst  # noqa: F401  (한국 시각 고정 — 가장 먼저)
import json, os, shutil, sqlite3, time
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel

import auth, push

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "suplay.db")
router = APIRouter(prefix="/api")

BASE_SCORE, MIN_SCORE, MAX_SCORE = 50, 0, 100
DELTA = {"vote_up": 1, "vote_down": -2, "noshow": 0, "late_cancel": -3}
# 사용자에게 보이는 이름 (점수 기준·숫자는 화면에 공개하지 않는다)
LABEL = {"vote_up": "👍 매너 투표를 받았어요", "vote_down": "👎 아쉬웠다는 투표를 받았어요",
         "noshow": "노쇼로 기록됐어요 (카드)", "late_cancel": "늦은 신청 취소"}
LATE_HOURS = 3      # 시작 몇 시간 전부터의 취소를 '늦은 취소'로 볼지
REPORT_HOURS = 72   # 노쇼 신고 가능 기간 (시작 후)
VOTE_HOURS = 24     # 매너 투표 가능 기간 (종료 후 24시간) — 푸시 요청도 같은 기간 안에만 보낸다
DEFAULT_MIN = 120   # 종료 시간을 안 정한 모집글은 시작 + 2시간으로 본다
# 👎(아쉬웠어요) 투표 때 고를 수 있는 이유 — 선택 + 직접 입력(최대 100자). 투표한 사람은 공개되지 않는다.
VOTE_TAGS = ["지각·연락 두절", "비매너 언행", "과격한 플레이", "불친절·소통 부족", "기타"]
REASON_MAX = 100
DM_MAX_LEN, DM_RATE = 500, (15, 60)   # 쪽지 길이 / 60초에 15통


def conn():
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    return c


def uid_dep(x_token: Optional[str] = Header(None), request: Request = None):
    return auth.session_uid(x_token, write=request is None or request.method not in ("GET", "HEAD"))


def need(uid):
    if not uid:
        raise HTTPException(401, "로그인이 필요합니다")
    return uid


# ---------- 초기화 / 마이그레이션 ----------
def _posts_autoincrement(c):
    """모집글 번호가 삭제 후 재사용되지 않게 한다 (재사용되면 옛 매너 기록·쪽지 링크가 엉뚱한 새 글에 붙는다)."""
    import re
    row = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='posts'").fetchone()
    if not row or "AUTOINCREMENT" in row[0].upper():
        return
    bak = DB + ".bak-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = sqlite3.connect(bak)
    c.backup(dst)
    dst.close()
    os.chmod(bak, 0o600)
    new = re.sub(r"^CREATE TABLE\s+\"?posts\"?", "CREATE TABLE posts_new", row[0], count=1, flags=re.I)
    new = new.replace("id INTEGER PRIMARY KEY", "id INTEGER PRIMARY KEY AUTOINCREMENT", 1)
    assert "posts_new" in new and "AUTOINCREMENT" in new, "posts 스키마 변환 실패"
    c.executescript(f"BEGIN; {new}; INSERT INTO posts_new SELECT * FROM posts; DROP TABLE posts; "
                    "ALTER TABLE posts_new RENAME TO posts; COMMIT;")
    print("[social] posts 테이블을 AUTOINCREMENT 로 변환 (백업:", os.path.basename(bak) + ")", flush=True)


def init():
    c = conn()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS messages(
      id INTEGER PRIMARY KEY AUTOINCREMENT, from_id INTEGER NOT NULL, to_id INTEGER NOT NULL,
      body TEXT NOT NULL, created TEXT NOT NULL, read INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS msg_to ON messages(to_id, read);
    CREATE INDEX IF NOT EXISTS msg_pair ON messages(from_id, to_id, id);
    CREATE TABLE IF NOT EXISTS blocks(user_id INTEGER, blocked_id INTEGER, PRIMARY KEY(user_id, blocked_id));
    CREATE TABLE IF NOT EXISTS noshow_reports(
      post_id INTEGER, target_id INTEGER, from_id INTEGER, created TEXT NOT NULL, PRIMARY KEY(post_id, target_id, from_id));
    CREATE TABLE IF NOT EXISTS manner_log(
      id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, post_id INTEGER NOT NULL, kind TEXT NOT NULL,
      from_id INTEGER NOT NULL DEFAULT 0, delta INTEGER NOT NULL, created TEXT NOT NULL,
      UNIQUE(user_id, post_id, kind, from_id));
    CREATE INDEX IF NOT EXISTS manner_user ON manner_log(user_id);
    CREATE TABLE IF NOT EXISTS friends(
      from_id INTEGER NOT NULL, to_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created TEXT NOT NULL,
      PRIMARY KEY(from_id, to_id));
    CREATE INDEX IF NOT EXISTS friends_to ON friends(to_id, status);
    CREATE TABLE IF NOT EXISTS migrations(name TEXT PRIMARY KEY);
    """)
    try:   # DB 파일에는 비밀번호 해시·메일 해시가 있으니 본인만 읽게 한다
        os.chmod(DB, 0o600)
    except OSError:
        pass
    try:   # 닉네임 중복 방지: 대소문자·공백만 다른 닉네임도 같은 것으로 본다 (이미 겹치는 데이터가 있으면 건너뛴다)
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_nick_ci ON users(lower(replace(nickname,' ','')))")
    except sqlite3.IntegrityError:
        print("[social] 닉네임이 겹치는 기존 계정이 있어 중복 방지 인덱스를 만들지 못했습니다", flush=True)
    _posts_autoincrement(c)
    if "post_id" not in [r[1] for r in c.execute("PRAGMA table_info(messages)")]:
        c.execute("ALTER TABLE messages ADD COLUMN post_id INTEGER")   # 모집글 카드 쪽지: 어떤 글 때문에 보낸 쪽지인지
        c.execute("ALTER TABLE messages ADD COLUMN ctx TEXT")
    if "reason" not in [r[1] for r in c.execute("PRAGMA table_info(manner_log)")]:
        c.execute("ALTER TABLE manner_log ADD COLUMN reason TEXT")   # 👎 투표 이유 (JSON: {tags, text})
    for t in ("attendance", "host_reports"):  # 이전 설계(모집자 출석 체크)의 빈 테이블 정리 — 데이터가 있으면 건드리지 않는다
        try:
            if c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0:
                c.execute(f"DROP TABLE {t}")
        except sqlite3.OperationalError:
            pass
    # 예전 '칭찬'(praises) 기록을 👍 투표로 한 번만 옮긴다
    if not c.execute("SELECT 1 FROM migrations WHERE name='praises_to_log'").fetchone():
        c.execute("INSERT OR IGNORE INTO manner_log(user_id,post_id,kind,from_id,delta,created) "
                  "SELECT to_id,post_id,'vote_up',from_id,1,? FROM praises", (datetime.now().isoformat(),))
        c.execute("INSERT INTO migrations VALUES('praises_to_log')")
    # 서버가 UTC 로 동작하던 시절(한국 시각보다 9시간 늦음)에 저장된 '표시용 시각'을 한국 시각으로 한 번만 보정한다
    if not c.execute("SELECT 1 FROM migrations WHERE name='kst_shift_v1'").fetchone():
        iso = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T*"
        for t in ("messages", "manner_log"):
            c.execute(f"UPDATE {t} SET created=strftime('%Y-%m-%dT%H:%M:%S', created, '+9 hours') WHERE created GLOB '{iso}'")
        c.execute("UPDATE community SET created=strftime('%m-%d %H:%M', '2026-'||created, '+9 hours') "
                  "WHERE created GLOB '[0-1][0-9]-[0-3][0-9] [0-2][0-9]:[0-5][0-9]'")
        c.execute("INSERT INTO migrations VALUES('kst_shift_v1')")
    if not c.execute("SELECT 1 FROM migrations WHERE name='noshow_cards_v1'").fetchone():
        c.execute("UPDATE manner_log SET delta=0 WHERE kind='noshow'")   # 노쇼는 매너 점수에서 빼고 카드제로 따로 관리
        c.execute("INSERT INTO migrations VALUES('noshow_cards_v1')")
    c.commit()
    c.close()


# ---------- 점수 ----------
def _clamp(n):
    return max(MIN_SCORE, min(MAX_SCORE, BASE_SCORE + n))


def scores(c, ids):
    ids = list({int(i) for i in ids})
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    got = {r[0]: r[1] for r in c.execute(f"SELECT user_id, SUM(delta) FROM manner_log WHERE user_id IN ({q}) GROUP BY user_id", ids)}
    return {i: _clamp(got.get(i, 0)) for i in ids}


def score(uid):
    c = conn()
    try:
        return scores(c, [uid]).get(uid, BASE_SCORE)
    finally:
        c.close()


def _log(c, uid, pid, kind, from_id=0, reason=None):
    c.execute("INSERT OR IGNORE INTO manner_log(user_id,post_id,kind,from_id,delta,created,reason) VALUES(?,?,?,?,?,?,?)",
              (uid, pid, kind, from_id, DELTA[kind], datetime.now().isoformat(timespec="seconds"), reason))


def start_of(p):
    try:
        return datetime.strptime(f'{p["date"]} {p["time"]}', "%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return None


def end_of(p):
    """종료 시각. 종료 시간이 없으면 시작 + 2시간, 종료가 시작보다 이르면 다음 날로 본다."""
    st = start_of(p)
    if not st:
        return None
    try:
        et = (p["end_time"] or "").strip()
    except (KeyError, IndexError):
        et = ""
    if et:
        try:
            e = datetime.strptime(f'{p["date"]} {et}', "%Y-%m-%d %H:%M")
            return e if e > st else e + timedelta(days=1)
        except ValueError:
            pass
    return st + timedelta(minutes=DEFAULT_MIN)


def is_confirmed(c, p):
    """매칭이 확정된 모집인가. 시작 시각에 인원이 찼는지를 기준으로 하고(시작 때 기록), 아직 기록 전이면 현재 인원으로 본다."""
    snap = p["start_confirmed"] if "start_confirmed" in p.keys() else None
    if snap is not None:
        return bool(snap)
    n = c.execute("SELECT COUNT(*) FROM joins WHERE post_id=?", (p["id"],)).fetchone()[0] + 1
    return n >= p["capacity"]


def late_cancel(p, uid):
    """시작 3시간 이내(시작 전) 신청 취소는 감점. 같은 모집에서 반복해도 1번만."""
    st, now = start_of(p), datetime.now()
    if False and st and st - timedelta(hours=LATE_HOURS) <= now < st:   # 매너 점수 폐지: 감점 없음
        c = conn()
        _log(c, uid, p["id"], "late_cancel")
        c.commit()
        c.close()
        return True
    return False


def noshow_applied(c, pid):
    return {r[0] for r in c.execute("SELECT user_id FROM manner_log WHERE post_id=? AND kind='noshow'", (pid,))}


def _reason_pack(tags, text):
    """👎 투표 이유를 저장 형식(JSON 문자열)으로. 허용된 항목만 남기고 길이를 제한한다."""
    import json as _j
    tags = [t for t in dict.fromkeys(tags or []) if t in VOTE_TAGS]
    text = (text or "").strip()[:REASON_MAX]
    return _j.dumps({"tags": tags, "text": text}, ensure_ascii=False) if (tags or text) else None


def _reason_out(raw):
    import json as _j
    try:
        d = _j.loads(raw)
        return {"tags": [t for t in d.get("tags", []) if t in VOTE_TAGS], "text": str(d.get("text", ""))[:REASON_MAX]}
    except (ValueError, TypeError):
        return None


def post_extras(c, r, uid, member_ids):
    """모집글 상세에 붙이는 노쇼 신고·매너 투표 정보 (요청한 사용자 기준)."""
    pid, st, en, now = r["id"], start_of(r), end_of(r), datetime.now()
    started = st is not None and now >= st
    ended = en is not None and now >= en
    report_open = started and now <= st + timedelta(hours=REPORT_HOURS)
    confirmed = is_confirmed(c, r)
    vote_open = False   # 매너 투표 폐지
    parts = [r["host_id"], *member_ids]
    applied = noshow_applied(c, pid)
    my_votes, my_reasons = {}, {}
    if uid:
        rows = c.execute("SELECT user_id,kind,reason FROM manner_log WHERE post_id=? AND from_id=? AND kind IN ('vote_up','vote_down')", (pid, uid)).fetchall()
        my_votes = {r[0]: (1 if r[1] == "vote_up" else -1) for r in rows}
        my_reasons = {r[0]: _reason_out(r[2]) for r in rows if r[1] == "vote_down" and r[2]}
    involved = bool(uid) and uid in parts
    reports = {}
    for t, f in c.execute("SELECT target_id,from_id FROM noshow_reports WHERE post_id=?", (pid,)):
        d = reports.setdefault(str(t), {"reports": 0, "mine": False})
        d["reports"] += 1
        d["mine"] = d["mine"] or f == uid
    for t in applied:
        reports.setdefault(str(t), {"reports": 0, "mine": False})
    for t, d in reports.items():
        d["applied"] = int(t) in applied
    targets = [u for u in parts if u != uid and u not in applied]
    return {"my_votes": my_votes, "my_reasons": my_reasons, "praised": [k for k, v in my_votes.items() if v == 1],
            "confirmed": confirmed, "started": started, "ended": ended,
            "noshow": reports if involved else {},   # 누가 몇 건 신고당했는지는 그 운동의 참여자에게만 보여 준다
            "can_report": involved and report_open,
            "can_vote": involved and vote_open and uid not in applied,
            "vote_left": len([u for u in targets if u not in my_votes]) if involved and vote_open and uid not in applied else 0}


# 종목별 활동 레벨: 끝난 운동에 참여(모집 포함)한 횟수 → 레벨·칭호. 노쇼로 기록된 운동은 세지 않는다.
LV_STEPS = [(25, 5, "마스터"), (12, 4, "베테랑"), (6, 3, "단골"), (3, 2, "루키"), (1, 1, "새싹")]


def level_of(n):
    for need, lv, title in LV_STEPS:
        if n >= need:
            nxt = next((x[0] for x in reversed(LV_STEPS) if x[0] > n), None)
            return {"lv": lv, "title": title, "count": n, "next": (nxt - n) if nxt else 0, "base": need, "goal": nxt or need}
    return {"lv": 0, "title": "첫 참여", "count": n, "next": 1 - n, "base": 0, "goal": 1}


def played_by_sport(c, uid):
    now = datetime.now()
    mine = c.execute("SELECT * FROM posts WHERE host_id=? OR id IN (SELECT post_id FROM joins WHERE user_id=?)", (uid, uid)).fetchall()
    absent = {r[0] for r in c.execute("SELECT post_id FROM manner_log WHERE user_id=? AND kind='noshow'", (uid,))}
    out = {}
    for p in mine:
        if p["id"] in absent or (end_of(p) or now + timedelta(days=1)) > now:
            continue
        out[p["sport"]] = out.get(p["sport"], 0) + 1
    return out


def played_in_sport(c, uids, sport):
    """여러 사람의 '이 종목' 끝난 참여 횟수를 쿼리 2번으로 센다 (모집 상세에서 사람마다 전체 글을 훑지 않게)."""
    uids = list({int(u) for u in uids})
    if not uids:
        return {}
    q = ",".join("?" * len(uids))
    now = datetime.now()
    rows = c.execute(f"SELECT p.*, p.host_id AS uid FROM posts p WHERE p.sport=? AND p.host_id IN ({q}) "
                     f"UNION ALL SELECT p.*, j.user_id AS uid FROM posts p JOIN joins j ON j.post_id=p.id WHERE p.sport=? AND j.user_id IN ({q})",
                     (sport, *uids, sport, *uids)).fetchall()
    absent = {(r[0], r[1]) for r in c.execute(f"SELECT user_id,post_id FROM manner_log WHERE kind='noshow' AND user_id IN ({q})", uids)}
    out = {u: 0 for u in uids}
    seen = set()
    for p in rows:
        k = (p["uid"], p["id"])
        if k in seen or k in absent or (end_of(p) or now + timedelta(days=1)) > now:
            continue
        seen.add(k)
        out[p["uid"]] += 1
    return out


def sport_levels(c, uid):
    cnt = played_by_sport(c, uid)
    return [dict(level_of(n), sport=sp) for sp, n in sorted(cnt.items(), key=lambda x: -x[1])]


def user_stats(c, uid):
    now = datetime.now()
    mine = c.execute("SELECT * FROM posts WHERE host_id=? OR id IN (SELECT post_id FROM joins WHERE user_id=?)", (uid, uid)).fetchall()
    absent = {r[0] for r in c.execute("SELECT post_id FROM manner_log WHERE user_id=? AND kind='noshow'", (uid,))}
    k = dict(c.execute("SELECT kind,COUNT(*) FROM manner_log WHERE user_id=? GROUP BY kind", (uid,)).fetchall())
    sent = c.execute("SELECT COUNT(*) FROM manner_log WHERE from_id=? AND kind='vote_up'", (uid,)).fetchone()[0]
    ended = [p for p in mine if (end_of(p) or now + timedelta(days=1)) <= now]
    return {"played": sum(1 for p in ended if p["id"] not in absent),
            "hosted": sum(1 for p in mine if p["host_id"] == uid),
            "upcoming": sum(1 for p in mine if (end_of(p) or now) > now),
            "sport_lv": sport_levels(c, uid),
            "praise_received": k.get("vote_up", 0), "praise_sent": sent,
            "noshow": k.get("noshow", 0), "card": auth.noshow_cards(c, uid), "late_cancel": k.get("late_cancel", 0)}


# ---------- 운동 기록 캘린더 ----------
@router.get("/me/calendar")
def my_calendar(month: str = "", me_id=Depends(uid_dep)):
    """내가 모집·참여한 운동을 월 단위로 모아 준다 (운동 기록일지). 노쇼로 기록된 운동은 '못 감'으로 표시하고 횟수에서 뺀다."""
    need(me_id)
    import re
    now = datetime.now()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month or ""):
        month = now.strftime("%Y-%m")
    c = conn()
    rows = c.execute("SELECT * FROM posts WHERE date LIKE ? AND (host_id=? OR id IN (SELECT post_id FROM joins WHERE user_id=?)) ORDER BY date, time",
                     (month + "-%", me_id, me_id)).fetchall()
    absent = {r[0] for r in c.execute("SELECT post_id FROM manner_log WHERE user_id=? AND kind='noshow'", (me_id,))}
    days, by_sport, done, hosted = {}, {}, 0, 0
    active = set()
    for p in rows:
        en = end_of(p)
        ended = bool(en and en <= now)
        state = "noshow" if p["id"] in absent else ("done" if ended else "upcoming")
        role = "host" if p["host_id"] == me_id else "join"
        days.setdefault(p["date"], []).append({"id": p["id"], "sport": p["sport"], "title": p["title"], "time": p["time"],
                                              "end_time": en.strftime("%H:%M") if en else "", "place": p["place"], "role": role, "state": state})
        if state == "done":
            done += 1
            active.add(p["date"])
            by_sport[p["sport"]] = by_sport.get(p["sport"], 0) + 1
            hosted += role == "host"
    c.close()
    top = sorted(by_sport.items(), key=lambda x: -x[1])
    return {"month": month, "days": days,
            "stats": {"done": done, "days": len(active), "hosted": hosted, "upcoming": sum(1 for v in days.values() for e in v if e["state"] == "upcoming"),
                      "by_sport": [{"sport": k, "count": v} for k, v in top]}}



# ---------- 프로필 / 차단 / 매너 내역 ----------
# ---------- 친구 (양방향: 요청 → 수락) ----------
_hits = defaultdict(deque)


def rate_ok(kind, key, limit, window):
    """(종류, 키)별 슬라이딩 윈도 제한. 넘으면 False."""
    now = time.time()
    q = _hits[(kind, key)]
    while q and q[0] < now - window:
        q.popleft()
    if len(q) >= limit:
        return False
    q.append(now)
    return True


def client_ip(request):
    """실제 접속자 주소. 이 서버는 프록시 뒤에 있어 request.client 는 프록시 주소다.
    프록시가 X-Real-IP 를 항상 덮어써서 보내므로(위조 불가, 직접 확인함) 그 값을 쓴다. X-Forwarded-For 는 앞부분을 사용자가 채울 수 있어 마지막 값만 본다."""
    h = request.headers
    ip = (h.get("x-real-ip") or "").strip()
    if not ip:
        ip = (h.get("x-forwarded-for") or "").split(",")[-1].strip()
    if not ip and request.client:
        ip = request.client.host
    return ip[:64] or "-"


def limit_or_429(kind, key, limit, window, msg="요청이 너무 많아요. 잠시 후 다시 시도하세요"):
    if not rate_ok(kind, key, limit, window):
        raise HTTPException(429, msg)


FRIEND_PENDING_MAX = 30   # 내가 보낸 '대기 중' 요청 상한 (스팸 방지)
FRIEND_MAX = 200


def friend_state(c, me_id, other):
    """me 기준 상대와의 관계: none · friends · sent(내가 요청함) · received(상대가 요청함)"""
    if not me_id or me_id == other:
        return "none"
    r = c.execute("SELECT from_id,status FROM friends WHERE (from_id=? AND to_id=?) OR (from_id=? AND to_id=?)",
                  (me_id, other, other, me_id)).fetchone()
    if not r:
        return "none"
    if r["status"] == "accepted":
        return "friends"
    return "sent" if r["from_id"] == me_id else "received"


def _blocked_either(c, a, b):
    return bool(c.execute("SELECT 1 FROM blocks WHERE (user_id=? AND blocked_id=?) OR (user_id=? AND blocked_id=?)", (a, b, b, a)).fetchone())


def _friend_row(c, uid):
    u = c.execute("SELECT id,nickname FROM users WHERE id=?", (uid,)).fetchone()
    top = sorted(sport_levels(c, uid), key=lambda x: (-x["lv"], -x["count"]))[:1]
    return {"id": u["id"], "nickname": u["nickname"], "top": top[0] if top else None}


@router.get("/users/search")
def user_search(q: str = "", me_id=Depends(uid_dep)):
    need(me_id)
    q = (q or "").strip()[:12]
    if not q:
        return []
    if not rate_ok("usearch", me_id, 40, 60):
        raise HTTPException(429, "검색을 너무 자주 하고 있어요. 잠시 후 다시 시도하세요")
    c = conn()
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = c.execute("SELECT id,nickname FROM users WHERE id!=? AND nickname LIKE ? ESCAPE '\\' "
                     "ORDER BY (lower(nickname)=lower(?)) DESC, (nickname LIKE ? ESCAPE '\\') DESC, length(nickname), nickname LIMIT 10",
                     (me_id, like, q, like[1:])).fetchall()
    out = [{"id": r["id"], "nickname": r["nickname"], "state": friend_state(c, me_id, r["id"])}
           for r in rows if not c.execute("SELECT 1 FROM blocks WHERE user_id=? AND blocked_id=?", (r["id"], me_id)).fetchone()]
    c.close()
    return out


@router.get("/friends")
def friends_list(me_id=Depends(uid_dep)):
    need(me_id)
    c = conn()
    acc = [r[0] if r[1] == me_id else r[1] for r in c.execute(
        "SELECT from_id,to_id FROM friends WHERE status='accepted' AND (from_id=? OR to_id=?)", (me_id, me_id))]
    inc = [r[0] for r in c.execute("SELECT from_id FROM friends WHERE to_id=? AND status='pending' ORDER BY created DESC", (me_id,))]
    out = [r[0] for r in c.execute("SELECT to_id FROM friends WHERE from_id=? AND status='pending' ORDER BY created DESC", (me_id,))]
    res = {"friends": sorted([_friend_row(c, u) for u in acc], key=lambda x: x["nickname"]),
           "incoming": [_friend_row(c, u) for u in inc], "outgoing": [_friend_row(c, u) for u in out]}
    c.close()
    return res


@router.get("/friends/count")
def friends_incoming_count(me_id=Depends(uid_dep)):
    if not me_id:
        return {"incoming": 0}
    c = conn()
    n = c.execute("SELECT COUNT(*) FROM friends WHERE to_id=? AND status='pending'", (me_id,)).fetchone()[0]
    c.close()
    return {"incoming": n}


@router.post("/friends/{uid}")
def friend_request(uid: int, me_id=Depends(uid_dep)):
    need(me_id)
    if uid == me_id:
        raise HTTPException(400, "나 자신에게는 친구 요청을 보낼 수 없어요")
    c = conn()
    try:
        u = c.execute("SELECT nickname FROM users WHERE id=?", (uid,)).fetchone()
        if not u:
            raise HTTPException(404, "없는 사용자입니다")
        if _blocked_either(c, me_id, uid):
            raise HTTPException(400, "친구 요청을 보낼 수 없는 사용자예요")
        st = friend_state(c, me_id, uid)
        if st == "friends":
            raise HTTPException(400, "이미 친구예요")
        if st == "sent":
            raise HTTPException(400, "이미 친구 요청을 보냈어요")
        if st == "received":   # 상대가 먼저 보낸 요청이 있으면 바로 수락 처리
            c.execute("UPDATE friends SET status='accepted' WHERE from_id=? AND to_id=?", (uid, me_id))
            c.commit()
            _notify_friend(c, uid, me_id, "accepted")
            return {"state": "friends"}
        if not rate_ok("freq", me_id, 20, 3600):   # 요청·취소를 반복해 상대에게 알림을 퍼붓는 것을 막는다
            raise HTTPException(429, "친구 요청을 너무 많이 보냈어요. 잠시 후 다시 시도하세요")
        if c.execute("SELECT COUNT(*) FROM friends WHERE from_id=? AND status='pending'", (me_id,)).fetchone()[0] >= FRIEND_PENDING_MAX:
            raise HTTPException(429, "대기 중인 친구 요청이 너무 많아요. 상대가 수락하거나 요청을 취소한 뒤 다시 보내 주세요")
        if c.execute("SELECT COUNT(*) FROM friends WHERE status='accepted' AND (from_id=? OR to_id=?)", (me_id, me_id)).fetchone()[0] >= FRIEND_MAX:
            raise HTTPException(400, f"친구는 최대 {FRIEND_MAX}명까지 만들 수 있어요")
        c.execute("INSERT INTO friends(from_id,to_id,status,created) VALUES(?,?,'pending',?)", (me_id, uid, datetime.now().isoformat()))
        c.commit()
        _notify_friend(c, me_id, uid, "request")
        return {"state": "sent"}
    finally:
        c.close()


def _notify_friend(c, actor, target, kind):
    name = c.execute("SELECT nickname FROM users WHERE id=?", (actor,)).fetchone()["nickname"]
    if kind == "request":
        push.notify(target, actor, "friend", "친구 요청이 왔어요 👥", f"{name}님이 친구가 되고 싶어 해요.", "#/friends")   # 같은 사람이 보낸 요청 알림은 한 번만
    else:
        push.notify(target, -actor, "friend", "친구가 됐어요 🎉", f"{name}님이 친구 요청을 수락했어요.", f"#/user/{actor}")


@router.post("/friends/{uid}/accept")
def friend_accept(uid: int, me_id=Depends(uid_dep)):
    need(me_id)
    c = conn()
    try:
        if _blocked_either(c, me_id, uid):
            raise HTTPException(400, "수락할 수 없는 요청이에요")
        cur = c.execute("UPDATE friends SET status='accepted' WHERE from_id=? AND to_id=? AND status='pending'", (uid, me_id))
        if cur.rowcount == 0:
            raise HTTPException(404, "받은 친구 요청이 없어요")
        c.commit()
        _notify_friend(c, me_id, uid, "accepted")
        return {"state": "friends"}
    finally:
        c.close()


@router.delete("/friends/{uid}")
def friend_remove(uid: int, me_id=Depends(uid_dep)):
    """요청 취소 · 받은 요청 거절 · 친구 끊기를 한 번에 처리 (둘 사이의 행을 지운다)."""
    need(me_id)
    c = conn()
    c.execute("DELETE FROM friends WHERE (from_id=? AND to_id=?) OR (from_id=? AND to_id=?)", (me_id, uid, uid, me_id))
    c.commit()
    c.close()
    return {"state": "none"}



def _can_see_record(c, me_id, uid):
    """상대의 노쇼 기록을 볼 수 있는 사람: 로그인했고, 같은 모집에 함께했거나(모집자·참가자) 친구인 경우."""
    if not me_id:
        return False
    if friend_state(c, me_id, uid) == "friends":
        return True
    return bool(c.execute(
        "SELECT 1 FROM posts p WHERE (p.host_id=?1 OR EXISTS(SELECT 1 FROM joins j WHERE j.post_id=p.id AND j.user_id=?1)) "
        "AND (p.host_id=?2 OR EXISTS(SELECT 1 FROM joins j WHERE j.post_id=p.id AND j.user_id=?2)) LIMIT 1", (me_id, uid)).fetchone())


@router.get("/users/{uid}")
def user_profile(uid: int, me_id=Depends(uid_dep)):
    c = conn()
    u = c.execute("SELECT id,nickname,sports FROM users WHERE id=?", (uid,)).fetchone()
    if not u:
        c.close()
        raise HTTPException(404, "없는 사용자입니다")
    stats = user_stats(c, uid)
    if me_id != uid and not _can_see_record(c, me_id, uid):   # 노쇼 카드·횟수·정지 기간은 민감 정보라 아무에게나 보여 주지 않는다
        for k in ("noshow", "late_cancel", "praise_received", "praise_sent"):
            stats.pop(k, None)
        stats["card"] = {"hidden": True}
    out = {"id": u["id"], "nickname": u["nickname"], "sports": json.loads(u["sports"] or "[]"),
           "stats": stats, "is_me": me_id == uid, "blocked": False,
           "friend": friend_state(c, me_id, uid)}
    if me_id:
        out["blocked"] = bool(c.execute("SELECT 1 FROM blocks WHERE user_id=? AND blocked_id=?", (me_id, uid)).fetchone())
    c.close()
    return out


@router.post("/users/{uid}/block")
def block(uid: int, me_id=Depends(uid_dep)):
    need(me_id)
    if uid == me_id:
        raise HTTPException(400, "나 자신은 차단할 수 없어요")
    c = conn()
    c.execute("INSERT OR IGNORE INTO blocks VALUES(?,?)", (me_id, uid))
    c.execute("DELETE FROM friends WHERE (from_id=? AND to_id=?) OR (from_id=? AND to_id=?)", (me_id, uid, uid, me_id))   # 차단하면 친구·요청도 끊는다
    c.commit()
    c.close()
    return {"ok": True}


@router.delete("/users/{uid}/block")
def unblock(uid: int, me_id=Depends(uid_dep)):
    need(me_id)
    c = conn()
    c.execute("DELETE FROM blocks WHERE user_id=? AND blocked_id=?", (me_id, uid))
    c.commit()
    c.close()
    return {"ok": True}


@router.get("/me/manner")
def my_manner(me_id=Depends(uid_dep)):
    """노쇼 카드 내역 (매너 점수는 폐지)."""
    need(me_id)
    c = conn()
    ev = c.execute("SELECT l.created,l.post_id,p.title FROM manner_log l LEFT JOIN posts p ON p.id=l.post_id "
                   "WHERE l.user_id=? AND l.kind='noshow' ORDER BY l.id DESC LIMIT 100", (me_id,)).fetchall()
    out = {"cards": auth.noshow_cards(c, me_id),
           "events": [{"created": e["created"], "post_id": e["post_id"], "title": e["title"] or "(삭제된 모집)"} for e in ev]}
    c.close()
    return out


# ---------- 노쇼 신고 ----------
def _post(c, pid):
    r = c.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
    if not r:
        raise HTTPException(404, "모집글이 없습니다")
    return r


def _members(c, pid):
    return [x[0] for x in c.execute("SELECT user_id FROM joins WHERE post_id=?", (pid,))]


def _repeat_ok(c, pid, target, reporters):
    """이미 노쇼 기록이 있는 사람에게 새 기록(=이용 제한이 걸리는 2번째 이후)을 남겨도 되는가.
    이전 기록들과 이번 신고를 통틀어 서로 다른 신고자가 2명 이상이어야 한다. 첫 기록(경고만)은 그대로 통과."""
    prior = c.execute("SELECT COUNT(*) FROM manner_log WHERE user_id=? AND kind='noshow' AND post_id!=?", (target, pid)).fetchone()[0]
    if prior == 0:
        return True
    past = {r[0] for r in c.execute("SELECT from_id FROM noshow_reports WHERE target_id=? AND post_id!=? AND post_id IN "
                                    "(SELECT post_id FROM manner_log WHERE user_id=? AND kind='noshow')", (target, pid, target))}
    return len(past | set(reporters)) >= 2


def _noshow_sync(c, p, target):
    """신고 현황으로 노쇼 기록을 맞춘다 (신고가 늘면 기록, 철회로 조건이 깨지면 취소). 새로 기록되면 True.
    조건: 모집자가 신고했거나, 신고자가 (대상을 뺀) 다른 참여자의 과반수."""
    pid = p["id"]
    parts = {p["host_id"], *_members(c, pid)}
    reporters = {r[0] for r in c.execute("SELECT from_id FROM noshow_reports WHERE post_id=? AND target_id=?", (pid, target))} & parts
    others = parts - {target}
    sat = bool(reporters) and ((p["host_id"] in reporters and target != p["host_id"]) or len(reporters) * 2 > len(others))
    has = bool(c.execute("SELECT 1 FROM manner_log WHERE user_id=? AND post_id=? AND kind='noshow'", (target, pid)).fetchone())
    if sat and not has and not _repeat_ok(c, pid, target, reporters):
        sat = False   # 이용 제한이 걸리는 2번째 이후 기록은 신고자가 2명 이상이어야 한다 (한 사람이 같은 상대를 반복 신고해 제재하는 것 방지)
    if sat and not has:
        _log(c, target, pid, "noshow")
        return True
    if not sat and has:
        c.execute("DELETE FROM manner_log WHERE user_id=? AND post_id=? AND kind='noshow'", (target, pid))
    return False


def _report_check(c, pid, me_id, target):
    p = _post(c, pid)
    st, now = start_of(p), datetime.now()
    parts = {p["host_id"], *_members(c, pid)}
    if me_id not in parts or target not in parts or target == me_id:
        raise HTTPException(400, "같은 운동에 참여한 다른 사람만 신고할 수 있어요")
    if not st or now < st:
        raise HTTPException(400, "운동이 시작된 뒤에 신고할 수 있어요")
    if now > st + timedelta(hours=REPORT_HOURS):
        raise HTTPException(400, f"신고 기간(시작 후 {REPORT_HOURS}시간)이 지났어요")
    return p


@router.post("/posts/{pid}/noshow/{target}")
def report_noshow(pid: int, target: int, me_id=Depends(uid_dep)):
    """노쇼 신고 (매칭 확정 여부와 무관). 모집자의 신고이거나 다른 참여자 과반수가 신고하면 노쇼가 기록된다(매너 점수와 별개: 1회 옐로카드=경고, 2회부터 레드카드=3·7·15·30일… 이용 제한)."""
    need(me_id)
    c = conn()
    p = _report_check(c, pid, me_id, target)
    c.execute("INSERT OR IGNORE INTO noshow_reports VALUES(?,?,?,?)", (pid, target, me_id, datetime.now().isoformat(timespec="seconds")))
    new = _noshow_sync(c, p, target)
    n = c.execute("SELECT COUNT(*) FROM noshow_reports WHERE post_id=? AND target_id=?", (pid, target)).fetchone()[0]
    applied = bool(c.execute("SELECT 1 FROM manner_log WHERE user_id=? AND post_id=? AND kind='noshow'", (target, pid)).fetchone())
    c.commit()
    c.close()
    if new:
        cd = auth.noshow_cards(c2 := conn(), target)
        c2.close()
        if cd["card"] == "red":
            push.notify(target, pid, "manner", "🟥 레드카드: 이용이 제한돼요",
                        f'‘{p["title"]}’ 노쇼가 {cd["count"]}번째로 기록돼 {cd["until"].replace("T", " ")}까지 수플레이를 이용할 수 없어요.', "#/manner", dedup=False)
        else:
            push.notify(target, pid, "manner", "🟨 옐로카드: 노쇼가 기록됐어요",
                        f'‘{p["title"]}’ 불참 신고가 접수됐어요. 이번엔 경고만 드려요. 한 번 더 기록되면 {auth.ban_days(2)}일간 이용이 제한돼요. 억울하면 쪽지로 문의해 보세요.', "#/manner", dedup=False)
    return {"ok": True, "reports": n, "applied": applied}


@router.delete("/posts/{pid}/noshow/{target}")
def retract_noshow(pid: int, target: int, me_id=Depends(uid_dep)):
    need(me_id)
    c = conn()
    p = _report_check(c, pid, me_id, target)
    c.execute("DELETE FROM noshow_reports WHERE post_id=? AND target_id=? AND from_id=?", (pid, target, me_id))
    _noshow_sync(c, p, target)
    c.commit()
    c.close()
    return {"ok": True}


# ---------- 시간 기반 작업: 시작 시점 확정 기록 ----------
def tick():
    now = datetime.now()
    now_s = now.strftime("%Y-%m-%d %H:%M")
    c = conn()
    # 1) 시작 시각이 지난 모집은 '그때 인원이 찼는지'를 기록 (이후 취소·이탈로 확정 여부가 바뀌지 않게)
    for p in c.execute("SELECT id,capacity FROM posts WHERE start_confirmed IS NULL AND date||' '||time <= ?", (now_s,)).fetchall():
        n = c.execute("SELECT COUNT(*) FROM joins WHERE post_id=?", (p["id"],)).fetchone()[0] + 1
        c.execute("UPDATE posts SET start_confirmed=? WHERE id=?", (1 if n >= p["capacity"] else 0, p["id"]))
    c.commit()
    c.close()


def _loop():
    while True:
        try:
            tick()
        except Exception as e:
            print(f"[social] tick 오류 {type(e).__name__}: {e}", flush=True)
        time.sleep(30)


_started = False


def start_scheduler():
    global _started
    if not _started:
        _started = True
        import threading
        threading.Thread(target=_loop, name="social-scheduler", daemon=True).start()


# ---------- 쪽지 (1:1 대화) ----------
_rate = defaultdict(deque)


CTX_TEXT = {"inquiry": "이 글 보고 연락드려요", "late": "지각을 알려요"}


class MsgIn(BaseModel):
    body: str = ""
    post_id: Optional[int] = None   # 모집글 카드를 먼저 붙여 보낸다 (어떤 글 때문에 보낸 쪽지인지 구분)
    ctx: str = "inquiry"           # inquiry(이 글 보고 연락드려요) | late(지각 알림)


@router.get("/dm/unread")
def dm_unread(me_id=Depends(uid_dep)):
    if not me_id:
        return {"count": 0}
    c = conn()
    n = c.execute("SELECT COUNT(*) FROM messages WHERE to_id=? AND read=0", (me_id,)).fetchone()[0]
    c.close()
    return {"count": n}


@router.get("/dm")
def dm_inbox(me_id=Depends(uid_dep)):
    need(me_id)
    c = conn()
    rows = c.execute(
        "SELECT other, MAX(id) lid, SUM(unread) unread FROM ("
        " SELECT CASE WHEN from_id=? THEN to_id ELSE from_id END other, id, (to_id=? AND read=0) unread"
        " FROM messages WHERE from_id=? OR to_id=?) GROUP BY other ORDER BY lid DESC LIMIT 100", (me_id,) * 4).fetchall()
    out = []
    for r in rows:
        m = c.execute("SELECT * FROM messages WHERE id=?", (r["lid"],)).fetchone()
        u = c.execute("SELECT nickname FROM users WHERE id=?", (r["other"],)).fetchone()
        out.append({"user_id": r["other"], "nickname": u["nickname"] if u else "(탈퇴한 사용자)", "unread": r["unread"] or 0,
                    "last": m["body"][:60], "mine": m["from_id"] == me_id, "created": m["created"]})
    c.close()
    return out


def _msg_out(c, m, me_id):
    o = {"id": m["id"], "mine": m["from_id"] == me_id, "body": m["body"], "created": m["created"]}
    if m["post_id"]:
        p = c.execute("SELECT id,title,sport,date,time,place FROM posts WHERE id=?", (m["post_id"],)).fetchone()
        o["post"] = dict(p) if p else {"id": m["post_id"], "deleted": True}
        o["ctx"] = m["ctx"] or "inquiry"
    return o


@router.get("/dm/{uid}")
def dm_thread(uid: int, after: int = 0, me_id=Depends(uid_dep)):
    need(me_id)
    c = conn()
    u = c.execute("SELECT id,nickname FROM users WHERE id=?", (uid,)).fetchone()
    if not u:
        c.close()
        raise HTTPException(404, "없는 사용자입니다")
    c.execute("UPDATE messages SET read=1 WHERE to_id=? AND from_id=? AND read=0", (me_id, uid))
    c.commit()
    if after:
        rows = c.execute("SELECT * FROM messages WHERE id>? AND ((from_id=? AND to_id=?) OR (from_id=? AND to_id=?)) ORDER BY id",
                         (after, me_id, uid, uid, me_id)).fetchall()
    else:
        rows = c.execute("SELECT * FROM messages WHERE (from_id=? AND to_id=?) OR (from_id=? AND to_id=?) ORDER BY id DESC LIMIT 100",
                         (me_id, uid, uid, me_id)).fetchall()[::-1]
    blocked = bool(c.execute("SELECT 1 FROM blocks WHERE user_id=? AND blocked_id=?", (me_id, uid)).fetchone())
    msgs = [_msg_out(c, m, me_id) for m in rows]
    c.close()
    return {"user": {"id": u["id"], "nickname": u["nickname"]}, "blocked": blocked, "messages": msgs}


@router.post("/dm/{uid}")
def dm_send(uid: int, m: MsgIn, me_id=Depends(uid_dep)):
    need(me_id)
    body = m.body.strip()
    if (not body and not m.post_id) or len(body) > DM_MAX_LEN:
        raise HTTPException(400, f"쪽지는 1~{DM_MAX_LEN}자로 입력하세요")
    if uid == me_id:
        raise HTTPException(400, "나에게는 쪽지를 보낼 수 없어요")
    now = time.time()
    q = _rate[me_id]
    while q and q[0] < now - DM_RATE[1]:
        q.popleft()
    if len(q) >= DM_RATE[0]:
        raise HTTPException(429, "쪽지를 너무 빨리 보내고 있어요. 잠시 후 다시 시도하세요")
    c = conn()
    to = c.execute("SELECT id FROM users WHERE id=?", (uid,)).fetchone()
    me_row = c.execute("SELECT nickname FROM users WHERE id=?", (me_id,)).fetchone()
    if not to:
        c.close()
        raise HTTPException(404, "없는 사용자입니다")
    if c.execute("SELECT 1 FROM blocks WHERE user_id=? AND blocked_id=?", (me_id, uid)).fetchone():
        c.close()
        raise HTTPException(400, "차단한 사용자예요. 차단을 풀어야 쪽지를 보낼 수 있어요")
    if c.execute("SELECT 1 FROM blocks WHERE user_id=? AND blocked_id=?", (uid, me_id)).fetchone():
        c.close()
        raise HTTPException(403, "이 사용자에게는 쪽지를 보낼 수 없어요")
    ptitle = None
    if m.post_id:
        pr = c.execute("SELECT title FROM posts WHERE id=?", (m.post_id,)).fetchone()
        if not pr:
            c.close()
            raise HTTPException(404, "모집글이 없어요")
        ptitle = pr["title"]
    q.append(now)
    ts = datetime.now().isoformat(timespec="seconds")
    ctx = m.ctx if m.ctx in CTX_TEXT else "inquiry"
    if m.post_id:   # 모집글 카드 쪽지를 먼저 넣고, 이어서 본문
        c.execute("INSERT INTO messages(from_id,to_id,body,created,post_id,ctx) VALUES(?,?,?,?,?,?)",
                  (me_id, uid, CTX_TEXT[ctx], ts, m.post_id, ctx))
    mid = c.execute("INSERT INTO messages(from_id,to_id,body,created) VALUES(?,?,?,?)", (me_id, uid, body, ts)).lastrowid if body else c.execute("SELECT MAX(id) FROM messages").fetchone()[0]
    c.commit()
    c.close()
    pre = f"📌 ‘{ptitle[:20]}’ {CTX_TEXT[ctx]}" if ptitle else ""
    push.notify(uid, me_id, "message", f'{me_row["nickname"]}님의 쪽지', (pre + ("\n" if pre and body else "") + body)[:90], f"#/dm/{me_id}", dedup=False)
    return {"id": mid}
