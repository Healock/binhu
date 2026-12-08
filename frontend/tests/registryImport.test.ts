import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { registryVisitText } from '../src/utils/registryVisit.ts'

test('户号表导入只选择一份标准文件并直接读取表内字段', () => {
  const page = readFileSync(new URL('../src/pages/RegistryManagement.tsx', import.meta.url), 'utf8')
  const component = readFileSync(new URL('../src/components/HouseholdImportFiles.tsx', import.meta.url), 'utf8')
  const client = readFileSync(new URL('../src/api/client.ts', import.meta.url), 'utf8')
  assert.doesNotMatch(component, /multiple/)
  assert.match(component, /file: File \| null/)
  assert.match(component, /选择标准户号表/)
  assert.match(client, /form.append\('file', file\)/)
  assert.match(client, /\/registry\/imports\/households\/preview/)
  assert.doesNotMatch(client, /file_options/)
  assert.doesNotMatch(client, /households\/files\/preview/)
  assert.match(page, /setImportFile\(file\); setImportPreview\(null\)/)
  assert.match(page, /registryApi.previewHouseholdImport\(importFile\)/)
  assert.match(page, /unique_household_count/)
  assert.match(page, /household_status_counts/)
})

test('房屋注销状态独立筛选并与导出保持一致，不再提供启用停用操作', () => {
  const page = readFileSync(new URL('../src/pages/RegistryManagement.tsx', import.meta.url), 'utf8')
  assert.match(page, /title: '注销状态', dataIndex: 'household_status'/)
  assert.match(page, /value: 'cancelled', label: '已注销'/)
  assert.match(page, /value: 'unknown', label: '未知'/)
  assert.equal((page.match(/household_status: householdStatus/g) || []).length, 2)
  assert.doesNotMatch(page, /toggleProperty|setPropertyStatus|房屋已停用|确认启用这套房屋/)
})

test('房屋小区标注先预览后确认，已有人工确认不会默认勾选', () => {
  const source = readFileSync(new URL('../src/components/PropertyAnnotationImport.tsx', import.meta.url), 'utf8')
  assert.match(source, /registryApi\.previewPropertyAnnotations/)
  assert.match(source, /row\.status === 'ready' && !row\.replaces_manual/)
  assert.match(source, /Modal\.confirm/)
  assert.match(source, /registryApi\.applyPropertyAnnotations/)
  assert.match(source, /offset \+= 200/)
  assert.match(source, /setApplyFailed\(true\)/)
})

test('小区标注预览弹窗居中并支持按状态筛选', () => {
  const source = readFileSync(new URL('../src/components/PropertyAnnotationImport.tsx', import.meta.url), 'utf8')
  assert.match(source, /width=\{1100\} centered/)
  assert.match(source, /aria-label="标注状态筛选"/)
  assert.match(source, /待人工复核/)
  assert.match(source, /拒绝应用/)
  assert.match(source, /跳过/)
  assert.match(source, /dataSource=\{visibleItems\}/)
})

test('小区标注导出使用后台任务并在完成后下载，不发送同步导出请求', () => {
  const page = readFileSync(new URL('../src/pages/RegistryManagement.tsx', import.meta.url), 'utf8')
  const client = readFileSync(new URL('../src/api/client.ts', import.meta.url), 'utf8')
  assert.match(client, /small-community-annotations\/export/)
  assert.match(client, /small-community-annotations\/exports\/\$\{encodeURIComponent\(jobId\)\}/)
  assert.match(client, /small-community-annotations\/exports\/\$\{encodeURIComponent\(jobId\)\}\/download/)
  assert.match(page, /小区标注工作簿正在后台生成/)
  assert.match(page, /propertyAnnotationExportStatus\(job\.job_id\)/)
  assert.match(page, /downloadPropertyAnnotationExport\(job\.job_id\)/)
})

