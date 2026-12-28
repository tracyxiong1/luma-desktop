# Luma asset inventory

Luma distributes its own artwork, documentation and test fixtures under
[Apache-2.0](../LICENSE) to the extent it holds rights in them. The maintainer
has confirmed permission to distribute these project materials. Third-party
materials retain their original terms. See [third-party notices](../THIRD_PARTY.md)
and the [reviewed checksums](../dependencies/source-materials.sha256).

Font binaries are downloaded separately.

## Artwork and test data

| Asset | Evidence | Review status |
| --- | --- | --- |
| [Desktop screenshot](images/desktop.png) | Captured with [the desktop preview check](../scripts/verify-desktop-preview.py) in a temporary local session using Blue Hour. | The menu bar and Dock contain no open documents or account data. |
| [Blue Hour](../ui/wallpapers/blue-hour.jpg) | ImageGen landscape converted to JPEG. The project retained the generation prompt. | The maintainer confirmed the generation source. |
| [Tide](../ui/wallpapers/tide.png) | ImageGen abstract wallpaper. The original PNG includes a C2PA manifest. | The maintainer confirmed the generation source. Preserve the original provenance record. |
| [Generic application fallback](../ui/icons/application.png) | Used by [the icon provider](../shell/application_icons.py) for missing icons. | The maintainer confirmed it was made for this project. Only the PNG is available for reproduction. |
| Dock and application PNGs | [Dock scene](../shell/DockArtwork.qml), [Dock exporter](../scripts/render-dock-icons.py) and [application exporter](../scripts/render-builtin-icons.py). | 26 Dock and four application PNGs match the project renderers. |
| [Folder and document artwork](../ui/artwork/) | [File icon renderer](../scripts/render-file-icons.py) converts two SVGs to PNGs. | Both PNGs match those source drawings. |
| Document types and window controls | Three [document icons](../ui/icons/), ten [GTK assets](../ui/gtk/themes/Luma/) and four [Qt controls](../ui/qt/icons/hicolor/scalable/actions/). | The SVGs contain local drawing instructions. No external image references were found. |
| [PDF preview fixture](../tests/fixtures/preview-protected.pdf) | [Test page generator](../scripts/preview_fixtures.py) and qpdf 11.3.0. | Three synthetic pages contain page labels and search markers. |

The source records for the two wallpapers establish how they were made.
Generated images may resemble other outputs. See the [OpenAI terms on
content](https://openai.com/policies/terms-of-use/).

Run the offscreen checks from the source root after bootstrap. The file icon
renderer writes PNGs, so run it in a disposable copy and compare the output.

```sh
.local/venv/bin/python scripts/render-builtin-icons.py --check
QT_SCALE_FACTOR=1 .local/venv/bin/python scripts/render-dock-icons.py --check
```

## Fonts fetched during the build

The repository contains the [font lock](../dependencies/fonts/source.json)
and [bootstrap script](../scripts/bootstrap-fonts.py). The fonts are fetched
separately. Retain the original font files, embedded notices and the following
companion files together in any distributed profile.

| Family | Terms for the fonts | File in the profile |
| --- | --- | --- |
| Inter Variable | [SIL Open Font License 1.1](https://openfontlicense.org/open-font-license-official-text/) | `inter/LICENSE.txt` |
| Noto Sans CJK | SIL Open Font License 1.1 | `fonts-noto-cjk/copyright` |
| DejaVu Sans and DejaVu Sans Mono | [Bitstream Vera and DejaVu notices](https://dejavu-fonts.github.io/License.html). Sans Regular and Bold also include the Arev notice from Tavmjong Bah inside the fonts. | `fonts-dejavu-core/copyright` |
| Noto Color Emoji | [SIL Open Font License 1.1](https://github.com/googlefonts/noto-emoji/blob/e20cbc2bbec1926686be9f9bee7d1d2cfa1fea0e/2D/fonts/LICENSE) | `emoji/LICENSE` from the font directory |

The Debian notices distinguish the fonts from the Debian packaging files.
If the fonts are modified or subsetted, recheck the naming and notice
requirements against the actual files before distribution.

Icons resolved from installed desktop entries belong to their respective
applications. Review screenshots separately for logos, user data and open
documents before sharing them.
