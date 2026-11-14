## 1. 采用的系统与工具

- **框架**: Vue 3 (`vue@^3.4`) + `vue-router@4` + `pinia@3`，构建器为 Vite 5。
- **组件库**: `element-plus@^2.9`（含 `@element-plus/icons-vue`），中文本地化通过 `zh-cn.mjs` 启用。
- **图表**: `echarts@5` + `vue-echarts@7`。
- **HTTP**: `axios@1.7`。
- **无 Tailwind / Sass / Less**：仓库中不存在 `tailwind.config.*`、`.scss`、`.sass`、`.less` 文件；样式以原生 CSS 编写。
- **打包与桌面端**: 使用 `electron@43` + `electron-builder@26` 将 `dist/` 与后端目录一起打包为 Windows NSIS 安装包。

## 2. 核心样式文件与入口

- `frontend/src/styles/global.css`（~978 行）：唯一的业务样式入口，集中定义设计令牌、全局 reset、Element Plus 覆盖、侧栏、卡片、表格等主题样式。
- `frontend/src/main.js`：应用启动时依次注册 Pinia → ElementPlus（带 `zh-cn` locale）→ Router，并 `import './styles/global.css'` 注入全局样式。
- `frontend/vite.config.js`：仅加载 `@vitejs/plugin-vue`，无 PostCSS / CSS Modules / SCSS 插件；Vite 开发服务器代理 `/api` 到后端。
- `frontend/package.json`：声明所有前端依赖，未引入任何 CSS-in-JS 或原子 CSS 库。

## 3. 架构与设计约定

### 3.1 设计令牌（Design Tokens）集中在 `:root`

`global.css` 在 `:root` 下按语义分组声明 CSS 自定义属性：

| 类别 | 示例变量 | 含义 |
|---|---|---|
| 主色 | `--primary: #c96442` | 暖橙色品牌主色，配套 `--primary-dark`、`--primary-light`、`--primary-glow` |
| 功能色 | `--success` / `--warning` / `--danger` / `--info` 及对应 `-light` 变体 | 成功/警告/危险/信息 |
| 文字 | `--text-primary` / `--text-regular` / `--text-secondary` / `--text-placeholder` / `--text-disabled` | 高对比度暖色系文本 |
| 背景 | `--bg-page` / `--bg-card` / `--bg-elevated` / `--bg-hover` | 暖白底色系统 |
| 边框 | `--border-color` / `--border-light` / `--border-lighter` | 浅米色边框层次 |
| 阴影 | `--shadow-2xs` … `--shadow-2xl` + `--shadow-primary` | 多阶阴影，包含主色发光阴影 |
| 圆角 | `--radius-xs` (8px) … `--radius-2xl` (24px) | 统一圆角刻度 |
| 字体 | `--font-size-*`、`--font-weight-*`、`--font-sans` / `--font-display` / `--font-serif` / `--font-mono` | 基于系统字体栈（含 `Microsoft YaHei`、`PingFang SC`） |
| 间距 | `--spacing-0`…`--spacing-16`（基准 4px）+ 语义别名 `--spacing-sm/md/lg/xl/xxl` | 4px 网格 |
| 动画 | `--transition-fast/base/slow/bounce` | 统一的 cubic-bezier 缓动 |
| Z-index | `--z-dropdown`…`--z-tooltip` | 明确的堆叠上下文层级 |
| 侧栏专用 | `--sidebar-bg` / `--sidebar-primary` / `--sidebar-foreground` / `--sidebar-accent` / `--sidebar-border` | 与主背景协调的暖米色侧栏 |

### 3.2 Element Plus 主题覆盖策略

项目直接引入 Element Plus 的默认 CSS（`element-plus/dist/index.css`），再通过 `global.css` 用 CSS 自定义属性 + `!important` 进行覆盖。典型模式：

- 通过 CSS 变量重写 Element Plus 的 `--el-*` 变量（如 `--el-table-bg-color`、`--el-table-header-bg-color`）。
- 对 `.el-card`、`.el-table`、`.el-form` 等组件类名使用 `!important` 强制覆盖默认样式。
- 使用 `el-card.shadow-never`、`el-card.is-always-shadow` 等修饰类控制阴影行为。

这是本项目实际的“主题引擎”——没有使用 Element Plus 的官方主题定制 API（SCSS 变量编译），而是运行时 CSS 变量覆盖。

### 3.3 布局结构

- 应用采用经典的后台管理系统布局：顶部导航 + 左侧菜单 + 内容区，由 `src/components/Layout.vue` 承载，并使用 `--sidebar-*` 系列变量实现侧栏配色。
- 全局 reset 仅设置 `margin/padding/box-sizing`，不引入 Normalize，保持最小化。

### 3.4 响应式策略

未发现媒体查询断点或移动端适配代码；样式以桌面端为主，符合 Electron 桌面应用的运行环境。

## 4. 约定与约束

- **样式组织**：所有业务样式集中在单一 `frontend/src/styles/global.css`，组件内不使用 scoped CSS 或 CSS Modules。
- **颜色与尺寸来源**：应优先使用 `:root` 下的 `var(--*)` 设计令牌，而非硬编码十六进制值；令牌覆盖了色彩、字号、间距、圆角、阴影、Z-index。
- **Element Plus 集成**：Element Plus 在 `main.js` 中以 `{ locale: zhCn }` 全局注册，中文文案自动生效；图标通过 `src/plugins/element-icons.js` 中的 `registerIcons` 批量注册。
- **构建产物**：Vite 生产构建后，每个路由/组件生成独立的 CSS 文件（见 `dist/assets/*.css`，文件名含 hash），说明样式随路由/组件懒加载分割。
- **无原子 CSS / 预处理器**：仓库未安装也未使用 Tailwind、PostCSS、SCSS/Less，全部为原生 CSS。
- **Electron 打包**：`package.json` 的 `build.files` 仅打包 `dist/**/*`、`electron/**/*.cjs`、`package.json`，以及 `extraResources` 中的 `../backend`，样式最终随 `dist/` 分发。

## 5. 适用性判断

本分类完全适用：项目拥有完整的 UI 风格体系（Element Plus 组件库 + 自定义 CSS 设计令牌 + 全局主题覆盖），是典型的 Vue + Element Plus 后台管理风格方案。