import { lazy, Suspense } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom'
import { Toaster } from '@/components/ui/sonner'
import { TooltipProvider } from '@/components/ui/tooltip'
import { AppDirection } from '@/components/app-direction'
import { ThemeProvider } from '@/components/theme-provider'
import { AuthProvider } from '@/contexts/auth-provider'
import { WorkspaceProvider } from '@/contexts/workspace-provider'
import { CollectionFilterProvider } from '@/contexts/collection-filter-provider'
import { SidebarStateProvider } from '@/contexts/sidebar-state-provider'
import { useCrossTabRefresh } from '@/hooks/use-cross-tab-refresh'
import { ProtectedRoute } from '@/components/protected-route'
import { AdminRoute } from '@/components/admin-route'
import { AgentsRoute } from '@/components/agents-route'
import { PluginsRoute } from '@/components/plugins-route'
import { ModuleRoute } from '@/components/module-route'
import { FinancialMonthRoute } from '@/components/financial-month-route'
import { AppLayout } from '@/components/app-layout'
import { lazyWithPreload } from '@/lib/lazy-with-preload'

const SetupPage = lazy(() => import('@/pages/setup'))
const LoginPage = lazy(() => import('@/pages/login'))
const RegisterPage = lazy(() => import('@/pages/register'))
const ForgotPasswordPage = lazy(() => import('@/pages/forgot-password'))
const ResetPasswordPage = lazy(() => import('@/pages/reset-password'))
const DashboardPage = lazyWithPreload(() => import('@/pages/dashboard'))
// A signed-in reload of the home page fetches its code alongside the session
// check, instead of a round trip after the shell renders, and renders it
// without suspending once the session is back.
if (typeof window !== 'undefined' && window.location.pathname === '/' && localStorage.getItem('token')) {
  DashboardPage.preload().catch(() => undefined)
}
const TransactionsPage = lazy(() => import('@/pages/transactions'))
const AccountsPage = lazy(() => import('@/pages/accounts'))
const AccountDetailPage = lazy(() => import('@/pages/account-detail'))
const ImportPage = lazy(() => import('@/pages/import'))
const NotificationsPage = lazy(() => import('@/pages/notifications'))
const BackupPage = lazy(() => import('@/pages/backups'))
const RulesPage = lazy(() => import('@/pages/rules'))
const CategoriesPage = lazy(() => import('@/pages/categories'))
const CollectionsPage = lazy(() => import('@/pages/collections'))
const BudgetsPage = lazy(() => import('@/pages/budgets'))
const RecurringPage = lazy(() => import('@/pages/recurring'))
const GoalsPage = lazy(() => import('@/pages/goals'))
const AssetsPage = lazy(() => import('@/pages/assets'))
const ReportsPage = lazy(() => import('@/pages/reports'))
const PayeesPage = lazy(() => import('@/pages/payees'))
const GroupsPage = lazy(() => import('@/pages/groups'))
const GroupDetailPage = lazy(() => import('@/pages/group-detail'))
const AdminSettingsPage = lazy(() => import('@/pages/admin/settings'))
const AgentsListPage = lazy(() => import('@/pages/agents-list'))
const PluginsPage = lazy(() => import('@/pages/plugins'))
const PluginDetailPage = lazy(() => import('@/pages/plugin-detail'))
const AgentDetailPage = lazy(() => import('@/pages/agent-detail'))
const AgentConnectionsPage = lazy(() => import('@/pages/agent-connections'))
const InvoicesPage = lazy(() => import('@/pages/invoices'))
const InvoiceSchedulesPage = lazy(() => import('@/pages/invoice-schedules'))
const InvoiceScheduleDetailPage = lazy(() => import('@/pages/invoice-schedule-detail'))
const ProductsPage = lazy(() => import('@/pages/products'))
const FiscalDocumentsPage = lazy(() => import('@/pages/fiscal-documents'))
const FiscalSetupPage = lazy(() => import('@/pages/fiscal-setup'))
const InvoiceDetailPage = lazy(() => import('@/pages/invoice-detail'))
const SharedInvoicePage = lazy(() => import('@/pages/shared-invoice'))
const InvitationPage = lazy(() => import('@/pages/invitation'))
const WorkspaceSettingsPage = lazy(() => import('@/pages/workspace-settings'))
const OAuthCallbackPage = lazy(() => import('@/pages/oauth-callback'))
const PluginOAuthCallbackPage = lazy(() => import('@/pages/plugin-oauth-callback'))
const OIDCCallbackPage = lazy(() => import('@/pages/oidc-callback'))

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 1000 * 60 * 5,
      retry: 1,
    },
  },
})

function LoadingFallback() {
  return (
    <div className="flex items-center justify-center min-h-[50vh]">
      <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary" />
    </div>
  )
}

/**
 * Renders nothing; exists so `useCrossTabRefresh` can run where the
 * `queryClient` is in scope: lists change in another tab and this tab
 * refetches instead of serving the stale cache (issue #763).
 */
function CrossTabRefresh() {
  useCrossTabRefresh()
  return null
}

