// Render-thread colour/depth capture for Foundry's verified TagTest builds.
// The games cache COM calls, so detour their entries. Hooks remain installed until
// process exit and capture is dormant without a living reader.
#define NOMINMAX
#include <windows.h>
#include <d3d11.h>
#include <dxgi.h>
#include <wrl/client.h>
#include <vector>
#include <algorithm>
#include <cstdint>
#include <mutex>
#include <map>
#include <chrono>
#include "vendor/minhook/include/MinHook.h"
using Microsoft::WRL::ComPtr;
#include "object_masks.h"
#include "gpu_producer.h"
#include "capture_profile.h"
#include "capture_probe.h"
static const CaptureProfile* profile=nullptr;
static GpuProducer gpuProducer;
constexpr size_t CAPACITY = 4096ull*4096*4;
struct Header {
    uint32_t magic,version,sequence,width,height,format,depth_format,active,owner,status,draws,pad;
    float camera[32];
    uint32_t request_masks,mask_status,object_draws,mask_draws;
    uint8_t reserved[56];
    uint32_t request_loading;
    uint32_t capture_profile;
};
static_assert(sizeof(Header)==256);
static uint8_t* memory=nullptr;
static HANDLE mapping=nullptr, mutex=nullptr;
static UINT width=0,height=0;
static ComPtr<ID3D11Device> device;
static ComPtr<ID3D11DeviceContext> context;
// Each slot owns one complete colour/depth/camera frame. Never map the GPU
// copies just submitted by Present: publish a completed older slot instead.
struct Frame {
    ComPtr<ID3D11Texture2D> colour, depth, masks;
    ComPtr<ID3D11Buffer> camera;
    ComPtr<ID3D11Query> ready;
    UINT width=0,height=0,draws=0,objectDraws=0,maskDraws=0;
    bool maskValid=false,loading=false;
    DXGI_FORMAT colourFormat=DXGI_FORMAT_UNKNOWN,depthFormat=DXGI_FORMAT_UNKNOWN;
    uint64_t order=0;
    bool pending=false;
    int gpuSlot=-1;
};
static Frame frames[3];
static Frame* writing=nullptr;
static UINT sequence=0;
static uint64_t submitted=0;
static double nextCapture=0;
struct MaskSurface {
    ComPtr<ID3D11DepthStencilView> view;
    ComPtr<ID3D11Texture2D> texture;
    ComPtr<ID3D11RenderTargetView> target;
};
static std::map<ID3D11DepthStencilView*,MaskSurface> maskSurfaces;
static ObjectMasks masks;
struct Candidate {
    ComPtr<ID3D11DepthStencilView> view; UINT draws=0; ComPtr<ID3D11Buffer> camera; bool dirty=false;
    MaskSurface* mask=nullptr;bool maskValid=false;UINT objectDraws=0,maskDraws=0;
};
static std::vector<Candidate> candidates;
static ID3D11DepthStencilView* current=nullptr;
static bool enabled=false;
static HANDLE reader=nullptr;
static DWORD readerPid=0;
static std::recursive_mutex lock;
// Verified Reach visibility-object geometry submission. +0xa0 is the full
// object datum (the same value passed to object_get_ultimate_parent).
using ObjectRender=void(__fastcall*)(void*,void*,UINT,UINT,UINT,UINT);
static ObjectRender objectRenderOriginal=nullptr;
static thread_local uint32_t renderedObject=0xffffffff;
static void __fastcall objectRenderHook(void* visibility,void* material,UINT a,UINT b,UINT c,UINT d) {
    uint32_t previous=renderedObject;
    renderedObject=*(uint32_t*)((uint8_t*)visibility+0xa0);
    objectRenderOriginal(visibility,material,a,b,c,d);
    renderedObject=previous;
}
using Present=HRESULT(STDMETHODCALLTYPE*)(IDXGISwapChain*,UINT,UINT);
using Targets=void(STDMETHODCALLTYPE*)(ID3D11DeviceContext*,UINT,ID3D11RenderTargetView*const*,ID3D11DepthStencilView*);
using TargetsUAV=void(STDMETHODCALLTYPE*)(ID3D11DeviceContext*,UINT,ID3D11RenderTargetView*const*,ID3D11DepthStencilView*,UINT,UINT,ID3D11UnorderedAccessView*const*,const UINT*);
using Clear=void(STDMETHODCALLTYPE*)(ID3D11DeviceContext*,ID3D11DepthStencilView*,UINT,FLOAT,UINT8);
using DrawIndexed=void(STDMETHODCALLTYPE*)(ID3D11DeviceContext*,UINT,UINT,INT);
using Draw=void(STDMETHODCALLTYPE*)(ID3D11DeviceContext*,UINT,UINT);
using DrawIndexedInstanced=void(STDMETHODCALLTYPE*)(ID3D11DeviceContext*,UINT,UINT,UINT,INT,UINT);
using DrawInstanced=void(STDMETHODCALLTYPE*)(ID3D11DeviceContext*,UINT,UINT,UINT,UINT);
static Present presentOriginal;
struct Originals {Targets targets;Clear clear;DrawIndexed indexed;Draw draw;DrawIndexedInstanced indexedInstances;DrawInstanced instances;TargetsUAV targetsUAV;};
static std::map<void**,Originals> originals;
static std::map<void*,void*> trampolines;
static void* originalEntry(void* target) {
    auto found=trampolines.find(target);
    return found==trampolines.end() ? target : found->second;
}
static Originals& originalFor(ID3D11DeviceContext* ctx) {
    auto table=*(void***)ctx;
    if(!originals.count(table)) originals[table]={
        (Targets)originalEntry(table[33]),(Clear)originalEntry(table[53]),
        (DrawIndexed)originalEntry(table[12]),(Draw)originalEntry(table[13]),
        (DrawIndexedInstanced)originalEntry(table[20]),(DrawInstanced)originalEntry(table[21]),(TargetsUAV)originalEntry(table[34])};
    return originals.at(table);
}
static void hookContext(ID3D11DeviceContext*);

