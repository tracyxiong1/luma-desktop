use crate::backend::SceneRenderer;
use smithay::{
    backend::{
        allocator::Fourcc,
        renderer::{
            damage::{Error as DamageError, OutputDamageTracker},
            element::{
                render_elements,
                solid::SolidColorRenderElement,
                surface::{render_elements_from_surface_tree, WaylandSurfaceRenderElement},
                texture::{TextureBuffer, TextureRenderBuffer, TextureRenderElement},
                utils::{CropRenderElement, Relocate, RelocateRenderElement, RescaleRenderElement},
                AsRenderElements, Id, Kind,
            },
            gles::{GlesError, GlesTarget, GlesTexture},
            utils::CommitCounter,
            Bind, Blit, Frame, Offscreen, Renderer, TextureFilter,
        },
    },
    desktop::{PopupManager, Window},
    input::pointer::CursorImageSurfaceData,
    output::Output,
    reexports::wayland_server::{backend::ClientId, Resource},
    utils::{Logical, Physical, Point, Rectangle, Size, Transform},
    wayland::{compositor::with_states, seat::WaylandFocus},
};

use crate::{
    dock_visibility::DockEdge,
    frame_trace::{DamagePixels, FrameRender},
    Luma,
};
use std::{ops::Range, sync::LazyLock};

mod shm_present;
use shm_present::upload_regions;
pub(crate) use shm_present::Presenter;
pub(crate) struct RetainedDockThumbnail {
    size: Size<i32, Physical>,
    texture: TextureBuffer<GlesTexture>,
}

mod backdrop;
mod caption;
mod shadow;
use backdrop::{Backdrop, BackdropKind, BackdropShape};

pub(crate) fn caption_available(renderer: &mut SceneRenderer) -> bool {
    caption::program(renderer).is_some()
}

type CanvasSurface =
    RelocateRenderElement<RescaleRenderElement<WaylandSurfaceRenderElement<SceneRenderer>>>;

render_elements! {
    DesktopElement<=SceneRenderer>;
    Surface=CanvasSurface,
    Tile=SolidColorRenderElement,
    Shadow=smithay::backend::renderer::gles::element::PixelShaderElement,
    WindowShadow=shadow::WindowShadow,
    Output=TextureRenderElement<GlesTexture>,
    Material=smithay::backend::renderer::gles::element::TextureShaderElement,
}

const CLEAR: [f32; 4] = [0.1, 0.1, 0.1, 1.0];
const LOCKED_CLEAR: [f32; 4] = [0.0, 0.0, 0.0, 1.0];
// Reserve the menu surface, shadow and blur positions while a header
// popup is closed. Inserting all three shifts the damage tracker's z
// indices for every window below the menu, including the wallpaper.
static MENU_SLOTS: LazyLock<[Id; 3]> = LazyLock::new(|| std::array::from_fn(|_| Id::new()));

// A passive Dock name contributes a surface and a filtered backdrop.
// Keep the placeholder damage local to the Dock, including on side edges.
static DOCK_HINT_SLOTS: LazyLock<[Id; 2]> = LazyLock::new(|| std::array::from_fn(|_| Id::new()));

fn reserve_slots(
    slots: &[Id],
    position: Point<i32, Physical>,
    clip: Rectangle<i32, Physical>,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    let pixel = Rectangle::new(position, (1, 1).into());
    for id in slots {
        elements.extend(CropRenderElement::from_element(
            DesktopElement::Tile(SolidColorRenderElement::new(
                id.clone(),
                pixel,
                CommitCounter::default(),
                [0.0; 4],
                Kind::Unspecified,
            )),
            1.0,
            clip,
        ));
    }
}

static FULLSCREEN_BACKGROUND_ID: LazyLock<Id> = LazyLock::new(Id::new);
static WORK_CARD_IDS: LazyLock<[Id; crate::grouped_work::MAX_CARDS]> =
    LazyLock::new(|| std::array::from_fn(|_| Id::new()));
static WORK_KEYBOARD_RING: LazyLock<Id> = LazyLock::new(Id::new);
static WORK_SCROLLBAR_IDS: LazyLock<[Id; 2]> = LazyLock::new(|| std::array::from_fn(|_| Id::new()));

struct OffscreenTarget {
    size: Size<i32, Physical>,
    texture: GlesTexture,
    tracker: OutputDamageTracker,
}

#[derive(PartialEq)]
struct RotatedScene {
    output: Output,
    region: Rectangle<i32, Physical>,
    scale: f64,
    transform: Transform,
    locked: bool,
}

struct RotatedTarget {
    scene: RotatedScene,
    buffer: TextureRenderBuffer<GlesTexture>,
    tracker: OutputDamageTracker,
}

pub(crate) struct HostFrame<'a> {
    pub between_passes: Option<&'a mut dyn FnMut()>,
    pub trace: bool,
    pub copy_to_egl: bool,
    pub force_upload: bool,
    pub draw_cursor: bool,
    pub previous_frame: bool,
}

#[derive(Clone, Copy)]
pub(crate) struct Scene<'a> {
    pub windows: &'a [Window],
    pub omitted_clients: &'a [ClientId],
}

impl Scene<'_> {
    fn omits(&self, window: &Window) -> bool {
        !self.omitted_clients.is_empty()
            && window
                .wl_surface()
                .and_then(|surface| surface.client())
                .is_some_and(|client| self.omitted_clients.contains(&client.id()))
    }
}

#[derive(Default)]
pub(crate) struct Canvas {
    host: Option<(Size<i32, Physical>, OutputDamageTracker)>,
    retain_host: bool,
    retained_host: Option<OffscreenTarget>,
    presenter: Option<Presenter>,
    rotated: Option<RotatedTarget>,
    backdrop: Backdrop,
}

impl Canvas {
    pub(crate) fn new(retain_host: bool, presenter: Option<Presenter>) -> Self {
        Self {
            retain_host,
            presenter,
            ..Self::default()
        }
    }

    pub(crate) fn backdrop_available(&self) -> bool {
        self.backdrop.available()
    }

