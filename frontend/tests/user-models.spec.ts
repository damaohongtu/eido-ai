import { expect, test } from '@playwright/test';
import { mockApi } from './fixtures';

for (const mobile of [false, true]) {
  test.describe(`${mobile ? 'H5' : 'PC'} personal model settings`, () => {
    test('adds a private model, changes default and preserves a saved key when editing', async ({ page }) => {
      const mock = await mockApi(page);
      const platform = { id: 'platform', label: '平台模型', model: 'platform-model', description: '' };
      let personal: any;
      let selected: string | null = null;
      const writes: any[] = [];
      const current = () => ({ models: [platform, ...(personal ? [personal] : [])], default: selected || 'platform',
        personal_default: selected, inherited_default: 'platform', warning: '' });
      await page.route('**/api/v1/models**', async route => {
        const path = new URL(route.request().url()).pathname.split('/models')[1];
        const method = route.request().method();
        if (method === 'GET') return route.fulfill({ json: current() });
        const body = route.request().postDataJSON();
        writes.push({ path, body });
        if (path === '/default') selected = body.model;
        else {
          expect(Object.keys(body).sort()).toEqual(['api_key', 'auth_mode', 'base_url', 'description', 'enabled', 'label', 'model', 'small_fast_model'].sort());
          personal = { ...body, api_key: undefined, id: 'user.test', source: 'personal', has_api_key: true };
        }
        return route.fulfill({ json: method === 'POST' ? { id: 'user.test', settings: current() } : current() });
      });
      await page.goto('/ai-eido/');
      if (mobile) await page.getByRole('button', { name: '打开会话与项目', exact: true }).click();
      await page.getByRole('button', { name: '账户', exact: true }).click();
      await page.getByRole('menuitem', { name: '模型设置', exact: true }).click();
      const dialog = page.getByRole('dialog', { name: '模型设置', exact: true });
      await expect(dialog).toBeVisible();
      await dialog.getByRole('button', { name: '添加个人模型', exact: true }).click();
      await dialog.getByRole('textbox', { name: '显示名称', exact: true }).fill('我的 Anthropic 模型');
      await dialog.getByRole('textbox', { name: '模型 ID', exact: true }).fill('my-model');
      await dialog.getByRole('textbox', { name: 'Base URL', exact: true }).fill('https://custom.example/anthropic');
      await dialog.getByLabel('模型 API Key', { exact: true }).fill('browser-only-input-secret');
      await dialog.getByRole('button', { name: '保存模型', exact: true }).click();
      await expect(dialog.getByText('模型已保存', { exact: true })).toBeVisible();
      expect(writes[0].body.api_key).toBe('browser-only-input-secret');
      await expect(dialog).not.toContainText('browser-only-input-secret');
      await dialog.getByRole('combobox', { name: '新会话默认模型', exact: true }).selectOption('user.test');
      await expect(dialog.getByText('默认模型已更新，已有会话保持不变', { exact: true })).toBeVisible();
      await dialog.getByRole('button', { name: '编辑', exact: true }).click();
      await expect(dialog.getByLabel('模型 API Key', { exact: true })).toHaveValue('');
      await dialog.getByRole('textbox', { name: '显示名称', exact: true }).fill('个人模型改名');
      await dialog.getByRole('button', { name: '保存模型', exact: true }).click();
      await expect(dialog.getByText('模型已保存', { exact: true })).toBeVisible();
      expect(writes.at(-1).body.api_key).toBe('');
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(mobile ? 390 : 1280);
      await dialog.getByRole('button', { name: '关闭模型设置', exact: true }).click();
      await page.getByRole('button', { name: '账户', exact: true }).click();
      await page.getByRole('menuitem', { name: '模型设置', exact: true }).click();
      await expect(page.getByRole('combobox', { name: '新会话默认模型', exact: true })).toHaveValue('user.test');
      expect(mock.errors).toEqual([]);
    });
  });
}