static double seconds() {
    return std::chrono::duration<double>(std::chrono::steady_clock::now().time_since_epoch()).count();
}
#ifdef FOUNDRY_CAPTURE_PROFILE
// Opt-in development builds only. These cumulative CPU wall times fit the
// reserved transport header; production builds incur no per-draw clock reads.
struct NativeProfile {
    uint32_t request,copies;
    double publish_ms,submit_ms,observe_ms,present_ms,hook_ms,copy_latency_ms;
};
static_assert(sizeof(NativeProfile)<=sizeof(Header::reserved));
struct ProfileScope {
    NativeProfile* p=nullptr;double NativeProfile::*field;double start=0;
    ProfileScope(double NativeProfile::*f):field(f) {
        if(memory) {
            auto candidate=reinterpret_cast<NativeProfile*>(((Header*)memory)->reserved);
            if(candidate->request==0x46505231) {p=candidate;start=seconds();}
        }
    }
    void end() {if(p) {p->*field+=(seconds()-start)*1000;p=nullptr;}}
    ~ProfileScope(){end();}
};
#define PROFILE_SCOPE(name) ProfileScope profileScope(&NativeProfile::name)
#else
#define PROFILE_SCOPE(name)
#endif
static void resetFrames() {
    for(auto& f:frames) {gpuProducer.discard(f.gpuSlot);f=Frame{};}
    writing=nullptr;enabled=false;nextCapture=0;
    candidates.clear();current=nullptr;
    maskSurfaces.clear();
}

