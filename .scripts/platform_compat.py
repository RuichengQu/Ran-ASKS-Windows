"""Shared OS primitives; callers retain authorization, transactions and semantic control.

Windows port note (Ran-ASKS-Windows): upstream v0.25.0 added this module with
the API in the first half of the file (``is_link`` ... ``run_python``).  The
port had its own module of the same name before that; the second half keeps
the port-only helpers that port code and tests still call.  Where both sides
solved the same problem, upstream's mechanism is used and the port's name is
kept as a thin alias:

* locking  -- upstream's ``fcntl`` (``LockFileEx`` on Windows, real ``fcntl``
  on POSIX); the port's ``fcntl_shim`` / ``_FcntlShim`` / ``exclusive_lock``
  are aliases/wrappers over it.
* fsync    -- upstream's ``fsync_path`` has exactly the port's semantics
  (Windows directories skipped, files synced through a read-write handle
  because ``fsync`` on a read-only handle raises ``EBADF``); the port's
  ``fsync_directory`` delegates to it.
"""
from __future__ import annotations

import errno
import os
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat
import subprocess
import sys

IS_WINDOWS = sys.platform == "win32"


def is_link(path):
    path = Path(path)
    if path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)()):
        return True
    try:
        return bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)
    except FileNotFoundError:
        return False


def reject_link_components(path):
    path = Path(path).absolute()
    for part in (path, *path.parents):
        if is_link(part):
            raise ValueError(f"Symbolic links/reparse paths are not permitted: {part}")
    return path


class _WindowsAPI:
    """Loaded only on Windows; Win32 handles are never narrowed to 32-bit integers."""
    def __init__(self):
        import ctypes
        from ctypes import wintypes as wt
        self.ctypes = ctypes
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)

        class Overlapped(ctypes.Structure):
            _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                        ("Offset", wt.DWORD), ("OffsetHigh", wt.DWORD), ("hEvent", wt.HANDLE)]

        class AttributeTag(ctypes.Structure):
            _fields_ = [("FileAttributes", wt.DWORD), ("ReparseTag", wt.DWORD)]

        self.Overlapped, self.AttributeTag = Overlapped, AttributeTag
        definitions = {
            "LockFileEx": ([wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.POINTER(Overlapped)], wt.BOOL),
            "UnlockFileEx": ([wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.POINTER(Overlapped)], wt.BOOL),
            "GetOverlappedResult": ([wt.HANDLE, ctypes.POINTER(Overlapped), ctypes.POINTER(wt.DWORD), wt.BOOL], wt.BOOL),
            "CreateFileW": ([wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE], wt.HANDLE),
            "GetFileInformationByHandleEx": ([wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD], wt.BOOL),
            "GetFileType": ([wt.HANDLE], wt.DWORD),
            "GetFinalPathNameByHandleW": ([wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD], wt.DWORD),
            "CloseHandle": ([wt.HANDLE], wt.BOOL),
        }
        for name, (args, result) in definitions.items():
            fn = getattr(self.kernel, name); fn.argtypes = args; fn.restype = result

    def lock(self, fd, *, exclusive, nonblocking, unlock=False):
        import msvcrt
        from ctypes import wintypes as wt
        c, kernel = self.ctypes, self.kernel
        handle = msvcrt.get_osfhandle(fd)
        overlapped = self.Overlapped()
        if unlock:
            if not kernel.UnlockFileEx(handle, 0, 1, 0, c.byref(overlapped)):
                raise c.WinError(c.get_last_error())
            return
        flags = (2 if exclusive else 0) | (1 if nonblocking else 0)
        if kernel.LockFileEx(handle, flags, 0, 1, 0, c.byref(overlapped)):
            return
        error = c.get_last_error()
        if error == 33 and nonblocking:  # ERROR_LOCK_VIOLATION, not access denied / bad descriptor.
            raise BlockingIOError(errno.EAGAIN, "file lock is held")
        if error == 997 and not nonblocking:  # Asynchronous handle supplied by a caller.
            transferred = wt.DWORD()
            if kernel.GetOverlappedResult(handle, c.byref(overlapped), c.byref(transferred), True):
                return
            error = c.get_last_error()
        raise c.WinError(error)

    def open_regular(self, path, flags):
        import msvcrt
        c, kernel = self.ctypes, self.kernel
        allowed = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        if flags & ~allowed:
            raise ValueError("safe_open supports readonly/readwrite/create/exclusive, not truncation or append")
        access = 0xC0000000 if flags & os.O_RDWR else 0x40000000 if flags & os.O_WRONLY else 0x80000000
        disposition = 1 if flags & os.O_EXCL and flags & os.O_CREAT else 4 if flags & os.O_CREAT else 3
        # Share read/write/delete; OPEN_REPARSE_POINT prevents following a final link.
        handle = kernel.CreateFileW(str(path), access, 7, None, disposition, 0x00200000, None)
        if handle == c.c_void_p(-1).value:
            raise c.WinError(c.get_last_error())
        owned = True
        try:
            info = self.AttributeTag()
            if not kernel.GetFileInformationByHandleEx(handle, 9, c.byref(info), c.sizeof(info)):
                raise c.WinError(c.get_last_error())
            if info.FileAttributes & (0x400 | 0x10) or kernel.GetFileType(handle) != 1:
                raise ValueError("safe_open requires a regular file, not a directory/reparse point/device")
            size = kernel.GetFinalPathNameByHandleW(handle, None, 0, 0)
            if not size:
                raise c.WinError(c.get_last_error())
            name = c.create_unicode_buffer(size + 1)
            returned = kernel.GetFinalPathNameByHandleW(handle, name, size + 1, 0)
            if not returned or returned > size:
                raise OSError("could not resolve opened file path")
            final = name.value
            if final.startswith("\\\\?\\UNC\\"):
                final = "\\\\" + final[8:]
            elif final.startswith("\\\\?\\"):
                final = final[4:]
            reject_link_components(path)
            if os.path.normcase(os.path.normpath(final)) != os.path.normcase(os.path.normpath(str(path))):
                raise ValueError("opened handle resolves outside the requested path")
            fd = msvcrt.open_osfhandle(handle, (flags & (os.O_RDWR | os.O_WRONLY)) | os.O_BINARY)
            owned = False
            return fd
        finally:
            if owned:
                kernel.CloseHandle(handle)


