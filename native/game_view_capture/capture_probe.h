#pragma once
// Development-only capture inspection. Never compiled into packaged helpers.
#ifdef FOUNDRY_CAPTURE_PROBE
#include <fstream>
#include <set>
static void probeConstants(ID3D11DeviceContext* ctx,ID3D11Buffer* buffer,UINT slot) {
    static std::set<std::pair<UINT,UINT>> seen;
    D3D11_BUFFER_DESC desc{};buffer->GetDesc(&desc);
    if(desc.ByteWidth>65536 || !seen.emplace(slot,desc.ByteWidth).second) return;
    wchar_t path[32768]{};
    if(!GetEnvironmentVariableW(L"FOUNDRY_CAPTURE_PROBE_PATH",path,32768)) return;
    ComPtr<ID3D11Device> dev;ctx->GetDevice(&dev);
    desc.Usage=D3D11_USAGE_STAGING;desc.BindFlags=desc.MiscFlags=0;desc.CPUAccessFlags=D3D11_CPU_ACCESS_READ;
    ComPtr<ID3D11Buffer> staging;if(FAILED(dev->CreateBuffer(&desc,nullptr,&staging))) return;
    ctx->CopyResource(staging.Get(),buffer);D3D11_MAPPED_SUBRESOURCE mapped{};
    if(FAILED(ctx->Map(staging.Get(),0,D3D11_MAP_READ,0,&mapped))) return;
    std::ofstream out(path,std::ios::app);out<<"CB "<<slot<<" "<<desc.ByteWidth;
    for(UINT i=0;i<desc.ByteWidth/4;++i) out<<" "<<((float*)mapped.pData)[i];
    out<<"\n";ctx->Unmap(staging.Get(),0);
}
#endif
