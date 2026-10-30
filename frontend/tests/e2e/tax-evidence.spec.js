import { test, expect } from '@playwright/test'
import { waitForListResponse } from '../support/list-waits.js'

const PATH = '/api/historical-tax-evidence'

async function openEvidenceTab(page) {
  const loaded = waitForListResponse(page, PATH)
  await page.goto('/period-end-tax?tab=evidence')
  expect((await loaded).status()).toBe(200)
  const section = page.locator('.tax-evidence')
  await expect(section).toBeVisible()
  return section
}

async function fillRequired(section, { taxName, reference, position, amount }) {
  await section.getByLabel('税种或费用名称', { exact: true }).fill(taxName)
  await section.getByLabel('原始资料位置', { exact: true }).fill(reference)
  await section.getByLabel('资料中的位置', { exact: true }).fill(position)
  if (amount) await section.getByLabel('原始金额', { exact: true }).fill(amount)
}

function postEvidence(page) {
  return page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname === PATH)
}

test('历史税务证据标签页可打开并读取列表', async ({ page }) => {
  const section = await openEvidenceTab(page)
  await expect(section.getByRole('button', { name: '添加证据' })).toBeVisible()
  await expect(section).toContainText('保存只留存证据，不会生成凭证、改变申报状态或向税务局提交')
})

test('新增证据后出现在列表，重复来源被拒绝，更正保留原记录', async ({ page }) => {
  const section = await openEvidenceTab(page)
  const taxName = '虚构历史企业所得税'

  await section.getByRole('button', { name: '添加证据' }).click()
  await fillRequired(section, { taxName, reference: '虚构缴款截图第 1 行', position: '第 1 页第 3 行', amount: '375.42' })
  const created = postEvidence(page)
  const reloaded = waitForListResponse(page, PATH)
  await section.getByRole('button', { name: '保存证据' }).click()
  expect((await created).status()).toBe(200)
  expect((await reloaded).status()).toBe(200)
  await expect(section.locator('.el-table__row', { hasText: taxName })).toBeVisible()

  await section.getByRole('button', { name: '添加证据' }).click()
  await fillRequired(section, { taxName, reference: '虚构缴款截图第 1 行', position: '第 1 页第 3 行', amount: '375.76' })
  const duplicate = postEvidence(page)
  await section.getByRole('button', { name: '保存证据' }).click()
  expect((await duplicate).status()).toBe(409)
  await expect(section.locator('.evidence-form')).toBeVisible()
  await section.getByRole('button', { name: '取消' }).click()

  await section.locator('.el-table__row', { hasText: taxName }).getByRole('button', { name: '更正' }).click()
  await expect(section.locator('.evidence-form')).toContainText('更正记录')
  await section.getByLabel('说明或更正原因', { exact: true }).fill('虚构更正依据')
  const corrected = postEvidence(page)
  const correctedList = waitForListResponse(page, PATH)
  await section.getByRole('button', { name: '保存证据' }).click()
  expect((await corrected).status()).toBe(200)
  expect((await correctedList).status()).toBe(200)
  await expect(section.locator('.el-table__row', { hasText: taxName })).toHaveCount(2)
  await expect(section.locator('.el-table__row', { hasText: '（更正）' })).toHaveCount(1)
})

test('缺少必填资料位置时不提交并提示', async ({ page }) => {
  const section = await openEvidenceTab(page)
  await section.getByRole('button', { name: '添加证据' }).click()
  await section.getByLabel('税种或费用名称', { exact: true }).fill('虚构缺资料税费')
  await section.getByRole('button', { name: '保存证据' }).click()
  await expect(section.getByText('请填写原始资料位置')).toBeVisible()
  await expect(section.getByText('请填写资料中的位置')).toBeVisible()
  await expect(section.locator('.evidence-form')).toBeVisible()
})
