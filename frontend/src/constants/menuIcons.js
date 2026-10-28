// 菜单图标渲染映射：菜单配置里的 icon 名 → Element Plus 图标组件。
// 显式列出而不是整库导入，保住 tree-shaking；菜单配置新增图标名时在这里补一行，
// 单测（menuConfig.test.js）会双向校验"配置图标 ⊆ 本映射 ⊆ 图标库"。
import { DataAnalysis, Files, User, Box, Sell, FolderChecked, DocumentChecked, Money, Wallet, DataBoard, Ticket, OfficeBuilding, Connection, Document, TrendCharts, Calendar, EditPen, Reading } from '@element-plus/icons-vue'

export const menuIcons = {
  DataAnalysis, Files, User, Box, Sell, FolderChecked, DocumentChecked,
  Money, Wallet, DataBoard, Ticket, OfficeBuilding, Connection,
  Document, TrendCharts, Calendar, EditPen, Reading,
}
