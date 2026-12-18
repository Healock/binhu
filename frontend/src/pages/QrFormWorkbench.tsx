import { useEffect, useState } from 'react'
import { Alert, Button, Checkbox, Input, Modal, Select, Space, Tag, message } from 'antd'
import { ArrowDownOutlined, ArrowUpOutlined, CopyOutlined, DeleteOutlined, PlusOutlined } from '@ant-design/icons'
import { Link, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { apiErrorMessage, customQrFormsApi, type CustomQrField, type CustomQrFieldType, type CustomQrSchema } from '../api/client'
import { PageHeader, Panel } from '../components/ui'
import { useAuth } from '../context/AuthContext'
import './QrFormWorkbench.css'

const fieldTypes: Record<CustomQrFieldType, string> = {
  text: '单行文本', textarea: '多行文本', number: '数字', single: '单选', multiple: '多选', date: '日期', cascade: '两级下拉', photo: '照片',
}
const themeColors = { blue: '#1668dc', green: '#087744', slate: '#475569' }
const themeOptions = [{ value: 'blue', label: '蓝色' }, { value: 'green', label: '绿色' }, { value: 'slate', label: '石板灰' }] as const
const newId = () => `f_${Array.from(crypto.getRandomValues(new Uint8Array(12)), value => value.toString(16).padStart(2, '0')).join('')}`
const field = (label: string, type: CustomQrFieldType, required = false): CustomQrField => ({ id: newId(), label, type, help: '', options: [], required })
const lines = (text = '') => text.split(/\r?\n/).map(value => value.trim()).filter(Boolean)
const encodeGroups = (groups: CustomQrField['groups']) => (groups || []).map(group => `${group.label}：${group.options.join('、')}`).join('\n')
const decodeGroups = (text: string) => lines(text).map(line => {
  const cut = line.search(/[：:]/)
  return cut === -1 ? { label: line, options: [] } : { label: line.slice(0, cut).trim(), options: line.slice(cut + 1).split(/[、，,]/).map(value => value.trim()) }
})
type EditorField = CustomQrField & { optionLines: string; groupLines: string }
type EditorSchema = Omit<CustomQrSchema, 'fields'> & { fields: EditorField[] }
function editField(value: CustomQrField): EditorField { return { ...value, optionLines: value.options.join('\n'), groupLines: encodeGroups(value.groups) } }
function startDraft(template: string | null): EditorSchema {
  const empty = { title: '', description: '', theme: 'blue' as const, completion_message: '提交成功', fields: [] }
  if (template === 'venue') return { ...empty, title: '场所登记', fields: [field('姓名', 'text', true), field('到访事由', 'textarea', true), field('到访日期', 'date')].map(editField) }
  if (template === 'house-photo') return { ...empty, title: '门牌照片收集', fields: [
    { ...field('选择小区和房号', 'cascade', true), groups: [{ label: '示例小区', options: ['示例房号'] }] }, field('门牌照片', 'photo', true),
  ].map(editField) }
  return empty
}
function schemaFrom(draft: EditorSchema): CustomQrSchema {
  return { ...draft, fields: draft.fields.map(({ optionLines, groupLines, ...item }) => ({ ...item,
    options: item.type === 'single' || item.type === 'multiple' ? lines(optionLines) : [],
    groups: item.type === 'cascade' ? decodeGroups(groupLines) : [],
  })) }
}

function PhonePreview({ schema, complete }: { schema: CustomQrSchema; complete: boolean }) {
  const [answers, setAnswers] = useState<Record<string, unknown>>({})
  const visible = new Set<string>()
  return <div className="qr-phone-preview" style={{ borderTopColor: themeColors[schema.theme || 'blue'] }}>
    <h3>{schema.title || '未命名表单'}</h3>
    {complete ? <Alert type="success" showIcon message={schema.completion_message || '提交成功'} /> : <>
      {schema.description && <p className="whitespace-pre-wrap">{schema.description}</p>}
      {schema.fields.map(item => {
        const rule = item.show_when
        if (rule && (!visible.has(rule.field_id) || answers[rule.field_id] !== rule.equals)) return null
        visible.add(item.id)
        const change = (value: unknown) => setAnswers(previous => ({ ...previous, [item.id]: value }))
        const id = `preview-${item.id}`
        const group = item.groups?.find(candidate => candidate.label === (answers[item.id] as string[] | undefined)?.[0])
        return <div key={item.id} className="qr-preview-field">
          <label id={`${id}-label`} htmlFor={item.type === 'multiple' ? undefined : id}>{item.label}{item.required && ' *'}</label>
          {item.help && <small>{item.help}</small>}
          {item.type === 'cascade' ? <><Select id={id} placeholder="请选择第一级" value={group?.label} options={item.groups?.filter(option => option.label).map(option => ({ label: option.label, value: option.label }))} onChange={value => change([value, ''])} />
            <Select aria-label={`${item.label}第二级`} disabled={!group} placeholder="请选择第二级" value={(answers[item.id] as string[] | undefined)?.[1] || undefined} options={group?.options.filter(Boolean).map(value => ({ value }))} onChange={value => change([group?.label, value])} /></> :
            item.type === 'single' ? <Select id={id} allowClear placeholder="请选择" options={item.options.map(value => ({ value }))} onChange={change} /> :
            item.type === 'multiple' ? <Checkbox.Group aria-labelledby={`${id}-label`} options={item.options} /> :
            item.type === 'textarea' ? <Input.TextArea id={id} /> :
            item.type === 'photo' ? <input id={id} type="file" accept="image/jpeg,image/png,image/webp" capture="environment" /> :
            <Input id={id} type={item.type === 'date' ? 'date' : 'text'} inputMode={item.type === 'number' ? 'decimal' : undefined} />}
        </div>
      })}
      <Button type="primary" disabled>提交</Button>
    </>}
  </div>
}

export default function QrFormWorkbench() {
  const { user } = useAuth()
  const canManage = Boolean(user?.permissions.includes('venue.manage'))
  const { id } = useParams()
  const [query] = useSearchParams()
  const template = query.get('template')
  const navigate = useNavigate()
  const location = useLocation()
  const [draft, setDraft] = useState(() => startDraft(template))
  const [revision, setRevision] = useState(0)
  const [loading, setLoading] = useState(Boolean(id))
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [loadError, setLoadError] = useState('')
  const [selection, setSelection] = useState<string | null>(null)
  const [dragged, setDragged] = useState<string | null>(null)
  const [preview, setPreview] = useState<'phone' | 'complete' | null>(null)
  const selectedIndex = draft.fields.findIndex(item => item.id === selection)
  const selected = draft.fields[selectedIndex]
  const controllerOptions = draft.fields.slice(0, selectedIndex).filter(item => item.type === 'single' && lines(item.optionLines).length)
  const controlling = controllerOptions.find(item => item.id === selected?.show_when?.field_id)
  useEffect(() => {
    if (!canManage) return
    let active = true
    setError(typeof location.state?.publishError === 'string' ? location.state.publishError : ''); setLoadError(''); setSelection(null)
    if (!id) { setDraft(startDraft(template)); setRevision(0); setLoading(false); return }
    setLoading(true)
    void customQrFormsApi.get(Number(id)).then(result => {
      if (!active) return
      setDraft({ ...result.draft, fields: result.draft.fields.map(editField) })
      setRevision(result.revision)
    }).catch(reason => { if (active) setLoadError(apiErrorMessage(reason, '草稿读取失败，请返回列表后重试')) })
      .finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [canManage, id, template])
  function patch(values: Partial<EditorField>) {
    setDraft(current => ({ ...current, fields: current.fields.map(item => item.id === selection ? { ...item, ...values } : item) }))
  }
  function add(type: CustomQrFieldType) {
    if (draft.fields.length >= 30) return
    const item = editField(field(fieldTypes[type], type))
    setDraft(current => ({ ...current, fields: [...current.fields, item] }))
    setSelection(item.id)
  }
  function move(source: number, target: number) {
    if (source < 0 || target < 0 || source === target || target >= draft.fields.length) return
    const fields = [...draft.fields]
    const [item] = fields.splice(source, 1)
    fields.splice(target, 0, item)
    const positions = new Map(fields.map((entry, index) => [entry.id, index]))
    if (fields.some((entry, index) => entry.show_when && (positions.get(entry.show_when.field_id) ?? index) >= index)) {
      message.warning('触发条件的单选字段必须排在受控字段之前')
      return
    }
    setDraft(current => ({ ...current, fields }))
  }
  function duplicate() {
    if (!selected || draft.fields.length >= 30) return
    const item = { ...selected, id: newId(), label: `${selected.label.slice(0, 77)} 副本` }
    const fields = [...draft.fields]
    fields.splice(selectedIndex + 1, 0, item)
    setDraft(current => ({ ...current, fields })); setSelection(item.id)
  }
  async function save(publish: boolean) {
    if (saving) return
    setSaving(true); setError('')
    try {
      const outgoing = schemaFrom(draft)
      if (!outgoing.title.trim() || outgoing.fields.some(item => !item.label.trim())) throw Error('请填写表单标题和字段名称')
      if (publish && !outgoing.fields.length) throw Error('请至少添加一个字段后再发布')
      if (outgoing.fields.some(item => item.type === 'cascade' && (!item.groups?.length || item.groups.some(group => !group.label || !group.options.length || group.options.some(option => !option))))) throw Error('两级下拉请按“小区：房号一、房号二”填写，每行一个小区')
      if (outgoing.fields.some(item => (item.type === 'single' || item.type === 'multiple') && !item.options.length)) throw Error('请填写单选或多选字段的选项')
      let savedId = Number(id)
      let savedRevision = revision + 1
      if (id) await customQrFormsApi.edit(savedId, revision, outgoing)
      else { savedId = (await customQrFormsApi.create(outgoing)).id; savedRevision = 1 }
      setRevision(savedRevision)
      if (publish) {
        try { await customQrFormsApi.changeState(savedId, savedRevision, 'publish') }
        catch (reason) {
          if (!id) navigate(`/qr-codes/workbench/${savedId}`, { replace: true, state: { publishError: apiErrorMessage(reason, '草稿已保存，发布失败；请重试') } })
          else setError(apiErrorMessage(reason, '草稿已保存，发布失败；请重试'))
          return
        }
      }
      message.success(publish ? '二维码已发布' : '草稿已保存')
      navigate('/qr-codes')
    } catch (reason) { setError(apiErrorMessage(reason, '保存失败，请检查字段、选项和显示规则')) }
    finally { setSaving(false) }
  }
  if (!canManage) return <Alert type="error" showIcon message="当前账号没有管理二维码的权限，请联系管理员" />
  return <div className="app-page qr-workbench">
    <PageHeader title="表单工作台" />
    <Space wrap><Link to="/qr-codes">返回二维码管理</Link><Button onClick={() => setPreview('phone')} disabled={loading || !!loadError}>手机预览</Button><Button onClick={() => setPreview('complete')} disabled={loading || !!loadError}>完成页预览</Button>
      <Button onClick={() => void save(false)} loading={saving} disabled={loading || !!loadError}>保存草稿</Button><Button type="primary" loading={saving} disabled={loading || !!loadError} onClick={() => Modal.confirm({ title: '发布当前表单？', content: '原有二维码会打开新版表单，历史填报仍按原版本查看。', onOk: () => save(true) })}>发布</Button></Space>
    {(error || loadError) && <Alert type="error" showIcon message={error || loadError} />}
    {loading ? <Alert type="info" message="正在加载草稿…" /> : !loadError && <div className="qr-workbench-columns">
      <Panel title="字段库与大纲"><div className="qr-editor-stack">
        <div className="qr-field-library">{Object.entries(fieldTypes).map(([type, label]) => <Button key={type} disabled={draft.fields.length >= 30} icon={<PlusOutlined />} onClick={() => add(type as CustomQrFieldType)}>{label}</Button>)}</div>
        <ol className="qr-outline">{draft.fields.map((item, index) => <li key={item.id}><Button type={selection === item.id ? 'primary' : 'text'} block onClick={() => setSelection(item.id)}>{index + 1}. {item.label || '未命名字段'}</Button></li>)}</ol>
      </div></Panel>
      <Panel title="表单画布"><div className="qr-editor-stack">
        <label className="qr-editor-control">表单标题<Input value={draft.title} maxLength={100} onChange={event => setDraft({ ...draft, title: event.target.value })} /></label>
        <label className="qr-editor-control">表单说明<Input.TextArea value={draft.description} maxLength={1000} onChange={event => setDraft({ ...draft, description: event.target.value })} /></label>
        {!draft.fields.length && <Alert type="info" message="从字段库添加字段" />}
        {draft.fields.map((item, index) => <div className="qr-canvas-field" data-selected={selection === item.id} key={item.id} draggable onDragStart={event => { event.dataTransfer.setData('text/plain', item.id); setDragged(item.id) }} onDragEnd={() => setDragged(null)} onDragOver={event => { if (dragged) event.preventDefault() }} onDrop={event => { event.preventDefault(); if (dragged) move(draft.fields.findIndex(entry => entry.id === dragged), index); setDragged(null) }}>
          <Button type="text" className="qr-select-field" onClick={() => setSelection(item.id)}>{item.label || '未命名字段'}{item.required && ' *'}</Button><Tag>{fieldTypes[item.type]}</Tag>
          <Space><Button size="small" icon={<ArrowUpOutlined />} aria-label={`上移第 ${index + 1} 项`} disabled={index === 0} onClick={() => move(index, index - 1)} /><Button size="small" icon={<ArrowDownOutlined />} aria-label={`下移第 ${index + 1} 项`} disabled={index === draft.fields.length - 1} onClick={() => move(index, index + 1)} /></Space>
        </div>)}
      </div></Panel>
      <Panel title="属性、规则与主题"><div className="qr-editor-stack">
        {selected && <section key={selected.id} className="qr-editor-stack" aria-label="字段属性">
          <label className="qr-editor-control">字段名称<Input maxLength={80} value={selected.label} onChange={event => patch({ label: event.target.value })} /></label>
          <label className="qr-editor-control">填写说明<Input maxLength={300} value={selected.help} onChange={event => patch({ help: event.target.value })} /></label>
          <Checkbox checked={selected.required} onChange={event => patch({ required: event.target.checked })}>必填</Checkbox>
          {(selected.type === 'single' || selected.type === 'multiple') && <label className="qr-editor-control">选项<Input.TextArea rows={4} value={selected.optionLines} placeholder="每行一个选项" onChange={event => patch({ optionLines: event.target.value })} /></label>}
          {selected.type === 'cascade' && <label className="qr-editor-control">批量编辑两级选项<Input.TextArea rows={6} value={selected.groupLines} placeholder="示例小区：1幢101、1幢102" onChange={event => patch({ groupLines: event.target.value })} /></label>}
          {selected.type === 'photo' && <Alert type="info" message="每个照片字段可上传一张 JPEG、PNG 或 WebP 照片，最大 10 MB。" />}
          <label className="qr-editor-control">显示条件<Select aria-label="显示条件" value={selected.show_when?.field_id || ''} options={[{ value: '', label: '始终显示' }, ...controllerOptions.map(item => ({ label: item.label, value: item.id }))]} onChange={value => patch({ show_when: value ? { field_id: value, equals: lines(controllerOptions.find(item => item.id === value)?.optionLines)[0] } : null })} /></label>
          {selected.show_when && <label className="qr-editor-control">当答案为<Select aria-label="当答案为" value={selected.show_when.equals} options={lines(controlling?.optionLines).map(value => ({ value }))} onChange={value => patch({ show_when: { field_id: selected.show_when!.field_id, equals: value } })} /></label>}
          <Space wrap><Button icon={<CopyOutlined />} disabled={draft.fields.length >= 30} onClick={duplicate}>复制字段</Button><Button danger icon={<DeleteOutlined />} onClick={() => {
            if (draft.fields.some(item => item.show_when?.field_id === selected.id)) { message.warning('请先解除其他字段对本字段的显示条件'); return }
            setDraft({ ...draft, fields: draft.fields.filter(item => item.id !== selected.id) }); setSelection(null)
          }}>删除字段</Button></Space>
        </section>}
        <label className="qr-editor-control">主题<Select aria-label="主题" value={draft.theme || 'blue'} options={[...themeOptions]} onChange={value => setDraft({ ...draft, theme: value })} /></label>
        <label className="qr-editor-control">完成页文案<Input.TextArea maxLength={300} value={draft.completion_message || ''} onChange={event => setDraft({ ...draft, completion_message: event.target.value })} /></label>
      </div></Panel>
    </div>}
    <Modal open={preview !== null} title={preview === 'complete' ? '完成页预览' : '手机预览'} width={420} footer={null} onCancel={() => setPreview(null)} destroyOnHidden>{preview && <PhonePreview schema={schemaFrom(draft)} complete={preview === 'complete'} />}</Modal>
  </div>
}
