#pragma once
#include <cstdint>
#include <cstring>
#include <cmath>
// Selected by the reader only after checking the exact executable hash.
struct CaptureProfile {uint32_t id;UINT cameraBytes;int cameraSlot;uintptr_t objectRender;bool legacyBasis=false;bool packedRegisters=false;};
inline const CaptureProfile* captureProfile(uint32_t id) {
    // Reach ViewVS: two matrices + clip plane. H4/H2AMP EngineViewVS appends
    // additional per-view constants; the first 128 bytes share the schema.
    // H3/ODST ViewVS use forward/left/up with zero homogeneous padding instead.
    static const CaptureProfile profiles[]={{1,144,-1,0x882b90},{2,240,0,0},{3,240,0,0},
                                            {4,208,0,0,true},{5,192,0,0,true},
                                            {6,4096,0,0,false,true},{7,4096,0,0,false,true},
                                            {8,3488,0,0,false,true},
                                            {9,144,-1,0}}; // Reach Sapien: same ViewVS, no object-mask hook.
    for(auto& p:profiles) if(p.id==id) return &p;
    return nullptr;
}

inline void captureCamera(const CaptureProfile& profile,const void* data,float* output) {
    auto input=static_cast<const float*>(data);
    memcpy(output,input,128);
    if(profile.id==8) {
        // H1 packs D3D9-style registers: c0..3 world-to-clip, c4 eye,
        // c5 forward. Recover the orthonormal camera from the projection rows;
        // this also preserves camera roll and avoids guessing c6+ registers.
        for(int basis=0;basis<3;++basis) {
            int row=basis==2?3:basis;
            float length=std::sqrt(input[row*4]*input[row*4]+input[row*4+1]*input[row*4+1]+input[row*4+2]*input[row*4+2]);
            float scale=length>0?(basis==2?-1.f:1.f)/length:0.f;
            for(int axis=0;axis<3;++axis) output[16+basis*4+axis]=input[row*4+axis]*scale;
        }
        for(int axis=0;axis<3;++axis) output[28+axis]=input[16+axis];
    }
    if(profile.legacyBasis) {
        // H3/ODST store forward, left, up, origin after world-to-clip. Convert to
        // the right, up, backward, origin columns used by Blender/other profiles.
        for(int axis=0;axis<3;++axis) {
            output[16+axis]=-input[20+axis];
            output[20+axis]=input[24+axis];
            output[24+axis]=-input[16+axis];
        }
    }
    // H2 uses the same right/up/back basis but packs unrelated values into W.
    if(profile.legacyBasis || profile.packedRegisters) {
        output[19]=output[23]=output[27]=0;output[31]=1;
    }
}
