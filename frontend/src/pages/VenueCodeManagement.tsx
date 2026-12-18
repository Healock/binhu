import { useEffect, useState } from 'react'
import { Alert, Button, DatePicker, Form, Input, Modal, Popconfirm, Progress, Select, Space, Table, Tag, Upload, message, Tabs, Tooltip } from 'antd'
import { DeleteOutlined, DownloadOutlined, EyeOutlined, QrcodeOutlined, QuestionCircleOutlined } from '@ant-design/icons'
import {
  apiErrorMessage,
  formatUTCTime,
  deleteVenueCode,
  deleteVenueVisit,
  getVenueVisitsZipUrl,
  getVenueVisitPhotoUrl,
  getVenueCloudStatus,
  getVenueCodeQr,
  listVenueCodes,
  listVenueVisits,
  rotateVenueCodeToken,
  updateVenueCode,
  type VenueCloudStatus,
  type VenueCodeInput,
  type VenueCodeItem,
  type VenueVisitItem,
  exportDrinkingReportPdf,
  listDrinkingReports,
  type DrinkingReport,
  getDrinkingReport,
} from '../api/client'
import { downloadBlob, downloadUrl } from '../utils/fileDownload'
import { PageHeader, Panel } from '../components/ui'
import { useAuth } from '../context/AuthContext'
import CustomQrForms from './CustomQrForms'
import useSystemTime from '../hooks/useSystemTime'
import AuthenticatedImage from '../components/AuthenticatedImage'
import { resolveRuntimeApiUrl } from '../utils/apiEnvironment'
import { readVenueErrorPayload, venueRegistrationErrorMessage } from '../utils/venueRegistration'

function cloudState(row: VenueCodeItem) {
  if (row.cloud_sync_status === 'error') return <Tag color="error">同步失败</Tag>
  if (row.cloud_sync_status === 'pending') {
    if (row.status === 'deleted') return <Tag color="warning">云端删除待确认</Tag>
    if (row.status === 'inactive') return <Tag color="warning">云端停用待确认</Tag>
    if (row.pending_token_version != null) return <Tag color="processing">新二维码待确认</Tag>
    return <Tag color="processing">云端同步中</Tag>
  }
  if (row.cloud_sync_status === 'confirmed') return <Tag color="success">云端已确认</Tag>
  return <Tag>仅本地</Tag>
}

function formatTime(value: string | null | undefined, timezone = 'Asia/Shanghai') {
  return value ? formatUTCTime(value, timezone) : '尚无'
}

function SignaturePreview({ strokes }: { strokes: unknown }) {
  const paths = Array.isArray(strokes) ? strokes.filter(Array.isArray).map((stroke: unknown) => {
    const points = (stroke as unknown[]).filter((point): point is { x: number; y: number } => Boolean(point && typeof point === 'object' && typeof (point as any).x === 'number' && typeof (point as any).y === 'number'))
    if (!points.length) return null
    const d = `M ${Math.max(0, Math.min(1, points[0].x)) * 240} ${Math.max(0, Math.min(1, points[0].y)) * 90}` + points.slice(1).map(point => ` L ${Math.max(0, Math.min(1, point.x)) * 240} ${Math.max(0, Math.min(1, point.y)) * 90}`).join('')
    return <path key={d} d={d} fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
  }) : []
  return <svg viewBox="0 0 240 90" role="img" aria-label="手写签名" className="h-24 w-60 border border-dashed border-slate-300 bg-white">{paths}</svg>
}

function DrinkingReportDetail({ detail, timezone, onExport }: { detail: DrinkingReport & { notes: string; reporter_signature: unknown[]; leader_signature: unknown[] }; timezone: string; onExport: () => Promise<void> }) {
  const fields: Array<[string, string]> = [['姓名', detail.name], ['单位职务', detail.unit_position], ['饮酒时间', formatTime(detail.drinking_at, timezone)], ['饮酒地点', detail.drinking_place], ['饮酒事由', detail.reason], ['邀约人', detail.inviter], ['出行方式', detail.travel_method], ['责任领导姓名', detail.responsible_leader_name], ['备注说明', detail.notes], ['服务器收到时间', formatTime(detail.submitted_at, timezone)]]
  return <div className="grid gap-3"><div className="grid gap-2">{fields.map(([label, value]) => <div key={label}><b>{label}</b>：{value || '—'}</div>)}</div><div className="grid grid-cols-2 gap-3"><div><div className="mb-1">报备人签名</div><SignaturePreview strokes={detail.reporter_signature} /></div><div><div className="mb-1">责任领导签名</div><SignaturePreview strokes={detail.leader_signature} /></div></div><Button onClick={() => void onExport()}>导出 A4 PDF</Button></div>
}

