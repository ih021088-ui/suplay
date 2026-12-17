"""학교 메일 인증 + 비밀번호 로그인.

- 가입·비밀번호 재설정: 학교 메일로 6자리 코드를 보내 확인한다. 이후 로그인은 메일(아이디)+비밀번호(scrypt 해시 저장). 메일 주소 자체는 저장하지 않고,
  서버 비밀값(pepper)을 섞은 HMAC 해시만 저장한다 (공개 서버에 학번이 남지 않고, 한 학생당 계정 1개를 보장).
- 로그인 증명: 서버가 발급한 무작위 세션 토큰 (DB 에는 해시만 저장). 클라이언트가 보내는 숫자 ID 는 더 이상 믿지 않는다.
- 비밀 값은 환경변수 또는 gitignore 된 파일에서만 읽는다:
    AUTH_PEPPER (없으면 .auth_pepper 를 자동 생성)
    SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASSWORD / SMTP_FROM  (또는 .smtp.json)
    AUTH_EMAIL_DOMAINS (기본 suwon.ac.kr, 쉼표로 여러 개)
    AUTH_DEV_CODE_LOG=1  → 메일 대신 서버 로그에 코드를 출력 (개발·시연용, 공개 운영에서는 끌 것)
"""
import base64, hashlib, hmac, json, os, re, secrets, smtplib, sqlite3, ssl, stat, threading, time
from collections import deque
from email.message import EmailMessage
from datetime import datetime, timedelta
from email.utils import formataddr
from fastapi import HTTPException

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "suplay.db")
CODE_TTL = 600          # 코드 유효 10분
MAX_TRIES = 5           # 코드 하나당 틀릴 수 있는 횟수
RESEND_GAP = 60         # 같은 메일로 재발송 최소 간격(초)
MAX_PER_HOUR = 5        # 같은 메일로 시간당 발송 한도
GLOBAL_PER_HOUR = 150   # 서버 전체 시간당 발송 한도 (메일 계정 남용 방지)
TICKET_TTL = 900        # 코드 확인 후 가입을 마칠 수 있는 시간 15분
SESSION_DAYS = 60
LOGIN_MAX_FAILS = 5     # 로그인 연속 실패 허용 횟수
LOGIN_LOCK = 900        # 초과 시 15분 잠금
PW_MIN, PW_MAX = 8, 128

_sends = deque()
_lock = threading.Lock()


def conn():
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    return c


