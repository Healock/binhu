import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { BooleanNumber, BorderStyleTypes, CellValueType, Univer, UniverInstanceType, WrapStrategy } from '@univerjs/core'
import {
  applyQuerySheetValues,
  buildQuerySheetRequestFilters,
  buildQuerySheetRows,
  buildQuerySheetSnapshot,
  canEditQuerySheetCell,
  createQuerySheetClipboardSnapshot,
  fitQuerySheetColumnWidth,
  isQuerySheetExactTextColumn,
  isQuerySheetAutomaticTextConversion,
  isQuerySheetRangeEditable,
  parseQuerySheetClipboard,
  QUERY_SHEET_FEATURE_CONFIG,
  QUERY_SHEET_TEXT_FORMAT,
  QUERY_SHEET_UI_CONFIG,
  querySheetPalette,
  querySheetScrollMovesHorizontally,
  querySheetTextCell,
  querySheetCellKey,
  resolveQuerySheetColumnWidth,
  resolveQuerySheetCommitFailureChanges,
  resolveQuerySheetPasteValues,
  resolveQuerySheetSortRequest,
  resolveQuerySheetThinBorderStyle,
  describeQuerySheetSelection,
  ensureQuerySheetRowsForPaste,
  selectedQuerySheetRow,
  querySheetEditGenerationMatches,
  updateQuerySheetDrafts,
} from '../src/utils/querySpreadsheet.ts'

const pasteColumns = ['社区', '姓名', '身份证号']

test('工作簿快照保留文本、状态样式、网格和冻结表头', () => {
  const columns = ['社区', '核查人', '身份证号']
  const rows = buildQuerySheetRows([
    { 社区: '甲', 核查人: '已调离', 身份证号: '000000000000000001', __row_key: 'a', __conflict: true, __pending: true },
    { 社区: '甲', 核查人: '在岗', 身份证号: '000000000000000002', __row_key: 'b', __pending: true },
    { 社区: '甲', 核查人: '在岗', 身份证号: '000000000000000003', __row_key: 'c', __source_id: 3, __editable_fields: ['核查人'] },
    { 社区: '甲', 核查人: '已调离', 身份证号: '', __row_key: 'd', __source_id: 4, __editable_fields: ['核查人'] },
  ], [], columns, false, index => `fixture-${index}`, 0)
  const { styles, sheet } = buildQuerySheetSnapshot('online', rows, columns, false, {
    community_column: '社区',
    inspector_column: '核查人',
    community_aliases: { 甲: '甲' },
    inspectors_by_community: { 甲: ['在岗'] },
    fallback_inspectors: [],
  })
  const palette = querySheetPalette(false)
  const univer = new Univer()
  const workbook = univer.createUnit(UniverInstanceType.UNIVER_SHEET, { styles, sheetOrder: ['query'], sheets: { query: { id: 'query', ...sheet } } })
  const worksheet = workbook.getSheetBySheetId('query')!
  const header = worksheet.getCell(0, 0)!
  const identity = worksheet.getCell(1, 2)!
  const cellStyle = (row: number, column: number) => workbook.getStyles().getStyleByCell(worksheet.getCell(row, column))
  assert.equal(header.v, '社区')
  assert.equal(cellStyle(0, 0)?.bl, BooleanNumber.TRUE)
  assert.equal(identity.v, '000000000000000001')
  assert.equal(identity.t, CellValueType.STRING)
  assert.equal(cellStyle(1, 2)?.n?.pattern, '@')
  assert.equal(cellStyle(1, 2)?.tb, WrapStrategy.WRAP)
  assert.equal(cellStyle(1, 2)?.bd?.b?.s, BorderStyleTypes.THIN)
  assert.equal(cellStyle(1, 2)?.bg?.rgb, palette.conflict)
  assert.equal(cellStyle(2, 2)?.bg?.rgb, palette.pending)
  assert.equal(cellStyle(1, 1)?.bg?.rgb, palette.warning)
  assert.equal(cellStyle(3, 1)?.bg?.rgb, palette.editable)
  assert.equal(cellStyle(4, 1)?.bg?.rgb, palette.warning)
  assert.equal(worksheet.getConfig().freeze.ySplit, 1)
  assert.equal(worksheet.getConfig().defaultRowHeight, 32)
  assert.equal(worksheet.getConfig().rowData[0].h, 36)
  univer.dispose()
})