static bool connect() {
    if (!memory) {
        wchar_t name[100]; swprintf_s(name,L"Local\\FoundryGameDepth_%lu",GetCurrentProcessId());
        mapping=OpenFileMappingW(FILE_MAP_ALL_ACCESS,FALSE,name);
        if (!mapping) return false;
        memory=(uint8_t*)MapViewOfFile(mapping,FILE_MAP_ALL_ACCESS,0,0,sizeof(Header)+3*CAPACITY);
        wcscat_s(name,L"_mutex"); mutex=OpenMutexW(SYNCHRONIZE|MUTEX_MODIFY_STATE,FALSE,name);
        if (!memory || !mutex) {
            if(memory) UnmapViewOfFile(memory);
            if(mapping) CloseHandle(mapping);
            if(mutex) CloseHandle(mutex);
            memory=nullptr;mapping=mutex=nullptr;return false;
        }
    }
    auto h=(Header*)memory;
    if(h->magic!=0x32444746 || h->version!=7 || h->active!=1) return false;
    if(!profile) profile=captureProfile(h->capture_profile);
    if(!profile || profile->id!=h->capture_profile) return false;
    if(readerPid!=h->owner || !reader) {
        if(reader) CloseHandle(reader);
        readerPid=h->owner;reader=OpenProcess(SYNCHRONIZE,FALSE,readerPid);
    }
    if(!reader || WaitForSingleObject(reader,0)!=WAIT_TIMEOUT) {h->active=0;return false;}
    return true;
}

static bool textureCopy(ID3D11Texture2D* source, ComPtr<ID3D11Texture2D>& output) {
    PROFILE_SCOPE(submit_ms);
    D3D11_TEXTURE2D_DESC d{},old{}; source->GetDesc(&d);
    if(d.SampleDesc.Count!=1 || d.ArraySize!=1) return false;
    if(output) output->GetDesc(&old);
    if(!output || old.Width!=d.Width || old.Height!=d.Height || old.Format!=d.Format) {
        output.Reset(); d.Usage=D3D11_USAGE_STAGING; d.BindFlags=0; d.CPUAccessFlags=D3D11_CPU_ACCESS_READ; d.MiscFlags=0;
        if(FAILED(device->CreateTexture2D(&d,nullptr,&output))) return false;
    }
    context->CopyResource(output.Get(),source); return true;
}

static void snapshot(Candidate& c) {
    if(!writing || !c.dirty || !c.draws || c.draws<writing->draws || !c.camera) return;
    ComPtr<ID3D11Resource> resource; c.view->GetResource(&resource);
    ComPtr<ID3D11Texture2D> texture;
    if(FAILED(resource.As(&texture))) return;
    D3D11_TEXTURE2D_DESC d{};texture->GetDesc(&d);
    if(d.Format!=DXGI_FORMAT_R32_TYPELESS && d.Format!=DXGI_FORMAT_D32_FLOAT &&
       d.Format!=DXGI_FORMAT_R24G8_TYPELESS && d.Format!=DXGI_FORMAT_D24_UNORM_S8_UINT &&
       d.Format!=DXGI_FORMAT_R32G8X24_TYPELESS && d.Format!=DXGI_FORMAT_D32_FLOAT_S8X24_UINT) return;
    if(d.Width!=width || d.Height!=height) return;
    if(writing->gpuSlot>=0) {
        if(!gpuProducer.depth(writing->gpuSlot,device.Get(),context.Get(),texture.Get())) {
            gpuProducer.fail(writing->gpuSlot);writing->gpuSlot=-1;writing->draws=0;return;
        }
    } else if(!textureCopy(texture.Get(),writing->depth)) return;
    D3D11_BUFFER_DESC desc{}; c.camera->GetDesc(&desc);
    if(!writing->camera) {
        desc.Usage=D3D11_USAGE_STAGING;desc.BindFlags=0;desc.CPUAccessFlags=D3D11_CPU_ACCESS_READ;desc.MiscFlags=0;
        if(FAILED(device->CreateBuffer(&desc,nullptr,&writing->camera))) return;
    }
    context->CopyResource(writing->camera.Get(),c.camera.Get());
    writing->depthFormat=d.Format;writing->draws=c.draws;c.dirty=false;
    writing->maskValid=c.maskValid && c.mask && textureCopy(c.mask->texture.Get(),writing->masks);
    writing->objectDraws=c.objectDraws;writing->maskDraws=c.maskDraws;
}

