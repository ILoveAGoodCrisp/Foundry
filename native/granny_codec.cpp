#define WIN32_LEAN_AND_MEAN
#include <windows.h>

#include <cstdint>
#include <cstdio>
#include <cwchar>
#include <fcntl.h>
#include <io.h>
#include <stdexcept>
#include <vector>

namespace {
constexpr int32_t max_section = 1024 * 1024 * 1024;
constexpr int32_t max_texture = 256 * 1024 * 1024;

template <typename Function>
Function find_export(HMODULE dll, const char* name) {
    auto address = GetProcAddress(dll, name);
    if (!address) {
        throw std::runtime_error(name);
    }
    return reinterpret_cast<Function>(address);
}

void read_exactly(void* data, size_t size) {
    if (fread(data, 1, size, stdin) != size) {
        throw std::runtime_error("Truncated Granny codec request");
    }
}

std::vector<uint8_t> read_payload(int32_t size, int32_t padding = 0) {
    std::vector<uint8_t> payload(static_cast<size_t>(size) + padding);
    read_exactly(payload.data(), size);
    return payload;
}

struct SectionRequest {
    int32_t compression, size, stop0, stop1, expanded;
};

std::vector<uint8_t> decompress(HMODULE dll) {
    SectionRequest request;
    read_exactly(&request, sizeof(request));
    const auto [compression, size, stop0, stop1, expanded] = request;
    if ((compression != 1 && compression != 2) || size <= 0 || size > max_section ||
        stop0 < 0 || stop0 > stop1 || stop1 > expanded || expanded > max_section || !expanded) {
        throw std::runtime_error("Invalid compressed Granny section bounds");
    }

    const auto padding_for = find_export<int (*)(int)>(dll, "GrannyGetCompressedBytesPaddingSize");
    const auto unpack = find_export<bool (*)(int, bool, int, void*, int, int, int, void*)>(
        dll, "GrannyDecompressData");
    const int padding = padding_for(compression);
    if (padding < 0 || padding > 65536) {
        throw std::runtime_error("Invalid Granny decompression padding");
    }

    auto compressed = read_payload(size, padding);
    std::vector<uint8_t> output(expanded);
    if (!unpack(compression, false, size, compressed.data(), stop0, stop1, expanded, output.data())) {
        throw std::runtime_error("Could not decompress Granny section");
    }
    return output;
}

// The editing-kit Granny DLL uses packed x64 records and 32-bit scalar fields.
#pragma pack(push, 1)
struct Layout {
    int32_t bytes, shifts[4], bits[4];
};
struct Mip {
    int32_t stride, size;
    uint8_t* pixels;
};
struct Image {
    int32_t count;
    Mip* mips;
};
struct Texture {
    const char* name;
    int32_t type, width, height, encoding, subformat;
    Layout layout;
    int32_t count;
    Image* images;
    void* extended[2];
};
struct TextureRequest {
    int32_t width, height, encoding, stride, type, subformat, size;
    Layout layout;
};
#pragma pack(pop)

static_assert(sizeof(SectionRequest) == 20);
static_assert(sizeof(TextureRequest) == 64);
static_assert(sizeof(Texture) == 92);

std::vector<uint8_t> decode_texture(HMODULE dll) {
    TextureRequest request;
    read_exactly(&request, sizeof(request));
    const auto [width, height, encoding, stride, type, subformat, size, layout] = request;
    if ((encoding != 3 && encoding != 4) || width <= 0 || width > 32768 ||
        height <= 0 || height > 32768 || int64_t{width} * height * 4 > max_texture ||
        stride < 0 || size <= 0 || size > max_texture) {
        throw std::runtime_error("Invalid encoded Granny texture bounds");
    }

    auto payload = read_payload(size);
    Mip mip{stride, size, payload.data()};
    Image image{1, &mip};
    Texture texture{nullptr, type, width, height, encoding, subformat, layout, 1, &image, {}};
    const Layout rgba{4, {0, 8, 16, 24}, {8, 8, 8, 8}};
    const int32_t output_stride = width * rgba.bytes;
    std::vector<uint8_t> output(static_cast<size_t>(output_stride) * height);
    const auto copy_pixels = find_export<bool (*)(const Texture*, int, int, const Layout*, int, int, int, void*)>(
        dll, "GrannyCopyTextureImage");
    if (!copy_pixels(&texture, 0, 0, &rgba, width, height, output_stride, output.data())) {
        throw std::runtime_error("Could not decode Granny texture");
    }
    return output;
}
}  // namespace

int wmain(int argc, wchar_t** argv) {
    try {
        if (argc != 3 || (wcscmp(argv[1], L"section") != 0 && wcscmp(argv[1], L"texture") != 0)) {
            throw std::runtime_error("Expected a codec operation and an editing-kit Granny DLL path");
        }
        _setmode(_fileno(stdin), _O_BINARY);
        _setmode(_fileno(stdout), _O_BINARY);
        const HMODULE dll = LoadLibraryExW(argv[2], nullptr,
            LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS);
        if (!dll) {
            fprintf(stderr, "Could not load the editing-kit Granny DLL (Windows error %lu)\n", GetLastError());
            return 1;
        }
        const auto output = wcscmp(argv[1], L"section") == 0 ? decompress(dll) : decode_texture(dll);
        if (fwrite(output.data(), 1, output.size(), stdout) != output.size() || fflush(stdout) != 0) {
            throw std::runtime_error("Could not send Granny codec output");
        }
        return 0;
    } catch (const std::exception& error) {
        fprintf(stderr, "%s\n", error.what());
        return 1;
    }
}
