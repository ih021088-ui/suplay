"""VAPID 키 생성 (한 번만 실행). 개인키는 .vapid_private_key (권한 600, git 제외)에 저장하고 공개키만 출력한다.
운영 환경에서는 파일 대신 환경변수 VAPID_PRIVATE_KEY 로 줘도 된다 (환경변수가 우선)."""
import base64, os, stat, sys
from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".vapid_private_key")
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()

if os.path.exists(PATH) and "--force" not in sys.argv:
    sys.exit(f"{PATH} 가 이미 있습니다. 키를 바꾸면 기존 구독이 모두 무효가 됩니다. 정말 바꾸려면 --force")

v = Vapid()
v.generate_keys()
raw = v.private_key.private_numbers().private_value.to_bytes(32, "big")
fd = os.open(PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
with os.fdopen(fd, "w") as f:
    f.write(b64(raw))
pub = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
print("개인키 저장:", PATH, "(절대 공유·커밋 금지)")
print("공개키:", b64(pub))