static void publish() {
    PROFILE_SCOPE(publish_ms);
    Frame* newest=nullptr;
    for(auto& f:frames) if(f.pending) {
        BOOL done=FALSE;
        if(context->GetData(f.ready.Get(),&done,sizeof(done),D3D11_ASYNC_GETDATA_DONOTFLUSH)==S_OK && done) {
            if(!newest || f.order>newest->order) newest=&f;
        }
    }
    if(!newest) return;
    auto& f=*newest;
    if(f.gpuSlot>=0) {
        D3D11_MAPPED_SUBRESOURCE camera{};
        if(FAILED(context->Map(f.camera.Get(),0,D3D11_MAP_READ,D3D11_MAP_FLAG_DO_NOT_WAIT,&camera))) return;
        float normalized[32];captureCamera(*profile,camera.pData,normalized);
        gpuProducer.publish(f.gpuSlot,f.width,f.height,f.colourFormat,f.draws,normalized);
        context->Unmap(f.camera.Get(),0);f.gpuSlot=-1;
        for(auto& old:frames) if(old.pending && old.order<=f.order) {
            gpuProducer.discard(old.gpuSlot);old.gpuSlot=-1;old.pending=false;
        }
        return;
    }
    D3D11_MAPPED_SUBRESOURCE rgb{},z{},cam{},ids{};
    if(FAILED(context->Map(f.colour.Get(),0,D3D11_MAP_READ,D3D11_MAP_FLAG_DO_NOT_WAIT,&rgb))) return;
    if(f.loading) {
        DWORD result=WaitForSingleObject(mutex,0);
        if(result==WAIT_OBJECT_0 || result==WAIT_ABANDONED) {
            auto h=(Header*)memory;
            if(h->active==1 && h->owner==readerPid && h->request_loading && f.width==width && f.height==height) {
                for(UINT row=0;row<f.height;++row)
                    memcpy(memory+256+size_t(row)*f.width*4,(uint8_t*)rgb.pData+size_t(row)*rgb.RowPitch,f.width*4);
                h->width=f.width;h->height=f.height;h->format=f.colourFormat;h->depth_format=0;
                memset(h->camera,0,sizeof(h->camera));h->draws=0;
                h->mask_status=h->object_draws=h->mask_draws=0;
                h->status=1;h->sequence=++sequence;
            }
            ReleaseMutex(mutex);
        }
    } else if(SUCCEEDED(context->Map(f.depth.Get(),0,D3D11_MAP_READ,D3D11_MAP_FLAG_DO_NOT_WAIT,&z))) {
        if(SUCCEEDED(context->Map(f.camera.Get(),0,D3D11_MAP_READ,D3D11_MAP_FLAG_DO_NOT_WAIT,&cam))) {
            bool maskReady=f.maskValid && SUCCEEDED(context->Map(f.masks.Get(),0,D3D11_MAP_READ,D3D11_MAP_FLAG_DO_NOT_WAIT,&ids));
            DWORD result=WaitForSingleObject(mutex,0);
            if(result==WAIT_OBJECT_0 || result==WAIT_ABANDONED) {
                auto h=(Header*)memory;
                if(h->active==1 && h->owner==readerPid && f.width==width && f.height==height) {
                    for(UINT row=0;row<f.height;++row) {
                        memcpy(memory+256+size_t(row)*f.width*4,(uint8_t*)rgb.pData+size_t(row)*rgb.RowPitch,f.width*4);
                        auto destination=memory+256+CAPACITY+size_t(row)*f.width*4;
                        auto source=(uint8_t*)z.pData+size_t(row)*z.RowPitch;
                        if(f.depthFormat==DXGI_FORMAT_R32G8X24_TYPELESS || f.depthFormat==DXGI_FORMAT_D32_FLOAT_S8X24_UINT)
                            for(UINT x=0;x<f.width;++x) memcpy(destination+x*4,source+x*8,4);
                        else memcpy(destination,source,f.width*4);
                        if(maskReady) memcpy(memory+256+2*CAPACITY+size_t(row)*f.width*4,
                            (uint8_t*)ids.pData+size_t(row)*ids.RowPitch,f.width*4);
                    }
                    h->width=f.width;h->height=f.height;h->format=f.colourFormat;h->depth_format=f.depthFormat;
                    captureCamera(*profile,cam.pData,h->camera);h->draws=f.draws;h->status=1;h->sequence=++sequence;
                    h->mask_status=maskReady ? 1 : 0;h->object_draws=f.objectDraws;h->mask_draws=f.maskDraws;
#ifdef FOUNDRY_CAPTURE_PROFILE
                    auto p=reinterpret_cast<NativeProfile*>(h->reserved);
                    if(p->request==0x46505231) ++p->copies;
#endif
                }
                ReleaseMutex(mutex);
            }
            if(maskReady) context->Unmap(f.masks.Get(),0);
            context->Unmap(f.camera.Get(),0);
        }
        context->Unmap(f.depth.Get(),0);
    }
    context->Unmap(f.colour.Get(),0);
    // The newest completed query also fences all older copies on this context.
    // Drop them instead of letting a slow reader accumulate latency.
    for(auto& old:frames) if(old.pending && old.order<=f.order) {
        gpuProducer.discard(old.gpuSlot);old.gpuSlot=-1;old.pending=false;
    }
}

