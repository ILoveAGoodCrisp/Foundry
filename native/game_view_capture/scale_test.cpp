// Verify the two GPU planes use identical source-pixel centres.
#include <d3d11.h>
#include <wrl/client.h>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <stdexcept>
using Microsoft::WRL::ComPtr;
#include "capture_scale.h"

constexpr UINT width = 12, height = 6;
constexpr UINT reducedWidth = 5, reducedHeight = 3;

static void check(HRESULT result) {
    if (FAILED(result)) throw std::runtime_error("D3D11 test operation failed");
}

static ComPtr<ID3D11Texture2D> source(ID3D11Device* device, DXGI_FORMAT format, const void* pixels) {
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = width;
    desc.Height = height;
    desc.MipLevels = desc.ArraySize = desc.SampleDesc.Count = 1;
    desc.Format = format;
    D3D11_SUBRESOURCE_DATA data{pixels, width * 4, 0};
    ComPtr<ID3D11Texture2D> result;
    check(device->CreateTexture2D(&desc, &data, &result));
    return result;
}

template<class T>
static auto pixels(ID3D11Device* device, ID3D11DeviceContext* context, ID3D11Texture2D* texture) {
    if (!texture) throw std::runtime_error("GPU scaling failed");
    D3D11_TEXTURE2D_DESC desc{};
    texture->GetDesc(&desc);
    if (desc.Width != reducedWidth || desc.Height != reducedHeight)
        throw std::runtime_error("Incorrect reduced dimensions");
    desc.Usage = D3D11_USAGE_STAGING;
    desc.BindFlags = 0;
    desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
    ComPtr<ID3D11Texture2D> staging;
    check(device->CreateTexture2D(&desc, nullptr, &staging));
    context->CopyResource(staging.Get(), texture);
    D3D11_MAPPED_SUBRESOURCE mapped{};
    check(context->Map(staging.Get(), 0, D3D11_MAP_READ, 0, &mapped));
    std::array<T, reducedWidth * reducedHeight> values{};
    for (UINT y = 0; y < desc.Height; ++y) {
        auto row = reinterpret_cast<const T*>(static_cast<const uint8_t*>(mapped.pData) + y * mapped.RowPitch);
        for (UINT x = 0; x < desc.Width; ++x) values[y * desc.Width + x] = row[x];
    }
    context->Unmap(staging.Get(), 0);
    return values;
}

int main() {
    try {
        ComPtr<ID3D11Device> device;
        ComPtr<ID3D11DeviceContext> context;
        check(D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_WARP, nullptr, 0, nullptr, 0,
                                D3D11_SDK_VERSION, &device, nullptr, &context));
        std::array<uint32_t, width * height> colour{}, packed{};
        std::array<float, width * height> depth{};
        for (UINT i = 0; i < width * height; ++i) {
            colour[i] = 0xff000000 | (i << 16) | (2 * i << 8) | (3 * i);
            packed[i] = 0x5a000000 | i * 4096;
            depth[i] = i / 128.f;
        }
        CaptureScale scale;
        auto rgba = source(device.Get(), DXGI_FORMAT_R8G8B8A8_UNORM, colour.data());
        auto bgra = source(device.Get(), DXGI_FORMAT_B8G8R8A8_UNORM_SRGB, colour.data());
        auto f32 = source(device.Get(), DXGI_FORMAT_R32_TYPELESS, depth.data());
        auto d24 = source(device.Get(), DXGI_FORMAT_R24G8_TYPELESS, packed.data());
        auto reducedColour = pixels<uint32_t>(device.Get(), context.Get(), scale.colour(device.Get(), context.Get(), rgba.Get(), reducedWidth, reducedHeight));
        auto reducedBgra = pixels<uint32_t>(device.Get(), context.Get(), scale.colour(device.Get(), context.Get(), bgra.Get(), reducedWidth, reducedHeight));
        auto reducedDepth = pixels<float>(device.Get(), context.Get(), scale.depth(device.Get(), context.Get(), f32.Get(), reducedWidth, reducedHeight));
        auto reducedPacked = pixels<float>(device.Get(), context.Get(), scale.depth(device.Get(), context.Get(), d24.Get(), reducedWidth, reducedHeight));
        for (UINT y = 0; y < reducedHeight; ++y) for (UINT x = 0; x < reducedWidth; ++x) {
            UINT original = ((2*y+1)*height/(2*reducedHeight))*width+(2*x+1)*width/(2*reducedWidth);
            UINT output = y * reducedWidth + x;
            uint32_t value = colour[original];
            uint32_t swapped = (value & 0xff00ff00) | ((value & 0xff) << 16) | ((value >> 16) & 0xff);
            if (reducedColour[output] != value || reducedBgra[output] != swapped ||
                reducedDepth[output] != depth[original] ||
                std::abs(reducedPacked[output] - (packed[original] & 0xffffff) / 16777215.f) > 1e-7f)
                throw std::runtime_error("Colour/depth samples diverged at an output pixel");
        }
        std::puts("GPU capture preserves paired RGBA, BGRA, float and packed-depth samples at arbitrary sizes");
        return 0;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "%s\n", error.what());
        return 1;
    }
}
