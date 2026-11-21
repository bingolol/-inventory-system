import { test, expect } from '@playwright/test';
import { loadIsolatedRuntime } from '../support/isolated-runtime.js';
const runtime = loadIsolatedRuntime();

// 隔离环境的首个注册账号即管理员（run_isolated_browser_tests.py 的 register 建管理员，
// global-setup 用它登录写入 storageState，auth_role='admin'）。
test('管理员可见备份与用户管理，普通用户不可见且直达被挡', async ({ page, playwright }) => {
  await page.goto('/admin');
  await expect(page.getByTestId('admin-page')).toBeVisible();
  await expect(page.getByRole('tab', { name: '数据备份' })).toBeVisible();
  await expect(page.getByRole('tab', { name: '用户管理' })).toBeVisible();

  // 用管理员令牌建一个普通用户，再用它走真实登录页
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'));
  const admin = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: 'Bearer ' + token };
  const created = await page.request.post(runtime.backend_url + '/api/auth/users', { headers: admin,
    data: { username: '虚构普通用户-' + Date.now(), password: 'Test1234pass' } });
  expect(created.status()).toBe(200);
  const createdBody = await created.json();
  const plain = createdBody.username;
  const plainAccountId = String(createdBody.account_id);

  const browser = await playwright.chromium.launch();
  // playwright.config.js 的 use.storageState 指向管理员 auth_state，本项目里经 fixture
  // 的 playwright 对象建出的 context 一律带同一套 use 选项（trace 实测：不显式覆盖时
  // 新 context 直接带着 admin 令牌自启会话，登录页永不渲染）。显式传空才是干净 context。
  const ctx = await browser.newContext({ storageState: { cookies: [], origins: [] } });
  const plainPage = await ctx.newPage();
  // 每个文档脚本执行前预置账本选择：普通用户 UI 登录不写 currentAccountId（storageState 才有），
  // 不选账本页面停在「请先选择账本」闸页；且应用启动首个请求的 bindInstance（instanceId 为空）
  // 会 setCurrentAccount('') 抹掉迟到的选择，登录后再写是竞态，必须在脚本前落定。
  await plainPage.addInitScript(([accountId, instanceId]) => {
    localStorage.setItem('currentAccountId', accountId);
    localStorage.setItem('currentAccountInstanceId', instanceId);
  }, [plainAccountId, runtime.identity.instance_id]);
  await plainPage.goto(runtime.frontend_url + '/login');
  await plainPage.getByPlaceholder('用户名').fill(plain);
  await plainPage.getByPlaceholder('密码', { exact: true }).fill('Test1234pass');
  await plainPage.getByRole('button', { name: '登 录' }).click();
  // 首次登录进主布局后强制改密（Layout.vue 挂载即弹强制对话框），改完自动登出回登录页
  await plainPage.getByLabel('当前密码').fill('Test1234pass');
  await plainPage.getByLabel('新密码', { exact: true }).fill('Test5678pass');
  await plainPage.getByLabel('确认新密码').fill('Test5678pass');
  await plainPage.getByRole('button', { name: '确认修改' }).click();
  // 改密成功后应用自动登出回登录页；旧令牌的在途 401 清理器（authStore.logout → clearSession）
  // 会异步抹掉刚写入的新令牌，先等登录页重现，再整页重载换掉旧 SPA 实例，避免竞态抹会话。
  await plainPage.getByPlaceholder('用户名').waitFor({ state: 'visible' });
  await plainPage.goto(runtime.frontend_url + '/login');
  await plainPage.getByPlaceholder('用户名').fill(plain);
  await plainPage.getByPlaceholder('密码', { exact: true }).fill('Test5678pass');
  await plainPage.getByRole('button', { name: '登 录' }).click();
  // 等登录响应落库并跳离 /login 再整页导航，否则 goto 会中止在途的登录 POST（-1），令牌不落库
  await plainPage.waitForURL(u => !u.pathname.includes('/login'));

  await plainPage.goto(runtime.frontend_url + '/admin');
  await expect(plainPage.getByRole('tab', { name: '数据备份' })).toHaveCount(0);
  await expect(plainPage.getByRole('tab', { name: '用户管理' })).toHaveCount(0);
  // 直达受限 tab：停在账本设置，不出现空白
  await plainPage.goto(runtime.frontend_url + '/admin?tab=backup');
  await expect(plainPage.getByRole('tab', { name: '账本设置' })).toHaveAttribute('aria-selected', 'true');

  await browser.close();
});

// 原 test.fixme 缺口用例：T4.1b 已补服务端校验，升级为真断言（欠账已还）。
// 管理员建号 must_change_password=True，require_admin 先查改密标记再查角色；
// 不清理标记时 403 来自 PASSWORD_CHANGE_REQUIRED，删掉角色检查用例仍绿（假 pin）。
// 故先走 change-password 清标记（该接口会吊销全部令牌，之后重新登录），
// 再断言 403 且 error.code==='ADMIN_REQUIRED'——角色检查被摘时此断言必红。
test('普通用户直接调备份接口应 403 ADMIN_REQUIRED', async ({ page }) => {
  // 先落在应用源上：about:blank 读不了 localStorage（SecurityError）
  await page.goto('/admin');
  await expect(page.getByTestId('admin-page')).toBeVisible();
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'));
  const admin = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: 'Bearer ' + token };
  const created = await page.request.post(runtime.backend_url + '/api/auth/users', { headers: admin,
    data: { username: '虚构缺口用户-' + Date.now(), password: 'Test1234pass' } });
  expect(created.status()).toBe(200);
  const plain = (await created.json()).username;
  const login = await page.request.post(runtime.backend_url + '/api/auth/login', {
    headers: { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user' },
    data: { username: plain, password: 'Test1234pass' } });
  expect(login.status()).toBe(200);
  const plainToken = (await login.json()).access_token;
  const plainHeaders = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: 'Bearer ' + plainToken };
  // 清改密标记：建号态是夹具前置，不是清理审计痕迹
  const changed = await page.request.post(runtime.backend_url + '/api/auth/change-password', { headers: plainHeaders,
    data: { old_password: 'Test1234pass', new_password: 'Test5678pass' } });
  expect(changed.status()).toBe(200);
  // change-password 已吊销全部令牌，重新登录拿干净令牌
  const relogin = await page.request.post(runtime.backend_url + '/api/auth/login', {
    headers: { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user' },
    data: { username: plain, password: 'Test5678pass' } });
  expect(relogin.status()).toBe(200);
  const cleanToken = (await relogin.json()).access_token;
  const denied = await page.request.get(runtime.backend_url + '/api/backup/list',
    { headers: { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: 'Bearer ' + cleanToken } });
  expect(denied.status(), '普通用户不应拿到整库备份列表').toBe(403);
  expect((await denied.json()).error.code, '拒绝必须来自管理员闸门而非改密拦截').toBe('ADMIN_REQUIRED');
});
