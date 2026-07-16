import logging
import atexit
import signal
import sys
import time
from pyhwpx import Hwp

# pywin32 라이브러리 임포트 (pyhwpx 설치 시 의존성으로 자동 설치됨)
import win32process
import win32api
import win32con
import win32file
import win32event

from .config import HWP_MSGBOX_SUPPRESS

class _State:
    """모듈 내부 상태 관리 객체. bare global 변수 대신 사용합니다."""
    def __init__(self):
        self.spawned_pid: int | None = None

_state = _State()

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

        # PID 재사용 방어: 프로세스가 이미 스스로 종료된 뒤라면 같은 PID가 무관한
        # 프로세스에 재할당됐을 수 있으므로, 현재 Hwp.exe 목록에 없으면 종료를 생략
        if pid not in get_hwp_pids():
            logging.debug(f"[안내] 한글 프로세스(PID: {pid})는 이미 종료되어 있습니다.")
            _state.spawned_pid = None
            time.sleep(0.5)  # COM 객체 해제 안전 마진
            return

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
