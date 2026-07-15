import os
import logging
from logging.handlers import RotatingFileHandler
import traceback
import atexit
import signal
import sys
import time
import threading
import ctypes
import sqlite3
import hashlib
from ctypes import wintypes
from datetime import datetime
from enum import Enum
from pathlib import Path
from pyhwpx import Hwp

# pywin32 라이브러리 임포트 (pyhwpx 설치 시 의존성으로 자동 설치됨)
import win32process
import win32api
import win32con
import win32file
import win32event
import pythoncom
import pywintypes
import win32com.client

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

class _State:
    """모듈 내부 상태 관리 객체. bare global 변수 대신 사용합니다."""
    def __init__(self):
        self.spawned_pid: int | None = None
        self.logging_initialized: bool = False

_state = _State()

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

def setup_logging(output_dir: Path, filename: str, console: bool = True,
                  extra_handlers: list[logging.Handler] | None = None) -> Path:
    """
    지정한 디렉토리에 로그 시스템을 설정하고 로그 파일 경로를 반환합니다.
    파일 핸들러는 DEBUG 레벨로 개별 파일 성공/실패 상세까지 전량 기록하고,
    콘솔·추가 핸들러는 INFO 이상 요약만 출력합니다.
    이미 초기화된 경우 중복 설정을 방지하고 로그 파일 경로만 반환합니다.
    """
    log_file = output_dir / filename

    # 이미 로깅이 초기화된 경우 파일 경로만 반환 (중복 초기화 방지)
    if _state.logging_initialized:
        return log_file

    logger = logging.getLogger()
    logger.setLevel(logging.DEBUG)

    # 기존에 설정된 핸들러가 있다면 제거 (close()로 파일 디스크립터까지 해제)
    for handler in logger.handlers[:]:
        handler.close()
        logger.removeHandler(handler)

    # 1. 파일 로그 핸들러 설정 (utf-8 인코딩, 최대 5MB, 백업 3개) — 상세 로그 전량 기록
    file_handler = RotatingFileHandler(log_file, mode='a', maxBytes=5*1024*1024, backupCount=3, encoding='utf-8')
    file_handler.setLevel(logging.DEBUG)
    file_formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')
    file_handler.setFormatter(file_formatter)
    logger.addHandler(file_handler)

    # 2. 콘솔 로그 핸들러 설정 (GUI 모드에서는 console=False로 생략)
    if console:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.INFO)
        console_formatter = logging.Formatter('%(message)s')
        console_handler.setFormatter(console_formatter)
        logger.addHandler(console_handler)

    # 3. 호출자 지정 추가 핸들러 (GUI 로그 큐 핸들러 등)
    for handler in extra_handlers or []:
        logger.addHandler(handler)

    _state.logging_initialized = True
    return log_file

def init_db(output_dir: Path) -> sqlite3.Connection:
    db_path = output_dir / "conversion_history.db"
    conn = sqlite3.connect(db_path, check_same_thread=False)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS conversion_history (
            filepath TEXT PRIMARY KEY,
            file_hash TEXT,
            last_modified REAL,
            status TEXT,
            last_attempt TEXT,
            error_msg TEXT
        )
    ''')
    conn.commit()
    return conn

def calculate_file_hash(filepath: Path, chunk_size: int = 8192) -> str:
    hasher = hashlib.sha256()
    try:
        with open(filepath, 'rb') as f:
            while chunk := f.read(chunk_size):
                hasher.update(chunk)
        return hasher.hexdigest()
    except Exception:
        return ""

def copy_file_times(src_path: Path, dest_path: Path) -> bool:
    """
    원본 파일의 생성/수정/접근 시각을 변환 결과 파일에 복사합니다.
    윈도우 탐색기에서 변환된 HWPX가 원본 HWP와 동일한 날짜로 표시되도록 합니다.
    (파일시스템 타임스탬프만 복사하며, 문서 내부의 메타데이터와는 무관합니다.)
    """
    try:
        st = src_path.stat()

        # 1. 생성 시각 복사 (Windows 전용 API 필요)
        #    속성 전용 접근(FILE_WRITE_ATTRIBUTES)은 공유 잠금의 영향을 받지 않으므로,
        #    한글 프로세스가 저장 직후 파일을 열어 두고 있어도 공유 위반 없이 동작함
        creation_time = getattr(st, 'st_birthtime', None) or st.st_ctime
        handle = win32file.CreateFile(
            str(dest_path), FILE_WRITE_ATTRIBUTES,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE, None,
            win32con.OPEN_EXISTING, win32con.FILE_ATTRIBUTE_NORMAL, None)
        try:
            win32file.SetFileTime(handle, pywintypes.Time(creation_time), None, None)
        finally:
            handle.Close()

        # 2. 수정/접근 시각 복사 — 반드시 마지막에 os.utime으로 수행
        #    (pywintypes.Time은 마이크로초 절삭으로 mtime이 원본보다 작아질 수 있고,
        #     그러면 should_convert의 '원본 <= 결과물' 비교가 깨져 매번 재변환됨.
        #     os.utime은 stat 값이 손실 없이 왕복되어 두 시각이 정확히 일치함)
        os.utime(dest_path, (st.st_atime, st.st_mtime))
        return True
    except Exception as e:
        logging.warning(f"[경고] 파일 시간 복사 실패 ({dest_path.name}): {e} — 변환 자체는 정상 완료되었습니다.")
        return False

def get_history_record(conn: sqlite3.Connection, filepath: Path) -> dict:
    if not conn:
        return None
    cursor = conn.cursor()
    cursor.execute('SELECT file_hash, last_modified, status FROM conversion_history WHERE filepath = ?', (str(filepath.resolve()),))
    row = cursor.fetchone()
    if row:
        return {'file_hash': row[0], 'last_modified': row[1], 'status': row[2]}
    return None

def upsert_history_record(conn: sqlite3.Connection, filepath: Path, file_hash: str, last_modified: float, status: str, error_msg: str):
    if not conn:
        return
    cursor = conn.cursor()
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO conversion_history (filepath, file_hash, last_modified, status, last_attempt, error_msg)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(filepath) DO UPDATE SET
            file_hash=excluded.file_hash,
            last_modified=excluded.last_modified,
            status=excluded.status,
            last_attempt=excluded.last_attempt,
            error_msg=excluded.error_msg
    ''', (str(filepath.resolve()), file_hash, last_modified, status, now_str, error_msg))
    conn.commit()

