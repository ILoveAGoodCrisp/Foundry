// A read-only replay of a depth-writing draw using the engine's vertex pipeline.
// Depth equality retains its skinning, LOD and alpha-tested depth coverage.
#pragma once
#include <d3dcompiler.h>

struct ObjectMasks {
    ComPtr<ID3D11PixelShader> shader;
    ComPtr<ID3D11Buffer> value;
    ComPtr<ID3D11DepthStencilState> depth;
    ComPtr<ID3D11BlendState> blend;
    bool initialize(ID3D11Device* device) {
        if(shader) return true;
        const char source[]="cbuffer ObjectID:register(b13){uint id;uint3 padding;} uint main():SV_Target{return id;}";
        ComPtr<ID3DBlob> code,errors;
        if(FAILED(D3DCompile(source,sizeof(source)-1,nullptr,nullptr,nullptr,"main","ps_5_0",D3DCOMPILE_OPTIMIZATION_LEVEL3,0,&code,&errors))) return false;
        ComPtr<ID3D11PixelShader> next;
        if(FAILED(device->CreatePixelShader(code->GetBufferPointer(),code->GetBufferSize(),nullptr,&next))) return false;
        D3D11_BUFFER_DESC cb{};cb.ByteWidth=16;cb.Usage=D3D11_USAGE_DEFAULT;cb.BindFlags=D3D11_BIND_CONSTANT_BUFFER;
        if(FAILED(device->CreateBuffer(&cb,nullptr,&value))) return false;
        D3D11_DEPTH_STENCIL_DESC ds{};ds.DepthEnable=TRUE;ds.DepthWriteMask=D3D11_DEPTH_WRITE_MASK_ZERO;ds.DepthFunc=D3D11_COMPARISON_EQUAL;
        if(FAILED(device->CreateDepthStencilState(&ds,&depth))) return false;
        D3D11_BLEND_DESC bs{};bs.RenderTarget[0].RenderTargetWriteMask=D3D11_COLOR_WRITE_ENABLE_ALL;
        if(FAILED(device->CreateBlendState(&bs,&blend))) return false;
        shader=next;return true;
    }

    template<class BindTargets,class Draw> bool replay(ID3D11DeviceContext* ctx,ID3D11RenderTargetView* target,
            ID3D11DepthStencilView* worldDepth,uint32_t object,BindTargets bind,Draw draw) {
        if(!shader) return false;
        // Stream output and writable shader resources must not be executed
        // twice. Unsupported draws make this frame fall back to preview masks.
        ID3D11Buffer* so[4]{};ctx->SOGetTargets(4,so);
        bool writable=false;
        for(auto p:so) if(p) {writable=true;p->Release();}
        ID3D11UnorderedAccessView* uav[8]{};
        ctx->OMGetRenderTargetsAndUnorderedAccessViews(0,nullptr,nullptr,0,8,uav);
        for(auto p:uav) if(p) {writable=true;p->Release();}
        if(writable) return false;
        ID3D11RenderTargetView* rt[8]{};ComPtr<ID3D11DepthStencilView> ds;
        ctx->OMGetRenderTargets(8,rt,&ds);
        ComPtr<ID3D11PixelShader> ps;ID3D11ClassInstance* classes[256]{};UINT count=256;
        ctx->PSGetShader(&ps,classes,&count);
        ComPtr<ID3D11Buffer> cb;ctx->PSGetConstantBuffers(13,1,&cb);
        ComPtr<ID3D11DepthStencilState> oldDepth;UINT reference=0;
        ctx->OMGetDepthStencilState(&oldDepth,&reference);
        ComPtr<ID3D11BlendState> oldBlend;FLOAT factors[4]{};UINT sampleMask=0;
        ctx->OMGetBlendState(&oldBlend,factors,&sampleMask);
        uint32_t encoded[4]={object==0xffffffff ? 0 : object+1,0,0,0};
        ctx->UpdateSubresource(value.Get(),0,nullptr,encoded,0,0);
        auto buffer=value.Get();ctx->PSSetConstantBuffers(13,1,&buffer);
        ctx->PSSetShader(shader.Get(),nullptr,0);
        ctx->OMSetDepthStencilState(depth.Get(),0);
        ctx->OMSetBlendState(blend.Get(),nullptr,sampleMask);
        bind(ctx,1,&target,worldDepth);
        draw();
        bind(ctx,8,rt,ds.Get());
        ctx->OMSetBlendState(oldBlend.Get(),factors,sampleMask);
        ctx->OMSetDepthStencilState(oldDepth.Get(),reference);
        ctx->PSSetShader(ps.Get(),classes,count);
        buffer=cb.Get();ctx->PSSetConstantBuffers(13,1,&buffer);
        for(auto p:rt) if(p) p->Release();
        for(UINT i=0;i<count;++i) if(classes[i]) classes[i]->Release();
        return true;
    }
};