    pub(crate) fn render(
        &mut self,
        state: &Luma,
        scene: Scene<'_>,
        renderer: &mut SceneRenderer,
        framebuffer: &mut GlesTarget<'_>,
        size: Size<i32, Physical>,
        mut host: HostFrame<'_>,
    ) -> FrameRender {
        let mut elements = Vec::new();
        let host_region = Rectangle::from_size(size);
        let locked = state.session_locked();
        let clear = if locked { LOCKED_CLEAR } else { CLEAR };
        if let Some((surface, position, output)) = (host.draw_cursor && !locked)
            .then(|| state.cursor.scene_surface())
            .flatten()
            .zip(state.pointer_host_position())
            .zip(state.cursor_output())
            .map(|((surface, position), output)| (surface, position, output))
        {
            let hotspot = with_states(surface, |states| {
                states
                    .data_map
                    .get::<CursorImageSurfaceData>()
                    .map_or_else(Point::default, |data| data.lock().unwrap().hotspot)
            });
            let scale = output.current_scale().fractional_scale();
            let origin = position - hotspot.to_f64().to_physical(scale);
            let limit = f64::from(size.w.max(size.h)) + 32768.0;
            if origin.x.abs().max(origin.y.abs()) < limit {
                let origin = origin.to_i32_round();
                let surfaces: Vec<WaylandSurfaceRenderElement<SceneRenderer>> =
                    render_elements_from_surface_tree(
                        renderer,
                        surface,
                        (0, 0),
                        1.0,
                        1.0,
                        Kind::Cursor,
                    );
                elements.extend(surfaces.into_iter().filter_map(|element| {
                    let scaled = RescaleRenderElement::from_element(element, (0, 0).into(), scale);
                    let placed =
                        RelocateRenderElement::from_element(scaled, origin, Relocate::Relative);
                    CropRenderElement::from_element(
                        DesktopElement::Surface(placed),
                        1.0,
                        host_region,
                    )
                }));
            }
        }
        let mut used_rotated_target = false;
        let mut rotated_damage = None;
        let mut used_materials = [false; BackdropKind::COUNT];
        for (output, region) in state.host_output_regions() {
            let transform = output.current_transform();
            let scale = output.current_scale().fractional_scale();
            if transform == Transform::Normal {
                let start = elements.len();
                let materials =
                    output_elements(state, output, region, scene, renderer, &mut elements);
                self.compose_backdrops(
                    renderer,
                    (&mut elements, start),
                    materials,
                    (output, region),
                    scale,
                    &mut used_materials,
                );
                continue;
            }
            // Compose in logical orientation first so clients retain their own
            // buffer transforms. Rotate the completed texture into this host region.
            used_rotated_target = true;
            let extent = transform.transform_size(region.size);
            let rotated_scene = RotatedScene {
                output: output.clone(),
                region,
                scale,
                transform,
                locked,
            };
            if self
                .rotated
                .as_ref()
                .is_none_or(|current| current.scene != rotated_scene)
            {
                let texture = renderer
                    .create_buffer(Fourcc::Abgr8888, (extent.w, extent.h).into())
                    .unwrap();
                self.rotated = Some(RotatedTarget {
                    scene: rotated_scene,
                    buffer: TextureRenderBuffer::from_texture(
                        renderer,
                        texture,
                        1,
                        transform.invert(),
                        None,
                    ),
                    tracker: OutputDamageTracker::new(extent, 1.0, Transform::Normal),
                });
            }
            let offscreen = Rectangle::from_size(extent);
            let mut layer = Vec::new();
            let materials = output_elements(state, output, offscreen, scene, renderer, &mut layer);
            self.compose_backdrops(
                renderer,
                (&mut layer, 0),
                materials,
                (output, offscreen),
                scale,
                &mut used_materials,
            );
            let target = self.rotated.as_mut().unwrap();
            // The outer scene consumes damage from the stable rotated texture.
            // The texture element inverts its transform for damage coordinates.
            // For a quarter-turn the opposite rotation differs by a half-turn.
            let damage_to_buffer = match transform {
                Transform::_90 | Transform::_270 => Transform::_180,
                _ => Transform::Normal,
            };
            target
                .buffer
                .render()
                .draw(|texture| {
                    let mut framebuffer = renderer.bind(texture).map_err(DamageError::Rendering)?;
                    let damage = target
                        .tracker
                        .render_output(renderer, &mut framebuffer, 1, &layer, clear)?
                        .damage;
                    if host.trace {
                        let area = |size: Size<i32, Physical>| size.w as u64 * size.h as u64;
                        let pixels = rotated_damage.get_or_insert(DamagePixels {
                            target_pixels: 0,
                            damaged_pixels: 0,
                        });
                        pixels.target_pixels += area(extent);
                        pixels.damaged_pixels += damage
                            .into_iter()
                            .flatten()
                            .map(|rect| area(rect.size))
                            .sum::<u64>();
                    }
                    Ok::<_, DamageError<GlesError>>(
                        damage
                            .into_iter()
                            .flatten()
                            .map(|rect| {
                                let rect = damage_to_buffer.transform_rect_in(*rect, &extent);
                                Rectangle::new(
                                    (rect.loc.x, rect.loc.y).into(),
                                    (rect.size.w, rect.size.h).into(),
                                )
                            })
                            .collect(),
                    )
                })
                .unwrap();
            let rotated = TextureRenderElement::from_texture_render_buffer(
                region.loc.to_f64(),
                &target.buffer,
                None,
                None,
                Some(region.size.to_logical(1)),
                Kind::Unspecified,
            );
            elements.extend(CropRenderElement::from_element(
                DesktopElement::Output(rotated),
                1.0,
                region,
            ));
        }
        if !used_rotated_target {
            self.rotated = None;
        }
        let backdrop_filters = self.backdrop.finish_frame();
        // Only ordinary scenes can reuse damage from an earlier frame.
        // Generated decorations and the protected lock need fresh pixels.
        let ordinary = !locked
            && state.overview.scene.is_none()
            && !state.grouped_work.enabled
            && state.tile_preview.is_none()
            && state.dock_thumbnail.is_none();
        // The single offscreen framebuffer retains its pixels. Reuse it
        // only when no protected scene or intermediate capture intervened.
        // Direct material layers get fresh texture IDs on every draw. The
        // damage tracker invalidates both their old and new bounds, including
        // transitions to and from the cached texture.
        let reuse = host.previous_frame && ordinary;
        if let Some(progress) = host.between_passes.take() {
            progress();
        }
        let trace_damage = host.trace && reuse;
        // The private software presenter can also upload a complete overview.
        // Keep its target warm, but never reuse damage across this transition.
        let overview = !locked
            && state.overview.scene.is_some()
            && self.presenter.is_some()
            && !host.copy_to_egl
            && state.space.outputs().count() == 1
            && !used_rotated_target;
        if self.retain_host && (ordinary || overview) && backdrop_filters.is_none() {
            let split = state
                .host_output_regions()
                .nth(1)
                .map(|(_, region)| region.loc.x);
            match self.render_retained_host(
                renderer,
                framebuffer,
                &elements,
                (size, split),
                host,
                ordinary,
            ) {
                Ok((retained_host_damage, host_shm_pixels)) => {
                    return FrameRender {
                        output_damage: Some(host_region),
                        bands: None,
                        damage_areas: None,
                        headless_export: None,
                        headless_skip: None,
                        rotated_damage,
                        retained_host_damage,
                        host_shm_pixels,
                        backdrop_filters,
                    };
                }
                Err(error) => {
                    tracing::warn!(%error, "Retained host scene unavailable, repainting directly");
                    self.retain_host = false;
                }
            }
        }
        self.retained_host = None;
        if self
            .host
            .as_ref()
            .is_none_or(|(current, _)| *current != size)
        {
            self.host = Some((
                size,
                OutputDamageTracker::new(size, 1.0, Transform::Flipped180),
            ));
        }
        let result = self
            .host
            .as_mut()
            .unwrap()
            .1
            .render_output(renderer, framebuffer, usize::from(reuse), &elements, clear)
            .unwrap();
        // Compare the tracker rectangles with the single readback region
        // before pending damage from earlier frames is folded in.
        let area = |rect: &Rectangle<i32, Physical>| rect.size.w as u64 * rect.size.h as u64;
        let damage_rect_pixels =
            trace_damage.then(|| result.damage.into_iter().flatten().map(area).sum());
        let output_damage = if reuse {
            result
                .damage
                .into_iter()
                .flatten()
                .copied()
                .reduce(|a, b| a.merge(b))
        } else {
            Some(host_region)
        };
        let bands = output_damage
            .filter(|bounds| reuse && area(bounds) >= 512 * 1024)
            .and_then(|bounds| damage_bands(size, result.damage?, area(&bounds)));
        FrameRender {
            output_damage,
            bands,
            damage_areas: damage_rect_pixels
                .map(|pixels| (pixels, output_damage.as_ref().map_or(0, area))),
            headless_export: None,
            headless_skip: None,
            rotated_damage,
            retained_host_damage: None,
            host_shm_pixels: None,
            backdrop_filters,
        }
    }

