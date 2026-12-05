/* ============================================================
   Timeline entry — bundled on its own into timeline.min.js.

   Holds Apache ECharts' custom series (tree-shaken, see
   lib/echarts-gantt.js), so only the project timeline page loads
   it, from its chart_js block (pages/timeline/index.html).
   The script is deferred, so the document is parsed when it runs.
   ============================================================ */
import { initTimelines } from './modules/timeline';

// Once per page: a second copy (the script run again) would keep its own registry of charts.
window.spTimelineBoots = (window.spTimelineBoots || 0) + 1;
if (window.spTimeline) {
    // Already running.
} else if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => initTimelines());
} else {
    initTimelines();
}