static Candidate* observe(ID3D11DeviceContext* ctx) {
    PROFILE_SCOPE(observe_ms);
    if(!enabled || ctx!=context.Get() || !current) return nullptr;
    ComPtr<ID3D11DepthStencilState> state;UINT reference=0;
    ctx->OMGetDepthStencilState(&state,&reference);
    if(state) {
        D3D11_DEPTH_STENCIL_DESC desc{};state->GetDesc(&desc);
        if(!desc.DepthEnable || desc.DepthWriteMask!=D3D11_DEPTH_WRITE_MASK_ALL) return nullptr;
    }
    auto found=std::find_if(candidates.begin(),candidates.end(),[](auto& c){return c.view.Get()==current;});
    if(found==candidates.end()) return nullptr;
    ++found->draws;
    if(renderedObject!=0xffffffff) ++found->objectDraws;
    found->dirty=true;
    // Match the verified engine's view buffer, retaining its contents before
    // the pass changes. Normalize the view basis when publishing either transport.
    ID3D11Buffer* buffers[14]{};ctx->VSGetConstantBuffers(0,14,buffers);
    for(UINT slot=0;slot<14;++slot) if(auto b=buffers[slot]) {
        D3D11_BUFFER_DESC desc{};b->GetDesc(&desc);
        if(desc.ByteWidth==profile->cameraBytes && (profile->cameraSlot<0 || slot==UINT(profile->cameraSlot))) {
            if(profile->packedRegisters) {
                // H2 reuses one full register bank for world geometry and HUD.
                // Retain the world view at an opaque draw, before the
                // later passes can overwrite those same constants.
                if(!found->camera) {
                    desc.Usage=D3D11_USAGE_DEFAULT;desc.CPUAccessFlags=desc.BindFlags=desc.MiscFlags=0;
                    device->CreateBuffer(&desc,nullptr,&found->camera);
                }
                if(found->camera) ctx->CopyResource(found->camera.Get(),b);
            } else found->camera=b;
        }
#ifdef FOUNDRY_CAPTURE_PROBE
        probeConstants(ctx,b,slot);
#endif
        b->Release();
    }
    return &*found;
}

static MaskSurface* maskSurface(ID3D11DepthStencilView* view) {
    auto found=maskSurfaces.find(view);
    if(found!=maskSurfaces.end()) return &found->second;
    if(maskSurfaces.size()>=8 || !masks.initialize(device.Get())) return nullptr;
    MaskSurface next;next.view=view;
    D3D11_TEXTURE2D_DESC d{};d.Width=width;d.Height=height;d.MipLevels=d.ArraySize=d.SampleDesc.Count=1;
    d.Format=DXGI_FORMAT_R32_UINT;d.Usage=D3D11_USAGE_DEFAULT;d.BindFlags=D3D11_BIND_RENDER_TARGET;
    if(FAILED(device->CreateTexture2D(&d,nullptr,&next.texture)) ||
       FAILED(device->CreateRenderTargetView(next.texture.Get(),nullptr,&next.target))) return nullptr;
    return &maskSurfaces.emplace(view,std::move(next)).first->second;
}

