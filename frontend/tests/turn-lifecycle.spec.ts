import { expect, test, type Page, type Route } from '@playwright/test';
import { mockApi, now, skill } from './fixtures';

const part = { type: 'content', content: '保留这段回答。' };
const child = { id: 'task-1', title: '核对来源', status: 'running' };
const stopped = { ...child, status: 'stopped', summary: '核对了一项来源' };
const asSse = (events: unknown[]) => events.map(event =>
  `data: ${typeof event === 'string' ? event : JSON.stringify(event)}\n\n`).join('');

async function newChat(page: Page, mobile: boolean) {
  await page.goto('/ai-eido/');
  if (mobile) await page.getByRole('button', { name: '打开会话与项目' }).click();
  await page.getByRole('button', { name: /新建会话/ }).click();
  const input = page.locator('form textarea').first();
  await expect(input).toBeVisible();
  return input;
}

for (const mobile of [false, true]) {
  test.describe(`${mobile ? 'H5' : 'PC'} turn lifecycle`, () => {
    test('stop targets the active turn without submitting a draft; updates and history share one child row', async ({ page }) => {
      const mock = await mockApi(page);
      let stream!: Route;
      let stopBody: unknown;
      await page.route('**/chat/chat', route => { stream = route; });
      await page.route('**/chat/stop', route => {
        expect(route.request().method()).toBe('POST');
        stopBody = route.request().postDataJSON();
        return route.fulfill({ json: { status: 'stopping' } });
      });
      const input = await newChat(page, mobile);
      const send = page.locator('form button[type="submit"]').last();
      await input.fill('开始研究');
      await send.click();
      await expect.poll(() => Boolean(stream)).toBe(true);
      const { session_id, assistant_message_id } = stream.request().postDataJSON();
      await input.fill('保留草稿');
      const stop = page.getByRole('button', { name: /停止生成/ });
      await expect(stop).toBeVisible();
      await expect(send).toBeEnabled();
      await stop.click();
      await expect.poll(() => stopBody).toEqual({ session_id, assistant_message_id });
      await expect(input).toHaveValue('保留草稿');
      const marker = page.getByText('本轮已停止', { exact: true });
      await expect(marker).toHaveCount(0);
      await stream.fulfill({ contentType: 'text/event-stream', body: asSse([
        part, ...[child, stopped, stopped].map(data => ({ type: 'subagent', data })),
        { type: 'turn_stopped' }, '[DONE]',
      ]) });
      const check = async () => {
        await expect(marker).toBeVisible();
        await expect(page.getByText(part.content, { exact: true })).toBeVisible();
        const rows = page.getByRole('list', { name: '子代理' }).getByRole('listitem');
        await expect(rows).toHaveCount(1);
        for (const text of [child.title, '已停止', stopped.summary]) await expect(rows).toContainText(text);
        await expect(page.getByText(/✓ 执行完成/)).toHaveCount(0);
      };
      await check();
      mock.sessions[0].messages = [{ id: assistant_message_id, role: 'assistant', content: part.content,
        extra: { stopped: true, subagents: [child, stopped, stopped] }, created_at: now }];
      await page.reload();
      await check();
      expect(mock.errors).toEqual([]);
    });

    test('refresh restores the backend stop target; not_running is not a confirmation', async ({ page }) => {
      const mock = await mockApi(page);
      const input = await newChat(page, mobile);
      const { id } = mock.sessions[0];
      let active = true;
      const target = 'detached-assistant';
      let stopBody: unknown;
      await page.route('**/chat/queue/*', route => route.fulfill({ json: {
        active, active_assistant_message_id: active ? target : null, count: 0, items: [], steer_available: false,
      } }));
      await page.route('**/chat/stop', route => {
        active = false;
        stopBody = route.request().postDataJSON();
        return route.fulfill({ json: { status: 'not_running' } });
      });
      await page.reload();
      await input.fill('下一个问题');
      await page.getByRole('button', { name: /停止生成/ }).click({ timeout: 5000 });
      await expect.poll(() => stopBody).toEqual({ session_id: id, assistant_message_id: target });
      await expect(page.getByRole('button', { name: /停止生成/ })).toHaveCount(0);
      await expect(page.getByText('本轮已停止', { exact: true })).toHaveCount(0);
      await expect(input).toHaveValue('下一个问题');
    });

    test('aborting a reader leaves the server turn and draft queue available', async ({ page }) => {
      await mockApi(page);
      let target = '';
      await page.route('**/chat/chat', route => { target = route.request().postDataJSON().assistant_message_id; });
      let pollSeen = false;
      await page.route('**/chat/queue/*', route => {
        pollSeen = Boolean(target);
        return route.fulfill({ json: { active: pollSeen, active_assistant_message_id: target, count: 0, items: [], steer_available: false } });
      });
      let control = '';
      await page.route('**/chat/control', route => {
        control = route.request().postDataJSON().mode;
        return route.fulfill({ json: { status: 'queued', position: 1 } });
      });
      let stops = 0;
      page.on('request', request => { if (request.url().endsWith('/chat/stop')) stops += 1; });
      const input = await newChat(page, mobile);
      const send = page.locator('form button[type="submit"]').last();
      await input.fill('先开始一轮'); await send.click();
      await expect.poll(() => pollSeen).toBe(true);
      await page.evaluate(() => window.dispatchEvent(new Event('pagehide')));
      await expect(page.getByText(/结果未确认/).first()).toBeVisible();
      await expect(page.getByRole('button', { name: /停止生成/ })).toBeVisible();
      await input.fill('保留为排队追问'); await send.click();
      await expect.poll(() => control).toBe('queue');
      expect(stops).toBe(0);
    });

    test('idle queue reconciles stale streaming history and restores unknown child status', async ({ page }) => {
      const mock = await mockApi(page);
      await newChat(page, mobile);
      const id = mock.sessions[0].id;
      let reads = 0;
      await page.route(`**/sessions/${id}`, route => {
        reads += 1;
        return route.fulfill({ json: { ...mock.sessions[0], messages: [{ id: 'answer', role: 'assistant', content: part.content,
          extra: { streaming: reads === 1, childStatusUnknown: reads > 1, subagents: [child] }, created_at: now }] } });
      });
      await page.reload();
      await expect(page.getByRole('list', { name: '子代理' })).toContainText('状态未知');
      await expect(page.getByRole('button', { name: /停止生成/ })).toHaveCount(0);
    });

    for (const outcome of ['stopped', 'failed', 'EOF', 'DONE', 'completed'] as const) {
      test(`${outcome}: only explicit success starts the second pipeline stage`, async ({ page }) => {
        const mock = await mockApi(page);
        mock.skills.push({ ...skill, id: 'edit', name: '校对助手' });
        const events = { stopped: [{ type: 'turn_stopped' }], failed: [{ type: 'error', message: '模拟失败' }, { type: 'workflow_complete' }],
          EOF: [], DONE: [], completed: [{ type: 'workflow_complete' }] }[outcome];
        let calls = 0;
        await page.route('**/chat/chat', route => {
          calls += 1;
          return route.fulfill({ contentType: 'text/event-stream', body: asSse([part, { type: 'subagent', data: child }, ...events, ...(outcome === 'EOF' ? [] : ['[DONE]'])]) });
        });
        const input = await newChat(page, mobile);
        await input.fill('@研究助手 @校对助手 开始');
        await page.locator('form button[type="submit"]').last().click();
        if (outcome === 'completed') await expect.poll(() => calls).toBe(2);
        else {
          const status = outcome === 'stopped' ? '本轮已停止' : outcome === 'failed' ? '模拟失败' : '未确认';
          await expect(page.getByText(new RegExp(status)).first()).toBeVisible();
          await expect(page.getByText(/✓ 执行完成/)).toHaveCount(0);
          if (outcome === 'stopped')
            await expect(page.getByRole('list', { name: '子代理' })).toContainText('已停止');
          if (outcome === 'EOF' || outcome === 'DONE' || outcome === 'failed')
            await expect(page.getByRole('list', { name: '子代理' })).toContainText('状态未知');
          expect(calls).toBe(1);
        }
      });
    }
  });
}