def get_hwp_pids() -> list[int]:
    """
    현재 시스템에서 실행 중인 모든 Hwp.exe 프로세스의 PID 목록을 가져옵니다.
    """
    hwp_pids = []
    try:
        for pid in win32process.EnumProcesses():
            handle = None
            try:
                handle = win32api.OpenProcess(
                    win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ,
                    False, pid
                )
                modules = win32process.EnumProcessModules(handle)
                if modules:
                    name = win32process.GetModuleFileNameEx(handle, modules[0])
                    if 'hwp.exe' in name.lower():
                        hwp_pids.append(pid)
            except Exception:
                pass
            finally:
                if handle:
                    win32api.CloseHandle(handle)
    except Exception:
        pass
    return hwp_pids

def get_physical_drives() -> list[tuple[str, int]]:
    """
    현재 윈도우 시스템에 연결된 물리 드라이브(HDD, SSD, USB 메모리 등) 목록을 가져옵니다.
    CD-ROM이나 네트워크 드라이브는 무시하며, 정상 접근 가능한 드라이브만 반환합니다.
    """
    drives = []
    try:
        drive_strings = win32api.GetLogicalDriveStrings()
        raw_drives = [d for d in drive_strings.split('\x00') if d]
        for drive in raw_drives:
            try:
                drive_type = win32file.GetDriveType(drive)
                # DRIVE_REMOVABLE (USB), DRIVE_FIXED (HDD/SSD) 타입만 대상
                if drive_type in (win32file.DRIVE_REMOVABLE, win32file.DRIVE_FIXED):
                    # 디스크가 정상적으로 삽입되어 마운트되었는지 용량 체크를 통해 확인
                    free_bytes, total_bytes, total_free_bytes = win32api.GetDiskFreeSpaceEx(drive)
                    drives.append((drive, total_bytes))
            except Exception:
                pass
    except Exception:
        pass
    return drives

def create_hwp_instance() -> Hwp:
    """
    숨김 한글 인스턴스를 생성하고, 새로 생성된 Hwp.exe의 PID를 식별하여 추적합니다.
    강제 종료 직후 재생성 시 COM 연결이 불안정할 수 있어(실측: '개체의 서버가 연결되지
    않았습니다' 오류) 헬스체크 후 실패하면 잠시 대기 후 1회 재시도합니다.
    """
    last_err = None
    for attempt in range(2):
        # 생성 전 프로세스 목록
        before_pids = set(get_hwp_pids())
        try:
            # new=True 필수: 기본값(False)은 사용자가 열어둔 한글 인스턴스(ROT 등록)에 attach하여
            # 사용자 창을 숨기고 변환 후 사용자의 한글을 종료시켜 버림 (실측으로 확인된 동작)
            # 창은 숨김(visible=False) — 진행 상황은 GUI 프로그래스바가 표시
            hwp = Hwp(new=True, visible=False)
            # 헬스체크 겸 팝업 억제 설정 (연결이 죽은 인스턴스면 여기서 예외 발생)
            hwp.SetMessageBoxMode(HWP_MSGBOX_SUPPRESS)
        except Exception as e:
            last_err = e
            logging.warning(f"[경고] 한글 인스턴스 생성/초기화 실패 (시도 {attempt + 1}/2): {e}")
            # 생성 도중 떠 버린 프로세스가 있으면 정리하고, COM 서버 정리 마진을 두고 재시도
            for pid in set(get_hwp_pids()) - before_pids:
                _state.spawned_pid = pid
                cleanup_spawned_hwp()
            time.sleep(1.5)
            continue

        # 새로 생겨난 PID 식별
        new_pids = set(get_hwp_pids()) - before_pids
        if new_pids:
            _state.spawned_pid = list(new_pids)[0]
            logging.info(f"백그라운드 한글 프로세스 생성 완료 (PID: {_state.spawned_pid})")
        else:
            _state.spawned_pid = None
        return hwp

    raise RuntimeError(f"한글 인스턴스를 생성하지 못했습니다: {last_err}")

def restart_hwp_instance(hwp) -> Hwp:
    """
    기존 한글 인스턴스를 종료·정리하고 새 인스턴스를 만들어 반환합니다.
    (타임아웃·프로세스 이상·메모리 최적화 재시작의 공통 경로)
    """
    if hwp:
        try:
            hwp.Quit()
        except Exception as e:
            logging.debug(f"hwp.Quit() 실패 (프로세스 강제 정리로 대체): {e}")
    cleanup_spawned_hwp()
    return create_hwp_instance()

def cleanup_spawned_hwp():
    """
    이 스크립트가 실행한 Hwp.exe 백그라운드 프로세스를 강제 종료하고 정리합니다.
    _state.spawned_pid의 None 초기화는 이 함수에서만 수행합니다.
    """
    if _state.spawned_pid:
        pid = _state.spawned_pid
        handle = None
        terminate_failed = False
        try:
            # SYNCHRONIZE 권한이 있어야 아래 WaitForSingleObject가 접근 거부 없이 동작함
            handle = win32api.OpenProcess(win32con.PROCESS_TERMINATE | win32con.SYNCHRONIZE, False, pid)
            win32api.TerminateProcess(handle, 0)
            # 프로세스가 실제로 종료될 때까지 최대 5초 대기
            win32event.WaitForSingleObject(handle, 5000)
            logging.info(f"[안내] 백그라운드 한글 프로세스(PID: {pid})를 안전하게 강제종료했습니다.")
        except Exception as e:
            # 이미 종료된 프로세스는 OpenProcess 단계에서 ERROR_INVALID_PARAMETER(87)로 실패 → 정리 완료로 간주
            if getattr(e, 'winerror', None) == 87:
                logging.debug(f"[안내] 한글 프로세스(PID: {pid})는 이미 종료되어 있습니다.")
            else:
                terminate_failed = True
                logging.warning(f"[경고] 백그라운드 한글 프로세스(PID: {pid}) 강제종료 실패: {e} "
                                f"— PID를 유지하고 다음 정리 시점(atexit 등)에 재시도합니다.")
        finally:
            if handle:
                try:
                    win32api.CloseHandle(handle)
                except Exception:
                    pass
        if terminate_failed:
            return  # 고아 프로세스 방지: PID를 유지해 재시도 기회를 남김
        _state.spawned_pid = None
        time.sleep(0.5)  # COM 객체 해제 안전 마진

# --- 이벤트 핸들러 등록 (비정상 종료 및 사용자 강제 종료 대비) ---

