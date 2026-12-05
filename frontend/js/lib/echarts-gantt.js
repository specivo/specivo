/* Apache ECharts, tree-shaken to what the project timeline (Gantt) uses.

   The custom series (renderItem draws the bars, milestones, dependency lines
   and group bands), the grid, tooltip, dataZoom (slider and wheel), markLine
   (today, version dates), markArea (sprints) and aria components, and the SVG
   renderer. A module of its own, not lib/echarts.js: registering the custom
   series and dataZoom there would put them in the spend chart bundle too.
   Import ECharts for the timeline through this module only.

   markMarks() tags the SVG elements of the marks: the SVG renderer writes an
   element's metadata as `ecmeta_*` attributes when a metadata getter is
   registered (zrender's registerSSRDataGetter, the hook ECharts' own SSR mode
   uses). The getter answers only for elements named "sp-tl:<kind>:<ref>", so
   a mark's SVG node carries ecmeta_sp_mark="<kind>" and ecmeta_sp_ref="<ref>",
   which tests and assistive tooling can query; every other element gets
   nothing. Refs are issue keys (letters, digits, a hyphen), never titles.

   Licences: as lib/echarts.js (ECharts Apache-2.0, zrender BSD-3-Clause,
   tslib 0BSD; see specivo/static/vendor/LICENSES/). */

import { init, use } from 'echarts/core';
import { CustomChart } from 'echarts/charts';
import {
    AriaComponent,
    DataZoomInsideComponent,
    DataZoomSliderComponent,
    GridComponent,
    MarkAreaComponent,
    MarkLineComponent,
    TooltipComponent,
} from 'echarts/components';
import { SVGRenderer } from 'echarts/renderers';
import { registerSSRDataGetter } from 'zrender/lib/zrender.js';

use([
    CustomChart,
    AriaComponent,
    DataZoomInsideComponent,
    DataZoomSliderComponent,
    GridComponent,
    MarkAreaComponent,
    MarkLineComponent,
    TooltipComponent,
    SVGRenderer,
]);

/** The element name prefix markMarks() answers for. */
export const MARK_NAME_PREFIX = 'sp-tl:';
const REF_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;

/** The metadata of one element: what the SVG renderer writes as ecmeta_* attributes. */
function markMeta(el) {
    const name = el && typeof el.name === 'string' ? el.name : '';
    if (name.indexOf(MARK_NAME_PREFIX) !== 0) return undefined;
    const parts = name.slice(MARK_NAME_PREFIX.length).split(':');
    const kind = parts[0];
    const ref = parts.slice(1).join(':');
    if (!/^[a-z-]{1,20}$/.test(kind) || (ref && !REF_PATTERN.test(ref))) return undefined;
    // The renderer reads it through each(callback(value, key)), as from a zrender HashMap.
    return {
        each(callback) {
            callback(kind, 'sp_mark');
            if (ref) callback(ref, 'sp_ref');
        },
    };
}

let marking = false;

/** Tag the timeline's marks in the SVG (see the module comment). Safe to call twice. */
export function markMarks() {
    if (marking) return;
    marking = true;
    registerSSRDataGetter(markMeta);
}

/** The element name markMarks() turns into attributes: kind (bar, milestone, …) and an issue ref. */
export function markName(kind, ref) {
    return `${MARK_NAME_PREFIX}${kind}${ref ? `:${ref}` : ''}`;
}

// Named exports only, as in lib/echarts.js.
export { init };