    fn render_retained_host(
        &mut self,
        renderer: &mut SceneRenderer,
        framebuffer: &mut GlesTarget<'_>,
        elements: &[CropRenderElement<DesktopElement>],
        (size, split): (Size<i32, Physical>, Option<i32>),
        host: HostFrame<'_>,
        track_changes: bool,
    ) -> Result<(Option<DamagePixels>, Option<u64>), DamageError<GlesError>> {
        if self
            .retained_host
            .as_ref()
            .is_none_or(|scene| scene.size != size)
        {
            self.retained_host = Some(OffscreenTarget {
                size,
                texture: renderer
                    .create_buffer(Fourcc::Abgr8888, (size.w, size.h).into())
                    .map_err(DamageError::Rendering)?,
                tracker: OutputDamageTracker::new(size, 1.0, Transform::Flipped180),
            });
        }
        let scene = self.retained_host.as_mut().unwrap();
        let mut target = renderer
            .bind(&mut scene.texture)
            .map_err(DamageError::Rendering)?;
        // Generated tiles have no per-frame commit history. Invalidate the
        // preceding scene and do not retain the overview's element history.
        let mut scratch;
        let tracker = if track_changes {
            &mut scene.tracker
        } else {
            scene.tracker = OutputDamageTracker::new(size, 1.0, Transform::Flipped180);
            scratch = OutputDamageTracker::new(size, 1.0, Transform::Flipped180);
            &mut scratch
        };
        let result = tracker.render_output(renderer, &mut target, 1, elements, CLEAR)?;
        let traced = host.trace.then(|| DamagePixels {
            target_pixels: size.w as u64 * size.h as u64,
            damaged_pixels: result
                .damage
                .into_iter()
                .flatten()
                .map(|rect| rect.size.w as u64 * rect.size.h as u64)
                .sum(),
        });
        if let Some(shm) = self.presenter.as_mut().filter(|_| !host.copy_to_egl) {
            let changed = result.damage.map_or(&[][..], Vec::as_slice);
            let regions = upload_regions(size, split, changed, host.force_upload);
            match shm.present(renderer, &target, regions, size) {
                Ok(pixels) => return Ok((traced, Some(pixels))),
                Err(error) => {
                    tracing::warn!(%error, "Xvfb SHM presentation failed, using EGL");
                    self.presenter = None;
                }
            }
        }
        // The host swapchain has unknown buffer age. Install a fresh full
        // copy, including when the retained scene had no new damage.
        let _ = renderer
            .render(framebuffer, size, Transform::Flipped180)
            .and_then(|frame| frame.finish())
            .map_err(DamageError::Rendering)?;
        let region = Rectangle::from_size(size);
        renderer
            .blit(&target, framebuffer, region, region, TextureFilter::Nearest)
            .map_err(DamageError::Rendering)?;
        Ok((traced, None))
    }

    fn compose_backdrops(
        &mut self,
        renderer: &mut SceneRenderer,
        scene: (&mut Vec<CropRenderElement<DesktopElement>>, usize),
        materials: Vec<(Range<usize>, BackdropShape)>,
        output: (&Output, Rectangle<i32, Physical>),
        scale: f64,
        used: &mut [bool; BackdropKind::COUNT],
    ) {
        let (elements, start) = scene;
        // All backdrops sample the same unfiltered scene.
        let layers = materials
            .into_iter()
            .filter_map(|(range, mut shape)| {
                if matches!(shape.kind, BackdropKind::Application(_)) {
                    shape.kind = BackdropKind::next_application(used)?;
                }
                let layers = self.backdrop.layer(
                    renderer,
                    &elements[start..range.start],
                    &elements[range.end..],
                    output,
                    &shape,
                    scale,
                )?;
                if layers.is_empty() {
                    return None;
                }
                used[shape.kind.index()] = true;
                Some((range.end, layers))
            })
            .collect::<Vec<_>>();
        for (index, layers) in layers.into_iter().rev() {
            elements.splice(index..index, layers);
        }
    }
}