test('户号表与确认接口保留长请求超时，告知书改为后台任务', () => {
  const apiSource = readFileSync(
    new URL('../src/api/client.ts', import.meta.url),
    'utf8',
  )

  assert.match(apiSource, /api\.post\('\/registry\/imports\/households\/preview', form, \{[\s\S]*?timeout: 300_000/)
  assert.match(apiSource, /api\.post\(`\/registry\/imports\/households\/\$\{batchId\}\/confirm`, \{ replace_current: true \}, \{[\s\S]*?timeout: 300_000/)
  assert.match(apiSource, /api\.post\(`\/registry\/imports\/certificates\/\$\{batchId\}\/confirm`, \{\}, \{[\s\S]*?timeout: 300_000/)
  assert.match(apiSource, /api\.post\('\/registry\/imports\/certificates\/source-runs', \{\}/)
  assert.match(apiSource, /api\.get\('\/registry\/imports\/certificates\/source-runs\/latest'\)/)
  assert.match(apiSource, /api\.get\(`\/registry\/imports\/certificates\/source-runs\/\$\{runId\}`\)/)
  assert.match(apiSource, /source-runs\/\$\{runId\}\/retry/)
})

test('辖区档案页面显示告知书后台进度并允许断点继续', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/RegistryManagement.tsx', import.meta.url),
    'utf8',
  )

  assert.match(pageSource, /reason\?\.response\?\.status === 413/)
  assert.match(pageSource, /户号表超过服务器当前上传限制/)
  assert.match(pageSource, /已保存至第 \{certificateRun\.current_page\} 页/)
  assert.match(pageSource, /继续读取/)
  assert.match(pageSource, /重新读取/)
  assert.match(pageSource, /可以离开本页面，任务会在服务器继续执行/)
  assert.doesNotMatch(pageSource, /告知书读取超时/)
  assert.match(pageSource, /本次变化/)
  assert.match(pageSource, /读取后责任状态/)
  assert.match(pageSource, /来源未再出现/)
})

test('辖区档案页面导入进度组件保持显式导入', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/RegistryManagement.tsx', import.meta.url),
    'utf8',
  )

  assert.match(pageSource, /Progress, Select, Space, Spin, Tabs, Tag, Upload, message/)
  assert.match(pageSource, /<Progress[\s\S]*certificateRun/)
})

test('房屋档案和问题核查使用正文搜索并提供完整筛选', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/RegistryManagement.tsx', import.meta.url),
    'utf8',
  )
  const apiSource = readFileSync(
    new URL('../src/api/client.ts', import.meta.url),
    'utf8',
  )

  assert.match(apiSource, /api\.post\('\/registry\/properties\/search', params/)
  assert.match(apiSource, /api\.post\('\/registry\/import\/issues\/search', params/)
  assert.match(pageSource, /搜索地址、户号、幢室或住房类型/)
  assert.match(pageSource, /搜索问题编号、地址、户号、来源行或错误值/)
  assert.match(pageSource, /全部社区/)
  assert.match(pageSource, /出租房/)
  assert.match(pageSource, /自购房/)
  assert.match(pageSource, /全部住房类型/)
  assert.match(pageSource, /pagination=\{listPagination\}/)
})

test('现行房屋详情提供可折叠的历史户号沿革', () => {
  const pageSource = readFileSync(new URL('../src/pages/RegistryManagement.tsx', import.meta.url), 'utf8')
  const apiSource = readFileSync(new URL('../src/api/client.ts', import.meta.url), 'utf8')

  assert.match(pageSource, /Collapse/)
  assert.match(pageSource, /detail\.identity\?\.historical_ids/)
  assert.match(pageSource, /历史户号（\$\{detail\.identity\.historical_ids\.length\}）/)
  assert.match(pageSource, /归并时间/)
  assert.match(apiSource, /canonical_id: number/)
  assert.match(apiSource, /historical_ids: Array</)
})

test('房屋详情突出当前档案并将历史户号与中文档案信息分开展示', () => {
  const pageSource = readFileSync(new URL('../src/pages/RegistryManagement.tsx', import.meta.url), 'utf8')
  const propertyDetail = pageSource.slice(
    pageSource.indexOf("detailKind === 'property' && (() => {"),
    pageSource.indexOf("detailKind !== 'property' && <Descriptions"),
  )
  const styles = readFileSync(new URL('../src/index.css', import.meta.url), 'utf8')

  assert.match(propertyDetail, /aria-label="当前房屋档案"/)
  assert.match(propertyDetail, /当前户号/)
  assert.match(propertyDetail, /户号状态待核对/)
  assert.match(propertyDetail, /registry-property-lineage/)
  assert.match(propertyDetail, /历史户号未记录/)
  assert.match(propertyDetail, /归并时间/)
  assert.match(propertyDetail, /label: '所属街道'/)
  assert.match(propertyDetail, /label: '户号资料更新时间'/)
  assert.doesNotMatch(propertyDetail, /Object\.entries\(detail\)/)
  assert.match(styles, /\.registry-property-identity__facts[\s\S]*?grid-template-columns: repeat\(4, minmax\(0, 1fr\)\)/)
  assert.match(styles, /@media \(max-width: 720px\)[\s\S]*?\.registry-property-identity__facts[\s\S]*?grid-template-columns: repeat\(2, minmax\(0, 1fr\)\)/)
})

test('问题数据可按问题编号和来源行直接定位，房屋搜索提示保持原有范围', () => {
  const pageSource = readFileSync(new URL('../src/pages/RegistryManagement.tsx', import.meta.url), 'utf8')
  const issueColumns = pageSource.slice(
    pageSource.indexOf('const issueColumns'),
    pageSource.indexOf('const renderSearchInput'),
  )
  const propertyToolbar = pageSource.slice(
    pageSource.indexOf("const toolbarFilters = tab === 'properties'"),
    pageSource.indexOf(": tab === 'issues'"),
  )

  assert.match(issueColumns, /title: '问题编号', dataIndex: 'id'/)
  assert.match(issueColumns, /title: '来源', width: 280/)
  assert.match(propertyToolbar, /搜索地址、户号、幢室或住房类型/)
  assert.doesNotMatch(propertyToolbar, /搜索问题编号/)
})

test('小区管理支持工地宿舍类型，辖区档案按社区提交筛选', () => {
  const addressPageSource = readFileSync(
    new URL('../src/pages/PoliceAddressManagement.tsx', import.meta.url),
    'utf8',
  )
  const registryPageSource = readFileSync(
    new URL('../src/pages/RegistryManagement.tsx', import.meta.url),
    'utf8',
  )
  const apiSource = readFileSync(
    new URL('../src/api/client.ts', import.meta.url),
    'utf8',
  )

  assert.match(addressPageSource, /construction_dormitory/)
  assert.match(addressPageSource, /工地宿舍/)
  assert.match(apiSource, /address_type: 'community' \| 'apartment' \| 'construction_dormitory' \| 'other'/)
  assert.match(registryPageSource, /全部社区/)
  assert.match(registryPageSource, /community_id: communityId/)
})

test('问题数据核查说明外部修正原因并显示字段和错误值', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/RegistryManagement.tsx', import.meta.url),
    'utf8',
  )

  assert.match(pageSource, /到居住证系统修正问题字段，再导入最新数据/)
  assert.match(pageSource, /问题字段与错误值/)
  assert.match(pageSource, /为什么有问题/)
  assert.match(pageSource, /registry-issue-evidence__value/)
  assert.doesNotMatch(pageSource, /标记已核查/)
  assert.doesNotMatch(pageSource, /reviewImportIssue/)
  assert.doesNotMatch(pageSource, /key: 'imports', label: '数据导入'/)
  assert.match(pageSource, /前往数据上传中心/)
})

test('房屋档案突出显示责任书状态和责任关系', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/RegistryManagement.tsx', import.meta.url),
    'utf8',
  )
  const apiSource = readFileSync(
    new URL('../src/api/client.ts', import.meta.url),
    'utf8',
  )

  assert.match(apiSource, /certificate_status\?: RegistryCertificateStatus/)
  assert.match(pageSource, /全部责任书状态/)
  assert.match(pageSource, /无需上传告知书/)
  const propertyColumns = pageSource.slice(
    pageSource.indexOf('const propertyColumns'),
    pageSource.indexOf('const personColumns'),
  )
  assert.doesNotMatch(propertyColumns, /title: '幢'/)
  assert.doesNotMatch(propertyColumns, /title: '室'/)
  assert.match(pageSource, /registry-certificate-summary--\$\{summary\.certificate_status\}/)
  assert.match(pageSource, /实际出租人未确定/)
  assert.match(pageSource, /责任身份/)
  assert.match(pageSource, /最近来源读取/)
})

