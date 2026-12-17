import { useState, type ReactNode } from 'react'
import { Alert, Button, Collapse, Input, Upload } from 'antd'
import { UploadOutlined } from '@ant-design/icons'
import type { RcFile } from 'antd/es/upload/interface'
import {
  getVisitImportIssues,
  importCodeSummary,
  type CodeSummarySource,
  type ManagerCodeImportReferences,
  uploadStarRating,
  uploadVisitDetail,
  type VisitImportResult,
} from '../api/client'
import { Panel } from './ui'

function WorkbookImport<Result>({ title, description, requirement, importFile, renderResult, allowXls = false, references }: {
  title: string
  description: string
  requirement?: string
  allowXls?: boolean
  references?: (disabled: boolean) => ReactNode
  importFile: (file: File) => Promise<Result>
  renderResult: (result: Result) => ReactNode
}) {
  const [file, setFile] = useState<RcFile | null>(null)
  const [result, setResult] = useState<Result | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  const submit = async () => {
    if (!file || busy) return
    setBusy(true)
    setError('')
    setResult(null)
    try {
      setResult(await importFile(file))
      setFile(null)
    } catch (reason: any) {
      const detail = reason?.response?.data?.detail
      const timedOut = ['ECONNABORTED', 'ETIMEDOUT'].includes(reason?.code)
      if (typeof detail === 'string') {
        setError(detail)
      } else if (reason?.response?.status === 413) {
        setError('上传请求超过服务器大小限制。如果文件不超过 20 MB，请联系管理员检查上传配置。')
      } else {
        setError(timedOut
          ? '导入处理超时，请先到对应汇总确认日期数据，再决定是否重试。'
          : '导入未完成，请检查文件后重试。')
      }
    } finally {
      setBusy(false)
    }
  }

  return <Panel title={title} help={description}>
    {requirement && <p className="mb-3 text-sm text-[var(--app-text-secondary)]">{requirement}</p>}
    <div className="grid min-w-0 gap-3">
      <Upload
        accept={allowXls ? ".xls,.xlsx" : ".xlsx"}
        disabled={busy}
        maxCount={1}
        fileList={file ? [{ uid: file.uid, name: file.name }] : []}
        beforeUpload={next => {
          setFile(null)
          setResult(null)
          setError('')
          if (!(allowXls ? /\.xlsx?$/i : /\.xlsx$/i).test(next.name) || next.size === 0 || next.size > 20 * 1024 * 1024) {
            setError(`请选择不超过 20 MB 的非空 ${allowXls ? "XLS 或 XLSX" : "XLSX"} 文件。`)
            return Upload.LIST_IGNORE
          }
          setFile(next)
          return false
        }}
        onRemove={() => {
          setFile(null)
          setError('')
        }}
      >
        <Button icon={<UploadOutlined />} disabled={busy}>选择{allowXls ? "申报明细" : " XLSX 文件"}</Button>
      </Upload>
      {references?.(busy)}
      <Button type="primary" className="justify-self-start" disabled={!file} loading={busy} onClick={() => void submit()}>
        确认导入{title}
      </Button>
      {error && <Alert showIcon type="error" message={error} />}
      {result !== null && renderResult(result)}
    </div>
  </Panel>
}

function VisitImportFeedback({ result }: { result: VisitImportResult }) {
  const [issues, setIssues] = useState(result.issues)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const loadPage = async (page: number) => {
    setLoading(true)
    setError('')
    try {
      setIssues(await getVisitImportIssues(result.batch_id, page))
    } catch {
      setError('问题清单读取失败，请重试。')
    } finally {
      setLoading(false)
    }
  }

  return <div className="grid gap-3">
    <Alert
      showIcon
      type={result.status === 'failed' ? 'error' : result.status === 'partial' ? 'warning' : 'success'}
      message={result.message}
      description={`批次 ${result.batch_id}，新增 ${result.inserted_rows}，更新 ${result.updated_rows}，无变化 ${result.unchanged_rows}，忽略 ${result.ignored_rows}，错误 ${result.error_count}，警告 ${result.warning_count}`}
    />
    {issues.total > 0 && <div className="grid gap-2">
      <div>导入问题（{issues.total} 条）</div>
      <ul className="list-disc ps-5">{issues.data.map(issue => <li key={issue.id}>第 {issue.row_number} 行，{issue.message}</li>)}</ul>
      {issues.total > issues.page_size && <div className="flex flex-wrap items-center gap-2">
        <Button disabled={loading || issues.page <= 1} onClick={() => void loadPage(issues.page - 1)}>上一页</Button>
        <span>第 {issues.page} 页</span>
        <Button disabled={loading || issues.page * issues.page_size >= issues.total} onClick={() => void loadPage(issues.page + 1)}>下一页</Button>
      </div>}
      {error && <Alert showIcon type="error" message={error} />}
    </div>}
  </div>
}

