/* App-ness: service worker, "new version" prompt, install hint, offline banner, home-screen shortcuts. */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const standalone = () => matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
  const store = { get: (k) => { try { return localStorage.getItem(k); } catch (_) { return null; } },
                  set: (k, v) => { try { localStorage.setItem(k, v); } catch (_) { /* blocked */ } } };
  const bar = (cls, ...kids) => { const d = document.createElement('div'); d.className = 'appbar ' + cls; d.append(...kids); document.body.append(d); return d; };
  const btn = (label, fn, cls) => { const b = document.createElement('button'); b.textContent = label; b.onclick = fn; if (cls) b.className = cls; return b; };

  /* ---- service worker + update prompt */
  if ('serviceWorker' in navigator) {
    addEventListener('load', async () => {
      let reg;
      try { reg = await navigator.serviceWorker.register('/sw.js'); } catch (_) { return; }
      const offer = (worker) => {
        if (document.querySelector('.appbar.update')) return;
        const b = bar('update', document.createTextNode('A new version is ready. '),
          btn('Update', () => worker.postMessage('skip-waiting'), 'primary'), btn('Later', () => b.remove()));
      };
      if (reg.waiting && navigator.serviceWorker.controller) offer(reg.waiting);
      reg.addEventListener('updatefound', () => {
        const w = reg.installing;
        w && w.addEventListener('statechange', () => { if (w.state === 'installed' && navigator.serviceWorker.controller) offer(w); });
      });
      let reloaded = false;
      navigator.serviceWorker.addEventListener('controllerchange', () => { if (!reloaded) { reloaded = true; location.reload(); } });
      setInterval(() => reg.update().catch(() => {}), 30 * 60 * 1000); // an open app picks up new versions too
    });
  }

  /* ---- offline banner */
  let off = null;
  const net = () => {
    if (navigator.onLine === false) { if (!off) off = bar('offline', document.createTextNode('You are offline — live buses and planning resume when you are back online.')); }
    else if (off) { off.remove(); off = null; }
  };
  addEventListener('online', net); addEventListener('offline', net); net();

  /* ---- install hint (once; not when already installed) */
  let deferred = null;
  const ios = /iphone|ipad|ipod/i.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  const showInstall = () => {
    if (standalone() || store.get('bt.installDismissed') || document.querySelector('.appbar.install')) return;
    const close = () => { store.set('bt.installDismissed', '1'); b.remove(); };
    const b = deferred
      ? bar('install', document.createTextNode('Install Delhi Buses on your phone'), btn('Install', async () => { deferred.prompt(); await deferred.userChoice; deferred = null; close(); }, 'primary'), btn('Not now', close))
      : ios ? bar('install', document.createTextNode('Install: tap Share, then “Add to Home Screen”.'), btn('Got it', close, 'primary')) : null;
  };
  addEventListener('beforeinstallprompt', (e) => { e.preventDefault(); deferred = e; setTimeout(showInstall, 15000); });
  if (ios && !standalone()) setTimeout(showInstall, 20000);
  addEventListener('appinstalled', () => { document.querySelector('.appbar.install')?.remove(); store.set('bt.installDismissed', '1'); });

  /* ---- home-screen shortcuts (?open=plan | find) */
  const want = new URLSearchParams(location.search).get('open');
  if (want === 'plan' || want === 'find') {
    addEventListener('load', () => setTimeout(() => { openPlanner(); switchTab(want); if (want === 'find') $('fd-route').focus(); }, 400));
  }
})();
