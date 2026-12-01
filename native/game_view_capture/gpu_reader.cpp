// Direct3D shared textures -> Blender-owned OpenGL textures, without CPU pixels.
// No Blender internals or private object layouts are used. The caller binds a
// public GPUFrameBuffer containing the two destination textures before copy().
#define NOMINMAX
#include <windows.h>
#include <d3d11.h>
#include <dxgi.h>
#include <GL/gl.h>
#include <wrl/client.h>
#include <stdexcept>
#include <string>
#include "gpu_transport.h"
using Microsoft::WRL::ComPtr;
static thread_local std::string error;
static void check(HRESULT hr) {if(FAILED(hr)) throw std::runtime_error("Direct3D shared texture failed: "+std::to_string((unsigned)hr));}
template<class T> static T proc(const char* name) {
    auto p=wglGetProcAddress(name);
    if(!p || (uintptr_t)p<=3 || (intptr_t)p==-1) throw std::runtime_error(std::string("OpenGL driver lacks ")+name);
    return reinterpret_cast<T>(p);
}
struct Reader {
    HANDLE mapping=nullptr;GpuTransport* data=nullptr;
    int held=-1;uint32_t sequence=0;DWORD owner=GetCurrentProcessId();
    ComPtr<ID3D11Device> device;
    struct Slot {uint64_t handles[2]{};ComPtr<ID3D11Texture2D> textures[2];} slots[3];
    ~Reader() {
        release();
        if(data) UnmapViewOfFile(data);
        if(mapping) CloseHandle(mapping);
    }
    void release() {if(held>=0) {InterlockedExchange(&data->slots[held].state,0);held=-1;}}
    void initialize() {
        if(device) return;
        ComPtr<IDXGIFactory1> factory;check(CreateDXGIFactory1(IID_PPV_ARGS(&factory)));
        ComPtr<IDXGIAdapter1> selected;
        for(UINT i=0;;++i) {
            ComPtr<IDXGIAdapter1> candidate;if(factory->EnumAdapters1(i,&candidate)==DXGI_ERROR_NOT_FOUND) break;
            DXGI_ADAPTER_DESC1 d{};check(candidate->GetDesc1(&d));
            if(d.AdapterLuid.HighPart==data->adapter.HighPart && d.AdapterLuid.LowPart==data->adapter.LowPart) {selected=candidate;break;}
        }
        if(!selected) throw std::runtime_error("The game GPU is not available to Blender");
        check(D3D11CreateDevice(selected.Get(),D3D_DRIVER_TYPE_UNKNOWN,nullptr,D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            nullptr,0,D3D11_SDK_VERSION,&device,nullptr,nullptr));
    }
    int latest(GpuSlot* out) {
        if(data->magic!=GPU_MAGIC || data->version!=GPU_VERSION || data->owner!=owner || data->active!=1 || data->status<0)
            throw std::runtime_error("Shared game frames are unavailable");
        int best=-1;
        for(int i=0;i<3;++i) {
            auto& s=data->slots[i];
            if(InterlockedCompareExchange(&s.state,3,2)!=2) continue;
            if(s.sequence>sequence && (best<0 || s.sequence>data->slots[best].sequence)) {
                if(best>=0) InterlockedExchange(&data->slots[best].state,0);
                best=i;
            } else InterlockedExchange(&s.state,0);
        }
        if(best<0) return 0;
        release();held=best;
        memcpy(out,&data->slots[best],sizeof(*out));sequence=out->sequence;return 1;
    }
    void copy() {
        if(held<0) throw std::runtime_error("No shared frame is held");
        if(!wglGetCurrentContext()) throw std::runtime_error("Direct GPU sharing requires Blender's OpenGL backend");
        auto open=proc<HANDLE(WINAPI*)(void*)>("wglDXOpenDeviceNV");
        auto close=proc<BOOL(WINAPI*)(HANDLE)>("wglDXCloseDeviceNV");
        auto reg=proc<HANDLE(WINAPI*)(HANDLE,void*,GLuint,GLenum,GLenum)>("wglDXRegisterObjectNV");
        auto unreg=proc<BOOL(WINAPI*)(HANDLE,HANDLE)>("wglDXUnregisterObjectNV");
        auto lock=proc<BOOL(WINAPI*)(HANDLE,GLint,HANDLE*)>("wglDXLockObjectsNV");
        auto unlock=proc<BOOL(WINAPI*)(HANDLE,GLint,HANDLE*)>("wglDXUnlockObjectsNV");
        auto attachment=proc<void(APIENTRY*)(GLenum,GLenum,GLenum,GLint*)>("glGetFramebufferAttachmentParameteriv");
        auto copyImage=proc<void(APIENTRY*)(GLuint,GLenum,GLint,GLint,GLint,GLint,
            GLuint,GLenum,GLint,GLint,GLint,GLint,GLsizei,GLsizei,GLsizei)>("glCopyImageSubData");
        GLint destinations[2]{};
        for(int i=0;i<2;++i) attachment(0x8CA9,0x8CE0+i,0x8CD1,&destinations[i]);
        if(!destinations[0] || !destinations[1]) throw std::runtime_error("Bind the colour/depth transfer framebuffer first");
        initialize();auto& meta=data->slots[held];auto& cache=slots[held];
        uint64_t handles[]={meta.colour_handle,meta.depth_handle};
        for(int i=0;i<2;++i) if(cache.handles[i]!=handles[i]) {
            cache.textures[i].Reset();
            check(device->OpenSharedResource((HANDLE)(uintptr_t)handles[i],IID_PPV_ARGS(&cache.textures[i])));
            cache.handles[i]=handles[i];
        }
        HANDLE interop=open(device.Get());
        if(!interop) throw std::runtime_error("The OpenGL driver cannot share this Direct3D device");
        GLuint textures[2]{};HANDLE objects[2]{};bool locked=false;
        auto cleanup=[&] {
            if(locked) {glFlush();unlock(interop,2,objects);}
            for(auto object:objects) if(object) unreg(interop,object);
            glDeleteTextures(2,textures);close(interop);
        };
        try {
            glGenTextures(2,textures);
            for(int i=0;i<2;++i) {
                objects[i]=reg(interop,cache.textures[i].Get(),textures[i],GL_TEXTURE_2D,0); // WGL_ACCESS_READ_ONLY_NV
                if(!objects[i]) throw std::runtime_error("The OpenGL driver cannot import the shared textures");
            }
            if(!lock(interop,2,objects)) throw std::runtime_error("The shared GPU frame could not be locked");
            locked=true;
            for(int i=0;i<2;++i) copyImage(textures[i],GL_TEXTURE_2D,0,0,0,0,
                (GLuint)destinations[i],GL_TEXTURE_2D,0,0,0,0,meta.width,meta.height,1);
            if(glGetError()!=GL_NO_ERROR) throw std::runtime_error("The shared GPU copy failed");
            glFlush();
            if(!unlock(interop,2,objects)) throw std::runtime_error("The shared GPU frame could not be released");
            locked=false;
        } catch(...) {cleanup();throw;}
        cleanup();release();
    }
};
extern "C" {
__declspec(dllexport) const char* foundry_gpu_error() {return error.c_str();}
__declspec(dllexport) void* foundry_gpu_open(DWORD pid) {
    auto reader=new Reader;
    try {
        wchar_t name[100];gpuMappingName(name,pid);
        reader->mapping=OpenFileMappingW(FILE_MAP_ALL_ACCESS,FALSE,name);
        if(!reader->mapping) throw std::runtime_error("Shared game transport is unavailable");
        reader->data=(GpuTransport*)MapViewOfFile(reader->mapping,FILE_MAP_ALL_ACCESS,0,0,sizeof(GpuTransport));
        if(!reader->data) throw std::runtime_error("Shared game transport could not be mapped");
        reader->sequence=reader->data->sequence;
        return reader;
    } catch(const std::exception& e) {error=e.what();delete reader;return nullptr;}
}
__declspec(dllexport) int foundry_gpu_latest(void* value,GpuSlot* out) {
    try {return ((Reader*)value)->latest(out);} catch(const std::exception& e) {error=e.what();return -1;}
}
__declspec(dllexport) int foundry_gpu_copy(void* value) {
    try {((Reader*)value)->copy();return 1;} catch(const std::exception& e) {error=e.what();return 0;}
}
__declspec(dllexport) void foundry_gpu_close(void* value) {delete (Reader*)value;}
}
