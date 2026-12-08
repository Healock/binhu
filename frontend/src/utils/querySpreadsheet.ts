import { BooleanNumber, BorderStyleTypes, CellValueType, WrapStrategy, type ICellData, type IStyleData, type IWorksheetData } from '@univerjs/core'
import type { QueryDataRow, QueryDependentOptions } from '../api/client.ts'
import {
  canEditQueryCell,
  createQueryDraftRow,
  isQueryDraftTouched,
  type QueryDisplayRow,
} from './queryGrid.ts'

export type QuerySheetRowKind = 'data' | 'draft' | 'blank'

export interface QuerySheetRow {
  kind: QuerySheetRowKind
  data: QueryDisplayRow
}

export interface QuerySheetCellChange {
  row: QueryDisplayRow
  column: string
  before: string
  after: string
  explicitTextEdit?: boolean
}

/**
 * The page may attach the changes that were not acknowledged when a batch
 * write fails.  Keeping this contract in the spreadsheet utility lets the
 * editor preserve acknowledged cells and offer a retry for only the
 * unacknowledged cells.
 */
export interface QuerySheetCommitFailure extends Error {
  querySheetFailedChanges?: QuerySheetCellChange[]
}

function querySheetChangeIdentity(change: QuerySheetCellChange): string {
  const row = change.row
  const rowId = row.__source_id ?? row.__draft_id ?? row.__row_key
  return `${rowId === undefined ? '' : String(rowId)}:${change.column}`
}

export function resolveQuerySheetCommitFailureChanges(
  error: unknown,
  changes: QuerySheetCellChange[],
): QuerySheetCellChange[] {
  const failed = (error as QuerySheetCommitFailure | null | undefined)?.querySheetFailedChanges
  if (!Array.isArray(failed)) return changes
  const failedKeys = new Set(failed.map(querySheetChangeIdentity))
  return changes.filter(change => failedKeys.has(querySheetChangeIdentity(change)))
}

export function querySheetEditGenerationMatches(
  expectedGeneration: number,
  currentGeneration: number,
): boolean {
  return expectedGeneration === currentGeneration
}

export interface QuerySheetHorizontalScrollState {
  sheetViewStartColumn?: number
  offsetX?: number
}

/**
 * Detect a real horizontal viewport change while preserving the current value
 * when Univer omits an axis from a scroll command.
 */
export function querySheetScrollMovesHorizontally(
  current: QuerySheetHorizontalScrollState | null | undefined,
  next: QuerySheetHorizontalScrollState | null | undefined,
): boolean {
  if (!next) return false
  if (!current) {
    return next.sheetViewStartColumn !== undefined || next.offsetX !== undefined
  }
  return (next.sheetViewStartColumn ?? current.sheetViewStartColumn) !== current.sheetViewStartColumn
    || (next.offsetX ?? current.offsetX) !== current.offsetX
}

export function querySheetCellKey(row: number, column: number): string {
  return `${row}:${column}`
}

/**
 * Univer may internally coerce long textual values to JavaScript numbers after
 * an edit.  Such a value must never be sent back to Tencent as an intentional
 * user change unless the edit path supplied the exact text explicitly.
 */
export function isQuerySheetAutomaticTextConversion(
  column: string,
  before: string,
  after: string,
): boolean {
  if (!before || before === after) return false
  const normalizedColumn = String(column || '')
  const isIdentityOrPhone = /(身份证|证件|手机号|手机|电话)/u.test(normalizedColumn)
  const isLongTextNumber = /^\d{15,30}[xX]?$/.test(before)
    && /^\d{12,32}$/.test(after)
    && before.slice(0, 12) === after.slice(0, 12)
  if (isIdentityOrPhone && isLongTextNumber) return true

  // Preserve meaningful trailing zeroes such as 7.30.  Only treat it as an
  // automatic conversion when the new value is the same numeric value.
  if (/^-?\d+\.\d*0$/.test(before) && /^-?\d+(?:\.\d+)?$/.test(after)) {
    const beforeNumber = Number(before)
    const afterNumber = Number(after)
    if (Number.isFinite(beforeNumber) && beforeNumber === afterNumber) return true
  }
  return false
}

