import { useEffect, useRef, useState } from 'react'
import { Alert, Button, Checkbox, ConfigProvider, Descriptions, Dropdown, Form, Input, Modal, Select, Space, Switch, Tag, Tooltip, Typography, message } from 'antd'
import { ArrowDownOutlined, ArrowUpOutlined, DeleteOutlined, PlusOutlined, QuestionCircleOutlined } from '@ant-design/icons'
import { apiErrorMessage, customQrFormsApi, type CustomQrFieldType, type CustomQrFormInfo, type CustomQrSchema, type CustomQrSubmission, type CustomQrSubmissionDetail } from '../api/client'
import AppTable from '../components/AppTable'
import type { ResponsiveColumn } from '../components/responsiveTable'
import AuthenticatedImage from '../components/AuthenticatedImage'
import { ListContent, ListToolbar, Panel } from '../components/ui'
import useSystemTime from '../hooks/useSystemTime'
import { downloadUrl } from '../utils/fileDownload'

const fieldTypes: { label: string; value: CustomQrFieldType }[] = [
  { label: '单行文本', value: 'text' }, { label: '多行文本', value: 'textarea' },
  { label: '数字', value: 'number' }, { label: '单选', value: 'single' },
  { label: '多选', value: 'multiple' }, { label: '日期', value: 'date' },
]
const editorModalStyles = { body: { maxHeight: 'calc(100dvh - 176px)', overflowY: 'auto' as const, padding: 2 } }
const editorFormTheme = { components: { Form: { itemMarginBottom: 0 } } }
const emptySchema: CustomQrSchema = { title: '', description: '', fields: [] }
const isChoice = (type: CustomQrFieldType) => type === 'single' || type === 'multiple'
const splitOptions = (value = '') => value.split(/\r?\n/).map(option => option.trim()).filter(Boolean)
type EditorField = CustomQrSchema['fields'][number] & { optionLines?: string }
type EditorValues = Omit<CustomQrSchema, 'fields'> & { fields: EditorField[] }
type FormRow = CustomQrFormInfo & { title: string }

function FieldHint({ label, text }: { label: string; text: string }) {
  return <Tooltip title={text} trigger={['hover', 'focus', 'click']}>
    <Button size="small" type="text" icon={<QuestionCircleOutlined />} aria-label={label} />
  </Tooltip>
}

function toSchema(values: EditorValues): CustomQrSchema {
  return {
    title: (values.title ?? '').trim(), description: (values.description ?? '').trim(),
    fields: (values.fields ?? []).map(({ id, label, type, help, required, optionLines }) => ({
      id, label: (label ?? '').trim(), type, help: (help ?? '').trim(), required: !!required,
      options: isChoice(type) ? splitOptions(optionLines) : [],
    })),
  }
}

function DraftPreview({ schema }: { schema: CustomQrSchema }) {
  return <div className="grid min-w-0 gap-4">
    <header className="grid gap-2 [overflow-wrap:anywhere]">
      <Typography.Title level={4} style={{ margin: 0 }}>{schema.title || '未命名表单'}</Typography.Title>
      {schema.description && <div className="whitespace-pre-wrap">{schema.description}</div>}
    </header>
    {schema.fields.length === 0 && <Alert message="还没有配置字段。" type="info" />}
    <Form component="div" layout="vertical">
      {schema.fields.map(field => <Form.Item key={field.id} label={<Space size={4}>{field.label || '未命名字段'}{field.help && <FieldHint label={`${field.label || '字段'}填写说明`} text={field.help} />}</Space>} required={field.required}>
        {field.type === 'multiple' ? <Checkbox.Group options={field.options} />
          : field.type === 'single' ? <Select options={field.options.map(value => ({ value, label: value }))} placeholder="请选择" />
            : field.type === 'textarea' ? <Input.TextArea rows={3} />
              : <Input type={field.type === 'date' ? 'date' : 'text'} inputMode={field.type === 'number' ? 'decimal' : undefined} />}
      </Form.Item>)}
      <Button type="primary" disabled>提交</Button>
    </Form>
  </div>
}

