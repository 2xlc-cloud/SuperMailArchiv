"""One sync at a time across the program and the Windows service (a named mutex for the whole machine)."""
import ctypes
from ctypes import wintypes

NAME = "Global\\SuperNMailSync"
WAIT_OBJECT_0, WAIT_ABANDONED = 0, 0x80


class SyncLock:
    """acquire() and release() must run in the same thread (the mutex belongs to the thread)."""

    def __init__(self):
        self.handle = None

    def acquire(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        handle = kernel.CreateMutexW(None, False, NAME)
        if not handle:
            return True  # No lock possible (e.g. no access): better sync than never.
        if kernel.WaitForSingleObject(handle, 0) in (WAIT_OBJECT_0, WAIT_ABANDONED):
            self.handle = handle
            return True
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle(handle)
        return False

    def release(self):
        if self.handle:
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.ReleaseMutex.argtypes = (wintypes.HANDLE,)
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel.ReleaseMutex(self.handle)
            kernel.CloseHandle(self.handle)
            self.handle = None