export interface QuerySheetCustomFilter {
  val: string | number
  operator?: string
}

export interface QuerySheetFilterCriteria {
  colId: number
  filters?: {
    blank?: true
    filters?: string[]
  }
  colorFilters?: {
    cellFillColors?: Array<string | null>
    cellTextColors?: string[]
  }
  customFilters?: {
    and?: number
    customFilters: QuerySheetCustomFilter[]
  }
}

export interface QuerySheetRequestFilters {
  filters?: Record<string, string[]>
  gridFilters?: Record<string, unknown>
  unsupportedColorColumns: string[]
}

export interface QuerySheetSortColumn {
  column: number
  ascending: boolean
}

export interface QuerySheetSortRequest {
  column: string
  order: 'asc' | 'desc'
}

export function resolveQuerySheetSortRequest(
  columns: string[],
  rangeStartColumn: number,
  sortColumns: QuerySheetSortColumn[],
): QuerySheetSortRequest | null {
  const first = sortColumns[0]
  if (!first) return null
  const column = columns[rangeStartColumn + first.column]
  return column ? { column, order: first.ascending ? 'asc' : 'desc' } : null
}

export const QUERY_SHEET_FEATURE_CONFIG = {
  disableForceStringAlert: true,
  disableForceStringMark: true,
}

export const QUERY_SHEET_UI_CONFIG = {
  // Univer 0.25.x 只有在 header 和 toolbar 同时启用时才渲染顶部功能区。
  header: true,
  toolbar: true,
  ribbonType: 'classic' as const,
  footer: false,
  formulaBar: true,
  contextMenu: false,
}

const QUERY_SHEET_LONG_TEXT_COLUMNS = new Set([
  '地址',
  '现住址',
  '核查结果',
  '核查反馈',
  '二次反馈',
  '二次核查结果',
  '实际情况',
  '简要警情及处理结果',
  '备注',
])

/**
 * 身份证号和联系方式必须使用 Excel 的文本格式。仅设置 STRING 不够：
 * Univer 在编辑或粘贴时仍可能把长数字重新解析为 NUMBER；而
 * FORCE_STRING 虽然能保精度，却会让编辑器在编辑态显示前导单引号。
 * 文本格式会让 Univer 的编辑/粘贴路径直接走字符串分支，同时保留原文。
 */
export function isQuerySheetExactTextColumn(column: string): boolean {
  return /(身份证|证件|手机号|手机|电话|联系号码|联系方式)/u.test(String(column || ''))
}

const QUERY_SHEET_TEXT_STYLE = {
  n: { pattern: '@' },
} as const

/** Univer's text number format for identifiers and contact numbers. */
export const QUERY_SHEET_TEXT_FORMAT = '@'

export function querySheetTextCell(value: unknown, column = ''): ICellData {
  const cell: ICellData = {
    v: stringifyCell(value),
    t: CellValueType.STRING,
  }
  if (isQuerySheetExactTextColumn(column)) cell.s = QUERY_SHEET_TEXT_STYLE
  return cell
}

/** 把文本近似换算成像素宽度，不调用 Univer 的列宽命令和撤销栈。 */
export function measureQuerySheetTextWidth(value: unknown): number {
  const lines = stringifyCell(value).split(/\r?\n/)
  return Math.max(0, ...lines.map(line => Array.from(line).reduce((width, character) => {
    if (/\s/u.test(character)) return width + 4
    if (/[\u2E80-\u9FFF\uF900-\uFAFF\uFF00-\uFFEF]/u.test(character)) return width + 14
    if (/[A-Z]/u.test(character)) return width + 9
    return width + 8
  }, 0)))
}

