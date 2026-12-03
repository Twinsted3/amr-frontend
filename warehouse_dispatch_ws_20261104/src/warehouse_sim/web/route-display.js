'use strict';

// Older execution snapshots and recordings have geometry and positions only.
// Project onto the travel-ordered path, using observed motion to limit jumps.
window.RouteDisplay = (() => {
  function measure(points) {
    let distance = 0;
    const legs = [];
    for (let i = 1; i < points.length; i++) {
      const a = points[i - 1], b = points[i];
      const dx = b[0] - a[0], dy = b[1] - a[1];
      const length = Math.hypot(dx, dy);
      if (length > 0) legs.push({a, dx, dy, length, distance, next: i});
      distance += length;
    }
    return {points, legs};
  }

  function locate(path, pose, previous, tolerance, inferRetreat = false) {
    if (!Number.isFinite(pose?.[0]) || !Number.isFinite(pose?.[1])) return previous;
    const [x, y] = pose;
    const moved = previous ? Math.hypot(x - previous.x, y - previous.y) : 0;
    if (previous && moved < 0.01) return previous;
    const candidates = [];
    for (const leg of path.legs) {
      const {a, dx, dy, length, distance, next} = leg;
      const fraction = Math.max(0, Math.min(1, ((x - a[0]) * dx + (y - a[1]) * dy) / length ** 2));
      const start = [a[0] + fraction * dx, a[1] + fraction * dy];
      const arc = distance + fraction * length;
      const error = Math.hypot(x - start[0], y - start[1]);
      if (error > tolerance) continue;
      if (previous && (Math.abs(arc - previous.arc) > 2 * moved + tolerance ||
          (!inferRetreat && arc < previous.arc - tolerance))) continue;
      candidates.push({arc, start, error, next, x, y});
    }
    if (!candidates.length) return previous;
    const best = candidates.reduce((a, b) => b.error < a.error ? b : a);
    const ambiguous = candidates.some(candidate => candidate.error <= best.error + 0.025 &&
      Math.abs(candidate.arc - best.arc) > 2 * tolerance);
    if (ambiguous) return previous;
    if (previous) {
      const backwards = best.arc < previous.arc;
      const retreat = previous.retreat === true;
      if (retreat !== backwards && (Math.abs(best.arc - previous.arc) < 2 * tolerance || !inferRetreat)) return previous;
      best.retreat = backwards;
    }
    return best;
  }

  function suffix(path, position) {
    if (!position) return [];
    const tail = position.retreat ? path.points.slice(0, position.next).reverse() : path.points.slice(position.next);
    return [position.start, ...tail];
  }

  function liveRemaining(tracks, active, telemetry, version, fresh) {
    for (const name of tracks.keys()) {
      if (!active[name]) tracks.delete(name);
    }
    if (!fresh) return [];
    return Object.entries(active).map(([name, route]) => {
      if (Array.isArray(route.remaining_points)) return [name, route.remaining_points];
      if (!route.points?.length || route.at_checkpoint) return [name, []];
      const key = JSON.stringify([version, route.task_id, route.nodes, route.points]);
      let track = tracks.get(name);
      if (track?.key !== key) {
        track = {key, path: measure(route.points)};
        tracks.set(name, track);
      }
      track.position = locate(track.path, telemetry?.[name]?.pose, track.position, .45);
      return [name, suffix(track.path, track.position)];
    });
  }

  return {measure, locate, suffix, liveRemaining};
})();