test('整行选区按工作表顺序返回行号并识别整行', () => {
  const rows = buildQuerySheetRows([], [
    { 社区: 'A', 姓名: '一', 身份证号: '1', __kind: 'draft', __draft_id: 'd1' },
    { 社区: '', 姓名: '', 身份证号: '', __kind: 'draft', __draft_id: 'd2' },
  ], pasteColumns, true, index => `d-${index}`, 1)
  const selection = describeQuerySheetSelection(rows, pasteColumns, {
    startRow: 1, endRow: 2, startColumn: 0, endColumn: 2,
  })
  assert.deepEqual(selection?.rowNumbers, [1, 2])
  assert.equal(selection?.fullRows, true)
})

test('粘贴超出尾部会追加空白草稿但不转换业务行', () => {
  const rows = buildQuerySheetRows([{ 社区: 'A', 姓名: '已有', 身份证号: '1', __row_key: 'k' }], [], pasteColumns, true, index => `d-${index}`, 1)
  assert.equal(ensureQuerySheetRowsForPaste(rows, pasteColumns, 2, 3, true, index => `paste-${index}`), true)
  assert.equal(rows.length, 4)
  assert.equal(rows[0].kind, 'data')
  assert.equal(rows[3].kind, 'blank')
  assert.equal(ensureQuerySheetRowsForPaste(rows, pasteColumns, 1, 2, true, index => `bad-${index}`), false)
})

test('automatic spreadsheet coercion is detected and blocked', () => {
  assert.equal(
    isQuerySheetAutomaticTextConversion('身份证号', '32052519911016025X', '320525199110160260'),
    true,
  )
  assert.equal(
    isQuerySheetAutomaticTextConversion('手机号', '1380013800013900138000', '1380013800013900137984'),
    true,
  )
  assert.equal(isQuerySheetAutomaticTextConversion('日期', '7.30', '7.3'), true)
  assert.equal(
    isQuerySheetAutomaticTextConversion('身份证号', '32052519911016025X', '32052519911016025X'),
    false,
  )
})

test('spreadsheet reconciliation only applies explicitly edited cells', () => {
  const rows = buildQuerySheetRows([{
    [columns[0]]: 'community-before',
    [columns[1]]: 'inspector-before',
    [columns[2]]: 'name-before',
    __row_key: 'one',
    __source_count: 1,
    __source_id: 12,
    __revision: 3,
    __editable_fields: [columns[0], columns[1]],
  }], [], columns, false, index => `blank-${index}`)
  const changes = applyQuerySheetValues(
    rows,
    columns,
    [['community-after', 'inspector-auto', 'name-auto']],
    new Set([querySheetCellKey(1, 0)]),
  )
  assert.deepEqual(changes.map(change => [change.column, change.before, change.after]), [
    [columns[0], 'community-before', 'community-after'],
  ])
})

test('spreadsheet reconciliation reads edited cells instead of the whole sheet', () => {
  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  assert.doesNotMatch(componentSource, /dataRange\.getValues\(\)/)
  assert.match(componentSource, /cell\.getValue\(\)/)
})

