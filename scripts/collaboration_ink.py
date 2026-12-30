"""Translate a bounded annotation in capture or logical desktop pixels to viewer ink."""
import math

from collaboration_wait import Unavailable

TOOLS = ('point', 'pen', 'arrow', 'box', 'ellipse', 'undo', 'clear')


def coordinates(request, size, controls=None):
    tool = request.get('tool')
    if tool not in TOOLS:
        raise ValueError()
    width, height = size
    supplied = {key for key in ('x', 'y', 'control', 'points') if key in request}
    if tool in ('undo', 'clear'):
        if supplied:
            raise ValueError()
        return []
    if tool == 'point':
        if supplied == {'control'} and isinstance(request['control'], str):
            name = request['control']
            if not controls or name not in controls:
                raise Unavailable('unknown_control')
            points = [controls[name]]
        elif supplied == {'x', 'y'}:
            points = [[request['x'], request['y']]]
        else:
            raise ValueError()
    else:
        points = request.get('points')
        if supplied != {'points'} or not isinstance(points, list) or not 2 <= len(points) <= 512:
            raise ValueError()
        if tool != 'pen' and len(points) != 2:
            raise ValueError()
    for point in points:
        if not isinstance(point, list) or len(point) != 2 or any(
                type(v) not in (int, float) or not 0 <= v <= limit for v, limit in zip(point, size)):
            raise ValueError()

    if tool in ('ellipse', 'arrow', 'box'):
        (x, y), (end_x, end_y) = points
        dx, dy = end_x - x, end_y - y
        if (dx == dy == 0) or (tool != 'arrow' and (dx == 0 or dy == 0)):
            raise ValueError()
        if tool == 'box':
            points = [(x, y), (end_x, y), (end_x, end_y), (x, end_y), (x, y)]
        elif tool == 'ellipse':
            points = [(x + dx * (1 + math.cos(i * math.tau / 64)) / 2,
                       y + dy * (1 + math.sin(i * math.tau / 64)) / 2) for i in range(65)]
        else:
            length = math.hypot(dx, dy)
            scale = min(.36, 20 / length)
            # Build the arrowhead before normalizing, to preserve its angles on wide screens.
            left, top = end_x - dx * scale, end_y - dy * scale
            ax, ay = dy * scale * .53, dx * scale * .53
            points = [(x, y), (end_x, end_y), (left + ax, top - ay),
                      (end_x, end_y), (left - ax, top + ay)]
    return [round(10000 * max(0, min(v, limit)) / limit)
            for point in points for v, limit in zip(point, (width, height))]
