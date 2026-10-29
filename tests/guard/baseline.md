# 护栏基线（#47，2026-10-27；#51 追加 G-10/G-15/G-16，#57 落地 G-08，2026-10-29）

> 本文件只作清理前的证据存档，不作为长期豁免依据；豁免一律走 `allowlist.py` 的
> `CLEANUP_ALLOWLIST`（票号 + 原因）。各票清理完成后由对应票更新本文件或直接删除。

## 本票落地的 error 规则（扫描范围见 rules.py SCOPES）

| 规则 | 内容 | 范围 | 落地时违规数 |
|------|------|------|--------------|
| G-01 | 测试内 `print` | tests/**/*.py（排除 tests/fixtures 生成脚本），含 e2e | 0（#49 清理 integration 74、invariants 15、e2e 12、launcher 2、golden 1） |
| G-02 | `time.sleep` | tests/**/*.py | 0 |
| G-03 | `assert True` / 空测试 | tests/**/*.py | 0 |
| G-04 | `try/except: pass` / `suppress(Exception|BaseException)` | tests/**/*.py | 0（落地过程发现 6 处，当场改为窄化 `contextlib.suppress`：integration/conftest.py、integration/test_bank_reconcile.py、invariants/conftest.py、transaction/conftest.py、transaction/test_salary_iit_withholding.py、transaction/test_security_middleware.py；2026-10-28 起检测器同时拦截 `suppress(Exception|BaseException)`） |
| G-05 | skip 无 reason / xfail（pytest + e2e `test.skip()` 无参） | tests/**/*.py、frontend/tests/e2e/*.spec.js | 0（#48 已补 reason；allowlist 条目已删除） |
| G-06 | 非单元测试无显式断言（`assert`、`pytest.raises/warns/fail`、`self.assert*`） | tests/**（排除 tests/unit） | 0（#50 补齐 launcher 12、invariants 3、transaction 4、integration 1；单元测试由 test_test_spec_guard.py 负责） |
| G-08 | e2e `waitForTimeout` / 裸 `setTimeout`（`test.setTimeout` 同样命中） | frontend/tests/e2e/*.spec.js | 0（#52–#57 分模块清理；qiaoyou 3 处 `test.setTimeout` 按 #57 进 allowlist） |
| G-09 | 前端测试 `console.log`/`debugger`（console 捕获器白名单） | frontend/tests/**/*.js（排除 qiaoyou-*） | 0（#48 落地 error） |
| G-10 | `== None` / `!= None` | backend/**（排除 migrations/scripts/ARCHIVE） | 0（#48 已改 2 处 `.is_(None)`；#51 落地 error） |
| G-11 | 裸 `except:` | backend/**（排除 migrations/scripts/ARCHIVE） | 0 |
| G-12 | `eval`/`exec`/`os.system`/`shell=True` | backend/**（排除 migrations/scripts/ARCHIVE） | 0 |
| G-13 | SQL f-string（`text(f"...")`/`execute(f"...")`） | backend/**（排除 migrations/scripts/ARCHIVE） | 0 |
| G-14 | 请求处理模块内 `print` | routers/commands/crud/services + 顶层 engine_*.py | 0 |
| G-15 | 业务日期取当前时间（赋值、关键字参数、字典字段；`date`/`*_date`/`move_date`/`effective_date`/`ref_date`） | backend/**（排除 migrations/scripts/ARCHIVE/policy） | 0（#51 修复 3 处：商品期初库存 `move_date`、`/accounting/vat` 与 `/accounting/income-tax` 的 `effective_date`；policy 的评估默认日不写业务记录，豁免） |
| G-16 | 金额运算用 float（`Decimal(float(...))`、`Decimal(浮点字面量)`、浮点算术） | crud/finance、reports、crud/reports.py、accounting_engine、cost_engine | 0（JSON 输出层 `float()` 序列化不算） |
| G-18 | `console.log`/`debugger` | frontend/src | 0 |
| G-19 | `innerHTML`/`v-html` | frontend/src | 0 |
| G-20 | `debug-*.spec.js` 入库 | frontend/tests/e2e | 0（#48 已删除 debug spec；allowlist 条目已删除） |
| G-21 | 前端测试 `console.*`（console 捕获器白名单） | frontend/tests/**/*.js（排除 qiaoyou-*） | 0（#48 落地 error） |

## 尚未落地的规则（现状计数，供后续票参照；依据 #46 方案 §1.2）

| 规则 | 内容 | 落地票 |
|------|------|--------|
| G-07 | 前端单元 `.only`/`.skip`/裸 `setTimeout`（已由 tests/unit 现有护栏覆盖） | —（不搬现有护栏） |

## 范围外说明

- `frontend/e2e/`（旧目录，仅 core-flow.spec.js）不在 Playwright testDir 内，不扫描；
  是否退役由 bigboss 另行决定。
- `frontend/tests/e2e/qiaoyou-*.spec.js` 与 Playwright `testIgnore` 一致，属手工回放/场景验证，
  不纳入 G-09/G-21；其中 14 处 `console.log` 作为场景输出保留。
- `frontend/tests/e2e/accountingGuide.spec.js`、`consoleErrors.spec.js` 是 console 捕获器，
  G-09/G-21 共用白名单，允许输出诊断。
- ARCHIVE 目录当前不存在，排除前缀保留以备将来。
