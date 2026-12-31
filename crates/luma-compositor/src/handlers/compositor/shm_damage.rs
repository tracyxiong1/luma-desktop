//! Large input responses can damage a viewport when only a few rows
//! changed. Compare the currently held and newly committed buffers before
//! Smithay releases the old one. This is a per-commit delta: Smithay still
//! accumulates damage across commits skipped by the renderer. Never retain
//! a buffer or read it after release.
use smithay::{
    backend::renderer::utils::RendererSurfaceStateUserData,
    reexports::wayland_server::{
        protocol::{wl_buffer::WlBuffer, wl_output, wl_shm::Format},
        Resource,
    },
    utils::{Logical, Rectangle, Size, Transform},
    wayland::{
        compositor::{BufferAssignment, Damage, SurfaceAttributes, SurfaceData},
        shm::{with_buffer_contents, BufferData},
        viewporter::ViewportCachedState,
    },
};
use std::ops::Range;

// Keep scratch space on the stack and only scan a bounded area (about
// one 1080p buffer). Larger, unaligned or transformed updates take the
// original damage path.
const BLOCK: usize = 32 * 1024;
const MAX_SCAN: usize = 8 * 1024 * 1024;

fn layout(buffer: &WlBuffer) -> Option<BufferData> {
    if !buffer.is_alive() {
        return None;
    }
    with_buffer_contents(buffer, |_, _, data| data).ok()
}

// A surface row must map to a whole number of contiguous buffer rows.
// Different pool offsets are fine: each read uses its own buffer metadata.
fn logical_stride(
    a: BufferData,
    b: BufferData,
    scale: i32,
    dst: Size<i32, Logical>,
) -> Option<usize> {
    if (a.width, a.height, a.stride, a.format) != (b.width, b.height, b.stride, b.format)
        || !matches!(a.format, Format::Argb8888 | Format::Xrgb8888)
        || a.width.checked_mul(4)? != a.stride
        || scale <= 0
        || dst.is_empty()
        || a.width % scale != 0
        || a.height % scale != 0
        || a.width % dst.w != 0
        || a.height % dst.h != 0
    {
        return None;
    }
    usize::try_from(a.stride.checked_mul(a.height / dst.h)?).ok()
}

// Smithay protects each access from SIGBUS and does not permit nested pool
// mappings, even for disjoint pools. Copy bounded blocks into private memory
// without making Rust references into the client's mapping.
fn copy(buffer: &WlBuffer, start: usize, dest: &mut [u8]) -> Option<()> {
    with_buffer_contents(buffer, |ptr, len, data| {
        let offset = usize::try_from(data.offset).ok()?.checked_add(start)?;
        if offset.checked_add(dest.len())? > len {
            return None;
        }
        // SAFETY: The source is within this mapping for the duration of the
        // callback. The destination is a separate, compositor-owned block.
        unsafe {
            std::ptr::copy_nonoverlapping(ptr.add(offset), dest.as_mut_ptr(), dest.len());
        }
        Some(())
    })
    .ok()?
}

#[inline(never)] // keep both blocks out of the normal commit stack frame
fn changed_rows(
    rows: Range<usize>,
    stride: usize,
    mut read: impl FnMut(bool, usize, &mut [u8]) -> Option<()>,
) -> Option<Range<usize>> {
    let block = BLOCK.checked_div(stride)?;
    if block == 0 || rows.len().checked_mul(stride)? > MAX_SCAN {
        return None;
    }
    let mut a = [0; BLOCK];
    let mut b = [0; BLOCK];
    let mut same = |range: Range<usize>| {
        let start = range.start.checked_mul(stride)?;
        let size = range.len() * stride;
        read(false, start, &mut a[..size])?;
        read(true, start, &mut b[..size])?;
        Some(a[..size] == b[..size])
    };
    let (mut top, mut bottom) = (rows.start, rows.end);
    // A dense repaint only needs a pair of short comparisons.
    while top < bottom {
        let next = top.saturating_add(block).min(bottom);
        if !same(top..next)? {
            break;
        }
        top = next;
    }
    // The first unequal block must be retained. Don't rescan any bytes,
    // even when the final block would straddle that boundary.
    let keep = top.saturating_add(block).min(bottom);
    while keep < bottom {
        let prev = bottom.saturating_sub(block).max(keep);
        if !same(prev..bottom)? {
            break;
        }
        bottom = prev;
    }
    if top == bottom || bottom - top > rows.len() / 2 {
        return None;
    }
    // Leave a filter margin on both sides. Never grow the original damage.
    Some(top.saturating_sub(1).max(rows.start)..bottom.saturating_add(1).min(rows.end))
}

