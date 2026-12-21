"""Remember only a connection explicitly saved by this app's user."""
import ctypes
import json
import os
import sys

TARGET = "Shijian/OneBot/localhost"

if sys.platform == "win32":
    from ctypes import wintypes as w

    class Credential(ctypes.Structure):
        _fields_ = [
            ("Flags", w.DWORD), ("Type", w.DWORD), ("TargetName", w.LPWSTR), ("Comment", w.LPWSTR),
            ("LastWritten", w.FILETIME), ("CredentialBlobSize", w.DWORD), ("CredentialBlob", ctypes.c_void_p),
            ("Persist", w.DWORD), ("AttributeCount", w.DWORD), ("Attributes", ctypes.c_void_p),
            ("TargetAlias", w.LPWSTR), ("UserName", w.LPWSTR),
        ]

    def _api():
        api = ctypes.WinDLL("Advapi32", use_last_error=True)
        api.CredWriteW.argtypes = (ctypes.POINTER(Credential), w.DWORD)
        api.CredReadW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, ctypes.POINTER(ctypes.POINTER(Credential)))
        api.CredFree.argtypes = (ctypes.c_void_p,)
        api.CredDeleteW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD)
        return api

    def remember(port, token):
        blob = token.encode("utf-16-le")
        buf = ctypes.create_string_buffer(blob)
        cred = Credential(Type=1, TargetName=TARGET, UserName=str(port), Persist=2,
                          CredentialBlobSize=len(blob), CredentialBlob=ctypes.cast(buf, ctypes.c_void_p))
        if not _api().CredWriteW(ctypes.byref(cred), 0):
            raise ctypes.WinError(ctypes.get_last_error())

    def saved():
        addr = ctypes.POINTER(Credential)()
        api = _api()
        if not api.CredReadW(TARGET, 1, 0, ctypes.byref(addr)):
            return None
        try:
            c = addr.contents
            return int(c.UserName), ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize).decode("utf-16-le")
        finally:
            api.CredFree(addr)

    def forget():
        if not _api().CredDeleteW(TARGET, 1, 0) and ctypes.get_last_error() != 1168:
            raise ctypes.WinError(ctypes.get_last_error())
else:
    def remember(port, token):
        from . import keychain
        if not keychain.available():
            raise RuntimeError("当前系统不支持记住连接凭据")
        keychain.set_secret(TARGET, str(int(port)), str(token))

    def saved():
        from . import keychain
        pair = keychain.get_secret(TARGET)
        if not pair:
            return None
        acct, secret = pair
        try:
            return int(acct), str(secret)
        except (TypeError, ValueError):
            return None

    def forget():
        from . import keychain
        keychain.delete_secret(TARGET)

