use std::ops::RangeInclusive;

use smithay::{
    utils::{Logical, Size},
    xwayland::X11Surface,
};

use super::{client_pixels, x11_client_scale};

#[derive(Clone, Copy)]
struct Axis {
    min: i64,
    max: i64,
    base: i64,
    step: i64,
    inset: i64,
    scale: f64,
}

impl Axis {
    fn new(min: i32, max: i32, base: i32, step: i32, inset: i64, scale: f64) -> Self {
        let base = if step > 0 { i64::from(base.max(0)) } else { 0 };
        let limit = i64::from(u16::MAX) - inset;
        Self {
            min: i64::from(min.max(1)).max(base),
            max: if max > 0 {
                limit.min(i64::from(max))
            } else {
                limit
            },
            base,
            step: i64::from(step.max(1)),
            inset,
            scale,
        }
    }

    fn pixels(self, logical: i32) -> i64 {
        client_pixels(logical, self.scale) - self.inset
    }

    fn legal(self, pixels: i64) -> bool {
        (self.min..=self.max).contains(&pixels) && (pixels - self.base) % self.step == 0
    }

    fn grid(self, range: RangeInclusive<i64>) -> (i64, i64) {
        let first = self.min.max(*range.start());
        let last = self.max.min(*range.end());
        (
            first + (self.base - first).rem_euclid(self.step),
            last - (last - self.base).rem_euclid(self.step),
        )
    }

    fn logical(self, pixels: i64, wanted: i32) -> Option<i32> {
        let outer = (pixels + self.inset) as f64;
        let lower = (((outer - 0.5) / self.scale).ceil() as i32).max(1);
        let upper = (((outer + 0.5) / self.scale).ceil() as i32).saturating_sub(1);
        (lower <= upper)
            .then(|| wanted.clamp(lower, upper))
            .filter(|&logical| self.pixels(logical) == pixels)
    }

    fn nearest(self, wanted: i32, range: RangeInclusive<i64>) -> Option<i32> {
        let (first, last) = self.grid(range);
        if first > last {
            return None;
        }
        let count = (last - first) / self.step;
        let split = (self.pixels(wanted) - first).div_euclid(self.step);
        let at = |index| self.logical(first + index * self.step, wanted);
        let smaller = (0..=count.min(split)).rev().find_map(at);
        let larger = ((split + 1).max(0)..=count).find_map(at);
        smaller
            .into_iter()
            .chain(larger)
            .min_by_key(|&value| ((i64::from(value) - i64::from(wanted)).abs(), value))
    }
}

// A zero component disables that ICCCM bound. Both dimensions are measured
// relative to an explicit base, excluding server decorations.
fn aspect_range(
    pixels: i64,
    own_base: i64,
    cross_base: i64,
    lower: (i64, i64),
    upper: (i64, i64),
) -> RangeInclusive<i64> {
    let content = pixels - own_base;
    let enabled = |(n, d)| n > 0 && d > 0;
    if content <= 0 && (enabled(lower) || enabled(upper)) {
        return 0..=0;
    }
    let min = if enabled(lower) {
        cross_base + ((content * lower.0 + lower.1 - 1) / lower.1).max(1)
    } else if enabled(upper) {
        cross_base + 1
    } else {
        1
    };
    let max = if enabled(upper) {
        cross_base + content * upper.0 / upper.1
    } else {
        i64::from(u16::MAX)
    };
    min..=max
}

