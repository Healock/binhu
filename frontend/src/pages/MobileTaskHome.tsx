import { ReloadOutlined, RightOutlined } from '@ant-design/icons'
import { Alert, Button, Segmented, Skeleton } from 'antd'
import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import {
  formatUTCTime,
  getMobileTaskHome,
  type MobileTaskHomeData,
  type MobileTaskScope,
} from '../api/client'
import { sortMobileTaskBusinesses } from '../utils/mobileTasks'
import { useAuth } from '../context/AuthContext'
import { isFlowTaskElevated } from '../utils/mobileTaskRouting'

function metricValue(value: number | null, snapshotAvailable: boolean) {
  if (!snapshotAvailable || value === null) return '—'
  return String(value)
}

function formatSyncTime(value: string | null, timezone: string) {
  if (!value) return '尚无成功同步'
  return formatUTCTime(value, timezone)
}

export default function MobileTaskHome() {
  const navigate = useNavigate()
  const { user, systemTimezone } = useAuth()
  const adminMode = isFlowTaskElevated(
    user?.member?.position,
    user?.role,
    user?.permission_groups?.map(group => group.code),
    user?.permissions,
  )
  const [scope, setScope] = useState<MobileTaskScope>(adminMode ? 'all' : 'mine')
  const [data, setData] = useState<MobileTaskHomeData | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      setData(await getMobileTaskHome(scope))
    } catch (reason: any) {
      setError(reason?.response?.data?.detail || reason?.message || '任务首页读取失败')
    } finally {
      setLoading(false)
    }
  }, [scope])

  useEffect(() => { void load() }, [load])

  if (loading && !data) {
    return <div className="app-card p-5"><Skeleton active paragraph={{ rows: 8 }} /></div>
  }

  return (
    <div className="mobile-task-page">
      {error && <Alert type="error" showIcon message={error} action={<Button size="small" onClick={() => void load()}>重试</Button>} />}

      {data && (
        <>
          <section className="mobile-task-hero">
            <div className="flex items-start justify-between gap-3">
              <div>
                <div className="flex flex-wrap gap-x-3 text-sm text-white/75"><span>{data.admin_mode ? '全所流口岗' : data.person.community}</span><span>{data.person.position}</span></div>
                <h1 className="mt-1 text-xl font-semibold text-white">{data.admin_mode ? '流口岗任务概览' : `${data.person.name}，今天待核查`}</h1>
              </div>
              <Button
                type="text"
                aria-label="刷新任务首页"
                icon={<ReloadOutlined />}
                className="mobile-task-hero__refresh"
                loading={loading}
                onClick={() => void load()}
              />
            </div>

            <div className="mt-5 flex items-end gap-2">
              <strong className="text-5xl font-semibold leading-none text-white">{data.personal.pending}</strong>
              <span className="pb-1 text-sm text-white/70">条{data.admin_mode ? '全所任务' : '我的任务'}</span>
            </div>

            <div className="mobile-task-hero__metrics">
              <div><span>今日新下发</span><strong>{metricValue(data.personal.new_today, data.daily_snapshot_available)}</strong></div>
              <div><span>昨日结转</span><strong>{metricValue(data.personal.carryover_today, data.daily_snapshot_available)}</strong></div>
              <div><span>今日已完成</span><strong>{metricValue(data.personal.completed_today, data.daily_snapshot_available)}</strong></div>
            </div>

            <div className="mobile-task-hero__footer">
              <span>{data.admin_mode ? '全所' : '本社区'}待核查 {data.community.pending} 条</span>
              <span>最近同步 {formatSyncTime(data.last_success_at, systemTimezone)}</span>
            </div>
          </section>

          {!data.daily_snapshot_available && (
            <Alert
              type="info"
              showIcon
              message="今天尚无同步快照"
              description="待核查读取当前在线来源；新下发、结转和今日完成将在同步后显示。"
            />
          )}

          <section>
            <div className="mb-3 flex items-center justify-between gap-3">
              <div>
                <h2 className="text-lg font-semibold text-[var(--app-text-strong)]">业务待办</h2>
                <p className="mt-0.5 text-xs text-[var(--app-text-secondary)]">
                  {data.admin_mode
                    ? '查看全所流口岗任务'
                    : scope === 'mine' ? '只看分配给我的任务' : `查看${data.person.community}社区全部任务`}
                </p>
              </div>
              {data.admin_mode ? (
                <span className="mobile-task-badge">全所</span>
              ) : (
                <Segmented
                  className="mobile-task-scope-switch"
                  value={scope}
                  onChange={value => setScope(value as MobileTaskScope)}
                  options={[{ label: '我的', value: 'mine' }, { label: '本社区', value: 'community' }]}
                />
              )}
            </div>

            <div className="mobile-task-business-list">
              {sortMobileTaskBusinesses(data.businesses).map(item => (
                <div
                  key={item.parser_type}
                  role="button"
                  tabIndex={0}
                  className={`mobile-task-business-card cursor-pointer${item.pending === 0 ? ' is-empty' : ''}`}
                  onClick={() => navigate(`/tasks?type=${encodeURIComponent(item.parser_type)}&scope=${scope}`)}
                  onKeyDown={event => {
                    if (event.key === 'Enter' || event.key === ' ') {
                      event.preventDefault()
                      navigate(`/tasks?type=${encodeURIComponent(item.parser_type)}&scope=${scope}`)
                    }
                  }}
                >
                  <div className="min-w-0 flex-1 text-left">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-semibold text-[var(--app-text-strong)]">{item.label}</span>
                      {!item.source_ready && <span className="mobile-task-badge is-warning">等待同步</span>}
                      {item.review > 0 && (
                        <button
                          type="button"
                          className="mobile-task-badge mobile-task-review-badge is-danger"
                          onClick={event => {
                            event.stopPropagation()
                            navigate(`/tasks?type=${encodeURIComponent(item.parser_type)}&scope=${scope}&status=review`)
                          }}
                          onKeyDown={event => event.stopPropagation()}
                        >
                          需复核 {item.review}
                        </button>
                      )}
                    </div>
                    <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-[var(--app-text-secondary)]">
                      <span>未开始 {item.unchecked}</span>
                      <span>待补结果 {item.checked}</span>
                      <span>已完成 {item.completed}</span>
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <strong className="text-2xl font-semibold text-[var(--app-primary)]">{item.pending}</strong>
                    <RightOutlined className="text-[var(--app-text-muted)]" />
                  </div>
                </div>
              ))}
            </div>
          </section>
        </>
      )}
    </div>
  )
}
