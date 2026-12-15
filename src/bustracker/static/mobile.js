/* Phone behaviour: sheet state classes, drag-to-resize/close handles, layout measurements.
 * Everything here is progressive: on desktop the handles are hidden by CSS and nothing changes. */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const root = document.documentElement, body = document.body;
  const SHEETS = ['planner', 'panel'];

  // Body classes + CSS variables the stylesheet uses to stack sheets, tracker, controls and legend.
  function sync() {
    body.classList.toggle('sheet-open', SHEETS.some((id) => !$(id).hidden));
    const trk = $('tracker');
    body.classList.toggle('tracking', !trk.hidden);
    root.style.setProperty('--tracker-h', trk.hidden ? '0px' : trk.offsetHeight + 8 + 'px');
    const pl = $('planner'), pn = $('panel');
    const sheetH = Math.max(pl.hidden ? 0 : pl.offsetHeight, pn.hidden ? 0 : pn.offsetHeight);
    root.style.setProperty('--sheet-px', sheetH ? sheetH + 8 + 'px' : '0px');
    root.style.setProperty('--topbar-h', $('topbar').offsetHeight + 'px');
  }
  const mo = new MutationObserver(sync);
  for (const id of [...SHEETS, 'tracker']) mo.observe($(id), { attributes: true, attributeFilter: ['hidden'] });
  if (window.ResizeObserver) { const ro = new ResizeObserver(sync); ro.observe($('topbar')); ro.observe($('tracker')); ro.observe($('planner')); ro.observe($('panel')); }
  addEventListener('resize', sync); addEventListener('orientationchange', sync);
  sync();

  // Grab handle: tap = expand/collapse, drag down = collapse then close, drag up = expand.
  const closeSheet = (id) => (id === 'planner' ? closePlanner() : closePanel());
  for (const id of SHEETS) {
    const sheet = $(id), g = document.createElement('div');
    g.className = 'grab'; g.setAttribute('role', 'button'); g.setAttribute('aria-label', 'Resize or swipe down to close');
    sheet.prepend(g);
    let y0 = null, moved = false;
    g.addEventListener('pointerdown', (e) => { y0 = e.clientY; moved = false; g.setPointerCapture(e.pointerId); sheet.style.transition = 'none'; });
    g.addEventListener('pointermove', (e) => {
      if (y0 == null) return;
      const dy = e.clientY - y0;
      if (Math.abs(dy) > 5) moved = true;
      if (dy > 0) sheet.style.transform = `translateY(${dy}px)`;
    });
    const end = (e) => {
      if (y0 == null) return;
      const dy = e.clientY - y0; y0 = null;
      sheet.style.transition = ''; sheet.style.transform = '';
      if (!moved) { sheet.classList.toggle('expanded'); return; }
      if (dy > 90) { if (sheet.classList.contains('expanded')) sheet.classList.remove('expanded'); else closeSheet(id); }
      else if (dy < -50) sheet.classList.add('expanded');
    };
    g.addEventListener('pointerup', end); g.addEventListener('pointercancel', end);
  }

  // Keep the focused field visible when the on-screen keyboard opens (iOS does not resize the layout).
  document.addEventListener('focusin', (e) => {
    if (!matchMedia('(max-width: 700px)').matches || !/^(INPUT|SELECT)$/.test(e.target.tagName)) return;
    setTimeout(() => e.target.scrollIntoView({ block: 'center', behavior: 'smooth' }), 300);
  });
})();