test('房屋详情按档案导入权限提供责任告知书图片预览', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/RegistryManagement.tsx', import.meta.url),
    'utf8',
  )
  const apiSource = readFileSync(
    new URL('../src/api/client.ts', import.meta.url),
    'utf8',
  )

  assert.match(apiSource, /registry\/properties\/\$\{propertyId\}\/certificates\/\$\{certificateId\}\/image/)
  assert.match(apiSource, /responseType: 'blob'/)
  assert.match(pageSource, /查看责任告知书/)
  assert.match(pageSource, /来源未提供图片/)
  assert.match(pageSource, /certificateImageLoading/)
  assert.match(pageSource, /URL\.createObjectURL\(blob\)/)
  assert.match(pageSource, /Image src=\{certificatePreview\.url\}/)
})

test('房屋档案展示最近走访并按页读取历史走访和星级', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/RegistryManagement.tsx', import.meta.url),
    'utf8',
  )
  const apiSource = readFileSync(
    new URL('../src/api/client.ts', import.meta.url),
    'utf8',
  )

  assert.match(apiSource, /registry\/properties\/\$\{id\}\/visits/)
  assert.match(apiSource, /latest_visit_date: string \| null/)
  assert.match(pageSource, /title: '最近走访日期'/)
  const propertyColumns = pageSource.slice(
    pageSource.indexOf('const propertyColumns'),
    pageSource.indexOf('const personColumns'),
  )
  assert.doesNotMatch(propertyColumns, /累计 \$\{row\.visit_count\} 次/)
  assert.match(propertyColumns, /title: '星级评定'/)
  assert.match(pageSource, /历史走访与星级评定/)
  assert.match(pageSource, /onChange: nextPage => void loadPropertyVisits\(nextPage\)/)
  assert.match(pageSource, /title: '星级评定'/)
})

