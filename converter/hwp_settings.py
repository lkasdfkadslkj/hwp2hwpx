import os
import glob
import json
import time
import logging

from .hwp_process import get_hwp_pids, create_hwp_instance, cleanup_spawned_hwp

# 한글 사용자 설정(Config*.json)의 기본 저장 포맷 키와 HWPX 포맷 값
HWPX_FORMAT_KEY = "HwpxFormatDefaults"
HWPX_FORMAT_VALUE = 1


def get_hwp_config_files() -> list[str]:
    """
    한글 사용자 설정 파일(Config*.json) 경로 목록을 반환합니다.
    한글은 설치 직후에는 설정 파일을 만들지 않고, 사용자가 최초 1회 실행 후 종료하는
    시점에 %APPDATA%\\HNC\\User\\Hwp 에 생성하므로 빈 목록일 수 있습니다.
    """
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return []

    hwp_config_dir = os.path.join(appdata, "HNC", "User", "Hwp")
    if not os.path.isdir(hwp_config_dir):
        return []

    return glob.glob(os.path.join(hwp_config_dir, "Config*.json"))


def set_default_format_hwpx(config_files: list[str]) -> bool:
    """
    주어진 한글 설정 파일들의 기본 저장 포맷을 HWPX(1)로 고정합니다.
    하나 이상의 파일에 정상 반영되었으면(이미 설정된 경우 포함) True를 반환합니다.
    """
    success = False
    for filepath in config_files:
        try:
            with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
                data = json.load(f)

            # 이미 HWPX(1)로 설정되어 있다면 스킵
            if data.get(HWPX_FORMAT_KEY, None) == HWPX_FORMAT_VALUE:
                success = True
                continue

            data[HWPX_FORMAT_KEY] = HWPX_FORMAT_VALUE

            # 쓰기 도중 실패(디스크 부족·강제 종료)로 한글 설정 전체가 손상되지 않도록
            # 임시 파일에 완성한 뒤 원자 교체 (실패 시 원본은 그대로 보존됨)
            tmp_path = filepath + ".tmp"
            try:
                with open(tmp_path, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False)
                os.replace(tmp_path, filepath)
            except Exception:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                raise
            success = True
        except Exception as e:
            logging.warning(f"[경고] 한글 설정 파일 갱신 실패 ({os.path.basename(filepath)}): {e}")

    return success


def _generate_config_files_by_hwp_launch() -> None:
    """
    숨김 한글 인스턴스를 1회 실행-종료하여 설정 파일(Config*.json)을 생성시킵니다.
    (한글은 프로세스가 정상 종료되는 시점에 설정 파일을 기록하므로, Quit 후
    프로세스가 스스로 끝나기를 기다린 뒤에 강제 정리를 수행해야 합니다.)
    """
    hwp = create_hwp_instance()
    try:
        hwp.Quit()
    except Exception as e:
        logging.debug(f"hwp.Quit() 실패 (프로세스 강제 정리로 대체): {e}")
    # Quit 직후 즉시 강제종료하면 설정 파일 기록 전에 프로세스가 죽을 수 있으므로,
    # 최대 5초까지 자연 종료를 기다림 (이 함수는 한글 미실행 상태에서만 호출됨)
    for _ in range(50):
        if not get_hwp_pids():
            break
        time.sleep(0.1)
    cleanup_spawned_hwp()


def apply_default_format_hwpx() -> bool:
    """
    한글의 기본 저장 포맷을 HWPX로 설정합니다.
    설정 파일이 아직 없으면(한글을 한 번도 실행하지 않은 PC) 숨김 한글 인스턴스를
    1회 실행-종료하여 설정 파일을 생성시킨 뒤 반영합니다.

    주의: 한글 실행 중에 설정을 바꾸면 열려 있던 창이 종료될 때 기존 설정으로
    덮어쓰므로, 한글(백그라운드 변환 작업 포함)이 실행 중이 아닐 때 호출해야 합니다.
    """
    config_files = get_hwp_config_files()
    if not config_files:
        logging.info("[안내] 한글 설정 파일이 없어 한글을 1회 실행-종료하여 생성합니다...")
        try:
            _generate_config_files_by_hwp_launch()
        except Exception as e:
            logging.error(f"[오류] 설정 파일 생성을 위한 한글 실행 실패: {e}")
            return False

        config_files = get_hwp_config_files()
        if not config_files:
            logging.error("[오류] 한글 실행 후에도 설정 파일(Config*.json)을 찾지 못했습니다.")
            return False

    result = set_default_format_hwpx(config_files)
    if result:
        logging.info("[완료] 한글 기본 저장 형식이 HWPX로 설정되었습니다.")
    else:
        logging.error("[오류] 한글 기본 저장 형식 설정에 실패했습니다.")
    return result