function FormEditor({ value, onClose, onSaved }: { value: (CustomQrFormInfo & { draft: CustomQrSchema }) | null; onClose: () => void; onSaved: () => void }) {
  const [form] = Form.useForm<EditorValues>()
  const [saving, setSaving] = useState(false)
  const [preview, setPreview] = useState<CustomQrSchema | null>(null)
  const draft = value?.draft ?? emptySchema
  const initialValues = { ...draft, fields: draft.fields.map(field => ({ ...field, optionLines: field.options.join('\n') })) }
  async function save(values: EditorValues) {
    setSaving(true)
    try {
      const schema = toSchema(values)
      if (value) await customQrFormsApi.edit(value.id, value.revision, schema)
      else await customQrFormsApi.create(schema)
      message.success('草稿已保存')
      onSaved()
    } catch (error) {
      message.error(apiErrorMessage(error, '草稿保存失败，请检查标题、字段和选项配置'))
    } finally {
      setSaving(false)
    }
  }
  return <Modal open title={value ? '编辑表单草稿' : '新建自定义表单'} width={840} centered styles={editorModalStyles} onCancel={saving ? undefined : onClose} maskClosable={false}
    footer={<Space wrap><Button disabled={saving} onClick={() => setPreview(toSchema(form.getFieldsValue(true)))}>预览草稿</Button>
      <Button onClick={onClose} disabled={saving}>取消</Button><Button type="primary" loading={saving} onClick={() => form.submit()}>保存草稿</Button></Space>}>
    <ConfigProvider theme={editorFormTheme}>
      <Form className="grid gap-4" form={form} layout="vertical" initialValues={initialValues} disabled={saving} onFinish={save}>
        <Form.Item name="title" label="表单标题" rules={[{ required: true, whitespace: true, message: '请输入表单标题' }]}><Input maxLength={100} /></Form.Item>
        <Form.Item name="description" label={<Space size={4}>表单说明<FieldHint label="草稿与发布说明" text="发布后扫码用户才会看到修改。只收集业务必需的信息。" /></Space>}><Input.TextArea rows={2} maxLength={1000} /></Form.Item>
        <Form.List name="fields">
          {(fields, { add, move, remove }) => <section className="grid gap-4" aria-label="表单字段">
            {fields.map((field, index) => <section key={field.key} className="grid min-w-0 gap-3 rounded-[20px] border border-[var(--app-border)] p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <Typography.Text strong>字段 {index + 1}</Typography.Text>
                <Space wrap>
                  <Button icon={<ArrowUpOutlined />} disabled={saving || index === 0} onClick={() => move(index, index - 1)} aria-label={`上移字段 ${index + 1}`} />
                  <Button icon={<ArrowDownOutlined />} disabled={saving || index === fields.length - 1} onClick={() => move(index, index + 1)} aria-label={`下移字段 ${index + 1}`} />
                  <Button icon={<DeleteOutlined />} danger onClick={() => remove(index)} aria-label={`移除字段 ${index + 1}`} />
                </Space>
              </div>
              <Form.Item name={[field.name, 'id']} hidden><Input /></Form.Item>
              <div className="grid min-w-0 gap-3 sm:grid-cols-2">
                <Form.Item name={[field.name, 'label']} label="字段名称" rules={[{ required: true, whitespace: true, message: '请输入字段名称' }]}><Input maxLength={80} /></Form.Item>
                <Form.Item name={[field.name, 'type']} label="字段类型" rules={[{ required: true }]}><Select options={fieldTypes} /></Form.Item>
              </div>
              <Form.Item name={[field.name, 'help']} label="填写说明"><Input maxLength={300} /></Form.Item>
              <Form.Item noStyle shouldUpdate={(previous, current) => previous.fields?.[index]?.type !== current.fields?.[index]?.type}>
                {({ getFieldValue }) => isChoice(getFieldValue(['fields', field.name, 'type'])) && (
                  <Form.Item name={[field.name, 'optionLines']} label="选项" rules={[{ validator: (_, text) => {
                    const options = splitOptions(text)
                    return options.length && options.length <= 30 && options.every(option => option.length <= 80) && new Set(options).size === options.length
                      ? Promise.resolve() : Promise.reject(new Error('请输入 1–30 个不重复选项，每项最多 80 字'))
                  } }]}><Input.TextArea rows={3} maxLength={2430} placeholder="每行输入一个选项" /></Form.Item>
                )}
              </Form.Item>
              <Form.Item name={[field.name, 'required']} label="必填" layout="horizontal" valuePropName="checked"><Switch aria-label={`字段 ${index + 1} 必填`} /></Form.Item>
            </section>)}
            <div><Button icon={<PlusOutlined />} disabled={saving || fields.length >= 30} onClick={() => {
              const id = Array.from(crypto.getRandomValues(new Uint8Array(12)), b => b.toString(16).padStart(2, '0')).join('')
              add({ id: `f_${id}`, label: '', type: 'text', help: '', required: false, options: [] })
            }}>添加字段</Button></div>
          </section>}
        </Form.List>
      </Form>
    </ConfigProvider>
    <Modal open={!!preview} title="扫码页面预览" width={540} centered styles={editorModalStyles} footer={null} onCancel={() => setPreview(null)} destroyOnHidden>
      {preview && <DraftPreview schema={preview} />}
    </Modal>
  </Modal>
}

