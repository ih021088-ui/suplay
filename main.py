import sqlite3, json, os, urllib.request, urllib.parse
from datetime import datetime
from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import FileResponse
from pydantic import BaseModel
from typing import Optional

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "suplay.db")
SPORTS = ["축구", "풋살", "농구", "배드민턴", "러닝"]
LEVELS = ["선수 출신", "숙련자", "중급자", "초급자", "입문자"]  # PDF: 선출›비선출›취미›관심›처음

app = FastAPI()


def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init():
    c = db()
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
    for tbl, col in (("joins", "level"), ("posts", "host_level"), ("posts", "place_addr"), ("posts", "place_x"), ("posts", "place_y")):
        cols = [r[1] for r in c.execute(f"PRAGMA table_info({tbl})")]
        if col not in cols:
            c.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} TEXT")
    c.execute("UPDATE joins SET level=(SELECT level FROM users WHERE id=joins.user_id) WHERE level IS NULL")
    c.execute("UPDATE posts SET host_level=(SELECT level FROM users WHERE id=posts.host_id) WHERE host_level IS NULL")
    c.commit()
    c.close()


init()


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


def user_out(u):
    return {"id": u["id"], "nickname": u["nickname"], "sports": json.loads(u["sports"]),
            "level": u["level"], "details": json.loads(u["details"]), "manner": u["manner"]}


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


class JoinIn(BaseModel):
    level: str


class Say(BaseModel):
    body: str


@app.get("/api/meta")
def meta():
    return {"sports": SPORTS, "levels": LEVELS}


@app.post("/api/signup")
def signup(p: Profile):
    nick = (p.nickname or "").strip()
    if not (1 <= len(nick) <= 12):
        raise HTTPException(400, "닉네임은 1~12자로 입력하세요")
    if p.level not in LEVELS:
        raise HTTPException(400, "운동 수준이 올바르지 않습니다")
    c = db()
    try:
        cur = c.execute("INSERT INTO users(nickname,sports,level,details) VALUES(?,?,?,?)",
                        (nick, json.dumps([s for s in p.sports if s in SPORTS], ensure_ascii=False),
                         p.level, json.dumps(p.details, ensure_ascii=False)))
        c.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(409, "이미 사용 중인 닉네임입니다")
    u = c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
    c.close()
    return user_out(u)


@app.post("/api/login")
def login(p: Profile):
    c = db()
    u = c.execute("SELECT * FROM users WHERE nickname=?", ((p.nickname or "").strip(),)).fetchone()
    c.close()
    if not u:
        raise HTTPException(404, "없는 닉네임입니다. 회원가입을 해주세요")
    return user_out(u)


@app.get("/api/me")
def get_me(x_uid: Optional[int] = Header(None)):
    return user_out(me(x_uid))


@app.put("/api/me")
def put_me(p: Profile, x_uid: Optional[int] = Header(None)):
    me(x_uid)
    if p.level not in LEVELS:
        raise HTTPException(400, "운동 수준이 올바르지 않습니다")
    c = db()
    c.execute("UPDATE users SET sports=?,level=?,details=? WHERE id=?",
              (json.dumps([s for s in p.sports if s in SPORTS], ensure_ascii=False), p.level,
               json.dumps(p.details, ensure_ascii=False), x_uid))
    c.commit()
    u = c.execute("SELECT * FROM users WHERE id=?", (x_uid,)).fetchone()
    c.close()
    return user_out(u)


