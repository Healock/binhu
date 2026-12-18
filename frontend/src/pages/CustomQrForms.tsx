import { useEffect, useRef, useState, type ReactNode } from 'react'
import { Alert, Button, Descriptions, Dropdown, Input, Modal, Select, Space, Tag, Typography, message } from 'antd'
import { PlusOutlined } from '@ant-design/icons'
import { useNavigate } from 'react-router-dom'
import { apiErrorMessage, customQrFormsApi, type CustomQrSubmission, type CustomQrSubmissionDetail } from '../api/client'
import AppTable from '../components/AppTable'
import type { ResponsiveColumn } from '../components/responsiveTable'
import AuthenticatedImage from '../components/AuthenticatedImage'
import { ListContent, ListToolbar, Panel } from '../components/ui'
import useSystemTime from '../hooks/useSystemTime'
import { downloadBlob, downloadUrl } from '../utils/fileDownload'
import { useAuth } from '../context/AuthContext'

type FormRow = Awaited<ReturnType<typeof customQrFormsApi.list>>['data'][number]

function SubmissionList({ row, onClose }: { row: FormRow; onClose: () => void }) {
  const formatTime = useSystemTime()
  const { user } = useAuth()
  const canExport = user?.permissions.includes('venue.export')
  const [page, setPage] = useState(1)
  const [items, setItems] = useState<CustomQrSubmission[]>([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(true)
  const [detailLoading, setDetailLoading] = useState(false)
  const [detail, setDetail] = useState<CustomQrSubmissionDetail | null>(null)
  const [error, setError] = useState('')
  const [reload, setReload] = useState(0)
  useEffect(() => {
    let current = true
    setLoading(true)
    setError('')
    void customQrFormsApi.submissions(row.id, page).then(result => {
      if (current) { setItems(result.data); setTotal(result.total) }
    }).catch(e => {
      if (current) { setItems([]); setError(apiErrorMessage(e, '填报记录读取失败')) }
    }).finally(() => { if (current) setLoading(false) })
    return () => { current = false }
  }, [row.id, page, reload])
  const columns: ResponsiveColumn<CustomQrSubmission>[] = [
    { title: '记录编号', dataIndex: 'id', width: 100, responsivePriority: 'standard' },
    { title: '填写时间', dataIndex: 'submitted_at', width: 170, render: formatTime, responsivePriority: 'always' },
    { title: '表单版本', dataIndex: 'version', width: 96, responsivePriority: 'standard' },
    { title: '操作', key: 'action', width: 90, fixed: 'right', responsiveAction: true, render: (_, item) => (
      <Button type="link" disabled={detailLoading} onClick={async () => {
        setDetailLoading(true)
        try { setDetail(await customQrFormsApi.submission(row.id, item.id)) }
        catch (e) { message.error(apiErrorMessage(e, '填报详情读取失败')) }
        finally { setDetailLoading(false) }
      }}>查看</Button>
    ) },
  ]
  return <Modal open title={`${row.title}的填报记录`} width={720} footer={null} onCancel={onClose}>
    <ListContent>
      <ListToolbar meta={`共 ${total} 条记录`} actions={<Button onClick={() => setReload(value => value + 1)}>刷新</Button>} notice={error && <Alert type="error" showIcon message={error} />} />
      <AppTable rowKey="id" columns={columns} dataSource={items} loading={loading} pagination={{ current: page, pageSize: 20, total, showSizeChanger: false, onChange: setPage }} />
    </ListContent>
    <Modal open={!!detail} title={detail?.schema.title ?? '填报详情'} width={620} footer={null} onCancel={() => setDetail(null)} destroyOnHidden>
      {detail && <Descriptions column={1} size="small" items={[
        { key: 'version', label: '填写时版本', children: detail.version },
        { key: 'time', label: '填写时间', children: formatTime(detail.submitted_at) },
        ...detail.schema.fields.map(field => {
          const answer = Object.prototype.hasOwnProperty.call(detail.answers, field.id) ? detail.answers[field.id] : undefined
          if (field.type === 'photo') return { key: `field-${field.id}`, label: field.label, children: detail.photos?.includes(field.id) ? <AuthenticatedImage src={`/api/custom-qr-forms/${row.id}/submissions/${detail.id}/photos/${field.id}`} alt={field.label} style={{ maxWidth: '100%', maxHeight: 320, objectFit: 'contain' }} /> : '—' }
          return { key: `field-${field.id}`, label: field.label, children: <div className="whitespace-pre-wrap [overflow-wrap:anywhere]">{(Array.isArray(answer) ? answer.join('、') : answer) || '—'}</div> }
        }),
      ]} />}
      {detail && canExport && <Button onClick={async () => {
        try { await downloadBlob(await customQrFormsApi.exportSubmission(row.id, detail.id), `submission-${detail.id}.zip`) }
        catch { message.error('导出失败，请重试') }
      }}>导出记录及照片</Button>}
    </Modal>
  </Modal>
}

export default function CustomQrForms({ canManage, legacyAction, legacyState, legacyRevision }: {
  canManage: boolean; legacyAction: (id: number) => ReactNode; legacyState: (id: number) => ReactNode; legacyRevision: unknown
}) {
  const navigate = useNavigate()
  const { user } = useAuth()
  const canCreateWorkflow = Boolean(user?.available_modules?.includes('workflow') && user.permissions.includes('workflow.ticket.create'))
  const [newOpen, setNewOpen] = useState(false)
  const [destination, setDestination] = useState('collection')
  const [template, setTemplate] = useState('blank')
  const [workflowTitle, setWorkflowTitle] = useState('')
  const [definition, setDefinition] = useState<number>()
  const [workflowOptions, setWorkflowOptions] = useState<{ id: number; name: string }[]>([])
  const [workflowError, setWorkflowError] = useState('')
  const [workflowLoading, setWorkflowLoading] = useState(false)
  const [rows, setRows] = useState<FormRow[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [reload, setReload] = useState(0)
  const [submissions, setSubmissions] = useState<FormRow | null>(null)
  const [qr, setQr] = useState<{ title: string; url: string; image_url: string } | null>(null)
  const modalGuard = useRef(false)
  const refresh = () => setReload(value => value + 1)
  useEffect(() => {
    let current = true
    setLoading(true)
    setError('')
    void customQrFormsApi.list(page).then(result => {
      if (current) { setRows(result.data); setTotal(result.total) }
    }).catch(reason => {
      if (current) { setRows([]); setError(apiErrorMessage(reason, '二维码表单列表读取失败')) }
    }).finally(() => { if (current) setLoading(false) })
    return () => { current = false }
  }, [page, reload, legacyRevision])

  async function request(action: () => Promise<void>, fallback: string) {
    if (modalGuard.current) return
    modalGuard.current = true
    setBusy(true)
    try { await action() } catch (e) { message.error(apiErrorMessage(e, fallback)) }
    finally { modalGuard.current = false; setBusy(false) }
  }
  function confirmState(row: FormRow, action: 'publish' | 'disable') {
    const publishing = action === 'publish'
    Modal.confirm({ title: publishing ? '发布当前草稿？' : '停用此二维码？',
      content: publishing ? '同一个二维码将打开新版表单，历史记录不受影响。' : '停用后无法继续扫码填报，历史记录仍可查看。重新发布后原二维码可继续使用。',
      okText: publishing ? '发布' : '停用', cancelText: '取消',
      onOk: () => request(async () => { await customQrFormsApi.changeState(row.id, row.revision, action); refresh(); message.success(publishing ? '表单已发布' : '表单已停用') }, '操作失败，请刷新后重试'),
    })
  }
  async function chooseWorkflow() {
    setDestination('workflow'); setWorkflowError(''); setWorkflowLoading(true)
    try { setWorkflowOptions((await customQrFormsApi.workflowOptions()).data) }
    catch (reason) { setWorkflowError(apiErrorMessage(reason, '已发布流程读取失败，请重试')) }
    finally { setWorkflowLoading(false) }
  }
  const columns: ResponsiveColumn<FormRow>[] = [
    { title: '名称', key: 'title', dataIndex: 'title', width: 240, ellipsis: true, responsivePriority: 'always' },
    { title: '用途', key: 'destination', width: 120, responsivePriority: 'standard', render: (_, row) => ({ collection: '收集数据', workflow: '发起工单', legacy_venue: '旧场所登记' })[row.destination || 'collection'] },
    { title: '状态', key: 'status' , width: 145, responsivePriority: 'standard', render: (_, row) => (
      row.destination === 'legacy_venue' ? legacyState(row.id) || <Tag>{row.enabled ? '已启用' : '已停用'}</Tag>
        : row.destination === 'workflow' ? <Tag color={row.enabled ? 'success' : 'default'}>{row.enabled ? '已启用' : '已停用'}</Tag>
        : row.enabled ? <Tag color="success">已发布 v{row.published_version}</Tag> : <Tag>{row.published_version ? '已停用' : '未发布'}</Tag>
    ) },
    { title: '操作', key: 'action', width: canManage ? 222 : 90, fixed: 'right', responsiveAction: true, render: (_, row) => row.destination === 'legacy_venue' ? legacyAction(row.id) : (
      <Space size={4} wrap>
        {row.enabled && <Button size="small" type="link" disabled={busy || loading} onClick={() => void request(async () => setQr({ title: row.title, ...await (row.destination === 'workflow' ? customQrFormsApi.workflowQr(row.id) : customQrFormsApi.qr(row.id)) }), '二维码读取失败')}>二维码</Button>}
        {canManage && row.destination === 'workflow' && <Button size="small" onClick={() => Modal.confirm({ title: row.enabled ? '停用工单二维码？' : '启用工单二维码？', onOk: () => request(async () => { await customQrFormsApi.setWorkflowEnabled(row.id, !row.enabled); refresh() }, '二维码状态更新失败') })}>{row.enabled ? '停用' : '启用'}</Button>}
        {canManage && row.destination !== 'workflow' ? <Dropdown trigger={['click']} menu={{
          items: [
            { key: 'edit', label: '编辑草稿' },
            { key: 'publish', label: row.enabled ? '发布新版' : '发布' },
            { key: 'submissions', label: '填报记录' },
            ...(row.enabled ? [{ key: 'disable', label: '停用', danger: true }] : []),
          ],
          onClick: ({ key }) => {
            if (key === 'edit') navigate(`/qr-codes/workbench/${row.id}`)
            if (key === 'publish' || key === 'disable') confirmState(row, key)
            if (key === 'submissions') setSubmissions(row)
          },
        }}><Button size="small" disabled={busy || loading}>管理</Button></Dropdown> : !row.enabled && '—'}
      </Space>
    ) },
  ]
  return <Panel padded={false}>
    <ListContent inset>
      <ListToolbar meta={`共 ${total} 个二维码`} notice={error && <Alert type="error" showIcon message={error} />}
        actions={<><Button onClick={refresh}>刷新</Button>{canManage && <Button type="primary" icon={<PlusOutlined />} disabled={busy} onClick={() => { setDestination('collection'); setTemplate('blank'); setDefinition(undefined); setWorkflowTitle(''); setWorkflowError(''); setNewOpen(true) }}>新建二维码</Button>}</>} />
      <AppTable rowKey={row => `${row.destination || 'collection'}:${row.id}`} loading={loading} columns={columns} dataSource={rows} responsiveDetails
        pagination={{ current: page, pageSize: 20, total, showSizeChanger: false, onChange: setPage }} />
    </ListContent>
    <Modal open={newOpen} title="新建二维码" onCancel={() => !busy && setNewOpen(false)} confirmLoading={busy} okText={destination === 'collection' ? '进入工作台' : '创建二维码'}
      okButtonProps={{ disabled: destination === 'workflow' && (!definition || !workflowTitle.trim()) }} onOk={() => {
        if (destination === 'collection') { navigate(`/qr-codes/workbench?template=${template}`); return }
        if (definition) void request(async () => { await customQrFormsApi.createWorkflow(workflowTitle.trim(), definition); setNewOpen(false); setPage(1); refresh(); message.success('工单二维码已创建') }, '工单二维码创建失败')
      }}>
      <div className="grid gap-4">
        <label className="grid gap-2">扫码用途<Select aria-label="扫码用途" value={destination} options={[{ value: 'collection', label: '收集数据' }, { value: 'workflow', label: '发起工单', disabled: !canCreateWorkflow }]} onChange={value => { if (value === 'workflow') void chooseWorkflow(); else setDestination(value) }} /></label>
        {destination === 'collection' ? <label className="grid gap-2">起始模板<Select aria-label="起始模板" value={template} onChange={setTemplate} options={[{ value: 'blank', label: '空白表单' }, { value: 'venue', label: '场所登记' }, { value: 'house-photo', label: '门牌照片收集' }]} /></label> : <>
          <label className="grid gap-2">二维码名称<Input value={workflowTitle} maxLength={100} onChange={event => setWorkflowTitle(event.target.value)} /></label>
          <label className="grid gap-2">已发布流程<Select aria-label="已发布流程" value={definition} loading={workflowLoading} options={workflowOptions.map(item => ({ label: item.name, value: item.id }))} onChange={setDefinition} /></label>
          {workflowError && <Alert type="error" message={workflowError} action={<Button onClick={() => void chooseWorkflow()}>重试</Button>} />}
        </>}
      </div>
    </Modal>
    {submissions && <SubmissionList row={submissions} onClose={() => setSubmissions(null)} />}
    <Modal open={!!qr} title="二维码" onCancel={() => setQr(null)} footer={null} destroyOnHidden>
      {qr && <div className="grid justify-items-center gap-3">
        <AuthenticatedImage alt="二维码" src={qr.image_url} width={240} height={240} style={{ maxWidth: '100%', height: 'auto' }} />
        <Typography.Paragraph className="w-full break-all" copyable={{ text: qr.url }}>{qr.url}</Typography.Paragraph>
        <Space wrap><Button href={qr.url} target="_blank" rel="noopener noreferrer">打开扫码入口</Button>
          <Button onClick={() => void downloadUrl(qr.image_url, `${qr.title}-二维码.png`).catch(error => message.error(apiErrorMessage(error, '二维码下载失败')))}>下载二维码</Button></Space>
      </div>}
    </Modal>
  </Panel>
}
