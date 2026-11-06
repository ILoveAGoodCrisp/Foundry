// Restore a hidden, owned TagTest even if its Blender reader exits abruptly.
#pragma once
#include <windows.h>
#include <dwmapi.h>
#include <cstdint>
#include <tlhelp32.h>
#include <cwchar>

struct WindowGuardData {
    uint32_t magic,version;
    volatile LONG command,serial,acknowledged,status;
    uint64_t window;
};
static_assert(sizeof(WindowGuardData)==32);
static constexpr uint32_t WINDOW_GUARD_MAGIC=0x57474e46;
enum WindowCommand { HideWindow=1,ShowGameWindow=2,RevealForInput=3,RestoreAndExit=4 };

static uintptr_t guardModule(DWORD pid,const wchar_t* basename) {
    HANDLE snapshot=CreateToolhelp32Snapshot(TH32CS_SNAPMODULE|TH32CS_SNAPMODULE32,pid);
    if(snapshot==INVALID_HANDLE_VALUE)return 0;
    MODULEENTRY32W entry{};entry.dwSize=sizeof(entry);uintptr_t found=0;
    if(Module32FirstW(snapshot,&entry))do {
        if(_wcsicmp(entry.szModule,basename)==0) {found=reinterpret_cast<uintptr_t>(entry.modBaseAddr);break;}
    } while(Module32NextW(snapshot,&entry));
    CloseHandle(snapshot);return found;
}

static uintptr_t guardSymbol(DWORD pid,FARPROC function) {
    HMODULE owner=nullptr;wchar_t filename[MAX_PATH]{};
    if(!GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS|GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                          reinterpret_cast<LPCWSTR>(function),&owner))return 0;
    if(!GetModuleFileNameW(owner,filename,MAX_PATH))return 0;
    auto name=wcsrchr(filename,L'\\');
    uintptr_t target=guardModule(pid,name ? name+1:filename);
    return target ? target+(reinterpret_cast<uintptr_t>(function)-reinterpret_cast<uintptr_t>(owner)):0;
}

static bool guardCloak(HANDLE game,DWORD pid,HWND window,bool hidden) {
    // DWMWA_CLOAK must be set by the window's owning process. Resolve symbols
    // against that process, then make one short thread call when policy changes.
    auto memory=static_cast<uint8_t*>(VirtualAllocEx(game,nullptr,4096,MEM_COMMIT|MEM_RESERVE,PAGE_READWRITE));
    if(!memory)return false;
    bool safe=true,ok=false;
    auto call=[&](uintptr_t entry,void* argument,DWORD& result) {
        HANDLE thread=CreateRemoteThread(game,nullptr,0,reinterpret_cast<LPTHREAD_START_ROUTINE>(entry),argument,0,nullptr);
        if(!thread)return false;
        bool finished=WaitForSingleObject(thread,2000)==WAIT_OBJECT_0;
        if(finished)finished=GetExitCodeThread(thread,&result)!=FALSE;
        else safe=false; // A still-running thread retains its arguments/code.
        CloseHandle(thread);return finished;
    };
    if(!guardModule(pid,L"dwmapi.dll")) {
        const wchar_t name[]=L"dwmapi.dll";DWORD result=0;
        auto loader=guardSymbol(pid,GetProcAddress(GetModuleHandleW(L"kernel32.dll"),"LoadLibraryW"));
        if(!loader || !WriteProcessMemory(game,memory,name,sizeof(name),nullptr) || !call(loader,memory,result))goto done;
    }
    {
        auto function=guardSymbol(pid,reinterpret_cast<FARPROC>(&DwmSetWindowAttribute));
        if(!function)goto done;
        struct Arguments {uintptr_t function,window;BOOL hidden;};
        Arguments args{function,reinterpret_cast<uintptr_t>(window),hidden ? TRUE:FALSE};
#ifdef _WIN64
        const uint8_t code[]={0x48,0x83,0xec,0x28,0x48,0x8b,0x01,0x4c,0x8d,0x41,0x10,
            0x48,0x8b,0x49,0x08,0xba,0x0d,0,0,0,0x41,0xb9,0x04,0,0,0,0xff,0xd0,
            0x48,0x83,0xc4,0x28,0xc3};
#else
        const uint8_t code[]={0x53,0x8b,0x5c,0x24,0x08,0x6a,0x04,0x8d,0x43,0x08,0x50,
            0x6a,0x0d,0xff,0x73,0x04,0xff,0x13,0x5b,0xc2,0x04,0x00};
#endif
        DWORD old=0,result=0;
        if(WriteProcessMemory(game,memory,&args,sizeof(args),nullptr)
                && WriteProcessMemory(game,memory+256,code,sizeof(code),nullptr)
                && VirtualProtectEx(game,memory+256,4096-256,PAGE_EXECUTE_READ,&old)
                && FlushInstructionCache(game,memory+256,sizeof(code))
                && call(reinterpret_cast<uintptr_t>(memory+256),memory,result))ok=SUCCEEDED(static_cast<HRESULT>(result));
    }
done:
    if(safe)VirtualFreeEx(game,memory,0,MEM_RELEASE);
    return ok;
}

