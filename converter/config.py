import os
import ctypes
from ctypes import wintypes
from enum import Enum
from pathlib import Path

# 시스템/라이브러리/임시 디렉토리 등 탐색에서 제외할 디렉토리명 리스트 (소문자 기준)
DEFAULT_EXCLUDE_DIRS = {
    'windows', 'program files', 'program files (x86)', 'appdata',
    'programdata', 'system volume information', '$recycle.bin',
    '.git', 'node_modules', '.venv', 'venv', 'env', 'temp', 'tmp',
    '.gemini', '.agents', '__pycache__'
}

# --- 상수 정의 ---
CSIDL_DESKTOP = 0x0000          # Windows Shell 바탕화면 폴더 상수
HWP_MSGBOX_SUPPRESS = 0x10000   # 한글 메시지 박스 자동 억제 모드
DEFAULT_RESTART_INTERVAL = 500  # 한글 프로세스 재시작 주기 기본값
CONVERT_TIMEOUT_SECONDS = 120   # 단일 파일 변환 제한 시간 (초)
MAX_CONSECUTIVE_FAILURES = 10   # 연속 실패 허용 한계 (서킷 브레이커)
MAX_RETRIES = 2                 # 임시 오류 발생 시 재시도 횟수
RETRY_DELAY_SECONDS = 0.5       # 재시도 전 대기 시간 (초)
FILE_WRITE_ATTRIBUTES = 0x0100  # 파일 속성 쓰기 전용 접근 권한 (win32con에 미정의된 Windows 상수)

OLE2_MAGIC = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'   # HWP 5.x (OLE2 Compound Document)
HWP3_MAGIC = b'HWP Document File'                   # HWP 3.x (텍스트 시그니처)

class FileStatus(Enum):
    """should_convert()가 반환하는 파일 사전 검사 상태."""
    OK = "OK"                       # 변환 대상
    SKIP_TEMP = "SKIP_TEMP"         # 임시/백업 파일
    SKIP_ZERO = "SKIP_ZERO"         # 0바이트 파일
    SKIP_INVALID = "SKIP_INVALID"   # 손상/유효하지 않은 HWP 포맷
    SKIP_ALREADY = "SKIP_ALREADY"   # 이미 변환 완료
    SKIP_LOCKED = "SKIP_LOCKED"     # 잠김/접근 불가

class FailureKind(Enum):
    """변환 실패 유형. 재시도·프로세스 재시작 분기는 사유 문자열 매칭 대신 이 값으로 판단합니다."""
    NONE = "none"            # 실패 아님 (성공)
    TRANSIENT = "transient"  # 일시적 오류 — 재시도 가치 있음
    FATAL = "fatal"          # 명백한 실패 (암호·권한 등) — 재시도 생략
    TIMEOUT = "timeout"      # 시간 초과 — 한글 프로세스 재시작 필요

class FailureCategory(Enum):
    """최종 실패 문서의 사유 분류 (GUI 실패 카운터·요약 표시용). value가 표시 라벨."""
    PASSWORD = "암호 문서"
    DISTRIBUTION = "배포용 문서"
    TIMEOUT = "타임아웃"
    SAVE_INVALID = "저장 결과 손상"
    OTHER = "기타"

def get_desktop_path() -> Path:
    """
    Windows API를 호출하여 현재 로그인한 사용자의 바탕화면(Desktop) 절대 경로를 정확히 가져옵니다.
    (OneDrive 연동 바탕화면이나 다른 드라이브로 이전된 바탕화면 경로도 정상 추적합니다.)
    """
    try:
        buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
        ctypes.windll.shell32.SHGetFolderPathW(None, CSIDL_DESKTOP, None, 0, buf)
        return Path(buf.value)
    except Exception:
        # API 호출 실패 시 환경변수 홈디렉토리 기준 Desktop 폴더로 폴백
        return Path(os.path.expanduser("~")) / "Desktop"

def get_output_dir() -> Path:
    """
    로그와 보고서를 저장할 폴더 경로를 결정합니다.
    (사용자 환경 보호를 위해 항상 바탕화면의 전용 폴더에 모아둡니다.)
    """
    desktop_result_dir = get_desktop_path() / "hwpx 변환 결과"
    desktop_result_dir.mkdir(parents=True, exist_ok=True)
    return desktop_result_dir
