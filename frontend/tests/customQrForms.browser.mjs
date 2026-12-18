import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright'
import { createServer } from 'vite'

const VERSION = (await readFile(new URL('../../VERSION', import.meta.url), 'utf-8')).trim()

const server = await createServer({ root: fileURLToPath(new URL('../', import.meta.url)), server: { host: '127.0.0.1', port: 5287, strictPort: true, hmr: false } })
await server.listen()
const origin = 'http://127.0.0.1:5287'
const publicPath = '/api/public/custom-form'
const pathInStaging = `/staging${publicPath}`
const token = 'A'.repeat(43)
const browser = await chromium.launch({ headless: true, ...(process.platform === 'win32' ? { channel: 'msedge' } : {}) })
const field = { id: 'topic', label: '<script>合成事项</script>', type: 'text', required: true, help: '公开说明', options: [] }

try {
  const asset = name => readFile(new URL(`../../backend/assets/custom_qr_form/${name}`, import.meta.url))
  const phone = await browser.newPage({ viewport: { width: 390, height: 844 }, colorScheme: 'dark' })
  const publicErrors = []
  phone.on('pageerror', error => publicErrors.push(error.message))
  let version = 1
  let submitted = 0
  let photoFlow = false
  const photoSchema = { title: '合成门牌照片收集', description: '', completion_message: '门牌照片已提交', fields: [
    { id: 'confirm', label: '是否采集', type: 'single', options: ['采集', '跳过'], required: true },
    { id: 'address', label: '选择小区', type: 'cascade', required: true, groups: [{ label: '示例小区', options: ['示例房号'] }] },
    { id: 'photo', label: '拍摄门牌', type: 'photo', required: true, show_when: { field_id: 'confirm', equals: '采集' } },
  ] }
  const syntheticPng = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQImWNgYGBgAAAABQABh6FO1AAAAABJRU5ErkJggg==', 'base64')
  await phone.route(`**${pathInStaging}**`, async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname.slice(pathInStaging.length)
    const files = { '': ['index.html', 'text/html'], '/form.js': ['form.js', 'text/javascript'], '/style.css': ['style.css', 'text/css'] }
    if (path in files) {
      const [name, contentType] = files[path]
      return route.fulfill({ contentType: `${contentType}; charset=utf-8`, body: await asset(name) })
    }
    assert.equal(request.headers().cookie, undefined)
    assert(!request.url().includes(token))
    if (photoFlow && path === '/submit') {
      assert.match(request.headers()['content-type'], /multipart\/form-data/)
      const body = request.postDataBuffer()
      assert(body.includes(syntheticPng), 'brief multipart payload should contain the selected photo bytes')
      const text = body.toString('utf8')
      const payload = JSON.parse(text.match(/name="payload"\r\n\r\n(\{[^\r]+\})/)[1])
      assert.deepEqual(payload.answers, { confirm: '采集', address: ['示例小区', '示例房号'] })
      assert.equal(payload.token, token)
      submitted++
      return route.fulfill({ json: { accepted: true } })
    }
    const payload = request.postDataJSON()
    assert.equal(payload.token, token)
    if (path === '/schema') return route.fulfill({ json: { version, schema: photoFlow ? photoSchema : { title: '扫码测试', description: '', fields: [field] } } })
    if (path === '/submit') {
      if (!payload.answers.topic) return route.fulfill({ status: 422, json: { detail: { fields: { topic: 'required' } } } })
      if (payload.version !== version) return route.fulfill({ status: 409, json: { detail: 'form_version_changed' } })
      assert.equal(payload.answers.topic, '带到新版的输入')
      assert.match(payload.submission_key, /^[a-f0-9]{32}$/)
      submitted++
      return route.fulfill({ json: { accepted: true } })
    }
    throw Error(`Unexpected public path ${path}`)
  })
  await phone.goto(`${origin}${pathInStaging}#${token}`)
  await phone.getByRole('heading', { name: '扫码测试' }).waitFor()
  assert.equal(await phone.locator('#fields script').count(), 0)
  await phone.getByRole('button', { name: '提交', exact: true }).click()
  await phone.getByText('请填写本项').waitFor()
  await phone.getByRole('textbox', { name: /合成事项/ }).fill('带到新版的输入')
  version = 2
  await phone.getByRole('button', { name: '提交', exact: true }).click()
  await phone.getByRole('button', { name: '重新加载表单' }).click()
  assert.equal(await phone.getByRole('textbox', { name: /合成事项/ }).inputValue(), '带到新版的输入')
  await phone.getByRole('button', { name: '提交', exact: true }).click()
  await phone.getByText('提交成功，感谢填报。').waitFor()
  assert.equal(submitted, 1)
  photoFlow = true
  await phone.reload()
  await phone.getByRole('heading', { name: photoSchema.title }).waitFor()
  const photo = phone.getByLabel('拍摄门牌')
  assert.equal(await photo.isVisible(), false)
  await phone.getByLabel('是否采集').selectOption('采集')
  await phone.locator('#field-input-address').selectOption('示例小区')
  await phone.getByLabel('选择小区第二级').selectOption('示例房号')
  await photo.setInputFiles({ name: 'synthetic.png', mimeType: 'image/png', buffer: syntheticPng })
  await phone.getByLabel('是否采集').selectOption('跳过')
  assert.equal(await photo.isEnabled(), false)
  await phone.getByLabel('是否采集').selectOption('采集')
  await phone.getByRole('button', { name: '提交', exact: true }).click()
  await phone.getByText('门牌照片已提交').waitFor()
  assert.equal(submitted, 2)
  assert.deepEqual(publicErrors, [])
  await phone.close()

  const admin = await browser.newPage({ viewport: { width: 1280, height: 720 } })
  const errors = []
  admin.on('pageerror', error => errors.push(error.stack || error.message))
  const auth = { id: 1, username: 'test-admin', role: 'admin', permissions: ['venue.view', 'venue.manage'], available_modules: ['community_police'], display_name: '合成管理员' }
  let draft
  let isPublished = false
  await admin.route(`${origin}/api/**`, async route => {
    const url = new URL(route.request().url())
    const send = json => route.fulfill({ json })
    const path = url.pathname
    if (path === '/api/app/bootstrap') return send({ environment: 'production', timezone: 'Asia/Shanghai', server_version: VERSION })
    if (path === '/api/auth/me') return send({ user: auth })
    if (path === '/api/custom-qr-forms' && route.request().method() === 'POST') {
      draft = route.request().postDataJSON()
      return send({ id: 1, revision: 1, enabled: false, draft })
    }
    if (path === '/api/custom-qr-forms') return send({ total: draft ? 1 : 0, data: draft ? [{ id: 1, title: draft.title, revision: isPublished ? 2 : 1, enabled: isPublished, published_version: isPublished ? 1 : null }] : [] })
    if (path === '/api/custom-qr-forms/1/publish') {
      assert.deepEqual(route.request().postDataJSON(), { revision: 1 })
      isPublished = true
      return send({ published_version: 1, revision: 2 })
    }
    if (path === '/api/custom-qr-forms/1/qrcode') return send({ url: `${origin}${pathInStaging}#${token}`, image_url: '/api/custom-qr-forms/1/qrcode?format=png' })
    if (path === '/api/venue-cloud/status') return send({ enabled: false })
    if (path === '/api/public-forms/drinking-report') return send({ exists: false })
    if (path === '/api/admin/task-queue') return send({ items: [], active_count: 0, unavailable_sources: [], refresh_after_seconds: 60 })
    return send({ data: [], notifications: [], users: [], total: 0 })
  })
  await admin.addInitScript(version => localStorage.setItem('binhu.version-updated.acknowledged', version), VERSION)
  await admin.goto(`${origin}/qr-codes`)
  try { await admin.getByRole('button', { name: '新建二维码' }).click({ timeout: 15000 }) }
  catch (error) { throw Error(`${admin.url()} ${await admin.locator('body').innerText()} ${errors.join('; ')}`, { cause: error }) }
  await admin.getByRole('button', { name: '进入工作台' }).click()
  await admin.getByLabel('表单标题').fill('合成可配置表单')
  await admin.getByRole('button', { name: /单行文本/ }).click()
  await admin.getByLabel('字段名称').fill('文本项')
  await admin.getByRole('button', { name: /多\s*选/ }).click()
  await admin.getByLabel('字段名称').fill('分类项')
  await admin.getByPlaceholder('每行一个选项').fill('甲\n乙')
  await admin.getByRole('checkbox', { name: '必填' }).check()
  await admin.getByRole('button', { name: '上移第 2 项' }).click()
  for (const [width, height] of [[390, 844], [1024, 640], [1280, 960], [1680, 1050], [1920, 1080]]) {
    await admin.setViewportSize({ width, height })
    assert(await admin.getByRole('button', { name: '保存草稿' }).isVisible())
    assert(await admin.locator('.qr-workbench').evaluate(element => element.scrollWidth <= element.clientWidth + 1))
  }
  await admin.getByRole('button', { name: '手机预览' }).click()
  await admin.getByRole('checkbox', { name: '甲' }).waitFor()
  await admin.getByRole('dialog', { name: '手机预览' }).getByRole('button', { name: /close/i }).click()
  await admin.getByRole('button', { name: '完成页预览' }).click()
  await admin.getByRole('dialog', { name: '完成页预览' }).getByText('提交成功').waitFor()
  await admin.getByRole('dialog', { name: '完成页预览' }).getByRole('button', { name: /close/i }).click()
  await admin.getByRole('button', { name: '保存草稿' }).click()
  await admin.getByText('合成可配置表单', { exact: true }).waitFor()
  assert.deepEqual(draft.fields.map(({ label, required, options }) => ({ label, required, options })), [
    { label: '分类项', required: true, options: ['甲', '乙'] },
    { label: '文本项', required: false, options: [] },
  ])
  await admin.getByRole('button', { name: /^管\s*理$/ }).click()
  await admin.getByRole('menuitem', { name: '发布', exact: true }).click()
  await admin.getByRole('dialog', { name: '发布当前草稿？' }).getByRole('button', { name: /^发\s*布$/ }).click()
  await admin.getByRole('button', { name: '二维码', exact: true }).waitFor()
  for (const [width, height] of [[1024, 640], [1280, 960], [1680, 1050], [1920, 1080], [390, 844]]) {
    await admin.setViewportSize({ width, height })
    assert(await admin.getByRole('button', { name: /^管\s*理$/ }).isVisible())
    assert(await admin.getByText('合成可配置表单', { exact: true }).isVisible())
  }
  assert.deepEqual(errors, [])
  await admin.close()
  const scan = await browser.newPage({ viewport: { width: 390, height: 844 } })
  const scanErrors = []
  scan.on('pageerror', error => scanErrors.push(error.stack || error.message))
  scan.on('console', entry => { if (entry.type() === 'error') scanErrors.push(entry.text()) })
  const qr = '1'.repeat(32)
  let loggedIn = false
  let formVersion = 45
  let startRequests = 0
  await scan.addInitScript(version => localStorage.setItem('binhu.version-updated.acknowledged', version), VERSION)
  await scan.route(`${origin}/api/**`, route => { throw Error(`Staging scan tried the production API: ${route.request().url()}`) })
  await scan.route(`${origin}/staging/api/**`, async route => {
    const path = new URL(route.request().url()).pathname.slice('/staging/api'.length)
    const send = json => route.fulfill({ json })
    if (path === '/app/bootstrap') return send({ environment: 'staging', timezone: 'Asia/Shanghai', server_version: VERSION })
    if (path === '/auth/me') return loggedIn ? send({ user: { ...auth, permissions: ['workflow.ticket.create'], available_modules: ['workflow'] } }) : route.fulfill({ status: 401, json: { detail: 'unauthenticated' } })
    if (path === '/auth/login') { loggedIn = true; return send({ ok: true }) }
    if (path === '/admin/task-queue') return send({ items: [], active_count: 0, unavailable_sources: [], refresh_after_seconds: 60 })
    if (path === `/processes/qr/${qr}`) return send({ id: 7, name: '合成工单', version: 12, current_version_id: 12, form_version_id: formVersion, form_definition_id: 4,
      form_schema: { fields: [{ key: 'subject', type: 'text', label: '资料说明', required: true }, ...(formVersion === 46 ? [{ key: 'added', type: 'text', label: '新字段' }] : [])] }, versions: [{ id: 12, status: 'published' }] })
    if (path === '/processes/versions/12/defaults') return send({ form_data: {} })
    if (path === `/processes/qr/${qr}/instances`) {
      startRequests++
      const payload = route.request().postDataJSON()
      if (payload.form_version_id !== formVersion) return route.fulfill({ status: 409, json: { detail: 'process_version_changed' } })
      assert.equal(payload.title, '合成标题')
      assert.equal(payload.form_data.subject, '留存资料')
      return send({ id: 1 })
    }
    return send({ data: [], notifications: [] })
  })
  await scan.goto(`${origin}/staging/workflow/scan?qr=${qr}`)
  await scan.waitForURL(`**/staging/login?workflow_qr=${qr}`)
  await scan.getByPlaceholder('请输入用户名').fill('synthetic@staging')
  await scan.getByPlaceholder('请输入密码').fill('local-fixture-only')
  await scan.getByRole('button', { name: /^登\s*录$/ }).click()
  await scan.waitForURL(`**/staging/workflow/scan?qr=${qr}`)
  try { await scan.getByRole('dialog', { name: '发起：合成工单' }).waitFor({ timeout: 8000 }) }
  catch (error) { throw Error(`${scan.url()} ${await scan.locator('body').innerText()} ${scanErrors.join(' | ')}`, { cause: error }) }
  assert.equal(startRequests, 0, '扫描和登录不能创建工单')
  await scan.getByLabel('标题').fill('合成标题')
  await scan.getByLabel('资料说明').fill('留存资料')
  formVersion = 46
  await scan.getByRole('button', { name: /^提\s*交$/ }).click()
  await scan.getByText('流程或表单已更新，已保留可沿用的内容。请核对后重新提交。').waitFor()
  assert.equal(startRequests, 1, '版本变更后必须由用户重新点击提交')
  assert.equal(await scan.getByLabel('资料说明').inputValue(), '留存资料')
  await scan.getByRole('button', { name: /^提\s*交$/ }).click()
  await scan.getByText('工单已发起', { exact: true }).waitFor()
  assert.equal(startRequests, 2)
  console.log('PASS: public mobile cascade/photo and form version retry; admin edit, reorder, preview, publish, responsive list; Staging scan login and version review')
} finally {
  await browser.close()
  await server.close()
}
