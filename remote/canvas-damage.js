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
export function installCanvasDamage(display) {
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
    if (!copies) return upstream.flip.call(this, fromQueue);

    for (const tile of copies) {
      Object.assign(bounds, tile);
      upstream.flip.call(this, true);
    }
  };
}

// A second canvas self-copy can force a snapshot of the entire HD buffer.
// Read the first large band only when another CopyRect header is already
// buffered. Never wait for that header or consume any part of it.
export function copyVisibleStrip(display, canvas, socket, rect, leading = false, compact = false) {
  const {x, y, width, height} = rect;
  const view = display._viewportLoc;
  const dirty = display._damageBounds;
  if (leading) {
    if (width * height < (compact ? 64 : 384) * 1024 || width * height > (compact ? 384 : 1024) * 1024 ||
        rect.rects < 2 || socket.rQlen < 16) return false;
    const next = socket.rQslice(12, 16);
    if (next[0] || next[1] || next[2] || next[3] !== 1) return false;
  } else if (width * height > (compact ? 384 : 96) * 1024) return false;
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
  const bounds = !leading && stripDamage.has(display) && {...dirty};
  const pixels = canvas.getContext('2d').getImageData(sx, sy, width, height);
  display.blitImage(x, y, width, height, pixels.data, 0);
  if (bounds) stripDamage.set(display, {bounds, strip:{left:x, top:y, right:x+width, bottom:y+height}});
  socket.rQskipBytes(4);
  return true;
}
