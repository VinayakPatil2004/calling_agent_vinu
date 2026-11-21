@echo off
echo ==============================================================================
echo CITYLINC VOICE AGENT - COMPLETE UNIFIED TEST SUITE RUNNER
echo ==============================================================================

echo [1/2] Running Node.js MediaRecorder & VAD Capture Lifecycle Suite...
node tests/test_app_capture_lifecycle.js
if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] Node.js test suite failed!
    exit /b %ERRORLEVEL%
)

echo.
echo [2/2] Running Python Deterministic Pytest Suite (220+ Tests)...
python -m pytest
if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] Python pytest suite failed!
    exit /b %ERRORLEVEL%
)

echo.
echo ==============================================================================
echo [SUCCESS] ALL PYTHON (220+) AND JAVASCRIPT LIFECYCLE TESTS PASSED 100%% GREEN!
echo ==============================================================================