fn output_elements(
    state: &Luma,
    output: &Output,
    clip: Rectangle<i32, Physical>,
    window_scene: Scene<'_>,
    renderer: &mut SceneRenderer,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) -> Vec<(Range<usize>, BackdropShape)> {
    let logical = state.space.output_geometry(output).unwrap();
    let scale = output.current_scale().fractional_scale();
    if state.session_locked() {
        if let Some(surface) = state.lock_surface(output) {
            let surfaces = render_elements_from_surface_tree(
                renderer,
                surface,
                (0, 0),
                1.0,
                1.0,
                Kind::Unspecified,
            );
            append_surfaces(surfaces, scale, clip, elements);
        }
        return Vec::new();
    }
    if let Some(scene) = state.overview.scene.as_ref() {
        let primary = state.space.outputs().next() == Some(output);
        for status in window_scene.windows.iter().rev().filter(|window| {
            (primary && (state.is_overview_status(window) || state.is_notification(window)))
                || (state.is_screencast_indicator(window)
                    && state.window_is_presented_on(window, output, None))
        }) {
            append_window(
                state,
                status,
                logical,
                scale,
                (clip, None),
                renderer,
                elements,
            );
        }
        if let Some(board) = scene.boards.iter().find(|board| &board.output == output) {
            overview_elements(
                state,
                scene,
                board,
                (scale, clip),
                window_scene,
                renderer,
                elements,
            );
        }
        return Vec::new();
    }
    let fullscreen =
        state.foreground_fullscreen_omitting(output, |window| window_scene.omits(window));
    let mut materials = Vec::new();
    let desktop_popup = state.desktop_items_popup_on(output, fullscreen.as_ref());
    if let Some((window, active)) = desktop_popup {
        let root = window.toplevel().unwrap().wl_surface();
        if let Some((popup, offset)) =
            PopupManager::popups_for_surface(root).find(|(popup, _)| popup.wl_surface() == active)
        {
            // Lift only the active menu above applications. The grid stays
            // behind them and the same popup is omitted from its normal layer.
            let location = state.space.element_location(window).unwrap() + offset
                - popup.geometry().loc
                - logical.loc;
            let popup_start = elements.len();
            let surfaces = render_elements_from_surface_tree(
                renderer,
                active,
                location.to_physical(1),
                1.0,
                1.0,
                Kind::Unspecified,
            );
            append_surfaces(surfaces, scale, clip, elements);
            // The lifted menu bypasses the normal popup pass. Sample the
            // desktop and applications underneath it, excluding its shadow.
            if let Some(radius) = state
                .popup_material_radius
                .filter(|_| popup_start < elements.len())
            {
                let bounds = Rectangle::new(
                    state.space.element_location(window).unwrap() + offset,
                    popup.geometry().size,
                );
                let pixels = output_pixels(bounds, logical.loc, clip.loc, scale);
                shadow::append(
                    renderer,
                    window,
                    pixels,
                    clip,
                    scale,
                    shadow::Style::Popup(radius),
                    elements,
                );
                materials.push((
                    popup_start..elements.len(),
                    BackdropShape {
                        kind: BackdropKind::popup(state.popup_grid),
                        bounds: pixels,
                        corner_radius: radius,
                        clips: Vec::new(),
                    },
                ));
            }
        }
    }
    let thumbnail = state
        .dock_thumbnail_region()
        .filter(|(_, target, _)| !window_scene.omits(target));
    let popup_material = state
        .popup_material_radius
        .filter(|_| state.space.outputs().next() == Some(output))
        .and_then(|radius| {
            if let Some((root, popup)) = state.active_shell_popup() {
                return Some((radius, root, popup.clone(), false));
            }
            // Passive hints do not take a menu grab. Only consider empty
            // input regions on popups belonging to the two Shell panels.
            window_scene.windows.iter().find_map(|window| {
                if !state.is_menu_bar(window) && !state.is_dock(window) {
                    return None;
                }
                let root = window.toplevel()?.wl_surface();
                let (popup, _) = PopupManager::popups_for_surface(root).find(|(popup, _)| {
                    with_states(popup.wl_surface(), |states| {
                        states
                            .cached_state
                            .get::<smithay::wayland::compositor::SurfaceAttributes>()
                            .current()
                            .input_region
                            .as_ref()
                            .is_some_and(|r| r.rects.is_empty())
                    })
                })?;
                Some((10, root, popup.wl_surface().clone(), true))
            })
        });
    if let Some(preview) = state.tile_preview.as_ref().filter(|p| &p.output == output) {
        let mut rect = preview.rect;
        rect.loc -= logical.loc;
        let mut pixels = rect.to_physical_precise_round(scale);
        pixels.loc += clip.loc;
        let color = if preview.refusal.is_some() {
            [0.31, 0.04, 0.06, 0.34]
        } else {
            [0.05, 0.18, 0.32, 0.34]
        };
        elements.extend(CropRenderElement::from_element(
            DesktopElement::Tile(SolidColorRenderElement::new(
                preview.id.clone(),
                pixels,
                smithay::backend::renderer::utils::CommitCounter::default(),
                color,
                Kind::Unspecified,
            )),
            1.0,
            clip,
        ));
    }
    if let Some(rail) = state.grouped_work_rail(output) {
        let fill = |elements: &mut Vec<_>, id: &Id, bounds, color| {
            elements.extend(CropRenderElement::from_element(
                DesktopElement::Tile(SolidColorRenderElement::new(
                    id.clone(),
                    bounds,
                    CommitCounter::default(),
                    color,
                    Kind::Unspecified,
                )),
                1.0,
                clip,
            ));
        };
        if let Some((track, thumb)) = rail.scrollbar() {
            for (index, (rect, color)) in [
                (thumb, [0.57, 0.64, 0.76, 1.0]),
                (track, [0.19, 0.24, 0.33, 1.0]),
            ]
            .into_iter()
            .enumerate()
            {
                fill(
                    elements,
                    &WORK_SCROLLBAR_IDS[index],
                    output_pixels(rect, logical.loc, clip.loc, scale),
                    color,
                );
            }
        }
        for (index, card) in rail.cards.iter().enumerate() {
            if window_scene.omits(&card.window) {
                continue;
            }
            let bounds = output_pixels(card.rect, logical.loc, clip.loc, scale);
            let inset = (scale * 5.0).round() as i32;
            let viewport = Rectangle::new(
                bounds.loc + Point::from((inset, inset)),
                (bounds.size.w - 2 * inset, bounds.size.h - 2 * inset).into(),
            );
            render_thumbnail(renderer, &card.window, viewport, clip, elements);
            let selected = rail.card_selected(card);
            let background = if selected {
                let inset = (scale * 2.0).round() as i32;
                Rectangle::new(
                    bounds.loc + Point::from((inset, inset)),
                    (bounds.size.w - 2 * inset, bounds.size.h - 2 * inset).into(),
                )
            } else {
                bounds
            };
            fill(
                elements,
                &WORK_CARD_IDS[index],
                background,
                [0.09, 0.13, 0.21, 1.0],
            );
            if selected {
                fill(
                    elements,
                    &WORK_KEYBOARD_RING,
                    bounds,
                    [0.36, 0.57, 0.99, 1.0],
                );
            }
        }
    }
    let menu_owner = state.menu_decoration_owner();
    for window in window_scene.windows.iter().rev().filter(|w| {
        !window_scene.omits(w)
            && (state.window_is_presented_on(w, output, fullscreen.as_ref())
                || (state.workspaces.desktop_shown
                    && window_scene.omitted_clients.is_empty()
                    && state.slide_offset(w, output).is_some()))
    }) {
        // Shift the render origin for surfaces, blur clips and shadows together.
        let mut logical = logical;
        logical.loc.x -= state.slide_offset(window, output).unwrap_or(0);
        let thumbnail = thumbnail.filter(|(dock, _, _)| *dock == window);
        let paint_thumbnail = |renderer: &mut SceneRenderer, elements: &mut Vec<_>| {
            if let Some((_, target, viewport)) = thumbnail {
                let pixels = output_pixels(viewport, logical.loc, clip.loc, scale);
                append_thumbnail(state, renderer, target, pixels, clip, elements);
            }
        };
        let dock_fit = state
            .is_dock(window)
            .then(|| state.presentation_fit(window))
            .flatten();
        let paint_dock_previews = |renderer: &mut SceneRenderer, elements: &mut Vec<_>| {
            // A request to omit an application also omits its retained
            // presentation in the Dock, including detached XWayland buffers.
            if !window_scene.omitted_clients.is_empty() {
                return;
            }
            for (target, viewport, strip) in state.minimized_dock_preview_regions(window) {
                let strip = dock_fit.map_or(strip, |fit| fit.projected_rect(strip));
                let viewport = dock_fit.map_or(viewport, |fit| fit.projected_rect(viewport));
                let destination = output_pixels(strip, logical.loc, clip.loc, scale);
                let viewport = output_pixels(viewport, logical.loc, clip.loc, scale);
                if let Some(clipped) = destination.intersection(clip) {
                    append_thumbnail(state, renderer, target, viewport, clipped, elements);
                }
            }
        };
        let reserve_popup_slots = |elements: &mut Vec<_>| {
            if state.is_menu_bar(window) {
                reserve_slots(&*MENU_SLOTS, clip.loc, clip, elements);
            } else if state.is_dock(window)
                && dock_fit.is_none()
                && state.dock_material_radius.is_some()
            {
                let dock = state.space.element_geometry(window).unwrap();
                let pixels = output_pixels(dock, logical.loc, clip.loc, scale);
                if let Some(area) = pixels.intersection(clip) {
                    let center = area.loc + Point::from((area.size.w / 2, area.size.h / 2));
                    reserve_slots(&*DOCK_HINT_SLOTS, center, clip, elements);
                }
            }
        };
        let window_start = elements.len();
        let caption = state.system_caption_rect(window);
        let start;
        if desktop_popup.is_some_and(|(root, _)| root == window) {
            start = elements.len();
            let location =
                state.space.element_location(window).unwrap() - window.geometry().loc - logical.loc;
            let surfaces = render_elements_from_surface_tree(
                renderer,
                window.toplevel().unwrap().wl_surface(),
                location.to_physical(1),
                1.0,
                1.0,
                Kind::Unspecified,
            );
            append_surfaces(surfaces, scale, clip, elements);
        } else if let Some((radius, root, active, passive)) =
            popup_material.as_ref().filter(|(_, root, _, _)| {
                dock_fit.is_none()
                    && window
                        .toplevel()
                        .is_some_and(|top| top.wl_surface() == *root)
            })
        {
            let (radius, root, passive) = (*radius, *root, *passive);
            let window_position = state.space.element_location(window).unwrap();
            // Keep Smithay's popup order and position, but track the exact
            // authorized popup separately from the toplevel and its peers.
            for (popup, offset) in PopupManager::popups_for_surface(root) {
                let popup_start = elements.len();
                let selected = popup.wl_surface() == active;
                if selected {
                    paint_thumbnail(renderer, elements);
                }
                let geometry = popup.geometry();
                let location = window_position + offset - geometry.loc - logical.loc;
                let surfaces = render_elements_from_surface_tree(
                    renderer,
                    popup.wl_surface(),
                    location.to_physical(1),
                    1.0,
                    1.0,
                    Kind::Unspecified,
                );
                append_surfaces(surfaces, scale, clip, elements);
                if selected && popup_start < elements.len() {
                    let mut bounds = Rectangle::new(window_position + offset, geometry.size);
                    let header_hint = passive && state.is_menu_bar(window);
                    if header_hint {
                        // TopPanel.qml puts the pointer above the rounded face.
                        if bounds.size.w >= 40 {
                            bounds.loc.y += 6;
                            bounds.size.h -= 6;
                        }
                    } else if passive {
                        // Shell.qml draws its own shadow and a six-pixel pointer.
                        // Keep both outside the rounded backdrop.
                        bounds.loc += Point::from((5, 5));
                        bounds.size.w -= 10;
                        bounds.size.h -= 10;
                        match state.dock_edge {
                            DockEdge::Left => {
                                bounds.loc.x += 6;
                                bounds.size.w -= 6;
                            }
                            DockEdge::Right => bounds.size.w -= 6,
                            DockEdge::Bottom if bounds.size.w >= 40 => bounds.size.h -= 6,
                            DockEdge::Bottom => {}
                        }
                    }
                    if bounds.size.w <= 0 || bounds.size.h <= 0 {
                        continue;
                    }
                    let mut child = None;
                    if let Some((surface, columns)) = &state.popup_columns {
                        if !passive
                            && surface == active
                            && state.is_menu_bar(window)
                            && bounds.size.w == 2 * columns.width
                            && columns.left_height <= bounds.size.h
                            && columns.right_top < bounds.size.h
                            && columns.right_top + columns.right_height <= bounds.size.h
                        {
                            bounds.size.w = columns.width;
                            let mut right = bounds;
                            right.loc.x += columns.width;
                            right.loc.y += columns.right_top;
                            right.size.h = if columns.right_height > 0 {
                                columns.right_height
                            } else {
                                right.size.h - columns.right_top
                            };
                            child = Some((BackdropKind::Submenu, right));
                            bounds.size.h = columns.left_height;
                        }
                    }
                    let mut faces = Vec::with_capacity(2);
                    for (kind, face) in
                        std::iter::once((BackdropKind::popup(state.popup_grid), bounds))
                            .chain(child)
                    {
                        let pixels = output_pixels(face, logical.loc, clip.loc, scale);

                        // Keep the shadow in the popup's own range so it never
                        // contributes to its blur, or shades the parent menu bar.
                        let mut shadow_clip = clip;
                        if state.is_menu_bar(window) {
                            let bar = Rectangle::new(window_position, window.geometry().size);
                            let bar = output_pixels(bar, logical.loc, clip.loc, scale);
                            let top = (bar.loc.y + bar.size.h - clip.loc.y).clamp(0, clip.size.h);
                            shadow_clip.loc.y += top;
                            shadow_clip.size.h -= top;
                        }
                        if header_hint {
                            let top =
                                (pixels.loc.y - shadow_clip.loc.y).clamp(0, shadow_clip.size.h);
                            shadow_clip.loc.y += top;
                            shadow_clip.size.h -= top;
                        }
                        if (!passive || header_hint) && shadow_clip.size.h > 0 {
                            shadow::append(
                                renderer,
                                window,
                                pixels,
                                shadow_clip,
                                scale,
                                if header_hint {
                                    shadow::Style::HeaderHint(radius)
                                } else {
                                    shadow::Style::Popup(radius)
                                },
                                elements,
                            );
                        }
                        faces.push((kind, pixels));
                    }
                    // Both filters sample the scene behind both shadows.
                    for (kind, pixels) in faces {
                        materials.push((
                            popup_start..elements.len(),
                            BackdropShape {
                                kind,
                                bounds: pixels,
                                corner_radius: radius,
                                clips: Vec::new(),
                            },
                        ));
                    }
                }
            }
            if elements.len() == window_start {
                reserve_popup_slots(elements);
            }
            start = elements.len();
            paint_dock_previews(renderer, elements);
            let location = window_position - window.geometry().loc - logical.loc;
            let surfaces = render_elements_from_surface_tree(
                renderer,
                root,
                location.to_physical(1),
                1.0,
                1.0,
                Kind::Unspecified,
            );
            append_surfaces(surfaces, scale, clip, elements);
        } else {
            reserve_popup_slots(elements);
            start = elements.len();
            paint_thumbnail(renderer, elements);
            paint_dock_previews(renderer, elements);
            let inset = caption
                .filter(|_| window.x11_surface().is_some())
                .map(|bar| {
                    let pixels = output_pixels(bar, logical.loc, clip.loc, scale);
                    pixels.loc.y + pixels.size.h
                });
            append_window(
                state,
                window,
                logical,
                scale,
                (clip, inset),
                renderer,
                elements,
            );
        }
        if let Some(frame) = caption {
            let pixels = output_pixels(frame, logical.loc, clip.loc, scale);
            // Client popups and subsurfaces retain their original stacking.
            // A caption sits behind its own surfaces but above the window's
            // shadow and every lower window. It never enters a private
            // window-only snapshot or a lock-screen scene.
            let active =
                state.active_window.as_ref() == Some(window) || menu_owner.as_ref() == Some(window);
            caption::append(
                state,
                window,
                pixels,
                (clip, scale),
                active,
                renderer,
                elements,
            );
        }
        let material = if state.menu_bar_material && state.is_menu_bar(window) {
            Some((BackdropKind::MenuBar, 0))
        } else {
            state
                .dock_material_radius
                .filter(|_| state.is_dock(window))
                .map(|radius| (BackdropKind::Dock, radius))
        };
        if let Some((kind, corner_radius)) = material.filter(|_| start < elements.len()) {
            let geometry = state.space.element_geometry(window).unwrap();
            let geometry = dock_fit.map_or(geometry, |fit| fit.projected_rect(geometry));
            let corner_radius = dock_fit.map_or(corner_radius, |fit| {
                (f64::from(corner_radius) * fit.scale).round() as u32
            });
            // A menu popup can have a separate backdrop. Exclude the popup
            // from the bar's sampling margin just as when it is opaque.
            let sample_start = if matches!(kind, BackdropKind::MenuBar) {
                window_start
            } else {
                start
            };
            let bounds = output_pixels(geometry, logical.loc, clip.loc, scale);
            // Include the shadow in the Dock range so it never feeds its own blur.
            if matches!(kind, BackdropKind::Dock) {
                shadow::append(
                    renderer,
                    window,
                    bounds,
                    clip,
                    scale,
                    shadow::Style::Dock(corner_radius, state.dock_edge),
                    elements,
                );
            }
            materials.push((
                sample_start..elements.len(),
                BackdropShape {
                    kind,
                    bounds,
                    corner_radius,
                    clips: Vec::new(),
                },
            ));
        } else if state.background_effects.enabled()
            && fullscreen.is_none()
            && start < elements.len()
            && !state.is_shell(window)
        {
            if let Some(top) = window.toplevel() {
                let origin = state.space.element_location(window).unwrap() - window.geometry().loc;
                let clips: Vec<_> = crate::background_effect::committed_region(top.wl_surface())
                    .into_iter()
                    .filter_map(|mut rect| {
                        rect.loc += origin;
                        output_pixels(rect, logical.loc, clip.loc, scale).intersection(clip)
                    })
                    .collect();
                if let Some(bounds) = clips.iter().copied().reduce(Rectangle::merge) {
                    materials.push((
                        start..elements.len(),
                        BackdropShape {
                            kind: BackdropKind::Application(0),
                            bounds,
                            corner_radius: 0,
                            clips,
                        },
                    ));
                }
            }
        }
        if fullscreen.is_none()
            && start < elements.len()
            && window.toplevel().is_some()
            && !state.is_shell(window)
            && state.presentation_fit(window).is_none()
        {
            if let Some(geometry) = state.space.element_geometry(window) {
                shadow::append(
                    renderer,
                    window,
                    output_pixels(
                        caption.map_or(geometry, |frame| geometry.merge(frame)),
                        logical.loc,
                        clip.loc,
                        scale,
                    ),
                    clip,
                    scale,
                    shadow::Style::Window(
                        state.active_window.as_ref() == Some(window)
                            || menu_owner.as_ref() == Some(window),
                        match state.trusted_root_desktop(window) {
                            Some(
                                "org.luma.Files.desktop"
                                | "org.luma.Settings.desktop"
                                | "org.luma.Notes.desktop",
                            ) => 20.0,
                            _ => 14.0,
                        },
                    ),
                    elements,
                );
            }
        }
    }
    if fullscreen.is_some() {
        elements.extend(CropRenderElement::from_element(
            DesktopElement::Tile(SolidColorRenderElement::new(
                FULLSCREEN_BACKGROUND_ID.clone(),
                clip,
                smithay::backend::renderer::utils::CommitCounter::default(),
                [0.0, 0.0, 0.0, 1.0],
                Kind::Unspecified,
            )),
            1.0,
            clip,
        ));
    }
    materials
}

