// Windows Graphics Capture bridge. Frames stay in memory; no game injection.
#define NOMINMAX
#include <windows.h>
#include <dwmapi.h>
#include <d3d11.h>
#include <dxgi.h>
#include <windows.graphics.capture.interop.h>
#include <windows.graphics.directx.direct3d11.interop.h>
#include <winrt/Windows.Foundation.h>
#include <winrt/Windows.Graphics.Capture.h>
#include <winrt/Windows.Graphics.DirectX.h>
#include <winrt/Windows.Graphics.DirectX.Direct3D11.h>
#include <algorithm>
#include <cstdio>
#include <cstdint>
#include <tlhelp32.h>
#include "window_guard.h"

static int load_bridge(DWORD pid, const wchar_t* path) {
    HANDLE process=OpenProcess(PROCESS_CREATE_THREAD|PROCESS_QUERY_INFORMATION|PROCESS_VM_OPERATION|PROCESS_VM_WRITE|PROCESS_VM_READ,FALSE,pid);
    if(!process) return 3;
    auto local=GetProcAddress(GetModuleHandleW(L"kernel32.dll"),"LoadLibraryW");
    HMODULE module=nullptr;
    GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS|GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,(LPCWSTR)local,&module);
    wchar_t name[MAX_PATH];GetModuleFileNameW(module,name,MAX_PATH);
    const wchar_t* basename=wcsrchr(name,L'\\');basename=basename?basename+1:name;
    void* target=nullptr;DWORD moduleError=ERROR_MOD_NOT_FOUND;
    // The engine is still loading DLLs when its game child window appears.
    // ToolHelp explicitly requires retrying ERROR_BAD_LENGTH snapshots. Retry
    // only this read-only lookup, never an uncertain LoadLibrary invocation.
    for(int attempt=0;attempt<100 && !target;++attempt) {
        HANDLE snapshot=CreateToolhelp32Snapshot(TH32CS_SNAPMODULE,pid);
        if(snapshot!=INVALID_HANDLE_VALUE) {
            MODULEENTRY32W row{};row.dwSize=sizeof(row);
            if(Module32FirstW(snapshot,&row)) do {
                if(_wcsicmp(basename,row.szModule)==0)
                    target=row.modBaseAddr+((uint8_t*)local-(uint8_t*)module);
            } while(!target && Module32NextW(snapshot,&row));
            moduleError=GetLastError();CloseHandle(snapshot);
        } else moduleError=GetLastError();
        if(target || moduleError!=ERROR_BAD_LENGTH) break;
        Sleep(10);
    }
    if(!target) {
        fwprintf(stderr,L"Capture loader: module lookup failed (%lu)\n",moduleError);
        CloseHandle(process);return 4;
    }
    size_t length=(wcslen(path)+1)*sizeof(wchar_t);
    void* remote=VirtualAllocEx(process,nullptr,length,MEM_COMMIT|MEM_RESERVE,PAGE_READWRITE);
    SIZE_T written=0;int result=4;
    if(target && remote && WriteProcessMemory(process,remote,path,length,&written) && written==length) {
        HANDLE thread=CreateRemoteThread(process,nullptr,0,(LPTHREAD_START_ROUTINE)target,remote,0,nullptr);
        if(thread) {
            if(WaitForSingleObject(thread,10000)==WAIT_OBJECT_0) {
                DWORD code=0;GetExitCodeThread(thread,&code);result=code?0:5;
            } else {remote=nullptr;result=6;} // Loader may still use the allocation.
            CloseHandle(thread);
        } else fwprintf(stderr,L"Capture loader: thread creation failed (%lu)\n",GetLastError());
    } else fwprintf(stderr,L"Capture loader: path transfer failed (%lu)\n",GetLastError());
    if(remote) VirtualFreeEx(process,remote,0,MEM_RELEASE);
    CloseHandle(process);return result;
}

