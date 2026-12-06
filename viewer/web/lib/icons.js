const SVG_NS = 'http://www.w3.org/2000/svg';

const SHAPES = {
  home: [
    ['path', { d: 'M3.5 10.5 10 4.2l6.5 6.3' }],
    ['path', { d: 'M5.5 9.2v6.6a1 1 0 0 0 1 1h7a1 1 0 0 0 1-1V9.2' }],
  ],
  ig: [
    ['rect', { x: '3.5', y: '3.5', width: '13', height: '13', rx: '3.6' }],
    ['circle', { cx: '10', cy: '10', r: '3.1' }],
    ['circle', { cx: '13.7', cy: '6.3', r: '.8', fill: 'currentColor', stroke: 'none' }],
  ],
  x: [
    ['path', { d: 'M4.5 4.2 15.5 15.8' }],
    ['path', { d: 'M15.5 4.2 4.5 15.8' }],
  ],
  tt: [
    ['path', { d: 'M11.6 4.2v8.2a2.8 2.8 0 1 1-2.1-2.7' }],
    ['path', { d: 'M11.6 4.2c.7 1.8 2 2.9 3.9 3.1' }],
  ],
  status: [
    ['path', { d: 'M2.8 10.5h3l1.8-4.5 3.2 8 1.9-3.5h4.5' }],
  ],
  relationships: [
    ['circle', { cx: '7.4', cy: '7.4', r: '2.5' }],
    ['path', { d: 'M3.2 15.6c.4-2.3 2.1-3.6 4.2-3.6s3.8 1.3 4.2 3.6' }],
    ['circle', { cx: '13.8', cy: '8.2', r: '2' }],
    ['path', { d: 'M12.5 12.4c1.8.2 3.3 1.3 3.8 3.2' }],
  ],
  sun: [
    ['circle', { cx: '10', cy: '10', r: '3.1' }],
    ['path', { d: 'M10 2.8v1.8M10 15.4v1.8M2.8 10h1.8M15.4 10h1.8M4.9 4.9l1.3 1.3M13.8 13.8l1.3 1.3M15.1 4.9l-1.3 1.3M6.2 13.8l-1.3 1.3' }],
  ],
  moon: [
    ['path', { d: 'M15.2 12.1A5.8 5.8 0 0 1 7.9 4.8a5.8 5.8 0 1 0 7.3 7.3Z' }],
  ],
  system: [
    ['circle', { cx: '10', cy: '10', r: '6.2' }],
    ['path', { d: 'M10 3.8v12.4a6.2 6.2 0 0 0 0-12.4Z', fill: 'currentColor', stroke: 'none' }],
  ],
  search: [
    ['circle', { cx: '9', cy: '9', r: '5.2' }],
    ['path', { d: 'm13 13 3.6 3.6' }],
  ],
  arrowUpRight: [
    ['path', { d: 'M6 14 14 6' }],
    ['path', { d: 'M7.5 6H14v6.5' }],
  ],
  close: [
    ['path', { d: 'M5.5 5.5 14.5 14.5M14.5 5.5 5.5 14.5' }],
  ],
  chevronLeft: [
    ['path', { d: 'M12.2 5 7.2 10l5 5' }],
  ],
  chevronRight: [
    ['path', { d: 'M7.8 5 12.8 10l-5 5' }],
  ],
};

export function icon(name, className = 'viewer-icon') {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 0 20 20');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.75');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  if (className) svg.setAttribute('class', className);
  for (const [tag, attrs] of SHAPES[name] || []) {
    const shape = document.createElementNS(SVG_NS, tag);
    for (const [key, value] of Object.entries(attrs)) shape.setAttribute(key, value);
    svg.append(shape);
  }
  return svg;
}
