"""A scrollable launcher catalog for machines without installed desktop apps."""
from application_model import install_fixture_entry


def grid_catalog(base, root):
    data = base/'grid-data'
    icons = sorted((root/'ui/icons').glob('*.png'))
    if not icons:
        raise ValueError('grid probe requires the bundled application icons')
    for i in range(48):
        install_fixture_entry(data, f'org.luma.GridSample{i:02d}.desktop', f'Sample {i:02d}',
                              ['/usr/bin/true'], visible=True, icon=icons[i % len(icons)])
    return data
