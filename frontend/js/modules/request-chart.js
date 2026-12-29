/* The chart of the request report: how the requests of a period ended, one stacked bar per client.
   A shape for the shared chart setup of spend-chart.js; the page sends every label translated. */

import { axisStyle, registerShape, tooltipBox, tooltipRow } from './spend-chart';
import { countFormatters } from './usage-charts';

registerShape('requests', {
    valid: (data) => Array.isArray(data.labels) && data.labels.length > 0 && Array.isArray(data.series),
    build(state, theme, width) {
        const { labels, series, locale } = state.data;
        const axis = axisStyle(theme);
        const count = countFormatters(locale);
        return {
            height: Math.max(140, labels.length * 34 + 72),
            option: {
                xAxis: { type: 'value', minInterval: 1, ...axis, axisLabel: { ...axis.axisLabel, formatter: count.axis, hideOverlap: true } },
                yAxis: {
                    type: 'category',
                    inverse: true,
                    data: labels,
                    ...axis,
                    axisTick: { show: false },
                    axisLabel: { ...axis.axisLabel, width: Math.min(220, Math.round(width * 0.35)), overflow: 'truncate' },
                    splitLine: { show: false },
                },
                series: series.map((one) => ({ type: 'bar', stack: 'all', name: one.name, data: one.values, barMaxWidth: 18, itemStyle: { borderColor: theme.surface, borderWidth: 1 } })),
                tooltip: {
                    trigger: 'axis',
                    axisPointer: { type: 'shadow' },
                    formatter: (list) => {
                        const items = Array.isArray(list) ? list : [list];
                        if (!items.length) return '';
                        return tooltipBox(items[0].name, items.map((item) => tooltipRow(item.color, item.seriesName, count.full(Number(item.value) || 0))));
                    },
                },
            },
        };
    },
});
