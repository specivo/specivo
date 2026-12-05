/* ============================================================
   Timeline entry — bundled on its own into timeline.min.js.

   Holds Apache ECharts' custom series (tree-shaken, see
   lib/echarts-gantt.js), so only the project timeline page loads
   it, from its chart_js block (pages/timeline/index.html).
   The script is deferred, so the document is parsed when it runs.
   ============================================================ */
import { initTimelines } from './modules/timeline';

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => initTimelines());
} else {
    initTimelines();
}