fn output_pixels(
    mut geometry: Rectangle<i32, Logical>,
    origin: Point<i32, Logical>,
    destination: Point<i32, Physical>,
    scale: f64,
) -> Rectangle<i32, Physical> {
    geometry.loc -= origin;
    let mut pixels = geometry.to_physical_precise_round(scale);
    pixels.loc += destination;
    pixels
}

fn append_window(
    state: &Luma,
    window: &Window,
    logical: Rectangle<i32, Logical>,
    scale: f64,
    (clip, content_top): (Rectangle<i32, Physical>, Option<i32>),
    renderer: &mut SceneRenderer,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    // Exclude only the XWM-owned strip, leaving the actual client origin
    // unchanged. The compositor paints the title once, including its corners.
    let mut content_clip = clip;
    if let Some(top) = content_top {
        let dy = (top - clip.loc.y).clamp(0, clip.size.h);
        content_clip.loc.y += dy;
        content_clip.size.h -= dy;
        if content_clip.size.h == 0 {
            return;
        }
    }
    let origin = state.space.element_location(window).unwrap() - window.geometry().loc;
    if let Some(fit) = state.presentation_fit(window) {
        let Some(fit_clip) =
            output_pixels(fit.bounds, logical.loc, clip.loc, scale).intersection(content_clip)
        else {
            return;
        };
        let offset =
            (fit.project(origin.to_f64()) - logical.loc.to_f64()).to_physical_precise_round(scale);
        let surfaces = window.render_elements(renderer, (0, 0).into(), 1.0.into(), 1.0);
        append_surfaces_at(
            surfaces,
            scale * fit.scale,
            fit_clip,
            clip.loc + offset,
            elements,
        );
        return;
    }
    let location = origin - logical.loc;
    let surfaces = window.render_elements(renderer, location.to_physical(1), 1.0.into(), 1.0);
    append_surfaces_at(surfaces, scale, content_clip, clip.loc, elements);
}