def post_out(c, r, uid=None):
    members = c.execute("SELECT u.id,u.nickname,j.level,u.manner FROM joins j JOIN users u ON u.id=j.user_id "
                        "WHERE j.post_id=?", (r["id"],)).fetchall()
    host = c.execute("SELECT nickname,level,manner FROM users WHERE id=?", (r["host_id"],)).fetchone()
    count = len(members) + 1  # 모집자 포함
    past = f'{r["date"]} {r["time"]}' < datetime.now().strftime("%Y-%m-%d %H:%M")
    praised = []
    if uid:
        praised = [x["to_id"] for x in c.execute(
            "SELECT to_id FROM praises WHERE post_id=? AND from_id=?", (r["id"], uid))]
    fav_count = c.execute("SELECT COUNT(*) FROM favs WHERE post_id=?", (r["id"],)).fetchone()[0]
    faved = bool(uid) and bool(c.execute("SELECT 1 FROM favs WHERE post_id=? AND user_id=?", (r["id"], uid)).fetchone())
    return {"fav_count": fav_count, "faved": faved, "id": r["id"], "host_id": r["host_id"], "host": host["nickname"], "host_level": r["host_level"] or host["level"],
            "sport": r["sport"], "title": r["title"], "date": r["date"], "time": r["time"],
            "place": r["place"], "place_addr": r["place_addr"] or "", "place_x": r["place_x"] or "", "place_y": r["place_y"] or "",
            "capacity": r["capacity"], "count": count, "level": r["level"], "levels": allowed_levels(r["level"]),
            "note": r["note"], "closed": count >= r["capacity"], "past": past,
            "joined": bool(uid) and any(m["id"] == uid for m in members),
            "members": [{"id": m["id"], "nickname": m["nickname"], "level": m["level"], "manner": m["manner"]}
                        for m in members],
            "praised": praised}


@app.get("/api/posts")
def posts(sport: Optional[str] = None, x_uid: Optional[int] = Header(None)):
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
def one_post(pid: int, x_uid: Optional[int] = Header(None)):
    c = db()
    r = c.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
    if not r:
        raise HTTPException(404, "모집글이 없습니다")
    o = post_out(c, r, x_uid)
    c.close()
    return o


@app.post("/api/posts/{pid}/fav")
def fav(pid: int, x_uid: Optional[int] = Header(None)):
    me(x_uid)
    c = db()
    c.execute("INSERT OR IGNORE INTO favs VALUES(?,?)", (pid, x_uid))
    c.commit()
    c.close()
    return {"ok": True}


@app.delete("/api/posts/{pid}/fav")
def unfav(pid: int, x_uid: Optional[int] = Header(None)):
    me(x_uid)
    c = db()
    c.execute("DELETE FROM favs WHERE post_id=? AND user_id=?", (pid, x_uid))
    c.commit()
    c.close()
    return {"ok": True}


@app.post("/api/posts")
def new_post(p: PostIn, x_uid: Optional[int] = Header(None)):
    me(x_uid)
    if p.sport not in SPORTS:
        raise HTTPException(400, "종목이 올바르지 않습니다")
    if not p.title.strip() or not p.place.strip():
        raise HTTPException(400, "제목과 장소를 입력하세요")
    if p.host_level not in LEVELS:
        raise HTTPException(400, "내 수준을 선택하세요")
    want = [x for x in LEVELS if x in {t.strip() for t in p.level.split(",")}]  # 순서 정규화
    if p.level.strip() not in ("", "누구나") and not want:
        raise HTTPException(400, "모집할 수준이 올바르지 않습니다")
    if want and p.host_level not in want:
        raise HTTPException(400, "내 수준이 모집 수준에 포함되어야 합니다")
    p.level = ",".join(want) if want else "누구나"
    if not (2 <= p.capacity <= 50):
        raise HTTPException(400, "필요 인원은 2~50명 (모집자 포함)입니다")
    c = db()
    cur = c.execute("INSERT INTO posts(host_id,sport,title,date,time,place,capacity,level,note,created,host_level,place_addr,place_x,place_y) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (x_uid, p.sport, p.title.strip(), p.date, p.time, p.place.strip(), p.capacity,
                     p.level, p.note.strip(), datetime.now().isoformat(), p.host_level,
                     p.place_addr.strip()[:100], p.place_x[:20], p.place_y[:20]))
    c.commit()
    c.close()
    return {"id": cur.lastrowid}


@app.post("/api/posts/{pid}/join")
def join(pid: int, j: JoinIn, x_uid: Optional[int] = Header(None)):
    me(x_uid)
    if j.level not in LEVELS:
        raise HTTPException(400, "내 수준을 선택하세요")
    c = db()
    r = c.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
    if not r:
        raise HTTPException(404, "모집글이 없습니다")
    if r["host_id"] == x_uid:
        raise HTTPException(400, "내가 쓴 모집글입니다")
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
    c.close()
    return {"ok": True}


@app.delete("/api/posts/{pid}/join")
def leave(pid: int, x_uid: Optional[int] = Header(None)):
    me(x_uid)
    c = db()
    c.execute("DELETE FROM joins WHERE post_id=? AND user_id=?", (pid, x_uid))
    c.commit()
    c.close()
    return {"ok": True}


