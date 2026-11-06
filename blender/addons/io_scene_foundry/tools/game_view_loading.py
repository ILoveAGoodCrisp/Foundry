"""Show TagTest's own loading pixels without changing the scene or camera."""
import bpy
import gpu
import numpy as np
from gpu_extras.batch import batch_for_shader


def content_rect(area, region):
    """Usable window pixels, excluding Blender's overlapping edge regions."""
    left,bottom=region.x,region.y
    right,top=left+region.width,bottom+region.height
    for other in area.regions:
        if other==region or other.width<=1 or other.height<=1:continue
        if other.x>=right or other.x+other.width<=left or other.y>=top or other.y+other.height<=bottom:continue
        if other.alignment=='TOP':top=min(top,other.y)
        elif other.alignment=='BOTTOM':bottom=max(bottom,other.y+other.height)
        elif other.alignment=='LEFT':left=max(left,other.x+other.width)
        elif other.alignment=='RIGHT':right=min(right,other.x)
    return left-region.x,bottom-region.y,right-region.x,top-region.y


class LoadingScreen:
    def __init__(self, area, region):
        self.area,self.region=area,region
        self.frame=self.texture=self.shader=None
        self.colour_buffer=self.colour_values=None
        self.serial=0
        self.uploaded=-1
        self.error=''
        self.handler=bpy.types.SpaceView3D.draw_handler_add(self.draw,(),'WINDOW','POST_PIXEL')

    def update(self, frame):
        self.frame=frame
        self.serial+=1
        self.area.tag_redraw()

    def draw(self):
        context=bpy.context
        if context.area!=self.area or context.region!=self.region or self.frame is None or self.error:return
        try:
            width,height,pixels=self.frame[:3]
            if self.shader is None:
                interface=gpu.types.GPUStageInterfaceInfo('foundry_loading_uv')
                interface.smooth('VEC2','uv')
                info=gpu.types.GPUShaderCreateInfo()
                info.vertex_in(0,'VEC2','pos');info.vertex_in(1,'VEC2','texCoord')
                info.vertex_out(interface)
                info.sampler(0,'FLOAT_2D','image');info.push_constant('INT','bgra')
                info.push_constant('IVEC2','frameSize')
                info.fragment_out(0,'VEC4','fragColor')
                info.vertex_source('void main(){gl_Position=vec4(pos,0.0,1.0);uv=texCoord;}')
                # The overlay framebuffer encodes sRGB; supply linear colours.
                # Scene grading does not apply to POST_PIXEL drawing.
                info.fragment_source('''
                vec3 colourTexel(ivec2 p) {
                    p=clamp(p,ivec2(0),frameSize-ivec2(1));
                    uint bits=uint(texelFetch(image,p,0).r);
                    vec3 c=vec3(bits&255u,(bits>>8u)&255u,(bits>>16u)&255u)/255.0;
                    return mix(c/12.92,pow((c+0.055)/1.055,vec3(2.4)),greaterThan(c,vec3(0.04045)));
                }
                void main(){
                    if(any(lessThan(uv,vec2(0))) || any(greaterThan(uv,vec2(1)))) {
                        fragColor=vec4(0,0,0,1);return;
                    }
                    vec2 p=uv*vec2(frameSize)-0.5;
                    ivec2 i=ivec2(floor(p));vec2 f=fract(p);
                    vec3 c=mix(mix(colourTexel(i),colourTexel(i+ivec2(1,0)),f.x),
                               mix(colourTexel(i+ivec2(0,1)),colourTexel(i+ivec2(1,1)),f.x),f.y);
                    fragColor=vec4(bgra!=0 ? c.bgr : c,1.0);
                }''')
                self.shader=gpu.shader.create_from_info(info)
            if self.uploaded!=self.serial:
                # Blender's texture constructor accepts FLOAT buffers on all
                # supported versions. One float exactly holds 24 packed RGB bits.
                if self.colour_values is None or len(self.colour_values)!=width*height:
                    self.colour_buffer=gpu.types.Buffer('FLOAT',width*height)
                    self.colour_values=np.frombuffer(self.colour_buffer,dtype=np.float32)
                np.bitwise_and(np.frombuffer(pixels,dtype='<u4'),0xffffff,out=self.colour_values,casting='unsafe')
                self.texture=gpu.types.GPUTexture((width,height),format='R32F',data=self.colour_buffer)
                self.texture.filter_mode(False)
                self.uploaded=self.serial
            # Fit the whole screen: cropping could hide the tag paths at its edges.
            left,bottom,right,top=content_rect(self.area,self.region)
            if right<=left or top<=bottom:return
            scale=min((right-left)/width,(top-bottom)/height)
            x=left+(right-left-width*scale)/2
            y=bottom+(top-bottom-height*scale)/2
            u=-x/(width*scale);v=1+y/(height*scale)
            du=self.region.width/(width*scale);dv=self.region.height/(height*scale)
            batch=batch_for_shader(self.shader,'TRI_FAN',{
                'pos':((-1,-1),(1,-1),(1,1),(-1,1)),
                'texCoord':((u,v),(u+du,v),(u+du,v-dv),(u,v-dv))})
            depth,blend,mask=gpu.state.depth_test_get(),gpu.state.blend_get(),gpu.state.depth_mask_get()
            try:
                gpu.state.depth_test_set('NONE');gpu.state.depth_mask_set(False);gpu.state.blend_set('NONE')
                self.shader.bind()
                self.shader.uniform_sampler('image',self.texture)
                self.shader.uniform_int('bgra',int(self.frame[4] in (87,91)))
                self.shader.uniform_int('frameSize',(width,height))
                batch.draw(self.shader)
            finally:
                gpu.state.depth_test_set(depth);gpu.state.depth_mask_set(mask);gpu.state.blend_set(blend)
        except Exception as exc:
            # The launch operator owns cleanup; never remove draw handlers mid-draw.
            self.error=f'TagTest loading screen could not be drawn: {exc}'

    def close(self):
        if self.handler is not None:
            bpy.types.SpaceView3D.draw_handler_remove(self.handler,'WINDOW')
            self.handler=None
        self.frame=self.texture=self.shader=None
        self.colour_buffer=self.colour_values=None
        try:self.area.tag_redraw()
        except ReferenceError:pass
