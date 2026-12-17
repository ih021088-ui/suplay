import tz_kst  # noqa: F401  (한국 시각 고정 — 가장 먼저)
import sqlite3, json, os, re, time, urllib.request, urllib.parse
from collections import deque
from datetime import datetime, timedelta
from fastapi import FastAPI, HTTPException, Header, Depends, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional
import push, auth, social, community

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "suplay.db")
SPORTS = ["축구", "풋살", "농구", "배드민턴", "테니스", "탁구", "러닝", "볼링"]
FREE_SPORTS = ("러닝", "볼링")   # 입문자~선수 수준 대신 페이스(러닝)·에버리지(볼링)를 글로 직접 적는 종목
DEFAULT_NOTE = "매너있고 재밌게 하고 싶습니다!"
TITLE_MAX, PLACE_MAX, NOTE_MAX, DETAILS_MAX = 40, 40, 200, 2000   # 프론트 maxlength 와 같은 값 (API 직접 호출 우회 방지)
LEVELS = ["선수 출신", "숙련자", "중급자", "초급자", "입문자"]  # PDF: 선출›비선출›취미›관심›처음

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)   # API 명세(/docs)를 공개하지 않는다


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "same-origin")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), payment=()")   # 위치(geolocation)는 '내 위치로 검색'에 쓰므로 막지 않는다
    # 이 앱은 외부 스크립트·이미지·글꼴을 쓰지 않는다 → 같은 출처만 허용 (인라인 스크립트가 있어 'unsafe-inline' 은 남긴다)
    h.setdefault("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                 "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
    return resp


def db():
    c = sqlite3.connect(DB, timeout=15)   # 다른 모듈(auth·push·social)과 같은 대기 시간
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init():
    c = db()
    c.execute("PRAGMA journal_mode=WAL")   # 읽기·쓰기가 서로를 막지 않게 (스케줄러·푸시 스레드와 동시에 쓰기 때문). DB 파일에 영구 저장됨
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(
      id INTEGER PRIMARY KEY, nickname TEXT UNIQUE NOT NULL,
      sports TEXT DEFAULT '[]', level TEXT DEFAULT '입문자',
      details TEXT DEFAULT '{}', manner INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS posts(
      id INTEGER PRIMARY KEY, host_id INTEGER NOT NULL, sport TEXT NOT NULL,
      title TEXT NOT NULL, date TEXT NOT NULL, time TEXT NOT NULL,
      place TEXT NOT NULL, capacity INTEGER NOT NULL, level TEXT DEFAULT '누구나',
      note TEXT DEFAULT '', created TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS joins(
      post_id INTEGER, user_id INTEGER, PRIMARY KEY(post_id,user_id));
    CREATE TABLE IF NOT EXISTS praises(
      post_id INTEGER, from_id INTEGER, to_id INTEGER, PRIMARY KEY(post_id,from_id,to_id));
    CREATE TABLE IF NOT EXISTS favs(
      post_id INTEGER, user_id INTEGER, PRIMARY KEY(post_id,user_id));
    CREATE TABLE IF NOT EXISTS community(
      id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, body TEXT NOT NULL, created TEXT NOT NULL);
    """)
    # 수준은 가입이 아니라 '모집글 작성 / 참가 신청' 때 종목별로 받는다
    for tbl, col in (("joins", "level"), ("posts", "host_level"), ("posts", "place_addr"), ("posts", "place_x"), ("posts", "place_y"), ("posts", "end_time"), ("posts", "want")):
        cols = [r[1] for r in c.execute(f"PRAGMA table_info({tbl})")]
        if col not in cols:
            c.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} TEXT")
    if "start_confirmed" not in [r[1] for r in c.execute("PRAGMA table_info(posts)")]:
        c.execute("ALTER TABLE posts ADD COLUMN start_confirmed INTEGER")  # 시작 시각에 인원이 찼는지 (1/0, 시작 전엔 NULL)
    c.execute("UPDATE joins SET level=(SELECT level FROM users WHERE id=joins.user_id) WHERE level IS NULL")
    c.execute("UPDATE posts SET host_level=(SELECT level FROM users WHERE id=posts.host_id) WHERE host_level IS NULL")
    c.commit()
    c.close()


init()
auth.init()
push.init()
social.init()  # 쪽지·매너 점수 테이블 (모집글 번호 재사용 방지 마이그레이션 포함)
community.init()  # 커뮤니티 좋아요·댓글
app.include_router(social.router)
app.include_router(push.inbox)   # 알림 내역 (종 버튼)
app.include_router(community.router)   # 커뮤니티 글·좋아요·댓글


@app.on_event("startup")
def _start_push():
    push.start_scheduler()    # 운동 시작 30분 전 알림 (30초마다 확인)
    social.start_scheduler()  # 시작 시점 확정 기록 + 종료 후 매너 투표 요청 알림


def allowed_levels(v):
    """저장된 level 문자열 -> 허용 단계 목록 ([] 이면 누구나)"""
    return [x for x in (v or "").split(",") if x in LEVELS]


def me(uid):
    if not uid:
        raise HTTPException(401, "로그인이 필요합니다")
    c = db()
    u = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    c.close()
    if not u:
        raise HTTPException(401, "사용자를 찾을 수 없습니다")
    return u


def check_details(d):
    if len(json.dumps(d, ensure_ascii=False)) > DETAILS_MAX:
        raise HTTPException(400, "프로필 상세 내용이 너무 깁니다")


def user_out(u):
    return {"id": u["id"], "nickname": u["nickname"], "sports": json.loads(u["sports"]),
            "level": u["level"], "details": json.loads(u["details"])}


class Profile(BaseModel):
    nickname: Optional[str] = None
    sports: list[str] = []
    level: str = "입문자"
    details: dict = {}


class PostIn(BaseModel):
    sport: str
    title: str
    date: str
    time: str
    place: str
    capacity: int
    level: str = "누구나"          # 허용 수준: "누구나" 또는 쉼표로 이은 여러 단계 (예: "중급자,숙련자")
    note: str = ""
    host_level: str
    place_addr: str = ""
    place_x: str = ""
    place_y: str = ""
    end_time: str = ""          # 종료 시각 HH:MM (비우면 시작 + 2시간)
    pace: str = ""              # 러닝·볼링: 모집자 페이스/에버리지 (자유 입력)
    want: str = ""              # 러닝·볼링: 모집하는 사람의 실력 (자유 입력)


class JoinIn(BaseModel):
    level: str = ""   # 러닝·볼링은 수준 대신 '내 페이스/에버리지'를 자유 입력


@app.get("/api/meta")
def meta():
    return {"sports": SPORTS, "levels": LEVELS}


def auth_uid(x_token: Optional[str] = Header(None), request: Request = None):
    """로그인한 사용자 ID. 서버가 발급한 세션 토큰으로만 확인한다 (클라이언트가 보내는 숫자 ID 는 믿지 않는다)."""
    return auth.session_uid(x_token, write=request is None or request.method not in ("GET", "HEAD"))


class EmailIn(BaseModel):
    email: str


class VerifyIn(BaseModel):
    email: str
    code: str


class LoginIn(BaseModel):
    email: str
    password: str


class PasswordIn(BaseModel):
    ticket: str
    password: str


class SignupIn(BaseModel):
    ticket: str
    password: str
    nickname: str
    sports: list[str] = []
    level: str = "입문자"
    details: dict = {}
    claim: bool = False   # (폐지) 예전 프론트가 보내는 값 — 무시한다


def _auth(fn, *a):
    try:
        return fn(*a)
    except auth.AuthError as e:
        raise HTTPException(e.status, e.msg)


@app.get("/api/auth/config")
def auth_config():
    return {"domains": auth.domains(), "ready": auth.mail_ready()}


@app.post("/api/auth/request")
def auth_request(p: EmailIn, request: Request):
    social.limit_or_429("auth_req", social.client_ip(request), 30, 3600)   # 학교 와이파이처럼 한 주소를 여럿이 쓸 수 있어 넉넉하게
    email = auth.norm_email(p.email)
    if not email:
        raise HTTPException(400, "학교 메일(@" + ", @".join(auth.domains()) + ")만 사용할 수 있어요")
    if not auth.mail_ready():
        raise HTTPException(503, "서버의 메일 발송 설정이 아직 없어요 (관리자 설정 필요)")
    _auth(auth.request_code, email)
    return {"ok": True}


@app.post("/api/auth/verify")
def auth_verify(p: VerifyIn, request: Request):
    social.limit_or_429("auth_verify", social.client_ip(request), 60, 600)
    email = auth.norm_email(p.email)
    if not email:
        raise HTTPException(400, "학교 메일 형식이 아니에요")
    eh = _auth(auth.verify_code, email, p.code)
    c = db()
    u = c.execute("SELECT id FROM users WHERE email_hash=?", (eh,)).fetchone()
    c.close()
    # 메일 소유가 확인됐다: 이미 가입한 학생이면 비밀번호 (재)설정, 아니면 가입 진행
    return {"status": "password" if u else "signup", "ticket": auth.make_ticket(eh)}


@app.post("/api/auth/login")
def auth_login(p: LoginIn, request: Request):
    social.limit_or_429("auth_login", social.client_ip(request), 60, 600)   # 로그인은 요청마다 scrypt 를 돌려 CPU 를 많이 쓴다 → 주소별 상한
    email = auth.norm_email(p.email)
    if not email:
        raise HTTPException(400, "학교 메일 주소를 입력하세요")
    eh = auth.H("email", email)
    _auth(auth.check_lock, eh)
    c = db()
    u = c.execute("SELECT * FROM users WHERE email_hash=?", (eh,)).fetchone()
    raw = auth.raw_email(p.email)
    if not u and raw and raw != email:   # 별칭(+) 차단 이전에 '+별칭 주소 그대로' 가입한 옛 계정
        u = c.execute("SELECT * FROM users WHERE email_hash=?", (auth.H("email", raw),)).fetchone()
    c.close()
    ok = auth.check_pw(p.password, u["password_hash"] if u else None)
    if not (u and u["password_hash"] and ok):  # 없는 메일·비밀번호 미설정·오답 모두 같은 응답
        auth.record_fail(eh)
        raise HTTPException(401, "메일 또는 비밀번호가 맞지 않아요. 처음이거나 비밀번호를 설정한 적이 없다면 '회원가입'을 눌러 메일 인증을 해주세요")
    auth.clear_fail(eh)
    return {"token": auth.new_session(u["id"]), "user": user_out(u)}


@app.post("/api/auth/password")
def auth_password(p: PasswordIn, request: Request):
    social.limit_or_429("auth_pw", social.client_ip(request), 30, 3600)
    """메일 인증을 마친 기존 가입자의 비밀번호 설정/재설정. 기존 로그인은 모두 해제한다."""
    eh = _auth(auth.use_ticket, p.ticket)
    _auth(auth.valid_pw, p.password)
    c = db()
    u = c.execute("SELECT * FROM users WHERE email_hash=?", (eh,)).fetchone()
    if not u:
        c.close()
        raise HTTPException(400, "가입된 계정이 없어요. 회원가입을 진행해 주세요")
    c.execute("UPDATE users SET password_hash=? WHERE id=?", (auth.hash_pw(p.password), u["id"]))
    c.commit()
    c.close()
    auth.end_user_sessions(u["id"])
    auth.burn_ticket(p.ticket)
    auth.clear_fail(eh)
    return {"token": auth.new_session(u["id"]), "user": user_out(u)}


@app.get("/api/auth/nickname")
def nickname_check(request: Request, nick: str = ""):
    """가입 화면에서 닉네임 중복을 미리 확인 (대소문자·공백만 다른 닉네임도 같은 것으로 본다)."""
    social.limit_or_429("nickchk", social.client_ip(request), 60, 60, "잠시 후 다시 시도하세요")   # 프록시 뒤라 실제 접속자 주소(X-Real-IP)로 센다
    nick = (nick or "").strip()[:40]
    if not (1 <= len(nick) <= 12):
        return {"ok": False, "msg": "닉네임은 1~12자로 입력하세요"}
    c = db()
    dup = c.execute("SELECT 1 FROM users WHERE lower(replace(nickname,' ',''))=lower(replace(?,' ',''))", (nick,)).fetchone()
    c.close()
    return {"ok": not dup, "msg": "이미 사용 중인 닉네임입니다" if dup else "사용할 수 있는 닉네임이에요"}


@app.post("/api/auth/signup")
def auth_signup(p: SignupIn, request: Request):
    social.limit_or_429("auth_signup", social.client_ip(request), 30, 3600)
    eh = _auth(auth.use_ticket, p.ticket)
    nick = (p.nickname or "").strip()
    if not (1 <= len(nick) <= 12):
        raise HTTPException(400, "닉네임은 1~12자로 입력하세요")
    if p.level not in LEVELS:
        raise HTTPException(400, "운동 수준이 올바르지 않습니다")
    check_details(p.details)
    _auth(auth.valid_pw, p.password)
    pwh = auth.hash_pw(p.password)
    c = db()
    try:
        old = c.execute("SELECT * FROM users WHERE lower(replace(nickname,' ',''))=lower(replace(?,' ',''))", (nick,)).fetchone()
        if old:
            raise HTTPException(409, "이미 사용 중인 닉네임입니다")   # 메일 연결 전의 옛 계정도 가져갈 수 없다 (닉네임만 아는 사람의 계정 탈취 방지)
        else:
            cur = c.execute("INSERT INTO users(nickname,sports,level,details,email_hash,password_hash) VALUES(?,?,?,?,?,?)",
                            (nick, json.dumps([s for s in p.sports if s in SPORTS], ensure_ascii=False),
                             p.level, json.dumps(p.details, ensure_ascii=False), eh, pwh))
            uid = cur.lastrowid
        c.commit()
        u = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    except sqlite3.IntegrityError:
        raise HTTPException(409, "이미 가입된 메일이거나 사용 중인 닉네임입니다")
    finally:
        c.close()
    auth.burn_ticket(p.ticket)
    return {"token": auth.new_session(uid), "user": user_out(u)}


@app.post("/api/auth/logout")
def auth_logout(x_token: Optional[str] = Header(None)):
    auth.end_session(x_token)
    return {"ok": True}


@app.get("/api/me")
def get_me(x_uid: Optional[int] = Depends(auth_uid)):
    return user_out(me(x_uid))


@app.put("/api/me")
def put_me(p: Profile, x_uid: Optional[int] = Depends(auth_uid)):
    me(x_uid)
    if p.level not in LEVELS:
        raise HTTPException(400, "운동 수준이 올바르지 않습니다")
    check_details(p.details)
    c = db()
    c.execute("UPDATE users SET sports=?,level=?,details=? WHERE id=?",
              (json.dumps([s for s in p.sports if s in SPORTS], ensure_ascii=False), p.level,
               json.dumps(p.details, ensure_ascii=False), x_uid))
    c.commit()
    u = c.execute("SELECT * FROM users WHERE id=?", (x_uid,)).fetchone()
    c.close()
    return user_out(u)


def post_out(c, r, uid=None, full=False):
    members = c.execute("SELECT u.id,u.nickname,j.level FROM joins j JOIN users u ON u.id=j.user_id "
                        "WHERE j.post_id=?", (r["id"],)).fetchall()
    host = c.execute("SELECT nickname,level FROM users WHERE id=?", (r["host_id"],)).fetchone()
    count = len(members) + 1  # 모집자 포함
    past = f'{r["date"]} {r["time"]}' < datetime.now().strftime("%Y-%m-%d %H:%M")
    fav_count = c.execute("SELECT COUNT(*) FROM favs WHERE post_id=?", (r["id"],)).fetchone()[0]
    faved = bool(uid) and bool(c.execute("SELECT 1 FROM favs WHERE post_id=? AND user_id=?", (r["id"], uid)).fetchone())
    out = {"fav_count": fav_count, "faved": faved, "id": r["id"], "host_id": r["host_id"], "host": host["nickname"],
           "host_level": (r["host_level"] or "") if r["sport"] in FREE_SPORTS else (r["host_level"] or host["level"]),   # 러닝·볼링은 모집자 페이스/에버리지
           "want": (r["want"] or "") if "want" in r.keys() else "",
           "end_time": (social.end_of(r) or datetime.now()).strftime("%H:%M"),
           "sport": r["sport"], "title": r["title"], "date": r["date"], "time": r["time"],
           "place": r["place"], "place_addr": r["place_addr"] or "", "place_x": r["place_x"] or "", "place_y": r["place_y"] or "",
           "capacity": r["capacity"], "count": count, "level": r["level"], "levels": allowed_levels(r["level"]),
           "note": r["note"], "closed": count >= r["capacity"], "past": past, "confirmed": social.is_confirmed(c, r),
           "ended": (social.end_of(r) or datetime.now()) <= datetime.now(),
           "joined": bool(uid) and any(m["id"] == uid for m in members),
           "members": [{"id": m["id"], "nickname": m["nickname"], "level": m["level"]}
                       for m in members],
           "praised": []}
    if full:  # 상세 화면: 이 종목 활동 레벨 + 출석 체크·매너 투표 정보
        cnt = social.played_in_sport(c, [r["host_id"], *[m["id"] for m in members]], r["sport"])
        lv = lambda u: social.level_of(cnt.get(u, 0))
        out["host_lv"] = lv(r["host_id"])
        out["host_friend"] = social.friend_state(c, uid, r["host_id"])
        for o in out["members"]:
            o["lv"] = lv(o["id"])
            o["friend"] = social.friend_state(c, uid, o["id"])
        out.update(social.post_extras(c, r, uid, [m["id"] for m in members]))
    return out


@app.get("/api/posts")
def posts(sport: Optional[str] = None, x_uid: Optional[int] = Depends(auth_uid)):
    c = db()
    q = "SELECT * FROM posts"
    args = []
    if sport and sport != "전체":
        q += " WHERE sport=?"
        args.append(sport)
    q += " ORDER BY date, time"
    out = [post_out(c, r, x_uid) for r in c.execute(q, args).fetchall()]
    c.close()
    return out


@app.get("/api/posts/{pid}")
def one_post(pid: int, x_uid: Optional[int] = Depends(auth_uid)):
    c = db()
    r = c.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
    if not r:
        c.close()
        raise HTTPException(404, "모집글이 없습니다")
    o = post_out(c, r, x_uid, full=True)
    c.close()
    return o


@app.post("/api/posts/{pid}/fav")
def fav(pid: int, x_uid: Optional[int] = Depends(auth_uid)):
    me(x_uid)
    social.limit_or_429("fav", x_uid, 120, 3600)
    c = db()
    if not c.execute("SELECT 1 FROM posts WHERE id=?", (pid,)).fetchone():   # 없는 글 번호로 즐겨찾기가 쌓이지 않게
        c.close()
        raise HTTPException(404, "모집글이 없습니다")
    c.execute("INSERT OR IGNORE INTO favs VALUES(?,?)", (pid, x_uid))
    c.commit()
    c.close()
    return {"ok": True}


@app.delete("/api/posts/{pid}/fav")
def unfav(pid: int, x_uid: Optional[int] = Depends(auth_uid)):
    me(x_uid)
    c = db()
    c.execute("DELETE FROM favs WHERE post_id=? AND user_id=?", (pid, x_uid))
    c.commit()
    c.close()
    return {"ok": True}


def _validate_post(p):
    """모집글 입력 검사·정리 (작성·수정 공용). (제목, 하고 싶은 말, 원하는 실력, 종료시각, 시작 datetime) 반환."""
    if p.sport not in SPORTS:
        raise HTTPException(400, "종목이 올바르지 않습니다")
    if not p.place.strip():
        raise HTTPException(400, "장소를 입력하세요")
    if len(p.place.strip()) > PLACE_MAX:
        raise HTTPException(400, f"장소는 {PLACE_MAX}자 이하로 입력하세요")
    if len(p.title.strip()) > TITLE_MAX:
        raise HTTPException(400, f"제목은 {TITLE_MAX}자 이하로 입력하세요")
    if len(p.note.strip()) > NOTE_MAX:
        raise HTTPException(400, f"하고 싶은 말은 {NOTE_MAX}자 이하로 입력하세요")
    if p.sport in FREE_SPORTS:   # 러닝·볼링은 수준(입문자~선수 출신) 대신 모집자 페이스/에버리지와 '원하는 실력'을 글로 직접 적는다
        p.host_level = (p.pace or "").strip()[:20]
        p.level = "누구나"
        want_txt = (p.want or "").strip()[:120]
    else:
        want_txt = ""
        if p.host_level not in LEVELS:
            raise HTTPException(400, "내 수준을 선택하세요")
        want = [x for x in LEVELS if x in {t.strip() for t in p.level.split(",")}]  # 순서 정규화
        if p.level.strip() not in ("", "누구나") and not want:
            raise HTTPException(400, "모집할 수준이 올바르지 않습니다")
        p.level = ",".join(want) if want else "누구나"
    if not (2 <= p.capacity <= 50):
        raise HTTPException(400, "모집 인원은 1~49명 (모집자 제외)입니다")
    # 제목·하고 싶은 말을 비우면 자동으로 채운다 (제목은 '구하는 인원' = 필요 인원에서 모집자 본인을 뺀 수)
    title = p.title.strip() or f"{p.sport} {p.capacity - 1}명 구해요"
    note = p.note.strip() or DEFAULT_NOTE
    st = social.start_of({"date": p.date, "time": p.time})
    if not st:
        raise HTTPException(400, "날짜와 시간을 올바르게 입력하세요")
    p.date = st.strftime("%Y-%m-%d")   # '2027-1-5', '9:30' 같은 값도 고정 자릿수로 정규화해서 저장 (문자열 비교가 깨지지 않게)
    p.time = st.strftime("%H:%M")
    et = (p.end_time or "").strip()
    if et:
        try:
            et = datetime.strptime(et, "%H:%M").strftime("%H:%M")
        except ValueError:
            raise HTTPException(400, "종료 시간을 올바르게 입력하세요")
        if social.end_of({"date": p.date, "time": p.time, "end_time": et}) - st > timedelta(hours=8):
            raise HTTPException(400, "운동 시간은 최대 8시간까지 설정할 수 있어요")
    return title, note, want_txt, et, st


@app.post("/api/posts")
def new_post(p: PostIn, x_uid: Optional[int] = Depends(auth_uid)):
    me(x_uid)
    social.limit_or_429("post_new", x_uid, 10, 3600, "모집글을 너무 많이 올리고 있어요. 잠시 후 다시 시도하세요")
    title, note, want_txt, et, st = _validate_post(p)
    if st <= datetime.now():
        raise HTTPException(400, "시작 시각은 지금보다 뒤여야 해요")
    c = db()
    cur = c.execute("INSERT INTO posts(host_id,sport,title,date,time,place,capacity,level,note,created,host_level,place_addr,place_x,place_y,end_time,want) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (x_uid, p.sport, title, p.date, p.time, p.place.strip(), p.capacity,
                     p.level, note, datetime.now().isoformat(), p.host_level,
                     p.place_addr.strip()[:100], p.place_x[:20], p.place_y[:20], et, want_txt))
    c.commit()
    c.close()
    return {"id": cur.lastrowid}


@app.put("/api/posts/{pid}")
def edit_post(pid: int, p: PostIn, x_uid: Optional[int] = Depends(auth_uid)):
    """모집글 수정 (모집자 본인, 시작 전만). 종목은 못 바꾸고, 신청자가 있으면 수준 조건도 못 바꾼다. 인원은 현재 참가자 수 밑으로 못 줄인다."""
    me(x_uid)
    social.limit_or_429("post_edit", x_uid, 12, 3600, "모집글을 너무 자주 수정하고 있어요. 참가자에게 알림이 가니 잠시 후 다시 시도하세요")
    c = db()
    r = c.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
    if not r or r["host_id"] != x_uid:
        c.close()
        raise HTTPException(403, "수정 권한이 없습니다")
    st0 = social.start_of(r)
    if st0 and datetime.now() >= st0:
        c.close()
        raise HTTPException(400, "이미 시작된 모집은 수정할 수 없어요")
    members = [x["user_id"] for x in c.execute("SELECT user_id FROM joins WHERE post_id=?", (pid,))]
    p.sport = r["sport"]   # 종목 변경 불가
    if members:
        if r["sport"] not in FREE_SPORTS:
            p.level = r["level"]   # 신청자가 있으면 수준 조건 고정
            if p.host_level not in LEVELS:
                p.host_level = r["host_level"]
    try:
        title, note, want_txt, et, st = _validate_post(p)
    except HTTPException:
        c.close()
        raise
    if st <= datetime.now():
        c.close()
        raise HTTPException(400, "시작 시각은 지금보다 뒤여야 해요")
    if p.capacity < len(members) + 1:
        c.close()
        raise HTTPException(400, f"이미 {len(members) + 1}명이 참가 중이라 그보다 적게 줄일 수 없어요")
    c.execute("UPDATE posts SET title=?,date=?,time=?,end_time=?,place=?,place_addr=?,place_x=?,place_y=?,capacity=?,level=?,note=?,host_level=?,want=?,start_confirmed=NULL WHERE id=?",
              (title, p.date, p.time, et, p.place.strip(), p.place_addr.strip()[:100], p.place_x[:20], p.place_y[:20], p.capacity, p.level, note, p.host_level, want_txt, pid))
    c.commit()
    c.close()
    changed = []
    if (r["date"], r["time"]) != (p.date, p.time):
        changed.append("일시")
    if (r["place"] or "") != p.place.strip():
        changed.append("장소")
    if (r["capacity"] != p.capacity):
        changed.append("모집 인원")
    if changed:
        push.forget_post(pid, ["reminder"])   # 시작 시각이 바뀌었을 수 있으니 30분 전 알림을 다시 보낼 수 있게
        full = len(members) + 1 >= p.capacity
        if not full:
            push.forget_post(pid, ["confirmed"])
        for u in members:
            push.notify(u, pid, "reminder", "모집 정보가 변경됐어요",
                        f'‘{title}’ {"·".join(changed)}이(가) 바뀌었어요. {p.date} {p.time} · {p.place.strip()}', f"#/post/{pid}", dedup=False)
        if full:
            for u in [x_uid, *members]:
                push.notify(u, pid, "confirmed", "매칭이 확정되었어요 🎉", f'‘{title}’ 모집 인원이 모두 찼어요. {p.date} {p.time} · {p.place.strip()}', f"#/post/{pid}")
    return {"id": pid}


@app.post("/api/posts/{pid}/join")
def join(pid: int, j: JoinIn, x_uid: Optional[int] = Depends(auth_uid)):
    me(x_uid)
    social.limit_or_429("join", x_uid, 60, 3600)
    c = db()
    try:
        c.execute("BEGIN IMMEDIATE")   # 쓰기 잠금을 먼저 잡아 '마감 확인 → 등록'이 동시에 끼어들 수 없게 한다 (정원 초과 방지)
        r = c.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
        if not r:
            raise HTTPException(404, "모집글이 없습니다")
        if r["host_id"] == x_uid:
            raise HTTPException(400, "내가 쓴 모집글입니다")
        st0 = social.start_of(r)
        if st0 and datetime.now() >= st0:
            raise HTTPException(400, "이미 시작된 모집에는 신청할 수 없어요")
        if r["sport"] in FREE_SPORTS:   # 러닝·볼링: 수준 대신 내 페이스/에버리지(자유 입력, 비워도 됨)
            j.level = (j.level or "").strip()[:20]
        else:
            if j.level not in LEVELS:
                raise HTTPException(400, "내 수준을 선택하세요")
            ok_lv = allowed_levels(r["level"])
            if ok_lv and j.level not in ok_lv:
                raise HTTPException(400, "이 모집은 " + "·".join(ok_lv) + "만 참가할 수 있어요")
        o = post_out(c, r, x_uid)
        if o["joined"]:
            raise HTTPException(400, "이미 신청했습니다")
        if o["closed"]:
            raise HTTPException(400, "모집이 마감되었습니다")
        c.execute("INSERT INTO joins(post_id,user_id,level) VALUES(?,?,?)", (pid, x_uid, j.level))
        c.commit()
        members = [x["user_id"] for x in c.execute("SELECT user_id FROM joins WHERE post_id=?", (pid,))]
    finally:
        c.close()
    push.forget_user(pid, x_uid, "approved")  # 취소 후 재신청한 경우를 위해 이전 기록 정리
    push.on_join(dict(r), x_uid, members, r["host_id"])  # 승인 알림 + (인원이 찼으면) 매칭 확정 알림
    return {"ok": True}


@app.delete("/api/posts/{pid}/join")
def leave(pid: int, x_uid: Optional[int] = Depends(auth_uid)):
    me(x_uid)
    c = db()
    r = c.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
    st = social.start_of(r) if r else None
    if st and datetime.now() >= st:
        c.close()
        raise HTTPException(400, "운동이 시작된 뒤에는 신청을 취소할 수 없어요. 불참했다면 노쇼 신고가 접수될 수 있어요")
    before = c.execute("SELECT COUNT(*) FROM joins WHERE post_id=?", (pid,)).fetchone()[0] + 1
    cur = c.execute("DELETE FROM joins WHERE post_id=? AND user_id=?", (pid, x_uid))
    c.commit()
    c.close()
    if cur.rowcount:
        if r:
            social.late_cancel(dict(r), x_uid)  # 시작 3시간 이내 취소는 매너 점수 감점
        push.forget_user(pid, x_uid, "approved")
        if r and before >= r["capacity"]:  # 확정이 풀렸으니, 다시 차면 확정 알림을 새로 보낸다
            push.forget_post(pid, ["confirmed"])
    return {"ok": True}


@app.delete("/api/posts/{pid}")
def del_post(pid: int, x_uid: Optional[int] = Depends(auth_uid)):
    me(x_uid)
    c = db()
    r = c.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
    if not r or r["host_id"] != x_uid:
        c.close()
        raise HTTPException(403, "삭제 권한이 없습니다")
    members = [x["user_id"] for x in c.execute("SELECT user_id FROM joins WHERE post_id=?", (pid,))]
    for t in ("joins", "praises", "favs"):
        c.execute(f"DELETE FROM {t} WHERE post_id=?", (pid,))
    c.execute("DELETE FROM posts WHERE id=?", (pid,))
    c.commit()
    c.close()
    push.forget_post(pid)
    if f'{r["date"]} {r["time"]}' >= datetime.now().strftime("%Y-%m-%d %H:%M"):  # 이미 끝난 모집글 정리는 알리지 않는다
        push.on_cancel(dict(r), members)
    return {"ok": True}


def kakao_key():
    k = os.environ.get("KAKAO_REST_KEY", "").strip()
    if not k:
        try:
            k = open(os.path.join(BASE, ".kakao_key"), encoding="utf-8").read().strip()
        except OSError:
            k = ""
    return k


# 장소 검색 기준: 기본은 수원대학교 (환경변수로 바꿀 수 있다). 사용자가 원하면 브라우저가 알려준 내 위치를 기준으로 쓴다.
CAMPUS_X = os.environ.get("PLACE_CENTER_X", "126.976")   # 수원대학교 (카카오 지도 기준 경도)
CAMPUS_Y = os.environ.get("PLACE_CENTER_Y", "37.2088")   # 수원대학교 위도
NEAR_RADIUS = 20000                                      # 가까운 곳 검색 반경 (m, 카카오 최대 20km)
_place_rate = {}                                         # 사용자 id -> 최근 검색 시각들
_pcache = {}                                             # (검색어, x, y) -> (저장시각, 결과) — 같은 검색을 5분간 재사용해 카카오 호출을 줄인다


def _kakao(q, **kw):
    key = kakao_key()
    qs = urllib.parse.urlencode({"query": q, "size": 15, **kw})
    req = urllib.request.Request("https://dapi.kakao.com/v2/local/search/keyword.json?" + qs, headers={"Authorization": "KakaoAK " + key})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r).get("documents", [])


def _matches(d, q):
    """검색어의 모든 단어가 장소 이름·주소에 들어 있으면 '진짜 맞는' 결과로 본다."""
    hay = " ".join([d.get("place_name", ""), d.get("address_name", ""), d.get("road_address_name", "")]).lower()
    return all(t in hay for t in q.lower().split())


def rank_places(near, far, q, limit=8):
    """근처에서 이름이 맞는 곳(가까운 순) → 전국 검색 결과 → 근처의 나머지. 중복(id) 제거.
    예) '대운동장'은 근처에 맞는 곳이 많아 수원대학교 대운동장이 먼저, '강남역'은 근처에 맞는 곳이 없어 전국 결과(서울 강남역)가 먼저 나온다."""
    strong = [d for d in near if _matches(d, q)]
    weak = [d for d in near if not _matches(d, q)]
    out, seen = [], set()
    for d in strong + far + weak:
        k = d.get("id") or (d.get("place_name"), d.get("address_name"))
        if k in seen:
            continue
        seen.add(k)
        out.append(d)
        if len(out) >= limit:
            break
    return out


@app.get("/api/places")
def places(q: str = "", x: Optional[float] = None, y: Optional[float] = None, x_uid: Optional[int] = Depends(auth_uid)):
    """장소 자동완성: 카카오 로컬 키워드 검색 (키는 서버에만 둔다). 수원대학교(또는 내 위치) 기준 가까운 곳 우선."""
    me(x_uid)   # 카카오 일일 할당량 보호: 로그인한 사용자만, 사용자당 1분 30회
    q = q.strip()[:40]
    if len(q) < 2:
        return {"items": []}
    now_t = time.time()
    dq = _place_rate.setdefault(x_uid, deque())
    while dq and dq[0] < now_t - 60:
        dq.popleft()
    if len(dq) >= 30:
        raise HTTPException(429, "검색을 너무 자주 하고 있어요. 잠시 후 다시 시도하세요")
    dq.append(now_t)
    if not kakao_key():
        return {"items": [], "disabled": True}
    mine = x is not None and y is not None and 124 <= x <= 132 and 33 <= y <= 39   # 국내 좌표만 인정
    cx, cy = (f"{x:.4f}", f"{y:.4f}") if mine else (CAMPUS_X, CAMPUS_Y)
    ck = (q.lower(), cx, cy)
    hit = _pcache.get(ck)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    near, far, failed = [], [], 0
    try:
        near = _kakao(q, x=cx, y=cy, radius=NEAR_RADIUS, sort="distance")
    except Exception:
        failed += 1
    try:
        far = _kakao(q, x=cx, y=cy)   # 전국 검색: 반경 밖에 있는 곳(예: 서울 강남역)도 찾을 수 있게
    except Exception:
        failed += 1
    if failed == 2:
        return {"items": [], "error": True}
    out = {"base": "me" if mine else "campus",
           "items": [{"name": d["place_name"], "addr": d.get("road_address_name") or d.get("address_name", ""),
                      "cat": (d.get("category_name") or "").split(" > ")[-1], "x": d["x"], "y": d["y"],
                      "dist": int(d["distance"]) if str(d.get("distance", "")).isdigit() else None}
                     for d in rank_places(near, far, q)]}
    if len(_pcache) > 500:
        _pcache.clear()
    _pcache[ck] = (time.time(), out)
    return out


# ---------- 웹 푸시 ----------


class SubIn(BaseModel):
    endpoint: str
    keys: dict
    ua: str = ""


class EndpointIn(BaseModel):
    endpoint: str


class TestIn(BaseModel):
    delay: int = 0   # 초. 사이트를 닫고 기다려 볼 수 있게 0~60초 뒤 발송


_last_test = {}


@app.get("/api/push/config")
def push_config():
    return {"enabled": push.vapid()[0] is not None, "key": push.vapid()[1]}


@app.post("/api/push/subscribe")
def push_subscribe(s: SubIn, x_uid: Optional[int] = Depends(auth_uid)):
    me(x_uid)
    p256dh, auth = str(s.keys.get("p256dh", "")), str(s.keys.get("auth", ""))
    if not push.endpoint_ok(s.endpoint) or not p256dh or not auth or len(p256dh) > 200 or len(auth) > 100:
        raise HTTPException(400, "지원하지 않는 푸시 구독입니다")
    push.save_sub(x_uid, s.endpoint, p256dh, auth, s.ua)
    return push.get_prefs(x_uid)


@app.delete("/api/push/subscribe")
def push_unsubscribe(s: EndpointIn, x_uid: Optional[int] = Depends(auth_uid)):
    me(x_uid)
    push.drop_sub(x_uid, s.endpoint)
    return push.get_prefs(x_uid)


@app.get("/api/push/prefs")
def push_get_prefs(x_uid: Optional[int] = Depends(auth_uid)):
    me(x_uid)
    return push.get_prefs(x_uid)


@app.put("/api/push/prefs")
def push_put_prefs(d: dict, x_uid: Optional[int] = Depends(auth_uid)):
    me(x_uid)
    push.set_prefs(x_uid, {k: bool(v) for k, v in d.items() if k in push.KINDS})
    return push.get_prefs(x_uid)


@app.post("/api/push/test")
def push_test(t: TestIn, x_uid: Optional[int] = Depends(auth_uid)):
    """내 모든 기기로 테스트 알림 발송 (남용 방지: 사용자당 5초에 1번)"""
    me(x_uid)
    if push.vapid()[0] is None:
        raise HTTPException(503, "서버에 푸시 키(VAPID)가 설정되지 않았습니다")
    now = datetime.now().timestamp()
    if now - _last_test.get(x_uid, 0) < 5:
        raise HTTPException(429, "잠시 후 다시 시도하세요")
    _last_test[x_uid] = now
    if push.get_prefs(x_uid)["devices"] == 0:
        raise HTTPException(400, "이 계정에 등록된 기기가 없습니다. 먼저 알림을 켜 주세요")
    delay = max(0, min(60, t.delay))
    fire = lambda: push.notify(x_uid, 0, "test", "SU:PLAY 테스트 알림 🔔",
                               "알림이 잘 도착했어요! 눌러서 앱으로 이동해 보세요.", "#/", dedup=False, wait=True)
    if delay:
        import threading
        threading.Timer(delay, lambda: push._safe(fire)).start()
    else:
        fire()
    return {"ok": True, "delay": delay}


@app.get("/sw.js")
def service_worker():
    # 서비스 워커는 항상 최신본을 받아야 하고, 공개 주소(/<아이디>/)를 scope 로 쓰도록 상대 경로로 서빙한다
    return FileResponse(os.path.join(BASE, "static", "sw.js"), media_type="application/javascript",
                        headers={"Cache-Control": "no-cache"})


@app.get("/manifest.json")
def manifest():
    return FileResponse(os.path.join(BASE, "static", "manifest.json"), media_type="application/manifest+json",
                        headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=os.path.join(BASE, "static")), name="static")


@app.get("/")
def index():
    return FileResponse(os.path.join(BASE, "static", "index.html"))