static void trackTargets(ID3D11DeviceContext* ctx,ID3D11DepthStencilView* ds) {
    if(enabled && ctx==context.Get()) {
        // Copy constants/depth while they still describe the old world pass.
        for(auto& c:candidates) if(c.view.Get()==current) snapshot(c);
        current=nullptr;
        if(ds) {
            ComPtr<ID3D11Resource> r;ds->GetResource(&r);ComPtr<ID3D11Texture2D> t;
            if(SUCCEEDED(r.As(&t))) {
                D3D11_TEXTURE2D_DESC d{};t->GetDesc(&d);
                if(d.Width==width && d.Height==height && d.SampleDesc.Count==1) {
                    current=ds;
                    if(std::none_of(candidates.begin(),candidates.end(),[ds](auto& c){return c.view.Get()==ds;})) {
                        Candidate next;next.view=ds;
                        if(objectRenderOriginal && ((Header*)memory)->request_masks) {
                            next.mask=maskSurface(ds);next.maskValid=next.mask!=nullptr;
                            if(next.mask) {const FLOAT zero[4]{};ctx->ClearRenderTargetView(next.mask->target.Get(),zero);}
                        }
                        candidates.push_back(std::move(next));
                    }
                }
            }
        }
    }
}
static void STDMETHODCALLTYPE targetsHook(ID3D11DeviceContext* ctx,UINT n,ID3D11RenderTargetView*const* rt,ID3D11DepthStencilView* ds) {
    std::lock_guard<std::recursive_mutex> guard(lock);trackTargets(ctx,ds);
    originalFor(ctx).targets(ctx,n,rt,ds);
}
static void STDMETHODCALLTYPE targetsUAVHook(ID3D11DeviceContext* ctx,UINT n,ID3D11RenderTargetView*const* rt,ID3D11DepthStencilView* ds,UINT start,UINT count,ID3D11UnorderedAccessView*const* uav,const UINT* counts) {
    std::lock_guard<std::recursive_mutex> guard(lock);
    if(n!=D3D11_KEEP_RENDER_TARGETS_AND_DEPTH_STENCIL) trackTargets(ctx,ds);
    originalFor(ctx).targetsUAV(ctx,n,rt,ds,start,count,uav,counts);
}
static void STDMETHODCALLTYPE clearHook(ID3D11DeviceContext* ctx,ID3D11DepthStencilView* ds,UINT flags,FLOAT depth,UINT8 stencil) {
    std::lock_guard<std::recursive_mutex> guard(lock);
    if(enabled && ctx==context.Get() && (flags&D3D11_CLEAR_DEPTH))
        for(auto& c:candidates) if(c.view.Get()==ds) {
            snapshot(c);c.draws=c.objectDraws=c.maskDraws=0;
            if(c.mask) {const FLOAT zero[4]{};ctx->ClearRenderTargetView(c.mask->target.Get(),zero);}
        }
    originalFor(ctx).clear(ctx,ds,flags,depth,stencil);
}
template<class Draw> static void captureDraw(ID3D11DeviceContext* ctx,Draw draw) {
    std::lock_guard<std::recursive_mutex> guard(lock);
    auto c=observe(ctx);draw();
    if(c && c->maskValid) {
        c->maskValid=masks.replay(ctx,c->mask->target.Get(),c->view.Get(),renderedObject,originalFor(ctx).targets,draw);
        if(c->maskValid) ++c->maskDraws;
    }
}
static void STDMETHODCALLTYPE indexedHook(ID3D11DeviceContext* c,UINT n,UINT s,INT b){captureDraw(c,[&]{originalFor(c).indexed(c,n,s,b);});}
static void STDMETHODCALLTYPE drawHook(ID3D11DeviceContext* c,UINT n,UINT s){captureDraw(c,[&]{originalFor(c).draw(c,n,s);});}
static void STDMETHODCALLTYPE indexedInstancesHook(ID3D11DeviceContext* c,UINT a,UINT b,UINT d,INT e,UINT f){captureDraw(c,[&]{originalFor(c).indexedInstances(c,a,b,d,e,f);});}
static void STDMETHODCALLTYPE instancesHook(ID3D11DeviceContext* c,UINT a,UINT b,UINT d,UINT e){captureDraw(c,[&]{originalFor(c).instances(c,a,b,d,e);});}