function SubmissionList({ row, onClose }: { row: FormRow; onClose: () => void }) {
  const formatTime = useSystemTime()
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
          return { key: `field-${field.id}`, label: field.label, children: <div className="whitespace-pre-wrap [overflow-wrap:anywhere]">{(Array.isArray(answer) ? answer.join('、') : answer) || '—'}</div> }
        }),
      ]} />}
    </Modal>
  </Modal>
}

export default function CustomQrForms({ canManage }: { canManage: boolean }) {
  const [rows, setRows] = useState<FormRow[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [reload, setReload] = useState(0)
  const [editor, setEditor] = useState<Parameters<typeof FormEditor>[0]['value'] | undefined>()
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
  }, [page, reload])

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
  const columns: ResponsiveColumn<FormRow>[] = [
    { title: '草稿标题', key: 'title', dataIndex: 'title', width: 240, ellipsis: true, responsivePriority: 'always' },
    { title: '状态', key: 'status', width: 145, responsivePriority: 'standard', render: (_, row) => (
      row.enabled ? <Tag color="success">已发布 v{row.published_version}</Tag> : <Tag>{row.published_version ? '已停用' : '未发布'}</Tag>
    ) },
    { title: '操作', key: 'action', width: canManage ? 156 : 90, fixed: 'right', responsiveAction: true, render: (_, row) => (
      <Space size={4} wrap>
        {row.enabled && <Button size="small" type="link" disabled={busy || loading} onClick={() => void request(async () => setQr({ title: row.title, ...await customQrFormsApi.qr(row.id) }), '二维码读取失败')}>二维码</Button>}
        {canManage ? <Dropdown trigger={['click']} menu={{
          items: [
            { key: 'edit', label: '编辑草稿' },
            { key: 'publish', label: row.enabled ? '发布新版' : '发布' },
            { key: 'submissions', label: '填报记录' },
            ...(row.enabled ? [{ key: 'disable', label: '停用', danger: true }] : []),
          ],
          onClick: ({ key }) => {
            if (key === 'edit') void request(async () => setEditor(await customQrFormsApi.get(row.id)), '草稿读取失败')
            if (key === 'publish' || key === 'disable') confirmState(row, key)
            if (key === 'submissions') setSubmissions(row)
          },
        }}><Button size="small" disabled={busy || loading}>管理</Button></Dropdown> : !row.enabled && '—'}
      </Space>
    ) },
  ]
  return <Panel padded={false}>
    <ListContent inset>
      <ListToolbar meta={`共 ${total} 个表单`} notice={error && <Alert type="error" showIcon message={error} />}
        actions={<><Button onClick={refresh}>刷新</Button>{canManage && <Button type="primary" icon={<PlusOutlined />} disabled={busy} onClick={() => setEditor(null)}>新建表单</Button>}</>} />
      <AppTable rowKey="id" loading={loading} columns={columns} dataSource={rows} responsiveDetails
        pagination={{ current: page, pageSize: 20, total, showSizeChanger: false, onChange: setPage }} />
    </ListContent>
    {editor !== undefined && <FormEditor value={editor} onClose={() => setEditor(undefined)} onSaved={() => { setEditor(undefined); setPage(1); refresh() }} />}
    {submissions && <SubmissionList row={submissions} onClose={() => setSubmissions(null)} />}
    <Modal open={!!qr} title="表单二维码" onCancel={() => setQr(null)} footer={null} destroyOnHidden>
      {qr && <div className="grid justify-items-center gap-3">
        <AuthenticatedImage alt="表单二维码" src={qr.image_url} width={240} height={240} style={{ maxWidth: '100%', height: 'auto' }} />
        <Typography.Paragraph className="w-full break-all" copyable={{ text: qr.url }}>{qr.url}</Typography.Paragraph>
        <Space wrap><Button href={qr.url} target="_blank" rel="noopener noreferrer">打开填报页</Button>
          <Button onClick={() => void downloadUrl(qr.image_url, `${qr.title}-二维码.png`).catch(error => message.error(apiErrorMessage(error, '二维码下载失败')))}>下载二维码</Button></Space>
      </div>}
    </Modal>
  </Panel>
}
