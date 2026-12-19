#version 100

//_DEFINES_

#if defined(EXTERNAL)
#extension GL_OES_EGL_image_external : require
#endif

#if defined(GL_FRAGMENT_PRECISION_HIGH)
precision highp float;
#else
precision mediump float;
#endif
#if defined(EXTERNAL)
uniform samplerExternalOES tex;
#else
uniform sampler2D tex;
#endif

uniform float alpha;
uniform vec2 sample_step;
uniform vec2 texture_size;
uniform vec4 shape;
uniform float corner_radius;
uniform float menu_bar;
varying vec2 v_coords;

#if defined(DEBUG_FLAGS)
uniform float tint;
#endif

float weight(int index) {
    if (index == 0) return 6.0;
    if (index == 1 || index == -1) return 4.0;
    return 1.0;
}

void main() {
    vec3 color = vec3(0.0);
    for (int y = -2; y <= 2; ++y) {
        for (int x = -2; x <= 2; ++x) {
            vec2 offset = vec2(float(x), float(y)) * sample_step;
            color += texture2D(tex, v_coords + offset).rgb * weight(x) * weight(y);
        }
    }
    float coverage = 1.0;
    if (corner_radius > 0.0) {
        vec2 q = abs(v_coords * texture_size - shape.xy) - shape.zw + corner_radius;
        float distance = length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - corner_radius;
        coverage = 1.0 - smoothstep(-0.5, 0.5, distance);
    }
    color /= 256.0;
    if (menu_bar > 0.5) {
        // Leave dark scenes intact. Limit bright backgrounds under white text
        // before applying the panel tint, preserving the sampled hue.
        float brightness = dot(color * color, vec3(0.2126, 0.7152, 0.0722));
        const float limit = 0.45;
        color *= limit * inversesqrt(max(brightness, limit * limit));
    }
    gl_FragColor = vec4(color, 1.0) * alpha * coverage;
#if defined(DEBUG_FLAGS)
    if (tint == 1.0)
        gl_FragColor = vec4(0.0, 0.2, 0.0, 0.2) + gl_FragColor * 0.8;
#endif
}
