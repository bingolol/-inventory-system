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

describe('报表对账四态（#273/#248）', () => {
  const col = (status, verified) => ({ summary: { status, verified } })

  it('四态文案各一条，通过只认 all_verified_matched', () => {
    expect(reconcileText('all_verified_matched')).toBe('对账通过')
    expect(reconcileText('partial_verified')).toBe('部分验证通过（其余无法独立验证）')
    expect(reconcileText('mismatch_found')).toBe('对账发现差异，需核对')
    expect(reconcileText('unverified')).toBe('未验证，不能当作通过')
    expect(reconcileText('unknown_value')).toBe('未验证，不能当作通过')
    expect(reconcileTone('all_verified_matched')).toBe('success')
    expect(reconcileTone('mismatch_found')).toBe('danger')
  })

  it('零验证不得显示通过：verified 为 0 时即使状态声称通过也落未验证', () => {
    expect(reconcileStatementStatus([col('all_verified_matched', 0)])).toBe('unverified')
    expect(reconcileStatementStatus([col('unverified', 0)])).toBe('unverified')
    expect(reconcileStatementStatus([])).toBe('unverified')
    expect(reconcileStatementStatus([col('all_verified_matched', 28)])).toBe('all_verified_matched')
  })

  it('同一报表多列聚合：有差异报差异，部分验证让位于零验证', () => {
    expect(reconcileStatementStatus([
      col('all_verified_matched', 33), col('mismatch_found', 30),
    ])).toBe('mismatch_found')
    expect(reconcileStatementStatus([
      col('partial_verified', 30), col('all_verified_matched', 22),
    ])).toBe('partial_verified')
    expect(reconcileStatementStatus([
      col('partial_verified', 30), col('unverified', 0),
    ])).toBe('unverified')
  })
})

describe('自证列不得显示「对账通过」（#351）', () => {
  const col = (status, verified, selfEvident) => ({
    summary: { status, verified, self_evident: selfEvident },
  })

  it('自证列有独立文案与告警色调，不落成通过', () => {
    expect(reconcileText('self_evident')).toBe('自证（两侧同源，未独立验证口径）')
    expect(reconcileTone('self_evident')).toBe('warning')
  })

  it('全列自证：即使全匹配也不得显示通过', () => {
    expect(reconcileStatementStatus([
      col('all_verified_matched', 32, true),
      col('all_verified_matched', 32, true),
    ])).toBe('self_evident')
  })

  it('自证 + 真验证混列：降为部分验证，不冒充全通过', () => {
    expect(reconcileStatementStatus([
      col('all_verified_matched', 32, true),
      col('all_verified_matched', 22, false),
    ])).toBe('partial_verified')
  })

  it('自证列发现差异时仍报差异（比对本身没错）', () => {
    expect(reconcileStatementStatus([
      col('mismatch_found', 30, true),
      col('all_verified_matched', 22, false),
    ])).toBe('mismatch_found')
  })

  it('自证列零验证仍优先报未验证', () => {
    expect(reconcileStatementStatus([col('all_verified_matched', 0, true)])).toBe('unverified')
  })
})
