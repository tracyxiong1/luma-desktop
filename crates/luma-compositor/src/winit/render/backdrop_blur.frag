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
uniform float grid;
uniform float menu_bar;
uniform float application;
uniform float dock_scale;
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
    vec2 uv = v_coords;
    float coverage = 1.0;
    float glint = 0.0;
    float bevel = 0.0;
    if (corner_radius > 0.0) {
        vec2 p = v_coords * texture_size - shape.xy;
        vec2 q = abs(p) - shape.zw + corner_radius;
        vec2 arc = max(q, 0.0);
        float distance = length(arc) + min(max(q.x, q.y), 0.0) - corner_radius;
        // Give the bright curved Dock reflection a wider transition in
        // physical pixels. Keep flat edges and other surfaces pixel aligned.
        float span = 0.5;
        if (dock_scale > 0.0)
            span += 0.65 * smoothstep(0.0, 4.0, min(arc.x, arc.y));
        coverage = 1.0 - smoothstep(-span, span, distance);
        if (dock_scale > 0.0 && distance > -6.0 * dock_scale) {
            // Bend the existing blur taps inward along the rounded rim. This
            // keeps all samples within the compositor's original damage pad.
            vec2 normal = sign(p) * arc / max(length(arc), 0.001);
            float depth = max(0.0, -distance / dock_scale);
            float edge = 1.0 - smoothstep(0.0, 6.0, depth);
            uv -= normal * (3.0 * dock_scale * edge * edge) / texture_size;
            float light = dot(normal, vec2(-0.60, -0.80));
            // A softer reflection from the opposite corner keeps the lower
            // lip visible over dark wallpaper. Shade just inside the rim.
            float shine = max(light, 0.0) + 0.82 * max(-light, 0.0);
            bevel = smoothstep(1.0, 3.0, depth) * (1.0 - smoothstep(3.0, 6.0, depth));
            glint = (0.08 + 0.56 * shine * shine) * (1.0 - smoothstep(0.5, 2.1, depth));
        }
    }
    vec3 color = vec3(0.0);
    float total = 0.0;
    for (int y = -2; y <= 2; ++y) {
        for (int x = -2; x <= 2; ++x) {
            vec2 tap = vec2(float(x), float(y));
            float w = weight(x) * weight(y);
            // Keep the Dock rim on its original grid. For window glass,
            // avoid repeating text strokes at the six-pixel sampling pitch.
            if (dock_scale == 0.0) {
                // Rotate the lattice so each axis has 25 distinct offsets.
                // The extremes remain +/-2 steps inside the existing sample pad.
                vec2 offset = tap.yx;
                if (application > 0.5) {
                    // Permute the five offsets within each column and row.
                    // Avoid locking onto diagonal strokes without changing
                    // the 25 distinct positions per axis or the sample pad.
                    offset = mod(offset * (1.0 + abs(tap)) + 2.0, 5.0) - 2.0;
                }
                tap = (5.0 * tap + vec2(offset.x, -offset.y)) / 6.0;
                // Spread a horizontal window edge over all 25 rows of
                // the bar kernel instead of repeating it in five bands.
                w = menu_bar > 0.5 ? 14.0 - abs(5.0 * float(y) - float(x))
                                   : (4.0 - abs(float(x))) * (4.0 - abs(float(y)));
            }
            vec2 sample_uv = uv + tap * sample_step;
            // Integrate the preview grid vertically with the existing 25 taps.
            // A stationary scene gives every row the same translucent tint,
            // so the remote viewer can reuse scrolled rows byte for byte.
            if (grid > 0.5)
                sample_uv.y = (shape.y + tap.y * shape.w * 0.46) / texture_size.y;
            if (menu_bar > 0.5) {
                // Keep a hint of adjacent windows without letting bright
                // title bars or screen padding dominate the strip edges.
                float dy = abs(sample_uv.y * texture_size.y - shape.y);
                w *= mix(1.0, 0.32, smoothstep(shape.w - 0.5, shape.w + 0.5, dy));
            }
            total += w;
            color += texture2D(tex, sample_uv).rgb * w;
        }
    }
    color /= total;
    if (dock_scale > 0.0) {
        // Restore chroma lost to blur and the translucent shell tint.
        float luma = dot(color, vec3(0.2126, 0.7152, 0.0722));
        color = clamp(mix(vec3(luma), color, 1.18), 0.0, 1.0);
        color = mix(color * (1.0 - 0.16 * bevel), vec3(1.0), glint);
    }
    if (menu_bar > 0.5) {
        // Leave dark scenes intact. Limit bright backgrounds under white text
        // before applying the panel tint, preserving the sampled hue.
        const vec3 weights = vec3(0.2126, 0.7152, 0.0722);
        // Compress highlights smoothly instead of flattening every pale
        // wallpaper to one shade. The slope starts at 1 and white maps to
        // the original 0.45 limit. Scale all three channels together.
        float brightness = sqrt(dot(color * color, weights));
        const float knee = 0.30;
        const float compression = 1.0 / (0.45 - knee) - 1.0 / (1.0 - knee);
        float excess = max(0.0, brightness - knee);
        color *= (knee + excess / (1.0 + compression * excess)) / max(knee, brightness);
        // A saturated channel can still approach 1.0 after the neutral cap.
        // This cubic underestimates linear sRGB by at most 0.0023 and
        // decreases at least quadratically when dimmed. Reserve headroom
        // below 0.1833 (4.5:1 against white) for that error and rounding.
        float estimate = dot(color * color * (0.75 + 0.25 * color), weights);
        const float ceiling = 0.175;
        color *= sqrt(ceiling / max(estimate, ceiling));
    }
    gl_FragColor = vec4(color, 1.0) * alpha * coverage;
#if defined(DEBUG_FLAGS)
    if (tint == 1.0)
        gl_FragColor = vec4(0.0, 0.2, 0.0, 0.2) + gl_FragColor * 0.8;
#endif
}
