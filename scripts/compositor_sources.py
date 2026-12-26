"""Identify the presentation sources in the product under test, including old bundles."""


def presentation_sources(product):
    source = product/'crates/luma-compositor/src'
    modules = ('backend', 'output', 'render') if (source/'backend.rs').is_file() else ('winit',)
    paths = []
    for module in modules:
        # Require each entry point. Optional shaders differ between sealed releases.
        paths.append(source/(module+'.rs'))
        paths.extend(sorted(p for p in (source/module).rglob('*') if p.suffix in ('.rs', '.frag')))
    return tuple(str(path.relative_to(product)) for path in paths)
