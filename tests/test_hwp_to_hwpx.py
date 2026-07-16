"""hwp_to_hwpx 핵심 순수 함수 단위 테스트 (COM/한글 프로그램 없이 실행 가능).

실행 방법 (프로젝트 루트에서):
    python -m unittest discover -s tests -v
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import win32con
import win32file

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from converter import (
    FileStatus, is_valid_hwp, should_convert, find_hwp_files, write_report,
    init_db, upsert_history_record, calculate_file_hash, copy_file_times,
    read_hwp_attributes, set_default_format_hwpx,
)

OLE2_MAGIC = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'
HWP3_HEADER = b'HWP Document File V3.00 \x1a\x01' + b'\x00' * 8
VALID_HWP_CONTENT = OLE2_MAGIC + b'\x00' * 24


class TempDirTestCase(unittest.TestCase):
    """임시 디렉토리를 만들고 정리하는 공통 베이스."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hwp2hwpx_test_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_file(self, name: str, content: bytes = VALID_HWP_CONTENT) -> Path:
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path


class IsValidHwpTest(TempDirTestCase):
    def test_ole2_signature_is_valid(self):
        path = self.make_file("doc.hwp", VALID_HWP_CONTENT)
        self.assertTrue(is_valid_hwp(path))

    def test_hwp3_signature_is_valid(self):
        path = self.make_file("old.hwp", HWP3_HEADER)
        self.assertTrue(is_valid_hwp(path))

    def test_garbage_content_is_invalid(self):
        path = self.make_file("fake.hwp", b'this is not a hwp file at all!!')
        self.assertFalse(is_valid_hwp(path))

    def test_empty_file_is_invalid(self):
        path = self.make_file("empty.hwp", b'')
        self.assertFalse(is_valid_hwp(path))

    def test_missing_file_is_invalid(self):
        self.assertFalse(is_valid_hwp(self.tmp / "no_such_file.hwp"))


class ShouldConvertTest(TempDirTestCase):
    def test_temp_file_skipped(self):
        path = self.make_file("~backup.hwp")
        status, reason, _, _ = should_convert(path)
        self.assertIs(status, FileStatus.SKIP_TEMP)
        self.assertIn("임시", reason)

    def test_zero_byte_skipped(self):
        path = self.make_file("zero.hwp", b'')
        status, _, _, _ = should_convert(path)
        self.assertIs(status, FileStatus.SKIP_ZERO)

    def test_invalid_magic_skipped(self):
        path = self.make_file("fake.hwp", b'garbage content here!!!!')
        status, _, _, _ = should_convert(path)
        self.assertIs(status, FileStatus.SKIP_INVALID)

    def test_fresh_valid_file_is_ok_with_hash(self):
        path = self.make_file("doc.hwp")
        status, reason, file_hash, mtime = should_convert(path)
        self.assertIs(status, FileStatus.OK)
        self.assertEqual(file_hash, calculate_file_hash(path))
        self.assertGreater(mtime, 0)

    def test_newer_hwpx_skips_by_physical_comparison(self):
        src = self.make_file("doc.hwp")
        dest = self.make_file("doc.hwpx", b'converted')
        # 원본이 결과물보다 오래된 것으로 설정
        os.utime(src, (1000000000, 1000000000))
        os.utime(dest, (2000000000, 2000000000))
        status, reason, _, _ = should_convert(src)
        self.assertIs(status, FileStatus.SKIP_ALREADY)
        self.assertIn("물리파일", reason)

    def test_older_hwpx_triggers_reconversion(self):
        src = self.make_file("doc.hwp")
        dest = self.make_file("doc.hwpx", b'converted')
        os.utime(src, (2000000000, 2000000000))
        os.utime(dest, (1000000000, 1000000000))
        status, _, _, _ = should_convert(src)
        self.assertIs(status, FileStatus.OK)

    def test_db_fast_path_skips_hash_when_mtime_unchanged(self):
        src = self.make_file("doc.hwp")
        dest = self.make_file("doc.hwpx", b'converted')
        # 물리 비교로는 SKIP되지 않도록 결과물을 더 오래된 것으로 설정
        os.utime(src, (2000000000, 2000000000))
        os.utime(dest, (1000000000, 1000000000))

        conn = init_db(self.tmp)
        try:
            stored_hash = "stored-hash-sentinel"
            upsert_history_record(conn, src, stored_hash, src.stat().st_mtime, 'SUCCESS', '')
            status, reason, file_hash, _ = should_convert(src, conn)
            self.assertIs(status, FileStatus.SKIP_ALREADY)
            self.assertIn("수정 시각", reason)
            # 빠른 경로는 해시를 재계산하지 않고 DB의 해시를 그대로 반환한다
            self.assertEqual(file_hash, stored_hash)
        finally:
            conn.close()

    def test_exclusively_locked_file_is_skip_locked(self):
        """독점 잠금 파일은 '손상/가짜'가 아니라 '잠김'으로 분류되어야 한다."""
        path = self.make_file("locked.hwp")
        handle = win32file.CreateFile(
            str(path), win32con.GENERIC_READ | win32con.GENERIC_WRITE,
            0, None, win32con.OPEN_EXISTING, win32con.FILE_ATTRIBUTE_NORMAL, None)
        try:
            status, reason, _, _ = should_convert(path)
            self.assertIs(status, FileStatus.SKIP_LOCKED)
            self.assertIn("잠겨", reason)
        finally:
            handle.Close()

    def test_db_success_but_missing_hwpx_reconverts(self):
        """DB에 성공 기록이 있어도 .hwpx가 삭제됐으면 다시 변환 대상이어야 한다."""
        src = self.make_file("doc.hwp")
        conn = init_db(self.tmp)
        try:
            upsert_history_record(conn, src, calculate_file_hash(src),
                                  src.stat().st_mtime, 'SUCCESS', '')
            status, _, _, _ = should_convert(src, conn)
            self.assertIs(status, FileStatus.OK)
        finally:
            conn.close()


