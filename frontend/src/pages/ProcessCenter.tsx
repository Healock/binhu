import { useEffect, useMemo, useRef, useState } from 'react'
import {
  Alert, Button, Descriptions, Drawer, Empty, Form, Input, InputNumber, Modal, Select, Space, Table, Tabs, Tag, Timeline, message,
} from 'antd'
import { PlusOutlined, ReloadOutlined } from '@ant-design/icons'
import { PageHeader, Panel } from '../components/ui'
import { apiErrorMessage as errorText, processApi } from '../api/client'
import { useAuth } from '../context/AuthContext'
import { compatibleWorkflowAnswers, workflowQrToken } from '../utils/workflowQr'
import { downloadBlob } from '../utils/fileDownload'
import { Link, useLocation, useNavigate } from 'react-router-dom'

function statusLabel(value: string) { return ({ running: '处理中', pending: '待处理', completed: '已完成', returned: '待重提', admin_hold: '待管理员处理', terminated: '已终止' } as Record<string, string>)[value] || value }
type ProcessEvent = {
  id: number
  task_id: number | null
  event_type: string
  from_status?: string | null
  to_status?: string | null
  detail?: { note?: unknown } | null
}

type ProcessTaskDecision = { id: number; decision_note?: string | null }

function returnNote(event: ProcessEvent | undefined, tasks: ProcessTaskDecision[]) {
  const eventNote = event?.detail?.note
  if (typeof eventNote === 'string' && eventNote.trim()) return eventNote
  if (event?.task_id != null) {
    const taskNote = tasks.find(task => task.id === event.task_id)?.decision_note
    if (taskNote?.trim()) return taskNote
  }
  return '审批人未填写退回意见。'
}

function ReturnNoteText({ children }: { children: string }) {
  return <div className="whitespace-pre-wrap [overflow-wrap:anywhere]">{children}</div>
}

function control(field: any, people: any[]) {
  if (field.type === 'textarea') return <Input.TextArea rows={3} maxLength={field.max_length} />
  if (field.type === 'number') return <InputNumber className="w-full" />
  if (field.type === 'select') return <Select options={(field.options || []).map((item: string) => ({ value: item, label: item }))} />
  if (field.type === 'person') return <Select showSearch optionFilterProp="label" options={people.filter(item => item.account?.id).map(item => ({ value: item.account.id, label: item.name }))} />
  return <Input maxLength={field.max_length} type={field.type === 'datetime' ? 'datetime-local' : field.type === 'date' ? 'date' : 'text'} />
}

function renderFormField(field: any, people: any[]) {
  const key = field.key || field.name
  if (field.type === 'static') return <Alert key={key} type="info" showIcon message={field.label} description={field.content} />
  if (field.type === 'group') return <DividerLike key={key}>{field.label}</DividerLike>
  if (field.type === 'attachment') {
    return <Alert key={key} type="info" showIcon message="照片材料暂不可提交" description="流程附件上传接口尚未启用，当前不会收集附件；该字段不会阻止提交。" />
  }
  return <Form.Item key={key} name={['form_data', key]} label={field.label || field.name} rules={[{ required: Boolean(field.required), message: `请填写${field.label || field.name}` }]}>{control(field, people)}</Form.Item>
}

