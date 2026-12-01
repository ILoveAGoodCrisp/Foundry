#pragma once
#include <cstdint>
#include <cwchar>
// A slot is exclusively owned by either writer (1) or reader (3). Ready (2)
// slots can be discarded by either side, so a slow reader never queues frames.
constexpr uint32_t GPU_MAGIC=0x47504746, GPU_VERSION=1;
struct GpuSlot {
    volatile LONG state;
    uint32_t sequence,width,height,colour_format,depth_format,draws,reserved;
    uint64_t colour_handle,depth_handle;
    float camera[32];
};
static_assert(sizeof(GpuSlot)==176);
struct GpuTransport {
    uint32_t magic,version,owner;
    volatile LONG active;
    volatile LONG status;
    uint32_t sequence;
    LUID adapter;
    GpuSlot slots[3];
};
static_assert(sizeof(GpuTransport)==560);

inline void gpuMappingName(wchar_t (&name)[100],DWORD pid) {
    swprintf_s(name,L"Local\\FoundryGameGPU_%lu",pid);
}
