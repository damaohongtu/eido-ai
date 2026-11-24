import { expect, test, type Page, type Route } from '@playwright/test';
import { mockApi, now } from './fixtures';

type Terminal = 'completed' | 'stopped' | 'failed';
interface ChatPost {
  session_id: string;
  assistant_message_id: string;
  reconnectable?: boolean;
  messages: { id: string; role: 'user'; content: string }[];
}

const prompt = '请开始可续接的研究';
const prefix = '已核对研究来源。';
const draft = ' 研究结论仍是临时草稿。';
const suffix = ' 研究结论已保存。';
const runningChild = { id: 'research-child', title: '核对研究来源', status: 'running' };
const childLabels: Record<Terminal, string> = { completed: '已完成', stopped: '已停止', failed: '失败' };
const chatApi = '/ai-eido/api/v1/chat';
const reconnectTimeout = 5000;

function sendEvents(route: Route, events: unknown[]) {
  return route.fulfill({
    contentType: 'text/event-stream',
    body: events.map(event => `data: ${event === '[DONE]' ? event : JSON.stringify(event)}\n\n`).join(''),
  });
}

function snapshot(content: string, child: typeof runningChild, terminal: Terminal | null) {
  return {
    type: 'turn_snapshot',
    data: { content, extra: { subagents: [child], ...(terminal === 'stopped' && { stopped: true }) }, terminal },
  };
}

async function mockTurn(page: Page) {
  const mock = await mockApi(page);
  let posts: ChatPost[] = [];
  let postRoutes: Route[] = [];
  let observers: Route[] = [];
  let active = false;
  let observationsUnavailable = false;

  await page.route(`**${chatApi}/chat`, route => {
    const post: ChatPost = route.request().postDataJSON();
    posts = [...posts, post];
    postRoutes = [...postRoutes, route];
    active = true;
    // The prompt is durable while the assistant reply is still in flight.
    const session = mock.sessions.find(item => item.id === post.session_id);
    if (session) session.messages = [{ ...post.messages[0], extra: {}, created_at: now }];
  });
  await page.route(`**${chatApi}/queue/*`, route => {
    const target = posts[0];
    const running = active && new URL(route.request().url()).pathname === `${chatApi}/queue/${target?.session_id}`;
    return route.fulfill({ json: {
      active: running, active_assistant_message_id: running ? target.assistant_message_id : null,
      active_reconnectable: running, count: 0, items: [], steer_available: false,
    } });
  });
  await page.route(url => url.pathname === `${chatApi}/stream`, route => {
    observers = [...observers, route];
    if (observationsUnavailable) return route.fulfill({ status: 503, json: {} });
  });

  return {
    get posts() { return posts; },
    get postRoutes() { return postRoutes; },
    get observers() { return observers; },
    finish(content?: string) {
      active = false;
      if (content === undefined) return;
      const target = posts[0];
      const session = mock.sessions.find(item => item.id === target.session_id);
      if (!session) throw new Error(`Missing mock session ${target.session_id}`);
      session.messages = [...session.messages, {
        id: target.assistant_message_id, role: 'assistant', content, created_at: now,
        extra: { turnOutcome: 'completed' },
      }];
    },
    async failObservations() {
      observationsUnavailable = true;
      await Promise.all(observers.map(route => route.fulfill({ status: 503, json: {} })));
    },
    errors: mock.errors,
  };
}

async function submitTurn(page: Page, mobile: boolean, turn: Awaited<ReturnType<typeof mockTurn>>) {
  await page.goto('/ai-eido/');
  if (mobile) await page.getByRole('button', { name: '打开会话与项目' }).click();
  await page.getByRole('button', { name: /新建会话/ }).click();
  await page.locator('form textarea').first().fill(prompt);
  await page.locator('form button[type="submit"]').last().click();
  await expect.poll(() => turn.posts.length, { message: 'One chat submission reaches the mock' }).toBe(1);
  const post = turn.posts[0];
  expect(turn.postRoutes[0].request().method()).toBe('POST');
  expect(post.session_id).toBeTruthy();
  expect(post.assistant_message_id).toBeTruthy();
  // Still exercise GET on the baseline even when POST does not opt in yet.
  expect.soft(post.reconnectable, 'POST opts in to reconnectable streaming').toBe(true);
  return post;
}

