// Deterministic GPU producer for the Blender colour/depth interop regression.
#define NOMINMAX
#include <windows.h>
#include <d3d11.h>
#include <dxgi.h>
#include <wrl/client.h>
using Microsoft::WRL::ComPtr;
#include "gpu_producer.h"
static ComPtr<ID3D11Device> device;
static ComPtr<ID3D11DeviceContext> context;
static GpuProducer producer;
extern "C" __declspec(dllexport) void foundry_gpu_fixture_close() {
    producer.close();context.Reset();device.Reset();
}
extern "C" __declspec(dllexport) int foundry_gpu_fixture(UINT w,UINT h,UINT colour,UINT depth,
                                                        const void* pixels,const void* z) {
    if(!device && FAILED(D3D11CreateDevice(nullptr,D3D_DRIVER_TYPE_HARDWARE,nullptr,0,nullptr,0,
        D3D11_SDK_VERSION,&device,nullptr,&context))) return -1;
    if(!producer.active(GetCurrentProcessId(),device.Get())) return -2;
    int slot=producer.claim();if(slot<0) return -3;
    D3D11_TEXTURE2D_DESC d{};d.Width=w;d.Height=h;d.MipLevels=d.ArraySize=d.SampleDesc.Count=1;
    d.Usage=D3D11_USAGE_DEFAULT;d.BindFlags=D3D11_BIND_SHADER_RESOURCE;d.Format=(DXGI_FORMAT)colour;
    D3D11_SUBRESOURCE_DATA data{};data.pSysMem=pixels;data.SysMemPitch=w*4;
    ComPtr<ID3D11Texture2D> c,source;
    if(FAILED(device->CreateTexture2D(&d,&data,&c))) return -4;
    d.Format=(DXGI_FORMAT)depth;data.pSysMem=z;data.SysMemPitch=w*(depth==19 ? 8:4);
    if(FAILED(device->CreateTexture2D(&d,&data,&source))) return -5;
    if(!producer.depth(slot,device.Get(),context.Get(),source.Get()) ||
       !producer.colour(slot,device.Get(),context.Get(),c.Get())) {producer.fail(slot);return -6;}
    D3D11_QUERY_DESC desc{D3D11_QUERY_EVENT,0};ComPtr<ID3D11Query> query;
    if(FAILED(device->CreateQuery(&desc,&query))) return -7;
    context->End(query.Get());context->Flush();BOOL done=FALSE;
    for(int i=0;i<1000;++i) {
        if(context->GetData(query.Get(),&done,sizeof(done),0)==S_OK && done) {
            float camera[32]{};for(int j=0;j<32;j+=5) if(j<16) {camera[j]=1;camera[j+16]=1;}
            producer.publish(slot,w,h,colour,1,camera);return 1;
        }
        Sleep(1);
    }
    producer.fail(slot);return -8;
}
