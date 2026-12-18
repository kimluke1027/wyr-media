// HTML → PDF (A4) 변환: node nba/topdf.js in.html out.pdf
const { chromium } = require('playwright');
const path = require('path');

(async () => {
  const [inp, out] = process.argv.slice(2);
  const browser = await chromium.launch();
  const page = await browser.newPage();
  await page.goto('file://' + path.resolve(inp), { waitUntil: 'networkidle' });
  await page.evaluate(() => document.fonts.ready);
  await page.pdf({
    path: out, format: 'A4', printBackground: true,
    margin: { top: '10mm', bottom: '12mm', left: '9mm', right: '9mm' },
    displayHeaderFooter: true,
    headerTemplate: '<span></span>',
    footerTemplate: '<div style="font-size:7px;color:#94a3b8;width:100%;text-align:center;">wyr-media · NBA Daily · <span class="pageNumber"></span>/<span class="totalPages"></span></div>',
  });
  await browser.close();
})();
