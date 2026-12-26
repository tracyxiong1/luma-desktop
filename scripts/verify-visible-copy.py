#!/usr/bin/env python3
"""Compare overlapping HD scroll copies with an independent canvas in a private browser."""
import argparse
import base64
from pathlib import Path

from playwright.sync_api import sync_playwright

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--firefox-executable', type=Path, help='Use a Playwright-compatible Firefox')
args = parser.parse_args()

source = Path(__file__).resolve().parents[1] / 'remote/canvas-damage.js'
module = 'data:text/javascript;base64,' + base64.b64encode(source.read_bytes()).decode()

with sync_playwright() as driver:
    if args.firefox_executable:
        browser = driver.firefox.launch(executable_path=args.firefox_executable.resolve())
    else:
        browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
    try:
        page = browser.new_page()
        result = page.evaluate("""async url => {
            const {copyVisibleStrip, installCanvasDamage} = await import(url);
            const w = 2240, h = 1408;
            function surface() {
                const c = document.createElement('canvas');
                c.width = w;
                c.height = h;
                return c.getContext('2d', {alpha:false});
            }
            const front = surface(), back = surface(), expected = surface();
            const image = front.createImageData(w,h);
            const values = new Uint32Array(image.data.buffer);
            for (let i=0; i<values.length; i++) values[i] = 0xff000000 | Math.imul(i, 7919);
            front.putImageData(image,0,0);
            class Display {
                pending() { return false; }
                _damage(x,y,width,height) {
                    const box = this._damageBounds;
                    box.left = Math.min(box.left,x);
                    box.right = Math.max(box.right,x+width);
                    box.top = Math.min(box.top,y);
                    box.bottom = Math.max(box.bottom,y+height);
                }
                blitImage(x,y,width,height,data) {
                    back.putImageData(new ImageData(data,width,height),x,y);
                    this._damage(x,y,width,height);
                }
            }
            let checked = 0;
            for (const dy of [-24,-5,5,24,-96,96,-137,137]) {
                back.putImageData(image,0,0);
                expected.putImageData(image,0,0);
                const display = new Display();
                display._viewportLoc = {x:0,y:0,w,h};
                installCanvasDamage(display);
                display._damageBounds = {left:w,top:h,right:0,bottom:0};
                const compact = Math.abs(dy) === 96;
                const bands = [[144,516,888,140],[144,656,448,202],[808,656,224,202],[144,858,888,194]];
                if (dy > 0) bands.reverse();
                const single = Math.abs(dy) === 137;
                const copies = single
                    ? [[278,236,1530,880,true],[0,236,96,880,false],[1888,236,96,880,false]]
                    : compact ? bands.map((r,i)=>[...r,i===0])
                    : [[311,286,1905,435,true],[311,760,273,68,false],[1144,760,1072,68,false]];
                for (const [x,y,width,height,leading] of copies) {
                    const sy = y-dy;
                    const packet = Uint8Array.of(x>>8,x,sy>>8,sy,0,0,0,0,0,0,0,0,0,0,0,1);
                    const bytes = single ? packet.subarray(0,4) : packet;
                    const socket = {rQlen:bytes.length, rQslice:(a,b)=>bytes.subarray(a,b),
                        rQskipBytes(n) { this.rQlen -= n; }};
                    if (!copyVisibleStrip(display,front.canvas,socket,{x,y,width,height,rects:2},leading,compact,single)
                        || socket.rQlen !== bytes.length-4) throw Error('copy did not consume one source position');
                    expected.drawImage(expected.canvas,x,sy,width,height,x,y,width,height);
                    const pixels = ctx => new Uint32Array(ctx.getImageData(0,0,w,h).data.buffer);
                    const reference = pixels(expected);
                    if (!pixels(back).every((pixel,i)=>pixel===reference[i])) throw Error('copy mismatch');
                    checked++;
                }
            }
            return checked;
        }""", module)
        print(f'{browser.browser_type.name} {browser.version} matched {result} intermediate HD canvases')
    finally:
        browser.close()
