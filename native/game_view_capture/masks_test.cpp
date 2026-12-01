#define NOMINMAX
#include <windows.h>
#include <d3d11.h>
#include <wrl/client.h>
#include <cstdint>
#include <vector>
#include <iostream>
#include <stdexcept>
using Microsoft::WRL::ComPtr;
#include "object_masks.h"
static void check(HRESULT hr){if(FAILED(hr))throw std::runtime_error("D3D test failed");}
static void require(bool value,const char* message){if(!value)throw std::runtime_error(message);}
int main(){try{
    ComPtr<ID3D11Device> dev;ComPtr<ID3D11DeviceContext> ctx;
    check(D3D11CreateDevice(nullptr,D3D_DRIVER_TYPE_WARP,nullptr,0,nullptr,0,D3D11_SDK_VERSION,&dev,nullptr,&ctx));
    ObjectMasks renderer;require(renderer.initialize(dev.Get()),"Mask shader initialization");
    const char source[]=R"(
        cbuffer Value:register(b0){float z;float cutout;float2 pad;}
        float4 vs(uint i:SV_VertexID):SV_Position{
            float2 p[6]={float2(-1,-1),float2(1,-1),float2(1,1),float2(-1,-1),float2(1,1),float2(-1,1)};
            return float4(p[i],z,1);}
        float4 ps(float4 p:SV_Position):SV_Target{
            if(cutout>0 && p.x>20 && p.x<44)discard;
            return float4(z,cutout,0,1);}
    )";
    ComPtr<ID3DBlob> vsCode,psCode,error;
    check(D3DCompile(source,sizeof(source)-1,nullptr,nullptr,nullptr,"vs","vs_5_0",0,0,&vsCode,&error));
    check(D3DCompile(source,sizeof(source)-1,nullptr,nullptr,nullptr,"ps","ps_5_0",0,0,&psCode,&error));
    ComPtr<ID3D11VertexShader> vs;ComPtr<ID3D11PixelShader> ps;
    check(dev->CreateVertexShader(vsCode->GetBufferPointer(),vsCode->GetBufferSize(),nullptr,&vs));
    check(dev->CreatePixelShader(psCode->GetBufferPointer(),psCode->GetBufferSize(),nullptr,&ps));
    D3D11_TEXTURE2D_DESC td{};td.Width=td.Height=64;td.MipLevels=td.ArraySize=td.SampleDesc.Count=1;
    td.Format=DXGI_FORMAT_R8G8B8A8_UNORM;td.BindFlags=D3D11_BIND_RENDER_TARGET;
    ComPtr<ID3D11Texture2D> colour,ids,depth;
    check(dev->CreateTexture2D(&td,nullptr,&colour));td.Format=DXGI_FORMAT_R32_UINT;check(dev->CreateTexture2D(&td,nullptr,&ids));
    td.Format=DXGI_FORMAT_D32_FLOAT;td.BindFlags=D3D11_BIND_DEPTH_STENCIL;check(dev->CreateTexture2D(&td,nullptr,&depth));
    ComPtr<ID3D11RenderTargetView> rt,idRT;ComPtr<ID3D11DepthStencilView> ds;
    check(dev->CreateRenderTargetView(colour.Get(),nullptr,&rt));check(dev->CreateRenderTargetView(ids.Get(),nullptr,&idRT));
    check(dev->CreateDepthStencilView(depth.Get(),nullptr,&ds));
    D3D11_DEPTH_STENCIL_DESC d{};d.DepthEnable=TRUE;d.DepthWriteMask=D3D11_DEPTH_WRITE_MASK_ALL;d.DepthFunc=D3D11_COMPARISON_GREATER_EQUAL;
    ComPtr<ID3D11DepthStencilState> state;check(dev->CreateDepthStencilState(&d,&state));
    D3D11_BUFFER_DESC bd{};bd.ByteWidth=16;bd.BindFlags=D3D11_BIND_CONSTANT_BUFFER;
    ComPtr<ID3D11Buffer> cb;check(dev->CreateBuffer(&bd,nullptr,&cb));
    D3D11_RASTERIZER_DESC rs{};rs.FillMode=D3D11_FILL_SOLID;rs.CullMode=D3D11_CULL_NONE;rs.DepthClipEnable=TRUE;rs.ScissorEnable=TRUE;
    ComPtr<ID3D11RasterizerState> raster;check(dev->CreateRasterizerState(&rs,&raster));
    D3D11_VIEWPORT viewport{0,0,64,64,0,1};ctx->RSSetViewports(1,&viewport);ctx->RSSetState(raster.Get());
    ctx->VSSetShader(vs.Get(),nullptr,0);ctx->PSSetShader(ps.Get(),nullptr,0);
    auto constants=cb.Get();ctx->VSSetConstantBuffers(0,1,&constants);ctx->PSSetConstantBuffers(0,1,&constants);
    // Deliberately occupy the mask's temporary PS constant slot to verify restoration.
    ctx->PSSetConstantBuffers(13,1,&constants);
    ctx->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
    auto read=[&](ID3D11Texture2D* texture){
        D3D11_TEXTURE2D_DESC t{};texture->GetDesc(&t);t.Usage=D3D11_USAGE_STAGING;t.BindFlags=0;t.CPUAccessFlags=D3D11_CPU_ACCESS_READ;
        ComPtr<ID3D11Texture2D> staging;check(dev->CreateTexture2D(&t,nullptr,&staging));ctx->CopyResource(staging.Get(),texture);
        D3D11_MAPPED_SUBRESOURCE mapped{};check(ctx->Map(staging.Get(),0,D3D11_MAP_READ,0,&mapped));
        std::vector<uint32_t> result(64*64);
        for(int y=0;y<64;++y)memcpy(result.data()+y*64,(uint8_t*)mapped.pData+y*mapped.RowPitch,64*4);
        ctx->Unmap(staging.Get(),0);return result;
    };
    std::vector<uint32_t> referenceColour,referenceDepth;
    for(bool enabled:{false,true}){
        const FLOAT zero[4]{};ctx->ClearRenderTargetView(rt.Get(),zero);ctx->ClearRenderTargetView(idRT.Get(),zero);
        ctx->ClearDepthStencilView(ds.Get(),D3D11_CLEAR_DEPTH,0,0);
        auto target=rt.Get();ctx->OMSetRenderTargets(1,&target,ds.Get());ctx->OMSetDepthStencilState(state.Get(),7);
        for(int layer=0;layer<3;++layer){
            FLOAT values[4]={.3f+.3f*layer,layer==1 ? 1.f : 0.f,0,0};ctx->UpdateSubresource(cb.Get(),0,nullptr,values,0,0);
            D3D11_RECT scissor{0,0,layer==2 ? 16 : 64,64};ctx->RSSetScissorRects(1,&scissor);
            auto draw=[&]{ctx->Draw(6,0);};draw();
            if(enabled){
                auto bind=[](ID3D11DeviceContext* c,UINT n,ID3D11RenderTargetView*const* r,ID3D11DepthStencilView* z){c->OMSetRenderTargets(n,r,z);};
                require(renderer.replay(ctx.Get(),idRT.Get(),ds.Get(),layer==2 ? 0xffffffff : 0xe2700000+layer,bind,draw),"Replay rejected");
                ComPtr<ID3D11PixelShader> saved;ctx->PSGetShader(&saved,nullptr,nullptr);require(saved.Get()==ps.Get(),"Pixel shader not restored");
                ComPtr<ID3D11Buffer> buffer;ctx->PSGetConstantBuffers(13,1,&buffer);require(buffer.Get()==cb.Get(),"Constant buffer not restored");
                ComPtr<ID3D11DepthStencilState> savedDepth;UINT ref;ctx->OMGetDepthStencilState(&savedDepth,&ref);
                require(savedDepth.Get()==state.Get() && ref==7,"Depth/stencil state not restored");
            }
        }
        auto rgb=read(colour.Get()),z=read(depth.Get());
        if(!enabled){referenceColour=rgb;referenceDepth=z;}
        else{
            require(rgb==referenceColour && z==referenceDepth,"Mask pass changed game colour or depth");
            auto mask=read(ids.Get());
            require(mask[32*64+8]==0,"Wall did not occlude masks");
            require(mask[32*64+32]==0xe2700001,"Alpha cutout lost underlying object");
            require(mask[32*64+54]==0xe2700002,"Foreground ID lost salt or coverage");
        }
    }
    std::cout<<"MASK_REPLAY_COLOUR_DEPTH_ALPHA_STATE_OK\n";return 0;
}catch(const std::exception& e){std::cerr<<e.what()<<"\n";return 1;}}
