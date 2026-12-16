const { test, expect } = require('@playwright/test');

const BASE_URL = process.env.BASE_URL || 'http://localhost:8001';

test.describe('bedGrid pure functions (via page.evaluate)', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto(`${BASE_URL}/`);
  });

  test('classifyBedState — Valid (recent + is_valid)', async ({ page }) => {
    const result = await page.evaluate(() => {
      const now = new Date('2026-05-01T12:00:00Z').getTime();
      return window.bedGrid.classifyBedState(
        { bed_key: '101-1' },
        { is_valid: true, timestamp: '2026-05-01T11:55:00Z' },
        true, 24, now
      );
    });
    expect(result).toBe('valid');
  });

  test('classifyBedState — Stale (>= staleHours since last valid)', async ({ page }) => {
    const result = await page.evaluate(() => {
      const now = new Date('2026-05-02T13:00:00Z').getTime();
      return window.bedGrid.classifyBedState(
        { bed_key: '101-1' },
        { is_valid: true, timestamp: '2026-05-01T11:55:00Z' },
        true, 24, now
      );
    });
    expect(result).toBe('stale');
  });

  test('classifyBedState — Invalid (last record is_valid=false)', async ({ page }) => {
    const result = await page.evaluate(() => {
      const now = new Date('2026-05-01T12:00:00Z').getTime();
      return window.bedGrid.classifyBedState(
        { bed_key: '101-2' },
        { is_valid: false, timestamp: '2026-05-01T11:55:00Z' },
        true, 24, now
      );
    });
    expect(result).toBe('invalid');
  });

  test('sensorStatusText — 4/2/1/0/N/A in operator terms, others keep the code', async ({ page }) => {
    const result = await page.evaluate(() =>
      [4, 2, 1, 0, 'N/A', 3, null].map(s => window.bedGrid.sensorStatusText(s)));
    expect(result).toEqual(['穩定讀值', '躁動', '床邊', '沒有資料', '未量測', 'status=3', '--']);
  });

  test('scanCategory — why an invalid scan has no reading', async ({ page }) => {
    const result = await page.evaluate(() => {
      const c = window.bedGrid.scanCategory;
      const bad = (status, details) => c({ is_valid: false, status, details });
      return {
        valid: c({ is_valid: true, status: 4, details: '量測正常' }),
        none: c(null),
        restless: bad(2, '無有效量測數値'),
        restlessStr: bad('2', '無有效量測數値'),
        absent: bad(0, '無有效量測數値'),
        bedside: bad(1, '無有效量測數値'),
        stale: bad(4, '讀值未更新（沿用前次數值）'),
        zeroVitals: bad(4, '無有效量測數値'),
        noData: bad(null, '未收到感測器資料（MQTT無連線或無數據）'),
        moveFail: bad('N/A', '機器人無法移動到床邊'),
        paused: bad('N/A', '機器人被按下暫停鍵'),
        dropped: bad('N/A', '貨架掉落，巡房中斷'),
        lost: bad('N/A', '機器人失聯，巡房中斷'),
        otherNA: bad('N/A', '某個新原因'),
        lowBattery: bad('N/A', '電量不足，巡房中止待充電'),
      };
    });
    expect(result.valid).toBeNull();
    expect(result.none).toBeNull();
    expect(result.restless).toEqual({ key: 'restless', label: '躁動' });
    expect(result.restlessStr).toEqual({ key: 'restless', label: '躁動' });
    expect(result.absent).toEqual({ key: 'absent', label: '離床' });
    expect(result.bedside).toEqual({ key: 'bedside', label: '床邊' });
    expect(result.stale).toEqual({ key: 'stale', label: '讀值未更新' });
    expect(result.zeroVitals).toEqual({ key: 'no_reading', label: '無讀值' });
    expect(result.noData).toEqual({ key: 'no_data', label: '無感測資料' });
    expect(result.moveFail).toEqual({ key: 'unreachable', label: '未到床邊' });
    expect(result.paused).toEqual({ key: 'unreachable', label: '被按暫停鍵' });
    expect(result.dropped).toEqual({ key: 'unreachable', label: '貨架掉落' });
    expect(result.lost).toEqual({ key: 'unreachable', label: '機器人失聯' });
    expect(result.otherNA).toEqual({ key: 'unreachable', label: '未量測' });
    expect(result.lowBattery).toEqual({ key: 'unreachable', label: '電量不足' });
  });

  test('renderBedCard — invalid card shows the category on its face', async ({ page }) => {
    const html = await page.evaluate(() => {
      const now = new Date('2026-05-01T12:00:00Z').getTime();
      const card = (status, details) => window.bedGrid.renderBedCard(
        { bed_key: '101-2' },
        { is_valid: false, status, details, bpm: 112, rpm: 14, timestamp: '2026-05-01T11:00:00Z' },
        true, 24, now);
      return { restless: card(2, '無有效量測數値'), absent: card(0, '無有效量測數値'),
               stale: card(4, '讀值未更新（沿用前次數值）') };
    });
    expect(html.restless).toContain('bed-card--invalid bed-card--cat-restless');
    expect(html.restless).toMatch(/bed-card__vit">躁動</);
    expect(html.restless).toMatch(/bed-card__ts">1 小時前</);
    expect(html.restless).not.toContain('112');
    expect(html.absent).toMatch(/bed-card__vit">離床</);
    expect(html.stale).toMatch(/bed-card__vit">讀值未更新</);
    expect(html.stale).not.toContain('無有效量測數値');
  });

  test('drawer rows — invalid rows show the category, never carried-over vitals', async ({ page }) => {
    const r = await page.evaluate(() => {
      const g = window.bedGrid;
      const stale = { is_valid: false, status: 4, bpm: null, rpm: null, details: '讀值未更新（沿用前次數值）' };
      const restless = { is_valid: false, status: 2, bpm: 112, rpm: 14, details: '無有效量測數値' };
      const odd = { is_valid: false, status: 3, bpm: 0, rpm: 0, details: '無有效量測數値' };
      const skipped = { is_valid: false, status: 'N/A', details: '某個新原因<b>' };
      const valid = { is_valid: true, status: 4, bpm: 70, rpm: 16, details: '量測正常' };
      return {
        staleV: g.drawerVitals(stale), restlessV: g.drawerVitals(restless), validV: g.drawerVitals(valid),
        restlessD: g.drawerDetail(restless), oddD: g.drawerDetail(odd), skippedD: g.drawerDetail(skipped),
        validD: g.drawerDetail(valid),
      };
    });
    expect(r.staleV).toContain('BPM -- · RPM --');
    expect(r.staleV).toContain('讀值未更新');
    expect(r.restlessV).not.toContain('112');
    expect(r.restlessV).toContain('drawer-row__cat--restless">躁動<');
    expect(r.validV).toBe('BPM 70 · RPM 16 · 穩定讀值');
    expect(r.restlessD).toBe('');
    expect(r.oddD).toContain('感測器狀態：status=3');
    expect(r.skippedD).toContain('某個新原因&lt;b&gt;');
    expect(r.validD).toBe('');
  });

  test('classifyBedState — Abnormal (recent valid reading flagged out_of_band)', async ({ page }) => {
    const result = await page.evaluate(() => {
      const now = new Date('2026-05-01T12:00:00Z').getTime();
      return window.bedGrid.classifyBedState(
        { bed_key: '101-2' },
        { is_valid: true, out_of_band: true, timestamp: '2026-05-01T11:55:00Z' },
        true, 24, now
      );
    });
    expect(result).toBe('abnormal');
  });

  test('classifyBedState — Unscheduled (regardless of latest)', async ({ page }) => {
    const result = await page.evaluate(() => {
      const now = new Date('2026-05-01T12:00:00Z').getTime();
      return window.bedGrid.classifyBedState(
        { bed_key: '101-3' },
        { is_valid: true, timestamp: '2026-05-01T11:55:00Z' },
        false, 24, now
      );
    });
    expect(result).toBe('unscheduled');
  });

  test('classifyBedState — never scanned → Stale', async ({ page }) => {
    const result = await page.evaluate(() => {
      return window.bedGrid.classifyBedState(
        { bed_key: '101-1' }, null, true, 24, Date.now()
      );
    });
    expect(result).toBe('stale');
  });
});

test.describe('formatRelativeTime', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto(`${BASE_URL}/`);
  });

  test('< 1 minute → 剛剛', async ({ page }) => {
    const r = await page.evaluate(() => window.bedGrid.formatRelativeTime(
      '2026-05-01T11:59:30Z', new Date('2026-05-01T12:00:00Z').getTime()));
    expect(r).toBe('剛剛');
  });
  test('5 min → 5 分前', async ({ page }) => {
    const r = await page.evaluate(() => window.bedGrid.formatRelativeTime(
      '2026-05-01T11:55:00Z', new Date('2026-05-01T12:00:00Z').getTime()));
    expect(r).toBe('5 分前');
  });
  test('59 min → 59 分前', async ({ page }) => {
    const r = await page.evaluate(() => window.bedGrid.formatRelativeTime(
      '2026-05-01T11:01:00Z', new Date('2026-05-01T12:00:00Z').getTime()));
    expect(r).toBe('59 分前');
  });
  test('60 min → 1 小時前', async ({ page }) => {
    const r = await page.evaluate(() => window.bedGrid.formatRelativeTime(
      '2026-05-01T11:00:00Z', new Date('2026-05-01T12:00:00Z').getTime()));
    expect(r).toBe('1 小時前');
  });
  test('25 hours → 1 天前', async ({ page }) => {
    const r = await page.evaluate(() => window.bedGrid.formatRelativeTime(
      '2026-04-30T11:00:00Z', new Date('2026-05-01T12:00:00Z').getTime()));
    expect(r).toBe('1 天前');
  });
});
