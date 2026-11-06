# 护栏基线（#47，2026-10-27；#51 追加 G-10/G-15/G-16，#57 落地 G-08，#58 收口，#99 追加 G-27，#120 增补 G-03 条件断言 + 新增 G-30，#128 新增 G-31，#129 新增 G-32，#149 扩展 G-32/作用域 + 新增 G-35/G-36/G-37/G-38A/G-38B/G-39，#173 新增 G-40，#160 REVIEW_ACKNOWLEDGED 收紧为仅 review 级，#210 G-32 扩到来源引用形状并收紧实体字段 Literal 豁免，#205 G-26/G-36 血缘声明首参豁免）

> 本文件只作清理前的证据存档，不作为长期豁免依据。当前 `REVIEW_ACKNOWLEDGED` 为空；
> `CLEANUP_ENTRIES` 已烧尽为空（原 G-37/G-38B/G-39 存量分别由 #153/#159/#152 清理完毕），
> 其余规则永久 error；新增例外按 `allowlist.py` 的票号 + 原因规则评审。
> 各票清理完成后由对应票更新本文件或直接删除。

## 本票落地的 error 规则（扫描范围见 rules.py SCOPES）

| 规则 | 内容 | 范围 | 落地时违规数 |
|------|------|------|--------------|
| G-01 | 测试内 `print` | tests/**/*.py（排除 tests/fixtures 生成脚本），含 e2e | 0（#49 清理 integration 74、invariants 15、e2e 12、launcher 2、golden 1） |
| G-02 | `time.sleep` | tests/**/*.py | 0 |
| G-03 | `assert True` / 空测试 / 条件分支内断言（#120 H-5 增补） | tests/**/*.py | 增补时存量 40 处（13 文件），已登记 CLEANUP_ENTRIES 烧毁计划 |
| G-04 | `try/except: pass` / `suppress(Exception|BaseException)` | tests/**/*.py | 0（落地过程发现 6 处，当场改为窄化 `contextlib.suppress`：integration/conftest.py、integration/test_bank_reconcile.py、invariants/conftest.py、transaction/conftest.py、transaction/test_salary_iit_withholding.py、transaction/test_security_middleware.py；2026-10-28 起检测器同时拦截 `suppress(Exception|BaseException)`） |
| G-05 | skip 无 reason / xfail（pytest + e2e `test.skip()` 无参） | tests/**/*.py、frontend/tests/e2e/*.spec.js | 0（#48 已补 reason） |
| G-06 | 非单元测试无显式断言（`assert`、`pytest.raises/warns/fail`、`self.assert*`） | tests/**（排除 tests/unit） | 0（#50 补齐 launcher 12、invariants 3、transaction 4、integration 1；单元测试由 test_test_spec_guard.py 负责） |
| G-08 | e2e `waitForTimeout` / 裸 `setTimeout` / 直接赋值别名（`const st = setTimeout` 后 `st(...)`；`test.setTimeout` 是用例总时长上限，不在此列） | frontend/tests/e2e/*.spec.js | 0（#52–#57 分模块清理；#58 收口，qiaoyou 3 处 `test.setTimeout` 不再报，allowlist 已删除） |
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
| G-20 | `debug-*.spec.js` 入库 | frontend/tests/e2e | 0（#48 已删除 debug spec） |
| G-21 | 前端测试 `console.log`/`debug`/`info`/`warn`/`error`/`trace`/`assert`/`table`（console 捕获器白名单） | frontend/tests/**/*.js（排除 qiaoyou-*，含 support/） | 0（#48 落地 error） |
| G-26 | 引擎直读账本当前纳税人类型：`account.taxpayer_type_l3` 属性读取与 `getattr` 绕行；`@writes`/`@reads`/`@derives` 声明首参豁免（字符串与列引用两种写法都算声明，不是读取，#205） | backend/engine_finance.py、backend/engine_tax_check.py | 0（#205 起引擎层声明改列引用，首参变成 ast.Attribute，不豁免会把 4 条 `@reads(TaxpayerTypeHistory.taxpayer_type_l3)` 判成绕过解析器） |
| G-27 | 跨文件测试正文完全相同（去文档字符串后规范化比对，正文短于 80 字符不报） | tests/**/*.py（排除 tests/fixtures/） | 0（#99 先删 50 条重复用例；落地扫描又发现 `test_audit_fixes.py` 与 `test_period_utils.py` 1 条只改文档字符串的复制，当场删除） |
| G-31 | 散写科目字面量（值 ∈ `account_codes.CHART_OF_ACCOUNTS` 的字符串常量，或 `^(a|b)$` 形态的科目候选集；编码集合从真相源 AST 解析，文档字符串与 f-string 片段豁免） | backend/**（排除 migrations/scripts/ARCHIVE/account_codes.py） | 0（#128 落地时存量 796 处/46 文件，同票用 `scripts/burn_g31_literals.py` AST 定位替换为命名常量；根因教训：ast 的 col_offset 是 UTF-8 字节偏移，含中文行必须按字节操作） |
| G-32 | 散写实体类型字符串（口径 A：值集合从 `operation_result.EntityType` 全成员 AST 派生，或同形态正则候选集；文档字符串、f-string、`Literal[...]` 标注、account_type 命名空间豁免） | backend/**（排除 migrations/scripts/ARCHIVE/operation_result.py/account_codes.py/domain/ledger_sign.py——末者是科目类型→正常余额方向的唯一声明表，类型词与实体键在 "expense"/"income" 上同名，与 account_codes 同口径） | 0（#129 落地时存量 315 处/49 文件，同票用 `scripts/burn_g32_literals.py` 替换为 `EntityType.X.value`；豁免掉的 26 处含 Literal 标注 5 处与账套分类学同名值） |
| G-40 | 兜底分支：缺值用另一金额真相源字段、推算值或硬编码业务默认值顶替真相源。判据五条——`.get(金额键, 另一对象/计算取值)`（真·空值默认豁免；**金额键的 0 不算空值**，由 G-54 拦）；`A or B` 且 A/B 都是 `_lN` 金额真相源字段而词根不同；`.get(业务键, 硬编码业务值)` 且键 ∈ models 列名派生集或 `*_account_code`；`x or <科目字面量/account_codes 命名常量>`；`.get(报表金额键, 0/0.0/Decimal("0"))` 且键属于报表 DSL 的 `Field.key` 集（由 `backend/reports/definitions/*.py` 派生，与 `services/report_reads.py` 同源）。更新沿用 `cmd.x or record.x_l1`、业务日期继承、恒等式正算、同值自默认均豁免。特许位置 = `utils/price.py`（口径11 本体）+ §2.9 业务默认值特许表 | backend/**、mcp_server/**（排除 migrations/scripts/ARCHIVE/utils/price.py；业务默认值只扫 engine_*/commands/crud/services 与 mcp_server/tools.py；读侧折 0 档自带范围门 = backend/services/** 与 backend/routers/**，不并入 `_G40_WRITE_PATH_PREFIXES`（并入会命中票面外存量，理由与待烧清单见 §2.9） | 0（#173 存量 5 处：多行采购行含税额改用不含税价、红冲含税额与行税额两处换源、发票行税额双缺落 NULL、资产凭证含税额手写合成；#177 存量 13 处：冲红 taxpayer_type 死默认、对账 direction/核销 action 缺省、MCP payment_method×4、functional_category×2、salvage_rate/useful_life、冲红 reason、垫付 debit_account_code；复审补 3 处 `or 科目常量` 改抛错：采购凭证库存科目、垫付补建的采购/固定资产借方科目；收件分类校验的调用口径形态保留并登记 §2.9；读侧档存量 23 处（accounting_checks 13 + income_tax 8 + financial_reports 2）已改为缺键抛 `TRUTH_SOURCE_FIELD_MISSING` 或显式「无法判定」返回，当前 0） |
| G-40 | 兜底分支：缺值用另一金额真相源字段、推算值或硬编码业务默认值顶替真相源。判据五条——`.get(金额键, 另一对象/计算取值)`（幂等空值默认豁免）；`A or B` 且 A/B 都是 `_lN` 金额真相源字段而词根不同；`.get(业务键, 硬编码业务值)` 且键 ∈ models 列名派生集或 `*_account_code`；`x or <科目字面量/account_codes 命名常量>`；`.get(报表金额键, 0/0.0/Decimal("0"))` 且键属于报表 DSL 的 `Field.key` 集（由 `backend/reports/definitions/*.py` 派生，与 `services/report_reads.py` 同源）。更新沿用 `cmd.x or record.x_l1`、业务日期继承、恒等式正算、同值自默认均豁免。特许位置 = `utils/price.py`（口径11 本体）+ §2.9 业务默认值特许表 | backend/**、mcp_server/**（排除 migrations/scripts/ARCHIVE/utils/price.py；业务默认值只扫 engine_*/commands/crud/services 与 mcp_server/tools.py；读侧折 0 档自带范围门 = backend/services/** 与 backend/routers/**，不并入 `_G40_WRITE_PATH_PREFIXES`（并入会命中票面外存量，理由与待烧清单见 §2.9） | 0（#173 存量 5 处：多行采购行含税额改用不含税价、红冲含税额与行税额两处换源、发票行税额双缺落 NULL、资产凭证含税额手写合成；#177 存量 13 处：冲红 taxpayer_type 死默认、对账 direction/核销 action 缺省、MCP payment_method×4、functional_category×2、salvage_rate/useful_life、冲红 reason、垫付 debit_account_code；复审补 3 处 `or 科目常量` 改抛错：采购凭证库存科目、垫付补建的采购/固定资产借方科目；收件分类校验的调用口径形态保留并登记 §2.9；读侧档存量 23 处（accounting_checks 13 + income_tax 8 + financial_reports 2）已改为缺键抛 `TRUTH_SOURCE_FIELD_MISSING` 或显式「无法判定」返回，当前 0） |
| G-40 | 兜底分支：缺值用另一金额真相源字段、推算值或硬编码业务默认值顶替真相源。判据五条——`.get(金额键, 另一对象/计算取值)`（真·空值默认豁免；**金额键的 0 不算空值**，由 G-54 拦）；`A or B` 且 A/B 都是 `_lN` 金额真相源字段而词根不同；`.get(业务键, 硬编码业务值)` 且键 ∈ models 列名派生集或 `*_account_code`；`x or <科目字面量/account_codes 命名常量>`；`.get(报表金额键, 0/0.0/Decimal("0"))` 且键属于报表 DSL 的 `Field.key` 集（由 `backend/reports/definitions/*.py` 派生，与 `services/report_reads.py` 同源）。更新沿用 `cmd.x or record.x_l1`、业务日期继承、恒等式正算、同值自默认均豁免。特许位置 = `utils/price.py`（口径11 本体）+ §2.9 业务默认值特许表 | backend/**、mcp_server/**（排除 migrations/scripts/ARCHIVE/utils/price.py；业务默认值只扫 engine_*/commands/crud/services 与 mcp_server/tools.py；读侧折 0 档自带范围门 = backend/services/** 与 backend/routers/**，不并入 `_G40_WRITE_PATH_PREFIXES`（并入会命中票面外存量，理由与待烧清单见 §2.9） | 0（#173 存量 5 处：多行采购行含税额改用不含税价、红冲含税额与行税额两处换源、发票行税额双缺落 NULL、资产凭证含税额手写合成；#177 存量 13 处：冲红 taxpayer_type 死默认、对账 direction/核销 action 缺省、MCP payment_method×4、functional_category×2、salvage_rate/useful_life、冲红 reason、垫付 debit_account_code；复审补 3 处 `or 科目常量` 改抛错：采购凭证库存科目、垫付补建的采购/固定资产借方科目；收件分类校验的调用口径形态保留并登记 §2.9；读侧档存量 23 处（accounting_checks 13 + income_tax 8 + financial_reports 2）已改为缺键抛 `TRUTH_SOURCE_FIELD_MISSING` 或显式「无法判定」返回，当前 0） |
| G-32（#149 扩口径） | 实体类型值集合从 `EntityType` 全成员 AST 派生；比较、实体字段关键字参数、集合/列表、聚合调用、字典里实体字段的值拦截；下标、字典键、非实体字段关键词、目标不含实体字段的赋值豁免 | backend/**、mcp_server/**（排除 migrations/scripts/ARCHIVE/operation_result.py/account_codes.py） | 0（全量派生新增 124 处，本票替换为 `EntityType.X.value`；3 处合作伙伴类型正则 `^(customer\|supplier)$` 按上下文豁免） |
| G-32（2026-11-02 审查补口） | 实体字段清单补 `related_entity_type`（关键字参数形态此前零命中）、`move_type`（凭证类型）、`subject_type`（业务事实挂载对象）；`ast.Dict` 不再整条豁免，只豁免键，实体字段与 `business_source` 约定的 `model` 键的值受判 | 同上 | 0（30 处存量同批烧尽：期初/月结/税务计提/红冲/归集/费用/现金流来源键，全部改为 `EntityType.X.value`） |
| G-32（#210 管形状） | 判据从「管值」扩到「管形状」：带链接载荷键（`source_id`/`role`/`verification`/`as_of`）的字典才算来源引用，此时① 类型与标识必须成对；② 标识不得写空字面量（`''`/`None`）；③ 类型不得写字符串字面量（`bank_txn`/`cash_txn`/`bank_transaction` 这类第三种写法只有形状判据抓得到）。同轮把 `Literal[...]` 豁免收紧一档：实体/来源字段（`_G32_ENTITY_FIELDS`）的类型标注不再豁免。模型列的关键字写入（`StockMove(source_type=…, source_id=…)`）属列形状归 #211；`BusinessFactRecord.source_type`（录入方式）与 `KnowledgeRuleSource.source_type`（官方文件出处）不带链接载荷键，按 #203 第 12 条天然不在射程内 | 同上 | 0（形状判据存量 15 处：report_trace 9（含两处空标识假链接）、report_fill 1、report_explanation_template 3、crud/finance/cash_flow 2；Literal 收紧存量 5 处：schemas/business_fact 的 subject_type 3、schemas/intake_business 的 business_kind 2。全部改走 `backend/source_ref.py` 值对象；接口派生取值改 `enums` 派生 pattern（打包目标 Python 3.10+，不用 3.11 的 `Literal[*元组]`）） |
| G-35 | 比较语境写死金额容差：`abs(...)` 与 `Decimal("0.01"/"0.02"/"0.005")` 比较；容差值集合从 `utils/price.py` 三档常量 AST 解析 | backend/**、mcp_server/**（排除 migrations/scripts/ARCHIVE/policy/utils/price.py） | 0 |
| G-36 | 身份解析绕过：直读 `Account.taxpayer_type_l3`、`getattr` 绕行、从 `taxpayer_type` 推导 `surcharge_halved_l3`；白名单为解析器/policy/初始化播种/写入链路/展示层（main.py 端点回显与 mcp_server 展示文件 account_context/prompts 逐文件豁免，tools.py 业务读方仍扫）；`@writes`/`@reads`/`@derives` 声明首参豁免——只认列引用写法（#207 已删除字符串声明形式），且声明只豁免首参那一个属性节点。豁免边界由 #206 钉住：坏样例「同一函数既有列引用声明又有业务直读」仍报红，`test_g36_column_reference_declaration_exempts_only_the_declaration` 断言只报函数体那一行 | backend/routers、services、crud、commands + main.py + engine_*.py + mcp_server/**（排除 scripts） | 0（审查 M7 扩范围扫出 7 处：tools.py 申报期频率直读收敛到 `policy.taxpayer_context.vat_declaration_period_of`、switch 回显收敛到 `services.taxpayer_history.recorded_taxpayer_type`，其余 5 处展示回显逐文件豁免） |
| G-37 | 政策税率/因子字面量：值集合从 `policy/*_facts.py` 的 `Decimal` AST 解析（0<v<1）；排除 quantize 精度参数与全大写命名常量定义 | backend/**、mcp_server/**（排除 migrations/scripts/ARCHIVE/policy/utils/price.py/domain/money.py/services/report_contract.py） | 0（落地时 1 处：models.py:119 残值率默认值 0.05，已由 #153 烧尽） |
| G-38A | 主数据静态价禁读：`Product.purchase_price_l3`/`sale_price_l3`/`surcharge_stamp` 的 Attribute、`getattr`、全等字符串；特许位置从 `@writes`/`@derives`/`@reads` 声明 AST 派生 | backend/**、mcp_server/**（排除 migrations/scripts/ARCHIVE/models.py/utils/price.py） | 0（24 处展示点由 `routers/products.py`、`routers/inventory.py`、`routers/export.py`、`mcp_server/tools.py` 的 `@reads` 声明特许） |
| G-38B | 单据合计代替总账：`Σ(SaleOrder/PurchaseOrder/Expense)` 的 `func.sum`/`sqlfunc.sum`/内置 `sum`；写侧赋值同名字段特判 | 申报口径取数层（reports、crud/finance、services/report_*.py、engine_journal/income_tax/ledger/accounting_engine） | 0（落地时 3 处：balance_sheet.py:79/87/96，已由 #159 烧尽） |
| G-39 | 季度/期间公式重算：季度序号、季初季末、`YYYY-Qn`/中文季度标签；排除 `utils/period.py` 本体 | backend/**、mcp_server/**（排除 migrations/scripts/ARCHIVE/utils/period.py） | 0（落地时 24 处，已由 #152 烧尽） |
| G-42 | 层级后缀属性访问存在性：带 `_l1`~`_l4` 后缀的属性必须对得上 ORM 映射列——名字存在性 / 模型类名限定 / 同绑定对象钉定（≥2 条列名证据唯一钉定模型 + 词根须在该模型出现）三段判据，对照表只用 `lineage.mapped_columns()`；推导式内的访问按推导式分组证据 | backend/**、mcp_server/**（排除 migrations/scripts/ARCHIVE） | 0（判据一原始命中 28 处全为 `engine_income_tax.IncomeTaxResult` 测算结果对象字段，按 `rules._G42_RESULT_OBJECT_FIELDS` 逐条登记宿主类型与理由放行；`test_guard_attr_mapped_columns.py` 校验清单不烂） |
| G-43 | 前端抄来源类型映射：对象字面量以**报表族取值**（`enums.ReportSourceKind` 成员，来源概念专用词表）为键，配中文标签（标签抄本）或另一个来源类型成员值（改名/恒等映射抄本，界面按它发出的取值后端不认、直接 422）。键集按报表族成员 AST 派生，不手抄、枚举长大后自动跟。**只用单据族词作键的映射不判**——那些词同时是「交易场景」「操作日志业务对象列」等别词表的用词（#203/#211 两族不并表），按它们判就是误拦；单值出现同样不判 | frontend/src/**（js/ts/jsx/tsx/vue） | 0（改判据前后各测：认「唯一标签表全部键」时 16→3 处，其中 3 处是单据族词撞出来的误拦；改认报表族后 0 处。正对照用 B 删掉的原 `reportFill.js` 复跑，仍抓出 14 处，未因收窄变成假阴性） |
| G-49 | 借贷定号散写：分录行借贷字段（`debit`/`credit`/`debit_l2`/`credit_l2`，含 `line.debit` 属性形态）的减法只允许出现在 `domain/ledger_sign.py` 符号池；SQL 字符串里同样的减法、以及视图之外手写 `CASE ... account_type ... THEN` 定号，都改读 `v_account_move_lines_signed.signed_amount`。两类形状不判，且都不是豁免表而是判据定义：`abs(借-贷)` 的借贷平衡校验与 f-string 里的展示减号（§8.1 硬约束 6 校验式留读侧）、短名变量减法 `d - c`（展示层跨字段减法，公式池逐条定性范围）| backend/**、mcp_server/**（排除 scripts/ARCHIVE；migrations 要扫——带号视图与按科目取余额的 SQL 都在这一层） | 0（T5 收敛：改前字面减法式在现役码 11 处——`report_assembly` 集中点 4 处、`_snapshot`/`case_judgement`/`tax_222104`/`reports/inventory`/`routers/projects` 散写 5 处、`report_assembly` 同文件内联 4 处（`group_components`、`assemble_tax_payable` 两处、`assemble_retained` 一处）；收敛后判据射程 322 个文件 0 命中。正对照：往 `backend/routers/` 插一份含三种形状的探针 → G-49 命中 3 条、`test_real_directory_error_rules_have_no_unexcused_violations` 真红。`rules/runtime_checks.py` 的 `abs(debit - credit)` 与同一条校验消息串里的减号是任务书明令不动的对称平衡校验，两个面都不在射程。两面同源另由 `tests/unit/test_ledger_sign_pool_t5.py` 按账套科目类型词汇表逐一对拍，负对照两条：把唯一表里 expense 的 side 挪回贷方重建 SQL 面对拍（#258 拍板口径的反证），与只 monkeypatch 表不重建 SQL 面对拍——各须报出 `expense` 一条分叉） |
| G-50 | 展示层跨字段金额运算：路由装配层新增「两个操作数都顶金额身份」的乘除/减法即拦。金额身份 = `_l1~_l4` 层级后缀列 / 分词整词命中登记金额词根（amount、debit、credit、price、cost、tax、balance、rate）/ 被 `to_decimal`、`_d` 金额转换 helper 包裹。派生归引擎/服务/取数层（恒等式走 `utils/price.py`，带号走 `domain/ledger_sign`），校验式按形状豁免：`# @verifies:` 所在函数体只免减法（乘除仍判）、符号池调用实参与其返回值参与运算不判、池本体文件不扫。判据定义内不判：日期/timedelta 运算、纯字面量算术、分页算式、乘除字面量 100 的百分比换算、赋值给 diff/delta 的零散减法、借贷字段族成对相减（G-49 射程，不重复判）。零容忍：不设基线、不设 allowlist | backend/routers/**（公式池收编后的展示层=路由装配层；services/reports/crud/finance/mcp_server 属收编去处与扩面候选，另票） | 0（落地时射程内 2 处：`routers/financial_reports.py:36` 资产对负债权益的平衡校验按任务书加 `# @verifies:` 标注；`routers/personal.py:74` 的 `sum_balance` 派生下沉 `crud/personal.py` 取数层，响应形状不变。正对照：往 routers 注入 `(item.amount_l1 - item.tax_amount_l1) * 2` → G-50 命中且 `test_real_directory_error_rules_have_no_unexcused_violations` 真红，删除即绿；`_d(debit) - _d(credit)` 这类 helper 包裹的借贷定号形状 G-49 看不见（它只认直接 Name/Attribute 操作数），已列入扩面清单） |
| G-51 | 摘账本防线不成对：测试/脚本里 `DROP TRIGGER` 指向 `trg_immutable_*` / `trg_check_*` 时，恢复动作必须在**同一函数内、且在摘除之后**出现——`run_immutable_triggers(...)`、`immutable_triggers.run(...)`、`create_all`、`init_db`，或落在该函数的 `try` 的 `finally` 里。函数开头那次安装算 setup 不算 restore（钉的是顺序，不是"出现过安装"）；非账本防线触发器不判；模块级摘除不判（没有函数作用域可配对，交评审）；防线安装器本体 `backend/migrations/immutable_triggers.py` 不属射程（那是防线的建法不是摘法） | tests/**、scripts/**（排除 tests/fixtures/） | 0（落地时全仓 4 处 `DROP TRIGGER`：`migrations/immutable_triggers.py:19,21` 属安装本体不在射程；`tests/integration/test_purchase_invoice_vat.py:258`（finally 恢复）与 `tests/invariants/test_ledger_storage_guards.py:294`（摘→断言不等→装回→断言相等）已同函数成对；`test_ledger_storage_guards.py:285` 只摘不装，本轮补收尾装回后归零。正对照：`test_g51_pairing_is_positional_not_anywhere_in_function` 钉「安装挪到摘除前必红、挪到摘除后必绿」；SAMPLES 3 坏 5 好；零容忍，不设基线与 allowlist）|

## #149 作用域扩展（2026-11-02）

- G-16 加 `backend/routers/**`：扩前探针 0 违规。
- G-29/G-31/G-33 加 `backend/scripts/**`（排除 `scripts/ARCHIVE/`、`scripts/DANGEROUS/`）：扩前探针 0 违规。
- G-31/G-32 加 `mcp_server/**`：G-31 扩前 0；G-32 全量派生后 mcp_server 的 3 处实体键随本票一起替换。
- G-02/G-03/G-05/G-28 等测试范围与 G-01/G-14 不扩 scripts（历史脚本的 print 存量属形态选择，不是违规）。
- TS01 窄断言改为全量 `validate_invariants()` 门禁（覆盖 TS01–TS05；#149 去重 #155 接线）。

## 尚未落地为 guard 规则的检查

| 规则 | 内容 | 现行负责方式 |
|------|------|--------------|
| G-07 | 前端单元 `.only`/`.skip`/裸 `setTimeout` | 现有 `tests/unit/test_test_spec_guard.py` 覆盖，不搬进 guard |
| G-17 | TODO/FIXME 注释无 issue | 人工 review |
| G-23 | 运行产物入库（`port.txt`、`*result*.json`、`*.db`） | `scripts/pre_commit_check.py` 工件扫描（只查本次提交） |
| G-24 | `.env` 含密钥值 | `scripts/pre_commit_check.py` 密钥扫描（只查本次提交） |
| G-25 | 大文件/二进制 | 人工 review |

## 范围外说明

- `frontend/e2e/`（旧目录，仅 core-flow.spec.js）不在 Playwright testDir 内，不扫描；
  是否退役由 bigboss 另行决定。
- `frontend/tests/e2e/qiaoyou-*.spec.js` 与 Playwright `testIgnore` 一致，属手工回放/场景验证，
  不纳入 G-09/G-21；其中 14 处 `console.log` 作为场景输出保留。
- `frontend/tests/e2e/accountingGuide.spec.js`、`consoleErrors.spec.js` 是 console 捕获器，
  G-09/G-21 共用白名单，允许输出诊断。
- ARCHIVE 目录当前不存在，排除前缀保留以备将来。

## REVIEW_ACKNOWLEDGED 存量处置（#160）

`REVIEW_ACKNOWLEDGED` 已收紧为仅 review 级规则可用；以下 6 条 error 级 G-03 确认全部改成显式断言烧掉，登记表随之清空。

| 规则 | 路径 | 原确认理由 | 处置 |
|------|------|------------|------|
| G-03 | tests/integration/test_product_acceptance.py | 环境门控：仅在外层验证进程注入变量时校验工作区标记，普通执行合理跳过 | 断言移出 if 链：`assert not evidence_dir or ...` |
| G-03 | tests/isolation/test_bootstrap_probe.py | 同上 | 断言移出 if：`assert not control or ...` |
| G-03 | tests/integration/test_review_asset_tax.py | 参数路径选择性准备：general=False 时不做身份切换 | 响应状态断言移出 if 链：`assert not general or response.status_code == 200` |
| G-03 | tests/unit/test_inventory_classification_truth.py | else 分支靠 `require_inventory_classification` 无异常通过（隐式校验） | else 分支补 `assert ... is None` |
| G-03 | tests/integration/test_半年业务模拟.py | 条件性补货是测试准备步骤（补货响应有断言） | else 分支补库存显式断言 |
| G-03 | tests/integration/test_report_template.py | 参数分支：changed=report/template/period 各改一种输入，主断言（409）在分支外 | template/period 分支补显式断言 |
