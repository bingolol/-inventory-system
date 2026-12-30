<template>
  <div class="backup-page">
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span class="page-title">数据热备份</span>
          <el-button type="primary" :loading="backupLoading" :disabled="!authStore.isAdmin" @click="doBackup">
            <el-icon><FolderChecked /></el-icon>
            一键备份
          </el-button>
        </div>
      </template>

      <el-alert
        v-if="lastResult"
        :title="lastResult.message"
        :type="lastResult.status === 'ok' ? 'success' : lastResult.status === 'pending' ? 'warning' : 'error'"
        show-icon
        closable
        style="margin-bottom: 16px;"
      />

      <el-alert
        title="备份包含此工作区所有账本和可备份资料，不仅是当前账本。请定期下载并保存在独立位置。仅工作区管理员可以备份及下载。"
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
            <el-button link type="primary" :disabled="!authStore.isAdmin || Boolean(downloadLoading)" :loading="downloadLoading===row.filename" @click="downloadBackup(row.filename)">
              下载
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>
  </div>
</template>

<script setup>
import { computed, ref, watch, onUnmounted } from 'vue'
import backupApi, {validBackupFilename} from '../api/backup'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { httpReadResource } from '../composables/readAdapters'
import { decodeList } from '../composables/readResource'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'
import { formatDateTime } from '../utils/format'
import { handleError } from '../api/index'

const backupLoading = ref(false)
const lastResult = ref(null)
const accountStore = useAccountStore()
const authStore=useAuthStore()
const downloadLoading=ref('')
let alive=true
const key=()=>JSON.stringify([accountStore.instanceId,authStore.sessionRevision,authStore.username,authStore.isAdmin,accountStore.selectionRevision])
function capture(){return {key:key(),headers:{_boundInstanceId:accountStore.instanceId,_boundAuthSession:authStore.sessionRevision}}}
const same=scope=>alive&&scope.key===key()&&authStore.isAdmin
watch(key,()=>{lastResult.value=null;downloadLoading.value=''})
onUnmounted(()=>{alive=false})


// 备份列表：后端 GET /api/backup/list 直接返回数组。读取走取数资源，
// 失败时不再把空数组配「暂无备份」渲染给用户。
const backupsResource = httpReadResource({
  request: () => backupApi.listBackups(capture().headers),
  decode: (raw) => decodeList(raw, { label: '备份列表' }),
  isEmpty: (rows) => rows.length === 0,
  key,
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
  if(backupLoading.value||!authStore.isAdmin)return
  const scope=capture()
  backupLoading.value=true;lastResult.value=null
  try {
    const data=await backupApi.hotBackup(scope.headers)
    if(!same(scope))return
    await loadBackups()
    if(!same(scope))return
    lastResult.value=data?.status==='ok'&&validBackupFilename(data.backup_file)
      &&backupsResource.status.value==='success'&&backups.value.some(row=>row.filename===data.backup_file)
      ?data:{status:'pending',message:'备份请求已返回，归档尚未核实。请刷新确认实际备份文件，不要立即重复备份。'}
  }catch(e){
    if(!same(scope))return
    lastResult.value={status:'pending',message:e?.response?.data?.error?.message||'备份结果尚未核实，请重新读取列表确认。'}
    await loadBackups()
  }finally{if(alive)backupLoading.value=false}
}

const downloadBackup=async filename=>{
  if(!authStore.isAdmin||downloadLoading.value||!validBackupFilename(filename)||!backups.value.some(row=>row.filename===filename))return
  const scope=capture()
  downloadLoading.value=filename;lastResult.value=null
  try{
    const blob=await backupApi.downloadBackupFile(filename,scope.headers)
    if(!same(scope))return
    if(!(blob instanceof Blob)||!['application/zip','application/x-zip-compressed','application/octet-stream'].includes(blob.type))throw new Error('返回内容不是合法ZIP归档')
    const bytes=new Uint8Array(await blob.slice(0,4).arrayBuffer())
    if(!same(scope))return
    if(bytes.length<4||bytes[0]!==80||bytes[1]!==75||bytes[2]!==3||bytes[3]!==4)throw new Error('返回内容不是合法ZIP归档')
    const url=URL.createObjectURL(blob)
    const link=document.createElement('a');link.href=url;link.download=filename
    try{document.body.appendChild(link);link.click()}finally{link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000)}
    lastResult.value={status:'ok',message:'已提交 ZIP 下载，请检查保存的文件。'}
  }catch(e){
    if(same(scope))lastResult.value={status:'error',message:e?.response?.data?.error?.message||e.message||'下载失败，请重新核实备份文件。'}
  }finally{if(same(scope))downloadLoading.value=''}
}

useAccountAwareData(loadBackups)
</script>

<style scoped>
.backup-page {
  max-width: 800px;
}
</style>