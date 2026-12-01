// Restore an owned editing-kit window even if the Blender process exits abruptly.
#pragma once
#include <windows.h>
#include <cstdint>

struct WindowGuardData {
    uint32_t magic,version;
    volatile LONG command,serial,acknowledged,status;
    uint64_t window;
};
static_assert(sizeof(WindowGuardData)==32);
static constexpr uint32_t WINDOW_GUARD_MAGIC=0x57474e46;
enum WindowCommand { HideWindow=1,ShowGameWindow=2,RevealForInput=3,RestoreAndExit=4 };

static int restoreGuardWindow(DWORD pid,HWND window) {
    DWORD owner=0;GetWindowThreadProcessId(window,&owner);
    if(owner!=pid)return 1;
    return ShowWindowAsync(window,SW_SHOWNOACTIVATE) ? 0:1;
}

static HWND findGameWindow(DWORD pid, bool requireVisible) {
    struct Search {DWORD pid;bool requireVisible;HWND window;uint64_t area;};
    Search search{pid,requireVisible,nullptr,0};
    EnumWindows([](HWND window,LPARAM arg)->BOOL {
        auto& s=*reinterpret_cast<Search*>(arg);
        DWORD owner=0;RECT r{};GetWindowThreadProcessId(window,&owner);
        if(owner==s.pid && (!s.requireVisible || IsWindowVisible(window))
                && GetClientRect(window,&r) && r.right>=64 && r.bottom>=64) {
            uint64_t area=uint64_t(r.right)*r.bottom;
            if(area>s.area) {s.window=window;s.area=area;}
        }
        return TRUE;
    },reinterpret_cast<LPARAM>(&search));
    return search.window;
}

static int guardWindow(DWORD pid,DWORD readerPid,const wchar_t* name,const wchar_t* eventName) {
    HANDLE game=OpenProcess(SYNCHRONIZE,FALSE,pid);
    HANDLE reader=OpenProcess(SYNCHRONIZE,FALSE,readerPid);
    HANDLE mapping=OpenFileMappingW(FILE_MAP_ALL_ACCESS,FALSE,name);
    HANDLE event=OpenEventW(SYNCHRONIZE,FALSE,eventName);
    auto data=mapping ? static_cast<WindowGuardData*>(MapViewOfFile(mapping,FILE_MAP_ALL_ACCESS,0,0,sizeof(WindowGuardData))) : nullptr;
    int result=1;
    if(game && event && data && data->magic==WINDOW_GUARD_MAGIC && data->version==1) {
        bool closing=!reader,hidden=false,temporary=false,focused=false;
        HWND window=nullptr;ULONGLONG restored=0;
        bool windowSeenVisible=false;
        InterlockedExchange(&data->status,1);
        for(;;) {
            if(WaitForSingleObject(game,0)!=WAIT_TIMEOUT) {result=0;break;}
            if(reader && WaitForSingleObject(reader,0)!=WAIT_TIMEOUT) closing=true;
            DWORD owner=0;
            if(window) GetWindowThreadProcessId(window,&owner);
            if(owner!=pid) {
                window=nullptr;
                windowSeenVisible=false;
            }
            if(!windowSeenVisible) {
                // Ignore larger hidden utility windows when the main window appears.
                if(auto visible=findGameWindow(pid,true)) {
                    window=visible;
                    windowSeenVisible=true;
                } else if(!window) window=findGameWindow(pid,false);
            }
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
