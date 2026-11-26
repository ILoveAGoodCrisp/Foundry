// Recorded world-pass constants from owned H2/H3/ODST TagTest captures. Check the
// normalized camera against the independently captured world-to-clip transform.
#include <windows.h>
#include <cassert>
#include <cmath>
#include <cstdio>
#include <initializer_list>
#include "capture_profile.h"

static void check(uint32_t id,const float* source) {
    float out[32];captureCamera(*captureProfile(id),source,out);
    assert(memcmp(source,out,16*sizeof(float))==0);
    assert(out[19]==0 && out[23]==0 && out[27]==0 && out[31]==1);
    for(int row:{0,1,3}) {
        float origin=out[row*4+3];
        for(int axis=0;axis<3;++axis) origin+=out[row*4+axis]*out[28+axis];
        assert(std::abs(origin)<.0001f);
    }
    for(int basis=0;basis<3;++basis) {
        float norm=0;
        for(int axis=0;axis<3;++axis) norm+=out[16+basis*4+axis]*out[16+basis*4+axis];
        assert(std::abs(norm-1)<.00001f);
        // Right projects right, up projects up, backward has negative clip W.
        for(int row=0;row<3;++row) {
            int clipRow=row==2?3:row;float dot=0;
            for(int axis=0;axis<3;++axis) dot+=out[clipRow*4+axis]*out[16+basis*4+axis];
            if(row!=basis) assert(std::abs(dot)<.00001f);
            else assert(row==2?dot<-.99f:dot>.01f);
        }
    }
}

int main() {
    const float h3[]={-.183773f,-1.39792f,-5.25246e-9f,-8.81244f,
        1.15652f,-.152038f,2.21862f,-1.43935f,-6.69532e-7f,8.80179e-8f,3.55046e-7f,.0078107f,
        .877568f,-.115367f,-.465365f,2.37126f,.877569f,-.115367f,-.465365f,0,
        .13034f,.991469f,3.72529e-9f,0,.461396f,-.0606559f,.885119f,0,-2.63064f,-5.95814f,1.61176f,0};
    const float odst[]={-.840319f,.578339f,-.00126616f,3.05552f,
        -.849782f,-1.23248f,1.02358f,7.30963f,2.4349e-7f,3.55167e-7f,6.29799e-7f,.00781361f,
        -.319147f,-.465524f,-.825489f,-1.44319f,-.319147f,-.465524f,-.825489f,0,
        .823758f,-.566941f,.00124121f,0,-.468582f,-.679607f,.564417f,0,3.89549f,.369246f,-3.46258f,0};
    const float h2[]={.996984f,.996984f,0,20.2959f,0,0,2.50657f,-9.22422f,
        -.707148f,.707148f,0,56.091f,-.707107f,.707107f,0,56.1477f,
        .707107f,.707107f,0,1,0,0,1,.5f,.707107f,-.707107f,0,2,
        29.5238f,-49.8811f,3.68001f,767.812f};
    const float h1[]={0,-1.40995f,0,0, 0,0,2.50657f,0, -9.53675e-7f,0,0,.00390625f, 1,0,0,0, 0,0,0,2, 1,0,0,.5f, 0,0,0,0, 0,0,0,0};
    check(8,h1);
    check(4,h3);check(5,odst);check(6,h2);check(7,h2);
    for(uint32_t id:{1,2,3,9}) {
        float out[32];captureCamera(*captureProfile(id),h3,out);
        assert(memcmp(h3,out,sizeof(out))==0); // Existing profiles stay byte-exact.
    }
    assert(!captureProfile(0) && !captureProfile(10));
    puts("CAPTURE_CAMERA_PROFILES_OK");
}