/** 限制过窄和极端长文本，避免地址等字段把整张工作表撑开。 */
export function fitQuerySheetColumnWidth(column: string, measuredWidth: number): number {
  let minimum = 104
  let maximum = 220

  if (column.includes('日期') || column.includes('时间')) {
    minimum = 92
    maximum = 168
  } else if (column.includes('身份证')) {
    minimum = 176
    maximum = 200
  } else if (column.includes('电话') || column.includes('手机')) {
    minimum = 140
    maximum = 190
  } else if (['社区', '核查人', '姓名'].includes(column)) {
    minimum = 100
    maximum = 170
  } else if (column === '来源') {
    minimum = 140
    maximum = 220
  } else if (QUERY_SHEET_LONG_TEXT_COLUMNS.has(column)) {
    minimum = 150
    maximum = 280
  }

  const safeMeasuredWidth = Number.isFinite(measuredWidth) ? measuredWidth : minimum
  return Math.round(Math.min(maximum, Math.max(minimum, safeMeasuredWidth + 18)))
}

/**
 * 根据当前工作表真实值计算安全列宽。Univer 0.25.x 的 autoResizeColumns 在
 * 工作簿刚创建时会访问尚未初始化的撤销栈，因此在工作表快照中预先写入宽度。
 */
export function resolveQuerySheetColumnWidth(column: string, values: unknown[]): number {
  const measuredWidth = values.reduce(
    (width, value) => Math.max(width, measureQuerySheetTextWidth(value)),
    measureQuerySheetTextWidth(column),
  )
  return fitQuerySheetColumnWidth(column, measuredWidth)
}

export interface QuerySheetPalette {
  background: string
  border: string
  conflict: string
  editable: string
  header: string
  pending: string
  text: string
  warning: string
}

export function querySheetPalette(_darkMode: boolean): QuerySheetPalette {
  // Univer 会在深色模式下转换工作表源颜色。这里始终写入同一套语义色，
  // 避免先写深色、再被 Univer 二次转换成浅色。
  return {
    background: '#ffffff',
    border: '#d8dee9',
    conflict: '#fff1f0',
    editable: '#f0f7ff',
    header: '#e8eef8',
    pending: '#fffbe6',
    text: '#172033',
    warning: '#fff7e6',
  }
}

export function queryInspectorOptions(
  context: QueryDependentOptions | undefined,
  row: Record<string, unknown>,
): string[] {
  if (!context) return []
  const community = String(row[context.community_column] || '').trim()
  const formal = context.community_aliases[community] || ''
  const local = formal ? context.inspectors_by_community[formal] || [] : []
  return [...(local.length ? local : context.fallback_inspectors)]
}

export function queryInspectorMismatch(
  context: QueryDependentOptions | undefined,
  row: Record<string, unknown>,
): boolean {
  if (!context) return false
  const inspector = String(row[context.inspector_column] || '').trim()
  if (!inspector) return false
  return !queryInspectorOptions(context, row).includes(inspector)
}

type QuerySheetBackground = Exclude<keyof QuerySheetPalette, 'border' | 'text'>

export function querySheetRowBackgrounds(
  source: 'online' | 'archive',
  row: QuerySheetRow,
  columns: string[],
  canAdd: boolean,
  dependentOptions?: QueryDependentOptions,
): QuerySheetBackground[] {
  const rowBackground = row.kind === 'data' && row.data.__conflict ? 'conflict'
    : row.kind === 'data' && row.data.__pending ? 'pending'
      : 'background'
  const inspectorMismatch = queryInspectorMismatch(dependentOptions, row.data)
  return columns.map(column => {
    if (column === dependentOptions?.inspector_column && inspectorMismatch) return 'warning'
    return canEditQuerySheetCell(source, row, column, canAdd) ? 'editable' : rowBackground
  })
}

