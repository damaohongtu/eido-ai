import { expect, test, type Page } from '@playwright/test';
import { mockApi, now } from './fixtures';

const json = JSON.stringify({ payload: 'abc0123456789'.repeat(800), nested: { ok: true } });
const formats = {
  plain: json,
  inline: `\`${json}\``,
  fenced: `\`\`\`json\n${json}\n\`\`\``,
};

async function openConversation(page: Page, mobile: boolean, content: string) {
  const mock = await mockApi(page);
  mock.sessions.push({
    id: 'long-json', title: '超长 JSON', user_id: 'tester',
    project_id: null, runtime_mode: 'agent', created_at: now, updated_at: now,
    messages: ['user', 'assistant'].map((role) => ({
      id: `json-${role}`, role, content, extra: {}, created_at: now,
    })),
  });
  await page.goto('/ai-eido/');
  if (mobile) await page.getByRole('button', { name: '打开会话与项目' }).click();
  await page.getByText('超长 JSON', { exact: true }).click();
  return mock;
}

for (const mobile of [false, true]) {
  test.describe(`${mobile ? 'H5' : 'PC'} long JSON layout`, () => {
    for (const [format, content] of Object.entries(formats)) {
      test(`${format} JSON stays inside both user and assistant messages`, async ({ page }) => {
        const mock = await openConversation(page, mobile, content);
        const bubbles = page.locator(mobile ? '.h5-bubble' : '.markdown-body');
        await expect(bubbles).toHaveCount(2);

        // Exercise the desktop reference panel's narrower chat column as well.
        const widths = mobile ? [390, 320] : [1280, 1024];
        for (const width of widths) {
          await page.setViewportSize({ width, height: mobile ? 844 : 900 });
          for (const bubble of await bubbles.all()) {
            await expect(bubble.locator(format === 'fenced' ? 'pre code' : 'p')).toHaveText(json);
            const bounds = await bubble.evaluate((element) => {
              const scroll = element.closest('.h5-messages, .custom-scrollbar')!;
              const rect = element.getBoundingClientRect();
              const container = scroll.getBoundingClientRect();
              return {
                left: rect.left, right: rect.right,
                containerLeft: container.left, containerRight: container.right,
                viewportWidth: innerWidth,
                scrollWidth: scroll.scrollWidth, clientWidth: scroll.clientWidth,
                contentWidth: element.scrollWidth, bubbleWidth: element.clientWidth,
              };
            });
            expect(bounds.left).toBeGreaterThanOrEqual(bounds.containerLeft);
            expect(bounds.right).toBeLessThanOrEqual(bounds.containerRight + 1);
            expect(bounds.right).toBeLessThanOrEqual(bounds.viewportWidth);
            expect(bounds.scrollWidth).toBeLessThanOrEqual(bounds.clientWidth + 1);
            expect(bounds.contentWidth).toBeLessThanOrEqual(bounds.bubbleWidth + 1);

            if (format === 'fenced') {
              const pre = bubble.locator('pre');
              expect(await pre.textContent()).toBe(`${json}\n`);
              expect(await pre.evaluate((element) => {
                element.scrollLeft = element.scrollWidth;
                return element.scrollWidth > element.clientWidth && element.scrollLeft > 0;
              })).toBe(true);
            } else {
              // A one-line payload must actually wrap, not merely get clipped.
              expect(await bubble.locator('p').evaluate((element) =>
                element.clientHeight > parseFloat(getComputedStyle(element).lineHeight) * 2,
              )).toBe(true);
            }
          }
          expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
          await expect(page.locator('form textarea').first()).toBeInViewport();
        }
        expect(mock.errors).toEqual([]);
      });
    }
  });
}