static int restoreGuardWindow(DWORD pid,HWND window) {
    DWORD owner=0;GetWindowThreadProcessId(window,&owner);
    if(owner!=pid)return 1;
    HANDLE game=OpenProcess(PROCESS_QUERY_INFORMATION|PROCESS_VM_OPERATION|PROCESS_VM_WRITE|PROCESS_VM_READ|PROCESS_CREATE_THREAD,FALSE,pid);
    if(!game)return 1;
    bool ok=guardCloak(game,pid,window,false);
    CloseHandle(game);
    if(ok)ShowWindowAsync(window,SW_SHOWNOACTIVATE);
    return ok ? 0:1;
}

static HWND findGameWindow(DWORD pid) {
    struct Search {DWORD pid;HWND window;uint64_t area;};
    Search search{pid,nullptr,0};
    EnumWindows([](HWND window,LPARAM arg)->BOOL {
        auto& s=*reinterpret_cast<Search*>(arg);
        DWORD owner=0;RECT r{};GetWindowThreadProcessId(window,&owner);
        if(owner==s.pid && GetClientRect(window,&r) && r.right>=64 && r.bottom>=64) {
            uint64_t area=uint64_t(r.right)*r.bottom;
            if(area>s.area) {s.window=window;s.area=area;}
        }
        return TRUE;
    },reinterpret_cast<LPARAM>(&search));
    return search.window;
}

static int guardWindow(DWORD pid,DWORD readerPid,const wchar_t* name,const wchar_t* eventName) {
    HANDLE game=OpenProcess(SYNCHRONIZE|PROCESS_QUERY_INFORMATION|PROCESS_VM_OPERATION|PROCESS_VM_WRITE|PROCESS_VM_READ|PROCESS_CREATE_THREAD,FALSE,pid);
    HANDLE reader=OpenProcess(SYNCHRONIZE,FALSE,readerPid);
    HANDLE mapping=OpenFileMappingW(FILE_MAP_ALL_ACCESS,FALSE,name);
    HANDLE event=OpenEventW(SYNCHRONIZE,FALSE,eventName);
    auto data=mapping ? static_cast<WindowGuardData*>(MapViewOfFile(mapping,FILE_MAP_ALL_ACCESS,0,0,sizeof(WindowGuardData))) : nullptr;
    int result=1;
    if(game && event && data && data->magic==WINDOW_GUARD_MAGIC && data->version==1) {
        bool closing=!reader,hidden=false,temporary=false,focused=false;
        HWND window=nullptr;HWND cloaked=nullptr;ULONGLONG restored=0;
        InterlockedExchange(&data->status,1);
        for(;;) {
            if(WaitForSingleObject(game,0)!=WAIT_TIMEOUT) {result=0;break;}
            if(reader && WaitForSingleObject(reader,0)!=WAIT_TIMEOUT) closing=true;
            DWORD owner=0;
            if(window) GetWindowThreadProcessId(window,&owner);
            if(owner!=pid) window=findGameWindow(pid);
            data->window=static_cast<uint64_t>(reinterpret_cast<uintptr_t>(window));
            LONG serial=InterlockedCompareExchange(&data->serial,0,0);
            if(serial!=InterlockedCompareExchange(&data->acknowledged,0,0)) {
                LONG command=InterlockedCompareExchange(&data->command,0,0);
                if(command==HideWindow) {hidden=true;temporary=false;}
                else if(command==ShowGameWindow) {hidden=false;temporary=false;}
                else if(command==RevealForInput) {temporary=true;focused=false;}
                else if(command==RestoreAndExit) closing=true;
                else {InterlockedExchange(&data->status,-1);closing=true;}
                InterlockedExchange(&data->acknowledged,serial);
            }
            if(window) {
                if(temporary) {
                    DWORD foreground=0;GetWindowThreadProcessId(GetForegroundWindow(),&foreground);
                    if(foreground==pid) focused=true;
                    if(focused && foreground==readerPid) temporary=false;
                }
                bool hide=hidden && !temporary && !closing;
                // Map loads can call ShowWindow again. Cloaking survives that
                // visibility change, so the desktop never displays the loading
                // swap chain between hide polls. Capture remains in-process.
                if(hide && cloaked!=window) {
                    if(IsWindowVisible(window))ShowWindowAsync(window,SW_HIDE);
                    if(guardCloak(game,pid,window,true))cloaked=window;
                } else if(!hide && cloaked==window) {
                    if(guardCloak(game,pid,window,false))cloaked=nullptr;
                }
                if(hide && IsWindowVisible(window)) ShowWindowAsync(window,SW_HIDE);
                else if(!hide && !IsWindowVisible(window)) ShowWindowAsync(window,SW_SHOWNOACTIVATE);
                if(closing && IsWindowVisible(window)) {
                    if(!restored) restored=GetTickCount64();
                    if(GetTickCount64()-restored>=250) {result=0;break;}
                } else restored=0;
            }
            if(!closing) InterlockedExchange(&data->status,temporary ? 2:1);
            // Once the reader exits, exclude its signalled handle from waits.
            HANDLE waits[]={game,event};WaitForMultipleObjects(2,waits,FALSE,50);
        }
    }
    if(data) {UnmapViewOfFile(data);}
    if(event) CloseHandle(event);
    if(mapping) CloseHandle(mapping);
    if(reader) CloseHandle(reader);
    if(game) CloseHandle(game);
    return result;
}
