async page => {
    const { address, version } = /* INPUT */ null;
    const endpoint = '/arcgis/rest/services/CadastralMap/SOE/MapServer/exts/CoaRESTSOE/LandAddressToLocation_ring';
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('Network.enable');
    await cdp.send('Network.setCacheDisabled', {cacheDisabled: true});
    page.setDefaultTimeout(12000);
    await page.goto('https://map.moa.gov.tw/farmland/survey.html', {waitUntil: 'domcontentloaded'});
    await page.getByRole('button', {name: '我知道了', exact: true}).click();
    await page.getByTitle('地籍定位', {exact: true}).click();
    const county = page.locator('option', {hasText: '彰化縣'});
    await page.locator('select').filter({has: county}).first().waitFor({state: 'visible'});
    const row = page.getByRole('row').filter({has: page.getByRole('cell', {name: '地籍址輸入', exact: true})});
    await row.getByRole('textbox').fill(address);
    const expected = {LandAddress: address, LandVersion: version, CodeVersion: version,
        SpatialRefZone: '本島', SpatialRefOutput: '4326', f: 'json'};
    const [response] = await Promise.all([
        page.waitForResponse(r => {
            const u = new URL(r.url());
            return u.origin === 'https://coagis.colife.org.tw' && u.pathname === endpoint;
        }),
        page.getByRole('button', {name: '查詢', exact: true}).click(),
    ]);
    const query = new URL(response.url()).searchParams;
    if (response.request().method() !== 'GET' || !Object.entries(expected).every(([k, v]) => query.get(k) === v)) {
        return {mismatch: true};
    }
    // Only return the body and status; never export the browser request, URL, cookies or headers.
    return {status: response.status(), retryAfter: await response.headerValue('retry-after'),
        body: (await response.body()).subarray(0, 524289).toString('base64')};
}
