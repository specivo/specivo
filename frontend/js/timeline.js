/* ============================================================
   Timeline entry — bundled on its own into timeline.min.js.

   Holds Apache ECharts' custom series (tree-shaken, see
   lib/echarts-gantt.js), so only the project timeline page loads
   it, from its chart_js block (pages/timeline/index.html), and
   rescheduling on the chart: drag, the bar stand-ins, the table's
   rows and the date form (modules/timeline-drag.js, timeline-keys.js),
   and the pan buttons of the toolbar (modules/timeline-pan.js).
   The script is deferred, so the document is parsed when it runs.
   ============================================================ */
import { initTimelines } from './modules/timeline';
import { initTimelineDrag } from './modules/timeline-drag';
import { initTimelineKeys } from './modules/timeline-keys';
import { initTimelinePan } from './modules/timeline-pan';

/** The chart, then panning and rescheduling on it (through window.spTimeline, the chart's one registry). */
function start() {
    initTimelines();
    initTimelineDrag(window.spTimeline);
    initTimelineKeys(window.spTimeline);
    initTimelinePan(window.spTimeline);
}

// Once per page: a second copy (the script run again) would keep its own registry of charts.
window.spTimelineBoots = (window.spTimelineBoots || 0) + 1;
if (window.spTimeline) {
    // Already running.
} else if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
} else {
    start();
}
