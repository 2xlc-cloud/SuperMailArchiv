"""Prüft Windows-Dienstkonten und weist das lokale Dienstanmelderecht zu."""

import ctypes
from ctypes import wintypes
import socket


LOGON32_LOGON_SERVICE = 5
ERROR_INSUFFICIENT_BUFFER = 122
SID_TYPE_USER = 1
POLICY_LOOKUP_NAMES = 0x0800
POLICY_CREATE_ACCOUNT = 0x0010
SERVICE_LOGON_RIGHT = "SeServiceLogonRight"

LOGON_ERRORS = {
    1326: "Windows hat Benutzername oder Kennwort abgelehnt.",
    1330: "Das Kennwort für dieses Konto ist abgelaufen.",
    1331: "Das Windows-Konto ist deaktiviert.",
    1385: "Das Konto darf sich auf diesem Rechner nicht als Dienst anmelden. "
          "Prüfe das Anmelderecht oder verwende ein berechtigtes Konto.",
    1909: "Das Windows-Konto ist gesperrt.",
}


class ServiceLogonError(RuntimeError):
    pass


def _account_parts(account):
    account = account.strip()
    if "\\" in account:
        domain, username = account.split("\\", 1)
    elif "@" in account:
        domain, username = None, account
    else:
        domain, username = ".", account
    if not username or domain == "" or "\\" in username:
        raise ValueError("Bitte ein Windows-Konto wie .\\Benutzer oder DOMÄNE\\Benutzer angeben.")
    return domain, username


def validate_service_logon(account, password):
    if not password:
        raise ValueError("Bitte das Kennwort des Dienstkontos eingeben.")
    domain, username = _account_parts(account)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.LogonUserW.argtypes = (
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    )
    advapi.LogonUserW.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not advapi.LogonUserW(username, domain, password, LOGON32_LOGON_SERVICE, 0, ctypes.byref(token)):
        error = ctypes.get_last_error()
        if error in LOGON_ERRORS:
            raise ServiceLogonError(LOGON_ERRORS[error])
        raise ctypes.WinError(error)
    kernel.CloseHandle(token)
    return f"{domain}\\{username}" if domain else username


def _user_sid(advapi, account):
    domain, username = _account_parts(account)
    if domain == ".":
        domain = socket.gethostname()
    name = f"{domain}\\{username}" if domain else username
    lookup = advapi.LookupAccountNameW
    lookup.argtypes = (
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPVOID, ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.c_int),
    )
    lookup.restype = wintypes.BOOL
    sid_size, domain_size = wintypes.DWORD(), wintypes.DWORD()
    kind = ctypes.c_int()
    lookup(None, name, None, ctypes.byref(sid_size), None, ctypes.byref(domain_size), ctypes.byref(kind))
    error = ctypes.get_last_error()
    if error != ERROR_INSUFFICIENT_BUFFER or not sid_size.value:
        raise ctypes.WinError(error)
    sid = ctypes.create_string_buffer(sid_size.value)
    referenced_domain = ctypes.create_unicode_buffer(domain_size.value)
    if not lookup(None, name, sid, ctypes.byref(sid_size), referenced_domain,
                  ctypes.byref(domain_size), ctypes.byref(kind)):
        raise ctypes.WinError(ctypes.get_last_error())
    if kind.value != SID_TYPE_USER:
        raise ValueError("Bitte ein einzelnes Windows-Benutzerkonto auswählen.")
    return sid


class _LsaString(ctypes.Structure):
    _fields_ = [("length", wintypes.USHORT), ("maximum_length", wintypes.USHORT),
                ("buffer", wintypes.LPWSTR)]


class _LsaAttributes(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.ULONG), ("root_directory", wintypes.HANDLE),
        ("object_name", ctypes.POINTER(_LsaString)), ("attributes", wintypes.ULONG),
        ("security_descriptor", wintypes.LPVOID), ("quality_of_service", wintypes.LPVOID),
    ]


def grant_service_logon(account):
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    sid = _user_sid(advapi, account)
    advapi.LsaOpenPolicy.argtypes = (
        ctypes.POINTER(_LsaString), ctypes.POINTER(_LsaAttributes), wintypes.ULONG,
        ctypes.POINTER(wintypes.HANDLE),
    )
    advapi.LsaOpenPolicy.restype = wintypes.LONG
    advapi.LsaAddAccountRights.argtypes = (
        wintypes.HANDLE, wintypes.LPVOID, ctypes.POINTER(_LsaString), wintypes.ULONG,
    )
    advapi.LsaAddAccountRights.restype = wintypes.LONG
    advapi.LsaNtStatusToWinError.argtypes = (wintypes.LONG,)
    advapi.LsaNtStatusToWinError.restype = wintypes.ULONG
    advapi.LsaClose.argtypes = (wintypes.HANDLE,)
    advapi.LsaClose.restype = wintypes.LONG

    attributes = _LsaAttributes()
    policy = wintypes.HANDLE()
    status = advapi.LsaOpenPolicy(None, ctypes.byref(attributes),
                                 POLICY_LOOKUP_NAMES | POLICY_CREATE_ACCOUNT, ctypes.byref(policy))
    if status:
        raise ctypes.WinError(advapi.LsaNtStatusToWinError(status))
    try:
        length = len(SERVICE_LOGON_RIGHT) * ctypes.sizeof(ctypes.c_wchar)
        right = _LsaString(length, length + ctypes.sizeof(ctypes.c_wchar), SERVICE_LOGON_RIGHT)
        status = advapi.LsaAddAccountRights(policy, sid, ctypes.byref(right), 1)
        if status:
            raise ctypes.WinError(advapi.LsaNtStatusToWinError(status))
    finally:
        advapi.LsaClose(policy)
