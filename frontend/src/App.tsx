import { lazy, Suspense, type ReactNode } from 'react'
import { Routes, Route, Navigate } from 'react-router-dom'
import { AuthProvider, useAuth } from './context/AuthContext'
import AppThemeProvider from './components/AppThemeProvider'
import DesktopTitleBar from './components/DesktopTitleBar'
import ClientUpdateCoordinator from './components/ClientUpdateCoordinator'
import MandatoryUpdateGate from './components/MandatoryUpdateGate'
import VersionUpdatedGate from './components/VersionUpdatedGate'
import ProtectedRoute from './components/ProtectedRoute'
import Layout from './components/Layout'
import SettingsLayout from './components/SettingsLayout'
import Dashboard from './pages/Dashboard'
import GridMembers from './pages/GridMembers'
import WeekendDuty from './pages/WeekendDuty'
import AttendanceCalendar from './pages/AttendanceCalendar'
import Communities from './pages/Communities'
import UserManagement from './pages/UserManagement'
import SystemSettings from './pages/SystemSettings'
import ServerMacSettings from './pages/ServerMacSettings'
import PersonalizationSettings from './pages/PersonalizationSettings'
import AccountSecuritySettings from './pages/AccountSecuritySettings'
import UpdateSettings from './pages/UpdateSettings'
import OperationsCenter from './pages/OperationsCenter'
import VisitSummary from './pages/VisitSummary'
import CodeSummary from './pages/CodeSummary'
import DataUploadCenter from './pages/DataUploadCenter'
import Login from './pages/Login'
import OfflineMode from './pages/OfflineMode'
import WorkLog from './pages/WorkLog'
import WorkLogDrafts from './pages/WorkLogDrafts'
import PermissionGroups from './pages/PermissionGroups'
import DepartmentManagement from './pages/DepartmentManagement'
import Profile from './pages/Profile'
import MobileTaskHome from './pages/MobileTaskHome'
import MobileTaskDetail from './pages/MobileTaskDetail'
import MobileTaskFlow from './pages/MobileTaskFlow'
import PoliceAddressManagement from './pages/PoliceAddressManagement'
import AddressConfirmation from './pages/AddressConfirmation'
import PoliceDispatchBatchDetail from './pages/PoliceDispatchBatchDetail'
import PoliceDispatchWorkbench from './pages/PoliceDispatchWorkbench'
import PublicProfile from './pages/PublicProfile'
import RoleDashboard from './pages/RoleDashboard'
import RegistryManagement from './pages/RegistryManagement'
import VenueCodeManagement, { PublicVenuePage } from './pages/VenueCodeManagement'
import ProcessCenter from './pages/ProcessCenter'
import AnalysisWorkbench from './pages/AnalysisWorkbench'
import WorkflowConfig from './pages/WorkflowConfig'
import FunctionModulesSettings from './pages/FunctionModulesSettings'
import useMobileViewport from './hooks/useMobileViewport'
import {
  canAccessFlowTaskWorkbench,
  shouldUseMobileTaskWorkbench,
  shouldUsePoliceDispatchWorkbench,
} from './utils/mobileTaskRouting'

const QrFormWorkbench = lazy(() => import('./pages/QrFormWorkbench'))
const DataQuery = lazy(() => import('./pages/DataQuery'))
const TaskFlowLab = lazy(() => import('./pages/TaskFlowLab'))
const ReteTaskFlowLab = lazy(() => import('./pages/ReteTaskFlowLab'))
const HelpCenter = lazy(() => import('./pages/HelpCenter'))

function LazyPage({ children }: { children: ReactNode }) {
  return (
    <Suspense fallback={<div className="app-card p-10 text-center text-[var(--app-text-secondary)]">正在加载页面…</div>}>
      {children}
    </Suspense>
  )
}

function QueryEntry() {
  const { user } = useAuth()
  const mobile = useMobileViewport()
  if (shouldUsePoliceDispatchWorkbench(user?.member?.position, mobile)) {
    return <Navigate to="/police-tasks" replace />
  }
  if (shouldUseMobileTaskWorkbench(user?.member?.position, mobile)) {
    return <Navigate to="/tasks" replace />
  }
  return <LazyPage><DataQuery /></LazyPage>
}

function MobileTaskFlowEntry() {
  const { user } = useAuth()
  if (!canAccessFlowTaskWorkbench(
    user?.member?.position,
    user?.role,
    user?.permission_groups?.map(group => group.code),
    user?.permissions,
  )) {
    return <Navigate to="/query" replace />
  }
  return <MobileTaskFlow key={user?.id} />
}