test('房屋档案在表头按走访区间和星级类型执行服务端筛选', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/RegistryManagement.tsx', import.meta.url),
    'utf8',
  )
  const apiSource = readFileSync(
    new URL('../src/api/client.ts', import.meta.url),
    'utf8',
  )
  const propertyColumns = pageSource.slice(
    pageSource.indexOf('const propertyColumns'),
    pageSource.indexOf('const personColumns'),
  )
  const propertyToolbar = pageSource.slice(
    pageSource.indexOf("const toolbarFilters = tab === 'properties'"),
    pageSource.indexOf(": tab === 'issues'"),
  )

  assert.match(propertyColumns, /DatePicker\.RangePicker/)
  assert.match(propertyColumns, /mode="multiple"/)
  assert.match(propertyColumns, /filterDropdown/)
  assert.match(pageSource, /visit_start_date: visitDateRange\?\.\[0\]/)
  assert.match(pageSource, /visit_end_date: visitDateRange\?\.\[1\]/)
  assert.match(pageSource, /star_ratings: starRatings/)
  assert.match(apiSource, /visit_start_date\?: string/)
  assert.match(apiSource, /star_ratings\?: string\[\]/)
  assert.doesNotMatch(propertyToolbar, /placeholder="全部社区"/)
  assert.doesNotMatch(propertyToolbar, /全部责任书状态/)
})