async function reconnect(page: Page, turn: Awaited<ReturnType<typeof mockTurn>>, post: ChatPost, terminal: Terminal | null) {
  await expect.poll(() => turn.observers.length, {
    timeout: reconnectTimeout,
    message: 'Browser reconnects by GET after the original reader is lost',
  }).toBe(1);
  const route = turn.observers[0];
  const request = route.request();
  expect(request.method()).toBe('GET');
  const query = new URL(request.url()).searchParams;
  expect(query.get('session_id')).toBe(post.session_id);
  expect(query.get('assistant_message_id')).toBe(post.assistant_message_id);
  expect(turn.posts).toHaveLength(1);

  const finalChild = { ...runningChild, status: terminal ?? 'completed' };
  const content = terminal ? `${prefix} 续接结果：${childLabels[terminal]}。` : prefix + suffix;
  turn.finish();
  await sendEvents(route, terminal ? [snapshot(content, finalChild, terminal), '[DONE]'] : [
    snapshot(`${prefix} `, runningChild, null),
    { type: 'content', content: draft.trimStart() },
    { type: 'subagent', data: finalChild },
    snapshot(content, finalChild, 'completed'),
    '[DONE]',
  ]);

  await expect(page.getByText(content, { exact: true })).toBeVisible();
  await expect(page.getByText(draft.trim(), { exact: false })).toHaveCount(0);
  await expect(page.getByText(new RegExp(prefix.replace('。', '')))).toHaveCount(1);
  const rows = page.getByRole('list', { name: '子代理' }).getByRole('listitem');
  await expect(rows).toHaveCount(1);
  await expect(rows).toContainText(runningChild.title);
  await expect(rows).toContainText(childLabels[terminal ?? 'completed']);
  await expect(page.getByRole('button', { name: /停止生成/ })).toHaveCount(0);
  if (terminal === 'stopped') await expect(page.getByText('本轮已停止', { exact: true })).toBeVisible();
  expect(turn.posts).toHaveLength(1);
  expect(turn.errors).toEqual([]);
}