export function buildQuerySheetSnapshot(
  source: 'online' | 'archive',
  rows: QuerySheetRow[],
  columns: string[],
  canAdd: boolean,
  dependentOptions?: QueryDependentOptions,
): {
  styles: Record<string, IStyleData>
  sheet: Pick<IWorksheetData, 'cellData' | 'columnData' | 'rowData' | 'defaultRowHeight' | 'freeze'>
} {
  const palette = querySheetPalette(false)
  const border = { s: BorderStyleTypes.THIN, cl: { rgb: palette.border } }
  const styles: Record<string, IStyleData> = {}
  const backgrounds = ['background', 'header', 'conflict', 'pending', 'editable', 'warning'] as const
  for (const background of backgrounds) {
    const style: IStyleData = {
      bg: { rgb: palette[background] },
      cl: { rgb: palette.text },
      tb: WrapStrategy.WRAP,
      bd: { t: border, r: border, b: border, l: border },
    }
    if (background === 'header') style.bl = BooleanNumber.TRUE
    styles[background] = style
    styles[`${background}-text`] = { ...style, n: QUERY_SHEET_TEXT_STYLE.n }
  }

  // Load shared styles with the data, without dispatching a formatting command for each range.
  const cellData: IWorksheetData['cellData'] = { 0: {} }
  const columnData: IWorksheetData['columnData'] = {}
  const exactTextColumns = columns.map(isQuerySheetExactTextColumn)
  columns.forEach((column, index) => {
    cellData[0][index] = { v: column, t: CellValueType.STRING, s: exactTextColumns[index] ? 'header-text' : 'header' }
    columnData[index] = { w: resolveQuerySheetColumnWidth(column, rows.map(row => row.data[column])) }
  })
  rows.forEach((row, rowIndex) => {
    const rowData: Record<number, ICellData> = {}
    const rowBackgrounds = querySheetRowBackgrounds(source, row, columns, canAdd, dependentOptions)
    columns.forEach((column, index) => {
      const background = rowBackgrounds[index]
      rowData[index] = {
        v: stringifyCell(row.data[column]),
        t: CellValueType.STRING,
        s: exactTextColumns[index] ? `${background}-text` : background,
      }
    })
    cellData[rowIndex + 1] = rowData
  })
  return {
    styles,
    sheet: {
      cellData,
      columnData,
      rowData: { 0: { h: 36 } },
      defaultRowHeight: 32,
      freeze: { startRow: 1, startColumn: 0, xSplit: 0, ySplit: 1 },
    },
  }
}

function hasColorFilter(criteria: QuerySheetFilterCriteria): boolean {
  const colors = criteria.colorFilters
  return Boolean(colors?.cellFillColors?.length || colors?.cellTextColors?.length)
}

function customFilterToGridCondition(filter: QuerySheetCustomFilter): Record<string, string> {
  const operator = String(filter.operator || 'equal')
  const rawValue = String(filter.val ?? '')
  if (rawValue === '') {
    return { type: operator === 'notEqual' ? 'notBlank' : 'blank', filter: '' }
  }

  const startsWithWildcard = rawValue.startsWith('*')
  const endsWithWildcard = rawValue.endsWith('*')
  const value = rawValue.replace(/^\*/, '').replace(/\*$/, '')
  if (operator === 'equal' || operator === 'notEqual') {
    if (startsWithWildcard && endsWithWildcard) {
      return {
        type: operator === 'notEqual' ? 'notContains' : 'contains',
        filter: value,
      }
    }
    if (endsWithWildcard) {
      return {
        type: operator === 'notEqual' ? 'notStartsWith' : 'startsWith',
        filter: value,
      }
    }
    if (startsWithWildcard) {
      return {
        type: operator === 'notEqual' ? 'notEndsWith' : 'endsWith',
        filter: value,
      }
    }
    return { type: operator === 'notEqual' ? 'notEqual' : 'equals', filter: rawValue }
  }

  const comparisonTypes: Record<string, string> = {
    greaterThan: 'greaterThan',
    greaterThanOrEqual: 'greaterThanOrEqual',
    lessThan: 'lessThan',
    lessThanOrEqual: 'lessThanOrEqual',
  }
  return {
    type: comparisonTypes[operator] || 'equals',
    filter: rawValue,
  }
}

