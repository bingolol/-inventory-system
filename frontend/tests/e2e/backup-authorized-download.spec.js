import {test,expect} from '@playwright/test'
import {loadIsolatedRuntime} from '../support/isolated-runtime'
import {join} from 'node:path'
import {readFileSync} from 'node:fs'
const runtime=loadIsolatedRuntime()
test('管理员经实际网页下载原热备ZIP，单次请求保留原件',async({page})=>{
  await page.goto('/admin?tab=backup')
  const button=page.getByRole('button',{name:'一键备份',exact:false})
  await expect(button).toBeVisible()
  const posted=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/backup/hot'&&r.request().method()==='POST')
  await button.click()
  const result=await posted
  expect(result.ok(),await result.text()).toBe(true)
  const saved=await result.json()
  const row=page.getByRole('row').filter({hasText:saved.backup_file})
  await expect(row).toBeVisible()
  let archiveRequests=0
  page.on('request',req=>{if(new URL(req.url()).pathname==='/api/backup/download/'+saved.backup_file)archiveRequests++})
  const downloadPromise=page.waitForEvent('download')
  await row.getByRole('button',{name:'下载',exact:true}).click()
  const download=await downloadPromise
  expect(download.suggestedFilename()).toBe(saved.backup_file)
  const output=join(runtime.output_dir,'authorized-backup-verification.zip')
  await download.saveAs(output)
  const bytes=readFileSync(output)
  expect(bytes.subarray(0,4).toString('hex')).toBe('504b0304')
  expect(archiveRequests).toBe(1)
  const token=await page.evaluate(()=>localStorage.getItem('auth_access_token'))
  const archiveResponse=await page.request.get(runtime.backend_url+'/api/backup/download/'+saved.backup_file,{
    headers:{Authorization:'Bearer '+token,'X-Instance-ID':runtime.identity.instance_id}
  })
  expect(archiveResponse.ok()).toBe(true)
  expect(bytes.equals(await archiveResponse.body())).toBe(true)
  await expect(page.getByText('已提交 ZIP 下载，请检查保存的文件。')).toBeVisible()
  await page.screenshot({path:join(runtime.output_dir,'authorized-backup-verification.png')})
  // 使用真实普通成员且已解除必须改密状态，拒绝必须来自管理员闸，不能靠未登录/改密假绿。
  const admin={'X-Instance-ID':runtime.identity.instance_id,Authorization:'Bearer '+token}
  const created=await page.request.post(runtime.backend_url+'/api/auth/users',{headers:admin,
    data:{username:'合成备份成员-'+Date.now(),password:'FixtureOnly1234'}})
  expect(created.status()).toBe(200)
  const user=(await created.json()).username
  const login=async password=>page.request.post(runtime.backend_url+'/api/auth/login',{
    headers:{'X-Instance-ID':runtime.identity.instance_id},data:{username:user,password}})
  const authenticated=await login('FixtureOnly1234');expect(authenticated.status()).toBe(200)
  const changed=await page.request.post(runtime.backend_url+'/api/auth/change-password',{
    headers:{'X-Instance-ID':runtime.identity.instance_id,Authorization:'Bearer '+(await authenticated.json()).access_token},
    data:{old_password:'FixtureOnly1234',new_password:'FixtureOnly5678'}})
  expect(changed.status()).toBe(200)
  const clean=await login('FixtureOnly5678');expect(clean.status()).toBe(200)
  const headers={'X-Instance-ID':runtime.identity.instance_id,Authorization:'Bearer '+(await clean.json()).access_token}
  for(const path of ['/api/backup/list','/api/backup/download/'+saved.backup_file]){
    const denied=await page.request.get(runtime.backend_url+path,{headers})
    expect(denied.status()).toBe(403)
    expect((await denied.json()).error.code).toBe('ADMIN_REQUIRED')
  }

})
