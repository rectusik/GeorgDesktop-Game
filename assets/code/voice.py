"""Лёгкое голосовое управление GeorgDesktop без тяжёлых офлайн-моделей.

Использует SpeechRecognition (Google API) при наличии микрофона/PyAudio,
либо встроенный движок распознавания речи Windows (System.Speech) через PowerShell.

В UI (VoiceHUDWidget) уходят pyqtSignal-ы:
  level_changed(float 0..1)  — реальный уровень громкости микрофона;
  text_recognized(str, bool) — что услышал движок и распознана ли команда;
  state_changed(str)         — "listening" | "processing";
  active_changed(bool)       — слушатель включён/выключен (показ/скрытие HUD);
  failed(str)                — движок недоступен (после 3 сбоев подряд).
"""

from __future__ import annotations

import errorlog

import array
import collections
import difflib
import math
import shutil
import subprocess
import sys
import threading
from typing import TYPE_CHECKING, Callable

from PyQt6.QtCore import QObject, pyqtSignal

if TYPE_CHECKING:
    from GeorgDesktop import GeorgAppController
    from pet import GeorgPetState
    from ui import GeorgUI

# Команда -> все фразы, которыми её можно сказать. Движок распознавания часто путает окончания
# («фрукт» вместо «фрукты»), поэтому у каждой команды есть резервные варианты.
COMMAND_ALIASES: dict[str, tuple[str, ...]] = {
    "фрукты": ("фрукты", "фрукт", "фруктов", "угадай фрукт"),
    "слова": ("слова", "слово", "слов", "словесная игра"),
    "курсор": ("курсор", "курсоры", "поймай курсор", "погоня"),
    "охота": ("охота", "охоту", "охотиться", "поохотимся"),
    "лови": ("лови", "ловить мандарины"),
    "мандарин": ("мандарин", "мандарины", "мандаринку", "мандаринчик"),
    "казино": ("казино", "казик", "рулетка", "рулетку", "крути", "крутить"),
    "спать": ("спать", "спи", "засыпай", "ложись", "ложись спать", "иди спать"),
    "проснуться": ("проснись", "просыпайся", "подъем", "подъём", "вставай", "георг проснись", "георг вставай", "георг подъем"),
    "стоять": ("стоять", "стой", "стоим", "замри", "не ходи", "георг стой", "георг стоять"),
    "ходить": ("георг ходи", "георг иди", "ходи", "иди", "ходить", "идти", "гуляй", "георг гуляй"),
    "факт": ("факт", "факты", "расскажи факт", "скажи факт"),
    "георг": ("георг", "жорж", "егор"),
    # «Камень, ножницы, бумага»: запасные варианты на случай неточного распознавания.
    "цуефа": (
        "цуефа", "камень ножницы бумага", "цу е фа", "цуе фа", "суефа", "су е фа",
        "камень ножницы", "ножницы бумага",
    ),
}

# Ходы во время активной игры: ход -> все фразы (с запасными формами).
RPS_MOVE_ALIASES: dict[str, tuple[str, ...]] = {
    "rock": ("камень", "камни", "камешек", "камня", "камню"),
    "scissors": ("ножницы", "ножниц", "ножница"),
    "paper": ("бумага", "бумагу", "бумажка", "бумаги", "бумажку"),
}
RPS_FUZZY_CUTOFF = 0.8

KNOWN_COMMANDS = tuple(COMMAND_ALIASES)
FUZZY_MIN_LEN = 5  # нечёткое сравнение только для слов от 5 букв (короткие путаются с чем угодно)
FUZZY_CUTOFF = 0.84


def _normalize(text: str) -> str:
    """Нижний регистр, ё -> е, без знаков препинания, одиночные пробелы."""
    text = text.lower().replace("ё", "е")
    cleaned = "".join(ch if (ch.isalnum() or ch.isspace()) else " " for ch in text)
    return " ".join(cleaned.split())


def _alias_table() -> list[tuple[str, str]]:
    """[(нормализованная фраза, команда)] — длинные фразы первыми («георг ходи» раньше «георг»)."""
    table = [(_normalize(a), cmd) for cmd, aliases in COMMAND_ALIASES.items() for a in aliases]
    table.sort(key=lambda item: (-len(item[0].split()), -len(item[0])))
    return table