export function buildQuerySheetRequestFilters(
  criteriaByColumn: Record<string, QuerySheetFilterCriteria>,
): QuerySheetRequestFilters {
  const filters: Record<string, string[]> = {}
  const gridFilters: Record<string, unknown> = {}
  const unsupportedColorColumns: string[] = []

  for (const [column, criteria] of Object.entries(criteriaByColumn)) {
    if (hasColorFilter(criteria)) unsupportedColorColumns.push(column)

    const selectedValues = [...(criteria.filters?.filters || [])]
    if (criteria.filters?.blank) selectedValues.push('')
    if (selectedValues.length) filters[column] = [...new Set(selectedValues.map(String))]

    const customFilters = criteria.customFilters?.customFilters || []
    if (customFilters.length === 1) {
      gridFilters[column] = customFilterToGridCondition(customFilters[0])
    } else if (customFilters.length > 1) {
      gridFilters[column] = {
        operator: criteria.customFilters?.and ? 'and' : 'or',
        conditions: customFilters.slice(0, 2).map(customFilterToGridCondition),
      }
    }
  }

  return {
    filters: Object.keys(filters).length ? filters : undefined,
    gridFilters: Object.keys(gridFilters).length ? gridFilters : undefined,
    unsupportedColorColumns,
  }
}

interface UniverBorderEnums {
  BorderStyleTypes?: {
    THIN?: unknown
  }
}

export function resolveQuerySheetThinBorderStyle(enums: UniverBorderEnums): number | null {
  const style = enums.BorderStyleTypes?.THIN
  return typeof style === 'number' ? style : null
}

function stringifyCell(value: unknown): string {
  return value === null || value === undefined ? '' : String(value)
}

export function buildQuerySheetRows(
  rows: QueryDataRow[],
  drafts: QueryDisplayRow[],
  columns: string[],
  canAdd: boolean,
  createDraftId: (rowOffset: number) => string,
  minimumBlankRows = 20,
): QuerySheetRow[] {
  const result: QuerySheetRow[] = rows.map(row => ({
    kind: 'data',
    data: { ...row, __kind: 'parent' },
  }))

  for (const draft of drafts.filter(row => isQueryDraftTouched(row, columns))) {
    result.push({ kind: 'draft', data: { ...draft, __kind: 'draft' } })
  }

  if (canAdd) {
    for (let index = 0; index < minimumBlankRows; index += 1) {
      result.push({
        kind: 'blank',
        data: createQueryDraftRow(columns, createDraftId(index)),
      })
    }
  }

  return result
}

export function canEditQuerySheetCell(
  source: 'online' | 'archive',
  row: QuerySheetRow | undefined,
  column: string | undefined,
  canAdd: boolean,
): boolean {
  if (!row || !column) return false
  return canEditQueryCell(source, row.data, column, canAdd)
}

export function parseQuerySheetClipboard(text: string): string[][] {
  const normalized = text.replace(/\r\n?/g, '\n')
  const lines = normalized.endsWith('\n')
    ? normalized.slice(0, -1).split('\n')
    : normalized.split('\n')
  return lines.map(line => line.split('\t'))
}

export interface QuerySheetClipboardSnapshot {
  text: string
  values: string[][]
}

function normalizeQuerySheetClipboardText(text: string): string {
  return text.replace(/\r\n?/g, '\n')
}

export function createQuerySheetClipboardSnapshot(
  text: string,
  values: unknown[][] | undefined,
): QuerySheetClipboardSnapshot | null {
  if (!Array.isArray(values)) return null
  return {
    text: normalizeQuerySheetClipboardText(text),
    values: values.map(row => row.map(value => (
      value === null || value === undefined ? '' : String(value)
    ))),
  }
}

export function resolveQuerySheetPasteValues(
  text: string | undefined,
  internalClipboard: QuerySheetClipboardSnapshot | null,
): string[][] | null {
  if (
    internalClipboard
    && (
      typeof text !== 'string'
      || normalizeQuerySheetClipboardText(text) === internalClipboard.text
    )
  ) {
    return internalClipboard.values
  }
  return typeof text === 'string' ? parseQuerySheetClipboard(text) : null
}