fn append_surfaces(
    surfaces: Vec<WaylandSurfaceRenderElement<SceneRenderer>>,
    scale: f64,
    clip: Rectangle<i32, Physical>,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    append_surfaces_at(surfaces, scale, clip, clip.loc, elements);
}

fn append_surfaces_at(
    surfaces: Vec<WaylandSurfaceRenderElement<SceneRenderer>>,
    scale: f64,
    clip: Rectangle<i32, Physical>,
    origin: Point<i32, Physical>,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    elements.extend(surfaces.into_iter().filter_map(|surface| {
        let scaled = RescaleRenderElement::from_element(surface, (0, 0).into(), scale);
        let translated = RelocateRenderElement::from_element(scaled, origin, Relocate::Relative);
        CropRenderElement::from_element(DesktopElement::Surface(translated), 1.0, clip)
    }));
}

fn overview_elements(
    state: &Luma,
    scene: &crate::overview::Scene,
    board: &crate::overview::Board,
    (scale, clip): (f64, Rectangle<i32, Physical>),
    window_scene: Scene<'_>,
    renderer: &mut SceneRenderer,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    let logical = board.area();
    let fill = |elements: &mut Vec<_>, id: &Id, rect, color| {
        elements.extend(CropRenderElement::from_element(
            DesktopElement::Tile(SolidColorRenderElement::new(
                id.clone(),
                rect,
                CommitCounter::default(),
                color,
                Kind::Unspecified,
            )),
            1.0,
            clip,
        ));
    };
    let physical = |mut rect: Rectangle<i32, Logical>| {
        rect.loc -= logical.loc;
        let mut pixels = rect.to_physical_precise_round(scale);
        pixels.loc += clip.loc;
        pixels
    };
    let inset = |rect: Rectangle<i32, Physical>, pixels: i32| {
        Rectangle::new(
            rect.loc + Point::from((pixels, pixels)),
            (rect.size.w - 2 * pixels, rect.size.h - 2 * pixels).into(),
        )
    };
    let drop_color = [0.38, 0.92, 0.72, 1.0];
    let drag = state.overview_drag_preview(board);
    if let Some(preview) = &drag {
        if let Some(card) = scene.slots[preview.slot]
            .as_ref()
            .filter(|card| !window_scene.omits(&card.window))
        {
            let rect = physical(preview.rect);
            let inner = inset(rect, (3.0 * scale).round() as i32);
            append_thumbnail(state, renderer, &card.window, inner, clip, elements);
            fill(
                elements,
                &board.ghost_backdrop,
                inner,
                [0.10, 0.12, 0.16, 1.0],
            );
            let color = if preview.display || preview.workspace.is_some() {
                drop_color
            } else {
                [0.45, 0.73, 1.0, 1.0]
            };
            fill(elements, &board.ghost_border, rect, color);
            if preview.display {
                let edge = 3;
                let width = logical.size.w;
                let height = logical.size.h;
                let sides = [
                    ((0, 0), (width, edge)),
                    ((0, height - edge), (width, edge)),
                    ((0, edge), (edge, height - 2 * edge)),
                    ((width - edge, edge), (edge, height - 2 * edge)),
                ];
                for (id, ((x, y), size)) in board.drop_outline.iter().zip(sides) {
                    let side = Rectangle::new(logical.loc + Point::from((x, y)), size.into());
                    fill(elements, id, physical(side), drop_color);
                }
            }
        }
    }
    use crate::overview::WorkspaceDestination;
    for (index, target) in board.targets.iter().enumerate() {
        if target.destination == WorkspaceDestination::Create && scene.dragged_slot().is_none() {
            continue;
        }
        let logical_rect = board.workspace_rect(index);
        let pixels = physical(logical_rect);
        let highlighted = drag.as_ref().and_then(|preview| preview.workspace)
            == Some(target.destination)
            || scene.keyboard_workspace.map(WorkspaceDestination::Existing)
                == Some(target.destination);
        let current = target.destination == WorkspaceDestination::Existing(state.workspaces.active);
        let (id, color) = if highlighted {
            (&target.highlighted, drop_color)
        } else if current {
            (&target.active, [0.45, 0.73, 1.0, 1.0])
        } else {
            (&target.border, [0.26, 0.30, 0.37, 1.0])
        };
        overview_label(&target.glyphs, logical_rect, |segment| {
            fill(
                elements,
                &target.label,
                physical(segment),
                [0.87, 0.91, 0.96, 1.0],
            );
        });
        fill(
            elements,
            &target.backdrop,
            inset(pixels, (2.0 * scale).round() as i32),
            [0.10, 0.12, 0.16, 1.0],
        );
        fill(elements, id, pixels, color);
    }
    let dragged_slot = scene.dragged_slot();
    let show_workspace_badges = scene.is_application() && {
        let mut workspaces = scene
            .slots
            .iter()
            .flatten()
            .filter(|card| !window_scene.omits(&card.window))
            .filter_map(|card| state.window_workspace(&card.window));
        workspaces
            .next()
            .is_some_and(|first| workspaces.any(|workspace| workspace != first))
    };
    for (local, &slot) in board.slots.iter().enumerate() {
        let Some(card) = scene.slots[slot]
            .as_ref()
            .filter(|card| !window_scene.omits(&card.window))
        else {
            continue;
        };
        let rect = board.rect(local);
        if rect.size.w < 8 || rect.size.h < 8 {
            continue;
        }
        let pixels = physical(rect);
        let inner = inset(pixels, (3.0 * scale).round() as i32);
        if show_workspace_badges {
            if let Some(workspace) = state.window_workspace(&card.window) {
                let digits = crate::overview::workspace_digits(workspace);
                if let Some(badge) = overview_workspace_badge(rect, digits.len()) {
                    overview_label(&digits, badge, |segment| {
                        fill(
                            elements,
                            &card.workspace_label,
                            physical(segment),
                            [0.87, 0.91, 0.96, 1.0],
                        );
                    });
                    fill(
                        elements,
                        &card.workspace_badge,
                        physical(badge),
                        [0.07, 0.09, 0.14, 1.0],
                    );
                }
            }
        }
        if dragged_slot != Some(slot) {
            append_thumbnail(state, renderer, &card.window, inner, clip, elements);
        }
        fill(elements, &card.backdrop, inner, [0.10, 0.12, 0.16, 1.0]);
        let (id, border) = if slot == scene.selected {
            (&card.selected_border, [0.45, 0.73, 1.0, 1.0])
        } else {
            (&card.border, [0.22, 0.26, 0.34, 1.0])
        };
        fill(elements, id, pixels, border);
    }
    let wallpaper = window_scene.windows.iter().rev().find(|window| {
        !window_scene.omits(window) && state.wallpaper_output(window) == Some(&board.output)
    });
    let [red, green, blue] = [0.035, 0.044, 0.066];
    let opacity = if wallpaper.is_some() { 0.7 } else { 1.0 };
    fill(
        elements,
        &board.background,
        clip,
        [red * opacity, green * opacity, blue * opacity, opacity],
    );
    if let Some(wallpaper) = wallpaper {
        append_window(
            state,
            wallpaper,
            logical,
            scale,
            (clip, None),
            renderer,
            elements,
        );
    }
}

