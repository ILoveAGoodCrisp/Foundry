#pragma once
#include <d3dcompiler.h>
#include <utility>

// Colour and depth select the same texel at the centre of each output cell.
// The reader uses the original dimensions to reconstruct that texel's ray.
class CaptureScale {
    struct Surface {
        ComPtr<ID3D11Texture2D> source, reduced;
        ComPtr<ID3D11ShaderResourceView> input;
        ComPtr<ID3D11UnorderedAccessView> output;
        ComPtr<ID3D11ComputeShader> shader;
        D3D11_TEXTURE2D_DESC description{};
        UINT width=0, height=0;
    } colourSurface, depthSurface;
    bool failed = false;

    static bool prepare(ID3D11Device* device, D3D11_TEXTURE2D_DESC source,
                        DXGI_FORMAT storage, DXGI_FORMAT sample, DXGI_FORMAT result,
                        Surface& surface, bool depth, UINT width, UINT height) {
        Surface next;
        next.description = source;
        next.width = width;
        next.height = height;
        source.Format = storage;
        source.Usage = D3D11_USAGE_DEFAULT;
        source.BindFlags = D3D11_BIND_SHADER_RESOURCE;
        source.CPUAccessFlags = source.MiscFlags = 0;
        if (FAILED(device->CreateTexture2D(&source, nullptr, &next.source))) return false;
        D3D11_SHADER_RESOURCE_VIEW_DESC input{};
        input.Format = sample;
        input.ViewDimension = D3D11_SRV_DIMENSION_TEXTURE2D;
        input.Texture2D.MipLevels = 1;
        if (FAILED(device->CreateShaderResourceView(next.source.Get(), &input, &next.input))) return false;

        source.Width = width;
        source.Height = height;
        source.Format = result;
        source.BindFlags = D3D11_BIND_UNORDERED_ACCESS;
        if (FAILED(device->CreateTexture2D(&source, nullptr, &next.reduced)) ||
            FAILED(device->CreateUnorderedAccessView(next.reduced.Get(), nullptr, &next.output))) return false;

        next.shader = surface.shader;
        if (!next.shader) {
            constexpr char code[] = R"(
                Texture2D<PIXEL> source : register(t0);
                RWTexture2D<PIXEL> result : register(u0);
                [numthreads(8, 8, 1)]
                void main(uint3 pixel : SV_DispatchThreadID) {
                    uint width, height, sourceWidth, sourceHeight;
                    result.GetDimensions(width, height);
                    source.GetDimensions(sourceWidth, sourceHeight);
                    if (pixel.x < width && pixel.y < height)
                        result[pixel.xy] = source.Load(int3((pixel.xy * 2 + 1) * uint2(sourceWidth, sourceHeight)
                                                           / (2 * uint2(width, height)), 0));
                }
            )";
            const D3D_SHADER_MACRO defines[] = {{"PIXEL", depth ? "float" : "float4"}, {nullptr, nullptr}};
            ComPtr<ID3DBlob> blob;
            if (FAILED(D3DCompile(code, sizeof(code)-1, nullptr, defines, nullptr, "main", "cs_5_0",
                                  D3DCOMPILE_OPTIMIZATION_LEVEL3, 0, &blob, nullptr)) ||
                FAILED(device->CreateComputeShader(blob->GetBufferPointer(), blob->GetBufferSize(),
                                                   nullptr, &next.shader))) return false;
        }
        surface = std::move(next);
        return true;
    }

    ID3D11Texture2D* reduce(ID3D11Device* device, ID3D11DeviceContext* context,
                          ID3D11Texture2D* source, bool depth, UINT width, UINT height) {
        if (failed) return nullptr;
        D3D11_TEXTURE2D_DESC desc{};
        source->GetDesc(&desc);
        if (!width || !height || width > desc.Width || height > desc.Height ||
            desc.SampleDesc.Count != 1 || desc.ArraySize != 1 || desc.MipLevels != 1) {
            failed = true;
            return nullptr;
        }

        DXGI_FORMAT storage, sample;
        switch (desc.Format) {
            case DXGI_FORMAT_R32_TYPELESS: case DXGI_FORMAT_D32_FLOAT:
                storage = DXGI_FORMAT_R32_TYPELESS; sample = DXGI_FORMAT_R32_FLOAT; break;
            case DXGI_FORMAT_R24G8_TYPELESS: case DXGI_FORMAT_D24_UNORM_S8_UINT:
                storage = DXGI_FORMAT_R24G8_TYPELESS; sample = DXGI_FORMAT_R24_UNORM_X8_TYPELESS; break;
            case DXGI_FORMAT_R32G8X24_TYPELESS: case DXGI_FORMAT_D32_FLOAT_S8X24_UINT:
                storage = DXGI_FORMAT_R32G8X24_TYPELESS; sample = DXGI_FORMAT_R32_FLOAT_X8X24_TYPELESS; break;
            case DXGI_FORMAT_R8G8B8A8_UNORM: case DXGI_FORMAT_R8G8B8A8_UNORM_SRGB:
                storage = DXGI_FORMAT_R8G8B8A8_TYPELESS; sample = DXGI_FORMAT_R8G8B8A8_UNORM; break;
            case DXGI_FORMAT_B8G8R8A8_UNORM: case DXGI_FORMAT_B8G8R8A8_UNORM_SRGB:
                storage = DXGI_FORMAT_B8G8R8A8_TYPELESS; sample = DXGI_FORMAT_B8G8R8A8_UNORM; break;
            default: failed = true; return nullptr;
        }

        auto& surface = depth ? depthSurface : colourSurface;
        const auto& old = surface.description;
        if (!surface.source || old.Width != desc.Width || old.Height != desc.Height || old.Format != desc.Format ||
            surface.width != width || surface.height != height) {
            auto result = depth ? DXGI_FORMAT_R32_FLOAT : DXGI_FORMAT_R8G8B8A8_UNORM;
            if (!prepare(device, desc, storage, sample, result, surface, depth, width, height)) {
                failed = true;
                return nullptr;
            }
        }
        context->CopyResource(surface.source.Get(), source);

        ComPtr<ID3D11ComputeShader> shader;
        ComPtr<ID3D11ShaderResourceView> input;
        ComPtr<ID3D11UnorderedAccessView> output;
        ID3D11ClassInstance* classes[256]{};
        UINT count = 256;
        context->CSGetShader(&shader, classes, &count);
        context->CSGetShaderResources(0, 1, &input);
        context->CSGetUnorderedAccessViews(0, 1, &output);
        context->CSSetShader(surface.shader.Get(), nullptr, 0);
        context->CSSetShaderResources(0, 1, surface.input.GetAddressOf());
        context->CSSetUnorderedAccessViews(0, 1, surface.output.GetAddressOf(), nullptr);
        context->Dispatch((width + 7) / 8, (height + 7) / 8, 1);
        context->CSSetUnorderedAccessViews(0, 1, output.GetAddressOf(), nullptr);
        context->CSSetShaderResources(0, 1, input.GetAddressOf());
        context->CSSetShader(shader.Get(), classes, count);
        for (UINT i = 0; i < count; ++i) classes[i]->Release();
        return surface.reduced.Get();
    }

public:
    bool available() const { return !failed; }
    ID3D11Texture2D* colour(ID3D11Device* device, ID3D11DeviceContext* context, ID3D11Texture2D* source,
                            UINT width, UINT height) {
        return reduce(device, context, source, false, width, height);
    }
    ID3D11Texture2D* depth(ID3D11Device* device, ID3D11DeviceContext* context, ID3D11Texture2D* source,
                           UINT width, UINT height) {
        return reduce(device, context, source, true, width, height);
    }
};