export default function VenueCodeManagement() {
  const { user, systemTimezone } = useAuth()
  const formatSystemTime = useSystemTime()
  const canManage = Boolean(user?.permissions.includes('venue.manage'))
  const canExport = Boolean(user?.permissions.includes('venue.export'))
  const [venues, setVenues] = useState<VenueCodeItem[]>([])
  const [visits, setVisits] = useState<VenueVisitItem[]>([])
  const [cloud, setCloud] = useState<VenueCloudStatus | null>(null)
  const [editing, setEditing] = useState<VenueCodeItem | null>(null)
  const [modalOpen, setModalOpen] = useState(false)
  const [form] = Form.useForm<VenueCodeInput>()
  const [loading, setLoading] = useState(false)
  const [qrLoadingId, setQrLoadingId] = useState<number | null>(null)
  const [error, setError] = useState('')
  const [activeTab, setActiveTab] = useState('custom-forms')
  const [visitFilters, setVisitFilters] = useState<{ venue_ids?: string; keyword?: string; start?: string; end?: string }>({})
  const [exportingVisits, setExportingVisits] = useState(false)
  const [exportProgress, setExportProgress] = useState<number | null>(0)
  const [drinkingReports, setDrinkingReports] = useState<DrinkingReport[]>([])
  const [drinkingFilters, setDrinkingFilters] = useState<{ keyword?: string; start?: string; end?: string }>({})

  const load = async (queries = { visits: visitFilters, drinking: drinkingFilters }) => {
    setLoading(true)
    setError('')
    try {
      const [venueResult, visitResult, cloudResult, drinkingList] = await Promise.all([
        listVenueCodes(),
        listVenueVisits(queries.visits),
        getVenueCloudStatus(),
        listDrinkingReports(queries.drinking),
      ])
      setVenues(venueResult.data)
      setVisits(visitResult.data)
      setCloud(cloudResult)
      setDrinkingReports(drinkingList.data)
    } catch (reason: unknown) {
      setError(apiErrorMessage(reason, '二维码数据加载失败'))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { void load() }, [])

  const save = async () => {
    if (!editing) return
    const values = await form.validateFields()
    try {
      await updateVenueCode(editing.id, values)
      message.success('场所已更新')
      setModalOpen(false)
      await load()
    } catch (reason: unknown) { message.error(apiErrorMessage(reason, '保存场所失败')) }
  }

  const exportZip = async () => {
    if (exportingVisits) return
    setExportingVisits(true)
    setExportProgress(0)
    try {
      const result = await downloadUrl(
        getVenueVisitsZipUrl(visitFilters),
        `场所登记-${new Date().toISOString().slice(0, 10)}.zip`,
        setExportProgress,
      )
      if (result === 'cancelled') return
      message.success(result === 'saved' ? '登记查询结果已保存' : '已开始下载，请在浏览器下载列表查看')
    } catch (reason: unknown) {
      message.error(apiErrorMessage(reason, '压缩包导出失败'))
    } finally {
      setExportingVisits(false)
    }
  }
  const searchVisits = async (values: { venue_ids?: number[]; keyword?: string; range?: [any, any] }) => {
    const filters = { venue_ids: values.venue_ids?.length ? values.venue_ids.join(',') : undefined, keyword: values.keyword?.trim() || undefined, start: values.range?.[0]?.toISOString(), end: values.range?.[1]?.toISOString() }
    setVisitFilters(filters)
    try { const result = await listVenueVisits(filters); setVisits(result.data) } catch (reason: unknown) { message.error(apiErrorMessage(reason, '登记查询失败')) }
  }

  const showVenueQr = async (row: VenueCodeItem) => {
    setQrLoadingId(row.id)
    try {
      const q = await getVenueCodeQr(row.id)
      Modal.info({
        title: '场所二维码',
        content: (
          <div className="grid justify-items-center gap-3">
            <AuthenticatedImage alt="场所二维码" src={q.image_url} style={{ width: 220, height: 220 }} />
            <p className="m-0 break-all">扫码地址：{q.url}</p>
            {q.rotation_pending && <Alert type="warning" showIcon message="新二维码仍在同步，当前展示的是仍然有效的旧二维码。" />}
          </div>
        ),
      })
    } catch (reason: unknown) {
      message.error(apiErrorMessage(reason, '二维码读取失败，请稍后重试'))
    } finally {
      setQrLoadingId(current => current === row.id ? null : current)
    }
  }

  const venueActions = (id: number) => {
        const row = venues.find(item => item.id === id)
        if (!row) return null
        const qrReady = row.status === 'active'
          && (row.cloud_sync_status === 'local_only' || row.cloud_synced_revision != null)
        return (
          <Space wrap>
            <Button
              type="link"
              icon={<QrcodeOutlined />}
              loading={qrLoadingId === row.id}
              disabled={!qrReady}
              onClick={() => void showVenueQr(row)}
            >
              二维码
            </Button>
            {canManage && row.status !== 'deleted' && <>
              <Button type="link" onClick={() => { setEditing(row); form.setFieldsValue({ ...row, status: row.status === 'active' ? 'active' : 'inactive' }); setModalOpen(true) }}>编辑</Button>
              <Popconfirm
                title="重新生成二维码？"
                description="云端确认新二维码前，旧二维码仍然有效。"
                onConfirm={async () => {
                  const result = await rotateVenueCodeToken(row.id)
                  message.success(result.message || '二维码已重新生成')
                  await load()
                }}
              >
                <Button type="link">轮换</Button>
              </Popconfirm>
              <Popconfirm
                title="移除这个场所？"
                description="既有登记记录仍按原期限保留；启用云端同步时，需等待云端确认后才算停用完成。"
                okText="移除"
                cancelText="取消"
                okButtonProps={{ danger: true }}
                onConfirm={async () => {
                  try {
                    await deleteVenueCode(row.id)
                    message.success('移除请求已保存')
                    await load()
                  } catch (reason: unknown) {
                    message.error(apiErrorMessage(reason, '移除失败'))
                  }
                }}
              >
                <Button type="link" danger icon={<DeleteOutlined />}>移除</Button>
              </Popconfirm>
            </>}
          </Space>
        )
  }

  const showCloud = !!cloud
  const cloudWarning = cloud && (cloud.outbox_failed > 0 || cloud.uncertain_count > 0 || cloud.last_error_code)

  return (
    <div className="app-page min-w-0">
      <PageHeader title="二维码管理" />
      {error && <Alert type="error" showIcon message={error} />}
      {showCloud && cloudWarning && <Alert type="warning" showIcon message="二维码云端同步异常，请联系管理员核对" />}
      <Tabs activeKey={activeTab} onChange={setActiveTab} tabBarExtraContent={showCloud && cloud ? <Tooltip trigger={['hover', 'focus', 'click']} title={cloud.enabled ? <div>
        <div>待同步 {cloud.outbox_pending} 项，失败 {cloud.outbox_failed} 项，待对账 {cloud.uncertain_count} 项</div>
        <div>最近拉取 {cloud.last_pull_count} 条，入库 {cloud.last_pull_accepted} 条，拒绝 {cloud.last_pull_rejected} 条</div>
        <div>待重试 {cloud.last_pull_retry_later} 条，待核对 {cloud.last_pull_uncertain} 条</div>
        <div>最近成功时间：{formatTime(cloud.last_success_at, systemTimezone)}</div>
      </div> : '云端同步未启用，当前使用本地场所码。'}>
        <Button type="text" icon={<QuestionCircleOutlined />} aria-label="二维码同步状态" />
      </Tooltip> : undefined} items={[{ key: 'custom-forms', label: '二维码列表', children: <CustomQrForms canManage={canManage} legacyAction={venueActions} legacyState={id => { const row = venues.find(item => item.id === id); return row && <Space wrap>{row.status === 'active' ? '启用' : '停用'}{cloudState(row)}</Space> }} legacyRevision={venues} /> }, { key: 'venue', label: '历史场所登记', children: <div className="venue-code-tab-content">
      <Panel title="最近登记记录" padded={false}>
        <div className="venue-visit-content">
          <div className="venue-visit-toolbar">
            <Form layout="vertical" onFinish={searchVisits} className="venue-visit-filters">
              <Form.Item name="venue_ids" label="场所">
                <Select mode="multiple" allowClear maxTagCount="responsive" placeholder="全部场所" options={venues.filter(item => item.status !== 'deleted').map(item => ({ label: item.name, value: item.id }))} />
              </Form.Item>
              <Form.Item name="keyword" label="关键词">
                <Input allowClear placeholder="姓名、身份证号、手机号或地址" />
              </Form.Item>
              <Form.Item name="range" label="登记时间">
                <DatePicker.RangePicker showTime className="venue-visit-range" />
              </Form.Item>
              <div className="venue-visit-actions">
                <Button type="primary" htmlType="submit">查询</Button>
                {canExport && <Button icon={<DownloadOutlined />} loading={exportingVisits} disabled={exportingVisits} onClick={exportZip}>导出查询结果（ZIP）</Button>}
              </div>
            </Form>
          </div>
          {exportingVisits && <div className="grid max-w-xl gap-1" role="status" aria-live="polite">
            <span className="text-xs text-[var(--app-text-secondary)]">正在生成并下载 ZIP；桌面端显示传输进度，网页端请在浏览器下载列表查看。场所留空表示导出全部场所。</span>
            <Progress percent={exportProgress ?? 0} status="active" size="small" />
          </div>}
        </div>
        <Table
          size="small"
          rowKey="id"
          loading={loading}
          dataSource={visits}
          pagination={{ pageSize: 20 }}
          columns={[
            { title: '场所', dataIndex: 'venue_name' },
            { title: '姓名', dataIndex: 'name' },
            { title: '身份证号', dataIndex: 'identity_number' },
            { title: '手机号', dataIndex: 'phone' },
            { title: '地址', dataIndex: 'address' },
            { title: '登记时间', dataIndex: 'submitted_at', render: formatSystemTime },
            {
              title: '照片',
              dataIndex: 'photo',
              render: (photo: VenueVisitItem['photo'], row: VenueVisitItem) => photo
                ? <Button
                    type="link"
                    icon={<EyeOutlined />}
                    onClick={() => Modal.info({
                      title: '登记照片',
                      width: 560,
                      content: (
                        <div className="flex min-h-40 items-center justify-center py-2">
                          <AuthenticatedImage
                            alt="登记照片"
                            src={getVenueVisitPhotoUrl(row.id)}
                            style={{ maxWidth: '100%', maxHeight: '60vh', objectFit: 'contain' }}
                          />
                        </div>
                      ),
                    })}
                  >查看照片</Button>
                  : <span className="text-[var(--app-text-secondary)]">无</span>,
            },
            ...(canManage ? [{
              title: '操作',
              render: (_: unknown, row: VenueVisitItem) => (
                <Popconfirm
                  title="删除这条登记记录？"
                  description="删除后记录和照片将从当前查询中隐藏，历史审计仍会保留。"
                  okText="删除"
                  cancelText="取消"
                  okButtonProps={{ danger: true }}
                  onConfirm={async () => {
                    try { await deleteVenueVisit(row.id); message.success('登记记录已删除'); await load() }
                    catch (reason: unknown) { message.error(apiErrorMessage(reason, '删除失败')) }
                  }}
                >删除</Popconfirm>
              ),
            }] : []),
          ]}
          scroll={{ x: 900 }}
        />
      </Panel>
      </div> }, { key: 'drinking', label: '历史饮酒报备', children: <div className="venue-code-tab-content">
        <Panel title="饮酒报备记录" padded={false}>
          <div className="venue-visit-content"><Form className="venue-visit-filters venue-drinking-filters" layout="vertical" onFinish={async values => { const filters = { keyword: values.keyword?.trim() || undefined, start: values.range?.[0]?.toISOString(), end: values.range?.[1]?.toISOString() }; setDrinkingFilters(filters); try { const result = await listDrinkingReports(filters); setDrinkingReports(result.data) } catch (reason: unknown) { message.error(apiErrorMessage(reason, '饮酒报备查询失败')) } }}><Form.Item name="keyword" label="关键词"><Input allowClear placeholder="姓名、单位、地点、事由、责任领导" /></Form.Item><Form.Item name="range" label="报备时间"><DatePicker.RangePicker showTime className="venue-visit-range" /></Form.Item><div className="venue-visit-actions"><Button type="primary" htmlType="submit">查询</Button></div></Form></div>
          <Table rowKey="id" dataSource={drinkingReports} scroll={{ x: 1100 }} columns={[{ title: '姓名', dataIndex: 'name' }, { title: '单位职务', dataIndex: 'unit_position' }, { title: '饮酒时间', dataIndex: 'drinking_at', render: (value: string | null) => formatTime(value, systemTimezone) }, { title: '饮酒地点', dataIndex: 'drinking_place' }, { title: '邀约人', dataIndex: 'inviter' }, { title: '责任领导', dataIndex: 'responsible_leader_name' }, { title: '操作', render: (_: unknown, row: DrinkingReport) => <Button type="link" onClick={async () => { try { const detail = await getDrinkingReport(row.id); Modal.info({ title: '饮酒报备详情', width: 760, content: <DrinkingReportDetail detail={detail} timezone={systemTimezone} onExport={async () => { const blob = await exportDrinkingReportPdf(row.id); await downloadBlob(blob, `饮酒报备单-${row.name}.pdf`) }} /> }) } catch (reason: unknown) { message.error(apiErrorMessage(reason, '详情读取失败')) } }}>查看详情</Button> }]} />
        </Panel>
      </div> }]}/>
      <Modal title="编辑场所" open={modalOpen} onCancel={() => setModalOpen(false)} onOk={save}>
        <Form form={form} layout="vertical">
          <Form.Item name="name" label="场所名称" rules={[{ required: true }]}><Input /></Form.Item>
          <Form.Item name="venue_type" label="场所类型"><Input /></Form.Item>
          <Form.Item name="address" label="地址"><Input /></Form.Item>
          <Form.Item name="community_name" label="所属社区"><Input /></Form.Item>
          <Form.Item name="status" label="状态">
            <Select options={[{ label: '启用', value: 'active' }, { label: '停用', value: 'inactive' }]} />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  )
}

export function PublicVenuePage() {
  const token = window.location.pathname.split('/').pop() || ''
  const [info, setInfo] = useState<{ venue_id: number; name: string; form_token: string } | null>(null)
  const [form] = Form.useForm()
  const [done, setDone] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    import('../api/client').then(({ getPublicVenueInfo }) => getPublicVenueInfo(token).then(setInfo).catch((reason: unknown) => setError(apiErrorMessage(reason, '二维码无效'))))
  }, [token])
  const submit = async (values: Record<string, any>) => {
    if (!info || !values.photo?.file) {
      throw new Error('请选择照片')
    }
    const body = new FormData()
    Object.entries({ ...values, venue_id: info?.venue_id, form_token: info?.form_token }).forEach(([key, value]) => {
      if (key !== 'photo' && value != null) body.append(key, String(value))
    })
    body.append('photo', values.photo.file)
    const response = await fetch(resolveRuntimeApiUrl('/api/public/venue-visits'), { method: 'POST', body })
    if (!response.ok) {
      const payload = await readVenueErrorPayload(response)
      throw new Error(venueRegistrationErrorMessage(response.status, payload))
    }
    setDone(true)
  }
  if (error) return <div className="p-6"><Alert type="error" message={error} /></div>
  if (done) return <div className="p-6"><Alert type="success" message="登记成功" /></div>
  return (
    <div className="max-w-xl mx-auto p-6">
      <h2>{info?.name || '场所登记'}</h2>
      <Form form={form} layout="vertical" onFinish={values => submit(values).catch(reason => setError(reason.message))}>
        <Form.Item name="name" label="姓名" rules={[{ required: true }]}><Input /></Form.Item>
        <Form.Item name="identity_number" label="公民身份号码" rules={[{ required: true }]}><Input /></Form.Item>
        <Form.Item name="phone" label="手机号" rules={[{ required: true }]}><Input /></Form.Item>
        <Form.Item name="address" label="地址" rules={[{ required: true }]}><Input /></Form.Item>
        <Form.Item name="photo" label="照片" valuePropName="file" getValueFromEvent={event => event} rules={[{ required: true, message: '请选择照片' }]}>
          <Upload beforeUpload={() => false} maxCount={1} accept="image/jpeg,image/png,image/webp"><Button>选择照片</Button></Upload>
        </Form.Item>
        <Button type="primary" htmlType="submit" disabled={!info}>提交登记</Button>
      </Form>
    </div>
  )
}