@app.delete("/api/posts/{pid}")
def del_post(pid: int, x_uid: Optional[int] = Header(None)):
    me(x_uid)
    c = db()
    r = c.execute("SELECT host_id FROM posts WHERE id=?", (pid,)).fetchone()
    if not r or r["host_id"] != x_uid:
        raise HTTPException(403, "삭제 권한이 없습니다")
    for t in ("joins", "praises", "favs"):
        c.execute(f"DELETE FROM {t} WHERE post_id=?", (pid,))
    c.execute("DELETE FROM posts WHERE id=?", (pid,))
    c.commit()
    c.close()
    return {"ok": True}


@app.post("/api/posts/{pid}/praise/{to}")
def praise(pid: int, to: int, x_uid: Optional[int] = Header(None)):
    """운동 매너 점수: 같은 모집에 참여한 사람끼리 1회 칭찬."""
    me(x_uid)
    c = db()
    r = c.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
    if not r:
        raise HTTPException(404, "모집글이 없습니다")
    ids = {r["host_id"]} | {x["user_id"] for x in c.execute("SELECT user_id FROM joins WHERE post_id=?", (pid,))}
    if x_uid not in ids or to not in ids or to == x_uid:
        raise HTTPException(400, "같은 모집에 참여한 다른 사람만 칭찬할 수 있습니다")
    try:
        c.execute("INSERT INTO praises VALUES(?,?,?)", (pid, x_uid, to))
    except sqlite3.IntegrityError:
        raise HTTPException(400, "이미 칭찬했습니다")
    c.execute("UPDATE users SET manner=manner+1 WHERE id=?", (to,))
    c.commit()
    c.close()
    return {"ok": True}


@app.get("/api/community")
def get_comm():
    c = db()
    rows = c.execute("SELECT c.id,c.user_id,c.body,c.created,u.nickname FROM community c "
                     "JOIN users u ON u.id=c.user_id ORDER BY c.id DESC LIMIT 100").fetchall()
    c.close()
    return [dict(r) for r in rows]


@app.post("/api/community")
def post_comm(s: Say, x_uid: Optional[int] = Header(None)):
    me(x_uid)
    body = s.body.strip()
    if not body or len(body) > 300:
        raise HTTPException(400, "내용은 1~300자로 입력하세요")
    c = db()
    c.execute("INSERT INTO community(user_id,body,created) VALUES(?,?,?)",
              (x_uid, body, datetime.now().strftime("%m-%d %H:%M")))
    c.commit()
    c.close()
    return {"ok": True}


@app.delete("/api/community/{cid}")
def del_comm(cid: int, x_uid: Optional[int] = Header(None)):
    me(x_uid)
    c = db()
    r = c.execute("SELECT user_id FROM community WHERE id=?", (cid,)).fetchone()
    if not r or r["user_id"] != x_uid:
        raise HTTPException(403, "내가 쓴 글만 삭제할 수 있습니다")
    c.execute("DELETE FROM community WHERE id=?", (cid,))
    c.commit()
    c.close()
    return {"ok": True}


def kakao_key():
    k = os.environ.get("KAKAO_REST_KEY", "").strip()
    if not k:
        try:
            k = open(os.path.join(BASE, ".kakao_key"), encoding="utf-8").read().strip()
        except OSError:
            k = ""
    return k


@app.get("/api/places")
def places(q: str = ""):
    """장소 자동완성: 카카오 로컬 키워드 검색 (키는 서버에만 둔다)"""
    q = q.strip()[:40]
    if len(q) < 2:
        return {"items": []}
    key = kakao_key()
    if not key:
        return {"items": [], "disabled": True}
    req = urllib.request.Request(
        "https://dapi.kakao.com/v2/local/search/keyword.json?size=8&query=" + urllib.parse.quote(q),
        headers={"Authorization": "KakaoAK " + key})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            docs = json.load(r).get("documents", [])
    except Exception:
        return {"items": [], "error": True}
    return {"items": [{"name": d["place_name"], "addr": d.get("road_address_name") or d.get("address_name", ""),
                       "cat": (d.get("category_name") or "").split(" > ")[-1], "x": d["x"], "y": d["y"]} for d in docs]}


@app.get("/")
def index():
    return FileResponse(os.path.join(BASE, "static", "index.html"))