fn overview_workspace_badge(
    card: Rectangle<i32, Logical>,
    digits: usize,
) -> Option<Rectangle<i32, Logical>> {
    const INSET: i32 = 8;
    const HEIGHT: i32 = 21;
    let glyph_columns = digits as i32 * 4 - 1;
    let available = card.size.w - 2 * INSET;
    if available < glyph_columns + 8 || card.size.h < HEIGHT + 2 * INSET {
        return None;
    }
    let width = (glyph_columns * 3 + 8).max(20).min(available);
    Some(Rectangle::new(
        card.loc + Point::from((card.size.w - INSET - width, INSET)),
        (width, HEIGHT).into(),
    ))
}

/// Workspace numbers fit into the compositor's compact drop targets. Each
/// matrix row uses three low bits and is drawn at the output's logical scale.
fn overview_label(
    glyphs: &[usize],
    area: Rectangle<i32, Logical>,
    mut draw: impl FnMut(Rectangle<i32, Logical>),
) {
    const GLYPHS: [[u8; 5]; 11] = [
        [7, 5, 5, 5, 7],
        [2, 6, 2, 2, 7],
        [7, 1, 7, 4, 7],
        [7, 1, 7, 1, 7],
        [5, 5, 7, 1, 1],
        [7, 4, 7, 1, 7],
        [7, 4, 7, 5, 7],
        [7, 1, 1, 1, 1],
        [7, 5, 7, 5, 7],
        [7, 5, 7, 1, 7],
        [0, 2, 7, 2, 0],
    ];
    let width = glyphs.len() as i32 * 4 - 1;
    let unit = ((area.size.w - 8) / width).clamp(1, 3);
    let origin = area.loc
        + Point::from((
            (area.size.w - width * unit) / 2,
            (area.size.h - 5 * unit) / 2,
        ));
    for (index, glyph) in glyphs.iter().enumerate() {
        for (row, bits) in GLYPHS[*glyph].iter().enumerate() {
            for column in 0..3 {
                if bits & (4 >> column) != 0 {
                    let offset = ((index as i32 * 4 + column) * unit, row as i32 * unit);
                    let cell = Rectangle::new(origin + Point::from(offset), (unit, unit).into());
                    if let Some(cell) = cell.intersection(area) {
                        draw(cell);
                    }
                }
            }
        }
    }
}

