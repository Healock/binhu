import { Link, Navigate, Outlet, useLocation } from 'react-router-dom'
import { useAuth } from '../context/AuthContext'
import { workflowQrLogin, workflowQrToken } from '../utils/workflowQr'
import type { PermissionCode, Role } from '../types'

interface Props {
  requireRole?: Role
  requireRoles?: Role[]
  requirePermission?: PermissionCode
  requireAnyPermission?: PermissionCode[]
  requireModule?: string
}

export default function ProtectedRoute({ requireRole, requireRoles, requirePermission, requireAnyPermission, requireModule }: Props) {
  const { user, loading, environment } = useAuth()
  const location = useLocation()

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-screen">
        <span className="text-gray-400 text-sm">加载中...</span>
      </div>
    )
  }

  if (!user) {
    const qr = location.pathname === "/workflow/scan" ? workflowQrToken(location.search) : null
    return <Navigate to={qr ? workflowQrLogin(qr) : "/login"} replace />
  }

  const matchesPrefix = (prefix: string) => (
    prefix === '/' ? location.pathname === '/' : (
      location.pathname === prefix || location.pathname.startsWith(`${prefix}/`)
    )
  )
  const registeredRoute = Object.entries(user.available_module_routes || {})
    .flatMap(([moduleId, routes]) => routes.map(route => ({ moduleId, route })))
    .filter(item => matchesPrefix(item.route))
    .sort((a, b) => b.route.length - a.route.length)[0]?.moduleId
  const pathModule = requireModule || registeredRoute
  if (pathModule && !user.available_modules?.includes(pathModule)) {
    return <AccessDenied title="当前账号所属单位未开通该功能模块，请联系管理员确认模块归属和权限。" />
  }

  if (environment !== 'production' && environment !== 'shadow' && user.password_is_temporary && location.pathname !== '/settings/account-security') {
    const qr = location.pathname === '/workflow/scan' ? workflowQrToken(location.search) : null
    return <Navigate to={qr ? `/settings/account-security?workflow_qr=${qr}` : '/settings/account-security'} replace />
  }

  if (
    (requireRole && user.role !== requireRole)
    || (requireRoles && !requireRoles.includes(user.role))
  ) {
    return <AccessDenied title="当前账号没有访问该页面的岗位权限。" />
  }
  if (requirePermission && !user.permissions?.includes(requirePermission)) {
    return <AccessDenied title={`当前账号缺少功能权限：${requirePermission}`} />
  }
  if (
    requireAnyPermission?.length
    && !requireAnyPermission.some(permission => user.permissions?.includes(permission))
  ) {
    return <AccessDenied title="当前账号没有满足该页面要求的功能权限。" />
  }

  return <Outlet />
}

function AccessDenied({ title }: { title: string }) {
  return (
    <div className="flex min-h-[60vh] items-center justify-center px-4">
      <div className="w-full max-w-md rounded-xl border border-amber-200 bg-amber-50 p-6 text-center shadow-sm dark:border-amber-900/60 dark:bg-amber-950/20">
        <div className="text-lg font-semibold text-amber-900 dark:text-amber-200">无权访问</div>
        <p className="mt-2 text-sm text-amber-800 dark:text-amber-300">{title}</p>
        <p className="mt-2 text-xs text-amber-700/80 dark:text-amber-300/80">如需开通，请联系管理员，并说明你要访问的页面。</p>
        <div className="mt-5 flex justify-center gap-2">
          <button type="button" className="rounded-md border border-amber-300 px-3 py-1.5 text-sm text-amber-900 hover:bg-amber-100 dark:border-amber-700 dark:text-amber-200 dark:hover:bg-amber-900/30" onClick={() => window.history.back()}>返回上一页</button>
          <Link className="rounded-md bg-amber-700 px-3 py-1.5 text-sm text-white hover:bg-amber-800" to="/">返回首页</Link>
        </div>
      </div>
    </div>
  )
}
