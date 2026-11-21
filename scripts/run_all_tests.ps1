Write-Host "==============================================================================" -ForegroundColor Cyan
Write-Host "CITYLINC VOICE AGENT - COMPLETE UNIFIED TEST SUITE RUNNER" -ForegroundColor Cyan
Write-Host "==============================================================================" -ForegroundColor Cyan

Write-Host "`n[1/2] Running Node.js MediaRecorder & VAD Capture Lifecycle Suite..." -ForegroundColor Yellow
node tests/test_app_capture_lifecycle.js
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERROR] Node.js test suite failed!" -ForegroundColor Red
    exit $LASTEXITCODE
}

Write-Host "`n[2/2] Running Python Deterministic Pytest Suite (220+ Tests)..." -ForegroundColor Yellow
python -m pytest
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERROR] Python pytest suite failed!" -ForegroundColor Red
    exit $LASTEXITCODE
}

Write-Host "`n==============================================================================" -ForegroundColor Green
Write-Host "[SUCCESS] ALL PYTHON (220+) AND JAVASCRIPT LIFECYCLE TESTS PASSED 100% GREEN!" -ForegroundColor Green
Write-Host "==============================================================================" -ForegroundColor Green