def signal_handler(sig, frame):
    """
    Ctrl + C (SIGINT) 또는 프로세스 종료 신호(SIGTERM) 수신 시 프로세스 클린업
    """
    logging.info("\n[종료 요청 수신] 프로그램을 정리하고 안전하게 종료합니다...")
    cleanup_spawned_hwp()
    sys.exit(0)

def win_ctrl_handler(dwCtrlType):
    """
    윈도우 콘솔 창이 닫힐 때 (X 버튼 클릭 등) 프로세스 클린업
    """
    if dwCtrlType in (win32con.CTRL_CLOSE_EVENT, win32con.CTRL_LOGOFF_EVENT, win32con.CTRL_SHUTDOWN_EVENT):
        cleanup_spawned_hwp()
        return True
    return False

def register_cleanup_handlers():
    """
    프로세스 정리 핸들러를 등록합니다.
    스크립트 직접 실행 시에만 호출하며, 라이브러리로 임포트할 때는 호출하지 않습니다.
    """
    # python atexit 핸들러 등록
    atexit.register(cleanup_spawned_hwp)

    # 인터럽트 신호 핸들러 등록
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # 윈도우 콘솔 이벤트 핸들러 등록
    try:
        win32api.SetConsoleCtrlHandler(win_ctrl_handler, True)
    except Exception:
        pass

# -----------------------------------------------------------------

def read_hwp_attributes(path: Path) -> tuple[bool, bool]:
    """
    HWP 5.x FileHeader 스트림의 속성 플래그를 읽어 (암호 설정 여부, 배포용 문서 여부)를 반환합니다.
    HWP 5.0 스펙: 시그니처(32바이트) + 버전(4바이트) 뒤 4바이트가 속성 플래그
    (bit0: 압축, bit1: 암호, bit2: 배포용 문서). 판별 불가 시 (False, False).
    """
    try:
        data = path.read_bytes()
        idx = data.find(b"HWP Document File")
        if idx < 0 or idx + 40 > len(data):
            return False, False
        flags = int.from_bytes(data[idx + 36:idx + 40], "little")
        return bool(flags & 0x02), bool(flags & 0x04)
    except Exception:
        return False, False

OLE2_MAGIC = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'   # HWP 5.x (OLE2 Compound Document)
HWP3_MAGIC = b'HWP Document File'                   # HWP 3.x (텍스트 시그니처)

def _is_valid_hwp_head(head: bytes) -> bool:
    """파일 선두 바이트로 유효한 HWP 포맷(5.x/3.x)인지 판별합니다."""
    return head[:8] == OLE2_MAGIC or head.startswith(HWP3_MAGIC)

def is_valid_hwp(path: Path) -> bool:
    """
    HWP 파일의 매직 바이트를 확인하여 유효한 한글 문서 포맷인지 사전에 검증합니다.
    HWP 5.x(OLE2 Compound Document)와 HWP 3.x(텍스트 시그니처)를 모두 인식합니다.
    """
    try:
        with open(path, 'rb') as f:
            head = f.read(32)
        return _is_valid_hwp_head(head)
    except Exception:
        return False

def should_convert(file_path: Path, db_conn: sqlite3.Connection = None) -> tuple[FileStatus, str, str, float]:
    """
    파일의 속성, 수정 시각, 그리고 DB 이력을 파악하여 상태와 사유, 파일 해시, 수정 시각을 반환합니다.
    """
    current_hash = ""
    current_mtime = 0.0

    # 1. 임시 파일 및 백업 파일 체크 (파일명이 '~'로 시작하는 파일 제외)
    if file_path.name.startswith("~"):
        return FileStatus.SKIP_TEMP, "임시 또는 백업 파일로 판단됨 (파일명이 '~'로 시작)", "", 0.0

    # 2. 파일 크기가 0바이트인 파일 필터링 (stat은 한 번만 호출해 TOCTOU 불일치 방지)
    try:
        st = file_path.stat()
        file_size = st.st_size
        current_mtime = st.st_mtime
        if file_size == 0:
            return FileStatus.SKIP_ZERO, "파일 크기가 0바이트 (손상되거나 내용이 없는 빈 파일)", "", current_mtime
    except Exception as e:
        # stat 실패는 0바이트가 아니라 접근 불가 상태로 분류
        return FileStatus.SKIP_LOCKED, f"파일 상태 정보 조회 실패: {e}", "", 0.0

    # 2-1. 파일 열기 + 매직 바이트 검증
    #      (독점 잠금 파일은 열기 자체가 실패하므로, 시그니처 판정보다 먼저 '잠김'으로 분류해야
    #       가짜/손상 파일로 오분류되지 않음 — 실측으로 확인된 순서 의존성)
    try:
        with open(file_path, 'rb') as f:
            head = f.read(32)
    except OSError:
        return FileStatus.SKIP_LOCKED, "원본 HWP 파일이 다른 프로세스에 의해 독점적으로 잠겨 있거나 읽을 수 없는 상태입니다.", "", current_mtime
    if not _is_valid_hwp_head(head):
        return FileStatus.SKIP_INVALID, "유효한 HWP 파일 포맷(OLE2/HWP3 시그니처)이 아닙니다. (가짜/손상 파일)", "", current_mtime

    dest_path = file_path.with_suffix('.hwpx')

    # 3. DB 이력 기반 검사 (DB가 우선 — 단, 변환 결과 파일이 실제로 존재할 때만 신뢰)
    if db_conn and dest_path.exists():
        record = get_history_record(db_conn, file_path)
        if record and record['status'] == 'SUCCESS':
            # 빠른 경로: 수정 시각이 기록과 동일하면 내용이 변하지 않은 것으로 간주 (전체 해시 계산 생략)
            if record['last_modified'] == current_mtime:
                return FileStatus.SKIP_ALREADY, "DB 이력: 이미 변환 완료되었으며 수정 시각 변경 없음", record['file_hash'], current_mtime
            # 수정 시각이 다르면 해시로 내용 변경 여부 확인
            current_hash = calculate_file_hash(file_path)
            if current_hash and current_hash == record['file_hash']:
                return FileStatus.SKIP_ALREADY, "DB 이력: 이미 변환 완료되었으며 내용(Hash) 변경 없음", current_hash, current_mtime

    # 4. 물리 파일 기반 검사 (DB가 없거나 해시가 다를 때 fallback)
    if dest_path.exists():
        try:
            hwpx_mtime = dest_path.stat().st_mtime

            # HWP 파일이 HWPX 파일보다 수정 시각이 이전이거나 같으면 변환 건너뜀
            if current_mtime <= hwpx_mtime:
                hwp_time_str = datetime.fromtimestamp(current_mtime).strftime('%Y-%m-%d %H:%M:%S')
                hwpx_time_str = datetime.fromtimestamp(hwpx_mtime).strftime('%Y-%m-%d %H:%M:%S')
                if not current_hash:
                    current_hash = calculate_file_hash(file_path)
                return FileStatus.SKIP_ALREADY, f"물리파일 비교: 이미 변환 완료되었으며 이후 HWP 변경 사항 없음 (HWP 수정: {hwp_time_str} <= HWPX 수정: {hwpx_time_str})", current_hash, current_mtime
        except Exception:
            pass

    if not current_hash:
        current_hash = calculate_file_hash(file_path)

    return FileStatus.OK, "", current_hash, current_mtime