class FindHwpFilesTest(TempDirTestCase):
    def _build_tree(self):
        self.make_file("a.hwp")
        self.make_file("x.txt", b'text')
        self.make_file("sub/b.HWP")
        self.make_file("node_modules/c.hwp")
        self.make_file(".hidden/d.hwp")

    def test_non_recursive_finds_top_level_only(self):
        self._build_tree()
        found = {p.name for p in find_hwp_files(self.tmp, recursive=False)}
        self.assertEqual(found, {"a.hwp"})

    def test_recursive_excludes_blacklisted_and_hidden_dirs(self):
        self._build_tree()
        found = {p.name for p in find_hwp_files(self.tmp, recursive=True)}
        self.assertEqual(found, {"a.hwp", "b.HWP"})

    def test_cancel_event_stops_scan(self):
        self._build_tree()
        cancel = threading.Event()
        cancel.set()
        found = find_hwp_files(self.tmp, recursive=True, cancel_event=cancel)
        self.assertEqual(found, [])


class ReadHwpAttributesTest(TempDirTestCase):
    """HWP 5.0 FileHeader 속성 플래그 파싱 검증 (bit1: 암호, bit2: 배포용)."""

    def _make_with_flags(self, flags: int):
        header = b"HWP Document File" + b"\x00" * 15        # 시그니처 32바이트
        header += (0x05010107).to_bytes(4, "little")         # 버전 4바이트
        header += flags.to_bytes(4, "little")                # 속성 플래그 4바이트
        content = OLE2_MAGIC + b"\x00" * 100 + header + b"\x00" * 20
        return self.make_file("flagged.hwp", content)

    def test_distribution_flag(self):
        path = self._make_with_flags(0x05)   # 압축 + 배포용 (실측 샘플과 동일 값)
        self.assertEqual(read_hwp_attributes(path), (False, True))

    def test_password_flag(self):
        path = self._make_with_flags(0x03)   # 압축 + 암호
        self.assertEqual(read_hwp_attributes(path), (True, False))

    def test_plain_document(self):
        path = self._make_with_flags(0x01)   # 압축만
        self.assertEqual(read_hwp_attributes(path), (False, False))

    def test_no_signature(self):
        path = self.make_file("nosig.hwp", OLE2_MAGIC + b"\x00" * 64)
        self.assertEqual(read_hwp_attributes(path), (False, False))

    def test_missing_file(self):
        self.assertEqual(read_hwp_attributes(self.tmp / "no_such.hwp"), (False, False))


class CopyFileTimesTest(TempDirTestCase):
    def test_copies_modified_and_creation_time(self):
        src = self.make_file("original.hwp")
        dest = self.make_file("converted.hwpx", b'converted content')
        # 원본을 과거 시각으로 설정
        past = 1500000000  # 2017-07-14
        os.utime(src, (past, past))

        self.assertTrue(copy_file_times(src, dest))

        src_st, dest_st = src.stat(), dest.stat()
        # 수정 시각이 초 단위까지 일치해야 한다 (탐색기 표시 기준)
        self.assertEqual(int(dest_st.st_mtime), int(src_st.st_mtime))
        # 생성 시각도 원본과 일치해야 한다
        src_created = getattr(src_st, 'st_birthtime', None) or src_st.st_ctime
        dest_created = getattr(dest_st, 'st_birthtime', None) or dest_st.st_ctime
        self.assertEqual(int(dest_created), int(src_created))

    def test_returns_false_for_missing_source(self):
        dest = self.make_file("converted.hwpx", b'x')
        self.assertFalse(copy_file_times(self.tmp / "no_such.hwp", dest))


