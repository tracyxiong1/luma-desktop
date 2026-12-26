precision highp float;
varying vec2 v_coords;
uniform vec2 size;
uniform float alpha;
uniform vec4 params;
uniform vec3 contact_weights; // outline, penumbra, extra ambient radius
uniform vec4 profile; // radius, Gaussian falloff and outward Dock normal

float edgeDistance(vec2 position, vec2 halfSize, float corner) {
    float radius = min(corner, min(halfSize.x, halfSize.y));
    vec2 delta = abs(position) - halfSize + radius;
    return length(max(delta, 0.0)) + min(max(delta.x, delta.y), 0.0) - radius;
}

void main() {
    vec2 position = (v_coords - 0.5) * size / params.y;
    vec2 halfSize = (size * 0.5 - params.x) / params.y;
    float edge = edgeDistance(position, halfSize, profile.x);
    bool dock = dot(profile.zw, profile.zw) > 0.5;
    vec2 direction = dock ? profile.zw : vec2(0.0, 1.0);
    float offset = max(0.0, edgeDistance(position - direction * params.w, halfSize,
                                         profile.x + contact_weights.z));
    float ambient = params.z * exp(-profile.y * offset * offset);
    float contact = contact_weights.x * exp(-0.21 * edge * edge);
    if (contact_weights.y > 0.0)
        contact += contact_weights.y * exp(-0.015 * edge * edge);
    // Do not shade the wallpaper seen through translucent window contents.
    float coverage = smoothstep(-0.5, 0.5, edge * params.y);
    // Only the side facing the screen edge casts a Dock shadow.
    if (dock)
        coverage *= smoothstep(0.0, dot(halfSize, abs(direction)), dot(position, direction));
    gl_FragColor = vec4(0.0, 0.0, 0.0, alpha * coverage * (ambient + contact));
}