_ALIAS_TABLE = _alias_table()


def match_command(text: str) -> str | None:
    """Находит команду во фразе: точные слова/фразы, потом нечёткое совпадение длинных слов."""
    norm = _normalize(text)
    if not norm:
        return None
    padded = f" {norm} "
    for alias, cmd in _ALIAS_TABLE:  # целыми словами, чтобы «иди» не ловилось в «приди»
        if f" {alias} " in padded:
            return cmd
    tokens = [t for t in norm.split() if len(t) >= FUZZY_MIN_LEN]
    if tokens:
        singles = [(a, cmd) for a, cmd in _ALIAS_TABLE if " " not in a and len(a) >= FUZZY_MIN_LEN]
        names = [a for a, _ in singles]
        for token in tokens:
            close = difflib.get_close_matches(token, names, n=1, cutoff=FUZZY_CUTOFF)
            if close:
                return next(cmd for a, cmd in singles if a == close[0])
    return None


def match_rps_move(text: str) -> str | None:
    """Знак из фразы («камень», «ножницы», «бумага» и формы). Два разных знака сразу — неоднозначно -> None."""
    table = {_normalize(a): move for move, aliases in RPS_MOVE_ALIASES.items() for a in aliases}
    found: set[str] = set()
    for token in _normalize(text).split():
        if token in table:
            found.add(table[token])
        elif len(token) >= FUZZY_MIN_LEN:
            close = difflib.get_close_matches(token, list(table), n=1, cutoff=RPS_FUZZY_CUTOFF)
            if close:
                found.add(table[close[0]])
    return next(iter(found)) if len(found) == 1 else None


def _sapi_phrases() -> list[str]:
    """Все фразы для грамматики встроенного распознавания Windows (иначе «фрукт» не распознается)."""
    seen: list[str] = []
    for aliases in (*COMMAND_ALIASES.values(), *RPS_MOVE_ALIASES.values()):
        for a in aliases:
            phrase = _normalize(a)
            if phrase and phrase not in seen:
                seen.append(phrase)
    return seen

MAX_CONSECUTIVE_FAILURES = 3
RESTART_PAUSE_S = 2.0
PHRASE_LIMIT_S = 4.0
MIN_PHRASE_S = 0.25