class WriteReportTest(TempDirTestCase):
    def test_report_contains_all_sections_and_entries(self):
        write_report(
            self.tmp,
            skipped_temp=[(Path("C:/docs/~tmp.hwp"), "임시 파일")],
            skipped_zero=[(Path("C:/docs/zero.hwp"), "0바이트")],
            skipped_invalid=[(Path("C:/docs/fake.hwp"), "시그니처 불일치")],
            failed_files=[(Path("C:/docs/fail.hwp"), "타임아웃")],
            target_desc="테스트 경로",
        )
        report = (self.tmp / "conversion_report.txt").read_text(encoding="utf-8")
        self.assertIn("[1] 임시/백업 파일 제외 목록 (총 1개)", report)
        self.assertIn("[2] 0바이트 파일 제외 목록 (총 1개)", report)
        self.assertIn("[3] 손상/유효하지 않은 HWP 파일 제외 목록 (총 1개)", report)
        self.assertIn("[4] 변환 중 오류 및 실패 목록 (총 1개)", report)
        for name in ("~tmp.hwp", "zero.hwp", "fake.hwp", "fail.hwp"):
            self.assertIn(name, report)
        self.assertIn("테스트 경로", report)

    def test_report_with_empty_lists(self):
        write_report(self.tmp, [], [], [], [], "빈 경로")
        report = (self.tmp / "conversion_report.txt").read_text(encoding="utf-8")
        self.assertIn("제외된 임시/백업 파일이 없습니다.", report)
        self.assertIn("변환 실패 또는 오류 파일이 없습니다.", report)


class SetDefaultFormatHwpxTest(TempDirTestCase):
    """한글 설정 파일(Config*.json)의 기본 저장 포맷 HWPX 고정 검증."""

    def _make_config(self, name: str, data: dict) -> Path:
        path = self.tmp / name
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def test_sets_key_and_preserves_other_settings(self):
        cfg = self._make_config("Config120.json", {"AddOldHwp": 0, "한글옵션": "값"})
        self.assertTrue(set_default_format_hwpx([str(cfg)]))
        data = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertEqual(data["HwpxFormatDefaults"], 1)
        # 기존 설정은 그대로 유지되어야 한다
        self.assertEqual(data["AddOldHwp"], 0)
        self.assertEqual(data["한글옵션"], "값")
        # 원자 교체에 사용한 임시 파일이 남아 있지 않아야 한다
        self.assertEqual(list(self.tmp.glob("*.tmp")), [])

    def test_already_set_returns_true_without_rewrite(self):
        cfg = self._make_config("Config120.json", {"HwpxFormatDefaults": 1})
        before_mtime = cfg.stat().st_mtime
        self.assertTrue(set_default_format_hwpx([str(cfg)]))
        # 이미 설정된 파일은 다시 쓰지 않는다
        self.assertEqual(cfg.stat().st_mtime, before_mtime)

    def test_overwrites_non_hwpx_value(self):
        cfg = self._make_config("Config120.json", {"HwpxFormatDefaults": 0})
        self.assertTrue(set_default_format_hwpx([str(cfg)]))
        data = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertEqual(data["HwpxFormatDefaults"], 1)

    def test_invalid_json_returns_false(self):
        broken = self.tmp / "Config120.json"
        broken.write_text("{ not valid json", encoding="utf-8")
        self.assertFalse(set_default_format_hwpx([str(broken)]))

    def test_empty_file_list_returns_false(self):
        self.assertFalse(set_default_format_hwpx([]))

    def test_one_success_among_broken_files_returns_true(self):
        broken = self.tmp / "Config110.json"
        broken.write_text("{ not valid json", encoding="utf-8")
        good = self._make_config("Config120.json", {})
        self.assertTrue(set_default_format_hwpx([str(broken), str(good)]))
        data = json.loads(good.read_text(encoding="utf-8"))
        self.assertEqual(data["HwpxFormatDefaults"], 1)


if __name__ == "__main__":
    unittest.main()