function App() {
  return (
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <CrossTabRefresh />
        <AppDirection>
        <TooltipProvider>
        <BrowserRouter>
          <AuthProvider>
            <WorkspaceProvider>
            <Suspense fallback={<LoadingFallback />}>
              <Routes>
                <Route path="/setup" element={<SetupPage />} />
                <Route path="/login" element={<LoginPage />} />
                <Route path="/auth/oidc/callback" element={<OIDCCallbackPage />} />
                <Route path="/register" element={<RegisterPage />} />
                {/* Password recovery: the link the email carries lands on
                    /reset-password?token=..., outside the protected routes. */}
                <Route path="/forgot-password" element={<ForgotPasswordPage />} />
                <Route path="/reset-password" element={<ResetPasswordPage />} />
                {/* A client opening a link the sender shared. Deliberately
                    outside ProtectedRoute and outside AppLayout: the
                    recipient has no account, and the token is the whole
                    credential. */}
                <Route path="/i/:token" element={<SharedInvoicePage />} />
                {/* A workspace invitation link (ADR 0062): the invitee may
                    have no account yet, so it sits outside ProtectedRoute
                    and accepts once they sign in or create one. */}
                <Route path="/invitation" element={<InvitationPage />} />
                <Route
                  element={
                    <ProtectedRoute>
                      <CollectionFilterProvider>
                        <SidebarStateProvider>
                          <AppLayout />
                        </SidebarStateProvider>
                      </CollectionFilterProvider>
                    </ProtectedRoute>
                  }
                >
                  <Route path="/" element={<FinancialMonthRoute><DashboardPage /></FinancialMonthRoute>} />
                  <Route path="/transactions" element={<ModuleRoute module="transactions"><FinancialMonthRoute><TransactionsPage /></FinancialMonthRoute></ModuleRoute>} />
                  <Route path="/accounts" element={<ModuleRoute module="accounts"><AccountsPage /></ModuleRoute>} />
                  <Route path="/accounts/:id" element={<ModuleRoute module="accounts"><FinancialMonthRoute><AccountDetailPage /></FinancialMonthRoute></ModuleRoute>} />
                  <Route path="/oauth/callback" element={<OAuthCallbackPage />} />
                  <Route path="/enable-banking" element={<OAuthCallbackPage />} />
                  <Route path="/import" element={<ModuleRoute module="import"><ImportPage /></ModuleRoute>} />
                  <Route path="/backup" element={<Navigate to="/backups" replace />} />
                  <Route path="/notifications" element={<NotificationsPage />} />
                  <Route path="/backups" element={<BackupPage />} />
                  <Route path="/rules" element={<ModuleRoute module="rules"><RulesPage /></ModuleRoute>} />
                  <Route path="/categories" element={<ModuleRoute module="categories"><CategoriesPage /></ModuleRoute>} />
                  <Route path="/collections" element={<CollectionsPage />} />
                  <Route path="/budgets" element={<ModuleRoute module="budgets"><FinancialMonthRoute><BudgetsPage /></FinancialMonthRoute></ModuleRoute>} />
                  <Route path="/goals" element={<ModuleRoute module="goals"><GoalsPage /></ModuleRoute>} />
                  <Route path="/recurring" element={<ModuleRoute module="recurring"><RecurringPage /></ModuleRoute>} />
                  <Route path="/assets" element={<ModuleRoute module="assets"><AssetsPage /></ModuleRoute>} />
                  {/* Kept so links minted before the importers were merged keep working. */}
                  <Route path="/assets/import" element={<Navigate to="/import?tab=investments" replace />} />
                  <Route path="/reports" element={<ModuleRoute module="reports"><FinancialMonthRoute><ReportsPage /></FinancialMonthRoute></ModuleRoute>} />
                  <Route path="/payees" element={<ModuleRoute module="payees"><PayeesPage /></ModuleRoute>} />
                  <Route path="/groups" element={<ModuleRoute module="split_groups"><GroupsPage /></ModuleRoute>} />
                  <Route path="/groups/:id" element={<ModuleRoute module="split_groups"><GroupDetailPage /></ModuleRoute>} />
                  <Route path="/invoices" element={<ModuleRoute module="invoices"><InvoicesPage /></ModuleRoute>} />
                  {/* Declared before `/invoices/:id`, which would otherwise take "schedules" for an id. */}
                  <Route path="/invoices/schedules" element={<ModuleRoute module="invoices"><InvoiceSchedulesPage /></ModuleRoute>} />
                  <Route path="/invoices/schedules/:id" element={<ModuleRoute module="invoices"><InvoiceScheduleDetailPage /></ModuleRoute>} />
                  <Route path="/invoices/products" element={<ModuleRoute module="invoices"><ProductsPage /></ModuleRoute>} />
                  <Route path="/invoices/fiscal-documents" element={<ModuleRoute module="invoices"><FiscalDocumentsPage /></ModuleRoute>} />
                  <Route path="/invoices/fiscal-setup" element={<ModuleRoute module="invoices"><FiscalSetupPage /></ModuleRoute>} />
                  <Route path="/invoices/:id" element={<ModuleRoute module="invoices"><InvoiceDetailPage /></ModuleRoute>} />
                  <Route path="/workspace/settings" element={<WorkspaceSettingsPage />} />
                  <Route path="/plugins" element={<PluginsRoute><PluginsPage /></PluginsRoute>} />
                  <Route path="/plugins/oauth/callback" element={<PluginsRoute><PluginOAuthCallbackPage /></PluginsRoute>} />
                  <Route path="/plugins/:owner/:name" element={<PluginsRoute><PluginDetailPage /></PluginsRoute>} />
                  <Route path="/admin" element={<AdminRoute><AdminSettingsPage /></AdminRoute>} />
                  <Route path="/agents" element={<AgentsRoute><AgentsListPage /></AgentsRoute>} />
                  <Route path="/agents/connections" element={<AgentsRoute><AgentConnectionsPage /></AgentsRoute>} />
                  <Route path="/agents/:id" element={<AgentsRoute><AgentDetailPage /></AgentsRoute>} />
                </Route>
              </Routes>
            </Suspense>
            <Toaster />
            </WorkspaceProvider>
          </AuthProvider>
        </BrowserRouter>
        </TooltipProvider>
        </AppDirection>
      </QueryClientProvider>
    </ThemeProvider>
  )
}

export default App