test('辖区房屋、人员和机构档案按页面当前条件导出', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/RegistryManagement.tsx', import.meta.url),
    'utf8',
  )
  const apiSource = readFileSync(
    new URL('../src/api/client.ts', import.meta.url),
    'utf8',
  )

  assert.match(apiSource, /api\.post\('\/registry\/properties\/export', params/)
  assert.match(apiSource, /api\.post\('\/registry\/people\/export', payload/)
  assert.match(apiSource, /api\.post\('\/registry\/organizations\/export', params/)
  assert.match(pageSource, /sort: propertySort/)
  assert.match(pageSource, /exportPeople\(\{ name: debouncedKeyword, category_ids: categoryIds \}\)/)
  assert.match(pageSource, /exportOrganizations\(\{ keyword: debouncedKeyword \}\)/)
  assert.match(pageSource, /导出当前结果/)
  assert.match(pageSource, /最近走访/)
})

test('从未走访筛选对列表和导出一致，并清空互斥日期与星级', () => {
  const page = readFileSync(new URL('../src/pages/RegistryManagement.tsx', import.meta.url), 'utf8')
  const api = readFileSync(new URL('../src/api/client.ts', import.meta.url), 'utf8')
  const visitFilter = page.split("title: '最近走访日期'")[1].split("title: '星级评定'")[0]
  const toolbar = page.split('const toolbarFilters =')[1].split('const toolbarNotice')[0]
  assert.match(visitFilter, /aria-label="走访情况"/)
  assert.match(visitFilter, /value: '', label: '全部走访情况'/)
  assert.match(visitFilter, /value: 'never', label: '从未走访'/)
  assert.doesNotMatch(toolbar, /全部走访情况|从未走访|setVisitStatus/)
  assert.match(visitFilter, /filteredValue: visitStatus \|\| visitDateRange/)
  assert.match(visitFilter, /setVisitStatus\(''\)\s*setVisitDateRange\(undefined\)/)
  assert.match(page, /useResponsiveLayout\(layoutRef\)/)
  assert.match(page, /key: 'actions', width: responsiveLayout.isCompact \? 112 : 280/)
  assert.match(page, /value: 'never', label: '从未走访'/)
  assert.match(page, /if \(value === 'never'\) \{\s*setVisitDateRange\(undefined\)\s*setStarRatings\(\[\]\)/)
  assert.equal((page.match(/visit_status: visitStatus/g) || []).length, 2)
  assert.equal((api.match(/visit_status\?: '' \| 'visited' \| 'never'/g) || []).length, 3)
  assert.equal((page.match(/disabled=\{visitStatus === 'never'\}/g) || []).length, 2)
  assert.match(page, /setVisitStatus\(''\)/)
})

test('告知书旧问题可查询已替代历史，未签订不冒充重复冲突', () => {
  const page = readFileSync(new URL('../src/pages/RegistryManagement.tsx', import.meta.url), 'utf8')
  assert.match(page, /value: 'superseded', label: '已被新快照替代'/)
  assert.match(page, /value: 'not_uploaded', label: '未签订'/)
  assert.match(page, /同一套房屋只保留一份当前告知书/)
})

test('房屋档案显示小区匹配状态、待确认数量和人工确认入口', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/RegistryManagement.tsx', import.meta.url),
    'utf8',
  )
  const apiSource = readFileSync(
    new URL('../src/api/client.ts', import.meta.url),
    'utf8',
  )
  const styleSource = readFileSync(
    new URL('../src/index.css', import.meta.url),
    'utf8',
  )

  assert.match(apiSource, /small-community-options/)
  assert.match(apiSource, /small-community-links\/confirm/)
  assert.match(apiSource, /match_status_counts: Record<string, number>/)
  assert.match(pageSource, /按小区筛选/)
  assert.match(pageSource, /按匹配状态筛选/)
  assert.match(pageSource, /待确认 \{/)
  assert.match(pageSource, /房屋所属小区/)
  assert.match(pageSource, /规则匹配只生成建议，确认前不会用于任务分配/)
  assert.match(pageSource, /人工确认小区/)
  assert.match(pageSource, /typeof value !== 'object'/)
  assert.match(styleSource, /registry-small-community-match/)
})

test('房屋档案手机端使用紧凑列表和单一筛选入口', () => {
  const page = readFileSync(new URL('../src/pages/RegistryManagement.tsx', import.meta.url), 'utf8')
  const styles = readFileSync(new URL('../src/index.css', import.meta.url), 'utf8')
  assert.match(page, /registry-mobile-toolbar-filters/)
  assert.match(page, /title="筛选房屋"/)
  assert.match(page, /registry-mobile-property-list/)
  assert.match(page, /onClick=\{\(\) => void openDetail\('property', row\)\}/)
  assert.match(styles, /\.registry-mobile-property-list\s*\{[^}]*display:\s*grid;[^}]*gap:\s*8px/s)
  assert.match(styles, /\.registry-mobile-property-row\s*\{[^}]*width:\s*100%;[^}]*padding:/s)
})

