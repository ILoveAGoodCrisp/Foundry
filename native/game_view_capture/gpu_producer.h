#pragma once
#include <d3dcompiler.h>
#include <initializer_list>
#include "gpu_transport.h"

// All calls run on the game's immediate-context thread, under the capture lock.
// Colour and depth stay on the GPU; only camera constants cross through RAM.
class GpuProducer {
    struct Surface {
        ComPtr<ID3D11Texture2D> colour,depth,depthInput;
        ComPtr<ID3D11ShaderResourceView> input;
        ComPtr<ID3D11UnorderedAccessView> output;
        uint64_t colourHandle=0,depthHandle=0;
    } surfaces[3];
    ComPtr<ID3D11ComputeShader> shader;
    HANDLE mapping=nullptr;
    GpuTransport* transport=nullptr;
    DWORD owner=0;
    uint32_t sequence=0;
    static bool sharedTexture(ID3D11Device* dev,UINT w,UINT h,DXGI_FORMAT format,
                              UINT bind,ComPtr<ID3D11Texture2D>& texture,uint64_t& handle) {
        D3D11_TEXTURE2D_DESC d{};
        d.Width=w;d.Height=h;d.MipLevels=d.ArraySize=d.SampleDesc.Count=1;
        d.Format=format;d.Usage=D3D11_USAGE_DEFAULT;d.BindFlags=bind;
        d.MiscFlags=D3D11_RESOURCE_MISC_SHARED;
        if(FAILED(dev->CreateTexture2D(&d,nullptr,&texture))) return false;
        ComPtr<IDXGIResource> resource;HANDLE shared=nullptr;
        if(FAILED(texture.As(&resource)) || FAILED(resource->GetSharedHandle(&shared))) return false;
        handle=(uint64_t)(uintptr_t)shared;return true;
    }
 public:
    void close() {
        for(auto& s:surfaces) s=Surface{};
        shader.Reset();
        if(transport) UnmapViewOfFile(transport);
        if(mapping) CloseHandle(mapping);
        transport=nullptr;mapping=nullptr;owner=0;sequence=0;
    }
    bool active(DWORD reader,ID3D11Device* dev) {
        if(!transport) {
            wchar_t name[100];gpuMappingName(name,GetCurrentProcessId());
            mapping=OpenFileMappingW(FILE_MAP_ALL_ACCESS,FALSE,name);
            if(!mapping) return false;
            transport=(GpuTransport*)MapViewOfFile(mapping,FILE_MAP_ALL_ACCESS,0,0,sizeof(GpuTransport));
            if(!transport) {CloseHandle(mapping);mapping=nullptr;return false;}
        }
        if(transport->magic!=GPU_MAGIC || transport->version!=GPU_VERSION ||
           transport->active!=1 || transport->owner!=reader || transport->status<0) return false;
        if(owner!=reader) {owner=reader;sequence=transport->sequence;}
        ComPtr<IDXGIDevice> dxgi;ComPtr<IDXGIAdapter> adapter;DXGI_ADAPTER_DESC desc{};
        if(FAILED(dev->QueryInterface(IID_PPV_ARGS(&dxgi))) || FAILED(dxgi->GetAdapter(&adapter)) ||
           FAILED(adapter->GetDesc(&desc))) return false;
        transport->adapter=desc.AdapterLuid;
        return true;
    }
    int claim() {
        if(!transport || transport->active!=1 || transport->status<0) return -1;
        for(int state:{0,2}) for(int i=0;i<3;++i)
            if(InterlockedCompareExchange(&transport->slots[i].state,1,state)==state) return i;
        return -1;
    }
    void discard(int slot) {
        if(transport && slot>=0) InterlockedCompareExchange(&transport->slots[slot].state,0,1);
    }
    void fail(int slot) {discard(slot);if(transport) InterlockedExchange(&transport->status,-1);}
    bool depth(int slot,ID3D11Device* dev,ID3D11DeviceContext* ctx,ID3D11Texture2D* source) {
        auto& s=surfaces[slot];auto& meta=transport->slots[slot];
        D3D11_TEXTURE2D_DESC d{},old{};source->GetDesc(&d);
        DXGI_FORMAT sample=DXGI_FORMAT_UNKNOWN,storage=DXGI_FORMAT_UNKNOWN;
        switch(d.Format) {
            case DXGI_FORMAT_R32_TYPELESS:case DXGI_FORMAT_D32_FLOAT:
                storage=DXGI_FORMAT_R32_TYPELESS;sample=DXGI_FORMAT_R32_FLOAT;break;
            case DXGI_FORMAT_R24G8_TYPELESS:case DXGI_FORMAT_D24_UNORM_S8_UINT:
                storage=DXGI_FORMAT_R24G8_TYPELESS;sample=DXGI_FORMAT_R24_UNORM_X8_TYPELESS;break;
            case DXGI_FORMAT_R32G8X24_TYPELESS:case DXGI_FORMAT_D32_FLOAT_S8X24_UINT:
                storage=DXGI_FORMAT_R32G8X24_TYPELESS;sample=DXGI_FORMAT_R32_FLOAT_X8X24_TYPELESS;break;
            default:return false;
        }
        if(s.depthInput) s.depthInput->GetDesc(&old);
        if(!s.depthInput || d.Width!=old.Width || d.Height!=old.Height || storage!=old.Format) {
            s=Surface{};
            if(!sharedTexture(dev,d.Width,d.Height,DXGI_FORMAT_R32_FLOAT,
                D3D11_BIND_SHADER_RESOURCE|D3D11_BIND_UNORDERED_ACCESS,s.depth,s.depthHandle)) return false;
            if(FAILED(dev->CreateUnorderedAccessView(s.depth.Get(),nullptr,&s.output))) return false;
            d.Format=storage;d.Usage=D3D11_USAGE_DEFAULT;d.CPUAccessFlags=d.MiscFlags=0;
            d.BindFlags=D3D11_BIND_SHADER_RESOURCE;
            if(FAILED(dev->CreateTexture2D(&d,nullptr,&s.depthInput))) return false;
            D3D11_SHADER_RESOURCE_VIEW_DESC view{};view.Format=sample;
            view.ViewDimension=D3D11_SRV_DIMENSION_TEXTURE2D;view.Texture2D.MipLevels=1;
            if(FAILED(dev->CreateShaderResourceView(s.depthInput.Get(),&view,&s.input))) return false;
        }
        meta.depth_handle=s.depthHandle;
        if(!shader) {
            const char code[]="Texture2D<float> z:register(t0);RWTexture2D<float> result:register(u0);"
                "[numthreads(8,8,1)]void main(uint3 p:SV_DispatchThreadID){uint w,h;result.GetDimensions(w,h);"
                "if(p.x<w&&p.y<h)result[p.xy]=z.Load(int3(p.xy,0));}";
            ComPtr<ID3DBlob> blob;
            if(FAILED(D3DCompile(code,sizeof(code),nullptr,nullptr,nullptr,"main","cs_5_0",D3DCOMPILE_OPTIMIZATION_LEVEL3,0,&blob,nullptr)) ||
               FAILED(dev->CreateComputeShader(blob->GetBufferPointer(),blob->GetBufferSize(),nullptr,&shader))) return false;
        }
        ctx->CopyResource(s.depthInput.Get(),source);
        ComPtr<ID3D11ComputeShader> previous;ComPtr<ID3D11ShaderResourceView> input;
        ComPtr<ID3D11UnorderedAccessView> output;ID3D11ClassInstance* classes[256]{};UINT count=256;
        ctx->CSGetShader(&previous,classes,&count);ctx->CSGetShaderResources(0,1,&input);
        ctx->CSGetUnorderedAccessViews(0,1,&output);
        ctx->CSSetShader(shader.Get(),nullptr,0);ctx->CSSetShaderResources(0,1,s.input.GetAddressOf());
        ctx->CSSetUnorderedAccessViews(0,1,s.output.GetAddressOf(),nullptr);
        ctx->Dispatch((d.Width+7)/8,(d.Height+7)/8,1);
        ID3D11ShaderResourceView* none=nullptr;ID3D11UnorderedAccessView* noOutput=nullptr;
        ctx->CSSetShaderResources(0,1,&none);ctx->CSSetUnorderedAccessViews(0,1,&noOutput,nullptr);
        ctx->CSSetShader(previous.Get(),classes,count);ctx->CSSetShaderResources(0,1,input.GetAddressOf());
        ctx->CSSetUnorderedAccessViews(0,1,output.GetAddressOf(),nullptr);
        for(UINT i=0;i<count;++i) classes[i]->Release();
        return true;
    }
    bool colour(int slot,ID3D11Device* dev,ID3D11DeviceContext* ctx,ID3D11Texture2D* source) {
        auto& s=surfaces[slot];auto& meta=transport->slots[slot];D3D11_TEXTURE2D_DESC d{},old{};
        source->GetDesc(&d);if(s.colour) s.colour->GetDesc(&old);
        // Store display-referred bytes without an extra sRGB sampling transform.
        auto format=(d.Format==DXGI_FORMAT_B8G8R8A8_UNORM || d.Format==DXGI_FORMAT_B8G8R8A8_UNORM_SRGB)
            ? DXGI_FORMAT_B8G8R8A8_UNORM:DXGI_FORMAT_R8G8B8A8_UNORM;
        if(!s.colour || old.Width!=d.Width || old.Height!=d.Height || old.Format!=format) {
            s.colour.Reset();
            if(!sharedTexture(dev,d.Width,d.Height,format,D3D11_BIND_SHADER_RESOURCE|D3D11_BIND_RENDER_TARGET,
                s.colour,s.colourHandle)) return false;
        }
        meta.colour_handle=s.colourHandle;
        ctx->CopyResource(s.colour.Get(),source);return true;
    }
    void publish(int slot,UINT w,UINT h,UINT colour,UINT draws,const void* camera) {
        if(transport->active!=1 || transport->status<0) {discard(slot);return;}
        auto& meta=transport->slots[slot];meta.width=w;meta.height=h;meta.colour_format=colour;
        meta.depth_format=40;meta.draws=draws;memcpy(meta.camera,camera,sizeof(meta.camera));
        meta.sequence=++sequence;transport->sequence=sequence;transport->status=1;
        InterlockedExchange(&meta.state,2);
    }
};
