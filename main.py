import argparse
import atexit
import ctypes
import ctypes.wintypes
import json
import math
import msvcrt
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import winreg
import winsound
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.progress import BarColumn, Progress, TextColumn
from rich.table import Table
from rich.text import Text

# ============================================================
# Настройки
# ============================================================

APP_VERSION = "2.2.0"
API_URL = "https://discord.com/api/v9/applications/detectable"

# 15 минут + 15 секунд запаса на сетевые задержки Discord
DEFAULT_DURATION = 15 * 60 + 15

BASE_DIR = Path(os.environ.get("TEMP", ".")) / "DiscordQuests"
MUTEX_NAME = r"Local\DiscordQuestCompleter"

# Файл кэша API (живёт 1 час)
CACHE_FILE = BASE_DIR / "_cache_detectable.json"
CACHE_TTL = 3600

# Известные соответствия для игр без EXE в Discord API
KNOWN_OVERRIDES = {
    "1445982809792708628": "AION2.exe",                    # AION 2
    "1531874756096295054": "ea sports fc 27/fc27.exe",     # EA Sports FC 27
    "451543892358201393": "aion.bin",                      # Aion (классический)
}

GENERIC_RUNTIME_NAMES = {
    "javaw.exe",
    "java.exe",
    "python.exe",
    "pythonw.exe",
    "node.exe",
    "cmd.exe",
    "powershell.exe",
    "pwsh.exe",
    "rundll32.exe",
    "conhost.exe",
}

NON_EXECUTABLE_EXTENSIONS = {
    ".dll",
    ".jar",
    ".des",
    ".jbg",
    ".so",
    ".dylib",
    ".app",
    ".msi",
}

DISCORD_PROCESS_NAMES = {
    "discord.exe",
    "discordptb.exe",
    "discordcanary.exe",
    "discorddevelopment.exe",
}

# Настройка кодировки UTF-8 для Windows консоли
if sys.platform == "win32":
    try:
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass
    try:
        if sys.stdout and hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if sys.stderr and hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

console = Console(legacy_windows=False)

_ctrl_handler_ref = None


@dataclass
class CleanupPlan:
    """Хранит точный список файлов и папок, созданных текущей сессией."""

    created_files: list[Path] = field(default_factory=list)
    created_dirs: list[Path] = field(default_factory=list)
    temp_game_dir: Path | None = None


# ============================================================
# Win32 Утилиты (Консоль, Процессы, Mutex)
# ============================================================

def set_console_title(title: str):
    if os.name == "nt":
        try:
            ctypes.windll.kernel32.SetConsoleTitleW(title)
        except Exception:
            pass


def is_standalone_console() -> bool:
    """Определяет, запущена ли программа двойным кликом в собственном окне консоли."""
    if os.name != "nt" or not sys.stdin or not sys.stdin.isatty():
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetConsoleProcessList.argtypes = [ctypes.POINTER(ctypes.wintypes.DWORD), ctypes.wintypes.DWORD]
        kernel32.GetConsoleProcessList.restype = ctypes.wintypes.DWORD
        buf = (ctypes.wintypes.DWORD * 4)()
        count = kernel32.GetConsoleProcessList(buf, 4)
        return count == 1
    except Exception:
        return False


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.wintypes.DWORD),
        ("cntUsage", ctypes.wintypes.DWORD),
        ("th32ProcessID", ctypes.wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.wintypes.DWORD),
        ("cntThreads", ctypes.wintypes.DWORD),
        ("th32ParentProcessID", ctypes.wintypes.DWORD),
        ("pcPriClassBase", ctypes.wintypes.LONG),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("szExeFile", ctypes.wintypes.WCHAR * 260),
    ]


def _iter_processes():
    """Итерирует пары (pid, exe_name_lower) всех запущенных процессов Windows."""
    if os.name != "nt":
        return

    kernel32 = ctypes.windll.kernel32
    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    kernel32.CloseHandle.restype = ctypes.wintypes.BOOL

    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return

    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return

        while True:
            yield entry.th32ProcessID, entry.szExeFile.lower()
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)


def is_discord_running() -> bool:
    """Проверяет, запущен ли клиент Discord Desktop."""
    for _, name in _iter_processes():
        if name in DISCORD_PROCESS_NAMES:
            return True
    return False


def kill_processes_by_path(target_path: Path):
    """Завершает только те процессы, чей полный путь совпадает с target_path."""
    if os.name != "nt":
        return

    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
    kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        ctypes.wintypes.HANDLE,
        ctypes.wintypes.DWORD,
        ctypes.wintypes.LPWSTR,
        ctypes.POINTER(ctypes.wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = ctypes.wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.UINT]
    kernel32.TerminateProcess.restype = ctypes.wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = ctypes.wintypes.DWORD
    kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    kernel32.CloseHandle.restype = ctypes.wintypes.BOOL

    PROCESS_TERMINATE = 0x0001
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    target_norm = os.path.normcase(str(target_path.resolve()))
    target_name = target_path.name.lower()
    current_pid = os.getpid()

    for pid, name in _iter_processes():
        if pid == current_pid or name != target_name:
            continue

        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE, False, pid
        )
        if not handle:
            continue

        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.wintypes.DWORD(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                proc_path = os.path.normcase(os.path.abspath(buf.value))
                if proc_path == target_norm:
                    kernel32.TerminateProcess(handle, 1)
                    kernel32.WaitForSingleObject(handle, 2000)
        finally:
            kernel32.CloseHandle(handle)


def register_console_cleanup(callback):
    """Регистрирует обработчик закрытия консольного окна (крестик, Ctrl+C, выход)."""
    global _ctrl_handler_ref
    atexit.register(callback)

    if os.name != "nt":
        return

    CTRL_EVENTS = {0, 1, 2, 5, 6}  # C, BREAK, CLOSE, LOGOFF, SHUTDOWN
    PHANDLER_ROUTINE = ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.DWORD)

    def _handler(ctrl_type):
        if ctrl_type in CTRL_EVENTS:
            try:
                callback()
            except Exception:
                pass
        return False

    _ctrl_handler_ref = PHANDLER_ROUTINE(_handler)
    try:
        ctypes.windll.kernel32.SetConsoleCtrlHandler(_ctrl_handler_ref, True)
    except Exception:
        pass


