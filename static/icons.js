(function (root) {
  "use strict";

  // 状態は、色が見分けられなくても分かるように、輪郭と塗りの形を変える
  const DISC = '<circle cx="10" cy="10" r="9" fill="currentColor"/>';
  const RING = '<circle cx="10" cy="10" r="7"/>';
  const SHAPES = {
    user: `${DISC}<g class="icon-cut-fill"><circle cx="10" cy="7.4" r="2.5"/><path d="M5.2 14.6a4.8 4.2 0 0 1 9.6 0z"/></g>`,
    alert: '<path d="M10 2.2 18.4 17H1.6z" fill="currentColor"/><path class="icon-cut" d="M10 7.6v4.2M10 14.3v.2"/>',
    today: '<rect x="2.5" y="4" width="15" height="13.5" rx="2"/><path d="M2.5 8.2h15M6.5 2v3.4M13.5 2v3.4"/><rect x="8" y="10.6" width="4.4" height="4.4" fill="currentColor" stroke="none"/>',
    done: `${DISC}<path class="icon-cut" d="m6 10.4 2.7 2.7L14 7.6"/>`,
    doing: `${RING}<path d="M10 3a7 7 0 0 1 0 14z" fill="currentColor" stroke="none"/>`,
    scheduled: `${RING}<path d="M10 6v4.2l2.8 1.8"/>`,
    wait: '<path d="M5 2.8h10M5 17.2h10M6 2.8c0 4.2 3 5 4 7.2 1-2.2 4-3 4-7.2M6 17.2c0-4.2 3-5 4-7.2 1 2.2 4 3 4 7.2"/><path d="M7.4 17c.3-2 1.6-2.6 2.6-3.6 1 1 2.3 1.6 2.6 3.6z" fill="currentColor" stroke="none"/>',
    high: '<path d="m4.5 10 5.5-5.5 5.5 5.5M4.5 15.5 10 10l5.5 5.5"/>',
    planned: RING,
    report: '<circle cx="10" cy="10" r="3" fill="currentColor" stroke="none"/>',
    goal: '<path d="M5 18V2.8M5 3.4h10.6l-2.4 3.7 2.4 3.7H5"/>',
    lock: '<rect x="4" y="9" width="12" height="8.5" rx="1.5"/><path d="M6.8 9V6.2a3.2 3.2 0 0 1 6.4 0V9"/>',
    hash: '<path d="M7.6 3 6 17M14 3l-1.6 14M3.6 7.4h13.2M3.2 12.6h13.2"/>',
    link: '<path d="M8.4 11.6a3.4 3.4 0 0 0 4.8 0l2.9-2.9a3.4 3.4 0 0 0-4.8-4.8l-1.2 1.2M11.6 8.4a3.4 3.4 0 0 0-4.8 0l-2.9 2.9a3.4 3.4 0 0 0 4.8 4.8l1.2-1.2"/>',
  };

  // label を渡さないアイコンは、隣の文字と同じ意味なので読み上げない
  function icon(name, label = "") {
    const aria = label ? `role="img" aria-label="${label}"` : 'aria-hidden="true"';
    return `<svg class="icon icon-${name}" viewBox="0 0 20 20" ${aria}>${label ? `<title>${label}</title>` : ""}${SHAPES[name]}</svg>`;
  }

  const exported = { icon };
  root.DecisionInboxIcons = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
