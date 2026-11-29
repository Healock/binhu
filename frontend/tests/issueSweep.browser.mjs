import assert from 'node:assert/strict'
import { chromium } from 'playwright'
import { createServer } from 'vite'

const server = await createServer({ server: { host: '127.0.0.1', port: 0, hmr: false } })
await server.listen()
const origin = `http://127.0.0.1:${server.httpServer.address().port}`
let browser
try {
  browser = await chromium.launch({ headless: true, ...(process.platform === 'win32' ? { channel: 'msedge' } : {}) })
  for (const [width, height, scale, dark] of [[1024,640,1,false], [1280,720,1,true], [1280,960,1,false], [1680,1050,1,true], [1920,1080,1.25,false], [390,844,1,true]]) {
    const context = await browser.newContext({ viewport: { width, height }, deviceScaleFactor: scale })
    const page = await context.newPage()
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    page.setDefaultTimeout(12000)
    const longName = '合成社区长名称'.repeat(12) + 'SyntheticCommunity'.repeat(7)
    let failCommunities = true
    let failPersonnel = true
    await context.addInitScript(() => sessionStorage.setItem('binhu_api_environment', 'staging'))
    await context.route('**/*', route => {
      const url = new URL(route.request().url())
      if (url.origin !== origin) return route.abort()
      if (!/^\/(?:staging\/)?api\//.test(url.pathname)) return route.continue()
      const path = url.pathname.replace(/^\/staging/, '')
      const send = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
      if (path === '/api/app/bootstrap') return send({ environment: 'staging', environment_label: 'Staging 预发布环境', timezone: 'Asia/Shanghai', server_version: '0.32.9', load_test_run_id: 'synthetic-browser-layout-check-000001' })
      if (path === '/api/auth/me') return send({ user: { id: 1, username: 'synthetic@staging', display_name: '合成管理员', role: 'super_admin', permission_groups: [], permissions: ['community.view', 'personnel.basic.view'], theme_mode: dark ? 'dark' : 'light' } })
      if (path === '/api/grid-members/communities') return failCommunities ? send({}, 500) : send({ data: [{ id: 1, name: longName, is_active: true, grid_count: 0, aliases: [] }] })
      if (path === '/api/grid-members' && url.searchParams.get('category') === 'flow_work') return failPersonnel ? send({}, 500) : send({ data: [], total: 0 })
      if (path.endsWith('/stream')) return route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': synthetic\n\n' })
      return send({ data: [], items: [], total: 0, unread_count: 0, active_count: 0, queued_count: 0, running_count: 0, attention_count: 0, unavailable_sources: [] })
    })
    await page.goto(`${origin}/communities`)
    await page.getByText('社区列表加载失败，请稍后重试').waitFor()
    assert.equal(await page.getByText('当前 0 个社区').count(), 0)
    failCommunities = false
    await page.getByRole('button', { name: /^重\s*试$/ }).click()
    const name = page.locator('.community-name-cell:visible')
    await name.waitFor()
    assert.equal(await name.textContent(), longName)
    const banner = await page.locator('.shadow-environment-banner').boundingBox()
    const presence = await page.locator('.online-presence-indicator').boundingBox()
    assert.ok(banner && presence && presence.y >= banner.y + banner.height, JSON.stringify({ width, banner, presence }))
    const fits = await name.evaluate(cell => cell.scrollWidth <= cell.clientWidth + 1)
    assert.ok(fits, `community name overflows at ${width}`)
    const contrast = await page.locator('.ant-tag-success:visible').first().evaluate(tag => {
      const style = getComputedStyle(tag)
      const luminance = color => {
        const channels = color.match(/[0-9.]+/g).slice(0, 3).map(value => Number(value) / 255)
        return channels.map(value => value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4)
          .reduce((sum, value, index) => sum + value * [0.2126, 0.7152, 0.0722][index], 0)
      }
      const levels = [luminance(style.color), luminance(style.backgroundColor)]
      return (Math.max(...levels) + 0.05) / (Math.min(...levels) + 0.05)
    })
    assert.ok(contrast >= 4.5, `success tag contrast is ${contrast.toFixed(2)} at ${width}`)
    await page.goto(`${origin}/grid-members`)
    await page.getByText('人员列表加载失败，请稍后重试').waitFor()
    await page.getByText('列表未完整加载').waitFor()
    failPersonnel = false
    await page.getByRole('button', { name: /^重\s*试$/ }).click()
    await page.getByText('共 0 人', { exact: true }).first().waitFor()
    assert.ok(!errors.length, errors.join('\n'))
    await context.close()
    console.log(`${width}×${height} @${scale} ${dark ? 'dark' : 'light'}: list recovery, banner and long community name passed`)
  }
} finally {
  await browser?.close()
  await server.close()
}
