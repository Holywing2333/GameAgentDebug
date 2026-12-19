"""Feedback navigation using measured positions, player controls and optional visible tiles."""
from collections import deque
import math


def directions(keys):
    axes = []
    for word in ("left", "right", "up", "down"):
        options = [k for k in keys if k.lower().split("_")[-1] == word]
        if len(options) != 1:
            return []
        axes.extend(options)
    return axes


def _leg(start, goal, surface, blocked):
    """Choose the first straight leg of the shortest visible walk, avoiding failed cells."""
    if not surface:
        return goal
    cells = surface["centres"]
    step = surface["step"]
    source = min(map(tuple, cells), key=lambda c: math.dist(start, c))
    target = min(map(tuple, cells), key=lambda c: math.dist(goal, c))
    if source == target:
        return goal
    space = set(map(tuple, cells)) - blocked
    parents = {source: None}
    queue = deque([source])
    while queue and target not in parents:
        x, y = queue.popleft()
        for neighbour in ((x + step, y), (x - step, y), (x, y - step), (x, y + step)):
            if neighbour in space and neighbour not in parents:
                parents[neighbour] = (x, y)
                queue.append(neighbour)
    if target not in parents:
        return
    path = [target]
    while path[-1] != source:
        path.append(parents[path[-1]])
    axis = int(path[-2][0] == source[0])
    for point in reversed(path[:-1]):
        if point[1 - axis] != source[1 - axis]:
            break
        waypoint = point
    return waypoint


def move(player, actor, destination, radius, axes, surface, *, speed=None, done=lambda: False):
    """Recompute after each feedback batch. A failed move cannot consume later orders."""
    hz = player.context["project_ticks_per_second"]
    rate = speed / hz if speed else None
    blocked = set()
    epoch = player.state["scene_epoch"]
    for _ in range(64):
        nodes = player.state["nodes"]
        start = nodes.get(actor, {}).get("@xy")
        goal = nodes.get(destination, {}).get("@xy") if isinstance(destination, str) else destination
        if done():
            return
        if not start or not goal or epoch != player.state["scene_epoch"]:
            return "changed scene or missing destination"
        distance = math.dist(start, goal)
        if distance <= radius:
            return
        waypoint = _leg(start, goal, surface, blocked)
        if waypoint is None:
            return "no walkable route"
        delta = [t - s for s, t in zip(start, waypoint)]
        axis = max(range(2), key=lambda i: abs(delta[i]))
        key = axes[axis * 2 + int(delta[axis] > 0)]
        length = min(abs(delta[axis]), max(1, distance - radius * 0.8))
        frames = max(1, round(length / rate)) if rate else 3
        player.step([key], min(frames, hz // 2 or 1))
        if done():
            return
        after = player.state["nodes"].get(actor, {}).get("@xy")
        if not after or epoch != player.state["scene_epoch"]:
            return "actor left scene"
        travel = abs(after[axis] - start[axis])
        if travel < 0.01:
            if not surface:
                return "motion blocked"
            step = surface["step"]
            obstacle = list(start)
            obstacle[axis] += math.copysign(step * 0.65, delta[axis])
            cell = min(map(tuple, surface["centres"]), key=lambda c: math.dist(obstacle, c))
            if cell in blocked:
                return "motion blocked twice"
            blocked.add(cell)
        elif rate is None or travel / frames > rate * 0.9:
            rate = travel / frames
    return "navigation horizon"
