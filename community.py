"""커뮤니티: 글 · 좋아요 · 댓글.

글을 올리면 다른 사람이 좋아요를 누르고 댓글을 달 수 있다. 내 글에 댓글이 달리면 알림을 보낸다.
시각은 한국 시각(KST) 문자열 'MM-DD HH:MM' (기존 커뮤니티 글과 같은 형식).
"""
import tz_kst  # noqa: F401  (한국 시각 고정)
import os, sqlite3, time
from collections import defaultdict, deque
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel

import auth, push

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "suplay.db")
router = APIRouter(prefix="/api/community")

POST_MAX, COMMENT_MAX = 500, 200
POST_RATE, COMMENT_RATE = (5, 60), (15, 60)   # (횟수, 초) — 도배 방지
_rate = defaultdict(deque)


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


def _stamp():
    return datetime.now().strftime("%m-%d %H:%M")


def _limit(kind, uid, rule):
    now = time.time()
    q = _rate[(kind, uid)]
    while q and q[0] < now - rule[1]:
        q.popleft()
    if len(q) >= rule[0]:
        raise HTTPException(429, "너무 빨리 올리고 있어요. 잠시 후 다시 시도하세요")
    q.append(now)


def init():
    c = conn()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS community_likes(post_id INTEGER, user_id INTEGER, PRIMARY KEY(post_id, user_id));
    CREATE TABLE IF NOT EXISTS community_comments(
      id INTEGER PRIMARY KEY AUTOINCREMENT, post_id INTEGER NOT NULL, user_id INTEGER NOT NULL, body TEXT NOT NULL, created TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS community_comments_post ON community_comments(post_id, id);
    """)
    c.commit()
    c.close()


class BodyIn(BaseModel):
    body: str


_POST_SQL = ("SELECT c.id,c.user_id,c.body,c.created,u.nickname,"
             "(SELECT COUNT(*) FROM community_likes l WHERE l.post_id=c.id) AS likes,"
             "(SELECT COUNT(*) FROM community_comments m WHERE m.post_id=c.id) AS comments,"
             "EXISTS(SELECT 1 FROM community_likes l WHERE l.post_id=c.id AND l.user_id=?) AS liked "
             "FROM community c JOIN users u ON u.id=c.user_id")


def _post_out(r):
    d = dict(r)
    d["liked"] = bool(d["liked"])
    return d


@router.get("")
def list_posts(sort: str = "new", me_id=Depends(uid_dep)):
    """sort=new(최신순) | hot(인기순: 좋아요·댓글 많은 순)"""
    order = "(likes + comments) DESC, c.id DESC" if sort == "hot" else "c.id DESC"
    c = conn()
    rows = c.execute(f"{_POST_SQL} ORDER BY {order} LIMIT 100", (me_id or 0,)).fetchall()
    c.close()
    return [_post_out(r) for r in rows]


@router.post("")
def create_post(b: BodyIn, me_id=Depends(uid_dep)):
    need(me_id)
    body = b.body.strip()
    if not body or len(body) > POST_MAX:
        raise HTTPException(400, f"내용은 1~{POST_MAX}자로 입력하세요")
    _limit("post", me_id, POST_RATE)
    c = conn()
    cur = c.execute("INSERT INTO community(user_id,body,created) VALUES(?,?,?)", (me_id, body, _stamp()))
    c.commit()
    c.close()
    return {"id": cur.lastrowid}


@router.get("/{cid}")
def get_post(cid: int, me_id=Depends(uid_dep)):
    c = conn()
    r = c.execute(f"{_POST_SQL} WHERE c.id=?", (me_id or 0, cid)).fetchone()
    if not r:
        c.close()
        raise HTTPException(404, "글이 없습니다")
    cm = c.execute("SELECT m.id,m.user_id,m.body,m.created,u.nickname FROM community_comments m JOIN users u ON u.id=m.user_id "
                   "WHERE m.post_id=? ORDER BY m.id", (cid,)).fetchall()
    c.close()
    return {"post": _post_out(r), "comments": [dict(x) for x in cm]}


@router.delete("/{cid}")
def delete_post(cid: int, me_id=Depends(uid_dep)):
    need(me_id)
    c = conn()
    r = c.execute("SELECT user_id FROM community WHERE id=?", (cid,)).fetchone()
    if not r or r["user_id"] != me_id:
        c.close()
        raise HTTPException(403, "내가 쓴 글만 삭제할 수 있습니다")
    for t in ("community_likes", "community_comments"):
        c.execute(f"DELETE FROM {t} WHERE post_id=?", (cid,))
    c.execute("DELETE FROM community WHERE id=?", (cid,))
    c.commit()
    c.close()
    return {"ok": True}


def _like_state(c, cid, me_id):
    return {"likes": c.execute("SELECT COUNT(*) FROM community_likes WHERE post_id=?", (cid,)).fetchone()[0],
            "liked": bool(c.execute("SELECT 1 FROM community_likes WHERE post_id=? AND user_id=?", (cid, me_id)).fetchone())}


@router.post("/{cid}/like")
def like(cid: int, me_id=Depends(uid_dep)):
    need(me_id)
    c = conn()
    if not c.execute("SELECT 1 FROM community WHERE id=?", (cid,)).fetchone():
        c.close()
        raise HTTPException(404, "글이 없습니다")
    c.execute("INSERT OR IGNORE INTO community_likes VALUES(?,?)", (cid, me_id))
    c.commit()
    out = _like_state(c, cid, me_id)
    c.close()
    return out


@router.delete("/{cid}/like")
def unlike(cid: int, me_id=Depends(uid_dep)):
    need(me_id)
    c = conn()
    c.execute("DELETE FROM community_likes WHERE post_id=? AND user_id=?", (cid, me_id))
    c.commit()
    out = _like_state(c, cid, me_id)
    c.close()
    return out


@router.post("/{cid}/comments")
def add_comment(cid: int, b: BodyIn, me_id=Depends(uid_dep)):
    need(me_id)
    body = b.body.strip()
    if not body or len(body) > COMMENT_MAX:
        raise HTTPException(400, f"댓글은 1~{COMMENT_MAX}자로 입력하세요")
    c = conn()
    post = c.execute("SELECT user_id FROM community WHERE id=?", (cid,)).fetchone()
    if not post:
        c.close()
        raise HTTPException(404, "글이 없습니다")
    _limit("comment", me_id, COMMENT_RATE)
    cur = c.execute("INSERT INTO community_comments(post_id,user_id,body,created) VALUES(?,?,?,?)", (cid, me_id, body, _stamp()))
    c.commit()
    nick = c.execute("SELECT nickname FROM users WHERE id=?", (me_id,)).fetchone()["nickname"]
    n = c.execute("SELECT COUNT(*) FROM community_comments WHERE post_id=?", (cid,)).fetchone()[0]
    c.close()
    if post["user_id"] != me_id:   # 내 글에 다른 사람이 댓글을 달면 알림
        push.notify(post["user_id"], cid, "community", f"{nick}님이 댓글을 남겼어요", body[:60], f"#/comm/{cid}", dedup=False)
    return {"id": cur.lastrowid, "comments": n}


@router.delete("/{cid}/comments/{mid}")
def delete_comment(cid: int, mid: int, me_id=Depends(uid_dep)):
    """댓글 작성자 또는 글 작성자가 삭제할 수 있다."""
    need(me_id)
    c = conn()
    r = c.execute("SELECT m.user_id AS cu, p.user_id AS pu FROM community_comments m JOIN community p ON p.id=m.post_id "
                  "WHERE m.id=? AND m.post_id=?", (mid, cid)).fetchone()
    if not r or me_id not in (r["cu"], r["pu"]):
        c.close()
        raise HTTPException(403, "삭제 권한이 없습니다")
    c.execute("DELETE FROM community_comments WHERE id=?", (mid,))
    c.commit()
    c.close()
    return {"ok": True}