for (const mobile of [false, true]) {
  test.describe(`${mobile ? 'H5' : 'PC'} chat reconnect`, () => {
    test.beforeEach(async ({ context, baseURL }) => {
      // Only the local preview is allowed to receive unmocked requests.
      const localOrigin = new URL(baseURL!).origin;
      await context.route(url => url.origin !== localOrigin, route => route.abort());
    });

    for (const terminal of [null, 'completed', 'stopped', 'failed'] as const) {
      test(`disconnect resumes with ${terminal ? `a terminal ${terminal} snapshot` : 'a live snapshot, deltas and an authoritative terminal snapshot'}`, async ({ page }) => {
        const turn = await mockTurn(page);
        const post = await submitTurn(page, mobile, turn);
        // A clean transport EOF without a terminal event is not a completed turn.
        await sendEvents(turn.postRoutes[0], [
          { type: 'content', content: prefix },
          { type: 'subagent', data: runningChild },
        ]);
        await expect(page.getByText(prefix, { exact: true })).toBeVisible();
        await expect(page.getByRole('list', { name: '子代理' }).getByRole('listitem')).toHaveCount(1);
        await reconnect(page, turn, post, terminal);
      });
    }

    test('recovers the saved reply when all stream observations fail and the queue is already inactive', async ({ page }) => {
      const turn = await mockTurn(page);
      const post = await submitTurn(page, mobile, turn);
      await sendEvents(turn.postRoutes[0], [{ type: 'content', content: prefix }]);
      await expect(page.getByText(prefix, { exact: true })).toBeVisible();
      await expect.poll(() => turn.observers.length).toBe(1);

      const inactiveStatus = page.waitForResponse(async response =>
        new URL(response.url()).pathname === `${chatApi}/queue/${post.session_id}` &&
        response.ok() && (await response.json()).active === false,
      );
      const savedReply = prefix + suffix;
      turn.finish(savedReply);
      await inactiveStatus;
      await turn.failObservations();

      await expect(page.getByRole('button', { name: /停止生成/ })).toHaveCount(0);
      expect(turn.posts).toHaveLength(1);
      const renderedReply = page.getByText(savedReply, { exact: true });
      await expect(renderedReply).toBeVisible();
      await expect(renderedReply).toHaveCount(1);
      await expect(page.getByText(prefix, { exact: true })).toHaveCount(0);
      expect(turn.errors).toEqual([]);
    });

    test('Stop targets the new server turn while the original SSE is still pending', async ({ page }) => {
      const turn = await mockTurn(page);
      const post = await submitTurn(page, mobile, turn);
      const nextAssistantId = 'next-assistant';
      await page.route(`**${chatApi}/queue/${post.session_id}`, route => route.fulfill({ json: {
        active: true,
        active_assistant_message_id: nextAssistantId,
        active_reconnectable: false,
        steer_available: false,
        count: 1,
        items: [{ message_id: 'queued-after-next', content: '后续排队消息', mode: 'queue', position: 1 }],
      } }));
      await page.route(`**${chatApi}/stop`, route => route.fulfill({ json: { status: 'stopping' } }));

      // The queue marker confirms React applied the queue response for the new turn.
      // Keep the original POST open throughout, so it cannot deliver its terminal snapshot.
      await expect(page.getByText(/(?:已排队|排队消息) · 1/)).toBeVisible();
      const stopRequest = page.waitForRequest(request =>
        new URL(request.url()).pathname === `${chatApi}/stop` && request.method() === 'POST',
      );
      await page.getByRole('button', { name: '停止生成', exact: true }).click();
      expect((await stopRequest).postDataJSON()).toEqual({
        session_id: post.session_id,
        assistant_message_id: nextAssistantId,
      });
      expect(turn.posts).toHaveLength(1);
      expect(turn.errors).toEqual([]);
    });

    test('reload recovers a saved reply even if the attached observer stalls', async ({ page }) => {
      const turn = await mockTurn(page);
      const post = await submitTurn(page, mobile, turn);
      await page.reload();
      await expect.poll(() => turn.observers.length).toBe(1);

      const savedReply = prefix + suffix;
      // Deliberately leave the observer pending with no response headers.
      turn.finish(savedReply);
      await expect(page.getByText(savedReply, { exact: true })).toBeVisible();
      await expect(page.getByRole('button', { name: /停止生成/ })).toHaveCount(0);
      expect(turn.posts).toHaveLength(1);
      expect(turn.observers[0].request().url()).toContain(post.assistant_message_id);
      expect(turn.errors).toEqual([]);
    });

    test('reload while active recovers the assistant ID from queue status without another POST', async ({ page }) => {
      const turn = await mockTurn(page);
      const post = await submitTurn(page, mobile, turn);
      // Leave the POST pending so reload, not EOF, drops the original reader.
      await expect(page.getByRole('button', { name: /停止生成/ })).toBeVisible();
      expect(turn.observers).toHaveLength(0);
      const status = page.waitForResponse(response =>
        new URL(response.url()).pathname === `${chatApi}/queue/${post.session_id}` &&
        response.request().method() === 'GET' && response.ok(),
      );
      await page.reload();
      expect(await (await status).json()).toMatchObject({
        active: true, active_assistant_message_id: post.assistant_message_id, active_reconnectable: true,
      });
      await reconnect(page, turn, post, null);
    });
  });
}
