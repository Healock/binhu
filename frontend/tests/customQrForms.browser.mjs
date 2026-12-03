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
    const payload = request.postDataJSON()
    assert.equal(payload.token, token)
    if (path === '/schema') return route.fulfill({ json: { version, schema: { title: '扫码测试', description: '', fields: [field] } } })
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
  try { await admin.getByRole('tab', { name: '自定义表单码' }).click({ timeout: 15000 }) }
  catch (error) { throw Error(`${admin.url()} ${await admin.locator('body').innerText()} ${errors.join('; ')}`, { cause: error }) }
  await admin.getByRole('button', { name: '新建表单' }).click()
  await admin.getByRole('button', { name: '草稿与发布说明' }).focus()
  await admin.getByRole('tooltip').getByText('发布后扫码用户才会看到修改。只收集业务必需的信息。').waitFor()
  await admin.getByLabel('表单标题').fill('合成可配置表单')
  await admin.getByRole('button', { name: '添加字段' }).click()
  await admin.getByLabel('字段名称').fill('文本项')
  await admin.getByRole('button', { name: '添加字段' }).click()
  await admin.getByLabel('字段名称').nth(1).fill('分类项')
  await admin.getByLabel('字段类型').nth(1).click()
  await admin.getByText('多选', { exact: true }).click()
  await admin.getByPlaceholder('每行输入一个选项').fill('甲\n乙')
  await admin.getByRole('switch', { name: '字段 2 必填' }).click()
  await admin.getByRole('button', { name: '上移字段 2' }).click()
  for (const [width, height] of [[1024, 640], [390, 844]]) {
    await admin.setViewportSize({ width, height })
    const save = await admin.getByRole('button', { name: '保存草稿' }).boundingBox()
    const editor = await admin.getByRole('dialog', { name: '新建自定义表单' }).boundingBox()
    assert(save && editor && editor.y >= 0 && save.y + save.height <= height, '编辑器操作区应留在当前视口')
  }
  await admin.setViewportSize({ width: 1280, height: 720 })
  await admin.getByRole('button', { name: '预览草稿' }).click()
  await admin.getByRole('checkbox', { name: '甲' }).waitFor()
  await admin.getByRole('dialog', { name: '扫码页面预览' }).getByRole('button', { name: /close/i }).click()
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
  console.log('PASS: public mobile fill/version retry; admin edit, reorder, preview, publish, responsive list')
} finally {
  await browser.close()
  await server.close()
}