def find_hwp_files(start_dir: Path, recursive: bool = True, exclude_dirs: set = None,
                   cancel_event=None) -> list[Path]:
    """
    지정한 폴더를 순회하며 HWP 파일을 검색합니다.
    """
    if exclude_dirs is None:
        exclude_dirs = DEFAULT_EXCLUDE_DIRS

    hwp_files = []
    
    # 1. 재귀 없이 현재 디렉토리만 직접 검색
    if not recursive:
        try:
            for item in start_dir.iterdir():
                if item.is_file() and item.suffix.lower() == '.hwp':
                    hwp_files.append(item)
        except PermissionError:
            logging.error(f"[권한 오류] 해당 폴더를 읽을 권한이 없습니다: {start_dir}")
        except Exception as e:
            logging.error(f"[오류] 폴더 탐색 실패: {start_dir} ({e})")
        return hwp_files

    # 2. 재귀적 탐색 (os.walk 사용)
    for root, dirs, files in os.walk(start_dir, topdown=True, onerror=lambda err: None):
        # 사용자 취소 요청 확인 (대용량 드라이브 스캔 중단 지원)
        if cancel_event and cancel_event.is_set():
            logging.info("[안내] 사용자 취소 요청으로 파일 검색을 중단합니다.")
            break

        # 2-1. 제외할 폴더 걸러내기 (대소문자 구분 없이)
        dirs[:] = [
            d for d in dirs 
            if d.lower() not in exclude_dirs and not d.startswith('.')
        ]
        
        # 2-2. HWP 파일 발견
        for file in files:
            if file.lower().endswith('.hwp'):
                hwp_files.append(Path(root) / file)
                
    return hwp_files

def diagnose_save_failure(src_path: Path, dest_path: Path, hwp: Hwp) -> tuple[FailureKind, str]:
    """
    저장 실패 시 발생할 수 있는 구체적인 원인을 진단하여 (실패 유형, 사유)를 반환합니다.
    재시도로 해소되지 않는 원인(읽기 전용, 권한 부족 등)이 발견되면 FATAL로 분류합니다.
    """
    reasons = []
    kind = FailureKind.TRANSIENT

    # 1. 파일 열기 성공 여부 확인
    if not hwp.Path:
        reasons.append("한글 프로그램이 파일을 정상적으로 열지 못했습니다. (파일 손상, 올바르지 않은 파일 또는 경로 문제)")
    else:
        try:
            hwp_resolved = Path(hwp.Path).resolve()
            src_resolved = src_path.resolve()
            if hwp_resolved != src_resolved:
                reasons.append(f"현재 열려 있는 문서의 경로가 다릅니다. (열린 경로: {hwp.Path})")
        except Exception:
            pass

    # 2. 문서 편집 상태 (읽기 전용 / 배포용 문서) 확인
    try:
        edit_mode = hwp.EditMode
        if edit_mode == 0:
            reasons.append("문서가 '읽기 전용(Read-only)' 또는 '배포용 문서(암호 잠금)'로 설정되어 있어 편집/저장이 불가능합니다.")
            kind = FailureKind.FATAL
        elif edit_mode == 2:
            reasons.append("문서가 '양식 모드(Form Mode)'로 설정되어 있습니다.")
    except Exception as e:
        reasons.append(f"문서의 편집 모드(EditMode)를 가져오지 못했습니다: {e}")

    # 3. 대상 폴더 권한 및 공간 확인
    dest_dir = dest_path.parent
    if not dest_dir.exists():
        reasons.append(f"저장할 디렉토리가 존재하지 않습니다: {dest_dir}")
        kind = FailureKind.FATAL
    else:
        # 쓰기 권한 테스트
        test_file = dest_dir / ".write_test"
        try:
            test_file.touch()
            test_file.unlink()
        except Exception:
            reasons.append(f"저장 대상 폴더에 쓰기 권한이 없습니다: {dest_dir}")
            kind = FailureKind.FATAL

    # 4. 대상 파일이 이미 열려 있는지 또는 잠겨 있는지 확인
    if dest_path.exists():
        try:
            with open(dest_path, 'r+'):
                pass
        except IOError:
            reasons.append(f"저장할 파일({dest_path.name})이 이미 다른 프로그램에서 열려 있거나 권한이 잠겨 있습니다.")
            kind = FailureKind.FATAL

    if not reasons:
        return FailureKind.TRANSIENT, "한글 오토메이션 API 내부 저장 실패 (지원하지 않는 포맷 옵션이거나 한글 프로그램 백그라운드 충돌 가능성)"

    return kind, " | ".join(reasons)

