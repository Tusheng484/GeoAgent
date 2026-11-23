"""A Windows current-user, local-only vault for one optional model profile."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock


class ModelStoreError(ValueError):
    """Generic profile error; never carries a key or unlocked contents."""


class _Blob(ctypes.Structure):
    _fields_ = (("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte)))


def _crypt(payload, *, encrypt):
    if os.name != "nt":
        raise ModelStoreError("当前系统不支持 Windows 密钥加密；可使用本次会话。")
    buf = (ctypes.c_ubyte * len(payload)).from_buffer_copy(payload)
    src = _Blob(len(payload), buf)
    dst = _Blob()
    api = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel.LocalFree.restype = wintypes.HLOCAL
    method = api.CryptProtectData if encrypt else api.CryptUnprotectData
    method.argtypes = [ctypes.POINTER(_Blob), wintypes.LPCWSTR if encrypt else ctypes.c_void_p,
                       ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p,
                       wintypes.DWORD, ctypes.POINTER(_Blob)]
    method.restype = wintypes.BOOL
    try:
        # UI_FORBIDDEN; no LOCAL_MACHINE flag, so bound to the current Windows user.
        if not method(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
            raise ModelStoreError("Windows 无法访问加密配置。请使用保存它的账户，或删除后重新配置。")
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.memset(ctypes.addressof(buf), 0, len(payload))
        if dst.data:
            ctypes.memset(dst.data, 0, dst.size)
            kernel.LocalFree(ctypes.cast(dst.data, wintypes.HLOCAL))


class ModelStore:
    def __init__(self, directory: Path):
        self.directory = directory
        self.path = self.directory / "model-profile.dpapi"
        self.lock = RLock()

    @property
    def available(self):
        return os.name == "nt"

    def _check_path(self):
        if (not self.directory.is_absolute() or str(self.directory).startswith(("//", chr(92) * 2))
                or self.directory.resolve() != self.directory or self.path.resolve() != self.path):
            raise ModelStoreError("密钥只能保存在本机的普通配置目录。")

    @staticmethod
    def _validate(value):
        if not isinstance(value, dict) or set(value) != {"endpoint", "model", "api_key"}:
            raise ModelStoreError("已保存的模型配置不可读取。")
        for key, maximum in (("endpoint", 1200), ("model", 300), ("api_key", 4096)):
            item = value[key]
            if (not isinstance(item, str) or len(item) > maximum or
                    (key != "api_key" and not item) or any(ord(c) < 32 for c in item)):
                raise ModelStoreError("已保存的模型配置不可读取。")
        return value

    def save(self, endpoint: str, model: str, api_key: str):
        value = self._validate({"endpoint": endpoint, "model": model, "api_key": api_key})
        encrypted = _crypt(json.dumps(value, ensure_ascii=False).encode("utf-8"), encrypt=True)
        with self.lock:
            temp = None
            try:
                self._check_path()
                self.directory.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(dir=self.directory, prefix=".profile-", delete=False) as stream:
                    temp = Path(stream.name)
                    stream.write(encrypted)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, self.path)
                temp = None
            except OSError:
                raise ModelStoreError("不能写入本机加密配置；请检查工作区是否可写。") from None
            finally:
                if temp is not None:
                    try:
                        temp.unlink(missing_ok=True)
                    except OSError:
                        pass

    def load(self):
        with self.lock:
            try:
                self._check_path()
                if not self.path.exists():
                    return None
                with self.path.open("rb") as stream:
                    encrypted = stream.read(32769)
                if not 0 < len(encrypted) <= 32768:
                    raise ModelStoreError("已保存的模型配置不可读取。")
                return self._validate(json.loads(_crypt(encrypted, encrypt=False)))
            except (OSError, UnicodeError, json.JSONDecodeError):
                raise ModelStoreError("已保存的模型配置不可读取；可以删除后重新配置。") from None

    def describe(self):
        saved = self.load()
        return {k: saved[k] for k in ("endpoint", "model")} if saved else None

    def clear(self):
        with self.lock:
            try:
                self._check_path()
                self.path.unlink(missing_ok=True)
            except OSError:
                raise ModelStoreError("不能删除本机加密配置。") from None