_SAPI_SCRIPT_TEMPLATE = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Speech
$rec = New-Object System.Speech.Recognition.SpeechRecognitionEngine
$rec.SetInputToDefaultAudioDevice()
$choices = New-Object System.Speech.Recognition.Choices
@(__PHRASES__) | ForEach-Object { $choices.Add($_) }
$gb = New-Object System.Speech.Recognition.GrammarBuilder($choices)
$grammar = New-Object System.Speech.Recognition.Grammar($gb)
$rec.LoadGrammar($grammar)
Register-ObjectEvent -InputObject $rec -EventName SpeechRecognized -SourceIdentifier SR | Out-Null
Register-ObjectEvent -InputObject $rec -EventName AudioLevelUpdated -SourceIdentifier LV | Out-Null
$rec.RecognizeAsync([System.Speech.Recognition.RecognizeMode]::Multiple)
while ($true) {
    $e = Wait-Event -Timeout 1
    if ($null -eq $e) { continue }
    if ($e.SourceIdentifier -eq 'LV') {
        Write-Output ("LVL:" + $e.SourceEventArgs.AudioLevel)
    } elseif ($e.SourceIdentifier -eq 'SR') {
        if ($e.SourceEventArgs.Result.Confidence -gt 0.5) {
            Write-Output ("TXT:" + $e.SourceEventArgs.Result.Text)
        }
    }
    Remove-Event -EventIdentifier $e.EventIdentifier
}
"""


_SAPI_SCRIPT = _SAPI_SCRIPT_TEMPLATE.replace(
    "__PHRASES__", ",".join('"' + p.replace('"', "") + '"' for p in _sapi_phrases())
)


def _rms16(data: bytes) -> float:
    """RMS 16-битных семплов без audioop (его нет в Python 3.13+)."""
    n = len(data) // 2
    if n == 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(data[: n * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    return math.sqrt(sum(s * s for s in samples) / n)


class VoiceController(QObject):
    """Фоновый слушатель голосовых команд с минимальным весом зависимостей."""

    level_changed = pyqtSignal(float)
    text_recognized = pyqtSignal(str, bool)
    chat_text_recognized = pyqtSignal(str)
    state_changed = pyqtSignal(str)
    active_changed = pyqtSignal(bool)
    failed = pyqtSignal(str)

    def __init__(
        self,
        controller: "GeorgAppController",
        pet: "GeorgPetState",
        ui: "GeorgUI",
        on_command: Callable[[str], None],
    ) -> None:
        super().__init__()
        self.controller = controller
        self.pet = pet
        self.ui = ui
        self.on_command = on_command

        self._running = False
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._stop_event = threading.Event()
        self._busy = threading.Event()  # идёт распознавание фразы
        self._chat_capture_requested = False
        self._chat_capture_started_listener = False

    # --- Управление ---

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._stop_event = threading.Event()  # свой Event на каждый запуск
        self._thread = threading.Thread(
            target=self._listen_loop, args=(self._stop_event,), daemon=True
        )
        self._thread.start()
        self.active_changed.emit(True)

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()
        self._kill_proc()
        self.active_changed.emit(False)

    def begin_chat_capture(self) -> bool:
        if self._chat_capture_requested:
            return False
        self._chat_capture_requested = True
        self._chat_capture_started_listener = not self._running
        if not self._running:
            self.start()
        return True

    def cancel_chat_capture(self) -> None:
        started_listener = self._chat_capture_started_listener
        self._chat_capture_requested = False
        self._chat_capture_started_listener = False
        if started_listener and not self.pet.voice_enabled:
            self.stop()

    def _kill_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _listen_loop(self, stop: threading.Event) -> None:
        if self._try_speech_recognition(stop):
            return
        if stop.is_set():
            return
        if sys.platform.startswith("win") and shutil.which("powershell"):
            self._listen_windows_sapi(stop)
            return
        self.failed.emit("Голос недоступен: нет микрофона/PyAudio или связи с распознаванием.")

    # --- Движок 1: SpeechRecognition (с реальным уровнем громкости) ---

    def _try_speech_recognition(self, stop: threading.Event) -> bool:
        """True — движок работал и остановлен штатно; False — недоступен (нужен фоллбэк)."""
        try:
            import speech_recognition as sr  # type: ignore
        except ImportError:
            return False

        try:
            recognizer = sr.Recognizer()
            mic = sr.Microphone()
        except Exception:
            errorlog.silent()
            return False

        mic_failures = 0
        net_failures = [0]  # общий счётчик с потоками распознавания
        while not stop.is_set():
            try:
                self._stream_session(sr, recognizer, mic, stop, net_failures)
                mic_failures = 0
            except Exception:
                errorlog.silent()
                mic_failures += 1
                if mic_failures >= MAX_CONSECUTIVE_FAILURES:
                    return False
                stop.wait(RESTART_PAUSE_S)
                continue
            if net_failures[0] >= MAX_CONSECUTIVE_FAILURES:
                return False  # Google недоступен — пробуем встроенный движок Windows
        return True

    def _stream_session(self, sr, recognizer, mic, stop, net_failures) -> None:
        with mic as source:
            recognizer.adjust_for_ambient_noise(source, duration=0.5)
            threshold = max(float(recognizer.energy_threshold), 200.0)
            chunk = int(source.CHUNK)
            rate = int(source.SAMPLE_RATE)
            width = int(source.SAMPLE_WIDTH)
            chunk_s = chunk / rate

            pre = collections.deque(maxlen=max(1, int(0.3 / chunk_s)))
            frames: list[bytes] = []
            talking = False
            quiet = 0
            end_quiet = max(1, int(0.7 / chunk_s))
            max_chunks = max(1, int(PHRASE_LIMIT_S / chunk_s))
            min_chunks = max(1, int(MIN_PHRASE_S / chunk_s))
            norm = max(threshold * 4.0, 1500.0)

            self.state_changed.emit("listening")
            while not stop.is_set() and net_failures[0] < MAX_CONSECUTIVE_FAILURES:
                data = source.stream.read(chunk)
                if not data:
                    continue
                rms = _rms16(data) if width == 2 else 0.0
                self.level_changed.emit(min(1.0, rms / norm))

                if rms >= threshold:
                    if not talking:
                        talking = True
                        frames = list(pre)
                    frames.append(data)
                    quiet = 0
                elif talking:
                    frames.append(data)
                    quiet += 1
                else:
                    pre.append(data)

                if talking and (quiet >= end_quiet or len(frames) >= max_chunks):
                    voiced = len(frames) - quiet
                    raw = b"".join(frames)
                    talking = False
                    frames = []
                    quiet = 0
                    pre.clear()
                    if voiced >= min_chunks and not self._busy.is_set():
                        self._busy.set()
                        threading.Thread(
                            target=self._recognize_worker,
                            args=(sr, recognizer, raw, rate, width, net_failures),
                            daemon=True,
                        ).start()

    def _recognize_worker(self, sr, recognizer, raw, rate, width, net_failures) -> None:
        try:
            self.state_changed.emit("processing")
            audio = sr.AudioData(raw, rate, width)
            try:
                text = recognizer.recognize_google(audio, language="ru-RU").strip().lower()
            except sr.UnknownValueError:
                self.text_recognized.emit("…", False)
                return
            except sr.RequestError:
                net_failures[0] += 1
                self.text_recognized.emit("нет связи с распознаванием", False)
                return
            except Exception:
                errorlog.silent()
                return
            net_failures[0] = 0
            self._dispatch_recognized_text(text)
        finally:
            self.state_changed.emit("listening")
            self._busy.clear()

    # --- Движок 2: System.Speech через PowerShell ---

    def _listen_windows_sapi(self, stop: threading.Event) -> None:
        """Встроенный движок Windows System.Speech.Recognition без внешних моделей."""
        failures = 0
        while not stop.is_set():
            got_output = False
            proc: subprocess.Popen | None = None
            try:
                proc = subprocess.Popen(
                    [
                        "powershell",
                        "-NoProfile",
                        "-NonInteractive",
                        "-WindowStyle",
                        "Hidden",
                        "-Command",
                        _SAPI_SCRIPT,
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                self._proc = proc
                self.state_changed.emit("listening")
                if proc.stdout is not None:
                    for line in proc.stdout:
                        if stop.is_set():
                            break
                        line = line.strip()
                        if not line:
                            continue
                        got_output = True
                        if line.startswith("LVL:"):
                            try:
                                self.level_changed.emit(min(1.0, float(line[4:]) / 50.0))
                            except ValueError:
                                pass
                        elif line.startswith("TXT:"):
                            self._dispatch_recognized_text(line[4:].strip().lower())
            except OSError:
                pass
            finally:
                if proc is not None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                if self._proc is proc:
                    self._proc = None

            if stop.is_set():
                return
            failures = 0 if got_output else failures + 1
            if failures >= MAX_CONSECUTIVE_FAILURES:
                self.failed.emit(
                    "Голос недоступен: PowerShell/микрофон не отвечают (3 сбоя подряд)."
                )
                return
            stop.wait(RESTART_PAUSE_S)  # пауза перед перезапуском, чтобы не грузить CPU

    # --- Разбор команды ---

    def _dispatch_recognized_text(self, text: str) -> None:
        text = text.strip().lower()
        if not text:
            return
        if self._chat_capture_requested:
            started_listener = self._chat_capture_started_listener
            self._chat_capture_requested = False
            self._chat_capture_started_listener = False
            self.text_recognized.emit(text, True)
            self.chat_text_recognized.emit(text)
            if started_listener and not self.pet.voice_enabled:
                self.stop()
            return
        if self.controller.games.rps_active:  # идёт отсчёт: ждём знак до того, как Георг выдал свой
            move = match_rps_move(text)
            if move is not None:
                self.text_recognized.emit(text, True)
                self.on_command(f"rps:{move}")
                return
        if self.controller.games.word_game_active:
            first_word = text.split()[0]
            self.text_recognized.emit(first_word, True)
            self.on_command(f"word:{first_word}")
            return
        cmd = match_command(text)
        if cmd is not None:
            self.text_recognized.emit(text, True)
            self.on_command(cmd)
            return
        self.text_recognized.emit(text, False)