def write_report(output_dir: Path, skipped_temp: list[tuple[Path, str]], skipped_zero: list[tuple[Path, str]],
                 skipped_invalid: list[tuple[Path, str]], failed_files: list[tuple[Path, str]], target_desc: str) -> None:
    """
    변환 작업 수행 중 필터링되거나 오류가 발생한 상세 정보 보고서(TXT)를 지정한 출력 폴더에 생성합니다.
    """
    report_file = output_dir / "conversion_report.txt"
    try:
        with open(report_file, 'w', encoding='utf-8') as f:
            f.write("============================================================\n")
            f.write("Hwp to Hwpx 변환 예외 및 오류 보고서\n")
            f.write(f"생성 일시: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"대상 경로: {target_desc}\n")
            f.write("============================================================\n\n")
            
            f.write(f"[1] 임시/백업 파일 제외 목록 (총 {len(skipped_temp)}개)\n")
            f.write("------------------------------------------------------------\n")
            if skipped_temp:
                for path, reason in skipped_temp:
                    f.write(f"- 파일명: {path.name}\n")
                    f.write(f"  경로: {path}\n")
                    f.write(f"  사유: {reason}\n\n")
            else:
                f.write("제외된 임시/백업 파일이 없습니다.\n\n")
                
            f.write(f"[2] 0바이트 파일 제외 목록 (총 {len(skipped_zero)}개)\n")
            f.write("------------------------------------------------------------\n")
            if skipped_zero:
                for path, reason in skipped_zero:
                    f.write(f"- 파일명: {path.name}\n")
                    f.write(f"  경로: {path}\n")
                    f.write(f"  사유: {reason}\n\n")
            else:
                f.write("제외된 0바이트 파일이 없습니다.\n\n")

            f.write(f"[3] 손상/유효하지 않은 HWP 파일 제외 목록 (총 {len(skipped_invalid)}개)\n")
            f.write("------------------------------------------------------------\n")
            if skipped_invalid:
                for path, reason in skipped_invalid:
                    f.write(f"- 파일명: {path.name}\n")
                    f.write(f"  경로: {path}\n")
                    f.write(f"  사유: {reason}\n\n")
            else:
                f.write("제외된 손상/유효하지 않은 HWP 파일이 없습니다.\n\n")

            f.write(f"[4] 변환 중 오류 및 실패 목록 (총 {len(failed_files)}개)\n")
            f.write("------------------------------------------------------------\n")
            if failed_files:
                for path, reason in failed_files:
                    f.write(f"- 파일명: {path.name}\n")
                    f.write(f"  경로: {path}\n")
                    f.write(f"  사유: {reason}\n\n")
            else:
                f.write("변환 실패 또는 오류 파일이 없습니다.\n\n")
                
            f.write("============================================================\n")
            f.write("※ '이미 최신 버전으로 변환됨' 사유로 건너뛴 정상 파일은 본 보고서에서 제외되었습니다.\n")
            f.write("※ 상세 디버깅 이력은 실행일자의 'conversion_YYYY-MM-DD.log' 파일을 확인하십시오.\n")
            f.write("============================================================\n")
            
        logging.info(f"\n[보고서 생성] 예외 및 오류 보고서가 생성되었습니다\n전체 경로: {report_file}")
    except Exception as e:
        logging.error(f"[오류] 보고서 파일 작성 실패: {e}")

def _convert_one(hwp_com: any, src_path: Path, dest_path: Path) -> tuple[bool, FailureKind, FailureCategory, str]:
    """
    이미 생성된 Hwp COM 객체를 사용하여 단일 HWP 파일을 HWPX로 변환합니다.
    convert_single_file과 process_conversion_flow의 중복 로직을 통합한 핵심 변환 함수입니다.
    Returns:
        (성공 여부, 실패 유형, 실패 분류, 실패 사유) 튜플. 성공 시 (True, FailureKind.NONE, None, "").
    """
    try:
        # win32com의 Open과 SaveAs 호출 (대소문자 구분 및 올바른 인자 전달)
        success = hwp_com.Open(str(src_path), "", "suspendpassword:True;versionwarning:False")
        if not success:
            is_password, is_distribution = read_hwp_attributes(src_path)
            if is_distribution:
                return False, FailureKind.FATAL, FailureCategory.DISTRIBUTION, "배포용 문서로 저장된 파일 (열기/변환 제한)"
            if is_password:
                return False, FailureKind.FATAL, FailureCategory.PASSWORD, "암호가 설정된 문서 (암호 입력창 자동 차단됨)"
            return False, FailureKind.FATAL, FailureCategory.OTHER, "파일이 손상되었거나 열 수 없는 문서 (암호 입력창 자동 차단 포함)"

        logging.info(f"   현재 열린 문서 경로 (hwp.Path): {hwp_com.Path}")

        if hwp_com.SaveAs(str(dest_path), "HWPX", ""):
            # 물리적 파일 생성 및 용량 검증
            if dest_path.exists() and dest_path.stat().st_size > 0:
                # 탐색기에서 원본과 동일한 날짜로 보이도록 원본의 파일 시간(생성/수정/접근)을 복사
                copy_file_times(src_path, dest_path)
                return True, FailureKind.NONE, None, ""
            else:
                try:
                    if dest_path.exists():
                        dest_path.unlink()
                except Exception:
                    pass
                return False, FailureKind.FATAL, FailureCategory.SAVE_INVALID, "저장 완료 응답을 받았으나 물리적인 파일이 생성되지 않았거나 크기가 0바이트입니다. (변환 파일 손상)"
        else:
            # 배포용/암호 문서는 파일 헤더 플래그로 확정 판별 (EditMode로는 구분 불가 — 실측 결과 17 반환)
            is_password, is_distribution = read_hwp_attributes(src_path)
            if is_distribution:
                return False, FailureKind.FATAL, FailureCategory.DISTRIBUTION, "배포용 문서로 저장된 파일 (편집/다른 형식 저장이 제한되어 변환 불가)"
            if is_password:
                return False, FailureKind.FATAL, FailureCategory.PASSWORD, "암호가 설정된 문서 (저장이 거부됨)"
            kind, reason = diagnose_save_failure(src_path, dest_path, hwp_com)
            return False, kind, FailureCategory.OTHER, reason
    except Exception as e:
        logging.error(traceback.format_exc())
        return False, FailureKind.TRANSIENT, FailureCategory.OTHER, f"변환 처리 중 예외 발생: {e}"

def _convert_with_timeout(hwp: Hwp, src_path: Path, dest_path: Path, timeout: int = CONVERT_TIMEOUT_SECONDS) -> tuple[bool, FailureKind, FailureCategory, str]:
    """
    _convert_one을 별도 스레드에서 실행하고, 제한 시간 내에 완료되지 않으면 타임아웃 실패를 반환합니다.
    한글 COM 객체를 안전하게 다른 스레드로 전달하기 위해 CoMarshalInterThreadInterfaceInStream을 이용합니다.
    """
    try:
        # COM 객체를 다른 스레드로 안전하게 전달하기 위한 마샬링 스트림 생성
        com_stream = pythoncom.CoMarshalInterThreadInterfaceInStream(
            pythoncom.IID_IDispatch, hwp.hwp
        )
    except Exception as e:
        # 마샬링 실패는 hwp COM 객체가 죽었다는 신호 — TIMEOUT으로 분류해 프로세스 재시작을 유도
        return False, FailureKind.TIMEOUT, FailureCategory.OTHER, f"COM 객체 마샬링 실패(한글 프로세스 이상): {e}"

    result: list = [False, FailureKind.TRANSIENT, FailureCategory.OTHER, ""]

    def worker(stream):
        try:
            # 작업 스레드에서 COM 초기화
            pythoncom.CoInitialize()
            
            # 스트림으로부터 인터페이스 언마샬링
            raw_interface = pythoncom.CoGetInterfaceAndReleaseStream(
                stream, pythoncom.IID_IDispatch
            )
            
            # win32com 객체 복원
            hwp_com = win32com.client.Dispatch(raw_interface)
            
            # 실제 변환 수행
            result[0], result[1], result[2], result[3] = _convert_one(hwp_com, src_path, dest_path)
        except Exception as e:
            result[0] = False
            result[1] = FailureKind.TRANSIENT
            result[2] = FailureCategory.OTHER
            result[3] = f"작업 스레드 내부 예외: {e}"
            logging.error(traceback.format_exc())
        finally:
            # 작업 스레드 COM 해제
            pythoncom.CoUninitialize()

    # 데몬 스레드로 비동기 구동 (CoMarshal 인터페이스 스트림을 인자로 전송)
    thread = threading.Thread(target=worker, args=(com_stream,), daemon=True)
    thread.start()
    thread.join(timeout)

    if thread.is_alive():
        logging.error(f"   [타임아웃] {src_path.name}: {timeout}초 내에 변환이 완료되지 않아 강제 중단합니다.")
        # 워커 스레드는 데몬으로 계속 실행 중(좀비 스레드) — 이후 cleanup_spawned_hwp()가
        # 한글 프로세스를 종료하면 COM 예외로 끝나지만 CoUninitialize 호출은 보장되지 않음
        logging.warning(f"   [경고] {src_path.name}: 변환 워커 스레드가 아직 종료되지 않았습니다. "
                        f"한글 프로세스 정리 시까지 파일 잠금/COM 자원이 남아있을 수 있습니다.")
        return False, FailureKind.TIMEOUT, FailureCategory.TIMEOUT, f"타임아웃 ({timeout}초 초과): 한글 프로세스가 응답하지 않아 강제 중단됨"

    return result[0], result[1], result[2], result[3]

def convert_single_file(src_path: Path, dest_path: Path = None, force: bool = False) -> bool:
    """
    단일 .hwp 파일을 .hwpx 파일로 변환합니다.
    """
    output_dir = get_output_dir()
    db_conn = init_db(output_dir)
    try:
        current_date = datetime.now().strftime('%Y-%m-%d')
        setup_logging(output_dir, f"conversion_{current_date}.log")

        status, skip_reason, file_hash, file_mtime = should_convert(src_path, db_conn)
        if status is not FileStatus.OK and not force:
            logging.info(f"[건너뜀] {src_path.name} 파일 변환 스킵 (사유: {skip_reason})")
            if status is FileStatus.SKIP_ALREADY:
                upsert_history_record(db_conn, src_path, file_hash, file_mtime, 'SUCCESS', skip_reason)
            else:
                upsert_history_record(db_conn, src_path, file_hash, file_mtime, 'FAILED', skip_reason)
            return False

        if not src_path.exists():
            logging.error(f"파일이 존재하지 않습니다: {src_path}")
            return False

        if src_path.suffix.lower() != '.hwp':
            logging.error(f"입력 파일이 .hwp 파일이 아닙니다: {src_path}")
            return False

        if dest_path is None:
            dest_path = src_path.with_suffix('.hwpx')

        logging.info(f"\n[변환 시작] {src_path.name} -> {dest_path.name}")

        hwp = None
        try:
            hwp = create_hwp_instance()

            success = False
            kind = FailureKind.NONE
            category = None
            reason = ""
            for attempt in range(MAX_RETRIES + 1):
                success, kind, category, reason = _convert_with_timeout(hwp, src_path, dest_path)
                if success:
                    break

                # 암호 잠금, 권한 부족 등 명백한 즉시 실패 원인이면 재시도 생략
                if kind is FailureKind.FATAL:
                    break

                if attempt < MAX_RETRIES:
                    logging.warning(f"   => [재시도 {attempt + 1}/{MAX_RETRIES}] {RETRY_DELAY_SECONDS}초 후 재시도합니다... (실패 사유: {reason})")
                    time.sleep(RETRY_DELAY_SECONDS)

                    # 타임아웃 등으로 인해 실패했다면 한글 프로세스를 클린업 후 재생성하여 시도
                    if kind is FailureKind.TIMEOUT:
                        logging.info("   => [재시도 준비] 타임아웃 발생으로 한글 프로세스 재시작...")
                        hwp = restart_hwp_instance(hwp)

            if success:
                logging.info(f"[완료] 성공적으로 변환되었습니다: {dest_path} (크기: {dest_path.stat().st_size} bytes)")
                upsert_history_record(db_conn, src_path, file_hash, file_mtime, 'SUCCESS', '')
                return True
            else:
                logging.error(f"[오류] 파일 변환에 실패했습니다. (원인: {reason})")
                upsert_history_record(db_conn, src_path, file_hash, file_mtime, 'FAILED', reason)
                return False
        except Exception as e:
            logging.error(f"[오류] 변환 중 예외가 발생했습니다: {src_path.name}")
            logging.error(traceback.format_exc())
            upsert_history_record(db_conn, src_path, file_hash, file_mtime, 'FAILED', f"변환 중 예외: {e}")
            return False
        finally:
            if hwp:
                hwp.Quit()
            cleanup_spawned_hwp()
    finally:
        if db_conn:
            db_conn.close()

def process_conversion_flow(hwp_files: list[Path], restart_interval: int, output_dir: Path, target_desc: str,
                            progress_callback=None, cancel_event=None):
    """
    수집된 HWP 파일 목록을 대상으로 분류 필터링 및 한글 프로그램 구동 일괄 변환을 처리합니다.
    """
    db_conn = init_db(output_dir)

    # 1단계: 변환 대상 파일 분류
    to_convert = []
    skipped_temp = []
    skipped_zero = []
    skipped_invalid = []
    skipped_already = []
    failed_files = []
    file_metadata = {}
    
    logging.info("\n[1단계: 변환 대상 파일 필터링 검사]")
    for file_path in hwp_files:
        # 필터링(해시 계산 포함)도 오래 걸릴 수 있으므로 취소 요청 확인
        if cancel_event and cancel_event.is_set():
            logging.info("\n[안내] 사용자가 필터링 단계에서 작업을 취소했습니다.")
            break

        status, skip_reason, file_hash, file_mtime = should_convert(file_path, db_conn)
        file_metadata[file_path] = (file_hash, file_mtime)

        if status is FileStatus.OK:
            to_convert.append(file_path)
        elif status is FileStatus.SKIP_TEMP:
            logging.info(f"[제외 - 임시] {file_path.name} => {skip_reason}")
            skipped_temp.append((file_path, skip_reason))
            upsert_history_record(db_conn, file_path, file_hash, file_mtime, 'FAILED', skip_reason)
        elif status is FileStatus.SKIP_ZERO:
            logging.info(f"[제외 - 0바이트] {file_path.name} => {skip_reason}")
            skipped_zero.append((file_path, skip_reason))
            upsert_history_record(db_conn, file_path, file_hash, file_mtime, 'FAILED', skip_reason)
        elif status is FileStatus.SKIP_INVALID:
            logging.info(f"[제외 - 손상/가짜] {file_path.name} => {skip_reason}")
            skipped_invalid.append((file_path, skip_reason))
            upsert_history_record(db_conn, file_path, file_hash, file_mtime, 'FAILED', skip_reason)
        elif status is FileStatus.SKIP_ALREADY:
            logging.info(f"[건너뜀] {file_path.name} => {skip_reason}")
            skipped_already.append((file_path, skip_reason))
            upsert_history_record(db_conn, file_path, file_hash, file_mtime, 'SUCCESS', 'Skipped (Already converted)')
        elif status is FileStatus.SKIP_LOCKED:
            logging.info(f"[실패 - 잠김] {file_path.name} => {skip_reason}")
            failed_files.append((file_path, skip_reason))
            upsert_history_record(db_conn, file_path, file_hash, file_mtime, 'FAILED', skip_reason)

    # 제외 사유별 카운터 (0건인 사유는 생략 — 2단계 실패 카운터와 동일한 형식)
    skip_parts = [f"{label} {len(lst)}" for label, lst in (
        ("이미 변환", skipped_already),
        ("임시/백업", skipped_temp),
        ("0바이트", skipped_zero),
        ("손상/가짜", skipped_invalid),
        ("잠김 실패", failed_files),
    ) if lst]
    skip_detail = f" ({', '.join(skip_parts)})" if skip_parts else ""
    skipped_count = len(skipped_temp) + len(skipped_zero) + len(skipped_invalid) + len(skipped_already)
    logging.info(f"--- 필터링 완료: 총 {len(hwp_files)}개 중 {len(to_convert)}개 변환 진행, {skipped_count}개 제외{skip_detail}")

    cancelled = bool(cancel_event and cancel_event.is_set())
    if cancelled or not to_convert:
        if cancelled:
            logging.info("작업이 취소되어 변환을 시작하지 않습니다.")
        else:
            logging.info("새로 변환을 실행할 대상 파일이 없습니다.")
        write_report(output_dir, skipped_temp, skipped_zero, skipped_invalid, failed_files, target_desc)
        if db_conn:
            db_conn.close()
        return

    # 2단계: 실제 변환 수행
    logging.info("\n[2단계: 문서 변환 수행]")
    hwp = None
    success_count = 0
    fail_count = len(failed_files)
    convert_fail_count = 0        # 2단계에서 재시도까지 모두 실패한 문서 수 (GUI 실패 카운터용)
    fail_breakdown: dict[str, int] = {}   # 실패 사유 분류별 건수 (예: {"배포용 문서": 2})
    consecutive_fail_count = 0
    processed_in_session = 0

    try:
        hwp = create_hwp_instance()

        for idx, file_path in enumerate(to_convert, start=1):
            # GUI 취소 확인
            if cancel_event and cancel_event.is_set():
                logging.info("\n[안내] 사용자가 변환 작업을 취소했습니다.")
                break

            dest_path = file_path.with_suffix('.hwpx')
            logging.debug(f"[{idx}/{len(to_convert)}] {file_path.name} 변환 중...")
            
            success = False
            kind = FailureKind.NONE
            category = None
            reason = ""
            try:
                # 지정된 주기(restart_interval)마다 한글 인스턴스를 재시작해 메모리 리셋
                if processed_in_session >= restart_interval:
                    logging.info(f"\n[안내] 메모리 최적화를 위해 백그라운드 한글 프로세스 재시작 중...")
                    hwp = restart_hwp_instance(hwp)
                    processed_in_session = 0

                processed_in_session += 1
                for attempt in range(MAX_RETRIES + 1):
                    success, kind, category, reason = _convert_with_timeout(hwp, file_path, dest_path)
                    if success:
                        break

                    # 암호 잠금, 권한 부족 등 명백한 즉시 실패 원인이면 재시도 생략
                    if kind is FailureKind.FATAL:
                        break

                    if attempt < MAX_RETRIES:
                        logging.warning(f"   => [재시도 {attempt + 1}/{MAX_RETRIES}] {RETRY_DELAY_SECONDS}초 후 재시도합니다... (실패 사유: {reason})")
                        time.sleep(RETRY_DELAY_SECONDS)
                        if kind is FailureKind.TIMEOUT:
                            logging.info("   => [재시도 준비] 타임아웃 발생으로 한글 프로세스 재시작...")
                            hwp = restart_hwp_instance(hwp)
                            processed_in_session = 0
            except Exception as e:
                # 파일 단위 방어: 문서 하나가 한글 프로세스를 크래시시켜도 전체 일괄 변환은 계속 진행
                logging.error(f"[오류] {file_path.name} 처리 중 예기치 못한 예외 발생 (한글 프로세스 이상 추정)")
                logging.error(traceback.format_exc())
                success = False
                kind = FailureKind.TIMEOUT   # 아래 실패 공통 처리에서 프로세스 재시작을 트리거
                category = category or FailureCategory.OTHER
                reason = f"처리 중 예외: {e}"

            if success:
                logging.debug(f"   => 성공: {dest_path.name} (크기: {dest_path.stat().st_size} bytes)")
                success_count += 1
                consecutive_fail_count = 0  # 성공 시 연속 실패 카운트 리셋
                f_hash, f_mtime = file_metadata[file_path]
                upsert_history_record(db_conn, file_path, f_hash, f_mtime, 'SUCCESS', '')
            else:
                failed_files.append((file_path, reason))
                logging.debug(f"   => 실패: {file_path.name} (원인: {reason})")
                fail_count += 1
                convert_fail_count += 1
                cat_label = (category or FailureCategory.OTHER).value
                fail_breakdown[cat_label] = fail_breakdown.get(cat_label, 0) + 1
                consecutive_fail_count += 1  # 실패 시 연속 실패 카운트 증가
                f_hash, f_mtime = file_metadata[file_path]
                upsert_history_record(db_conn, file_path, f_hash, f_mtime, 'FAILED', reason)

                # 타임아웃/프로세스 이상 시 한글 프로세스가 손상되었으므로 재시작
                if kind is FailureKind.TIMEOUT:
                    logging.info("[안내] 한글 프로세스 이상이 감지되어 재시작합니다...")
                    try:
                        hwp = restart_hwp_instance(hwp)
                        processed_in_session = 0
                    except Exception:
                        logging.error("[위험] 한글 프로세스를 재생성하지 못해 일괄 변환을 안전하게 중단합니다.")
                        logging.error(traceback.format_exc())
                        break

                # 서킷 브레이커 작동 검사
                if consecutive_fail_count >= MAX_CONSECUTIVE_FAILURES:
                    logging.error(f"\n[위험] 연속으로 {MAX_CONSECUTIVE_FAILURES}개 파일 변환에 실패하여 작업을 안전하게 강제 중단합니다. (서킷 브레이커 작동)")
                    break

            # 진행률 콜백 (GUI 연동)
            if progress_callback:
                skipped_total = len(skipped_temp) + len(skipped_zero) + len(skipped_invalid) + len(skipped_already)
                progress_callback(idx, len(to_convert), success_count, fail_count, skipped_total,
                                  convert_fail_count, dict(fail_breakdown))
    finally:
        if hwp:
            try:
                hwp.Quit()
            except Exception as e:
                logging.debug(f"hwp.Quit() 실패 (프로세스 강제 정리로 대체): {e}")
        cleanup_spawned_hwp()
        try:
            # 보고서 파일 생성 (변환 중 예외가 발생해도 항상 기록)
            write_report(output_dir, skipped_temp, skipped_zero, skipped_invalid, failed_files, target_desc)
        finally:
            if db_conn:
                db_conn.close()

    logging.info("\n" + "="*40)
    logging.info(f"일괄 변환 작업이 종료되었습니다.")
    logging.info(f"- 이미 변환되어 건너뜀 (보고서 제외): {len(skipped_already)}개")
    logging.info(f"- 필터링으로 건너뜀 (보고서 포함): {len(skipped_temp) + len(skipped_zero) + len(skipped_invalid)}개")
    logging.info(f"- 실제 변환 성공: {success_count}개")
    logging.info(f"- 실제 변환 실패: {fail_count}개")
    if fail_breakdown:
        detail = ", ".join(f"{name} {cnt}건" for name, cnt in fail_breakdown.items())
        logging.info(f"- 실패 사유별: {detail}")
    logging.info("="*40)

def convert_batch(directory: Path, recursive: bool = True, restart_interval: int = DEFAULT_RESTART_INTERVAL,
                  progress_callback=None, cancel_event=None) -> None:
    """
    지정한 디렉토리 내의 HWP 파일을 일괄 변환합니다.
    """
    output_dir = get_output_dir()
    current_date = datetime.now().strftime('%Y-%m-%d')
    log_file = setup_logging(output_dir, f"conversion_{current_date}.log")

    if not directory.is_dir():
        logging.error(f"디렉토리가 아닙니다: {directory}")
        return

    logging.info(f"\n[{directory}] 내에서 HWP 파일 검색을 시작합니다...")
    hwp_files = find_hwp_files(directory, recursive=recursive, cancel_event=cancel_event)

    if cancel_event and cancel_event.is_set():
        logging.info("[안내] 사용자 취소로 변환 작업을 시작하지 않습니다.")
        return

    if not hwp_files:
        logging.info(f"지정한 위치에 HWP 파일이 없습니다: {directory}")
        return

    logging.info(f"\n총 {len(hwp_files)}개의 HWP 파일을 발견했습니다. 검사 및 변환을 시작합니다.")
    logging.info(f"로그 파일 저장 경로: {log_file}")
    
    process_conversion_flow(hwp_files, restart_interval, output_dir, str(directory),
                            progress_callback=progress_callback, cancel_event=cancel_event)

def run_all_drives(restart_interval: int = DEFAULT_RESTART_INTERVAL,
                   progress_callback=None, cancel_event=None) -> None:
    """
    사용자 PC의 모든 로컬 물리 드라이브를 감지하여 전체 드라이브 내 HWP 파일을 검색하고 일괄 변환합니다.
    이 작업의 로그 및 예외 보고서는 바탕화면의 'hwpx 변환 결과' 폴더에 생성됩니다.
    """
    output_dir = get_output_dir()

    current_date = datetime.now().strftime('%Y-%m-%d')
    log_file = setup_logging(output_dir, f"conversion_{current_date}.log")

    physical_drives = get_physical_drives()
    if not physical_drives:
        logging.error("스캔 및 접근 가능한 로컬 물리 드라이브를 감지하지 못했습니다.")
        return

    logging.info(f"로그 파일 저장 경로: {log_file}")
    drive_names = [d[0] for d in physical_drives]
    logging.info(f"감지된 드라이브 목록: {', '.join(drive_names)}")
    logging.info("모든 로컬 드라이브를 대상으로 백그라운드 탐색을 시작합니다...")

    all_hwp_files = []
    for drive, _ in physical_drives:
        if cancel_event and cancel_event.is_set():
            break
        logging.info(f"\n[{drive}] 드라이브 스캔 중...")
        drive_path = Path(drive)
        hwp_files = find_hwp_files(drive_path, recursive=True, cancel_event=cancel_event)
        logging.info(f" => {len(hwp_files)}개의 HWP 파일 발견")
        all_hwp_files.extend(hwp_files)

    if cancel_event and cancel_event.is_set():
        logging.info("\n[안내] 사용자 취소로 전체 드라이브 스캔을 중단했습니다.")
        return

    if not all_hwp_files:
        logging.info("\n검색된 HWP 파일이 발견되지 않았습니다.")
        write_report(output_dir, [], [], [], [], "전체 드라이브 스캔")
        return

    logging.info(f"\n전체 드라이브 통합 분석 완료: 총 {len(all_hwp_files)}개의 HWP 파일 발견")
    process_conversion_flow(all_hwp_files, restart_interval, output_dir, "전체 드라이브 스캔",
                            progress_callback=progress_callback, cancel_event=cancel_event)
