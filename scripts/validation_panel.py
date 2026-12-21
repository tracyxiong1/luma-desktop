"""Real pointer and rendered menu bar checks shared by status services."""
from capture import capture
from validation import wait


def activate_status(desk, panel, key, label):
    def frame():
        return capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])

    icon = panel()[key]
    scale = desk.state()['outputs'][0]['scale']
    center = icon['x'] + icon['width']/2
    # These fresh profiles use the glass bar on the default dark wallpaper.
    # Check the pixel below a bright stroke against clear wallpaper on its left.
    def painted_icon():
        image = frame()
        left = round((center-15)*scale)
        shaded = sum(image.getpixel((x, y-round(scale)))[0] > 100
                     and image.getpixel((x, y))[2] < image.getpixel((left, y))[2]-4
                     for x in range(round((center-12)*scale), round((center+12)*scale))
                     for y in range(round(4*scale), round(24*scale)))
        return image if shaded >= 3 else None

    before = wait(painted_icon, key+' lower edge on glass')
    before.save(desk.run/(key+'-on-glass.png'))
    desk.send('mousemove', round(center*scale), round(14*scale))
    hint = wait(lambda: h if (h := panel()['header_hint']).get('text') == label else None,
                'anchored '+key+' hint')
    assert not hint['focused'] and abs(hint['x'] + hint['width']/2 - center) <= 1, hint

    def painted():
        image = frame()
        y = round((hint['y']+2)*scale)
        xs = range(round((center-12)*scale), round((center+12)*scale))
        tip = [x for x in xs if image.getpixel((x, y)) != before.getpixel((x, y))]
        if 3*scale <= len(tip) <= 10*scale and abs(sum(tip)/len(tip) - center*scale) <= scale:
            return image

    wait(painted, key+' hint points at the status icon').save(desk.run/(key+'-hint.png'))
    desk.send('click', 1)
    wait(lambda: not panel()['header_hint'], key+' hint closes on activation')
