import { describe, expect, it } from 'vitest'
import { chainItemDetail, chainItemText, chainTone, reconcileStatementStatus, reconcileText, reconcileTone, summarizeStatusChain } from '../../src/utils/reportStatus'

const item = (key, state, detail = {}) => ({ key, label: key, state, detail })
// 税种标签来自 /api/enums 的 payment_tax_type；这里给一份最小 fixture，
// 不复制生产标签表——只证明取值器接到了 enums，不证明标签文案本身。
const enums = { labels: { payment_tax_type: { vat: '增值税', surcharge: '附加税', income_tax: '企业所得税', iit: '个人所得税' } } }
const labeled = (key, label, state, detail = {}) => ({ key, label, state, detail })

describe('报表版本六态文案', () => {
  it('用户声明只说待外部确认，不说已受理', () => {
    expect(chainItemText(item('submitted', 'declared'))).toBe('用户声明已报送，待外部确认')
    expect(chainItemText(item('submitted', 'declared'))).not.toContain('已受理')
  })

  it('导出、回执、缴款、入账、归档分别翻译', () => {
    expect(chainItemText(item('exported', 'exported'))).toBe('已导出')
    expect(chainItemText(item('receipt', 'none'))).toBe('无回执')
    expect(chainItemText(item('paid', 'documents_only'))).toBe('仅有缴款资料待核对')
    expect(chainItemText(item('posted', 'unknown'))).toBe('待核对（账簿资料不全）')
    expect(chainTone(item('posted', 'unknown'))).toBe('warning')
    expect(chainItemText(item('posted', 'not_applicable'))).toBe('不适用（无应缴税款）')
    expect(chainItemText(item('archived', 'archived_with_difference'))).toBe('已归档，核对有差异')
  })

  it('已入账显示凭证号，待入账显示应缴金额', () => {
    expect(chainItemDetail(item('posted', 'posted', { voucher_numbers: ['记-01', '记-02'] })))
      .toBe('凭证号：记-01、记-02')
    expect(chainItemDetail(item('posted', 'pending', { due: [{ amount: '100.00', tax_type: 'vat' }] }), enums))
      .toBe('应缴 100.00 元（增值税）')
  })

  it('归档详情显示日期与存储位置，状态摘要保留独立六态', () => {
    const chain = [
      labeled('exported', '已导出', 'exported', { count: 1, files: [{ filename: '报表.xls' }] }),
      labeled('submitted', '已申报', 'declared', { declarations: [{ submitted_on: '2026-10-23', submission_kind: 'financial_report' }] }),
      labeled('receipt', '有回执', 'none'),
      labeled('paid', '已缴款', 'none'),
      labeled('posted', '已入账', 'not_applicable'),
      labeled('archived', '已归档', 'archived', { latest: { archived_on: '2026-10-25', storage_location: '归档盘/A' } }),
    ]
    expect(chainItemDetail(chain[5])).toBe('2026-10-25 · 归档盘/A')
    expect(summarizeStatusChain(chain)).toContain('已导出：已导出')
    expect(summarizeStatusChain(chain)).toContain('已申报：用户声明已报送，待外部确认')
    expect(chainTone(chain[1])).toBe('warning')
    expect(chainTone(chain[4])).toBe('info')
  })
})

describe('报表对账状态（#376：三种验证身份）', () => {
  // 后端每列的载荷：summary.status 由字段身份派生，前端只做聚合，不重算计数。
  const col = (status) => ({ summary: { status } })

  it('五态文案各一条，通过只认 all_verified_matched', () => {
    expect(reconcileText('all_verified_matched')).toBe('对账通过（全部独立验证）')
    expect(reconcileText('partial_verified')).toBe('部分验证通过（其余未独立验证）')
    expect(reconcileText('mismatch_found')).toBe('对账发现差异，需核对')
    expect(reconcileText('self_evident_only')).toBe('自证（两侧同源，未独立验证口径）')
    expect(reconcileText('unverified')).toBe('未验证，不能当作通过')
    expect(reconcileText('unknown_value')).toBe('未验证，不能当作通过')
    expect(reconcileTone('all_verified_matched')).toBe('success')
    expect(reconcileTone('mismatch_found')).toBe('danger')
    expect(reconcileTone('self_evident_only')).toBe('warning')
  })

  it('没有列时落未验证', () => {
    expect(reconcileStatementStatus([])).toBe('unverified')
    expect(reconcileStatementStatus([col('unverified')])).toBe('unverified')
  })

  it('差异优先于一切：任一列有差异就是差异', () => {
    expect(reconcileStatementStatus([
      col('all_verified_matched'), col('mismatch_found'),
    ])).toBe('mismatch_found')
    expect(reconcileStatementStatus([
      col('self_evident_only'), col('mismatch_found'),
    ])).toBe('mismatch_found')
  })

  it('全列独立验证全通过才是「对账通过」', () => {
    expect(reconcileStatementStatus([
      col('all_verified_matched'), col('all_verified_matched'),
    ])).toBe('all_verified_matched')
  })

  it('独立验证与自证混列：降为部分验证，不冒充全通过', () => {
    expect(reconcileStatementStatus([
      col('all_verified_matched'), col('self_evident_only'),
    ])).toBe('partial_verified')
  })

  it('全列自证：报自证，不报通过', () => {
    expect(reconcileStatementStatus([
      col('self_evident_only'), col('self_evident_only'),
    ])).toBe('self_evident_only')
  })

  it('有列部分验证时整表也是部分验证', () => {
    expect(reconcileStatementStatus([
      col('partial_verified'), col('all_verified_matched'),
    ])).toBe('partial_verified')
  })

  it('自证与部分验证混列：部分验证（至少有一列真验过一部分）', () => {
    expect(reconcileStatementStatus([
      col('self_evident_only'), col('partial_verified'),
    ])).toBe('partial_verified')
  })

  it('前端不读计数字段：载荷里没有计数也能聚合', () => {
    // 只有 status 的载荷（无 independent_verified / skipped 等）也必须能判
    expect(reconcileStatementStatus([{ summary: { status: 'all_verified_matched' } }]))
      .toBe('all_verified_matched')
  })
})
