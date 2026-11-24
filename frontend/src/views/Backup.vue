<template>
  <div class="backup-page">
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span class="page-title">数据热备份</span>
          <el-button type="primary" :loading="backupLoading" @click="doBackup">
            <el-icon><FolderChecked /></el-icon>
            一键备份
          </el-button>
        </div>
      </template>

      <el-alert
        v-if="lastResult"
        :title="lastResult.message"
        :type="lastResult.status === 'ok' ? 'success' : 'error'"
        show-icon
        closable
        style="margin-bottom: 16px;"
      />

      <el-alert
        title="建议每周备份一次，备份文件保存在项目根目录的 hot_backup/ 文件夹中，与数据目录隔离防止误删。"
        type="info"
        :closable="false"
        style="margin-bottom: 20px;"
      />

      <el-table :data="backups" stripe v-loading="listLoading">
        <template #empty>
          <!-- 读取失败不得显示「暂无备份」：失败与确实没有数据是两件事 -->
          <el-empty v-if="backupsResource.status.value === 'error'" data-testid="backups-error"
                    description="备份列表读取失败，不能当作没有备份">
            <el-button size="small" @click="loadBackups">重新加载</el-button>
          </el-empty>
          <el-empty v-else-if="backupsResource.status.value === 'loading'" description="取数中…" />
          <el-empty v-else description="暂无备份" />
        </template>
        <el-table-column label="备份文件" prop="filename" min-width="180" />
        <el-table-column label="大小" min-width="120">
          <template #default="{ row }">
            {{ row.size_kb >= 1024 ? (row.size_kb / 1024).toFixed(1) + ' MB' : row.size_kb + ' KB' }}
          </template>
        </el-table-column>
        <el-table-column label="备份时间" min-width="180">
          <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="120" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="downloadBackup(row.filename)">
              下载
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import backupApi from '../api/backup'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { httpReadResource } from '../composables/readAdapters'
import { decodeList } from '../composables/readResource'
import { useAccountStore } from '../stores/account'
import { formatDateTime } from '../utils/format'
import { handleError } from '../api/index'

const backupLoading = ref(false)
const lastResult = ref(null)
const accountStore = useAccountStore()

// 备份列表：后端 GET /api/backup/list 直接返回数组。读取走取数资源，
// 失败时不再把空数组配「暂无备份」渲染给用户。
const backupsResource = httpReadResource({
  request: () => backupApi.listBackups(),
  decode: (raw) => decodeList(raw, { label: '备份列表' }),
  isEmpty: (rows) => rows.length === 0,
  key: () => accountStore.currentAccountId,
  label: '备份列表',
})
const backups = computed(() => (backupsResource.status.value === 'success' ? backupsResource.data.value : []))
const listLoading = computed(() => backupsResource.status.value === 'loading')

const loadBackups = async () => {
  await backupsResource.reload()
  if (backupsResource.status.value === 'error') {
    handleError(backupsResource.error.value, { defaultMsg: '获取备份列表失败，请检查网络连接', feedback: 'silent' })
  }
}

const doBackup = async () => {
  backupLoading.value = true
  lastResult.value = null
  try {
    const data = await backupApi.hotBackup()
    lastResult.value = data
    await loadBackups()
  } catch (e) {
    lastResult.value = {
      status: 'error',
      message: e.response?.data?.detail || '热备份失败'
    }
  } finally {
    backupLoading.value = false
  }
}

const downloadBackup = (filename) => {
  const url = backupApi.getBackupDownloadUrl(filename)
  window.open(url, '_blank')
}

useAccountAwareData(loadBackups)
</script>

<style scoped>
.backup-page {
  max-width: 800px;
}
</style>