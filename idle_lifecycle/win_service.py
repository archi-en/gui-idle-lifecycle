"""Minimal pure-stdlib Windows service host (ctypes) for headless/service mode."""
from __future__ import annotations

import ctypes
import sys
import threading
from ctypes import wintypes

SERVICE_WIN32_OWN_PROCESS = 0x00000010
SERVICE_ACCEPT_STOP = 0x00000001
SERVICE_ACCEPT_SHUTDOWN = 0x00000004
SERVICE_STOPPED = 1
SERVICE_START_PENDING = 2
SERVICE_STOP_PENDING = 3
SERVICE_RUNNING = 4
SERVICE_CONTROL_INTERROGATE = 4
SERVICE_CONTROL_STOP = 1
SERVICE_CONTROL_SHUTDOWN = 5

SERVICE_STATUS = None
SERVICE_STATUS_PROCESS = None


def run_service(service_name: str, run_target) -> None:
    """run_target(stop_event: threading.Event) runs the daemon loop."""
    if sys.platform != "win32":
        raise SystemExit("Windows service host is only available on Windows")

    advapi32 = ctypes.windll.advapi32

    class SERVICE_STATUS(ctypes.Structure):
        _fields_ = [
            ("dwServiceType", wintypes.DWORD),
            ("dwCurrentState", wintypes.DWORD),
            ("dwControlsAccepted", wintypes.DWORD),
            ("dwWin32ExitCode", wintypes.DWORD),
            ("dwServiceSpecificExitCode", wintypes.DWORD),
            ("dwCheckPoint", wintypes.DWORD),
            ("dwWaitHint", wintypes.DWORD),
        ]

    class SERVICE_TABLE_ENTRYW(ctypes.Structure):
        _fields_ = [
            ("lpServiceName", wintypes.LPWSTR),
            ("lpServiceProc", ctypes.c_void_p),
        ]

    HANDLER_FUNC = ctypes.WINFUNCTYPE(
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p,
    )
    MAIN_FUNC = ctypes.WINFUNCTYPE(None, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR))

    status_handle = None
    stop_event = threading.Event()
    state = {"status": None}

    def set_status(current_state: int, controls: int = 0, wait_hint: int = 0) -> None:
        status = SERVICE_STATUS()
        status.dwServiceType = SERVICE_WIN32_OWN_PROCESS
        status.dwCurrentState = current_state
        status.dwControlsAccepted = controls
        status.dwWin32ExitCode = 0
        status.dwServiceSpecificExitCode = 0
        status.dwCheckPoint = 0
        status.dwWaitHint = wait_hint
        state["status"] = status
        advapi32.SetServiceStatus(status_handle, ctypes.byref(status))

    def handler(control, event_type, event_data, context):
        if control == SERVICE_CONTROL_STOP or control == SERVICE_CONTROL_SHUTDOWN:
            set_status(SERVICE_STOP_PENDING, 0, 15000)
            stop_event.set()
            return 0
        if control == SERVICE_CONTROL_INTERROGATE:
            return 0
        return 0

    handler_cb = HANDLER_FUNC(handler)
    state["handler"] = handler_cb

    def service_main(argc, argv):
        nonlocal status_handle
        advapi32.RegisterServiceCtrlHandlerExW.restype = ctypes.c_void_p
        advapi32.RegisterServiceCtrlHandlerExW.argtypes = [
            wintypes.LPCWSTR, HANDLER_FUNC, ctypes.c_void_p,
        ]
        status_handle = advapi32.RegisterServiceCtrlHandlerExW(service_name, handler_cb, None)
        if not status_handle:
            return
        set_status(SERVICE_START_PENDING, 0, 5000)
        worker = threading.Thread(target=run_target, args=(stop_event,), daemon=True)
        worker.start()
        set_status(SERVICE_RUNNING, SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN, 0)
        while not stop_event.is_set():
            stop_event.wait(1.0)
        worker.join(timeout=15)
        set_status(SERVICE_STOPPED)

    main_cb = MAIN_FUNC(service_main)
    state["main"] = main_cb
    table = (SERVICE_TABLE_ENTRYW * 2)()
    table[0].lpServiceName = service_name
    table[0].lpServiceProc = ctypes.cast(main_cb, ctypes.c_void_p)
    table[1].lpServiceName = None
    table[1].lpServiceProc = None
    advapi32.StartServiceCtrlDispatcherW(ctypes.byref(table))