class SingleInstance:
    def __init__(self, name: str):
        self.name = name
        self.handle = None

    def acquire(self) -> bool:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = ctypes.wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
        kernel32.CloseHandle.restype = ctypes.wintypes.BOOL

        self.handle = kernel32.CreateMutexW(None, False, self.name)
        ERROR_ALREADY_EXISTS = 183
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            if self.handle:
                kernel32.CloseHandle(self.handle)
                self.handle = None
            return False
        return True

    def release(self):
        if self.handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self.handle)
            except Exception:
                pass
            self.handle = None


# ============================================================
# Вспомогательные функции
# ============================================================

def is_frozen() -> bool:
    return getattr(sys, "frozen", False)


def get_current_executable() -> Path:
    if is_frozen():
        return Path(sys.executable).resolve()
    return Path(__file__).resolve()


def format_time(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def sanitize_windows_dirname(name: str) -> str:
    """Убирает недопустимые в Windows символы из имени папки."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip().rstrip(".")
    return cleaned or "Game"


def sanitize_windows_relpath(raw_path: str) -> Path:
    """Нормализует относительный путь исполняемого файла, исключая path traversal."""
    normalized = raw_path.strip().lstrip(">").replace("/", "\\")
    parts = []
    for part in normalized.split("\\"):
        part = part.strip()
        if not part or part in (".", "..") or ":" in part:
            continue
        cleaned = re.sub(r'[<>:"/|?*\x00-\x1f]', "", part).strip().rstrip(".")
        if cleaned:
            parts.append(cleaned)

    if not parts:
        return Path("game.exe")
    return Path(*parts)


def get_steam_install_path() -> Path | None:
    """Определяет путь установки Steam на компьютере пользователя."""
    reg_paths = [
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
    ]
    for root, path, val_name in reg_paths:
        try:
            with winreg.OpenKey(root, path) as key:
                val, _ = winreg.QueryValueEx(key, val_name)
                if val and os.path.exists(val):
                    return Path(val)
        except Exception:
            pass

    default_paths = [
        Path(r"C:\Program Files (x86)\Steam"),
        Path(r"C:\Program Files\Steam"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Steam",
    ]
    for p in default_paths:
        if p.exists():
            return p
    return None


# ============================================================
# Discord IPC (Rich Presence через named pipe)
# ============================================================

class DiscordIPC:
    """
    Подключается к Discord через локальный IPC (named pipe)
    и регистрирует игровую активность (Rich Presence).
    """

    OP_HANDSHAKE = 0
    OP_FRAME = 1
    OP_CLOSE = 2

    def __init__(self, client_id: str, timeout: float = 2.0):
        self.client_id = client_id
        self.timeout = timeout
        self._pipe = None
        self._pid: int | None = None
        self.connected = False
        self.user_info = None

    def connect(self) -> bool:
        for i in range(10):
            pipe_path = rf"\\.\pipe\discord-ipc-{i}"
            try:
                self._pipe = open(pipe_path, "r+b", 0)
                break
            except (FileNotFoundError, OSError):
                continue

        if self._pipe is None:
            return False

        try:
            self._send(self.OP_HANDSHAKE, {"v": 1, "client_id": self.client_id})
            _, data = self._recv()
            if data and data.get("evt") == "READY":
                self.connected = True
                self.user_info = data.get("data", {}).get("user", {})
                return True

            self._close_pipe()
            return False
        except Exception:
            self._close_pipe()
            return False

    def set_activity(self, pid: int, game_name: str) -> bool:
        if not self.connected:
            return False

        self._pid = pid
        try:
            payload = {
                "cmd": "SET_ACTIVITY",
                "args": {
                    "pid": pid,
                    "activity": {
                        "timestamps": {"start": int(time.time())},
                    },
                },
                "nonce": str(time.time_ns()),
            }

            self._send(self.OP_FRAME, payload)
            _, data = self._recv()
            return bool(data) and data.get("evt") != "ERROR"
        except Exception:
            return False

    def close(self):
        if self._pipe:
            try:
                if self.connected and self._pid is not None:
                    self._send(
                        self.OP_FRAME,
                        {
                            "cmd": "SET_ACTIVITY",
                            "args": {"pid": self._pid, "activity": None},
                            "nonce": str(time.time_ns()),
                        },
                    )
                self._send(self.OP_CLOSE, {})
            except Exception:
                pass
            self._close_pipe()
        self.connected = False
        self._pid = None

    def _send(self, opcode: int, payload: dict):
        raw = json.dumps(payload).encode("utf-8")
        header = struct.pack("<II", opcode, len(raw))
        self._pipe.write(header + raw)
        self._pipe.flush()

    def _recv(self):
        header = self._read_exact(8)
        if header is None:
            return None, None

        opcode, length = struct.unpack("<II", header)
        if length > 1024 * 1024:
            return opcode, None

        body = self._read_exact(length)
        if body is None:
            return opcode, None

        try:
            return opcode, json.loads(body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return opcode, None

    def _wait_available(self, min_bytes: int = 1) -> bool:
        """Ждёт появления данных в pipe с таймаутом через PeekNamedPipe."""
        if os.name != "nt":
            return True

        kernel32 = ctypes.windll.kernel32
        kernel32.PeekNamedPipe.argtypes = [
            ctypes.wintypes.HANDLE,
            ctypes.c_void_p,
            ctypes.wintypes.DWORD,
            ctypes.POINTER(ctypes.wintypes.DWORD),
            ctypes.POINTER(ctypes.wintypes.DWORD),
            ctypes.POINTER(ctypes.wintypes.DWORD),
        ]
        kernel32.PeekNamedPipe.restype = ctypes.wintypes.BOOL

        handle = ctypes.wintypes.HANDLE(msvcrt.get_osfhandle(self._pipe.fileno()))
        deadline = time.monotonic() + self.timeout

        while True:
            avail = ctypes.wintypes.DWORD(0)
            ok = kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None)
            if not ok:
                return False
            if avail.value >= min_bytes:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _read_exact(self, n: int):
        data = b""
        while len(data) < n:
            if not self._wait_available(1):
                return None
            chunk = self._pipe.read(n - len(data))
            if not chunk:
                return None
            data += chunk
        return data

    def _close_pipe(self):
        if self._pipe:
            try:
                self._pipe.close()
            except Exception:
                pass
            self._pipe = None


# ============================================================
# Discord API (с кэшированием и фолбэком)
# ============================================================

def _read_cache() -> tuple[list | None, float]:
    """Читает кэш и возвращает (список_игр, возраст_в_секундах)."""
    if not CACHE_FILE.exists():
        return None, float("inf")
    try:
        age = time.time() - CACHE_FILE.stat().st_mtime
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            result = json.load(f)
        if isinstance(result, list) and len(result) > 1000:
            return result, age
    except Exception:
        pass
    return None, float("inf")


def _write_cache_atomic(data: list):
    """Атомарно записывает кэш на диск."""
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = CACHE_FILE.with_suffix(".tmp")
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp_file, CACHE_FILE)
    except Exception:
        pass


def get_detectable_games() -> list[dict]:
    """
    Загружает список поддерживаемых игр из Discord API.
    Результат кэшируется в файл на 1 час; при сбое сети используется старый кэш.
    """
    cached_data, cache_age = _read_cache()
    if cached_data is not None and cache_age < CACHE_TTL:
        return cached_data

    request = urllib.request.Request(
        API_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": f"DiscordQuestCompleter/{APP_VERSION}",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8")
        result = json.loads(raw)

        if not isinstance(result, list) or not result:
            raise RuntimeError("Discord API вернул неожиданный формат данных.")

        _write_cache_atomic(result)
        return result

    except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError, TimeoutError, OSError) as e:
        if cached_data is not None:
            console.print(
                f"[yellow]⚠ Не удалось обновить базу Discord ({e}), используем локальный кэш.[/yellow]"
            )
            return cached_data

        if isinstance(e, urllib.error.HTTPError):
            raise RuntimeError(f"Discord API: HTTP {e.code}") from e
        if isinstance(e, urllib.error.URLError):
            raise RuntimeError(f"Не удалось подключиться к Discord API: {e.reason}") from e
        if isinstance(e, json.JSONDecodeError):
            raise RuntimeError("Discord API вернул некорректный JSON.") from e
        raise RuntimeError(f"Ошибка загрузки базы Discord API: {e}") from e


# ============================================================
# Поиск игры
# ============================================================

def _normalize_search_text(text: str) -> str:
    """Нормализует пунктуацию для нестрогого поиска (например 'Counter Strike' == 'Counter-Strike')."""
    text = text.replace("'", "").replace("’", "")
    text = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ\s]", " ", text)
    return " ".join(text.casefold().split())


def _tokens_match_in_order(haystack: str, tokens: list[str]) -> bool:
    if len(tokens) < 2:
        return False
    pos = 0
    for token in tokens:
        idx = haystack.find(token, pos)
        if idx < 0:
            return False
        pos = idx + len(token)
    return True


def _score_match(game_name_lower: str, query: str, query_norm: str) -> int:
    """
    Возвращает приоритет совпадения (меньше = лучше):
      0 — точное совпадение
      1 — начинается с запроса
      2 — содержит запрос как подстроку
      3 — все слова запроса присутствуют в названии (в порядке)
      4 — совпадение после нормализации пунктуации
      -1 — нет совпадения
    """
    name = game_name_lower
    if name == query:
        return 0
    if name.startswith(query):
        return 1
    if query in name:
        return 2

    if _tokens_match_in_order(name, query.split()):
        return 3

    if query_norm:
        name_norm = _normalize_search_text(name)
        if name_norm == query_norm or query_norm in name_norm:
            return 4
        if _tokens_match_in_order(name_norm, query_norm.split()):
            return 4

    return -1


def has_windows_executable(game: dict) -> bool:
    return any(
        e.get("os") == "win32" and _score_win_executable(e) is not None
        for e in (game.get("executables") or [])
    )


def find_games(games: list[dict], game_name: str) -> list[dict]:
    """Поиск игр с ранжированием и приоритетом записей с Windows EXE."""
    query = game_name.casefold().strip()
    if not query:
        return []
    query_norm = _normalize_search_text(query)

    scored = []
    for g in games:
        name = str(g.get("name", "")).casefold()
        score = _score_match(name, query, query_norm)

        if score < 0:
            for alias in g.get("aliases") or []:
                alias_score = _score_match(str(alias).casefold(), query, query_norm)
                if alias_score >= 0:
                    score = alias_score + 6
                    break

        if score >= 0:
            scored.append((score, not has_windows_executable(g), len(name), g))

    scored.sort(key=lambda x: (x[0], x[1], x[2]))
    return [item[3] for item in scored]


def select_game(games: list[dict], game_name: str) -> dict:
    found = find_games(games, game_name)

    if not found:
        raise RuntimeError(
            f"Игра «{game_name}» не найдена среди поддерживаемых Discord игр.\n"
            f"  Подсказка: попробуйте другое написание или часть названия."
        )

    if len(found) == 1:
        return found[0]

    query = game_name.casefold().strip()
    if str(found[0].get("name", "")).casefold() == query:
        return found[0]

    console.print("\n[yellow]Найдено несколько совпадений:[/yellow]\n")
    limit = min(len(found), 15)

    for index in range(limit):
        game = found[index]
        win_exe = has_windows_executable(game)
        has_exe = "✓" if win_exe else "✗"
        exe_color = "green" if win_exe else "yellow"
        console.print(
            f"[cyan][{index}][/cyan] {game.get('name', 'Без названия')} "
            f"[{exe_color}][EXE: {has_exe}][/{exe_color}] "
            f"[dim](ID: {game.get('id', '?')})[/dim]"
        )

    if len(found) > limit:
        console.print(f"[dim]  ...и ещё {len(found) - limit} результатов[/dim]")

    while True:
        try:
            choice = console.input("\nВыберите номер [0]: ").strip()
        except EOFError:
            return found[0]

        if not choice:
            return found[0]
        try:
            index = int(choice)
            if 0 <= index < limit:
                return found[index]
        except ValueError:
            pass
        console.print("[red]Некорректный номер.[/red]")


# ============================================================
# Интеллектуальный поиск и генерация Executable
# ============================================================

def _score_win_executable(exec_entry: dict) -> tuple | None:
    """
    Оценивает пригодность Windows executable (меньше кортеж = выше приоритет).
    Возвращает None для неподходящих файлов (обёрток и неисполняемых расширений).
    """
    raw_name = str(exec_entry.get("name", "")).strip()
    if not raw_name:
        return None

    has_gt_prefix = raw_name.startswith(">")
    clean_name = raw_name.lstrip(">").strip()
    if not clean_name:
        return None

    lower = clean_name.replace("\\", "/").lower()
    basename = lower.rsplit("/", 1)[-1]
    if basename in GENERIC_RUNTIME_NAMES:
        return None

    ext = os.path.splitext(basename)[1]
    if ext in NON_EXECUTABLE_EXTENSIONS:
        return None

    is_launcher = bool(exec_entry.get("is_launcher"))
    not_exe_ext = ext != ".exe"

    # Понижаем приоритет бета/тест/сервер/краш/лаунчер бинарников, но не отбрасываем полностью
    secondary_markers = (
        "/_beta_/",
        "/_ptr_/",
        "trial",
        "showcase",
        "benchmark",
        "dedicated",
        "crashhandler",
        "crashreporter",
        "unitycrashhandler",
        "server.exe",
        "_beta.exe",
        "setup.exe",
        "unins",
    )
    wrapped_lower = f"/{lower}"
    is_secondary = any(marker in wrapped_lower for marker in secondary_markers)

    return (has_gt_prefix, is_launcher, is_secondary, not_exe_ext, len(clean_name))


def infer_franchise_exe(game_name: str, all_games: list[dict]) -> str | None:
    """
    Если игра с номером/годом (например, 'EA Sports FC 27'),
    ищет предыдущую часть (26, 25...) и адаптирует паттерн имени EXE.
    """
    m = re.search(r"(\d+)\s*$", game_name)
    if not m:
        return None

    num_str = m.group(1)
    num = int(num_str)
    prefix = game_name[:m.start()].strip().casefold()

    for prev_num in range(num - 1, max(0, num - 5), -1):
        prev_name = f"{prefix} {prev_num}"
        for g in all_games:
            if str(g.get("name", "")).casefold() == prev_name:
                candidates = []
                for e in g.get("executables") or []:
                    if e.get("os") != "win32":
                        continue
                    score = _score_win_executable(e)
                    if score is not None:
                        candidates.append((score, str(e.get("name", "")).lstrip(">").strip()))

                if candidates:
                    candidates.sort(key=lambda x: x[0])
                    best = candidates[0][1]
                    return best.replace(str(prev_num), num_str)
    return None


def get_windows_executable(
    game: dict,
    all_games: list[dict] | None = None,
    custom_exe: str | None = None,
) -> tuple[str, str]:
    """
    Определяет имя исполняемого файла для игры.
    Возвращает (executable_name, source_type):
      'custom' | 'known' | 'api' | 'franchise' | 'steam' | 'generated'
    """
    if custom_exe:
        safe = sanitize_windows_relpath(custom_exe)
        return str(safe), "custom"

    game_id = str(game.get("id", ""))
    game_name = str(game.get("name", "Game"))

    if game_id in KNOWN_OVERRIDES:
        return str(sanitize_windows_relpath(KNOWN_OVERRIDES[game_id])), "known"

    candidates = []
    for e in game.get("executables") or []:
        if e.get("os") != "win32":
            continue
        score = _score_win_executable(e)
        if score is not None:
            clean = str(e.get("name", "")).lstrip(">").strip()
            candidates.append((score, clean))

    if candidates:
        candidates.sort(key=lambda x: x[0])
        return str(sanitize_windows_relpath(candidates[0][1])), "api"

    if all_games:
        inferred = infer_franchise_exe(game_name, all_games)
        if inferred:
            return str(sanitize_windows_relpath(inferred)), "franchise"

    skus = game.get("third_party_skus") or []
    has_steam = any(s.get("distributor") == "steam" for s in skus)
    clean = re.sub(r"[^a-zA-Z0-9]", "", game_name)
    if has_steam and clean:
        return f"{clean}.exe", "steam"

    if clean:
        return f"{clean}.exe", "generated"
    return "game.exe", "generated"


# ============================================================
# Подготовка и безопасная очистка Dummy-файла
# ============================================================

def _ensure_dirs_tracked(target_dir: Path, plan: CleanupPlan):
    """Создаёт отсутствующие каталоги и записывает только вновь созданные в plan."""
    missing = []
    cur = target_dir
    while cur and not cur.exists():
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent

    for d in reversed(missing):
        d.mkdir(exist_ok=True)
        plan.created_dirs.append(d)


def prepare_dummy_executable(
    game: dict,
    executable_name: str,
    allow_steam: bool = True,
) -> tuple[CleanupPlan, Path, bool]:
    """
    Подготавливает директорию и исполняемый файл для эмуляции игры.
    Никогда не перезаписывает уже установленные игры Steam и удаляет только
    файлы и папки, созданные в рамках текущей сессии.
    """
    game_id = sanitize_windows_dirname(str(game["id"]))
    game_name = str(game.get("name", "Game"))
    safe_dir_name = sanitize_windows_dirname(game_name)
    rel_exe = sanitize_windows_relpath(executable_name)

    plan = CleanupPlan()
    use_steam = False

    steam_sku = None
    for s in game.get("third_party_skus") or []:
        if s.get("distributor") == "steam" and s.get("id"):
            steam_sku = str(s.get("id")).strip()
            break

    steam_path = get_steam_install_path() if (allow_steam and steam_sku) else None
    if steam_path and steam_sku and steam_sku.isdigit():
        steamapps = steam_path / "steamapps"
        steam_common = steamapps / "common" / safe_dir_name
        manifest = steamapps / f"appmanifest_{steam_sku}.acf"
        candidate_exe = steam_common / rel_exe

        # Создаём интеграцию Steam только если игра ещё не установлена на диске
        if steamapps.exists() and not manifest.exists() and not candidate_exe.exists():
            try:
                _ensure_dirs_tracked(candidate_exe.parent, plan)
                manifest_content = (
                    f'"AppState"\n{{\n\t"appid"\t\t"{steam_sku}"\n'
                    f'\t"name"\t\t"{game_name.replace(chr(34), "")}"\n'
                    f'\t"installdir"\t\t"{safe_dir_name}"\n'
                    f'\t"StateFlags"\t\t"4"\n}}\n'
                )
                manifest.write_text(manifest_content, encoding="utf-8")
                plan.created_files.append(manifest)
                full_exe_path = candidate_exe
                use_steam = True
            except Exception:
                cleanup(plan)
                plan = CleanupPlan()
                use_steam = False

    if not use_steam:
        game_dir = BASE_DIR / game_id
        plan.temp_game_dir = game_dir
        full_exe_path = game_dir / rel_exe
        _ensure_dirs_tracked(full_exe_path.parent, plan)

    # Убиваем только зависший dummy-процесс с этим же точным путём
    kill_processes_by_path(full_exe_path)

    if is_frozen():
        source_exe = get_current_executable()
        if full_exe_path.exists():
            try:
                full_exe_path.unlink()
            except Exception:
                pass
        shutil.copy2(source_exe, full_exe_path)
    else:
        _compile_dummy_cs(game, full_exe_path)

    plan.created_files.append(full_exe_path)
    time.sleep(0.25)

    return plan, full_exe_path, use_steam


def _escape_cs_string(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _compile_dummy_cs(game: dict, full_exe_path: Path):
    """Компилирует видимый нативный GUI-exe (тёмная тема Discord) через .NET csc.exe."""
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    csc_candidates = [
        system_root / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe",
        system_root / "Microsoft.NET" / "Framework" / "v4.0.30319" / "csc.exe",
    ]
    csc = next((p for p in csc_candidates if p.exists()), None)

    if not csc:
        raise RuntimeError(
            "Для запуска из исходников необходим csc.exe (.NET Framework 4.0+).\n"
            "Либо скомпилируйте проект в standalone .exe через PyInstaller."
        )

    safe_name = _escape_cs_string(str(game.get("name", "Game")))
    cs_code = f"""using System;
using System.Drawing;
using System.Windows.Forms;

class P {{
    [STAThread]
    static void Main() {{
        Application.EnableVisualStyles();
        var f = new Form {{
            Text = "{safe_name}",
            Width = 480,
            Height = 220,
            FormBorderStyle = FormBorderStyle.FixedDialog,
            StartPosition = FormStartPosition.CenterScreen,
            MaximizeBox = false,
            TopMost = false,
            BackColor = Color.FromArgb(30, 31, 34),
            ForeColor = Color.FromArgb(242, 243, 245)
        }};
        var accent = new Panel {{
            Dock = DockStyle.Top,
            Height = 4,
            BackColor = Color.FromArgb(88, 101, 242)
        }};
        var title = new Label {{
            Text = "{safe_name}",
            UseMnemonic = false,
            Dock = DockStyle.Top,
            Height = 64,
            TextAlign = ContentAlignment.BottomCenter,
            Font = new Font("Segoe UI", 14, FontStyle.Bold),
            ForeColor = Color.FromArgb(242, 243, 245)
        }};
        var desc = new Label {{
            Text = "Окно для выполнения квеста Discord.\\nНе закрывайте его до завершения таймера!",
            Dock = DockStyle.Fill,
            TextAlign = ContentAlignment.TopCenter,
            Padding = new Padding(16, 12, 16, 0),
            Font = new Font("Segoe UI", 10),
            ForeColor = Color.FromArgb(181, 186, 193)
        }};
        f.Controls.Add(desc);
        f.Controls.Add(title);
        f.Controls.Add(accent);
        Application.Run(f);
    }}
}}"""

    cs_file = full_exe_path.parent / f"_stub_{os.getpid()}.cs"
    cs_file.write_text(cs_code, encoding="utf-8")

    try:
        result = subprocess.run(
            [str(csc), "/nologo", "/target:winexe", f"/out:{full_exe_path}", str(cs_file)],
            capture_output=True,
            text=True,
        )
    finally:
        cs_file.unlink(missing_ok=True)

    if result.returncode != 0:
        raise RuntimeError(f"Ошибка компиляции dummy-exe:\n{result.stderr or result.stdout}")


# ============================================================
# Dummy Mode (Окно игры для детекта Discord в frozen-сборке)
# ============================================================

def dummy_mode(game_name: str):
    """Создаёт видимое GUI-окно на tkinter (для frozen standalone-сборки)."""
    if os.name == "nt":
        try:
            hwnd = ctypes.windll.kernel32.GetConsoleWindow()
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE = 0
        except Exception:
            pass

    try:
        import tkinter as tk

        root = tk.Tk()
        root.title(game_name)
        root.configure(bg="#1E1F22")
        root.resizable(False, False)

        width, height = 480, 220
        root.update_idletasks()
        screen_w = root.winfo_screenwidth()
        screen_h = root.winfo_screenheight()
        pos_x = max(0, (screen_w - width) // 2)
        pos_y = max(0, (screen_h - height) // 2)
        root.geometry(f"{width}x{height}+{pos_x}+{pos_y}")

        accent = tk.Frame(root, bg="#5865F2", height=4)
        accent.pack(fill="x", side="top")

        lbl_title = tk.Label(
            root,
            text=game_name,
            font=("Segoe UI", 14, "bold"),
            bg="#1E1F22",
            fg="#F2F3F5",
            wraplength=440,
        )
        lbl_title.pack(pady=(34, 8))

        lbl_desc = tk.Label(
            root,
            text="Окно для выполнения квеста Discord.\nНе закрывайте его до завершения таймера!",
            font=("Segoe UI", 10),
            bg="#1E1F22",
            fg="#B5BAC1",
        )
        lbl_desc.pack(pady=4)

        root.mainloop()
    except Exception:
        while True:
            time.sleep(1)


# ============================================================
# Управление процессом и очистка
# ============================================================

def start_dummy(exe_path: Path, game_name: str):
    """Запускает процесс эмуляции игры с реальным видимым окном."""
    cmd = [str(exe_path)]
    if is_frozen():
        cmd.extend(["--dummy", game_name])

    return subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def stop_process(process):
    if process is None or process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                process.wait(timeout=2)
            except Exception:
                pass
        else:
            process.terminate()
            process.wait(timeout=2)
    except Exception:
        pass


def cleanup(plan: CleanupPlan | None):
    """Удаляет только файлы и пустые каталоги, созданные текущей сессией."""
    if not plan:
        return

    if plan.created_files or plan.temp_game_dir:
        time.sleep(0.35)

    for file_path in reversed(plan.created_files):
        for _ in range(4):
            if not file_path.exists():
                break
            try:
                file_path.unlink()
                break
            except OSError:
                time.sleep(0.4)

    for dir_path in reversed(plan.created_dirs):
        try:
            if dir_path.exists() and dir_path.is_dir():
                dir_path.rmdir()
        except OSError:
            pass

    if plan.temp_game_dir and plan.temp_game_dir.exists():
        # Гарантированно чистим только собственную подпапку в TEMP
        try:
            plan.temp_game_dir.resolve().relative_to(BASE_DIR.resolve())
            shutil.rmtree(plan.temp_game_dir, ignore_errors=True)
        except Exception:
            pass


# ============================================================
# Интерфейс Rich
# ============================================================

def build_status_panel(
    game_name: str,
    executable_name: str,
    pid: int,
    progress: Progress,
    ipc_connected: bool,
    discord_running: bool,
    is_steam: bool,
    exe_source: str,
    active: bool,
    remaining: int,
):
    table = Table.grid(padding=(0, 1))
    table.add_column(style="bold", width=16)
    table.add_column()

    table.add_row("Игра:", f"[bold cyan]{game_name}[/bold cyan]")

    source_labels = {
        "api": "[dim](Discord API)[/dim]",
        "known": "[dim](база)[/dim]",
        "franchise": "[dim](серия)[/dim]",
        "steam": "[dim](Steam SKU)[/dim]",
        "custom": "[dim](ручной)[/dim]",
        "generated": "[dim](авто)[/dim]",
    }
    steam_badge = " [dim][Steam][/dim]" if is_steam else ""
    table.add_row("EXE:", f"{executable_name} {source_labels.get(exe_source, '')}{steam_badge}")
    table.add_row("PID:", str(pid))
    table.add_row("", "")

    table.add_row("Статус:", "")
    table.add_row("", "[green]✓[/green] База игр Discord")
    table.add_row("", "[green]✓[/green] Игра определена")
    table.add_row("", "[green]✓[/green] Процесс эмуляции запущен")

    if not discord_running:
        table.add_row("", "[red]⚠[/red] Клиент Discord не обнаружен — запустите Discord!")
    elif ipc_connected:
        table.add_row("", f"[green]✓[/green] Discord статус: [bold green]🎮 Играет в {game_name}[/bold green]")
    else:
        table.add_row("", "[yellow]~[/yellow] Discord статус: [dim]фоновое отслеживание[/dim]")

    table.add_row("", "")

    quest_status = (
        "[bold green]▶ Квест активен (время учитывается)[/bold green]"
        if active
        else "[bold green]✓ Квест успешно завершён![/bold green]"
    )
    table.add_row("", quest_status)
    table.add_row("", "")
    table.add_row("", progress)
    table.add_row("", "")
    table.add_row("", f"Осталось: [bold]{format_time(remaining)}[/bold]")

    if not ipc_connected:
        table.add_row("", "")
        table.add_row(
            "",
            "[dim]💡 Если таймер в Discord не идёт: Настройки ⚙️ → Зарегистрированные игры → Добавьте её![/dim]",
        )

    return Panel(
        table,
        title="[bold]DISCORD QUEST COMPLETER[/bold]",
        border_style="bright_blue",
        padding=(1, 2),
    )


def run_timer(
    process,
    game_name: str,
    executable_name: str,
    duration: int,
    exe_source: str,
    ipc_connected: bool,
    is_steam: bool,
):
    progress = Progress(
        TextColumn(" "),
        BarColumn(bar_width=30),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
    )
    task = progress.add_task("quest", total=duration)
    start_time = time.monotonic()
    last_remaining = None
    discord_running = is_discord_running()
    last_discord_check = start_time

    with Live(refresh_per_second=4, console=console) as live:
        while True:
            now = time.monotonic()
            elapsed = now - start_time
            completed = min(elapsed, duration)
            remaining = max(0, math.ceil(duration - elapsed))

            if now - last_discord_check >= 5.0:
                discord_running = is_discord_running()
                last_discord_check = now

            if remaining != last_remaining or remaining == 0:
                progress.update(task, completed=completed)
                set_console_title(f"[{format_time(remaining)}] Discord Quest Completer — {game_name}")
                panel = build_status_panel(
                    game_name=game_name,
                    executable_name=executable_name,
                    pid=process.pid,
                    progress=progress,
                    ipc_connected=ipc_connected,
                    discord_running=discord_running,
                    is_steam=is_steam,
                    exe_source=exe_source,
                    active=remaining > 0,
                    remaining=remaining,
                )
                live.update(panel)
                last_remaining = remaining

            if elapsed >= duration:
                break

            if process.poll() is not None:
                raise RuntimeError(
                    "Окно игры было закрыто до завершения таймера.\n"
                    "Перезапустите программу и не закрывайте окно игры."
                )

            time.sleep(0.25)

    try:
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except Exception:
        pass


def show_error(message: str):
    console.print()
    console.print(
        Panel(
            Text(f"✗ {message}", style="red"),
            title="Ошибка",
            border_style="red",
        )
    )


def show_banner():
    banner = Text()
    banner.append("DISCORD QUEST COMPLETER", style="bold bright_blue")
    banner.append(f" v{APP_VERSION}", style="bold green")

    console.print()
    console.print(
        Panel(
            banner,
            subtitle="[dim]Безопасное выполнение квестов без модификации клиента Discord[/dim]",
            border_style="bright_blue",
            padding=(0, 2),
        )
    )
    console.print()


def handle_list_command(games: list[dict], query: str | None) -> int:
    """Обрабатывает режим --list с опциональной фильтрацией по названию."""
    if query:
        matches = find_games(games, query)
        if not matches:
            console.print(f"[yellow]Совпадений для «{query}» не найдено.[/yellow]")
            return 0

        console.print(f"\n[green]Найдено совпадений для «{query}»: {len(matches)}[/green]\n")
        limit = min(len(matches), 50)
        for g in matches[:limit]:
            win_exe = has_windows_executable(g)
            exe_mark = "[green]✓[/green]" if win_exe else "[yellow]✗[/yellow]"
            exe_name, source = get_windows_executable(g, all_games=games)
            console.print(
                f"  {exe_mark} [bold]{g.get('name', 'Без названия')}[/bold] "
                f"[dim]→ {exe_name} ({source}, ID: {g.get('id', '?')})[/dim]"
            )
        if len(matches) > limit:
            console.print(f"\n  [dim]...и ещё {len(matches) - limit} игр[/dim]")
        return 0

    with_exe = [g for g in games if has_windows_executable(g)]
    console.print(f"\n[green]Игр с Windows EXE: {len(with_exe)}[/green]")
    console.print(f"[yellow]Игр с расширенным определением (SKU/Франшиза): {len(games) - len(with_exe)}[/yellow]\n")
    for g in with_exe[:50]:
        console.print(f"  • {g.get('name')}")
    if len(with_exe) > 50:
        console.print(f"  [dim]...и ещё {len(with_exe) - 50}[/dim]")
    return 0


# ============================================================
# Точка входа
# ============================================================

def main() -> int:
    set_console_title("Discord Quest Completer")

    parser = argparse.ArgumentParser(description="Discord Quest Completer")
    parser.add_argument("game", nargs="?", help="Название игры (или фильтр для --list)")
    parser.add_argument("--game", dest="game_option", help="Название игры")
    parser.add_argument(
        "--exe",
        dest="exe_override",
        help="Принудительное имя исполняемого файла (например, AION2.exe)",
    )
    parser.add_argument(
        "--duration",
        type=int,
        default=DEFAULT_DURATION,
        help=f"Длительность в секундах (по умолчанию: {DEFAULT_DURATION})",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Показать список доступных игр (можно указать фильтр)",
    )
    parser.add_argument(
        "--no-ipc",
        action="store_true",
        help="Отключить Discord IPC",
    )
    parser.add_argument(
        "--no-steam",
        action="store_true",
        help="Не использовать интеграцию с директорией Steam",
    )
    parser.add_argument(
        "--no-pause",
        action="store_true",
        help="Не ждать нажатия Enter перед выходом при запуске двойным кликом",
    )
    parser.add_argument(
        "-v", "--version",
        action="version",
        version=f"Discord Quest Completer v{APP_VERSION}",
    )

    args = parser.parse_args()
    show_banner()

    standalone_console = is_standalone_console() and not args.no_pause

    def _pause_if_standalone():
        if standalone_console:
            try:
                console.input("\n[dim]Нажмите Enter для выхода...[/dim]")
            except (EOFError, KeyboardInterrupt):
                pass

    if args.list:
        try:
            console.print("[cyan]Загрузка базы игр...[/cyan]")
            games = get_detectable_games()
            rc = handle_list_command(games, args.game_option or args.game)
        except Exception as e:
            show_error(str(e))
            rc = 1
        _pause_if_standalone()
        return rc

    game_name = args.game_option or args.game

    if not game_name:
        try:
            game_name = console.input(
                "[bold]Введите название игры[/bold] (например, Marvel Rivals): "
            ).strip()
        except (EOFError, KeyboardInterrupt):
            return 130

    if not game_name:
        show_error("Название игры не указано.")
        _pause_if_standalone()
        return 1

    if args.duration <= 0:
        show_error("Длительность должна быть больше 0 секунд.")
        _pause_if_standalone()
        return 1

    instance = SingleInstance(MUTEX_NAME)
    if not instance.acquire():
        console.print()
        console.print(
            Panel(
                "[yellow]Discord Quest Completer уже запущен.[/yellow]\n\n"
                "Дождитесь окончания текущей сессии.",
                title="Уже запущено",
                border_style="yellow",
            )
        )
        _pause_if_standalone()
        return 1

    state = {"plan": None, "process": None, "ipc": None, "cleaned": False}
    cleanup_lock = threading.Lock()

    def _cleanup_all():
        with cleanup_lock:
            if state["cleaned"]:
                return
            state["cleaned"] = True
            if state["ipc"]:
                state["ipc"].close()
            stop_process(state["process"])
            cleanup(state["plan"])
            instance.release()
            set_console_title("Discord Quest Completer")

    register_console_cleanup(_cleanup_all)

    try:
        if not is_discord_running():
            console.print(
                "[yellow]⚠ Клиент Discord не обнаружен запущенным. Убедитесь, что Discord открыт.[/yellow]\n"
            )

        console.print("[cyan]Загрузка базы поддерживаемых игр Discord...[/cyan]")
        games = get_detectable_games()
        console.print(f"[dim]Загружено {len(games)} игр[/dim]\n")

        selected_game = select_game(games, game_name)
        selected_name = str(selected_game.get("name", game_name))
        game_id = str(selected_game.get("id", ""))

        executable_name, exe_source = get_windows_executable(
            selected_game,
            all_games=games,
            custom_exe=args.exe_override,
        )

        console.print(f"[green]✓[/green] Выбрана игра: [bold]{selected_name}[/bold]")
        console.print(f"[green]✓[/green] Executable: [bold]{executable_name}[/bold] [dim]({exe_source})[/dim]")
        console.print(f"[green]✓[/green] Длительность: [bold]{format_time(args.duration)}[/bold]\n")

        # ── Подготовка dummy-файла ──
        plan, full_exe_path, is_steam = prepare_dummy_executable(
            selected_game,
            executable_name,
            allow_steam=not args.no_steam,
        )
        state["plan"] = plan

        # ── Запуск процесса эмуляции ──
        process = start_dummy(full_exe_path, selected_name)
        state["process"] = process
        time.sleep(0.5)

        if process.poll() is not None:
            raise RuntimeError("Процесс эмуляции игры не смог запуститься.")

        # ── Подключение к Discord IPC ──
        ipc_connected = False
        if not args.no_ipc and game_id:
            try:
                ipc = DiscordIPC(client_id=game_id)
                state["ipc"] = ipc
                if ipc.connect():
                    ipc_connected = ipc.set_activity(pid=process.pid, game_name=selected_name)
                    if not ipc_connected:
                        ipc.close()
                        state["ipc"] = None
            except Exception:
                ipc_connected = False

        if ipc_connected:
            console.print(
                f"[green]✓ Discord обнаружил игру:[/green] [bold green]🎮 Играет в {selected_name}[/bold green]\n"
            )
        elif exe_source != "api" and not is_steam:
            console.print(
                "[yellow]💡 Если Discord не отобразит статус: Настройки ⚙️ → Зарегистрированные игры → Добавьте её![/yellow]\n"
            )

        # ── Запуск таймера ──
        run_timer(
            process=process,
            game_name=selected_name,
            executable_name=executable_name,
            duration=args.duration,
            exe_source=exe_source,
            ipc_connected=ipc_connected,
            is_steam=is_steam,
        )

        console.print()
        console.print(
            Panel(
                "[bold green]✓ Квест успешно завершён![/bold green]\n\n"
                "Откройте Discord → Настройки → Инвентарь подарков\n"
                "и заберите вашу награду.",
                title="Готово",
                border_style="green",
                padding=(1, 2),
            )
        )

        _cleanup_all()
        _pause_if_standalone()
        return 0

    except KeyboardInterrupt:
        console.print("\n[yellow]Квест прерван пользователем.[/yellow]")
        return 130
    except Exception as e:
        show_error(str(e))
        _cleanup_all()
        _pause_if_standalone()
        return 1
    finally:
        _cleanup_all()


if __name__ == "__main__":
    if "--dummy" in sys.argv:
        try:
            dummy_idx = sys.argv.index("--dummy")
            name = sys.argv[dummy_idx + 1] if len(sys.argv) > dummy_idx + 1 else "Discord Quest Game"
        except Exception:
            name = "Discord Quest Game"
        dummy_mode(name)
        sys.exit(0)

    sys.exit(main())
