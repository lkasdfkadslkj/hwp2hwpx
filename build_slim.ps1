# ============================================================
#  build_slim.ps1
#  버전 고정 + lazy-import 패치 기반 "슬림" 빌드.
#  numpy / pandas / openpyxl 를 exe 에서 제외한다.
#  (PIL 은 customtkinter 가 GUI 이미지에 사용하므로 제외하지 않는다.)
#  (venv 에 zstandard 가 설치돼 있어 onefile 압축본이 된다.)
#  결과물: dist_compare\hwp2hwpx_slim.exe
# ============================================================

$root = "C:\Users\KIC\Desktop\hwp2hwpx"
$cmp  = "$root\dist_compare"
$py   = "$root\build_venv\Scripts\python.exe"

# 어느 폴더에서 실행하든 Nuitka 가 상대경로 main.py 를 찾도록 작업 디렉터리를 고정한다.
# (이걸 안 하면 CWD 가 프로젝트 폴더가 아닐 때 "FATAL: file 'main.py' is not found" 발생)
Set-Location $root

# === 1. lazy-import 패치 (멱등) ===
Write-Host "1. pyhwpx lazy-import 패치..."
& $py "$root\patch_pyhwpx.py"

# === 2. 검증: import 시 numpy/pandas/PIL 이 로드되지 않아야 함 ===
Write-Host "2. lazy 검증..."
$verify = & $py -c "import sys; from pyhwpx import Hwp; leaked=[m for m in ('numpy','pandas','PIL') if m in sys.modules]; print('VERIFY_OK' if not leaked else ('VERIFY_FAIL '+str(leaked)))"
Write-Host $verify
if ($verify -notmatch "VERIFY_OK") {
    Write-Host "SLIM_ABORT 검증 실패 - 빌드 중단"
    exit 1
}

if (Test-Path "$root\build_slim") { Remove-Item -Recurse -Force "$root\build_slim" -ErrorAction SilentlyContinue }

# === 3. numpy/pandas/PIL/openpyxl 제외하고 빌드 ===
Write-Host "=================================================="
Write-Host "  SLIM 빌드 시작 (numpy/pandas/PIL/openpyxl 제외)"
Write-Host "=================================================="
& $py -m nuitka --standalone --onefile `
  --windows-console-mode=disable `
  --enable-plugin=tk-inter `
  --include-package-data=customtkinter `
  --include-module=win32timezone `
  --include-module=sqlite3 `
  --include-module=csv `
  --nofollow-import-to=numpy `
  --nofollow-import-to=pandas `
  --nofollow-import-to=openpyxl `
  --assume-yes-for-downloads `
  --jobs=4 `
  --output-dir=build_slim `
  --output-filename=hwp2hwpx.exe `
  --company-name="KIC" `
  --product-name="HWP to HWPX Converter" `
  --file-version=1.0.0.0 `
  --product-version=1.0.0 `
  --file-description="HWP to HWPX Converter" `
  main.py
$rc = $LASTEXITCODE

if (Test-Path "$root\build_slim\hwp2hwpx.exe") {
    Copy-Item "$root\build_slim\hwp2hwpx.exe" "$cmp\hwp2hwpx_slim.exe" -Force
    $sz = (Get-Item "$cmp\hwp2hwpx_slim.exe").Length
    Write-Host ("RESULT_SLIM_OK bytes={0} mb={1:N2}" -f $sz, ($sz/1MB))
} else {
    Write-Host "RESULT_SLIM_FAILED (nuitka exit=$rc)"
    exit 1
}

Write-Host ""
Write-Host "SLIM_DONE - 비교폴더 현황:"
Get-ChildItem $cmp -Filter *.exe | Sort-Object Name | ForEach-Object { Write-Host ("  {0} = {1:N2} MB" -f $_.Name, ($_.Length/1MB)) }
