import { test, expect } from '@playwright/test';

function activeMainTab(page) {
  return page.locator('.el-tabs__header').first().locator('.el-tabs__item.is-active');
}

function mainTabByText(page, text) {
  return page.locator('.el-tabs__header').first().locator('.el-tabs__item').filter({ hasText: text });
}

test.describe('财务报表', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/financial-reports');
    await page.waitForSelector('.el-tabs__item', { timeout: 10000 });
  });

  // ========== 页面加载 ==========
  test.describe('页面加载', () => {
    test('页面标题正确显示', async ({ page }) => {
      await expect(page.locator('.page-title:has-text("资产负债表/利润表")')).toBeVisible();
    });

    test('默认选中利润表标签页', async ({ page }) => {
      await expect(activeMainTab(page)).toContainText('利润表');
    });

    test('所有标签页正确显示', async ({ page }) => {
      await expect(mainTabByText(page, '资产负债表')).toBeVisible();
      await expect(mainTabByText(page, '利润表')).toBeVisible();
      await expect(mainTabByText(page, '期初余额')).toBeVisible();
      await expect(mainTabByText(page, '小企业会计准则报表')).toBeVisible();
    });
  });

  // ========== 资产负债表 ==========
  test.describe('资产负债表', () => {
    test('切换到资产负债表标签页', async ({ page }) => {
      await mainTabByText(page, '资产负债表').click();
      await expect(activeMainTab(page)).toContainText('资产负债表');
    });

    test('权益明细包含本期利润行', async ({ page }) => {
      await mainTabByText(page, '资产负债表').click();
      await expect(page.locator('.bs-row').filter({ hasText: '本期利润' })).toBeVisible();
    });
  });

  // ========== 利润表 ==========
  test.describe('利润表', () => {
    test('利润表标签页默认激活', async ({ page }) => {
      await expect(activeMainTab(page)).toContainText('利润表');
    });
  });

  // ========== 期初余额 ==========
  test.describe('期初余额', () => {
    test('切换到期初余额标签页', async ({ page }) => {
      await mainTabByText(page, '期初余额').click();
      await expect(activeMainTab(page)).toContainText('期初余额');
    });
  });

  // ========== 小企业会计准则报表 ==========
  test.describe('小企业会计准则报表', () => {
    test('切换到小企业会计准则报表标签页', async ({ page }) => {
      await mainTabByText(page, '小企业会计准则报表').click();
      await expect(activeMainTab(page)).toContainText('小企业会计准则报表');
    });
  });

  // ========== 标签页切换 ==========
  test.describe('标签页切换', () => {
    test('在不同标签页之间切换', async ({ page }) => {
      await mainTabByText(page, '资产负债表').click();
      await expect(activeMainTab(page)).toContainText('资产负债表');

      await mainTabByText(page, '期初余额').click();
      await expect(activeMainTab(page)).toContainText('期初余额');

      await mainTabByText(page, '利润表').click();
      await expect(activeMainTab(page)).toContainText('利润表');
    });
  });
});

test('高缩放桌面：资产负债表下钻只在明细内滚动并尊重减少动画', async ({ page }) => {
  await page.setViewportSize({ width: 768, height: 576 });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/financial-reports');
  await page.getByRole('tab', { name: '资产负债表', exact: true }).click();
  const drill = page.getByRole('button', { name: '展开 应收账款 的组成项' });
  await drill.click();
  await expect(drill).toHaveAttribute('aria-expanded', 'true');
  const sheet = page.locator('.bs-body');
  await expect(sheet).toHaveCSS('animation-name', 'none');
  const outer = await page.locator('.app-body').evaluate(element => ({
    viewport: element.clientWidth,
    content: element.scrollWidth,
    position: element.scrollLeft,
  }));
  expect(outer.content).toBeLessThanOrEqual(outer.viewport + 1);
  expect(outer.position).toBe(0);
  const body = page.getByTestId('report-field-drill').locator('.el-table__body-wrapper .el-scrollbar__wrap');
  const contribution = body.locator('tr.el-table__row').first().locator('td').last();
  await expect(contribution).toHaveText('10.10');
  const rowY = (await contribution.boundingBox()).y;
  if (rowY > 510) {
    await page.mouse.move(724, 460);
    await page.mouse.wheel(0, Math.ceil(rowY - 270));
    await expect.poll(async () => (await contribution.boundingBox()).y).toBeLessThan(510);
  }
  const rect = await body.boundingBox();
  await page.mouse.move(rect.x + 100, Math.min(540, Math.max(72, rect.y + 32)));
  await page.mouse.wheel(460, 0);
  await expect.poll(() => body.evaluate(element => element.scrollLeft)).toBeGreaterThan(0);
  await expect.poll(() => contribution.evaluate(element => {
    const { left, top, width, height } = element.getBoundingClientRect();
    return element.contains(document.elementFromPoint(left + width / 2, top + height / 2));
  })).toBe(true);
});

for (const width of [768, 1366]) {
  test(`暗色桌面 ${width}：利润表标题、期间和净利润清晰可读`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.emulateMedia({ colorScheme: 'dark', reducedMotion: 'reduce' });
    await page.goto('/financial-reports');
    const summary = page.locator('.is-hero');
    await expect(summary.locator('.is-hero-title')).toHaveText('利润表');
    await expect(summary.locator('.is-hero-period')).toHaveText(/\d{4}-\d{2}-\d{2} ~ \d{4}-\d{2}-\d{2}/);
    await expect(summary.locator('.is-hero-value')).toHaveText('-1.10');
    const contrasts = await summary.evaluate(element => {
      const colorParts = color => color.match(/[\d.]+/g).map(Number);
      const linear = v => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4;
      const luminance = values => values[0] * .2126 + values[1] * .7152 + values[2] * .0722;
      const ratio = (foreground, background) => {
        const alpha = foreground[3] ?? 1;
        const fg = luminance(background.slice(0, 3).map((bg, i) => linear((alpha * foreground[i] + (1 - alpha) * bg) / 255)));
        const bg = luminance(background.slice(0, 3).map(v => linear(v / 255)));
        return (Math.max(fg, bg) + .05) / (Math.min(fg, bg) + .05);
      };
      const style = getComputedStyle(element);
      const backgrounds = (style.backgroundImage.match(/rgba?\([^)]+\)/g) || [style.backgroundColor]).map(colorParts);
      return Object.fromEntries(['title', 'period', 'label', 'value'].map(part => {
        const foreground = colorParts(getComputedStyle(element.querySelector(`.is-hero-${part}`)).color);
        return [part, Math.min(...backgrounds.map(background => ratio(foreground, background)))];
      }));
    });
    expect(contrasts.title, JSON.stringify(contrasts)).toBeGreaterThanOrEqual(4.5);
    expect(contrasts.period).toBeGreaterThanOrEqual(4.5);
    expect(contrasts.label).toBeGreaterThanOrEqual(4.5);
    expect(contrasts.value).toBeGreaterThanOrEqual(4.5);
  });
}
