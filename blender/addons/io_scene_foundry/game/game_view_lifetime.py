"""Keep a Game View launch alive until the game or its Blender owner exits.

The private, non-inherited job handle belongs to this process. Windows closes
it on normal exit or a crash, terminating only the newly launched game. A
daemon releases the handles when the game exits or is handed off. The Blender
view owner retires hidden previews when their scene or file is left.
Disconnecting the bridge alone keeps the parent-exit protection in place.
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
    """Assign a newly created child and return its explicit handoff callback."""
    kernel=C.WinDLL('kernel32',use_last_error=True)
    for name,args,result in (
        ('CreateJobObjectW',[C.c_void_p,W.LPCWSTR],W.HANDLE),
        ('SetInformationJobObject',[W.HANDLE,C.c_int,C.c_void_p,W.DWORD],W.BOOL),
        ('AssignProcessToJobObject',[W.HANDLE,W.HANDLE],W.BOOL),
        ('GetCurrentProcess',[],W.HANDLE),
        ('DuplicateHandle',[W.HANDLE,W.HANDLE,W.HANDLE,C.POINTER(W.HANDLE),W.DWORD,W.BOOL,W.DWORD],W.BOOL),
        ('CreateEventW',[C.c_void_p,W.BOOL,W.BOOL,W.LPCWSTR],W.HANDLE),
        ('SetEvent',[W.HANDLE],W.BOOL),
        ('WaitForMultipleObjects',[W.DWORD,C.POINTER(W.HANDLE),W.BOOL,W.DWORD],W.DWORD),
        ('CloseHandle',[W.HANDLE],W.BOOL),
    ):
        fn=getattr(kernel,name);fn.argtypes=args;fn.restype=result
    job=kernel.CreateJobObjectW(None,None)
    if not job:raise C.WinError(C.get_last_error())
    monitor=W.HANDLE()
    detached = None
    try:
        limits=ExtendedLimits();limits.basic.flags=0x2000 # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job,9,C.byref(limits),C.sizeof(limits)):
            raise C.WinError(C.get_last_error())
        owner=kernel.GetCurrentProcess()
        if not kernel.DuplicateHandle(owner,process_handle,owner,C.byref(monitor),0x100000,False,0):
            raise C.WinError(C.get_last_error())
        detached = kernel.CreateEventW(None, True, False, None)
        if not detached:
            raise C.WinError(C.get_last_error())
        if not kernel.AssignProcessToJobObject(job,process_handle):
            raise C.WinError(C.get_last_error())
        lock = threading.Lock()

        def detach():
            with lock:
                if job is None:
                    return
                # Windows keeps the process in the private job until it exits.
                # Clearing its only limit lets the editor outlive Blender.
                limits = ExtendedLimits()
                if not kernel.SetInformationJobObject(job, 9, C.byref(limits), C.sizeof(limits)):
                    raise C.WinError(C.get_last_error())
                if not kernel.SetEvent(detached):
                    raise C.WinError(C.get_last_error())

        def release_handles():
            nonlocal job
            handles = (W.HANDLE * 2)(monitor.value, detached)
            kernel.WaitForMultipleObjects(len(handles), handles, False, 0xffffffff)
            with lock:
                kernel.CloseHandle(monitor)
                kernel.CloseHandle(detached)
                kernel.CloseHandle(job)
                job = None

        threading.Thread(target=release_handles,name='Foundry Game View lifetime',daemon=True).start()
        return detach
    except BaseException:
        if monitor:kernel.CloseHandle(monitor)
        if detached:kernel.CloseHandle(detached)
        kernel.CloseHandle(job)
        raise