static HRESULT STDMETHODCALLTYPE presentHook(IDXGISwapChain* swap,UINT interval,UINT flags) {
#ifdef FOUNDRY_CAPTURE_PROFILE
    ProfileScope profileHook(&NativeProfile::hook_ms);
#endif
    {
        std::lock_guard<std::recursive_mutex> guard(lock);
        if(!(flags&DXGI_PRESENT_TEST) && connect()) {
            if(((Header*)memory)->sequence==0 && sequence!=0) {
                resetFrames();sequence=0; // A new reader session, possibly in the same Blender process.
            }
            ((Header*)memory)->pad++;
            ((Header*)memory)->status=2;
            DXGI_SWAP_CHAIN_DESC sd{}; swap->GetDesc(&sd);
            DWORD owner=0;GetWindowThreadProcessId(sd.OutputWindow,&owner);
            if(owner==GetCurrentProcessId()) {
                ComPtr<ID3D11Device> next;
                swap->GetDevice(IID_PPV_ARGS(&next));
                if(next && (!device || next.Get()==device.Get())) {
                    if(!device) {
                        device=next;device->GetImmediateContext(&context);hookContext(context.Get());
                    }
                    ComPtr<ID3D11Texture2D> colour;swap->GetBuffer(0,IID_PPV_ARGS(&colour));
                    D3D11_TEXTURE2D_DESC desc{};if(colour) colour->GetDesc(&desc);
                    if(desc.Width<=4096 && desc.Height<=4096 && desc.Width>0 && desc.Height>0 &&
                       (desc.Format==DXGI_FORMAT_R8G8B8A8_UNORM || desc.Format==DXGI_FORMAT_R8G8B8A8_UNORM_SRGB ||
                        desc.Format==DXGI_FORMAT_B8G8R8A8_UNORM || desc.Format==DXGI_FORMAT_B8G8R8A8_UNORM_SRGB)) {
                        if(desc.Width!=width || desc.Height!=height) resetFrames();
                        for(auto& c:candidates) snapshot(c);
                        width=desc.Width;height=desc.Height;
                        // Consume last frame before submitting this one. Map never waits.
                        publish();
                        bool copied=false;
                        if(writing && writing->loading) {
                            copied=textureCopy(colour.Get(),writing->colour);
                        } else if(writing && writing->draws && writing->camera) {
                            copied=writing->gpuSlot>=0
                                ? gpuProducer.colour(writing->gpuSlot,device.Get(),context.Get(),colour.Get())
                                : writing->depth && textureCopy(colour.Get(),writing->colour);
                            if(!copied && writing->gpuSlot>=0) gpuProducer.fail(writing->gpuSlot);
                        }
                        if(copied) {
                            if(!writing->ready) {
                                D3D11_QUERY_DESC q{D3D11_QUERY_EVENT,0};
                                device->CreateQuery(&q,&writing->ready);
                            }
                            if(writing->ready) {
                                writing->width=width;writing->height=height;writing->colourFormat=desc.Format;
                                writing->order=++submitted;writing->pending=true;
                                context->End(writing->ready.Get());
                            }
                        }
                        if(writing && !writing->pending) {gpuProducer.discard(writing->gpuSlot);writing->gpuSlot=-1;}
                        writing=nullptr;enabled=false;
                        double now=seconds();
                        if(now>=nextCapture) {
                            bool loading=((Header*)memory)->request_loading!=0;
                            bool shared=!loading && gpuProducer.active(readerPid,device.Get()) && !((Header*)memory)->request_masks;
                            for(auto& f:frames) if(!f.pending) {
                                f.gpuSlot=shared ? gpuProducer.claim():-1;
                                if(shared && f.gpuSlot<0) break;
                                writing=&f;f.draws=0;f.maskValid=false;f.loading=loading;break;
                            }
                            if(writing) {
                                enabled=!loading;
                                nextCapture=std::max(nextCapture+1.0/60.0,now);
                            }
                        }
                    }
                }
            }
        } else {resetFrames();}
        current=nullptr;candidates.clear();
    }
#ifdef FOUNDRY_CAPTURE_PROFILE
    profileHook.end();
    PROFILE_SCOPE(present_ms);
#endif
    HRESULT result=presentOriginal(swap,interval,flags);
    return result;
}

