#!/usr/bin/env python3
"""Exercise committed Wayland window layouts on one or two displays."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from compositor_sources import presentation_sources
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_launch import build_fixture, launch_fifo_fixture
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
RECTANGLE = ('x', 'y', 'width', 'height')


def rect(item):
    return [item[key] for key in RECTANGLE]


def exercise(desk, fixture, result, record):
    result['fixture_pid'] = fixture.pid
    sequence = 0

    def client():
        return SESSION['read'](desk.run/'fullscreen-client.json')

    def send(command):
        nonlocal sequence
        fixture.stdin.write((command+'\n').encode())
        sequence += 1
        wait(lambda: client().get('sequence') == sequence, 'Wayland roundtrip for '+command)

    def window(index):
        title = f'Luma Protocol {index}'
        return next((w for w in desk.state()['windows']
                     if w['pid'] == fixture.pid and w['title'] == title and w['mapped'] and w['buffer']), None)

    def layout(index, fullscreen):
        return wait(lambda: w if (w := window(index)) and not w['layout_pending']
                    and w['fullscreen'] is fullscreen else None, 'real client commits requested layout')

    outputs = result['outputs'] = desk.state()['outputs']
    original = layout(0, False)
    result['original'] = original

    if result['resize_hotplug'] or result['resize_canvas']:
        exercise_released_resize_output_change(desk, client, send, window, original, result, record)
        return

    if result['single_output']:
        output, = outputs
        assert output['name'] == 'winit' and output['scale'] == 1

        def resize_output(width, height):
            dimensions = dict(width=width,height=height,scale=1)
            change = (desk.remote.configure_output(**dimensions) if desk.remote else
                      desk.control.request('configure_output',**dimensions))
            assert change['status'] == 'accepted', change
            return wait(lambda: current if (current := desk.state()['outputs'][0])
                        and current['configuration_id'] == change['configuration_id']
                        and rect(current)[2:] == [width,height] else None,
                        'the resized desktop applies its new output')

        def capture_layout(name, window):
            center = (window['x']+window['width']//2, window['y']+window['height']//2)
            wait(lambda: capture(desk.session['display'],desk.session['xauthority'],desk.run/name,
                                 desk.session['host_window']).getpixel(center) == (32,64,96),
                 'the protocol client is drawn in its presented rectangle')

        def change(command, previous, maximized, fullscreen, target):
            send('hold 0')
            if command == 'maximize':
                result['fill_action'] = activate_window_menu(
                    desk.control,desk.run,original['id'],desk.send,operation=command)['window_action']
                wait(lambda: window(0)['layout_pending'], 'the Dock submits its Fill configure')
                send('sync 0')
            else:
                send(command+' 0')
            send('ack_without_buffer 0')
            held = result.setdefault('single_output_acks', {})[command] = window(0)
            assert held['layout_pending'], held
            keys = ('id','pid','maximized','fullscreen','buffer',*RECTANGLE)
            assert all(held[key] == previous[key] for key in keys), (previous, held)
            if command == 'maximize':
                capture_layout('fill-waiting.png', held)
            send('draw_held 0')
            committed = layout(0, fullscreen)
            assert committed['id'] == original['id'] and committed['maximized'] is maximized, committed
            assert rect(committed) == rect(target), (rect(committed), rect(target))
            assert [committed['buffer'][axis] for axis in ('width','height')] == rect(target)[2:], committed
            if command == 'maximize':
                capture_layout('fill-applied.png', committed)
            record(f'{command} preserves the old presentation until the client draws for the configure')
            return committed

        filled = change('maximize',original,True,False,output['work_area'])
        full = change('fullscreen',filled,True,True,output)
        filled = change('unfullscreen',full,True,False,output['work_area'])
        change('unmaximize',filled,False,False,original)

        x, y, width, height = rect(original)
        px, py = x+70, y+60

        def begin_resize(*, hold=False):
            presses = client()['windows'][0]['presses']
            desk.send('mousemove', px, py, 'mousedown', 1)
            wait(lambda: client()['windows'][0]['presses'] == presses+1, 'client receives the real resize press')
            if hold:
                send('hold 0')
            send('resize 0')
            wait(lambda: client()['windows'][0]['resizing'] and client()['pointer'] == -1, 'native resize grab')

        try:
            begin_resize()
            desk.send('mousemove', px+24, py+16)
            first = wait(lambda: w if (w := window(0)) and rect(w) == [x+24,y+16,width-24,height-16] else None,
                         'first dragged frame is drawn with the opposite corner anchored')
            send('hold 0')
            count = client()['windows'][0]['configures']
            desk.send('mousemove', px+40, py+28)
            wait(lambda: client()['windows'][0]['configures'] > count, 'a second resize waits at the client')
            desk.send('key', 'Escape')
            wait(lambda: not client()['windows'][0]['resizing'], 'Escape sends the original size without resizing')
            assert rect(window(0)) == rect(first), window(0)
            send('ack_first 0')
            late = result['resize_late_painted'] = window(0)
            assert rect(late) == [x+40,y+28,width-40,height-28], late
            send('ack_without_buffer 0')
            empty = result['resize_restore_empty_ack'] = window(0)
            assert (rect(empty), empty['buffer']) == (rect(late), late['buffer']), empty
            send('draw_held 0')
            restored = result['resize_restore_painted'] = window(0)
            assert (restored['id'], rect(restored), restored['buffer']) == (
                original['id'], rect(original), original['buffer']), restored
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not desk.control.request('metrics')['pointer_grabbed'], 'the cancelled resize drains its old press')
        record('Escape anchors a late resize frame, holds an empty restore acknowledgement and restores on paint')

        try:
            begin_resize()
            send('hold 0')
            for dx, dy in ((40, 28), (56, 36)):
                count = client()['windows'][0]['configures']
                desk.send('mousemove', px+dx, py+dy)
                wait(lambda: client()['windows'][0]['configures'] > count, 'each held motion configures a new size')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not client()['windows'][0]['resizing'], 'release sends its final configure')
        send('ack_first 0')
        early = result['resize_release_earlier_frame'] = window(0)
        assert rect(early) == [x+40,y+28,width-40,height-28], early
        send('ack_without_buffer 0')
        empty = result['resize_release_empty_ack'] = window(0)
        assert (rect(empty), empty['buffer']) == (rect(early), early['buffer']), empty
        send('draw_held 0')
        final = result['resize_release_final_frame'] = window(0)
        assert (final['id'], rect(final)) == (original['id'], [x+56,y+36,width-56,height-36]), final
        assert [final['buffer'][axis] for axis in ('width','height')] == rect(final)[2:], final
        record('normal release keeps the opposite corner until the final frame is painted')

        try:
            begin_resize()
            desk.send('mousemove', px-56, py-36)
            wait(lambda: (w := window(0)) and rect(w) == rect(original), 'a fresh resize restores the initial geometry')
        finally:
            desk.send('mouseup', 1)
        send('sync 0')

        for label, dimensions, prepared_size in (
                ('size', (640,480), (760,500)), ('position', (640,640), (650,400))):
            dx, dy = 32, 24
            prepared = [x,y,*prepared_size]
            send(f'draw_size 0 {prepared_size[0]} {prepared_size[1]}')
            before_drag = window(0)
            assert rect(before_drag) == prepared, before_drag
            wanted = [x+dx, y+dy, prepared_size[0]-dx, prepared_size[1]-dy]
            try:
                begin_resize(hold=True)
                count = client()['windows'][0]['configures']
                desk.send('mousemove', px+dx, py+dy)
                wait(lambda: client()['windows'][0]['configures'] > count, 'the held resize is announced')
            finally:
                desk.send('mouseup', 1)
            wait(lambda: not client()['windows'][0]['resizing'], 'the final resize is announced')
            area = resize_output(*dimensions)['work_area']
            send('ack_without_buffer 0')
            old = window(0)
            assert rect(old)[2:] == list(prepared_size) and old['buffer'] == before_drag['buffer'], old
            send('draw_held 0')
            expected_size = [min(wanted[2],area['width']), min(wanted[3],area['height'])]
            observation = result.setdefault('resize_release_output_changes', {})[label] = {
                'work_area': area, 'preferred': wanted, 'after_empty_ack': old,
            }
            def fits():
                w = window(0)
                observation['final'] = w
                return (w['id'] == original['id'] and not w['layout_pending']
                        and rect(w)[2:] == expected_size
                        and [w['buffer'][axis] for axis in ('width','height')] == expected_size
                        and area['x'] <= w['x'] <= area['x']+area['width']-w['width']
                        and area['y'] <= w['y'] <= area['y']+area['height']-w['height'])
            wait(fits, f'the released resize fits the new work area by {label}')
            resize_output(output['width'], output['height'])
            wait(lambda: (w := window(0)) and not w['layout_pending'] and rect(w) == wanted,
                 'growing the output recovers the preferred released geometry')
            try:
                begin_resize()
                desk.send('mousemove', px-dx, py-dy)
                wait(lambda: (w := window(0)) and rect(w) == prepared, 'a fresh resize restores the pre-drag geometry')
            finally:
                desk.send('mouseup', 1)
            send('sync 0')
            send(f'draw_size 0 {width} {height}')
            assert rect(window(0)) == rect(original)
            record(f'a changed work area fits the released resize by {label} and preserves its preferred rectangle')

        send('hold 0')
        send('maximize 0')
        send('fullscreen 0')
        send('ack_first 0')
        earlier = result['earlier_fill'] = wait(
            lambda: w if (w := window(0)) and w['layout_pending'] and w['maximized'] and not w['fullscreen'] else None,
            'an earlier Fill frame is shown while Full Screen remains pending')
        assert earlier['id'] == original['id'] and rect(earlier) == rect(output['work_area']), earlier
        send('ack_without_buffer 0')
        held = result['superseded_empty_ack'] = window(0)
        assert held['layout_pending'] and held['maximized'] and not held['fullscreen'], held
        assert (held['id'],rect(held),held['buffer']) == (earlier['id'],rect(earlier),earlier['buffer'])
        send('draw_held 0')
        assert rect(layout(0, True)) == rect(output)
        record('an older rendered Fill is presented until a frame for the newer fullscreen configure follows')

        send('unfullscreen 0')
        send('unmaximize 0')
        assert rect(layout(0, False)) == rect(original)
        result['tile_action'] = activate_window_menu(
            desk.control,desk.run,original['id'],desk.send,operation='tile_top_right',
            inspect_action=lambda _: send('hold 0'))['window_action']
        wait(lambda: window(0)['layout_pending'], 'the Dock submits the top-right tile')
        send('sync 0')
        send('maximize 0')
        send('ack_first 0')
        tile = result['earlier_tile'] = window(0)
        x,y,width,height = rect(output['work_area'])
        expected_tile = [x+width//2,y,width-width//2,height//2]
        assert tile['layout_pending'] and not tile['maximized'] and tile['tile'] == 'top_right', tile
        assert (tile['id'],rect(tile)) == (original['id'],expected_tile), tile
        capture_layout('earlier-tile.png',tile)
        presses = client()['windows'][0]['presses']
        desk.send('mousemove',tile['x']+tile['width']//2,tile['y']+tile['height']//2,'click',1)
        wait(lambda: client()['pointer'] == 0 and client()['windows'][0]['presses'] == presses+1,
             'the earlier tile receives input in its configured quarter')
        record('the earlier tiled buffer paints and receives input in its requested quarter while Fill is pending')

        send('ack_without_buffer 0')
        held = result['tile_after_fill_ack'] = window(0)
        assert held['layout_pending'] and held['tile'] == 'top_right' and not held['maximized'], held
        assert (held['id'],rect(held),held['buffer']) == (tile['id'],rect(tile),tile['buffer']), held
        send('draw_held 0')
        filled = layout(0,False)
        assert filled['id'] == tile['id'] and filled['maximized'] and filled['tile'] is None, filled
        assert rect(filled) == rect(output['work_area']), filled
        send('unmaximize 0')
        assert rect(layout(0,False)) == rect(original)
        record('bare Fill acknowledgement keeps the earlier tile until the client draws Fill')

        def tile_again():
            activate_window_menu(desk.control,desk.run,original['id'],desk.send,operation='tile_top_right')
            tiled = layout(0,False)
            assert tiled['tile'] == 'top_right' and rect(tiled) == expected_tile, tiled
            return tiled

        def hold_tile_until_draw(previous, label):
            send('ack_without_buffer 0')
            held = result[label] = window(0)
            assert held['layout_pending'] and held['tile'] == 'top_right', held
            assert (held['id'],rect(held),held['buffer']) == (previous['id'],rect(previous),previous['buffer'])
            capture_layout(label+'.png',held)

        tiled = tile_again()
        activate_window_menu(desk.control,desk.run,original['id'],desk.send,operation='untile',
                             inspect_action=lambda _: send('hold 0'))
        send('sync 0')
        hold_tile_until_draw(tiled,'untile_without_buffer')
        send('draw_held 0')
        restored = layout(0,False)
        assert restored['id'] == original['id'] and restored['tile'] is None and rect(restored) == rect(original)
        record('the Dock restore keeps the tile until the client draws the floating rectangle')

        tiled = tile_again()
        x,y = tiled['x']+160,tiled['y']+24
        press_count = client()['windows'][0]['presses']
        send('hold 0')
        desk.send('mousemove',x,y,'mousedown',1)
        try:
            wait(lambda: client()['windows'][0]['presses'] == press_count+1,
                 'the tiled surface receives the real drag press')
            send('move 0')
            desk.send('mousemove',x-160,y+60)
            wait(lambda: window(0)['layout_pending'], 'the real title drag configures the floating size')
            send('sync 0')
            hold_tile_until_draw(tiled,'drag_without_buffer')
            last = (x-300,y+150)
            desk.send('mousemove',*last)
            assert rect(window(0)) == rect(tiled)
            send('draw_held 0')
            detached = result['detached_with_buffer'] = layout(0,False)
            anchor = (160*(original['width']-1)/tiled['width'],24)
            expected = [int(last[0]-anchor[0]+0.5),last[1]-anchor[1],
                        original['width'],original['height']]
            assert detached['id'] == original['id'] and detached['tile'] is None and rect(detached) == expected
        finally:
            desk.send('mouseup',1)
        record('dragging a tile waits for floating contents and then follows the latest pointer position')

        before = client()['windows'][0]['configures']
        activate_window_menu(desk.control,desk.run,original['id'],desk.send,operation='tile_top_right',
                             inspect_action=lambda _: send('hold 0'))
        send('sync 0')
        assert client()['windows'][0]['configures'] > before
        send('ack_without_buffer 0')
        mismatched = result['mismatched_tile_ack'] = window(0)
        assert mismatched['layout_pending'] and mismatched['tile'] is None, mismatched
        assert rect(mismatched) == rect(detached)
        before = client()['windows'][0]['configures']
        wait(lambda: client()['windows'][0]['configures'] > before, 'tile grace period expires')
        send('ack_latest 0')
        assert layout(0,False)['tile'] is None
        record('a bare acknowledgement at the wrong size preserves the tile grace period and fallback')

        def same_size_tile(operation, previous, destination):
            activate_window_menu(desk.control,desk.run,original['id'],desk.send,operation='tile_'+operation,
                                 inspect_action=lambda _: send('hold 0'))
            send('sync 0')
            send('ack_without_buffer 0')
            held = result.setdefault('same_size_tile_acks',{})[operation] = window(0)
            assert held['layout_pending'] and held['tile'] == previous['tile'], held
            assert (held['id'],rect(held),held['buffer']) == (previous['id'],rect(previous),previous['buffer'])
            capture_layout('same-size-'+operation+'-waiting.png',held)
            send('draw_held 0')
            committed = layout(0,False)
            assert committed['id'] == previous['id'] and committed['tile'] == operation, committed
            assert rect(committed) == destination, committed
            capture_layout('same-size-'+operation+'-applied.png',committed)
            record(f'a same-size {operation} request preserves the old presentation until the client draws')
            return committed

        send(f'draw_size 0 {expected_tile[2]} {expected_tile[3]}')
        floating = layout(0,False)
        assert floating['tile'] is None and rect(floating)[2:] == expected_tile[2:], floating
        assert rect(floating)[:2] != expected_tile[:2], floating
        right_tile = same_size_tile('top_right',floating,expected_tile)
        work_x,work_y = rect(output['work_area'])[:2]
        same_size_tile('top_left',right_tile,[work_x,work_y,width//2,height//2])

        def resize_without_frame(label, width, height, fullscreen, target):
            send('hold 0')
            before = client()['windows'][0]['configures']
            resized = resize_output(width,height)
            wait(lambda: client()['windows'][0]['configures'] > before,
                 'the app receives the resize configure')
            previous = window(0)
            assert previous['layout_pending'], previous
            send('ack_without_buffer 0')
            held = result.setdefault('output_resize_acks',{})[label] = window(0)
            assert held['layout_pending'], held
            assert desk.state()['outputs'][0]['presented_configuration_id'] != resized['configuration_id']
            keys = ('id','pid','fullscreen','maximized','buffer',*RECTANGLE)
            assert all(held[key] == previous[key] for key in keys), (previous, held)
            if fullscreen:
                capture_layout('resizing-fullscreen-waiting.png',held)
            send('draw_held 0')
            committed = result.setdefault('output_resize_frames',{})[label] = layout(0,fullscreen)
            expected = target(resized)
            assert committed['id'] == original['id'] and rect(committed) == expected, committed
            assert [committed['buffer'][axis] for axis in ('width','height')] == expected[2:], committed
            wait(lambda: desk.state()['outputs'][0]['presented_configuration_id'] == resized['configuration_id'],
                 'the output is presented after the app provides its frame')
            if fullscreen:
                capture_layout('resizing-fullscreen-applied.png',committed)
            record(f'{label} waits for the new buffer after a desktop resize with unchanged window mode')

        small_width,small_height = 960,640
        send('fullscreen 0')
        smaller = resize_output(small_width,small_height)
        wait(lambda: rect(layout(0,True)) == rect(smaller), 'fullscreen starts at the smaller size')
        resize_without_frame('fullscreen expansion',output['width'],output['height'],True,rect)

        send('unfullscreen 0')
        send('maximize 0')
        assert rect(layout(0,False)) == rect(output['work_area'])
        resize_without_frame('fill shrink',small_width,small_height,False,lambda area: rect(area['work_area']))

        send('unmaximize 0')
        layout(0,False)
        resize_output(output['width'],output['height'])
        send('draw_size 0 1000 640')
        wide = layout(0,False)
        assert rect(wide)[2:] == [1000,640], wide
        resize_without_frame('floating shrink',small_width,small_height,False,lambda area: rect(area['work_area']))

        fitted = layout(0,False)
        for command, maximized in (('maximize',True),('unmaximize',False)):
            send('hold 0')
            send(command+' 0')
            assert window(0)['layout_pending']
            send('ack_without_buffer 0')
            reused = result.setdefault('same_rect_fill_acks',{})[command] = window(0)
            assert not reused['layout_pending'] and reused['maximized'] is maximized, reused
            assert (reused['id'],rect(reused),reused['buffer']) == (fitted['id'],rect(fitted),fitted['buffer']), reused
            record(f'{command} completes on an empty commit when the existing rectangle can be reused')
        send('draw_held 0')

        resize_output(output['width'],output['height'])
        assert rect(layout(0,False))[2:] == rect(wide)[2:]
        record('the fitted floating window recovers its preferred dimensions after widening again')

        area = rect(output['work_area'])
        send(f'draw_size 0 {area[2]} {area[3]}')
        floating = layout(0,False)
        assert rect(floating)[2:] == area[2:] and not floating['maximized'], floating
        # Fitting after an output resize may leave the window at the work
        # area's origin. Establish a real offset before testing a move-only
        # Fill. Hold focus configures too, so activation cannot resize it.
        send('hold 0')
        presses = client()['windows'][0]['presses']
        x,y = floating['x']+160,floating['y']+24
        desk.send('mousemove',x,y,'mousedown',1)
        try:
            wait(lambda: client()['windows'][0]['presses'] == presses+1,
                 'the floating client receives the title drag')
            send('move 0')
            desk.send('mousemove',x+96,y+48)
            wait(lambda: (w := window(0)) and rect(w)[:2] != rect(floating)[:2],
                 'the real title drag moves the floating window')
        finally:
            desk.send('mouseup',1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
             'the floating title drag ends')
        shifted = result['fill_start'] = layout(0,False)
        assert shifted['id'] == original['id'] and not shifted['maximized'] and shifted['tile'] is None
        assert rect(shifted)[2:] == area[2:] and rect(shifted)[:2] != area[:2], shifted
        before = client()['windows'][0]['configures']
        send('maximize 0')
        wait(lambda: client()['windows'][0]['configures'] > before, 'the client receives the Fill configure')
        send('ack_without_buffer 0')
        held = result['fill_move_without_frame'] = window(0)
        assert held['layout_pending'] and not held['maximized'] and rect(held) == rect(shifted), held
        assert held['id'] == shifted['id'] and held['buffer'] == shifted['buffer'], held
        send('draw_held 0')
        filled = result['fill_committed'] = layout(0,False)
        assert filled['id'] == original['id'] and filled['maximized'] and rect(filled) == area, filled
        record('filling at the same size still waits for a buffer when the window needs to move')
        return

    left, right = outputs
    assert (left['name'], right['name']) == ('winit', 'winit-right')
    assert left['scale'] == 1 and right['scale'] == result['secondary_scale']
    assert original['x']+original['width'] <= right['x'], original

    def ready_for_first_commit(index, commands):
        before = client()['windows'][index]['configures']
        for command in commands:
            send(command)
            after = client()['windows'][index]['configures']
            assert after == before, f'{command}: configure before initial commit ({before} -> {after})'

    def pinned(previous):
        current = wait(lambda: w if (w := window(0)) and w['layout_pending'] else None,
                       'the named-output configure waits for a buffer')
        assert (current['id'],current['pid'],rect(current),current['fullscreen'],current['buffer']) == (
            previous['id'],previous['pid'],rect(previous),previous['fullscreen'],previous['buffer'])
        return current

    if result['overview_transfer']:
        send('create 1 -1 0')
        neighbor = layout(1, False)['id']
        identity = original['id']
        activate_window_menu(desk.control, desk.run, identity, desk.send)
        desk.send('key', 'Super_L+F9')

        def overview():
            return desk.control.request('metrics')['overview']

        def card(view, window_id):
            return next(row for row in view['slots'] if row['window'] == window_id)

        def point(row):
            offset = 0
            for output in outputs:
                if row['output'] == output['name']:
                    return (offset + round((row['x'] - output['x'] + row['width']/2)*output['scale']),
                            round((row['y'] - output['y'] + row['height']/2)*output['scale']))
                offset += output['physical_width']
            raise AssertionError(row)

        view = wait(overview, 'the workspace overview opens on both outputs')
        unchanged = card(view, neighbor)
        assert unchanged['output'] == left['name']
        slots_after_move = None
        for source, destination in ((left, right), (right, left)):
            previous = layout(0, False)
            before = card(view, identity)
            assert before['output'] == source['name']
            desk.send('mousemove', *point(before), 'mousedown', 1)
            try:
                wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1,
                     'the card receives a real held press')
                send('hold 0')
                send('fullscreen_on 0 '+destination['name'])
                pinned(previous)
                send('ack_latest 0')
                moved = layout(0, True)
                assert moved['id'] == identity and rect(moved) == rect(destination)
                assert card(overview(), identity) == before and card(overview(), neighbor) == unchanged
                # A drop on the old output can now move the committed window back.
                # Release on the destination grid, with no second display or workspace move.
                desk.send('mousemove', *point(dict(destination, output=destination['name'])))
                held = wait(lambda: model if (model := overview()) and (drag := model['drag'])
                            and drag['window'] == identity and drag['output'] == destination['name'] else None,
                            'the original card is dragged over the already committed output')
                drag = held['drag']
                result.setdefault('overview_drops', []).append(drag)
                assert drag['target'] is None and not drag['create_workspace'] and not drag['display_target'], drag
                assert card(held, identity) == before and card(held, neighbor) == unchanged
            finally:
                desk.send('mouseup', 1)
            view = wait(lambda: model if (model := overview())
                        and card(model, identity)['output'] == destination['name'] else None,
                        'the original overview card follows the committed fullscreen to its destination')
            assert card(view, neighbor) == unchanged
            assert view['drag'] is None
            current = layout(0, True)
            assert current['id'] == identity and rect(current) == rect(destination)
            if slots_after_move is None:
                slots_after_move = len(view['slots'])
            else:
                assert len(view['slots']) == slots_after_move
            after = card(view, identity)
            wait(lambda: capture(desk.session['display'], desk.session['xauthority'],
                                 desk.run/f'overview-on-{destination["name"]}.png',
                                 desk.session['host_window']).getpixel(point(after)) == (32,64,96),
                 'the original buffer is visible on its new overview card')
            send('unfullscreen 0')
            assert layout(0, False)['id'] == identity
            result.setdefault('overview_transfers', []).append({'before':before, 'after':after, 'neighbor':unchanged})
            record(f'overview keeps a held card fixed and follows the same window to {destination["name"]} on release')
        desk.send('key', 'Return')
        wait(lambda: overview() is None and layout(0, False)['active'],
             'the last selection still activates the original window')
        return

    if right['scale'] != 1:
        expected = round(right['scale']*120)

        def client_window(index=2):
            return client()['windows'][index]

        def hold_first_configure(index):
            send(f'hold {index}')
            before = client_window(index)['configures']
            send(f'show {index} -1 0')
            wait(lambda: client_window(index)['configures'] > before, 'initial configure after empty commit')
            assert client_window(index)['configures'] == before+1 and window(index) is None

        def expect_drawn_on(index, target, color, label):
            wait(lambda: capture(desk.session['display'], desk.session['xauthority'], desk.run/label,
                                 desk.session['host_window']).getpixel(target) == color,
                 'the expected client buffer is visible')
            presses = client_window(index)['presses']
            desk.send('mousemove', *target, 'click', 1)
            wait(lambda: client()['pointer'] == index and client_window(index)['presses'] == presses+1,
                 'the original surface receives the pointer event')

        send('hold 0')
        send('fullscreen_on 0 '+right['name'])
        result['mapped_pending'] = pinned(original)
        pending = result['mapped_target_scale'] = client_window(0)
        assert pending['configure_scale'] == expected, (expected, pending)
        send('ack_without_buffer 0')
        after_ack = result['mapped_ack_without_buffer'] = window(0)
        assert after_ack['layout_pending'], after_ack
        pinned(original)
        expect_drawn_on(0, (original['x']+original['width']//2, original['y']+original['height']//2),
                        (32,64,96), 'fullscreen-pending.png')
        record('the pending transfer keeps the source interactive after an ack without a replacement buffer')

        send('unfullscreen 0')
        pinned(original)
        canceled = result['mapped_canceled_scale'] = client_window(0)
        assert canceled['configure_scale'] == canceled['preferred_scale'] == 120, canceled
        send('ack_latest 0')
        floated = layout(0, False)
        assert (floated['id'],rect(floated),floated['buffer']) == (original['id'],rect(original),original['buffer'])
        record('a canceled transfer restores the source scale and keeps the original floating rectangle')

        send('hold 0')
        send('fullscreen_on 0 '+right['name'])
        pending = client_window(0)
        assert pending['configure_scale'] == expected, pending
        send('ack_without_buffer 0')
        pinned(original)
        send('draw_held 0')
        full = result['mapped_full'] = layout(0, True)
        pixels = [int(right[axis]*right['scale']+0.5) for axis in ('width','height')]
        assert full['id'] == original['id'] and rect(full) == rect(right), full
        assert [full['buffer'][axis] for axis in ('width','height')] == pixels, full
        expect_drawn_on(0, (right['x']+pixels[0]//2, right['y']+pixels[1]//2),
                        (32,64,96), 'fullscreen-transfer.png')
        assert client_window(0)['scale_updates'] == pending['scale_updates']
        record('the same mapped window moves and receives input with its first scaled destination buffer')

        send('hold 0')
        result['mapped_return_action'] = activate_window_menu(
            desk.control,desk.run,original['id'],desk.send,operation='move_to_other_display')['window_action']
        pinned(full)
        send('sync 0')
        reverse = result['mapped_return_scale'] = client_window(0)
        assert reverse['configure_scale'] == 120, reverse
        send('ack_latest 0')
        returned = result['mapped_returned'] = layout(0, True)
        assert returned['id'] == original['id'] and rect(returned) == rect(left), returned
        assert [returned['buffer'][axis] for axis in ('width','height')] == [left['width'],left['height']]
        send('unfullscreen 0')
        assert rect(layout(0, False)) == rect(original)
        record('the Dock moves the mapped fullscreen window back at primary scale and preserves its floating rectangle')

        send('hold 0')
        send('fullscreen_on 0 '+right['name'])
        send('ack_without_buffer 0')
        pinned(original)
        send('viewport_held 0')
        viewport = result['mapped_viewport_commit'] = layout(0, True)
        assert viewport['id'] == original['id'] and rect(viewport) == rect(right), viewport
        assert viewport['buffer'] == original['buffer'], viewport
        send('fullscreen_on 0 '+left['name'])
        assert rect(layout(0, True)) == rect(left)
        send('unfullscreen 0')
        assert rect(layout(0, False)) == rect(original)
        record('a committed viewport can prepare the destination frame while reusing the attached buffer')

        source_work = left['work_area']
        destination_work = right['work_area']
        half = source_work['width']//2
        minimum = min(half, destination_work['width'])
        assert destination_work['width']//2 < minimum <= half
        send(f'min_size 0 {minimum} 0')
        activate_window_menu(desk.control,desk.run,original['id'],desk.send,operation='tile_left')
        tiled = result['compact_transfer_base_tile'] = layout(0, False)
        assert tiled['id'] == original['id'] and tiled['tile'] == 'left'
        assert rect(tiled) == [source_work['x'],source_work['y'],half,source_work['height']]
        assert not tiled['can_move_to_other_display'], tiled

        def move_fullscreen(output):
            focused = layout(0, True)
            assert focused['can_move_to_other_display'], focused
            action = activate_window_menu(desk.control,desk.run,original['id'],desk.send,
                                          operation='move_to_other_display')['window_action']
            assert action['operation'] == 'move_to_other_display', action
            moved = layout(0, True)
            assert moved['id'] == original['id'] and rect(moved) == rect(output), moved
            assert [moved['buffer'][axis] for axis in ('width','height')] == [
                int(output[axis]*output['scale']+0.5) for axis in ('width','height')], moved
            return moved

        send('fullscreen 0')
        assert rect(layout(0, True)) == rect(left)
        result['compact_transfer_fullscreen'] = move_fullscreen(right)
        expect_drawn_on(0,(right['x']+pixels[0]//2,right['y']+pixels[1]//2),
                        (32,64,96),'fullscreen-from-tile-compact.png')
        record('a fullscreen former tile can move to an output that cannot fit its tile')

        move_fullscreen(left)
        send('unfullscreen 0')
        restored = result['compact_transfer_restored_tile'] = layout(0, False)
        assert restored['id'] == original['id'] and restored['tile'] == tiled['tile'], restored
        assert rect(restored) == rect(tiled), restored
        record('returning while fullscreen restores the original tile on its source output')

        send('fullscreen 0')
        move_fullscreen(right)
        send('hold 0')
        send('unfullscreen 0')
        send('ack_offset_geometry 0 16 10')
        cropped = result['compact_transfer_cropped_frame'] = layout(0, False)
        assert cropped['id'] == original['id'] and cropped['tile'] is None, cropped
        assert cropped['width'] == destination_work['width']-16, cropped
        assert cropped['geometry_offset'] == {'x':16,'y':10}, cropped
        send('viewport_held 0 32 32')
        floated = result['compact_transfer_floating_fallback'] = layout(0, False)
        assert floated['id'] == original['id'] and floated['tile'] is None, floated
        assert rect(floated)[2:] == [min(original[axis],destination_work[axis])
                                    for axis in ('width','height')], floated
        assert destination_work['x'] <= floated['x'] <= (
            destination_work['x'] + destination_work['width'] - floated['width']), floated
        assert destination_work['y'] <= floated['y'] <= (
            destination_work['y'] + destination_work['height'] - floated['height']), floated
        # Keep the viewport frame in place while checking pointer delivery.
        send('hold 0')
        expect_drawn_on(0,(right['x']+round(right['scale']*8),
                           round((floated['y']+floated['height']//2)*right['scale'])),
                        (32,64,96),'floating-after-late-viewport.png')
        assert rect(window(0)) == rect(floated)
        send('hide 0')
        record('a late viewport expansion keeps the restored floating window fitted on the compact output')

        send('prepare 2')
        assert client_window()['preferred_scale'] == 120
        ready_for_first_commit(2, ('fullscreen_on 2 '+right['name'],))
        hold_first_configure(2)
        first = result['first_scale_configure'] = client_window()
        assert first['configure_scale'] == expected, (expected, first)
        send('ack_latest 2')
        full = result['first'] = layout(2, True)
        assert rect(full) == rect(right), full
        pixels = [int(right[axis]*right['scale']+0.5) for axis in ('width','height')]
        assert [full['buffer'][axis] for axis in ('width','height')] == pixels, full
        send('sync 2')
        painted = result['first_scale_buffer'] = client_window()
        assert painted['first_buffer_scale'] == expected and painted['scale_updates'] == first['scale_updates'], painted
        target = (right['x']+pixels[0]//2, right['y']+pixels[1]//2)
        wait(lambda: capture(desk.session['display'], desk.session['xauthority'], desk.run/'fullscreen-output.png',
                             desk.session['host_window']).getpixel(target) == (128,96,112),
             'a native-resolution first buffer is visible on the named output')
        desk.send('mousemove', *target, 'click', 1)
        wait(lambda: client()['pointer'] == 2 and client_window()['presses'] == painted['presses']+1,
             'the original fractionally scaled surface receives the pointer event')
        record('the first configure and displayed buffer use the named fractional output without a source-scale reset')

        send('hide 2')
        wait(lambda: window(2) is None, 'the surface has unmapped')
        ready_for_first_commit(2, ('fullscreen_on 2 '+right['name'],))
        hold_first_configure(2)
        assert client_window()['configure_scale'] == expected
        send('unfullscreen 2')
        canceled = result['canceled_scale_configure'] = client_window()
        assert canceled['configure_scale'] == canceled['preferred_scale'] == 120, canceled
        send('ack_latest 2')
        reopened = result['remapped_floating'] = layout(2, False)
        assert reopened['id'] == full['id'] and rect(reopened)[2:] == [320,200], reopened
        assert client_window()['first_buffer_scale'] == 120
        record('canceling fullscreen after a remap configure restores primary scale before the first buffer')

        send('prepare 3')
        send('fullscreen_on 3 '+right['name'])
        hold_first_configure(3)
        first = client_window(3)
        assert first['configure_scale'] == expected, first
        detached = (desk.remote.set_secondary_connected(False) if desk.remote else
                    desk.control.request('set_virtual_secondary_connected', connected=False))
        assert detached['status'] == 'accepted', detached
        remaining = wait(lambda: outputs[0] if len(outputs := desk.state()['outputs']) == 1 and
                         outputs[0]['presented_configuration_id'] == detached['configuration_id'] else None,
                         'the desktop presents the remaining output')
        send('sync 3')
        fallback = result['unplugged_scale_configure'] = client_window(3)
        assert fallback['configures'] > first['configures'] and fallback['configure_scale'] == 120, fallback
        send('ack_latest 3')
        full = result['unplugged_fullscreen'] = layout(3, True)
        assert rect(full) == rect(remaining) and client_window(3)['first_buffer_scale'] == 120, full
        record('disconnecting the requested output before its first buffer reconfigures fullscreen at primary scale')
        return

    send('prepare 2')
    ready_for_first_commit(2, ('maximize 2', 'fullscreen_on 2 '+right['name']))
    send('hold 2')
    before = client()['windows'][2]['configures']
    send('show 2 -1 0')
    wait(lambda: client()['windows'][2]['configures'] > before, 'initial configure after empty commit')
    assert client()['windows'][2]['configures'] == before+1 and window(2) is None
    send('ack_latest 2')
    initial = result['initial_fill_fullscreen'] = layout(2, True)
    assert initial['maximized'] and rect(initial) == rect(right), initial
    send('unfullscreen 2')
    filled = layout(2, False)
    assert filled['maximized'] and rect(filled) == rect(right['work_area']), filled
    record('the first empty commit configures the requested fullscreen and base fill on the named output')

    send('hide 2')
    wait(lambda: window(2) is None, 'the surface has unmapped')
    ready_for_first_commit(2, ('maximize 2', 'fullscreen_on 2 '+left['name'],
                               'unfullscreen 2', 'unmaximize 2'))
    send('show 2 -1 0')
    reopened = result['remapped_floating'] = layout(2, False)
    assert reopened['id'] == initial['id'] and not reopened['maximized'], reopened
    assert rect(reopened)[2:] == [320, 200], reopened
    send('destroy 2')
    record('a remapped surface waits for its empty commit and opens floating after mode cancellation')

    send('hold 0')
    send('fullscreen_on 0 '+right['name'])
    result['pending'] = pinned(original)
    send('ack_latest 0')
    full = result['full'] = layout(0, True)
    image = capture(desk.session['display'], desk.session['xauthority'], desk.run/'fullscreen-output.png',
                    desk.session['host_window'])
    assert rect(full) == rect(right), (rect(full), rect(right))
    assert (full['id'],full['pid']) == (original['id'],original['pid'])
    assert (full['buffer']['width'],full['buffer']['height']) == (right['width'],right['height'])
    target = (right['x']+right['width']//2, right['y']+right['height']//2)
    wait(lambda: capture(desk.session['display'], desk.session['xauthority'], desk.run/'fullscreen-output.png',
                         desk.session['host_window']).getpixel(target) == (32,64,96),
         'the named output actually paints the client buffer')
    assert image.size == (left['width']+right['width'],max(left['height'],right['height']))
    presses = client()['windows'][0]['presses']
    desk.send('mousemove', *target, 'click', 1)
    wait(lambda: client()['pointer'] == 0 and client()['windows'][0]['presses'] == presses+1,
         'input on the named output reaches the original surface')
    record('the original surface commits fullscreen and receives input on the requested output')

    send('unfullscreen 0')
    restored = result['restored'] = layout(0, False)
    source, destination = left['work_area'], right['work_area']
    x, y = [max(destination[axis],min(destination[axis]+destination[extent]-original[extent],
                destination[axis]+original[axis]-source[axis])) for axis,extent in (('x','width'),('y','height'))]
    assert rect(restored) == [x,y,original['width'],original['height']], restored
    record('leaving fullscreen restores the original size and relative position on the chosen output')

    send('hold 0')
    send('fullscreen_on 0 '+left['name'])
    pinned(restored)
    result['canceled_action'] = activate_window_menu(desk.control,desk.run,original['id'],desk.send,
                                                    operation='unfullscreen')['window_action']
    wait(lambda: (w := window(0)) and w['layout_pending'] and 'requested_mode' not in w,
         'the real menu cancels the proposed fullscreen mode')
    send('ack_latest 0')
    canceled = result['canceled'] = layout(0, False)
    assert (canceled['id'],rect(canceled)) == (original['id'],rect(restored)), canceled
    record('the Dock cancels an outstanding fullscreen request without moving the original window')

    activate_window_menu(desk.control,desk.run,original['id'],desk.send,operation='maximize')
    filled = wait(lambda: w if (w:=window(0)) and w['maximized'] and not w['layout_pending'] else None,
                  'the original window fills the right work area')
    assert rect(filled) == rect(destination), filled
    send('fullscreen_on 0 '+left['name'])
    full = layout(0, True)
    assert full['maximized'] and rect(full) == rect(left), full
    send('unfullscreen 0')
    returned = result['returned_fill'] = layout(0, False)
    assert returned['maximized'] and rect(returned) == rect(source), returned
    activate_window_menu(desk.control,desk.run,original['id'],desk.send,operation='unmaximize')
    floated = wait(lambda: w if (w:=window(0)) and not (w['maximized'] or w['layout_pending']) else None,
                   'the original window restores from fill on the left')
    assert (floated['id'],rect(floated)) == (original['id'],rect(original)), floated
    record('a filled window keeps its base layout across named fullscreen and restores its floating rectangle')

    send('hold 0')
    activate_window_menu(desk.control,desk.run,original['id'],desk.send,operation='move_to_other_display')
    pinned(floated)
    send('fullscreen_on 0 '+left['name'])
    pinned(floated)
    send('ack_latest 0')
    transferred = result['user_transfer'] = layout(0, True)
    assert rect(transferred) == rect(right) and transferred['id'] == original['id'], transferred
    send('hold 0')
    send('fullscreen_on 0 '+left['name'])
    pinned(transferred)
    send('ack_without_buffer 0')
    same_surface = result['equivalent_fullscreen_transfer'] = layout(0, True)
    assert rect(same_surface) == rect(left) and same_surface['buffer'] == transferred['buffer'], same_surface
    send('fullscreen_on 0 '+right['name'])
    send('ack_latest 0')
    assert rect(layout(0, True)) == rect(right)
    record('an already suitable fullscreen buffer can move between identical outputs without being reattached')
    send('unfullscreen 0')
    assert rect(layout(0, False)) == rect(restored)
    record('an explicit Dock display move keeps its destination when the client also requests fullscreen')

    send('create_fullscreen 1 '+right['name'])
    cold = result['first'] = layout(1, True)
    assert rect(cold) == rect(right), (rect(cold),rect(right))
    send('unfullscreen 1')
    cold_restored = result['first_restored'] = layout(1, False)
    assert cold_restored['id'] == cold['id'] and rect(cold_restored)[2:] == [520,360]
    assert destination['x'] <= cold_restored['x'] <= destination['x']+destination['width']-520
    assert destination['y'] <= cold_restored['y'] <= destination['y']+destination['height']-360
    record('a window can request a named fullscreen output before its first buffer and then leave fullscreen')


def exercise_released_resize_output_change(desk, client, send, window, original, result, record):
    def hotplug(connected):
        reply = (desk.remote.set_secondary_connected(connected) if desk.remote else
                 desk.control.request('set_virtual_secondary_connected', connected=connected))
        assert reply['status'] == 'accepted', reply
        return wait(lambda: outputs if len(outputs := desk.state()['outputs']) == (2 if connected else 1)
                    and outputs[0]['configuration_id'] == reply['configuration_id'] else None,
                    'the requested virtual output topology is applied')

    def point(output, x, y):
        return output['x'] + round((x - output['x']) * output['scale']), round(y * output['scale'])

    def state():
        return client()['windows'][0]

    def start_pointer_operation(output, x, y, operation):
        at = point(output, x, y)
        presses = state()['presses']
        desk.send('mousemove', *at, 'mousedown', 1)
        try:
            wait(lambda: state()['presses'] == presses + 1, 'the protocol client receives the real press')
            send(operation + ' 0')
        except Exception:
            desk.send('mouseup', 1)
            raise

    def resize_canvas(width, height):
        if desk.remote:
            reply = desk.remote.configure_output(width, height, 1)
            assert reply['status'] == 'accepted', reply
            wait(lambda: desk.state()['output_canvas']['configuration_id'] == reply['configuration_id'],
                 'the authenticated viewer applies the requested canvas dimensions')
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
        return wait(lambda: outputs if len(outputs := desk.state()['outputs']) == 2
                    and outputs[0]['physical_width'] == width // 2
                    and outputs[0]['physical_height'] == height else None, 'both virtual outputs are ready')

    left, right = resize_canvas(1920, 800)
    canvas = result['resize_canvas']
    on_secondary = canvas == 'secondary' or result['resize_hotplug'] == 'disconnect'
    reconnect = result['resize_hotplug'] == 'reconnect'
    if reconnect:
        source, = hotplug(False)
    elif on_secondary:
        source = right
        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='move_to_other_display')
        wait(lambda: (w := window(0)) and not w['layout_pending'] and w['x'] >= right['x']
             and state()['preferred_scale'] == round(right['scale'] * 120), 'the same client paints on the secondary')
    else:
        source = left
    if reconnect or canvas == 'primary':
        x, y, w, _ = rect(window(0))
        area = source['work_area']
        target = left['work_area']['width'] + 60 - w if reconnect else area['x'] + area['width'] - w - 40
        start_pointer_operation(source, x + 70, y + 60, 'move')
        try:
            for step in (1, 2, 3):
                desk.send('sleep', .08, 'mousemove', *point(source, x + 70 + round((target - x) * step / 3), y + 60))
            wait(lambda: abs(window(0)['x'] - target) <= 1, 'the client moves across the future work area edge')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not desk.control.request('metrics')['pointer_grabbed'], 'the title drag releases')

    x, y, width, height = rect(window(0))
    px, py = x + 72, y + 60
    steps = [(20, 16), (40, 28), (60, 36)]
    before = result['resize_before'] = rect(window(0))
    start_pointer_operation(source, px, py, 'resize')
    try:
        wait(lambda: state()['resizing'], 'the server starts the real resize')
        dx, dy = steps[0]
        desk.send('mousemove', *point(source, px + dx, py + dy))
        painted = wait(lambda: w if (w := window(0)) and rect(w) == [x+dx, y+dy, width-dx, height-dy]
                       else None, 'the first resized frame is painted')
        result['resize_painted'] = rect(painted)
        send('hold 0')
        for dx, dy in steps[1:]:
            count = state()['configures']
            desk.send('mousemove', *point(source, px + dx, py + dy))
            wait(lambda: state()['configures'] > count, 'a newer real resize configure reaches the client')
    finally:
        desk.send('mouseup', 1)
    wait(lambda: not state()['resizing'] and not desk.control.request('metrics')['pointer_grabbed'],
         'the release configure is received without painting its buffer')
    destinations = resize_canvas(1520, 800) if canvas else hotplug(reconnect)
    target_output = destinations[int(canvas == 'secondary')]
    area = target_output['work_area']
    shift_x = area['x'] - source['work_area']['x']
    shift_y = area['y'] - source['work_area']['y']
    current = window(0)
    result['resize_after_hotplug'] = rect(current)
    assert current['id'] == original['id'] and current['buffer'] == painted['buffer'], current
    dx, dy = steps[0]
    assert rect(current) == [x+shift_x+dx, y+shift_y+dy, width-dx, height-dy], result
    wait(lambda: desk.state()['output_canvas']['presented_configuration_id'] == destinations[0]['configuration_id'],
         'the new topology is presented while the client still holds its final frame')
    assert rect(window(0)) == rect(current) and window(0)['buffer'] == current['buffer']
    record('changing the output keeps the already painted resize frame in its work area coordinates')

    send('ack_first 0')
    dx, dy = steps[1]
    early = window(0)
    result['resize_earlier_commit'] = rect(early)
    assert rect(early) == [x+shift_x+dx, y+shift_y+dy, width-dx, height-dy], result
    send('ack_without_buffer 0')
    empty = window(0)
    assert (rect(empty), empty['buffer']) == (rect(early), early['buffer']), empty
    record('a late resize frame keeps its opposite edge and an empty acknowledgement keeps the painted frame')

    send('draw_held 0')
    dx, dy = steps[2]
    fitted_x = min(x+shift_x+dx, area['x']+area['width']-(width-dx))
    wanted = [fitted_x, y+shift_y+dy, width-dx, height-dy]
    buffer = [int(value * target_output['scale'] + 0.5) for value in wanted[2:]]
    final = wait(lambda: w if (w := window(0)) and rect(w) == wanted and not w['layout_pending']
                 and [w['buffer'][axis] for axis in ('width', 'height')] == buffer else None,
                 'the final frame is fitted on the current output')
    result['resize_final_commit'] = rect(final)
    assert (final['id'], final['pid'], final['window_generation']) == (
        original['id'], original['pid'], original['window_generation']), (before, final)
    presses = state()['presses']
    desk.send('mousemove', *point(target_output, final['x']+72, final['y']+60), 'click', 1)
    wait(lambda: state()['presses'] == presses + 1, 'the same client accepts a fresh click after its final resize')
    record('the final resize buffer fits the current output and the original window remains mapped')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--secondary-scale', type=float, choices=(1, 1.25, 1.5, 2), default=1)
    mode.add_argument('--single-output', action='store_true')
    mode.add_argument('--overview-transfer', action='store_true',
                      help='move a live overview card between mixed-scale outputs with a held pointer')
    mode.add_argument('--resize-hotplug', choices=('reconnect', 'disconnect'),
                      help='change the connectors before a released resize buffer is committed')
    mode.add_argument('--resize-canvas', choices=('primary', 'secondary'),
                      help='shrink the dual-output canvas before a released resize buffer is committed')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE','NAME'))
    args = parser.parse_args()
    if args.resize_hotplug or args.resize_canvas:
        args.secondary_scale = 1.25
    if args.overview_transfer:
        args.secondary_scale = 1.5
    base = Path(tempfile.mkdtemp(prefix='fullscreen-output-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'live'
    home.mkdir(mode=0o700)
    result = dict(passed=False, remote_input=args.remote_input, secondary_scale=args.secondary_scale,
                  single_output=args.single_output, resize_hotplug=args.resize_hotplug,
                  resize_canvas=args.resize_canvas, overview_transfer=args.overview_transfer, checks=[])
    refs = [Path('/tmp/.X11-unix/X1'),Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        product, launch = ROOT, SESSION['launch']
        if args.installed_bundle:
            product, result['bundle'], launch = SESSION['installed_launch'](*args.installed_bundle)
        result['source_sha256'] = {
            name: hashlib.sha256((product/name).read_bytes()).hexdigest()
            for name in ('crates/luma-compositor/src/window_layout.rs','crates/luma-compositor/src/handlers/xdg_shell.rs',
                         'crates/luma-compositor/src/handlers/scaling.rs','crates/luma-compositor/src/focus.rs',
                         'crates/luma-compositor/src/overview.rs',
                         'crates/luma-compositor/src/grabs/resize_grab.rs',
                         *presentation_sources(product))
        }
        result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        result['client_source_sha256'] = hashlib.sha256((ROOT/'tests/clients/modal_protocol.c').read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory(prefix='client-',dir=base) as directory:
            binary, result['protocol_sha256'] = build_fixture(Path(directory)/'build')
            result['client_sha256'] = hashlib.sha256(binary.read_bytes()).hexdigest()
            flags = ('--profile','release')
            if not args.single_output:
                flags += ('--with-virtual-dual-output','--virtual-secondary-scale',str(args.secondary_scale))
            with launch(run,home,None,remote=args.remote_input,extra_args=flags) as (process,session):
                core = Path('/proc',str(session['compositor_pid']),'exe').resolve()
                result['running_core_sha256'] = hashlib.sha256(core.read_bytes()).hexdigest()
                if args.installed_bundle:
                    assert core.is_relative_to(product)
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session,run,control) if args.remote_input else None
                    fixture = None
                    try:
                        desk = SESSION['Desktop'](run,session,control,remote)
                        environment = {'LUMA_MODAL_PROTOCOL_LOG':str(run/'fullscreen-client.json'),
                                       'LUMA_MODAL_PROTOCOL_FIT_CONFIGURES':'1'}
                        if args.secondary_scale != 1:
                            environment['LUMA_MODAL_PROTOCOL_FRACTIONAL_SCALE'] = '1'
                        fixture = launch_fifo_fixture(control,session,run,desk.send,
                                                      desktop_id='org.luma.FullscreenOutputProbe.desktop',
                                                      name='Fullscreen Output Probe',argv=[binary],
                                                      app_ids=['org.luma.ModalProtocol'],
                                                      environment=environment)
                        exercise(desk,fixture,result,record)
                        fixture.stdin.write(b'quit\n')
                        assert fixture.wait() == 0
                    finally:
                        if fixture:
                            if fixture.poll() is None:
                                fixture.terminate()
                                fixture.wait()
                            fixture.close()
                        if remote:
                            remote.close(control)
            assert process.returncode == 0 and [path_identity(path) for path in refs] == before
        record('the private display exits while the reference display is intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result,indent=2)+'\n')


if __name__ == '__main__':
    main()