fn append_thumbnail(
    state: &Luma,
    renderer: &mut SceneRenderer,
    target: &Window,
    viewport: Rectangle<i32, Physical>,
    clip: Rectangle<i32, Physical>,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    let Some(destination) = viewport.intersection(clip) else {
        return;
    };
    if let Some(snapshot) = state.retained_dock_thumbnail(target) {
        let source = snapshot.size.to_logical(1);
        let (fitted, _) = thumbnail_fit(source, viewport);
        let image = TextureRenderElement::from_texture_buffer(
            fitted.loc.to_f64(),
            &snapshot.texture,
            None,
            Some(Rectangle::from_size(source.to_f64())),
            Some(fitted.size.to_logical(1)),
            Kind::Unspecified,
        );
        elements.extend(CropRenderElement::from_element(
            DesktopElement::Output(image),
            1.0,
            destination,
        ));
    } else {
        render_thumbnail(renderer, target, viewport, destination, elements);
    }
}

fn render_thumbnail(
    renderer: &mut SceneRenderer,
    window: &Window,
    viewport: Rectangle<i32, Physical>,
    clip: Rectangle<i32, Physical>,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    let Some(surface) = window.wl_surface() else {
        return;
    };
    let geometry = window.geometry();
    if geometry.size.w <= 0 || geometry.size.h <= 0 {
        return;
    }
    let (fitted, ratio) = thumbnail_fit(geometry.size, viewport);
    let Some(clip) = clip.intersection(fitted) else {
        return;
    };
    let offset = fitted.loc - geometry.loc.to_physical_precise_round(ratio);
    let surfaces: Vec<WaylandSurfaceRenderElement<SceneRenderer>> =
        render_elements_from_surface_tree(renderer, &surface, (0, 0), 1.0, 1.0, Kind::Unspecified);
    elements.extend(surfaces.into_iter().filter_map(|element| {
        let scaled = RescaleRenderElement::from_element(element, (0, 0).into(), ratio);
        let placed = RelocateRenderElement::from_element(scaled, offset, Relocate::Relative);
        CropRenderElement::from_element(DesktopElement::Surface(placed), 1.0, clip)
    }));
}

fn thumbnail_fit(
    size: Size<i32, Logical>,
    viewport: Rectangle<i32, Physical>,
) -> (Rectangle<i32, Physical>, f64) {
    let ratio = (f64::from(viewport.size.w) / f64::from(size.w))
        .min(f64::from(viewport.size.h) / f64::from(size.h));
    let fit = size.to_physical_precise_round(ratio);
    let margin = Point::from(((viewport.size.w - fit.w) / 2, (viewport.size.h - fit.h) / 2));
    (Rectangle::new(viewport.loc + margin, fit), ratio)
}

pub(crate) fn capture_thumbnail(
    renderer: &mut SceneRenderer,
    window: &Window,
) -> Option<RetainedDockThumbnail> {
    let size = window.geometry().size;
    if size.is_empty() {
        return None;
    }
    let limit = Rectangle::from_size((640, 320).into());
    let (fitted, ratio) = thumbnail_fit(size, limit);
    let size = if ratio < 1.0 {
        fitted.size
    } else {
        size.to_physical(1)
    };
    let texture = render_window_snapshot(renderer, window, size, [0.0; 4])?;
    Some(RetainedDockThumbnail {
        size,
        texture: TextureBuffer::from_texture(renderer, texture, 1, Transform::Normal, None),
    })
}

fn render_window_snapshot(
    renderer: &mut SceneRenderer,
    window: &Window,
    size: Size<i32, Physical>,
    clear: [f32; 4],
) -> Option<GlesTexture> {
    let extent = Rectangle::from_size(size);
    let mut elements = Vec::new();
    render_thumbnail(renderer, window, extent, extent, &mut elements);
    if elements.is_empty() {
        return None;
    }
    let mut texture = renderer
        .create_buffer(Fourcc::Abgr8888, (size.w, size.h).into())
        .ok()?;
    {
        let mut framebuffer = renderer.bind(&mut texture).ok()?;
        OutputDamageTracker::new(size, 1.0, Transform::Normal)
            .render_output(renderer, &mut framebuffer, 0, &elements, clear)
            .ok()?;
    }
    Some(texture)
}

pub(crate) fn capture_screenshot_window(
    renderer: &mut SceneRenderer,
    request: crate::screenshot::Request,
    scale: f64,
) {
    let Some(window) = request.window() else {
        return;
    };
    let Some(size) = crate::screenshot::window_capture_size(window.geometry().size, scale) else {
        return;
    };
    let Some(mut texture) = render_window_snapshot(renderer, window, size, [1.0; 4]) else {
        return;
    };
    let captured = {
        let Ok(framebuffer) = renderer.bind(&mut texture) else {
            return;
        };
        request.read(renderer, &framebuffer, size)
    };
    captured.deliver(renderer);
}

// A panel and a Dock update can enclose an almost untouched desktop.
// Only pay for a second readback if it saves at least half the pixels.
fn damage_bands(
    size: Size<i32, Physical>,
    damage: &[Rectangle<i32, Physical>],
    union_pixels: u64,
) -> Option<[Rectangle<i32, Physical>; 2]> {
    let mut spans = [(size.h, 0); 2];
    for rect in damage {
        let rect = rect.intersection(Rectangle::from_size(size))?;
        let (lo, hi) = &mut spans[usize::from(rect.loc.y >= size.h / 2)];
        *lo = (*lo).min(rect.loc.y);
        *hi = (*hi).max(rect.loc.y + rect.size.h);
    }
    let [(a, b), (c, d)] = spans;
    if a >= b || c >= d || b >= c || 2 * size.w as u64 * (b - a + d - c) as u64 > union_pixels {
        return None;
    }
    Some(spans.map(|(y, end)| Rectangle::new((0, y).into(), (size.w, end - y).into())))
}

#[test]
fn split_damage_preserves_rows_and_rejects_dense_updates() {
    let size = Size::from((1000, 800));
    let rect = |x, y, w, h| Rectangle::new((x, y).into(), (w, h).into());
    let top = rect(0, 0, 1000, 30);
    let bottom = rect(50, 700, 500, 80);
    assert_eq!(
        damage_bands(size, &[bottom, top, rect(30, 60, 20, 10)], 780000),
        Some([rect(0, 0, 1000, 70), rect(0, 700, 1000, 80)])
    );
    assert_eq!(damage_bands(size, &[top], 30000), None);
    assert_eq!(damage_bands(size, &[top, bottom], 180000), None);
    assert_eq!(
        damage_bands(size, &[top, bottom, rect(0, 20, 1000, 720)], 780000),
        None
    );
}