export default function ProcessCenter({ scanOnly = false }: { scanOnly?: boolean }) {
  const { search } = useLocation()
  const navigate = useNavigate()
  const scanToken = scanOnly ? workflowQrToken(search) : null
  const [scanError, setScanError] = useState('')
  const [versionNotice, setVersionNotice] = useState(false)
  const [creating, setCreating] = useState(false)
  const submitLock = useRef(false)
  const [scanComplete, setScanComplete] = useState(false)
  const { user } = useAuth(); const canCreate = Boolean(user?.permissions?.includes('workflow.ticket.create')); const canHandle = Boolean(user?.permissions?.includes('workflow.ticket.handle') || user?.permissions?.includes('workflow.ticket.manage')); const canManage = Boolean(user?.permissions?.includes('workflow.ticket.manage') || ['admin', 'super_admin'].includes(user?.role || ''))
  const [definitions, setDefinitions] = useState<any[]>([]); const [tasks, setTasks] = useState<any[]>([]); const [adminHolds, setAdminHolds] = useState<any[]>([]); const [instances, setInstances] = useState<any[]>([]); const [detail, setDetail] = useState<any | null>(null); const [members, setMembers] = useState<any[]>([]); const [loading, setLoading] = useState(true); const [createOpen, setCreateOpen] = useState(false); const [selectedDefinition, setSelectedDefinition] = useState<any | null>(null); const [form] = Form.useForm(); const [actionForm] = Form.useForm(); const [resubmitForm] = Form.useForm()
  const [loadError, setLoadError] = useState('')
  const [chooserOpen, setChooserOpen] = useState(false)
  const [opening, setOpening] = useState(false)
  const openingRef = useRef(false)
  const canConfigure = Boolean(user?.permissions?.includes('workflow.config.manage') && user.available_modules?.includes('platform_admin'))
  const load = async () => { if (scanOnly) return; setLoading(true); setLoadError(''); try { const requests = [processApi.definitions(), processApi.tasks(), processApi.instances()]; if (canManage) requests.push(processApi.adminHolds()); const [definitionResult, taskResult, instanceResult, holdResult] = await Promise.all(requests); setDefinitions(definitionResult.data.filter((item: any) => item.enabled && item.current_version_id)); setTasks(taskResult.data); setInstances(instanceResult.data); setAdminHolds(holdResult?.data || []) } catch (error) { setLoadError(errorText(error, '流程中心读取失败')) } finally { setLoading(false) } }
  useEffect(() => { void load(); void processApi.members().then(result => setMembers(result.data || [])).catch(() => {}) }, [])
  const openCreate = async (definition?: any, token?: string) => {
    if (openingRef.current) return
    openingRef.current = true
    setOpening(true)
    try {
      const full = token ? await processApi.scanned(token) : await processApi.definition(definition.id)
      const currentVersion = full.versions?.find((version: any) => Number(version.id) === Number(full.current_version_id))
      if (!currentVersion) {
        message.error('流程没有可发起的已发布版本，请联系管理员')
        return
      }
      if (full.form_definition_id && !full.form_schema) {
        message.error('流程表单没有可用的已发布版本，请联系管理员')
        return
      }
      const defaults = await processApi.defaults(full.current_version_id)
      setSelectedDefinition({ ...full, currentVersion })
      setVersionNotice(false)
      form.resetFields()
      form.setFieldsValue({ form_data: defaults.form_data || {} })
      setChooserOpen(false)
      setCreateOpen(true)
    } catch (error) {
      if (token) setScanError(errorText(error, '工单二维码无法打开，请联系管理员'))
      else message.error(errorText(error, '流程定义读取失败，请重试'))
    } finally {
      openingRef.current = false
      setOpening(false)
    }
  }
  useEffect(() => {
    if (!scanOnly) return
    if (!scanToken) { setScanError('工单二维码无效，请重新扫码'); return }
    setScanError('')
    void openCreate(undefined, scanToken)
  }, [scanOnly, scanToken])
  const create = async () => {
    if (!selectedDefinition || submitLock.current) return
    submitLock.current = true
    setCreating(true)
    try {
      const values = await form.validateFields()
      const payload = { process_version_id: selectedDefinition.current_version_id, form_version_id: selectedDefinition.form_version_id,
        title: values.title, description: values.description || '', form_data: values.form_data || {} }
      if (scanToken) await processApi.startScanned(scanToken, payload)
      else await processApi.start(payload)
      message.success('流程已发起')
      setCreateOpen(false)
      if (scanOnly) setScanComplete(true)
      else await load()
    } catch (error: any) {
      if (scanToken && error?.response?.data?.detail === 'process_version_changed') {
        try {
          const old = form.getFieldsValue(true)
          const latest = await processApi.scanned(scanToken)
          const defaults = await processApi.defaults(latest.current_version_id)
          const formData = compatibleWorkflowAnswers(selectedDefinition.form_schema?.fields || [], latest.form_schema?.fields || [], old.form_data || {})
          setSelectedDefinition(latest)
          form.resetFields()
          form.setFieldsValue({ title: old.title, description: old.description, form_data: { ...defaults.form_data, ...formData } })
          setVersionNotice(true)
        } catch (refreshError) { message.error(errorText(refreshError, '新版流程读取失败，请重试')) }
      } else if (scanToken && !error?.response && !error?.errorFields) {
        message.error('未收到工单发起确认。请先到流程中心核对，或请管理员确认，避免重复提交。')
      } else if (!error?.errorFields) message.error(errorText(error, '流程发起失败'))
    } finally { submitLock.current = false; setCreating(false) }
  }
  const openDetail = async (id: number) => {
    try {
      const instance = await processApi.instance(id)
      setDetail(instance)
    } catch (error) {
      message.error(errorText(error, '流程详情读取失败'))
    }
  }
  useEffect(() => {
    if (detail?.status === 'returned' && detail.requester_user_id === user?.id && canCreate) {
      resubmitForm.resetFields()
      resubmitForm.setFieldsValue({ form_data: detail.form_data || {} })
    }
  }, [detail, user?.id, canCreate, resubmitForm])
  const resubmit = async () => {
    if (!detail) return
    try {
      const values = await resubmitForm.validateFields()
      await processApi.resubmit(detail.id, { form_data: { ...detail.form_data, ...values.form_data } })
      message.success('已重新提交')
      await openDetail(detail.id)
      await load()
    } catch (error: any) {
      if (!error?.errorFields) message.error(errorText(error, '重提失败'))
    }
  }
  const decide = async (taskId: number, decision: string) => { try { const values = await actionForm.validateFields(); await processApi.decideTask(taskId, { decision, note: values.note || '' }); message.success('处理成功'); actionForm.resetFields(); if (detail) await openDetail(detail.id); await load() } catch (error: any) { if (!error?.errorFields) message.error(errorText(error, '流程处理失败')) } }
  const intervene = async (terminate: boolean) => { if (!detail) return; try { const values = await actionForm.validateFields(); await processApi.adminIntervention(detail.id, { terminate, assignee_user_id: terminate ? undefined : values.assignee_user_id, note: values.note || '' }); message.success(terminate ? '流程已终止' : '流程已放行'); actionForm.resetFields(); await openDetail(detail.id); await load() } catch (error: any) { if (!error?.errorFields) message.error(errorText(error, '管理员处理失败')) } }
  const events: ProcessEvent[] = detail?.events || []
  const detailTasks: ProcessTaskDecision[] = detail?.tasks || []
  const latestReturn = detail?.status === 'returned'
    ? [...events].reverse().find(event => event.event_type === 'task_returned')
    : undefined
  const currentTask = useMemo(() => detail?.tasks?.find((task: any) => task.status === 'pending' && task.assignees?.includes(user?.id)), [detail, user?.id])
  const createDialog = (<Modal open={createOpen} title={selectedDefinition ? `发起：${selectedDefinition.name}` : '发起流程'} okText="提交" cancelText="取消" onOk={() => void create()} confirmLoading={creating} onCancel={() => { if (!creating) { setCreateOpen(false); if (scanOnly) navigate("/", { replace: true }) } }}><div className="grid gap-4">{versionNotice && <Alert type="warning" showIcon message="流程或表单已更新，已保留可沿用的内容。请核对后重新提交。" />}<Form form={form} layout="vertical"><Form.Item name="title" label="标题" rules={[{ required: true }]}><Input maxLength={200} /></Form.Item><Form.Item name="description" label="说明"><Input.TextArea rows={2} /></Form.Item>{selectedDefinition?.form_schema?.fields?.map((field: any) => renderFormField(field, members))}</Form></div></Modal>)
  if (scanOnly) return <div className="app-page grid gap-4"><PageHeader title="扫码发起工单" />{scanError && <Alert type="error" showIcon message={scanError} />}{opening && <Alert type="info" message="正在读取已发布的流程…" />}{scanComplete && <Alert type="success" showIcon message="工单已发起" action={<Link to="/">返回首页</Link>} />}{createDialog}</div>
  return <div className="app-page min-w-0">
    <PageHeader title="流程中心" actions={<Space wrap>
      <Button icon={<ReloadOutlined />} loading={loading} onClick={() => void load()}>刷新</Button>
      {canCreate && <Button type="primary" icon={<PlusOutlined />} loading={opening} disabled={loading || Boolean(loadError) || definitions.length === 0} onClick={() => {
        if (definitions.length === 1) void openCreate(definitions[0])
        else if (definitions.length > 1) setChooserOpen(true)
      }}>发起流程</Button>}
    </Space>} />
    {loadError && <Alert type="error" showIcon message={loadError} action={<Button size="small" onClick={() => void load()}>重试</Button>} />}
    {canCreate && !loading && !loadError && definitions.length === 0 && <Alert type="info" showIcon message="暂无可发起流程"
      description={canConfigure ? undefined : '请联系管理员发布流程'}
      action={canConfigure ? <Link to="/settings/workflow">前往流程配置</Link> : undefined} />}
    <Modal title="选择流程" open={chooserOpen} footer={null} onCancel={() => !openingRef.current && setChooserOpen(false)}>
      <div className="grid gap-2" aria-busy={opening}>
        {definitions.map(definition => <Button key={definition.id} disabled={opening} className="!h-auto min-h-10 whitespace-normal" onClick={() => void openCreate(definition)}>{definition.name}</Button>)}
      </div>
    </Modal>
    <Tabs items={[{ key: 'tasks', label: `我的待办${tasks.length ? ` (${tasks.length})` : ''}`, children: <Panel><Table loading={loading} rowKey="id" dataSource={tasks} locale={{ emptyText: <Empty description="暂无待办" /> }} columns={[{ title: '流程', dataIndex: 'process_name' }, { title: '标题', dataIndex: 'title' }, { title: '节点', dataIndex: 'node_name' }, { title: '状态', dataIndex: 'status', render: statusLabel }, { title: '超时阶段', dataIndex: 'escalation_stage' }, { title: '操作', render: (_: any, row: any) => <Button onClick={() => void openDetail(row.instance_id)}>查看</Button> }]} /></Panel> }, { key: 'created', label: '我发起的', children: <Panel><Table loading={loading} rowKey="id" dataSource={instances} locale={{ emptyText: <Empty description="暂无发起记录" /> }} columns={[{ title: '流程', dataIndex: 'process_name' }, { title: '单号', dataIndex: 'instance_no' }, { title: '标题', dataIndex: 'title' }, { title: '状态', dataIndex: 'status', render: statusLabel }, { title: '操作', render: (_: any, row: any) => <Button onClick={() => void openDetail(row.id)}>查看</Button> }]} /></Panel> }, ...(canManage ? [{ key: 'admin', label: `管理员挂起${adminHolds.length ? ` (${adminHolds.length})` : ''}`, children: <Panel><Table loading={loading} rowKey="id" dataSource={adminHolds} locale={{ emptyText: <Empty description="暂无挂起流程" /> }} columns={[{ title: '流程', dataIndex: 'process_name' }, { title: '标题', dataIndex: 'title' }, { title: '节点', dataIndex: 'node_name' }, { title: '阶段', dataIndex: 'escalation_stage' }, { title: '操作', render: (_: any, row: any) => <Button type="primary" onClick={() => void openDetail(row.instance_id)}>处理</Button> }]} /></Panel> }] : [])]} />
    {createDialog}
    <Drawer open={Boolean(detail)} width="min(96vw, 760px)" title={detail ? `${detail.process_name} ${detail.instance_no}` : '流程详情'} onClose={() => setDetail(null)}>{detail && <div className="grid gap-4"><Descriptions bordered size="small" column={1}><Descriptions.Item label="标题">{detail.title}</Descriptions.Item><Descriptions.Item label="状态"><Tag>{statusLabel(detail.status)}</Tag></Descriptions.Item><Descriptions.Item label="当前节点">{detail.current_node_key || '—'}</Descriptions.Item></Descriptions>
      <Descriptions title="提交的表单" bordered size="small" column={1}>
        {(detail.form_schema?.fields || []).filter((field: any) => !['static', 'group', 'attachment'].includes(field.type)).map((field: any) => {
          const key = field.key || field.name
          const value = detail.form_data?.[key]
          const person = field.type === 'person' ? members.find(item => item.account?.id === value) : undefined
          return <Descriptions.Item key={key} label={field.label || field.name}>{person?.name || (value == null || value === '' ? '—' : String(value))}</Descriptions.Item>
        })}
      </Descriptions><section><h3 className="mb-2 font-medium">节点进度</h3><Table size="small" pagination={false} rowKey="id" dataSource={detail.tasks} columns={[{ title: '节点', dataIndex: 'node_name' }, { title: '处理人', dataIndex: 'assignees', render: (value: number[]) => value.join(', ') }, { title: '状态', dataIndex: 'status', render: statusLabel }, { title: '阶段', dataIndex: 'escalation_stage' }]} /></section>{currentTask && canHandle && currentTask.status === 'pending' && <Form form={actionForm} layout="vertical"><Form.Item name="note" label="处理意见"><Input.TextArea rows={3} maxLength={2000} /></Form.Item><Space wrap><Button type="primary" onClick={() => void decide(currentTask.id, 'approve')}>同意</Button><Button onClick={() => void decide(currentTask.id, 'return')}>退回修改</Button><Button danger onClick={() => void decide(currentTask.id, 'reject')}>驳回</Button></Space></Form>}
      {detail.status === 'returned' && detail.requester_user_id === user?.id && canCreate && (
        <section className="grid min-w-0 gap-4" aria-label="修改后重新提交">
          <Alert
            type="warning"
            showIcon
            title="退回意见"
            description={<ReturnNoteText>{latestReturn ? returnNote(latestReturn, detailTasks) : '暂无退回意见记录。'}</ReturnNoteText>}
          />
          <Form form={resubmitForm} layout="vertical" onFinish={() => void resubmit()}>
            {(detail.form_schema?.fields || []).map((field: any) => renderFormField(field, members))}
            <Button type="primary" htmlType="submit">重新提交</Button>
          </Form>
        </section>
      )}
      {detail.status === 'admin_hold' && canManage && <Form form={actionForm} layout="vertical"><Form.Item name="assignee_user_id" label="放行处理人" rules={[{ required: true }]}><Select showSearch optionFilterProp="label" options={members.filter(item => item.account?.id).map(item => ({ value: item.account.id, label: `${item.name}（${item.position || '未设置岗位'}）` }))} /></Form.Item><Form.Item name="note" label="管理员说明"><Input.TextArea rows={2} /></Form.Item><Space><Button type="primary" onClick={() => void intervene(false)}>指派并继续</Button><Button danger onClick={() => void intervene(true)}>强制终止</Button></Space></Form>}
      {detail.process_code === 'drinking_report' && detail.status === 'completed' && <div><Button onClick={async () => {
        try { await downloadBlob(await processApi.drinkingPdf(detail.id), `drinking-report-${detail.id}.pdf`) }
        catch { message.error('报备 PDF 下载失败，请确认工单已办结且有审批记录后重试') }
      }}>导出饮酒报备 PDF</Button></div>}
      <section className="min-w-0">
        <h3 className="mb-2 font-medium">事件流</h3>
        <Timeline items={events.map(event => ({
          key: event.id,
          children: (
            <div className="grid gap-1">
              <div>{event.event_type === 'task_returned' ? '退回修改' : event.event_type}：{event.from_status || '—'} → {event.to_status || '—'}</div>
              {event.event_type === 'task_returned' && <ReturnNoteText>{returnNote(event, detailTasks)}</ReturnNoteText>}
            </div>
          ),
        }))} />
      </section>
    </div>}</Drawer></div>
}

function DividerLike({ children }: { children: string }) { return <div className="border-b border-[var(--app-border)] py-2 font-medium">{children}</div> }
