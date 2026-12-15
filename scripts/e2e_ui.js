/* Browser end-to-end test of the planner and tracker.
 *   npm i -g playwright   (or any install that provides `playwright`)
 *   bustracker serve &    then:  BASE=http://localhost:8000 node scripts/e2e_ui.js
 * Map tiles and the Nominatim geocoder are stubbed, so it runs offline. */
const { chromium } = require('playwright');
const BASE = process.env.BASE || 'http://localhost:8000';
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==','base64');
(async () => {
  const b = await chromium.launch();
  const ctx = await b.newContext({ viewport: { width: 1280, height: 820 }, permissions: ['geolocation'], geolocation: { latitude: 28.6315, longitude: 77.2167 } });
  const p = await ctx.newPage(); const errs = [];
  p.on('pageerror', e => errs.push('PAGEERR ' + e.message));
  p.on('console', m => { if (m.type()==='error' && !/Failed to load resource|ERR_/.test(m.text())) errs.push('CONSOLE ' + m.text()); });
  await p.route(/openstreetmap.org/, r => r.request().url().includes('nominatim') ? r.abort() : r.fulfill({ status: 200, contentType: 'image/png', body: PNG }));
  await p.goto(BASE + '/'); await p.waitForTimeout(4000);
  const ok = (c, m) => { console.log((c ? 'PASS ' : 'FAIL ') + m); if (!c) process.exitCode = 1; };

  // pick two real stops on one route via API
  const v = await (await p.request.get(BASE + '/api/vehicles')).json();
  const det = await (await p.request.get(BASE + '/api/vehicles/' + v.vehicles[3][0] + '?stops=80')).json();
  const A = det.upcoming[4], B = det.upcoming[14];
  console.log('route', det.route_name, 'from', A.name, 'to', B.name);

  await p.click('#btn-plan'); ok(await p.isVisible('#planner'), 'planner opens');
  // From: type stop name, Enter, choose suggestion
  await p.fill('#pl-from', A.name);
  await p.waitForSelector('#pl-from-sug li[tabindex]'); await p.click('#pl-from-sug li[tabindex]');
  ok((await p.inputValue('#pl-from')).includes(A.name.split(' #')[0]), 'from set via search: ' + await p.inputValue('#pl-from'));
  await p.fill('#pl-to', B.name);
  await p.waitForSelector('#pl-to-sug li[tabindex]'); await p.click('#pl-to-sug li[tabindex]');
  await p.click('#pl-go'); await p.waitForSelector('#pl-results .card', { timeout: 10000 });
  const cards = await p.locator('#pl-results .card').count(); ok(cards >= 1, `leave-now results: ${cards} option(s)`);
  // arrival time + fare are small print inside the card (no separate big box)
  ok((await p.locator('#pl-eta').count()) === 0, 'no separate arrival box');
  const cardTxt = (await p.locator('#pl-results .card').first().innerText()).replace(/\n+/g, ' | ');
  ok(/Reach .* by \d{1,2}:\d{2}/.test(cardTxt) && /likely/.test(cardTxt), 'arrival time shown in the card: ' + cardTxt.slice(0, 100));
  ok(/Fare about ₹\d+ non-AC/.test(cardTxt), 'fare shown in the card');
  const o0 = await p.evaluate(() => PL.results.options[0]);
  // clicking a bus on the map shows when THAT bus reaches From / To
  await p.evaluate((vid) => selectBus(vid), o0.vehicle_id); await p.waitForSelector('#panel .eta-sum', { timeout: 8000 });
  const busEta = (await p.innerText('#panel .eta-sum')).replace(/\n+/g, ' | ');
  ok(/Board at/.test(busEta) && /Reaches/.test(busEta) && /\d{1,2}:\d{2}/.test(busEta), 'bus panel shows trip on this bus: ' + busEta.slice(0, 140));
  await p.click('#close');
  console.log('  first card:', (await p.locator('#pl-results .card').first().innerText()).replace(/\n+/g, ' | ').slice(0, 330));
  
  // leave later
  await p.check('input[name=when][value=later]'); ok(!(await p.isDisabled('#pl-when')), 'datetime enabled for "Leave at"');
  await p.click('#pl-go'); await p.waitForTimeout(1500);
  const txt = await p.innerText('#pl-results'); ok(/typical traffic|estimate/i.test(txt), 'future departure flagged as estimate');
  await p.check('input[name=when][value=now]');

  // bus-number filter
  await p.fill('#pl-route', det.route_name); await p.click('#pl-go'); await p.waitForTimeout(1500);
  ok((await p.locator('#pl-results .badge').allInnerTexts()).every(t => t === det.route_name), 'bus-number filter restricts results');
  await p.fill('#pl-route', ''); await p.click('#pl-go'); await p.waitForSelector('#pl-results .card');

  // track from a live card
  const trackBtn = p.locator('#pl-results .card button.primary').first();
  if (await trackBtn.count()) {
    await trackBtn.click(); await p.waitForSelector('#tracker:not([hidden])'); await p.waitForTimeout(2500);
    console.log('  tracker:', (await p.innerText('#tracker')).replace(/\n+/g, ' | ').slice(0, 300));
    ok(/in \d|Get off|Next/.test(await p.innerText('#tr-main')), 'tracker shows destination countdown');
    // reload -> resumes
    await p.reload(); await p.waitForTimeout(4500);
    ok(await p.isVisible('#tracker'), 'tracking resumes after page reload');
    await p.click('#tr-stop'); ok(!(await p.isVisible('#tracker')), 'stop tracking hides tracker');
  } else console.log('SKIP no live card to track');

  // Find a bus tab
  await p.click('#btn-plan').catch(()=>{}); if (!(await p.isVisible('#planner'))) await p.click('#btn-plan');
  await p.click('#tab-find'); await p.fill('#fd-route', det.route_name); await p.click('#fd-go');
  await p.waitForSelector('#fd-results .busrow'); const rows = await p.locator('#fd-results .busrow').count(); ok(rows > 0, `bus finder lists ${rows} live buses`);
  await p.locator('#fd-results .busrow button').last().click(); await p.waitForSelector('#tracker:not([hidden])');
  // choose a destination in-tracker and watch alerts fire (pick stop ~2 ahead)
  const opts = await p.locator('#tr-dest option').count(); ok(opts > 3, `destination dropdown has ${opts} stops`);
  await p.selectOption('#tr-dest', { index: 3 }); await p.waitForTimeout(3000);
  console.log('  main:', (await p.innerText('#tr-main')).replace(/\n/g, ' | '));
  console.log('  toasts:', (await p.locator('.toast').allInnerTexts()).join(' // '));
  // GPS: which bus am I on
  await p.click('#tr-stop'); await p.click('#fd-here'); await p.waitForTimeout(2000);
  console.log('  here:', (await p.innerText('#fd-results')).replace(/\n+/g,' | ').slice(0,160));
  // my location -> from
  await p.click('#tab-plan'); await p.fill('#pl-from', ''); await p.click('#pl-from-gps');
  await p.waitForSelector('#pl-from-sug li[tabindex]', { timeout: 5000 });
  ok((await p.innerText('#pl-from-sug')).includes('nearest to you'), 'my location lists the nearest bus stops');
  await p.click('#pl-from-sug li[tabindex]');
  const gpsPick = await p.inputValue('#pl-from'); ok(gpsPick && gpsPick !== 'My location', 'from is a real stop: ' + gpsPick);
  // focusing an empty field offers stops near the map centre; free text that is not a stop is rejected
  await p.fill('#pl-to', ''); await p.click('#pl-to');
  await p.waitForSelector('#pl-to-sug li[tabindex]'); ok((await p.innerText('#pl-to-sug')).includes('near the map centre'), 'empty field lists nearby stops');
  await p.fill('#pl-to', 'Zzyzx Nowhere Place'); await p.waitForSelector('#pl-to-sug li.none');
  ok((await p.innerText('#pl-to-sug')).includes('No bus stop matches') && (await p.locator('#pl-to-sug li[tabindex]').count()) === 0, 'non-stop text offers nothing to pick');
  await p.click('#pl-go'); await p.waitForSelector('.toast'); ok((await p.locator('.toast').allInnerTexts()).join().includes('Pick a boarding stop'), 'cannot plan without picking stops');
  // bad input handling in UI: XSS-ish place name
  await p.fill('#pl-to', '<img src=x onerror=window.__x=1>'); await p.waitForTimeout(800);
  ok(!(await p.evaluate(() => window.__x)), 'markup in search text is inert');
  console.log(errs.length ? errs.join('\n') : 'no JS errors');
  if (errs.length || process.exitCode) process.exitCode = 1;
  await b.close();
})().catch(e => { console.error('E2E ERROR', e.message.split('\n')[0]); process.exit(1); });
