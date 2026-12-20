precision highp float;
varying vec2 v_coords;
uniform vec2 size;
uniform float alpha;
uniform vec4 params;
uniform vec3 profile; // radius, Gaussian falloff and underside-only mask

float edgeDistance(vec2 position, vec2 halfSize) {
    float radius = min(profile.x, min(halfSize.x, halfSize.y));
    vec2 delta = abs(position) - halfSize + radius;
    return length(max(delta, 0.0)) + min(max(delta.x, delta.y), 0.0) - radius;
}

void main() {
    vec2 position = (v_coords - 0.5) * size / params.y;
    vec2 halfSize = (size * 0.5 - params.x) / params.y;
    float edge = edgeDistance(position, halfSize);
    float offset = max(0.0, edgeDistance(position - vec2(0.0, params.w), halfSize));
    float ambient = params.z * exp(-profile.y * offset * offset);
    float contact = 0.13 * exp(-0.21 * edge * edge);
    // Do not shade the wallpaper seen through translucent window contents.
    float coverage = smoothstep(-0.5, 0.5, edge * params.y);
    // Fade around the two lower corners without shading the upper rim.
    if (profile.z > 0.5)
        coverage *= smoothstep(0.0, halfSize.y, position.y);
    gl_FragColor = vec4(0.0, 0.0, 0.0, alpha * coverage * (ambient + contact));
}