def init():
    c = conn()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS auth_codes(
      email_hash TEXT PRIMARY KEY, code_hash TEXT NOT NULL, expires INTEGER NOT NULL, tries INTEGER DEFAULT 0,
      last_sent INTEGER NOT NULL, win_start INTEGER NOT NULL, win_count INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS auth_tickets(
      ticket_hash TEXT PRIMARY KEY, email_hash TEXT NOT NULL, expires INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS sessions(
      token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
    CREATE TABLE IF NOT EXISTS auth_fails(
      email_hash TEXT PRIMARY KEY, fails INTEGER DEFAULT 0, last_fail INTEGER DEFAULT 0, locked_until INTEGER DEFAULT 0);
    """)
    if "email_hash" not in [r[1] for r in c.execute("PRAGMA table_info(users)")]:
        c.execute("ALTER TABLE users ADD COLUMN email_hash TEXT")
    if "password_hash" not in [r[1] for r in c.execute("PRAGMA table_info(users)")]:
        c.execute("ALTER TABLE users ADD COLUMN password_hash TEXT")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_email_hash ON users(email_hash) WHERE email_hash IS NOT NULL")
    c.commit()
    c.close()


# ---------- 비밀값 ----------
_pepper = None


def pepper():
    global _pepper
    if _pepper is None:
        v = os.environ.get("AUTH_PEPPER", "").strip()
        path = os.path.join(BASE, ".auth_pepper")
        if not v:
            try:
                v = open(path, encoding="utf-8").read().strip()
            except OSError:
                v = secrets.token_urlsafe(48)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
                with os.fdopen(fd, "w") as f:
                    f.write(v)
        _pepper = v.encode()
    return _pepper


def H(kind, s):
    return hmac.new(pepper(), (kind + ":" + s).encode(), hashlib.sha256).hexdigest()


def domains():
    return [d.strip().lower() for d in os.environ.get("AUTH_EMAIL_DOMAINS", "suwon.ac.kr").split(",") if d.strip()]


def norm_email(raw):
    e = (raw or "").strip().lower()
    m = re.fullmatch(r"([a-z0-9][a-z0-9._+-]{0,63})@([a-z0-9.-]+)", e)
    if not m or m.group(2) not in domains():
        return None
    local = m.group(1).split("+", 1)[0]   # 'abc+1@학교' 같은 별칭은 같은 사서함이다 → 한 학생이 계정을 여러 개 만드는 것을 막는다
    if not local:
        return None
    return f"{local}@{m.group(2)}"


def raw_email(raw):
    """별칭(+)을 떼기 전의 주소 — 별칭 차단 이전에 가입한 계정이 로그인할 수 있게 하는 용도로만 쓴다."""
    e = (raw or "").strip().lower()
    return e if re.fullmatch(r"([a-z0-9][a-z0-9._+-]{0,63})@([a-z0-9.-]+)", e) else None


# ---------- 메일 발송 ----------
def smtp_conf():
    d = {k: os.environ.get(k, "").strip() for k in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM")}
    if not d["SMTP_HOST"]:
        try:
            j = json.load(open(os.path.join(BASE, ".smtp.json"), encoding="utf-8"))
            d = {k: str(j.get(k.lower().replace("smtp_", ""), "")) for k in d}
        except (OSError, ValueError):
            pass
    return d if d["SMTP_HOST"] and d["SMTP_USER"] and d["SMTP_PASSWORD"] else None


def dev_log():
    return os.environ.get("AUTH_DEV_CODE_LOG", "") == "1"


def mail_ready():
    return smtp_conf() is not None or dev_log()


def send_code(to, code):
    cf = smtp_conf()
    if cf is None:
        if dev_log():
            print(f"[auth-dev] 인증 코드 {code} (대상 메일은 로그에 남기지 않음)", flush=True)
            return
        raise RuntimeError("메일 발송 설정이 없습니다")
    msg = EmailMessage()
    msg["Subject"] = f"[SU:PLAY] 인증 코드 {code}"
    msg["From"] = formataddr(("SU:PLAY", cf["SMTP_FROM"] or cf["SMTP_USER"]))
    msg["To"] = to
    msg.set_content(f"SU:PLAY 인증 코드: {code}\n\n10분 안에 입력해 주세요. 본인이 요청하지 않았다면 무시하세요.\n"
                    "(이 코드를 다른 사람에게 알려주지 마세요.)")
    port = int(cf["SMTP_PORT"] or 587)
    ctx = ssl.create_default_context()
    if port == 465:
        s = smtplib.SMTP_SSL(cf["SMTP_HOST"], port, timeout=15, context=ctx)
    else:
        s = smtplib.SMTP(cf["SMTP_HOST"], port, timeout=15)
        s.starttls(context=ctx)
    with s:
        s.login(cf["SMTP_USER"], cf["SMTP_PASSWORD"])
        s.send_message(msg)


# ---------- 코드 요청 / 확인 ----------
class AuthError(Exception):
    def __init__(self, status, msg):
        self.status, self.msg = status, msg


def request_code(email):
    now = int(time.time())
    eh = H("email", email)
    with _lock:
        while _sends and _sends[0] < now - 3600:
            _sends.popleft()
        if len(_sends) >= GLOBAL_PER_HOUR:
            raise AuthError(429, "요청이 너무 많아요. 잠시 후 다시 시도하세요")
        c = conn()
        try:
            r = c.execute("SELECT * FROM auth_codes WHERE email_hash=?", (eh,)).fetchone()
            win_start, win_count = (r["win_start"], r["win_count"]) if r and r["win_start"] > now - 3600 else (now, 0)
            if r and now - r["last_sent"] < RESEND_GAP:
                raise AuthError(429, f"{RESEND_GAP - (now - r['last_sent'])}초 뒤에 다시 요청할 수 있어요")
            if win_count >= MAX_PER_HOUR:
                raise AuthError(429, "인증 요청이 너무 많아요. 1시간 뒤에 다시 시도하세요")
            code = f"{secrets.randbelow(10**6):06d}"
            c.execute("INSERT INTO auth_codes(email_hash,code_hash,expires,tries,last_sent,win_start,win_count) VALUES(?,?,?,?,?,?,?) "
                      "ON CONFLICT(email_hash) DO UPDATE SET code_hash=excluded.code_hash,expires=excluded.expires,tries=0,"
                      "last_sent=excluded.last_sent,win_start=excluded.win_start,win_count=excluded.win_count",
                      (eh, H("code", eh + code), now + CODE_TTL, 0, now, win_start, win_count + 1))
            c.commit()
        finally:
            c.close()
        _sends.append(now)
    try:
        send_code(email, code)
    except Exception as e:
        print(f"[auth] 메일 발송 실패 {type(e).__name__}: {str(e)[:150]}", flush=True)
        c = conn(); c.execute("DELETE FROM auth_codes WHERE email_hash=?", (eh,)); c.commit(); c.close()
        raise AuthError(502, "인증 메일을 보내지 못했어요. 잠시 후 다시 시도하세요")


def verify_code(email, code):
    """성공하면 email_hash 를 돌려준다."""
    now = int(time.time())
    eh = H("email", email)
    c = conn()
    try:
        # 시도 한 번을 '먼저' 원자적으로 차감한다 (읽고 → 비교하고 → 올리는 방식은 동시 요청으로 5회 제한을 우회할 수 있다)
        cur = c.execute("UPDATE auth_codes SET tries=tries+1 WHERE email_hash=? AND tries<? AND expires>=?", (eh, MAX_TRIES, now))
        c.commit()
        if cur.rowcount == 0:
            r = c.execute("SELECT expires,tries FROM auth_codes WHERE email_hash=?", (eh,)).fetchone()
            if not r or r["expires"] < now:
                raise AuthError(400, "코드가 없거나 만료됐어요. 새 코드를 받아주세요")
            raise AuthError(429, "시도 횟수를 넘었어요. 새 코드를 받아주세요")
        r = c.execute("SELECT code_hash,tries FROM auth_codes WHERE email_hash=?", (eh,)).fetchone()
        if not r or not hmac.compare_digest(r["code_hash"], H("code", eh + (code or "").strip())):
            raise AuthError(400, f"코드가 맞지 않아요 ({max(0, MAX_TRIES - (r['tries'] if r else MAX_TRIES))}번 남음)")
        # 한 번 쓴 코드는 폐기 — 동시에 같은 코드로 두 번 통과하지 못하게 삭제에 성공한 쪽만 인정한다
        if c.execute("DELETE FROM auth_codes WHERE email_hash=? AND code_hash=?", (eh, r["code_hash"])).rowcount == 0:
            raise AuthError(400, "코드가 없거나 만료됐어요. 새 코드를 받아주세요")
        c.commit()
        return eh
    finally:
        c.close()


# ---------- 비밀번호 ----------
def _b64(b):
    return base64.b64encode(b).decode()


# 흔히 쓰는 비밀번호 (소문자 기준). 로그인 잠금이 있어도 이런 값은 며칠 안에 뚫린다.
COMMON_PW = {
    "password", "password1", "password12", "password123", "passw0rd", "p@ssw0rd", "p@ssword", "qwerty123", "qwertyui", "qwertyuiop",
    "qwer1234", "asdf1234", "zxcv1234", "asdfghjk", "1q2w3e4r", "1q2w3e4r5t", "1qaz2wsx", "q1w2e3r4", "abcd1234", "abc12345", "abcdefgh",
    "iloveyou", "iloveyou1", "welcome1", "welcome123", "admin123", "admin1234", "letmein1", "monkey123", "dragon123", "football1",
    "11111111", "00000000", "12345678", "123456789", "1234567890", "12341234", "87654321", "123123123", "112233445", "1111111111",
    "aaaaaaaa", "aaaa1111", "a1234567", "a12345678", "a1b2c3d4", "test1234", "suwon1234", "suwon123", "suplay123", "suplay1234",
    "password!", "password1!", "password@1", "passw0rd!", "welcome1!", "admin123!", "qwerty123!", "qwer1234!", "abcd1234!", "p@ssw0rd1", "p@ssw0rd!", "dkssud123", "tkfkdgo1", "rlarudals", "qkrtjdgus", "dltmxm123", "kakao1234", "naver1234", "love1234", "pass1234", "pass12345",
}


def valid_pw(pw, email=""):
    if not isinstance(pw, str) or len(pw) < PW_MIN:
        raise AuthError(400, f"비밀번호는 {PW_MIN}자 이상이어야 해요")
    if len(pw) > PW_MAX:
        raise AuthError(400, f"비밀번호는 {PW_MAX}자 이하여야 해요")
    if not any("A" <= ch <= "Z" for ch in pw):
        raise AuthError(400, "비밀번호에 영문 대문자를 1개 이상 넣어 주세요")
    if not any(not ch.isalnum() and not ch.isspace() for ch in pw):
        raise AuthError(400, "비밀번호에 특수기호(! @ # $ 등)를 1개 이상 넣어 주세요")
    if len(set(pw)) < 4 or pw.lower() in COMMON_PW:
        raise AuthError(400, "너무 흔한 비밀번호예요. 다른 비밀번호를 정해 주세요")
    if email and pw.lower() in (email.lower(), email.split("@")[0].lower()):
        raise AuthError(400, "비밀번호를 메일 주소(학번)와 다르게 정해 주세요")


def hash_pw(pw):
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32, maxmem=64 * 1024 * 1024)
    return f"scrypt$14$8$1${_b64(salt)}${_b64(h)}"


_dummy = None


def check_pw(pw, stored):
    """stored 가 없으면(없는 계정) 가짜 해시로 같은 시간을 써서, 응답 시간으로 가입 여부를 알아내지 못하게 한다."""
    global _dummy
    if not stored:
        _dummy = _dummy or hash_pw("dummy-password")
        stored, pw = _dummy, (pw or "") + "\0"
    try:
        _, n, r, p, salt, h = stored.split("$")
        got = hashlib.scrypt((pw or "").encode(), salt=base64.b64decode(salt), n=2 ** int(n), r=int(r), p=int(p),
                             dklen=32, maxmem=64 * 1024 * 1024)
        return hmac.compare_digest(got, base64.b64decode(h))
    except Exception:
        return False


def check_lock(eh):
    r = (lambda c: (c.execute("SELECT locked_until FROM auth_fails WHERE email_hash=?", (eh,)).fetchone(), c.close())[0])(conn())
    now = int(time.time())
    if r and r["locked_until"] > now:
        raise AuthError(429, f"로그인 시도가 너무 많아요. {-(-(r['locked_until'] - now) // 60)}분 뒤에 다시 시도하거나 '비밀번호를 잊었어요'를 이용하세요")


def record_fail(eh):
    now = int(time.time())
    c = conn()
    r = c.execute("SELECT * FROM auth_fails WHERE email_hash=?", (eh,)).fetchone()
    fails = (r["fails"] + 1) if r and r["last_fail"] > now - LOGIN_LOCK else 1
    lock = now + LOGIN_LOCK if fails >= LOGIN_MAX_FAILS else 0
    c.execute("INSERT INTO auth_fails VALUES(?,?,?,?) ON CONFLICT(email_hash) DO UPDATE SET fails=?,last_fail=?,locked_until=?",
              (eh, 0 if lock else fails, now, lock, 0 if lock else fails, now, lock))
    c.commit()
    c.close()


def clear_fail(eh):
    c = conn(); c.execute("DELETE FROM auth_fails WHERE email_hash=?", (eh,)); c.commit(); c.close()


def end_user_sessions(uid):
    c = conn(); c.execute("DELETE FROM sessions WHERE user_id=?", (uid,)); c.commit(); c.close()


# ---------- 가입 티켓 / 세션 ----------
def make_ticket(eh):
    t = secrets.token_urlsafe(32)
    c = conn()
    c.execute("DELETE FROM auth_tickets WHERE expires<?", (int(time.time()),))
    c.execute("INSERT INTO auth_tickets VALUES(?,?,?)", (H("ticket", t), eh, int(time.time()) + TICKET_TTL))
    c.commit()
    c.close()
    return t


def use_ticket(t):
    c = conn()
    r = c.execute("SELECT * FROM auth_tickets WHERE ticket_hash=?", (H("ticket", t or ""),)).fetchone()
    c.close()
    if not r or r["expires"] < int(time.time()):
        raise AuthError(400, "인증이 만료됐어요. 처음부터 다시 진행해 주세요")
    return r["email_hash"]


def burn_ticket(t):
    c = conn(); c.execute("DELETE FROM auth_tickets WHERE ticket_hash=?", (H("ticket", t or ""),)); c.commit(); c.close()


def new_session(uid):
    tok = secrets.token_urlsafe(32)
    now = int(time.time())
    c = conn()
    c.execute("DELETE FROM sessions WHERE expires<?", (now,))
    c.execute("INSERT INTO sessions VALUES(?,?,?)", (H("session", tok), uid, now + SESSION_DAYS * 86400))
    c.commit()
    c.close()
    return tok



def ban_days(n):
    """노쇼 n번째 기록 때의 이용 제한 일수. 1번째는 경고(옐로카드)만, 2번째 3일 · 3번째 7일 · 4번째 15일 · 5번째 30일 · 이후 1번마다 +30일."""
    if n <= 1:
        return 0
    return {2: 3, 3: 7, 4: 15}.get(n, 30 * (n - 4))


def noshow_cards(c, uid):
    """노쇼 카드 현황. 1회=옐로(경고만), 2회부터 레드(제한). 제한이 끝나면 카드는 없어지지만 누적 횟수(count)는 남아 다음 제한이 더 길어진다.
    기록(manner_log)에서 매번 계산하므로 신고 철회로 기록이 지워지면 제한도 함께 풀린다. 매너 점수와는 별개다."""
    rows = [r[0] for r in c.execute("SELECT created FROM manner_log WHERE user_id=? AND kind='noshow' ORDER BY created,id", (uid,))]
    now, until = datetime.now(), None
    for i, t in enumerate(rows, 1):
        if ban_days(i):
            try:
                u = datetime.fromisoformat(t) + timedelta(days=ban_days(i))
            except ValueError:
                continue
            until = u if until is None or u > until else until
    banned = bool(until and until > now)
    card = "red" if banned else ("yellow" if len(rows) == 1 else "none")
    return {"count": len(rows), "card": card, "banned": banned, "until": until.isoformat(timespec="minutes") if banned else None,
            "next_days": ban_days(len(rows) + 1)}


def session_uid(tok, write=True):
    """write=False(조회)면 이용 제한(레드카드) 중이어도 통과시킨다. 글쓰기·신청·쪽지 같은 변경 요청만 막는다."""
    if not tok or len(tok) > 200:
        return None
    now = int(time.time())
    c = conn()
    r = c.execute("SELECT user_id,expires FROM sessions WHERE token_hash=?", (H("session", tok),)).fetchone()
    if r and r["expires"] >= now and r["expires"] < now + (SESSION_DAYS - 7) * 86400:  # 쓰는 동안은 만료를 뒤로 민다 (최대 주 1회 갱신)
        c.execute("UPDATE sessions SET expires=? WHERE token_hash=?", (now + SESSION_DAYS * 86400, H("session", tok)))
        c.commit()
    uid = r["user_id"] if r and r["expires"] >= now else None
    if uid:
        card = noshow_cards(c, uid)
        if card["banned"] and write:
            c.close()
            raise HTTPException(403, f'BANNED|{card["until"]}|노쇼 누적으로 {card["until"].replace("T", " ")}까지 수플레이 이용이 제한돼요')
    c.close()
    return uid


def end_session(tok):
    c = conn(); c.execute("DELETE FROM sessions WHERE token_hash=?", (H("session", tok or ""),)); c.commit(); c.close()
