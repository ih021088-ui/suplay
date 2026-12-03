"""발송용 SMTP 계정을 .smtp.json (권한 600, git 제외)에 저장한다. 비밀번호는 화면에 표시되지 않고 셸 기록에도 남지 않는다."""
import getpass, json, os

HOSTS = {"gmail.com": ("smtp.gmail.com", "587"), "outlook.com": ("smtp-mail.outlook.com", "587"),
         "naver.com": ("smtp.naver.com", "587")}
path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".smtp.json")

user = input("발송용 메일 주소: ").strip()
host, port = HOSTS.get(user.rsplit("@", 1)[-1].lower(), (None, None))
if not host:
    host, port = input("SMTP 호스트: ").strip(), input("포트(587/465): ").strip() or "587"
pw = getpass.getpass("앱 비밀번호(입력해도 안 보임): ").replace(" ", "")
if not user or not pw:
    raise SystemExit("주소와 비밀번호가 필요합니다. 저장하지 않았습니다.")

fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({"host": host, "port": port, "user": user, "password": pw, "from": user}, f)
print(f"저장됨: {path} (권한 600) — {host}:{port}")