pub(crate) fn constrain_x11_resize(
    surface: &X11Surface,
    wanted: Size<i32, Logical>,
    previous: Size<i32, Logical>,
    horizontal: bool,
    vertical: bool,
) -> Option<Size<i32, Logical>> {
    let scale = x11_client_scale(surface);
    if !scale.is_finite() || scale <= 0.0 {
        return None;
    }
    let inset = client_pixels(surface.server_caption_height(), scale);
    let hints = surface.size_hints().unwrap_or_default();
    let (min_w, min_h) = hints.min_size.or(hints.base_size).unwrap_or((1, 1));
    let (max_w, max_h) = hints.max_size.unwrap_or_default();
    let (base_w, base_h) = hints.base_size.or(hints.min_size).unwrap_or_default();
    let (step_w, step_h) = hints.size_increment.unwrap_or_default();
    let width = Axis::new(min_w, max_w, base_w, step_w, 0, scale);
    let height = Axis::new(min_h, max_h, base_h, step_h, inset, scale);
    let (base_w, base_h) = hints.base_size.unwrap_or_default();
    let (base_w, base_h) = (i64::from(base_w.max(0)), i64::from(base_h.max(0)));
    let (lower, upper) = hints.aspect.map_or(((0, 0), (0, 0)), |(lower, upper)| {
        (
            (i64::from(lower.numerator), i64::from(lower.denominator)),
            (i64::from(upper.numerator), i64::from(upper.denominator)),
        )
    });
    if [lower, upper].into_iter().all(|(n, d)| n > 0 && d > 0)
        && lower.0 * upper.1 > upper.0 * lower.1
    {
        return None;
    }
    let heights_for = |w| {
        aspect_range(
            width.pixels(w),
            base_w,
            base_h,
            (upper.1, upper.0),
            (lower.1, lower.0),
        )
    };
    let widths_for = |pixels| aspect_range(pixels, base_h, base_w, lower, upper);
    if width.legal(width.pixels(wanted.w))
        && height.legal(height.pixels(wanted.h))
        && heights_for(wanted.w).contains(&height.pixels(wanted.h))
    {
        return Some(wanted);
    }

    if !vertical {
        let pixels = height.pixels(wanted.h);
        if !height.legal(pixels) {
            return None;
        }
        return width
            .nearest(wanted.w, widths_for(pixels))
            .map(|w| (w, wanted.h).into());
    }
    let pair = |w| height.nearest(wanted.h, heights_for(w)).map(|h| (w, h));
    if !horizontal {
        if !width.legal(width.pixels(wanted.w)) {
            return None;
        }
        return pair(wanted.w).map(Into::into);
    }

    let closest_width = width.nearest(wanted.w, width.min..=width.max)?;
    let closest_height = height.nearest(wanted.h, height.min..=height.max)?;
    if heights_for(closest_width).contains(&height.pixels(closest_height)) {
        return Some((closest_width, closest_height).into());
    }

    let width_cost = |w| (i64::from(w) - i64::from(wanted.w)).pow(2);
    let score = |(w, h)| {
        (
            width_cost(w) + (i64::from(h) - i64::from(wanted.h)).pow(2),
            w,
            h,
        )
    };
    let previous_pair = if width.legal(width.pixels(previous.w)) {
        pair(previous.w)
    } else {
        None
    };
    let mut best = pair(closest_width)
        .into_iter()
        .chain(previous_pair)
        .min_by_key(|&size| score(size));
    // Use a legal pair to bound the horizontal search. The single-edge and
    // independent-axis paths above never scan the two-dimensional grid.
    let radius = best.map_or(i32::MAX, |size| (score(size).0 as f64).sqrt().ceil() as i32);
    let (minimum_height, maximum_height) = height.grid(height.min..=height.max);
    let from = width
        .pixels(wanted.w.saturating_sub(radius))
        .max(*widths_for(minimum_height).start());
    let to = width
        .pixels(wanted.w.saturating_add(radius))
        .min(*widths_for(maximum_height).end());
    let (first, last) = width.grid(from..=to);
    for pixels in (first..=last).step_by(width.step as usize) {
        let Some(w) = width.logical(pixels, wanted.w) else {
            continue;
        };
        if best.is_some_and(|size| width_cost(w) > score(size).0) {
            continue;
        }
        if let Some(candidate) =
            pair(w).filter(|&size| best.is_none_or(|old| score(size) < score(old)))
        {
            best = Some(candidate);
        }
    }
    best.map(Into::into)
}
