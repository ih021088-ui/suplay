"""한국 표준시(KST) 고정.

이 서버 컨테이너에는 시간대 데이터가 없어서 TZ=Asia/Seoul 이 무시되고 UTC 로 동작했다 (한국 시각보다 9시간 늦음).
POSIX 형식 'KST-9' 는 시간대 데이터 없이도 항상 동작하므로, 가장 먼저 import 해서 프로세스 전체의 datetime.now() 를 한국 시각으로 맞춘다.
"""
import os, time

os.environ["TZ"] = "KST-9"
time.tzset()