test('小区标注待复核行只允许携带房屋快照人工确认', () => {
  const pageSource = readFileSync(
    new URL('../src/components/PropertyAnnotationImport.tsx', import.meta.url),
    'utf8',
  )
  const apiSource = readFileSync(new URL('../src/api/client.ts', import.meta.url), 'utf8')
  assert.match(pageSource, /row\.status === 'review'/)
  assert.match(pageSource, /manual_confirm_item/)
  assert.match(pageSource, /expected_snapshot: snapshot\.expected_snapshot/)
  assert.match(pageSource, /expected_match_snapshot: snapshot\.expected_match_snapshot/)
  assert.match(apiSource, /manual_confirm_item\?: Pick<PropertyAnnotationApplyItem/)
})

test('人员标签整合到人员档案并保留独立权限和历史', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/RegistryManagement.tsx', import.meta.url),
    'utf8',
  )
  const apiSource = readFileSync(
    new URL('../src/api/client.ts', import.meta.url),
    'utf8',
  )
  const appSource = readFileSync(
    new URL('../src/App.tsx', import.meta.url),
    'utf8',
  )
  const navigationSource = readFileSync(
    new URL('../src/navigation/mobileNavigation.ts', import.meta.url),
    'utf8',
  )

  assert.match(pageSource, /registry\.watch\.view/)
  assert.match(pageSource, /registry\.watch\.manage/)
  assert.match(pageSource, /按人员标签筛选/)
  assert.match(pageSource, /title="人员标签"/)
  assert.match(pageSource, /标签历史|tag_assignments/)
  assert.match(pageSource, /releasePersonTag/)
  assert.match(apiSource, /people\/\$\{id\}\/tags\/\$\{assignmentId\}\/release/)
  assert.match(appSource, /path="\/watch-people" element=\{<Navigate to="\/registry" replace \/>\}/)
  assert.doesNotMatch(appSource, /import WatchPeopleManagement/)
  assert.doesNotMatch(navigationSource, /id: 'watch_people'/)
})

test('visit ambiguity and historical registrations never look like missing visits', () => {
  assert.equal(registryVisitText({ latest_visit_date: '2026-10-10' }), '2026-10-10')
  assert.equal(registryVisitText({ visit_association_status: 'ambiguous' }), '档案重复，走访待核对')
  assert.equal(registryVisitText({ visit_association_status: 'historical_registration' }), '历史户号，请查看现行档案')
  assert.equal(registryVisitText({ visit_association_status: 'community_unresolved' }), '社区关联待核对')
  assert.equal(registryVisitText({}), '暂无走访记录')
})