export function VisitWorkbookImports() {
  return <>
    <WorkbookImport
      title="走访明细"
      description="使用来源导出的走访明细 XLSX。导入后可查看批次结果及逐行问题。"
      importFile={uploadVisitDetail}
      renderResult={result => <VisitImportFeedback key={result.batch_id} result={result} />}
    />
    <WorkbookImport
      title="星级评定"
      description="星级按已有走访记录匹配。"
      requirement="请先导入对应的走访明细。"
      importFile={uploadStarRating}
      renderResult={result => <VisitImportFeedback key={result.batch_id} result={result} />}
    />
  </>
}

const managerReferenceFields = [
  ['roster', '二房东名单', 8],
  ['business_codes', '一码通业务码信息（选填）', 32],
  ['registrations', '管家注册信息或管家列表（选填）', 8],
] as const

export function CodeSummaryWorkbookImport({ source }: { source: CodeSummarySource }) {
  const [references, setReferences] = useState<ManagerCodeImportReferences>({})
  const [referenceError, setReferenceError] = useState('')
  const isPeace = source === 'peace'
  const title = isPeace ? '平安码' : '管家码'
  const format = isPeace
    ? '可直接上传窗口登记原始 XLSX。无表头时请保留原列顺序。自制表在第一个非空行填写身份证号、比对时间、采集位置、人员类型和机构名称。'
    : '支持原始管家码登记表及新版入住申报明细。新版以现居住地址匹配房屋管理人。'
  return <WorkbookImport
    title={title}
    description={`${format} 证件号码请使用文本格式，并上传所含日期的完整明细。`}
    allowXls={!isPeace}
    references={isPeace ? undefined : disabled => <Collapse items={[{
      key: 'manager-references', label: '新版管家码参考资料',
      children: <div className="grid min-w-0 gap-3">
        {managerReferenceFields.map(([key, label, limit]) => <Upload
          key={key} accept=".xls,.xlsx" maxCount={1} disabled={disabled}
          fileList={references[key] ? [{ uid: key, name: references[key].name }] : []}
          beforeUpload={file => {
            setReferenceError('')
            if (!/\.xlsx?$/i.test(file.name) || !file.size || file.size > limit * 1024 * 1024) {
              setReferenceError(`${label}须为不超过 ${limit} MB 的非空 XLS 或 XLSX 文件。`)
              return Upload.LIST_IGNORE
            }
            setReferences(current => ({ ...current, [key]: file }))
            return false
          }}
          onRemove={() => setReferences(current => ({ ...current, [key]: undefined }))}
        ><Button icon={<UploadOutlined />} disabled={disabled}>选择{label}</Button></Upload>)}
        <label className="grid gap-2">
          不计入活跃账户的统管人员姓名
          <Input value={references.coordinators ?? ''} disabled={disabled} maxLength={512}
            placeholder="多人用顿号分隔，没有请填无"
            onChange={event => setReferences(current => ({ ...current, coordinators: event.target.value }))} />
        </label>
        {referenceError && <Alert showIcon type="error" message={referenceError} />}
      </div>,
    }]} />}
    importFile={async file => {
      const result = await importCodeSummary(source, file, isPeace ? undefined : references)
      if (!isPeace) {
        setReferences({})
        setReferenceError('')
      }
      return result
    }}
    renderResult={result => <Alert
      showIcon
      type={result.status === 'warning' ? 'warning' : 'success'}
      message={result.unclassified_count ? `${title}已导入，部分地点待分类` : result.unassigned_manager_count ? `${title}已导入，部分管家待确认` : `${title}已导入`}
      description={`批次 ${result.run_id}，${result.start_date} 至 ${result.end_date}，共 ${result.days} 个有数据的日期，原始 ${result.raw_count} 条，去重后 ${result.valid_count} 条，重复 ${result.duplicate_count} 条，无效 ${result.invalid_count ?? 0} 条${isPeace ? `，地点待分类 ${result.unclassified_count} 条` : result.unassigned_manager_count !== undefined ? `，管家待确认 ${result.unassigned_manager_count} 条` : ''}`}
    />}
  />
}