export function isQuerySheetRangeEditable(
  source: 'online' | 'archive',
  sheetRows: QuerySheetRow[],
  columns: string[],
  startRow: number,
  startColumn: number,
  rowCount: number,
  columnCount: number,
  canAdd: boolean,
): boolean {
  if (startRow < 1 || startColumn < 0) return false
  for (let rowOffset = 0; rowOffset < rowCount; rowOffset += 1) {
    for (let columnOffset = 0; columnOffset < columnCount; columnOffset += 1) {
      const row = sheetRows[startRow - 1 + rowOffset]
      const column = columns[startColumn + columnOffset]
      if (!canEditQuerySheetCell(source, row, column, canAdd)) return false
    }
  }
  return true
}

/**
 * Extend the editable tail before a paste reaches beyond the descriptors that
 * were initially rendered.  Existing business rows are never converted into
 * drafts; only the blank/draft tail may be extended.
 */
export function ensureQuerySheetRowsForPaste(
  sheetRows: QuerySheetRow[],
  columns: string[],
  startRow: number,
  rowCount: number,
  canAdd: boolean,
  createDraftId: (rowOffset: number) => string,
): boolean {
  if (!canAdd || startRow < 1 || startRow > sheetRows.length + 1 || rowCount < 1) return false
  const endRow = startRow + rowCount - 1
  for (let row = startRow; row <= Math.min(endRow, sheetRows.length); row += 1) {
    if (sheetRows[row - 1]?.kind === 'data') return false
  }
  while (sheetRows.length < endRow) {
    const index = sheetRows.length
    sheetRows.push({
      kind: 'blank',
      data: createQueryDraftRow(columns, createDraftId(index)),
    })
  }
  return true
}

export function applyQuerySheetValues(
  sheetRows: QuerySheetRow[],
  columns: string[],
  values: unknown[][],
  editedCells?: ReadonlySet<string>,
): QuerySheetCellChange[] {
  const changes: QuerySheetCellChange[] = []
  for (let rowOffset = 0; rowOffset < sheetRows.length; rowOffset += 1) {
    const descriptor = sheetRows[rowOffset]
    for (let columnIndex = 0; columnIndex < columns.length; columnIndex += 1) {
      if (editedCells && !editedCells.has(querySheetCellKey(rowOffset + 1, columnIndex))) {
        continue
      }
      const column = columns[columnIndex]
      const before = stringifyCell(descriptor.data[column])
      const after = stringifyCell(values[rowOffset]?.[columnIndex])
      if (before === after) continue
      if (descriptor.kind === 'blank') descriptor.kind = 'draft'
      descriptor.data[column] = after
      changes.push({ row: descriptor.data, column, before, after })
    }
  }
  return changes
}

export function updateQuerySheetDrafts(
  sheetRows: QuerySheetRow[],
  columns: string[],
): QueryDisplayRow[] {
  return sheetRows
    .filter(row => row.kind === 'draft' && isQueryDraftTouched(row.data, columns))
    .map(row => ({ ...row.data }))
}

export function selectedQuerySheetRow(
  sheetRows: QuerySheetRow[],
  worksheetRow: number,
): QueryDisplayRow | null {
  if (worksheetRow < 1) return null
  return sheetRows[worksheetRow - 1]?.data || null
}

export interface QuerySheetSelection {
  startRow: number
  endRow: number
  rows: QueryDisplayRow[]
  rowNumbers: number[]
  primary: QueryDisplayRow | null
  fullRows: boolean
}

export function describeQuerySheetSelection(
  sheetRows: QuerySheetRow[],
  columns: string[],
  selection: { startRow: number; endRow: number; startColumn: number; endColumn: number } | undefined,
): QuerySheetSelection | null {
  if (!selection || selection.startRow < 1 || selection.endRow < selection.startRow) return null
  const rowNumbers = Array.from({ length: selection.endRow - selection.startRow + 1 }, (_, offset) => (
    selection.startRow + offset
  ))
  const rows = rowNumbers.map(rowNumber => sheetRows[rowNumber - 1]?.data)
  if (rows.some(row => !row)) return null
  return {
    startRow: selection.startRow,
    endRow: selection.endRow,
    rows: rows as QueryDisplayRow[],
    rowNumbers,
    primary: rows[0] || null,
    fullRows: selection.startColumn === 0 && selection.endColumn >= columns.length - 1,
  }
}
