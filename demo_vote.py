"""데모용: '방금 끝난 확정 매치'를 만들어서 경기 후 매너 투표 흐름을 바로 볼 수 있게 한다.

  python demo_vote.py "<내 닉네임>"           # 데모 매치 2개 생성 (이미 있으면 새로 만든다) — 닉네임에 공백이 있으면 따옴표 필수
  python demo_vote.py "<내 닉네임>" --clean   # 데모로 만든 모든 데이터 삭제 (내 점수에 준 영향도 함께 제거)

만들어지는 것
  1) [데모] 방금 끝난 풋살  — 인원이 다 찬(확정) 매치, 1분 전에 종료  → 투표 안내 창 / 투표 화면 / 푸시 알림 확인용
  2) [데모] 인원 미달 농구   — 인원이 안 찬(미확정) 매치, 진행 중        → 매너 투표는 안 열리고 🚨 노쇼 신고만 되는 것 확인용
  함께하는 사람은 '데모-' 로 시작하는 가짜 계정이라 로그인할 수 없고, 투표·신고 결과는 데모 사람들에게만 반영된다.
  (1번에서 내가 한 투표는 가짜 계정의 점수에만 영향을 준다. 노쇼 신고를 눌러 가짜 계정이 노쇼가 돼도 실제 사용자에게는 영향이 없다.)
"""
import tz_kst  # noqa: F401  (한국 시각 고정)
import os, sqlite3, sys
from datetime import datetime, timedelta

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "suplay.db")
PREFIX = "데모-"
TITLES = ("[데모] 방금 끝난 풋살", "[데모] 인원 미달 농구")


def clean(c):
    users = [r[0] for r in c.execute("SELECT id FROM users WHERE nickname LIKE ?", (PREFIX + "%",))]
    posts = [r[0] for r in c.execute("SELECT id FROM posts WHERE title IN (?,?)", TITLES)]
    q = lambda ids: ",".join("?" * len(ids)) or "NULL"
    if posts:
        for t in ("joins", "favs", "noshow_reports", "manner_log", "notif_log"):
            c.execute(f"DELETE FROM {t} WHERE post_id IN ({q(posts)})", posts)
        c.execute(f"DELETE FROM posts WHERE id IN ({q(posts)})", posts)
    if users:
        c.execute(f"DELETE FROM manner_log WHERE user_id IN ({q(users)}) OR from_id IN ({q(users)})", users + users)
        c.execute(f"DELETE FROM messages WHERE from_id IN ({q(users)}) OR to_id IN ({q(users)})", users + users)
        c.execute(f"DELETE FROM users WHERE id IN ({q(users)})", users)
    return len(posts), len(users)


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit(__doc__)
    nick = args[0]
    c = sqlite3.connect(DB, timeout=15)
    me = c.execute("SELECT id FROM users WHERE nickname=?", (nick,)).fetchone()
    if not me:
        names = [r[0] for r in c.execute("SELECT nickname FROM users WHERE nickname NOT LIKE ? ORDER BY id", (PREFIX + "%",))]
        sys.exit(f"'{nick}' 닉네임의 사용자가 없어요. 가입된 닉네임: {', '.join(names)}")
    me = me[0]
    p, u = clean(c)
    if "--clean" in sys.argv:
        c.commit()
        print(f"데모 데이터를 삭제했어요 (모집 {p}개, 데모 계정 {u}개).")
        return
    demo = []
    for n in ("민수", "지아", "서준", "하린"):
        demo.append(c.execute("INSERT INTO users(nickname,sports,level) VALUES(?,?,?)", (PREFIX + n, '["풋살","농구"]', "중급자")).lastrowid)
    now = datetime.now()

    def post(title, sport, start, end, cap, host, members, confirmed):
        pid = c.execute("INSERT INTO posts(host_id,sport,title,date,time,end_time,place,capacity,level,note,created,host_level,start_confirmed) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (host, sport, title, start.strftime("%Y-%m-%d"), start.strftime("%H:%M"), end.strftime("%H:%M"), "수원대 대운동장", cap,
                         "누구나", "투표·신고 화면을 보기 위한 데모 모집글이에요.", now.isoformat(), "중급자", confirmed)).lastrowid
        for m in members:
            c.execute("INSERT INTO joins(post_id,user_id,level) VALUES(?,?,?)", (pid, m, "중급자"))
        return pid

    # 1) 확정(4/4) + 1분 전 종료 → 투표 안내 창과 투표 화면
    s1 = now - timedelta(hours=2, minutes=1)
    a = post(TITLES[0], "풋살", s1, s1 + timedelta(hours=2), 4, demo[0], [me, demo[1], demo[2]], 1)
    # 2) 미확정(3/6) + 진행 중 → 노쇼 신고만 가능
    s2 = now - timedelta(minutes=40)
    b = post(TITLES[1], "농구", s2, s2 + timedelta(hours=2), 6, demo[3], [me, demo[1]], 0)
    c.commit()
    print(f"""데모 매치를 만들었어요.

  1) {TITLES[0]}  (확정 · 방금 종료)   → #/post/{a}
  2) {TITLES[1]}  (미확정 · 진행 중)   → #/post/{b}

보는 방법
  - 사이트를 새로고침하면 "오늘 매치 어떠셨나요?" 창이 떠요 → [매너 점수 투표하러 가기]
  - 알림을 켜 둔 기기라면 30초 안에 같은 내용의 푸시 알림도 와요 (사이트를 닫아 두고 확인해 보세요)
  - 2번 모집글 상세에서는 투표 대신 🚨 노쇼 신고만 보여요
  - 끝나면:  python demo_vote.py "{nick}" --clean""")


if __name__ == "__main__":
    main()
