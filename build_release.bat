@echo off
chcp 65001 >nul
rem Использование: build_release.bat 2.1   (версия должна совпадать с APP_VERSION в GeorgDesktop.py)
if "%1"=="" (
  echo Укажи версию, например: build_release.bat 2.1
  exit /b 1
)
set VER=%1

pip install pyinstaller
pyinstaller --noconsole --onefile --name GeorgDesktop --paths assets\code --hidden-import speech_recognition --hidden-import pypresence GeorgDesktop.py
if errorlevel 1 exit /b 1

rmdir /S /Q release_tmp 2>nul
mkdir release_tmp\assets
copy dist\GeorgDesktop.exe release_tmp\ >nul
xcopy assets\code release_tmp\assets\code /E /I /Q >nul
xcopy assets\texture release_tmp\assets\texture /E /I /Q >nul
xcopy assets\text release_tmp\assets\text /E /I /Q >nul
if exist assets\patchnotes xcopy assets\patchnotes release_tmp\assets\patchnotes /E /I /Q >nul
if exist assets\sounds xcopy assets\sounds release_tmp\assets\sounds /E /I /Q >nul
rem save.json в архив НЕ кладём — сохранение игрока обновление не трогает.

powershell -NoProfile -Command "Compress-Archive -Path 'release_tmp\*' -DestinationPath 'GeorgDesktop-%VER%.zip' -Force"
rmdir /S /Q release_tmp
echo Готово: GeorgDesktop-%VER%.zip  ^(загрузи его в GitHub Release с тегом v%VER%^)