pub(super) fn trim(
    states: &SurfaceData,
    attrs: &mut SurfaceAttributes,
    within_budget: impl Fn() -> bool,
) -> Option<()> {
    let [Damage::Surface(rect)] = attrs.damage.as_mut_slice() else {
        return None;
    };
    if rect.size.w.saturating_mul(rect.size.h) < 128 * 1024
        || rect.size.is_empty()
        || attrs.buffer_delta.is_some()
        || attrs.buffer_transform != wl_output::Transform::Normal
    {
        return None;
    }
    let Some(BufferAssignment::NewBuffer(next)) = attrs.buffer.as_ref() else {
        return None;
    };
    // The current RendererSurfaceState owns this buffer until
    // on_commit_buffer_handler replaces it. Borrow only during this call.
    let old = states
        .data_map
        .get::<RendererSurfaceStateUserData>()?
        .try_lock()
        .ok()?;
    let prior = old.buffer()?;
    let view = old.view()?;
    // An explicit destination and full source fix the surface-to-buffer
    // mapping without relying on a default or a client scale.
    let viewport = *states.cached_state.get::<ViewportCachedState>().current();
    if prior == next
        || old.buffer_transform() != Transform::Normal
        || old.buffer_scale() != attrs.buffer_scale
        || viewport.src.is_some()
        || viewport.dst != Some(view.dst)
        || Rectangle::from_size(old.buffer_size()?.to_f64()) != view.src
        // Comparing whole rows is only worthwhile on wide damage.
        || rect.size.w.saturating_mul(2) < view.dst.w
        || rect.loc.x < 0
        || rect.loc.y < 0
        || rect.loc.x.checked_add(rect.size.w)? > view.dst.w
        || rect.loc.y.checked_add(rect.size.h)? > view.dst.h
    {
        return None;
    }
    // Compare full rows, including pixels outside the reported x range.
    // Only trim vertically.
    let stride = logical_stride(layout(prior)?, layout(next)?, attrs.buffer_scale, view.dst)?;
    let rows = changed_rows(
        rect.loc.y as usize..(rect.loc.y + rect.size.h) as usize,
        stride,
        |second, start, bytes| {
            // A descheduled compositor may have used up its budget between
            // blocks. Abandon the scan without applying a partial result.
            if !within_budget() {
                return None;
            }
            copy(if second { next } else { prior }, start, bytes)
        },
    )?;
    rect.loc.y = rows.start as i32;
    rect.size.h = rows.len() as i32;
    Some(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn require_matching_formats_and_exact_row_mapping() {
        let a = BufferData {
            offset: 0,
            width: 1280,
            height: 960,
            stride: 5120,
            format: Format::Argb8888,
        };
        let dst = (640, 480).into();
        let b = BufferData { offset: 16, ..a };
        assert_eq!(logical_stride(a, b, 1, dst), Some(10240));
        assert_eq!(logical_stride(a, b, 2, dst), Some(10240));
        assert!(logical_stride(a, b, 3, dst).is_none());
        assert!(logical_stride(a, b, 1, (640, 481).into()).is_none());
        assert!(logical_stride(a, b, 1, (641, 480).into()).is_none());
        for other in [
            BufferData {
                format: Format::Xrgb8888,
                ..b
            },
            BufferData { height: 958, ..b },
            BufferData { stride: 5124, ..b },
        ] {
            assert!(logical_stride(a, other, 1, dst).is_none());
        }
    }

    fn compare(rows: Range<usize>, stride: usize, bytes: &[usize]) -> Option<Range<usize>> {
        changed_rows(rows, stride, |next, start, block| {
            block.fill(0);
            if next {
                for &addr in bytes {
                    if (start..start + block.len()).contains(&addr) {
                        block[addr - start] = 1;
                    }
                }
            }
            Some(())
        })
    }

    #[test]
    fn sparse_damage_keeps_each_changed_byte_and_never_grows() {
        let bounds = 7..73;
        for stride in [2048, 3900, 8412, 16384] {
            for y in [7, 8, 22, 43, 71, 72] {
                let area =
                    compare(bounds.clone(), stride, &[y * stride, (y + 1) * stride - 1]).unwrap();
                assert!(area.start >= bounds.start && area.end <= bounds.end);
                assert!(area.contains(&y));
            }
            let area = compare(bounds.clone(), stride, &[31 * stride, 37 * stride - 1]).unwrap();
            assert!(area.contains(&31) && area.contains(&36));
        }
    }

    #[test]
    fn scans_each_buffer_at_most_once_and_stops_on_dense_damage() {
        let stride = 8192;
        let rows = 0..MAX_SCAN / stride;
        for dense in [false, true] {
            let mut read = [0; 2];
            let area = changed_rows(rows.clone(), stride, |next, start, bytes| {
                bytes.fill(0);
                read[usize::from(next)] += bytes.len();
                if next && (dense || start == MAX_SCAN / 2) {
                    bytes[0] = 1;
                }
                Some(())
            });
            if dense {
                assert!(area.is_none());
                assert_eq!(read, [2 * BLOCK; 2]);
            } else {
                assert!(area.unwrap().contains(&(MAX_SCAN / 2 / stride)));
                assert_eq!(read, [MAX_SCAN; 2]);
            }
        }
    }

    #[test]
    fn ambiguous_or_expensive_updates_keep_the_client_damage() {
        assert!(compare(4..64, 4096, &[]).is_none());
        assert!(compare(4..64, 4096, &[4 * 4096, 64 * 4096 - 1]).is_none());
        for stride in [0, BLOCK + 1, BLOCK] {
            assert!(changed_rows(0..MAX_SCAN / BLOCK + 1, stride, |_, _, _| panic!()).is_none());
        }
        assert!(changed_rows(0..50, 4096, |new, offset, bytes| {
            bytes.fill(0);
            (!new || offset == 0).then_some(())
        })
        .is_none());
    }
}
