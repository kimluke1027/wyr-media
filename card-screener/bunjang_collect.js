// Collect Bunjang search listings (read-only) by rendering the public mobile search page.
// usage: node bunjang_collect.js out.json date,score,price_asc "query1" "query2" ...
// Bunjang ignores the page param (60 items per query/order), so coverage comes from orders x queries.
const { chromium } = require('playwright');
const fs = require('fs');
(async () => {
  const [out, ordersArg, ...queries] = process.argv.slice(2);
  const orders = (ordersArg || 'date').split(',');
  const b = await chromium.launch();
  const ctx = await b.newContext({ locale: 'ko-KR' });
  const p = await ctx.newPage();
  const all = {};
  for (const q of queries) {
    for (const order of orders) {
      const url = 'https://m.bunjang.co.kr/search/products?q=' + encodeURIComponent(q) + '&order=' + order;
      try {
        await p.goto(url, { waitUntil: 'networkidle', timeout: 45000 });
        await p.waitForTimeout(1500);
      } catch (e) { console.error('fail', q, order, e.message); continue; }
      const items = await p.$$eval('a[href*="/products/"]', as => as.map(a => ({
        href: a.href.split('?')[0], text: a.innerText.replace(/\s+/g, ' ').trim(),
        img: (a.querySelector('img') || {}).src || '' })));
      let n = 0;
      for (const it of items) {
        const id = (it.href.match(/products\/(\d+)/) || [])[1];
        if (!id || all[id]) continue;
        const m = it.text.match(/([\d,]+)원/);
        all[id] = { source: 'bunjang', id, url: 'https://m.bunjang.co.kr/products/' + id,
          title: it.text.replace(/^AD\s+/, '').replace(/[\d,]+원\s*/, ''), ad: it.text.startsWith('AD'),
          price: m ? parseInt(m[1].replace(/,/g, ''), 10) : null, query: q,
          image: it.img.replace(/_w\d+\.jpg.*/, '_w1100.jpg') };
        n++;
      }
      console.error(q, order, 'items', items.length, 'new', n);
    }
  }
  fs.writeFileSync(out, JSON.stringify(Object.values(all), null, 1));
  await b.close();
})();
