import logging
import traceback
import threading
from pathlib import Path
from pyhwpx import Hwp

# pywin32 라이브러리 임포트 (pyhwpx 설치 시 의존성으로 자동 설치됨)
import pythoncom
import win32com.client

from .config import CONVERT_TIMEOUT_SECONDS, FailureKind, FailureCategory
from .inspection import copy_file_times, read_hwp_attributes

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
