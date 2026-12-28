precision highp float;
varying vec2 v_coords;
uniform vec2 size;
uniform float alpha;
// Logical pixels to output pixels. The face and the controls have independent
// damage histories so a hover only repaints the first 74 logical pixels.
uniform vec4 metrics; // scale, controls layer, hover, pressed button or -1
uniform vec4 buttons; // enabled flags, zoom instead of fullscreen

float coverage(float d) {
    return clamp(0.5 - d * metrics.x, 0.0, 1.0);
}

float segment(vec2 p, vec2 a, vec2 b) {
    vec2 v = b - a;
    return length(p - a - v * clamp(dot(p - a, v) / dot(v, v), 0.0, 1.0));
}

void main() {
    vec2 p = v_coords * size / metrics.x;
    vec2 span = size / metrics.x;
    if (metrics.y == 0.0) {
        float radius = min(14.0, 0.5 * span.x);
        vec2 corner = vec2(min(p.x, span.x - p.x), p.y);
        float edge = length(max(vec2(radius) - corner, 0.0)) - radius;
        vec3 paper = vec3(250., 250., 252.) / 255.;
        paper = mix(paper, vec3(0.86, 0.88, 0.91), coverage(-edge - 0.7));
        paper = mix(paper, vec3(0.84, 0.86, 0.89), coverage(span.y - p.y - 1.0 / metrics.x));
        gl_FragColor = vec4(paper, 1.0) * coverage(edge) * alpha;
        return;
    }
    float index = clamp(floor((p.x - 12.0) / 20.0), 0.0, 2.0);
    vec2 q = p - vec2(22.0 + index * 20.0, span.y * 0.5);
    float d = length(q);
    if (d > 7.0) {
        gl_FragColor = vec4(0.);
        return;
    }
    vec3 fill, ink;
    float enabled, glyph;
    if (index == 0.0) {
        fill = vec3(255., 95., 87.);
        ink = vec3(100., 20., 17.);
        enabled = buttons.x;
        glyph = segment(abs(q), vec2(0.), vec2(2.5)) - 0.725;
    } else if (index == 1.0) {
        fill = vec3(254., 188., 46.);
        ink = vec3(117., 72., 0.);
        enabled = buttons.y;
        glyph = segment(q, vec2(-3.2, 0.), vec2(3.2, 0.)) - 0.725;
    } else {
        fill = vec3(40., 200., 64.);
        ink = vec3(6., 91., 29.);
        enabled = buttons.z;
        if (buttons.w > 0.0) {
            glyph = min(segment(q, vec2(-3.2, 0.), vec2(3.2, 0.)),
                        segment(q, vec2(0., -3.2), vec2(0., 3.2))) - 0.725;
        } else {
            vec2 t = q.x + q.y > 0.0 ? -q : q;
            glyph = max(max(-t.x, -t.y) - 3.3, (t.x + t.y + 1.7) * 0.7071);
        }
    }
    bool down = index == metrics.w && enabled > 0.0;
    bool reveal = metrics.z > 0.0 && enabled > 0.0;
    vec3 base = (enabled > 0.0 ? fill : vec3(162., 165., 172.)) / 255.;
    if (down) base /= 1.22;
    vec3 inner = base;
    if (!reveal && !down && enabled > 0.0) {
        inner = mix(base, vec3(1.), 0.30 * clamp((-q.y - 2.6) / 2.4, 0., 1.));
        inner /= 1.0 + 0.12 * clamp((q.y - 2.6) / 2.4, 0., 1.);
    }
    vec3 color = mix(base / (down ? 1.6 : 1.13), inner, coverage(d - 5.0));
    if (reveal) color = mix(color, ink / 255., coverage(glyph));
    gl_FragColor = vec4(color, 1.) * coverage(d - 6.) * alpha * (enabled < 0.0 ? 0.5 : 1.);
}
