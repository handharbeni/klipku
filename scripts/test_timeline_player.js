// Run with node --test scripts/test_timeline_player.js.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { runInNewContext } = require('node:vm');
const app = readFileSync(require.resolve('../ui/app.js'), 'utf8');

function player() {
  const state = { curSeg: 0, segments: [{s: 4, e: 8}, {s: 23, e: 28}], timeline: [
    {s: 25, e: 28, offset: 0}, {s: 4, e: 8, offset: 3}, {s: 23, e: 28, offset: 7},
  ] };
  const video = {currentTime: 25, paused: false, pause() { this.paused = true; }};
  const scope = {ED: state, $: () => video, drawOverlay() {}, requestAnimationFrame() {}};
  const mapping = app.slice(app.indexOf('function edTotalDur'), app.indexOf('function edSyncPeakBounds'));
  const playback = app.slice(app.indexOf('function edLoop'), app.indexOf("$('ed-video').addEventListener('ended'"));
  runInNewContext(mapping + playback, scope);
  return {scope, state, video};
}

test('seek boundaries and repeated source frames keep their output occurrence', () => {
  const {scope, state, video} = player();
  assert.equal(scope.edTotalDur(), 12);
  assert.equal(scope.edSegmentIndex(1), 2);
  for (const [time, index, source] of [[0, 0, 25], [3, 1, 4], [7, 2, 23], [9, 2, 25], [12, 2, 28]]) {
    const mapped = scope.edMapRelToSrc(time);
    assert.equal(mapped.srcT, source);
    assert.equal(mapped.segIdx, index);
    state.curSeg = index;
    video.currentTime = source;
    assert.equal(scope.edRel(), time);
  }
});

test('playback advances through both cuts and rewinds after the final occurrence', () => {
  const {scope, state, video} = player();
  for (const [end, next, source] of [[28, 1, 4], [8, 2, 23], [28, 0, 25]]) {
    video.currentTime = end;
    scope.edLoop();
    assert.equal(state.curSeg, next);
    assert.equal(video.currentTime, source);
  }
  assert.equal(video.paused, true);
});
