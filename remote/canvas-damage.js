const TILE_SIZE = 256;
const MAX_TILES = 24;
// A side strip can expand the bounding box across its untouched sibling.
// Retain just the previous bounds and that strip, until the next draw or flip.
const stripDamage = new WeakMap();

function visibleArea(rect, view) {
  const width = Math.min(rect.right, view.x + view.w) - Math.max(rect.left, view.x);
  const height = Math.min(rect.bottom, view.y + view.h) - Math.max(rect.top, view.y);
  return Math.max(0, width) * Math.max(0, height);
}

function tileCopies(tiles, bounds, view) {
  let left = Infinity, top = Infinity, right = 0, bottom = 0;
  let area = 0;
  const visible = [];
  for (const tile of tiles.values()) {
    left = Math.min(left, tile.left);
    top = Math.min(top, tile.top);
    right = Math.max(right, tile.right);
    bottom = Math.max(bottom, tile.bottom);
    const pixels = visibleArea(tile, view);
    if (pixels > 0) {
      area += pixels;
      visible.push(tile);
    }
  }
  if (left === bounds.left && top === bounds.top && right === bounds.right &&
      bottom === bounds.bottom && area > 0 && 2 * area < visibleArea(bounds, view)) {
    return visible;
  }
  return null;
}

// noVNC 1.3.0 draws into a backbuffer before publishing to the visible canvas.
// Track its drawing calls and retain its flip queue and viewport clipping.
export function installCanvasDamage(display, present) {
  const upstream = Object.getPrototypeOf(display);
  stripDamage.set(display, null);
  const tiles = new Map();
  let useBoundingBox = false;

  display._damage = function (x, y, width, height) {
    if (stripDamage.get(this)) stripDamage.set(this, null);
    const bounds = this._damageBounds;
    if (tiles.size === 0 && bounds.left < bounds.right && bounds.top < bounds.bottom) {
      useBoundingBox = true;
    }
    upstream._damage.call(this, x, y, width, height);
    if (useBoundingBox || width <= 0 || height <= 0) return;

    const right = x + width, bottom = y + height;
    for (let ty = Math.floor(y / TILE_SIZE) * TILE_SIZE; ty < bottom; ty += TILE_SIZE) {
      for (let tx = Math.floor(x / TILE_SIZE) * TILE_SIZE; tx < right; tx += TILE_SIZE) {
        const key = ty * 65536 + tx; // RFB coordinates are unsigned 16-bit pixels.
        const left = Math.max(tx, x), top = Math.max(ty, y);
        const edgeX = Math.min(tx + TILE_SIZE, right), edgeY = Math.min(ty + TILE_SIZE, bottom);
        const tile = tiles.get(key);
        if (tile) {
          tile.left = Math.min(tile.left, left);
          tile.top = Math.min(tile.top, top);
          tile.right = Math.max(tile.right, edgeX);
          tile.bottom = Math.max(tile.bottom, edgeY);
        } else {
          if (tiles.size === MAX_TILES) {
            useBoundingBox = true;
            tiles.clear();
            return;
          }
          tiles.set(key, {left, top, right: edgeX, bottom: edgeY});
        }
      }
    }
  };

  display.flip = function (fromQueue) {
    if (this.pending() && !fromQueue) return upstream.flip.call(this, fromQueue);

    if (stripDamage.get(this)) stripDamage.set(this, null);
    const bounds = this._damageBounds;
    const copies = !useBoundingBox && tiles.size >= 2 ? tileCopies(tiles, bounds, this._viewportLoc) : null;
    tiles.clear();
    useBoundingBox = false;
    const right = bounds.right;
    if (!copies) upstream.flip.call(this, fromQueue);
    else for (const tile of copies) {
      Object.assign(bounds, tile);
      upstream.flip.call(this, true);
    }
    present?.(right);
  };
}

// A second canvas self-copy can force a snapshot of the entire HD buffer.
// Never wait for the next header or consume any part of it.
function bufferedCopyPair(socket, {width, height, rects}, compact) {
  const area = width * height;
  if (area < (compact ? 64 : 384) * 1024 || area > (compact ? 384 : 1024) * 1024 ||
      rects < 2 || socket.rQlen < 16) return false;
  const next = socket.rQslice(12, 16);
  return !next[0] && !next[1] && !next[2] && next[3] === 1;
}