function MobileTaskHomeEntry() {
  const { user } = useAuth()
  return canAccessFlowTaskWorkbench(
    user?.member?.position,
    user?.role,
    user?.permission_groups?.map(group => group.code),
    user?.permissions,
  )
    ? <MobileTaskHome />
    : <Navigate to="/query" replace />
}

function DesktopSummaryRoute({ children }: { children: ReactNode }) {
  const mobile = useMobileViewport()
  return mobile ? <Navigate to="/" replace /> : <>{children}</>
}

function App() {
  const isDesktop = import.meta.env.VITE_DESKTOP_MODE === 'true'

  return (
    <AuthProvider>
      <AppThemeProvider>
        <div className={isDesktop ? 'desktop-window-shell' : undefined}>
          <DesktopTitleBar />
          <ClientUpdateCoordinator />
          <MandatoryUpdateGate>
            <VersionUpdatedGate />
            <div className={isDesktop ? 'desktop-app-content' : undefined}>
            <Routes>
          {/* 登录页不套 Layout */}
          <Route path="/login" element={<Login />} />
          <Route path="/offline" element={<OfflineMode />} />
          <Route path="/venue/:token" element={<PublicVenuePage />} />

          {/* 其他页面需要登录 */}
          <Route element={<ProtectedRoute />}>
            <Route element={<Layout />}>
              <Route path="/profile" element={<Profile />} />
              <Route path="/help" element={<LazyPage><HelpCenter /></LazyPage>} />
              <Route path="/people" element={<Navigate to="/grid-members" replace />} />
              <Route path="/people/:userId" element={<PublicProfile />} />
              <Route path="/" element={<RoleDashboard />} />
              <Route element={<ProtectedRoute requireRole="super_admin" requireModule="platform_admin" />}>
                <Route path="/settings/txdocs-monitor" element={<Navigate to="/data-upload?tab=external&panel=txdocs" replace />} />
                <Route path="/task-flow-lab" element={<LazyPage><TaskFlowLab /></LazyPage>} />
                <Route path="/task-flow-rete-lab" element={<LazyPage><ReteTaskFlowLab /></LazyPage>} />
              </Route>
              <Route element={<ProtectedRoute requireModule="community_police" requirePermission="online.summary.view" />}>
                <Route path="/summary" element={<DesktopSummaryRoute><Dashboard /></DesktopSummaryRoute>} />
              </Route>
              <Route element={<ProtectedRoute requireModule="community_police" />}>
                <Route element={<ProtectedRoute requirePermission="online.raw.view" />}>
                  <Route path="/query" element={<QueryEntry />} />
                  <Route path="/tasks/home" element={<MobileTaskHomeEntry />} />
                  <Route path="/tasks/*" element={<MobileTaskFlowEntry />} />
                </Route>
                <Route element={<ProtectedRoute requirePermission="online.raw.view" />}>
                  <Route path="/address-confirmation" element={<AddressConfirmation />} />
                </Route>
              </Route>
              <Route element={<ProtectedRoute requireModule="community_police" requirePermission="online.task.manage" />}>
                <Route path="/police-analysis/:parserType/:rowKey" element={<MobileTaskDetail mode="analysis" />} />
              </Route>
              <Route element={<ProtectedRoute requireModule="community_police" requirePermission="visit.summary.view" />}>
                <Route path="/visit-summary" element={<DesktopSummaryRoute><VisitSummary /></DesktopSummaryRoute>} />
                <Route path="/code-summary" element={<DesktopSummaryRoute><CodeSummary /></DesktopSummaryRoute>} />
              </Route>
              <Route element={<ProtectedRoute requireModule="community_police" requireAnyPermission={['police.dispatch.manage', 'workflow.ticket.handle', 'workflow.ticket.manage', 'registry.import.manage', 'registry.property.manage', 'online.task.manage', 'sync.trigger', 'qmf.registration.execute', 'visit.import', 'visit.source.manage', 'venue.manage']} />}>
                <Route path="/data-upload" element={<DataUploadCenter />} />
              </Route>
              <Route element={<ProtectedRoute requireModule="community_police" requirePermission="police.dispatch.manage" />}>
                <Route path="/police-tasks" element={<PoliceDispatchWorkbench />} />
                <Route path="/police-dispatch/batches/:batchId" element={<PoliceDispatchBatchDetail />} />
              </Route>
              <Route element={<ProtectedRoute requireModule="community_police" requireAnyPermission={['online.task.manage', 'police.dispatch.manage']} />}>
                <Route path="/police-analysis" element={<AnalysisWorkbench />} />
              </Route>
              <Route element={<ProtectedRoute requireModule="community_police" requirePermission="worklog.manage" />}>
                <Route path="/work-log" element={<WorkLog />} />
                <Route path="/work-log/drafts" element={<WorkLogDrafts />} />
              </Route>
              <Route element={<ProtectedRoute requirePermission="personnel.basic.view" />}>
                <Route path="/grid-members" element={<GridMembers />} />
              </Route>
              <Route element={<ProtectedRoute requireAnyPermission={["attendance.manage", "personnel.sensitive.view"]} />}>
                <Route path="/grid-members/attendance-calendar" element={<AttendanceCalendar />} />
              </Route>
              <Route element={<ProtectedRoute requirePermission="attendance.manage" />}>
                <Route path="/grid-members/weekend-duty" element={<WeekendDuty />} />
              </Route>
              <Route element={<ProtectedRoute requirePermission="community.view" />}>
                <Route path="/communities" element={<Communities />} />
              </Route>
              <Route element={<ProtectedRoute requireModule="community_police" requirePermission="police.address.manage" />}>
                <Route path="/police-addresses" element={<PoliceAddressManagement />} />
              </Route>
              <Route element={<ProtectedRoute requireModule="community_police" requirePermission="venue.view" />}>
                <Route path="/qr-codes" element={<VenueCodeManagement />} />
                <Route path="/qr-codes/workbench" element={<LazyPage><QrFormWorkbench /></LazyPage>} />
                <Route path="/qr-codes/workbench/:id" element={<LazyPage><QrFormWorkbench /></LazyPage>} />
                <Route path="/venue-codes" element={<Navigate to="/qr-codes" replace />} />
              </Route>
              <Route element={<ProtectedRoute requireModule="community_police" requirePermission="registry.property.view" />}>
                <Route path="/registry" element={<RegistryManagement />} />
              </Route>
              <Route path="/watch-people" element={<Navigate to="/registry" replace />} />
              <Route element={<ProtectedRoute requireModule="workflow" requirePermission="workflow.ticket.create" />}>
                <Route path="/workflow/scan" element={<ProcessCenter scanOnly />} />
              </Route>
              <Route element={<ProtectedRoute requireModule="workflow" requirePermission="workflow.ticket.view" />}>
                <Route path="/workflow" element={<ProcessCenter />} />
              </Route>
              {/* 用户管理仅超管 */}
              <Route element={<ProtectedRoute requireModule="platform_admin" requirePermission="user.manage" />}>
                <Route path="/users" element={<UserManagement />} />
              </Route>
              <Route element={<ProtectedRoute requireModule="platform_admin" requirePermission="permission.manage" />}>
                <Route path="/permission-groups" element={<PermissionGroups />} />
              </Route>
              <Route path="/department-management" element={<Navigate to="/settings/departments" replace />} />
              <Route element={<ProtectedRoute requireModule="platform_admin" requirePermission="ops.manage" />}>
                <Route path="/operations" element={<OperationsCenter />} />
                <Route path="/settings/operations" element={<Navigate to="/operations" replace />} />
              </Route>

              <Route path="/settings" element={<SettingsLayout />}>
                <Route index element={<Navigate to="/settings/personalization" replace />} />
                <Route path="account-security" element={<AccountSecuritySettings />} />
                <Route path="personalization" element={<PersonalizationSettings />} />
                <Route path="updates" element={<UpdateSettings />} />
                <Route element={<ProtectedRoute requireModule="platform_admin" requirePermission="system.manage" />}>
                  <Route path="system" element={<SystemSettings />} />
                </Route>
                <Route element={<ProtectedRoute requireModule="platform_admin" />}>
                  <Route element={<ProtectedRoute requirePermission="system.server_mac.manage" />}>
                  <Route path="server-mac" element={<ServerMacSettings />} />
                  </Route>
                </Route>
                <Route element={<ProtectedRoute requireModule="platform_admin" requirePermission="workflow.config.manage" />}>
                  <Route path="workflow" element={<WorkflowConfig />} />
                </Route>
                <Route element={<ProtectedRoute requirePermission="community.manage" />}>
                  <Route path="departments" element={<DepartmentManagement />} />
                </Route>
                <Route element={<ProtectedRoute requirePermission="module.access.manage" />}>
                  <Route path="function-modules" element={<FunctionModulesSettings />} />
                </Route>
              </Route>
            </Route>
          </Route>

          <Route path="*" element={<Navigate to="/" replace />} />
            </Routes>
            </div>
          </MandatoryUpdateGate>
        </div>
      </AppThemeProvider>
    </AuthProvider>
  )
}

export default App