template<class T> static bool hook(void* object,size_t slot,T replacement,T& original) {
    auto target=(*(void***)object)[slot];
    if(trampolines.count(target)) {original=(T)trampolines.at(target);return true;}
    void* trampoline=nullptr;
    if(MH_CreateHook(target,(void*)replacement,&trampoline)!=MH_OK) return false;
    trampolines[target]=trampoline;original=(T)trampoline;
    return MH_QueueEnableHook(target)==MH_OK;
}
static DWORD WINAPI install(void*) {
    if(MH_Initialize()!=MH_OK) return 0;
    if(connect()) ((Header*)memory)->status=10;
    auto entry=(uint8_t*)GetModuleHandleW(nullptr)+(profile ? profile->objectRender:0);
    const uint8_t expected[]={0x40,0x53,0x55,0x56,0x57,0x41,0x56,0x48,0x81,0xec,0x80,0x02,0x00,0x00};
    if(profile && profile->objectRender && memcmp(entry,expected,sizeof(expected))==0 &&
       MH_CreateHook(entry,(void*)objectRenderHook,(void**)&objectRenderOriginal)==MH_OK)
        MH_QueueEnableHook(entry);
    // Keep hook code valid even when the caller disconnects. No unloading races.
    HMODULE pinned;GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS|GET_MODULE_HANDLE_EX_FLAG_PIN,(LPCWSTR)&install,&pinned);
    WNDCLASSW wc{};wc.lpfnWndProc=DefWindowProcW;wc.hInstance=pinned;wc.lpszClassName=L"FoundryDepthBootstrap";
    RegisterClassW(&wc);HWND w=CreateWindowW(wc.lpszClassName,L"",WS_POPUP,0,0,8,8,nullptr,nullptr,pinned,nullptr);
    DXGI_SWAP_CHAIN_DESC d{};d.BufferCount=1;d.BufferDesc.Width=d.BufferDesc.Height=8;d.BufferDesc.Format=DXGI_FORMAT_R8G8B8A8_UNORM;
    d.BufferUsage=DXGI_USAGE_RENDER_TARGET_OUTPUT;d.OutputWindow=w;d.SampleDesc.Count=1;d.Windowed=TRUE;d.SwapEffect=DXGI_SWAP_EFFECT_DISCARD;
    ComPtr<IDXGISwapChain> s;ComPtr<ID3D11Device> dev;ComPtr<ID3D11DeviceContext> ctx;
    if(SUCCEEDED(D3D11CreateDeviceAndSwapChain(nullptr,D3D_DRIVER_TYPE_HARDWARE,nullptr,0,nullptr,0,D3D11_SDK_VERSION,&d,&s,&dev,nullptr,&ctx))) {
        if(memory) ((Header*)memory)->status=11;
        hook(s.Get(),8,(Present)presentHook,presentOriginal);
        MH_ApplyQueued();
    }
    s.Reset();ctx.Reset();dev.Reset();DestroyWindow(w);UnregisterClassW(wc.lpszClassName,pinned);
    return 0;
}
static void hookContext(ID3D11DeviceContext* ctx) {
    auto table=*(void***)ctx;
    if(originals.count(table)) return;
    auto& o=originals[table];
    hook(ctx,33,(Targets)targetsHook,o.targets);
    hook(ctx,34,(TargetsUAV)targetsUAVHook,o.targetsUAV);
    hook(ctx,53,(Clear)clearHook,o.clear);
    hook(ctx,12,(DrawIndexed)indexedHook,o.indexed);
    hook(ctx,13,(Draw)drawHook,o.draw);
    hook(ctx,20,(DrawIndexedInstanced)indexedInstancesHook,o.indexedInstances);
    hook(ctx,21,(DrawInstanced)instancesHook,o.instances);
    MH_ApplyQueued();
}
BOOL WINAPI DllMain(HINSTANCE module,DWORD reason,LPVOID) {
    if(reason==DLL_PROCESS_ATTACH) {DisableThreadLibraryCalls(module);HANDLE t=CreateThread(nullptr,0,install,nullptr,0,nullptr);if(t)CloseHandle(t);}
    return TRUE;
}
