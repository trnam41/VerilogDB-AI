@echo off
setlocal
chcp 65001 >nul
if "%TKLLS_RTL_LORA%"=="" if "%OPENAI_API_KEY%"=="" if exist "%~dp0training\artifacts\rtl-output-lora.gguf" (
    set "TKLLS_RTL_LORA=%~dp0training\artifacts\rtl-output-lora.gguf"
)
python "%~dp0agent\run_spec2rtl.py" design
set "result=%errorlevel%"
pause
exit /b %result%