test('社区和核查人使用紧凑箭头下拉并感知其他用户更新', () => {
  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  const pageSource = readFileSync(
    new URL('../src/pages/DataQuery.tsx', import.meta.url),
    'utf8',
  )
  assert.match(componentSource, /DataValidationRenderMode\.ARROW/)
  assert.match(componentSource, /onEditingChange/)
  assert.match(pageSource, /getQueryDataVersion/)
  assert.match(pageSource, /createResilientPoller\(\(\) => checkForUpdates\(true\)/)
  assert.match(pageSource, /intervalMs: 15_000/)
  assert.match(pageSource, /其他用户更新了当前数据/)
  assert.match(pageSource, /visibilitychange/)
})

test('在线数据查询入口只要求查看权限，不复用管理员硬门槛', () => {
  const appSource = readFileSync(
    new URL('../src/App.tsx', import.meta.url),
    'utf8',
  )
  const navigationSource = readFileSync(
    new URL('../src/navigation/mobileNavigation.ts', import.meta.url),
    'utf8',
  )
  assert.match(appSource, /<Route path="\/query" element={<QueryEntry \/>}/)
  assert.match(appSource, /<ProtectedRoute requirePermission="online\.raw\.view" \/>/)
  assert.match(navigationSource, /id: 'online_query'[\s\S]*?permission: 'online\.raw\.view'/)
  assert.doesNotMatch(appSource, /function QueryEntry\(\)[\s\S]*?adminAccess/)
  assert.match(appSource, /function QueryEntry\(\)[\s\S]*?return <LazyPage><DataQuery \/><\/LazyPage>/)
})

const columns = ['社区', '核查人', '姓名']

test('保存批次失败时只把明确未确认的单元格放入重试集合', () => {
  const row = {
    社区: '长板',
    姓名: '测试',
    __row_key: 'one',
    __source_id: 12,
  }
  const changes = [
    { row, column: '社区', before: '长板', after: '冬梅' },
    { row, column: '姓名', before: '测试', after: '新名字' },
  ]
  const error = Object.assign(new Error('第二项失败'), {
    querySheetFailedChanges: [changes[1]],
  })
  assert.deepEqual(resolveQuerySheetCommitFailureChanges(error, changes), [changes[1]])
  assert.deepEqual(resolveQuerySheetCommitFailureChanges(new Error('未知失败'), changes), changes)
})

test('迟到提交响应只允许恢复同一编辑代次', () => {
  assert.equal(querySheetEditGenerationMatches(3, 3), true)
  assert.equal(querySheetEditGenerationMatches(3, 4), false)
})

test('Univer 排序列按当前选区映射为后台字段', () => {
  assert.deepEqual(resolveQuerySheetSortRequest(columns, 0, [
    { column: 2, ascending: true },
  ]), { column: '姓名', order: 'asc' })
  assert.deepEqual(resolveQuerySheetSortRequest(columns, 1, [
    { column: 1, ascending: false },
  ]), { column: '姓名', order: 'desc' })
  assert.equal(resolveQuerySheetSortRequest(columns, 2, [
    { column: 4, ascending: true },
  ]), null)
  assert.equal(resolveQuerySheetSortRequest(columns, 0, []), null)
})

test('查询工作表关闭长数字文本误报并由 Univer 统一转换深浅色', () => {
  assert.equal(QUERY_SHEET_FEATURE_CONFIG.disableForceStringAlert, true)
  assert.equal(QUERY_SHEET_FEATURE_CONFIG.disableForceStringMark, true)
  assert.equal(querySheetPalette(false).background, '#ffffff')
  assert.deepEqual(querySheetPalette(true), querySheetPalette(false))
})

test('查询工作表用文本格式保存身份证和电话，编辑时不显示强制文本引号', () => {
  assert.equal(QUERY_SHEET_TEXT_FORMAT, '@')
  assert.deepEqual(querySheetTextCell('7.30'), {
    v: '7.30',
    t: CellValueType.STRING,
  })
  assert.deepEqual(querySheetTextCell(320525199110160250n, '身份证号'), {
    v: '320525199110160250',
    t: CellValueType.STRING,
    s: { n: { pattern: '@' } },
  })
  assert.deepEqual(querySheetTextCell('320525199110160251', '参考身份证号码'), {
    v: '320525199110160251',
    t: CellValueType.STRING,
    s: { n: { pattern: '@' } },
  })
  assert.deepEqual(querySheetTextCell('13800138000', '手机号码'), {
    v: '13800138000',
    t: CellValueType.STRING,
    s: { n: { pattern: '@' } },
  })
  assert.equal(isQuerySheetExactTextColumn('姓名'), false)
  assert.equal(isQuerySheetExactTextColumn('联系方式'), true)
})

test('查询工作表在追加和粘贴后显式重设文本数字格式', () => {
  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  assert.match(componentSource, /applyExactTextFormats\(previousLength \+ 1, added\)/)
  assert.match(componentSource, /applyExactTextFormats\(/)
  assert.match(componentSource, /setNumberFormat\(QUERY_SHEET_TEXT_FORMAT\)/)
  assert.match(componentSource, /pendingPaste\.range\.startColumn/)
})

test('查询工作表使用 Univer 内部复制的精确单元格范围', () => {
  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  assert.match(componentSource, /BeforeClipboardChange/)
  assert.match(componentSource, /internalClipboard/)
  assert.match(componentSource, /fromRange\?\.getValues/)
  assert.match(componentSource, /resolveQuerySheetPasteValues\(params\.text, internalClipboard\)/)

  const internalClipboard = createQuerySheetClipboardSnapshot('吕强\t\r\n', [['吕强']])
  assert.deepEqual(
    resolveQuerySheetPasteValues('吕强\t\n', internalClipboard),
    [['吕强']],
  )
})

test('外部剪贴板文本不会被旧的 Univer 内部复制内容覆盖', () => {
  const internalClipboard = createQuerySheetClipboardSnapshot('吕强\t\n', [['吕强']])
  assert.deepEqual(
    resolveQuerySheetPasteValues('冬梅\t李四\r\n', internalClipboard),
    [['冬梅', '李四']],
  )
  assert.deepEqual(resolveQuerySheetPasteValues('外部内容', null), [['外部内容']])
})

test('查询工作表编辑日期时保留原始文本和尾零', () => {
  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  assert.match(componentSource, /SheetEditChanging/)
  assert.match(componentSource, /editingValues/)
  assert.match(componentSource, /日期\|时间/)
})

test('工作表点击和拖动同时锁定主内容区与浏览器文档位置', () => {
  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  assert.match(componentSource, /document\.scrollingElement/)
  assert.match(componentSource, /documentScroller\.scrollTop/)
  assert.match(componentSource, /window\.addEventListener\('scroll', restorePagePosition\)/)
  assert.match(componentSource, /container\.addEventListener\('pointerdown', handlePointerDown, true\)/)
  assert.doesNotMatch(componentSource, /isQuerySheetHorizontalScrollbarPointer/)
  assert.match(componentSource, /}, 420\)/)
})

