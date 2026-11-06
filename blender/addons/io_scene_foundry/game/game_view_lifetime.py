"""Keep a Game View launch alive until the game or its Blender owner exits.

The private, non-inherited job handle belongs to this process. Windows closes
it on normal exit or a crash, terminating only the newly launched game. A
daemon releases the handles if the game exits first. View stop, file changes,
disconnect and add-on reload deliberately do not release this ownership.
"""
import ctypes as C
from ctypes import wintypes as W
import threading


class BasicLimits(C.Structure):
    _fields_=[('process_time',C.c_longlong),('job_time',C.c_longlong),
        ('flags',W.DWORD),('minimum',C.c_size_t),('maximum',C.c_size_t),
        ('active',W.DWORD),('affinity',C.c_size_t),('priority',W.DWORD),('scheduling',W.DWORD)]


class ExtendedLimits(C.Structure):
    _fields_=[('basic',BasicLimits),('io',C.c_ulonglong*6),
        ('process_memory',C.c_size_t),('job_memory',C.c_size_t),
        ('peak_process',C.c_size_t),('peak_job',C.c_size_t)]


def bind(process_handle):
    """Assign only a child created by our launcher, before resuming its thread."""
    kernel=C.WinDLL('kernel32',use_last_error=True)
    for name,args,result in (
        ('CreateJobObjectW',[C.c_void_p,W.LPCWSTR],W.HANDLE),
        ('SetInformationJobObject',[W.HANDLE,C.c_int,C.c_void_p,W.DWORD],W.BOOL),
        ('AssignProcessToJobObject',[W.HANDLE,W.HANDLE],W.BOOL),
        ('GetCurrentProcess',[],W.HANDLE),
        ('DuplicateHandle',[W.HANDLE,W.HANDLE,W.HANDLE,C.POINTER(W.HANDLE),W.DWORD,W.BOOL,W.DWORD],W.BOOL),
        ('WaitForSingleObject',[W.HANDLE,W.DWORD],W.DWORD),
        ('CloseHandle',[W.HANDLE],W.BOOL),
    ):
        fn=getattr(kernel,name);fn.argtypes=args;fn.restype=result
    job=kernel.CreateJobObjectW(None,None)
    if not job:raise C.WinError(C.get_last_error())
    monitor=W.HANDLE()
    try:
        limits=ExtendedLimits();limits.basic.flags=0x2000 # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job,9,C.byref(limits),C.sizeof(limits)):
            raise C.WinError(C.get_last_error())
        owner=kernel.GetCurrentProcess()
        if not kernel.DuplicateHandle(owner,process_handle,owner,C.byref(monitor),0x100000,False,0):
            raise C.WinError(C.get_last_error())
        if not kernel.AssignProcessToJobObject(job,process_handle):
            raise C.WinError(C.get_last_error())
        def release_after_game_exit():
            kernel.WaitForSingleObject(monitor,0xffffffff)
            kernel.CloseHandle(monitor);kernel.CloseHandle(job)
        threading.Thread(target=release_after_game_exit,name='Foundry Game View lifetime',daemon=True).start()
    except BaseException:
        if monitor:kernel.CloseHandle(monitor)
        kernel.CloseHandle(job)
        raise