_windows = None


def _windows_api():
    global _windows
    if _windows is None:
        _windows = _WindowsAPI()
    return _windows


class _WindowsFcntl:
    LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8

    @staticmethod
    def flock(target, operation):
        fd = target if isinstance(target, int) else target.fileno()
        base = operation & ~_WindowsFcntl.LOCK_NB
        if base not in (1, 2, 8) or operation & ~15:
            raise ValueError("unsupported lock operation")
        _windows_api().lock(fd, exclusive=base == 2, nonblocking=bool(operation & 4), unlock=base == 8)


if IS_WINDOWS:
    fcntl = _WindowsFcntl()
else:
    import fcntl


def safe_open(path, flags=os.O_RDONLY, mode=0o600):
    """Open a regular file without following symlinks or Windows reparse points."""
    path = Path(path).absolute()
    if IS_WINDOWS:
        raw = str(path)
        if raw.startswith(("\\\\?\\", "\\\\.\\")) or any(":" in part for part in path.parts[1:]):
            raise ValueError("Device namespaces and alternate data streams are not permitted")
        reject_link_components(path)
        return _windows_api().open_regular(path, flags)
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected a regular file")
        return fd
    except BaseException:
        os.close(fd)
        raise


def fsync_path(path):
    """Sync file or POSIX directory. False explicitly means Windows directory sync unsupported."""
    path = Path(path)
    if IS_WINDOWS and path.is_dir():
        return False
    descriptor = os.open(path, os.O_RDWR if IS_WINDOWS else os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return True


def relative_protocol_path(value):
    raw = str(value or "").replace("\\", "/")
    posix, windows = PurePosixPath(raw), PureWindowsPath(raw)
    if (not raw or raw == "." or posix.is_absolute() or windows.drive or windows.root
            or ".." in posix.parts or any(":" in part for part in posix.parts)):
        raise ValueError(f"expected a repository-relative path: {value!r}")
    return posix.as_posix()


def python_env(env=None):
    result = dict(os.environ if env is None else env)
    if Path(__file__).resolve().parent.name == "system-tools":
        result.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    result["PYTHONIOENCODING"] = "utf-8:strict"
    result["PYTHONUTF8"] = "1"
    return result


def configure_stdio():
    """Explicit CLI boundary only; importing this module never changes global streams."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="strict")


def run_python(args, **kwargs):
    """Run a managed Python child with strict UTF-8 text results, preserving byte input."""
    kwargs = dict(kwargs)
    kwargs["env"] = python_env(kwargs.get("env"))
    for name in ("text", "encoding", "errors", "universal_newlines"):
        kwargs.pop(name, None)
    if isinstance(kwargs.get("input"), str):
        kwargs["input"] = kwargs["input"].encode("utf-8")
    check = kwargs.pop("check", False)
    # Windows subprocess readers run in threads: text-mode decode failures there
    # need not reach the caller. Capture bytes and decode on the calling thread.
    result = subprocess.run(args, **kwargs)
    for name in ("stdout", "stderr"):
        value = getattr(result, name)
        if isinstance(value, bytes):
            setattr(result, name, value.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n"))
    if check:
        result.check_returncode()
    return result


# ==========================================================================
# Windows port additions (Ran-ASKS-Windows). Not part of upstream's API.
# ==========================================================================

IS_MACOS = sys.platform == "darwin"

# 本项目所有文本产物(Wiki、Raw、JSON、日志)一律 UTF-8，不随系统 locale 变化。
ENCODING = "utf-8"

# 子进程一律用当前解释器，避免 Windows 上没有 python3 命令。
PYTHON = sys.executable or "python"

# os.O_NOFOLLOW 是 POSIX 专有的。Windows 上取 0（无此位），打开行为不变；
# 防符号链接逃逸在 Windows 上由 safe_open / reject_link_components 负责。
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

# 端口原先的 msvcrt 版 fcntl 替身。上游 v0.25.0 起自带 `fcntl`
# （Windows 上是 LockFileEx 实现，支持真正的共享锁），这里只保留旧名字。
_FcntlShim = _WindowsFcntl
fcntl_shim = fcntl


@contextmanager
def exclusive_lock(handle):
    """对已打开的文件句柄加独占锁，退出时释放。底层走上游的 ``fcntl.flock``。"""
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def fsync_directory(path) -> None:
    """把目录项刷到盘上，保证 os.replace 之后的重命名可持久。

    Windows 打不开目录来 fsync，只能跳过：「文件已原子替换」仍然成立，
    但「重命名已落盘」在掉电时没有保证。实现委托给上游的 ``fsync_path``。
    """
    fsync_path(path)


def utf8_env(extra: dict | None = None) -> dict:
    """返回强制子进程以 UTF-8 读写标准流的环境变量副本。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update(extra)
    return env


def run_text(cmd, **kwargs):
    """subprocess.run 的跨平台文本包装：强制 UTF-8 编解码（errors=replace）。

    与上游 ``run_python`` 的区别：这里容错解码，适合调用非 Python 的外部工具。
    """
    kwargs.setdefault("text", True)
    kwargs.setdefault("encoding", ENCODING)
    kwargs.setdefault("errors", "replace")
    kwargs["env"] = utf8_env(kwargs.get("env"))
    return subprocess.run(cmd, **kwargs)


def python_cmd(script, *args) -> list[str]:
    """构造调用本项目脚本的命令行，使用当前解释器。"""
    return [PYTHON, str(script), *[str(a) for a in args]]


def open_in_desktop(path) -> None:
    """用系统默认程序打开文件，失败时静默(仅为便利功能)。"""
    target = str(path)
    try:
        if IS_WINDOWS:
            os.startfile(target)  # noqa: S606 — Windows 专用
        elif IS_MACOS:
            subprocess.run(["open", target], check=False)
        else:
            subprocess.run(["xdg-open", target], check=False)
    except OSError:
        pass


def soffice_candidates() -> list[Path]:
    """返回各平台 LibreOffice 可执行文件的常见安装路径。"""
    if IS_WINDOWS:
        roots = [os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")]
        return [Path(root) / "LibreOffice" / "program" / "soffice.exe"
                for root in roots if root]
    if IS_MACOS:
        return [Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")]
    return [Path("/usr/bin/soffice"), Path("/usr/local/bin/soffice"),
            Path("/opt/libreoffice/program/soffice")]


def soffice_names() -> list[str]:
    """PATH 查找用的 LibreOffice 命令名。"""
    return ["soffice.exe", "soffice", "libreoffice"] if IS_WINDOWS \
        else ["soffice", "libreoffice"]


def symlinks_available() -> bool:
    """当前进程能否创建符号链接。

    Windows 需要管理员权限或已开启“开发者模式”，否则创建符号链接抛
    OSError(WinError 1314)。依赖符号链接的测试据此跳过，而不是误报失败。
    """
    global _SYMLINK_OK
    if _SYMLINK_OK is None:
        import tempfile

        try:
            with tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "target"
                target.write_text("", encoding=ENCODING, newline="\n")
                (Path(tmp) / "link").symlink_to(target)
            _SYMLINK_OK = True
        except (OSError, NotImplementedError):
            _SYMLINK_OK = False
    return _SYMLINK_OK


_SYMLINK_OK: bool | None = None

SYMLINK_SKIP_REASON = (
    "需要创建符号链接的权限；Windows 请开启开发者模式"
    "(设置 → 系统 → 开发者选项)或以管理员运行"
)


def _docx_text(path: Path) -> str:
    """纯 Python 解析 .docx。docx 是 zip + OOXML，无需外部依赖。"""
    import xml.etree.ElementTree as ET
    import zipfile

    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("word/document.xml")
    except (KeyError, OSError, zipfile.BadZipFile):
        return ""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return ""

    paragraphs = []
    for para in root.iter(f"{ns}p"):
        parts = []
        for node in para.iter():
            if node.tag == f"{ns}t":
                parts.append(node.text or "")
            elif node.tag == f"{ns}tab":
                parts.append("\t")
            elif node.tag in (f"{ns}br", f"{ns}cr"):
                parts.append("\n")
        paragraphs.append("".join(parts))
    return "\n".join(paragraphs)


def _convert_via_soffice(path: Path) -> str:
    """用 LibreOffice 无头模式把文档转成 txt，用于 .doc 等旧格式。"""
    import shutil
    import tempfile

    binary = None
    for name in soffice_names():
        binary = shutil.which(name)
        if binary:
            break
    if not binary:
        for candidate in soffice_candidates():
            if candidate.is_file():
                binary = str(candidate)
                break
    if not binary:
        return ""
    with tempfile.TemporaryDirectory() as tmp:
        result = run_text(
            [binary, "--headless", "--convert-to", "txt:Text (encoded):UTF8",
             "--outdir", tmp, str(path)],
            capture_output=True, timeout=120,
        )
        if result.returncode != 0:
            return ""
        produced = Path(tmp) / (path.stem + ".txt")
        if produced.is_file():
            return produced.read_text(encoding=ENCODING, errors="replace")
    return ""


def word_document_text(path) -> str:
    """跨平台读取 .doc/.docx 正文文本，取不到时返回空字符串。

    macOS 保留原有的 textutil 路径；其他平台 .docx 走内置 OOXML 解析，
    .doc 依次尝试 LibreOffice 与 pandoc。
    """
    import shutil

    target = Path(path)
    if IS_MACOS and shutil.which("textutil"):
        result = run_text(["textutil", "-convert", "txt", "-stdout", str(target)],
                          capture_output=True, timeout=30)
        if result.returncode == 0:
            return result.stdout
        return ""

    if target.suffix.lower() == ".docx":
        text = _docx_text(target)
        if text.strip():
            return text

    text = _convert_via_soffice(target)
    if text.strip():
        return text

    if shutil.which("pandoc"):
        result = run_text(["pandoc", "-t", "plain", str(target)],
                          capture_output=True, timeout=60)
        if result.returncode == 0:
            return result.stdout
    return ""