test('Univer 横向滚动前确认当前原生单元格编辑', () => {
  assert.equal(querySheetScrollMovesHorizontally(
    { sheetViewStartColumn: 3, offsetX: 8 },
    { sheetViewStartColumn: 4, offsetX: 0, },
  ), true)
  assert.equal(querySheetScrollMovesHorizontally(
    { sheetViewStartColumn: 3, offsetX: 8 },
    { sheetViewStartColumn: 3, offsetX: 9 },
  ), true)
  assert.equal(querySheetScrollMovesHorizontally(
    { sheetViewStartColumn: 3, offsetX: 8 },
    { sheetViewStartColumn: 3, offsetX: 8 },
  ), false)
  assert.equal(querySheetScrollMovesHorizontally(
    { sheetViewStartColumn: 3, offsetX: 8 },
    { sheetViewStartRow: 5, offsetY: 12 },
  ), false)

  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  assert.match(componentSource, /event\.id === ScrollCommand\.id/)
  assert.match(componentSource, /SetScrollRelativeCommand/)
  assert.match(componentSource, /event\.cancel = true/)
  assert.match(componentSource, /univerAPI\.executeCommand\(event\.id, event\.params\)/)
  assert.match(componentSource, /workbook\.isCellEditing\(\)/)
  assert.match(componentSource, /workbook\.endEditingAsync\(true\)/)
  assert.doesNotMatch(componentSource, /query-editor-scroll.*querySelector|style\.display\s*=\s*['"]none/)
})

test('单元格保存只重绘受影响行且不重新查询整张工作表', () => {
  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  const pageSource = readFileSync(
    new URL('../src/pages/DataQuery.tsx', import.meta.url),
    'utf8',
  )
  assert.match(componentSource, /changedRows\.forEach\(rowIndex => applyRowAppearance/)
  assert.doesNotMatch(pageSource, /setRows\(current => \[\.\.\.current\]\)/)
  assert.doesNotMatch(pageSource, /if \(keyword \|\| Object\.keys\(sheetFilterCriteria\)\.length > 0\) await fetchData\(\)/)
  assert.match(pageSource, /changedValues = result\.changed_values/)
  assert.doesNotMatch(pageSource, /Object\.assign\(change\.row, result\.values/)
  assert.match(pageSource, /\[change\.column\]: String\(result\.values\?\.\[change\.column\]/)
  assert.match(pageSource, /if \(result\.data_version\) dataVersionRef\.current = result\.data_version/)
  assert.match(pageSource, /Boolean\(sheetCommitFailure\)/)
})

test('工作表重建会保存并恢复外层滚动视口，用户主动滚动时取消恢复', () => {
  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  assert.match(componentSource, /type QuerySheetViewportSnapshot/)
  assert.match(componentSource, /anchorRowKey\?: string/)
  assert.match(componentSource, /restoredSheetRows\.findIndex/)
  assert.match(componentSource, /targetRowTop - previousViewport\.anchorOffset/)
  assert.match(componentSource, /viewportSnapshotRef\.current = \{/)
  assert.match(componentSource, /requestAnimationFrame\(restore\)/)
  assert.match(componentSource, /addEventListener\('wheel', cancelOnUserInput/)
  assert.match(componentSource, /addEventListener\('touchstart', cancelOnUserInput/)
})

test('业务表切换为每个 Univer 实例使用独立挂载节点，避免异步销毁误删新节点', () => {
  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  const styles = readFileSync(
    new URL('../src/index.css', import.meta.url),
    'utf8',
  )
  assert.match(componentSource, /const mountNode = document\.createElement\('div'\)/)
  assert.match(componentSource, /mountNode\.className = 'query-spreadsheet__instance'/)
  assert.match(componentSource, /position: 'absolute'/)
  assert.match(componentSource, /inset: '0'/)
  assert.match(componentSource, /container\.appendChild\(mountNode\)/)
  assert.match(componentSource, /createQueryUniver\(\s*mountNode,/s)
  assert.match(componentSource, /mountNode\.remove\(\)/)
  assert.doesNotMatch(componentSource, /container\.replaceChildren\(\)/)
  assert.match(
    styles,
    /\.query-spreadsheet__instance\s*\{[^}]*position:\s*absolute;[^}]*inset:\s*0;[^}]*min-width:\s*0;[^}]*min-height:\s*0;/s,
  )
  assert.match(componentSource, /new ResizeObserver\(entries =>/)
  assert.match(componentSource, /resizeObserver\?\.observe\(container\)/)
  assert.match(componentSource, /resizeObserver\?\.disconnect\(\)/)
})

test('工作表自动列宽保留合理的最小值和最大值', () => {
  assert.equal(fitQuerySheetColumnWidth('下发日期', 40), 92)
  assert.equal(fitQuerySheetColumnWidth('姓名', 96), 114)
  assert.equal(fitQuerySheetColumnWidth('身份证号', 500), 200)
  assert.equal(fitQuerySheetColumnWidth('地址', 900), 280)
  assert.equal(resolveQuerySheetColumnWidth('下发日期', ['7.30', '7.31']), 92)
  assert.equal(resolveQuerySheetColumnWidth('身份证号', ['32052519911016025X']), 176)
  assert.equal(resolveQuerySheetColumnWidth('地址', ['吴江松陵镇开平路2188号吾悦商业广场']), 260)
})

test('查询工作表同时启用标题区域和经典工具栏', () => {
  // Univer 0.25.x 的工具栏受 header && toolbar 共同控制。
  assert.equal(QUERY_SHEET_UI_CONFIG.header, true)
  assert.equal(QUERY_SHEET_UI_CONFIG.toolbar, true)
  assert.equal(QUERY_SHEET_UI_CONFIG.ribbonType, 'classic')
  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  assert.match(componentSource, /\.setAllowInvalid\(false\)/)
})

test('查询工作表全屏只切换应用内部布局并使用 Univer 原生查找', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/DataQuery.tsx', import.meta.url),
    'utf8',
  )
  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  assert.match(pageSource, /setSheetFullscreen\(current => !current\)/)
  assert.doesNotMatch(pageSource, /requestFullscreen\(|exitFullscreen\(/)
  assert.doesNotMatch(pageSource, /new KeyboardEvent\('keydown'/)
  assert.doesNotMatch(pageSource, /aria-label="查找"/)
  assert.match(componentSource, /UniverSheetsFindReplacePreset\(\)/)
  assert.match(componentSource, /QUERY_SHEET_UI_CONFIG/)
  const styles = readFileSync(
    new URL('../src/index.css', import.meta.url),
    'utf8',
  )
  assert.match(styles, /\.query-spreadsheet-card--fullscreen\s*\{[\s\S]*?inset:\s*0;/)
  assert.match(styles, /html\.query-sheet-fullscreen-active \.app-sidebar\s*\{[\s\S]*?display:\s*none\s*!important;/)
  assert.match(styles, /html\.query-sheet-fullscreen-active \.app-shell > main\s*\{[\s\S]*?flex:\s*1 1 100%;/)
})

test('在线数据查询使用的搜索图标必须在页面模块中显式导入', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/DataQuery.tsx', import.meta.url),
    'utf8',
  )
  const iconImport = pageSource.match(/import\s*\{([^}]*)\}\s*from '@ant-design\/icons'/)
  assert.ok(iconImport, 'DataQuery 必须有 Ant Design 图标导入')
  assert.match(iconImport[1], /\bSearchOutlined\b/)
})

test('切换业务表使用的选中行辅助函数必须显式导入', () => {
  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  const importBlock = componentSource.match(
    /import\s*\{([\s\S]*?)\}\s*from '\.\.\/utils\/querySpreadsheet'/,
  )
  assert.ok(importBlock, 'QuerySpreadsheet 必须从 querySpreadsheet 导入辅助函数')
  assert.match(importBlock[1], /\bselectedQuerySheetRow\b/)
  assert.match(componentSource, /selectedQuerySheetRow\(sheetRows, selectedWorksheetRow\)/)
})

test('实时连接未就绪时保存使用 HTTP 入口且不重复显示失败提示', () => {
  const pageSource = readFileSync(
    new URL('../src/pages/DataQuery.tsx', import.meta.url),
    'utf8',
  )
  const componentSource = readFileSync(
    new URL('../src/components/QuerySpreadsheet.tsx', import.meta.url),
    'utf8',
  )
  assert.match(pageSource, /isQueryRealtimeUnavailable\(error\)/)
  assert.match(pageSource, /updateQuerySourceCell\(selectedType, sourceId, payload\)/)
  assert.doesNotMatch(componentSource, /保存失败，失败单元格已保留；可显式重试/)
})

test('工作表值筛选和条件筛选转换为完整查询请求', () => {
  const result = buildQuerySheetRequestFilters({
    社区: {
      colId: 0,
      filters: { blank: true, filters: ['长板', '冬梅', '长板'] },
    },
    姓名: {
      colId: 2,
      customFilters: { customFilters: [{ val: '*张*' }] },
    },
  })

  assert.deepEqual(result.filters, { 社区: ['长板', '冬梅', ''] })
  assert.deepEqual(result.gridFilters, {
    姓名: { type: 'contains', filter: '张' },
  })
  assert.deepEqual(result.unsupportedColorColumns, [])
})

test('工作表复合条件、非空和颜色筛选转换正确', () => {
  const result = buildQuerySheetRequestFilters({
    数量: {
      colId: 0,
      customFilters: {
        and: 1,
        customFilters: [
          { val: 10, operator: 'greaterThanOrEqual' },
          { val: 20, operator: 'lessThanOrEqual' },
        ],
      },
    },
    地址: {
      colId: 1,
      customFilters: { customFilters: [{ val: '*园', operator: 'notEqual' }] },
    },
    结果: {
      colId: 2,
      customFilters: { customFilters: [{ val: '', operator: 'notEqual' }] },
    },
    状态: {
      colId: 3,
      colorFilters: { cellFillColors: ['#ffffff'] },
    },
  })

  assert.deepEqual(result.gridFilters, {
    数量: {
      operator: 'and',
      conditions: [
        { type: 'greaterThanOrEqual', filter: '10' },
        { type: 'lessThanOrEqual', filter: '20' },
      ],
    },
    地址: { type: 'notEndsWith', filter: '园' },
    结果: { type: 'notBlank', filter: '' },
  })
  assert.deepEqual(result.unsupportedColorColumns, ['状态'])
})

test('使用 Univer 运行时实际提供的细边框枚举', () => {
  assert.equal(
    resolveQuerySheetThinBorderStyle({ BorderStyleTypes }),
    BorderStyleTypes.THIN,
  )
  assert.equal(resolveQuerySheetThinBorderStyle({}), null)
})

test('工作表表头、重复父行和归档数据保持只读', () => {
  const rows = buildQuerySheetRows([
    {
      社区: '长板',
      核查人: '张三',
      姓名: '测试',
      __row_key: 'one',
      __source_count: 2,
      __editable_fields: ['社区', '核查人'],
    },
  ], [], columns, false, index => `blank-${index}`)

  assert.equal(isQuerySheetRangeEditable('online', rows, columns, 0, 0, 1, 1, false), false)
  assert.equal(canEditQuerySheetCell('online', rows[0], '社区', false), false)
  assert.equal(canEditQuerySheetCell('archive', rows[0], '社区', false), false)
})

test('单来源行只允许后端声明的字段', () => {
  const rows = buildQuerySheetRows([
    {
      社区: '长板',
      核查人: '张三',
      姓名: '测试',
      __row_key: 'one',
      __source_count: 1,
      __source_id: 12,
      __revision: 3,
      __editable_fields: ['社区', '核查人'],
    },
  ], [], columns, false, index => `blank-${index}`)

  assert.equal(canEditQuerySheetCell('online', rows[0], '社区', false), true)
  assert.equal(canEditQuerySheetCell('online', rows[0], '姓名', false), false)
})

test('新增权限把自然空白行变成连续草稿', () => {
  const rows = buildQuerySheetRows([], [], columns, true, index => `blank-${index}`, 2)
  assert.equal(rows.length, 2)
  assert.equal(canEditQuerySheetCell('online', rows[0], '姓名', true), true)

  const changes = applyQuerySheetValues(rows, columns, [
    ['长板', '张三', '甲'],
    ['', '', ''],
  ])
  assert.equal(changes.length, 3)
  assert.equal(rows[0].kind, 'draft')
  assert.deepEqual(updateQuerySheetDrafts(rows, columns).map(row => row.姓名), ['甲'])
  assert.equal(selectedQuerySheetRow(rows, 1)?.姓名, '甲')
})

test('粘贴矩阵只在全部目标可编辑时通过', () => {
  const rows = buildQuerySheetRows([
    {
      社区: '长板',
      核查人: '张三',
      姓名: '测试',
      __row_key: 'one',
      __source_count: 1,
      __source_id: 12,
      __revision: 3,
      __editable_fields: ['社区', '核查人'],
    },
  ], [], columns, false, index => `blank-${index}`)

  assert.deepEqual(parseQuerySheetClipboard('冬梅\t李四\r\n'), [['冬梅', '李四']])
  assert.equal(isQuerySheetRangeEditable('online', rows, columns, 1, 0, 1, 2, false), true)
  assert.equal(isQuerySheetRangeEditable('online', rows, columns, 1, 0, 1, 3, false), false)
})
