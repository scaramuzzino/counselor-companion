@echo off
REM ============================================================
REM  Counselor Companion - Installazione Windows
REM  Uso: ESTRAI TUTTO lo zip in una cartella, poi doppio click
REM  qui. NON lanciare questo file da dentro l'archivio zip!
REM ============================================================
setlocal EnableDelayedExpansion
set "SRC=%~dp0counselor-companion"
set "DST=%LOCALAPPDATA%\Counselor"

echo.
echo  Installazione Counselor Companion in: %DST%
echo  Sorgente: %SRC%
echo.

if not exist "%SRC%\counselor-companion.exe" (
  echo  *** ERRORE ***
  echo  Non trovo counselor-companion.exe accanto a questo file:
  echo     %SRC%
  echo.
  echo  Probabilmente hai lanciato INSTALLA.cmd da DENTRO lo zip.
  echo  1. tasto destro su Counselor-Companion-windows.zip
  echo  2. "Estrai tutto..." in una cartella qualsiasi
  echo  3. nella cartella estratta: doppio click su INSTALLA.cmd
  echo.
  pause
  exit /b 1
)

mkdir "%DST%" 2>nul
echo  Copia dei file in corso...
robocopy "%SRC%" "%DST%\counselor-companion" /E /NFL /NDL /NJH /NJS >nul
if errorlevel 8 (
  echo  ERRORE nella copia. Chiudi eventuali Companion aperti e riprova.
  pause
  exit /b 1
)
echo  Copia OK.

echo  Esclusione antivirus...
powershell -NoProfile -Command "try { Add-MpPreference -ExclusionPath '%DST%' -ErrorAction Stop } catch { exit 1 }" >nul 2>&1
if errorlevel 1 goto :excl_fail
echo  Esclusione aggiunta.
goto :excl_done
:excl_fail
echo  Nota: esclusione automatica non riuscita (serve per Windows Defender).
echo.
echo  *** SE USI BITDEFENDER (o altro antivirus) ***
echo  Potrebbe aver messo in quarantena python313.dll:
echo   1. Apri Bitdefender -^> Notifiche/Quarantena -^> ripristina il file
echo   2. Aggiungi l'eccezione sulla cartella:  %DST%
echo   3. Rilancia counselor-companion.exe
echo.
echo  Se l'antivirus cancella file, aggiungi a mano l'esclusione su: %DST%
:excl_done

if not exist "%DST%\counselor-companion\counselor-companion.exe" (
  echo  ERRORE: l'exe non e' stato copiato. Antivirus? Prova di nuovo.
  pause
  exit /b 1
)

echo  Avvio del Companion...
start "" "%DST%\counselor-companion\counselor-companion.exe"
echo.
echo  Fatto! Il Companion resta in background (icona vicino all'orologio).
echo  Ora apri WoW, fai /co -^> Collega account -^> incolla il pairing-code -^> /reload.
echo.
pause