using namespace winrt;
using namespace winrt::Windows::Graphics;
using namespace winrt::Windows::Graphics::Capture;
using namespace winrt::Windows::Graphics::DirectX;
using namespace winrt::Windows::Graphics::DirectX::Direct3D11;
constexpr size_t frame_capacity = 4096ull * 4096 * 4;
struct Header { uint32_t magic, version, sequence, width, height, bytes; };
static_assert(sizeof(Header) == 24);

int wmain(int argc, wchar_t** argv) {
    if(argc==4 && wcscmp(argv[1],L"--window-restore")==0)
        return restoreGuardWindow(wcstoul(argv[2],nullptr,10),reinterpret_cast<HWND>(static_cast<uintptr_t>(_wcstoui64(argv[3],nullptr,10))));
    if(argc==6 && wcscmp(argv[1],L"--window-guard")==0)
        return guardWindow(wcstoul(argv[2],nullptr,10),wcstoul(argv[3],nullptr,10),argv[4],argv[5]);
    if(argc==4 && wcscmp(argv[1],L"--load-depth")==0) return load_bridge(wcstoul(argv[2],nullptr,10),argv[3]);
    if (argc != 7) return 2;
    try {
        SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        init_apartment(apartment_type::multi_threaded);
        HWND window = reinterpret_cast<HWND>(_wcstoui64(argv[1], nullptr, 10));
        DWORD pid = wcstoul(argv[2], nullptr, 10), actual = 0;
        GetWindowThreadProcessId(window, &actual);
        if (!IsWindow(window) || actual != pid) throw hresult_error(E_INVALIDARG, L"Game window changed");
        handle mapping{OpenFileMappingW(FILE_MAP_WRITE, FALSE, argv[3])};
        handle mutex{OpenMutexW(SYNCHRONIZE | MUTEX_MODIFY_STATE, FALSE, argv[4])};
        handle stop{OpenEventW(SYNCHRONIZE, FALSE, argv[5])};
        handle parent{OpenProcess(SYNCHRONIZE, FALSE, wcstoul(argv[6], nullptr, 10))};
        if (!mapping || !mutex || !stop || !parent) throw_last_error();
        auto memory = static_cast<uint8_t*>(MapViewOfFile(mapping.get(), FILE_MAP_WRITE, 0, 0, sizeof(Header) + frame_capacity));
        if (!memory) throw_last_error();
        struct Unmap { void* p; ~Unmap() { UnmapViewOfFile(p); } } unmap{memory};
        if (!GraphicsCaptureSession::IsSupported()) throw hresult_error(E_FAIL, L"Windows capture is unavailable");
        auto factory = get_activation_factory<GraphicsCaptureItem, IGraphicsCaptureItemInterop>();
        GraphicsCaptureItem item{nullptr};
        check_hresult(factory->CreateForWindow(window, guid_of<GraphicsCaptureItem>(), put_abi(item)));
        com_ptr<ID3D11Device> device;
        com_ptr<ID3D11DeviceContext> context;
        check_hresult(D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr, D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            nullptr, 0, D3D11_SDK_VERSION, device.put(), nullptr, context.put()));
        auto dxgi = device.as<IDXGIDevice>();
        com_ptr<IInspectable> inspectable;
        check_hresult(CreateDirect3D11DeviceFromDXGIDevice(dxgi.get(), inspectable.put()));
        auto runtime_device = inspectable.as<IDirect3DDevice>();
        auto size = item.Size();
        auto pool = Direct3D11CaptureFramePool::CreateFreeThreaded(runtime_device,
            DirectXPixelFormat::B8G8R8A8UIntNormalized, 2, size);
        auto session = pool.CreateCaptureSession(item);
        session.IsCursorCaptureEnabled(false);
        session.StartCapture();
        com_ptr<ID3D11Texture2D> staging;
        UINT previous_w = 0, previous_h = 0;
        uint32_t sequence = 0;
        HANDLE waits[] = {stop.get(), parent.get()};
        while (WaitForMultipleObjects(2, waits, FALSE, 5) == WAIT_TIMEOUT) {
            actual = 0;
            GetWindowThreadProcessId(window, &actual);
            if (!IsWindow(window) || actual != pid) break;
            auto frame = pool.TryGetNextFrame();
            if (!frame) continue;
            auto next_size = frame.ContentSize();
            bool resized = next_size.Width != size.Width || next_size.Height != size.Height;
            if (next_size.Width <= 0 || next_size.Height <= 0) { frame.Close(); continue; }
            size = next_size;
            if (IsIconic(window)) { frame.Close(); continue; }
            auto access = frame.Surface().as<::Windows::Graphics::DirectX::Direct3D11::IDirect3DDxgiInterfaceAccess>();
            com_ptr<ID3D11Texture2D> source;
            check_hresult(access->GetInterface(__uuidof(ID3D11Texture2D), source.put_void()));
            D3D11_TEXTURE2D_DESC desc{};
            source->GetDesc(&desc);
            // WGC's window image uses the extended frame bounds. Publish only
            // the client area, excluding title bar and non-client borders.
            RECT bounds{}, client{};
            check_hresult(DwmGetWindowAttribute(window, DWMWA_EXTENDED_FRAME_BOUNDS, &bounds, sizeof(bounds)));
            if (!GetClientRect(window, &client)) throw_last_error();
            POINT origin{0, 0};
            if (!ClientToScreen(window, &origin)) throw_last_error();
            int x = origin.x - bounds.left, y = origin.y - bounds.top;
            int w = client.right, h = client.bottom;
            if (w > 4096 || h > 4096) throw hresult_error(E_INVALIDARG, L"Resize TagTest to at most 4096 pixels on each side");
            if (x < 0 || y < 0 || w <= 0 || h <= 0 ||
                x + w > size.Width || y + h > size.Height || x + w > int(desc.Width) || y + h > int(desc.Height)) {
                frame.Close();
                if (resized) pool.Recreate(runtime_device, DirectXPixelFormat::B8G8R8A8UIntNormalized, 2, size);
                continue; // Resize/DPI transition; never publish a partial frame.
            }
            if (previous_w != UINT(w) || previous_h != UINT(h)) {
                staging = nullptr;
                D3D11_TEXTURE2D_DESC copy{};
                copy.Width = w; copy.Height = h; copy.MipLevels = copy.ArraySize = 1;
                copy.Format = DXGI_FORMAT_B8G8R8A8_UNORM; copy.SampleDesc.Count = 1;
                copy.Usage = D3D11_USAGE_STAGING; copy.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
                check_hresult(device->CreateTexture2D(&copy, nullptr, staging.put()));
                previous_w = w; previous_h = h;
            }
            D3D11_BOX box{UINT(x), UINT(y), 0, UINT(x+w), UINT(y+h), 1};
            context->CopySubresourceRegion(staging.get(), 0, 0, 0, 0, source.get(), 0, &box);
            frame.Close();
            if (resized) pool.Recreate(runtime_device, DirectXPixelFormat::B8G8R8A8UIntNormalized, 2, size);
            D3D11_MAPPED_SUBRESOURCE mapped{};
            check_hresult(context->Map(staging.get(), 0, D3D11_MAP_READ, 0, &mapped));
            // Latest frame only. Never wait for Blender or accumulate a queue.
            DWORD locked = WaitForSingleObject(mutex.get(), 0);
            if (locked == WAIT_OBJECT_0 || locked == WAIT_ABANDONED) {
                for (int row = 0; row < h; ++row)
                    memcpy(memory + sizeof(Header) + size_t(row)*w*4,
                        static_cast<uint8_t*>(mapped.pData) + size_t(row)*mapped.RowPitch, size_t(w)*4);
                Header header{0x56474e46, 1, ++sequence, uint32_t(w), uint32_t(h), uint32_t(w*h*4)};
                memcpy(memory, &header, sizeof(header));
                ReleaseMutex(mutex.get());
            }
            context->Unmap(staging.get(), 0);
        }
        session.Close();
        pool.Close();
        return 0;
    } catch (hresult_error const& e) {
        fwprintf(stderr, L"Capture failed (0x%08X): %s\n", unsigned(e.code()), e.message().c_str());
    } catch (...) { fputs("Capture failed unexpectedly\n", stderr); }
    return 1;
}