// Use only a complete, overlapping vertical move as a timing sample.
// The next rectangle may still be in transit.
export function largeScrollBand(display, canvas, socket, {x, y, width, height, rects}) {
  const area = width * height;
  if (!(rects >= 2 && area >= 512 * 1024 && area <= 1536 * 1024) ||
      socket.rQlen < 4 || display.pending()) return false;
  const view = display._viewportLoc, dirty = display._damageBounds;
  if (view.x || view.y || view.w !== canvas.width || view.h !== canvas.height ||
      x + width > view.w || y + height > view.h ||
      dirty.left < dirty.right || dirty.top < dirty.bottom) return false;
  const coords = socket.rQslice(0, 4);
  const sx = coords[0] * 256 + coords[1], sy = coords[2] * 256 + coords[3];
  return sx === x && sy !== y && sy + height <= view.h && Math.abs(sy - y) < height;
}

// A large draw that returns in a fraction of a millisecond may defer a
// costly snapshot to the end of this task. An eager renderer already paid
// the cost. Require two fast draws, ignoring zero-resolution clocks.
export function scrollCopySamples(previous, readback, ms) {
  // A costly read can otherwise recur after every two fast draws.
  // Leave single-band reads off until this preview ends.
  if (previous === null || readback === null || (readback && ms >= 16)) return null;
  if (readback) return previous;
  return ms > 0 && ms < 1 ? Math.min(2, previous + 1) : 0;
}

export function copyVisibleStrip(display, canvas, socket, rect, leading = false, compact = false, scrolling = false) {
  const {x, y, width, height} = rect;
  const view = display._viewportLoc;
  const dirty = display._damageBounds;
  // A single tall vertical scroll can also trigger a snapshot of the entire
  // backbuffer. Read the previous visible source only for the first band,
  // before any decoder has changed the destination in this update.
  if (leading && !bufferedCopyPair(socket, rect, compact) &&
      !(scrolling && !compact && largeScrollBand(display, canvas, socket, rect))) return false;
  if (!leading && width * height > (compact ? 384 : 96) * 1024) return false;
  if (!width || !height ||
      view.x || view.y || view.w !== canvas.width || view.h !== canvas.height ||
      x + width > view.w || y + height > view.h || display.pending() || socket.rQlen < 4)
    return false;
  const coords = socket.rQslice(0, 4);
  const sx = coords[0] * 256 + coords[1], sy = coords[2] * 256 + coords[3];
  if (sx + width > view.w || sy + height > view.h) return false;
  const overlaps = box => sx < box.right && sx + width > box.left &&
    sy < box.bottom && sy + height > box.top;
  if (overlaps(dirty)) {
    const previous = stripDamage.get(display);
    if (!previous || overlaps(previous.bounds) || overlaps(previous.strip)) return false;
  }
  // The leading band is still present on screen. A canvas-to-canvas
  // draw avoids allocating and reading back megabytes of RGBA per step.
  // Clip the copy so an alpha channel cannot clear the rest of the frame.
  const target = display._drawCtx;
  if (leading && scrolling && !compact && display._target === canvas &&
      display._targetCtx && target?.canvas && target.canvas === display._backbuffer &&
      target.canvas !== canvas && target.canvas.width === canvas.width && target.canvas.height === canvas.height &&
      typeof Path2D === 'function') {
    if (target.isContextLost?.() || display._targetCtx.isContextLost?.()) return null;
    const area = new Path2D();
    area.rect(x, y, width, height);
    target.save();
    try {
      target.clip(area);
      target.globalCompositeOperation = 'copy';
      target.drawImage(canvas, sx, sy, width, height, x, y, width, height);
    } finally {
      target.restore();
    }
    display._damage(x, y, width, height);
    socket.rQskipBytes(4);
    return true;
  }
  const bounds = !leading && stripDamage.has(display) && {...dirty};
  // A failed read returns null so the decoder gets the untouched packet
  // and this preview pauses sampling. A failed write must never be replayed.
  let pixels;
  try {
    const context = canvas.getContext('2d');
    if (!context || context.isContextLost?.()) return null;
    pixels = context.getImageData(sx, sy, width, height);
  } catch {
    return null;
  }
  if (pixels?.data?.byteLength !== width * height * 4) return null;
  display.blitImage(x, y, width, height, pixels.data, 0);
  if (bounds) stripDamage.set(display, {bounds, strip:{left:x, top:y, right:x+width, bottom:y+height}});
  socket.rQskipBytes(4);
  return true;
}
