import { Alert, Button, Spin } from "antd";
import AccountMenu from "./components/AccountMenu";
import LoginPage from "./pages/LoginPage";
import HistoryPage from "./pages/HistoryPage";
import UsersPage from "./pages/UsersPage";
import { AuthContext, useAuth } from "./services/auth";
import { getAuthState } from "./services/api";
import type { AuthState } from "./services/api";
import { useState, useEffect, useCallback } from 'react';
import { BrowserRouter, Routes, Route, Navigate, useLocation, useParams } from 'react-router-dom';
import UploadPage from './pages/UploadPage';
import InvoiceListPage from './pages/InvoiceListPage';
import InvoiceDetailPage from './pages/InvoiceDetailPage';
import ReimbursementSetsPage from './pages/ReimbursementSetsPage';
import LLMConfigModal from './components/LLMConfigModal';
import CommandPalette from './components/CommandPalette';
import OgPreviewModal from './components/OgPreviewModal';
import { MainLayout } from './components/layout';
import {
  getLLMStatus,
  getFilteredStatistics,
  listReimbursementSets,
} from './services/api';
import type { LLMStatusResponse } from './types/invoice';

function InvoiceDetailRoute() {
  const { id } = useParams<{ id: string }>();
  return <InvoiceDetailPage key={id || 'none'} />;
}

function AppContent({ refreshAuth }: { refreshAuth: () => void }) {
  const { user, canWrite, canConfigure } = useAuth();
  const [llmConfigOpen, setLlmConfigOpen] = useState(false);
  const [cmdPaletteOpen, setCmdPaletteOpen] = useState(false);
  const [ogPreviewOpen, setOgPreviewOpen] = useState(false);
  const [llmStatus, setLlmStatus] = useState<LLMStatusResponse | null>(null);
  const [pendingAlertCount, setPendingAlertCount] = useState(0);
  const [reimbursementSetCount, setReimbursementSetCount] = useState(0);

  const refreshShellState = useCallback(async () => {
    try {
      const [status, stats, sets] = await Promise.all([
        getLLMStatus(),
        getFilteredStatistics(),
        listReimbursementSets(),
      ]);
      setLlmStatus(status);
      const pending = stats.global_counts?.pending ?? stats.pending_count ?? 0;
      const dup = stats.global_counts?.duplicate ?? stats.duplicate_count ?? 0;
      setPendingAlertCount(pending + dup);
      setReimbursementSetCount(sets.length);
    } catch (error) {
      console.error('Failed to refresh shell state:', error);
    }
  }, []);

  useEffect(() => {
    void refreshShellState();
  }, [refreshShellState]);

  // Global Cmd+K / Ctrl+K listener + custom events from pages
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setCmdPaletteOpen((prev) => !prev);
      }
    };
    const handleOpenCmd = () => setCmdPaletteOpen(true);
    const handleOpenSettings = () => { if (canConfigure) setLlmConfigOpen(true); };
    const handleOpenOG = () => setOgPreviewOpen(true);
    const handleRefreshCounts = () => {
      void refreshShellState();
    };

    window.addEventListener('keydown', handleKeyDown);
    window.addEventListener('invoice:open-cmd', handleOpenCmd);
    window.addEventListener('invoice:open-settings', handleOpenSettings);
    window.addEventListener('invoice:open-og', handleOpenOG);
    window.addEventListener('invoice:refresh-shell', handleRefreshCounts);

    return () => {
      window.removeEventListener('keydown', handleKeyDown);
      window.removeEventListener('invoice:open-cmd', handleOpenCmd);
      window.removeEventListener('invoice:open-settings', handleOpenSettings);
      window.removeEventListener('invoice:open-og', handleOpenOG);
      window.removeEventListener('invoice:refresh-shell', handleRefreshCounts);
    };
  }, [refreshShellState, canConfigure]);

  const handleLLMConfigured = async () => {
    await refreshShellState();
  };

  return (
    <MainLayout
      llmStatus={llmStatus}
      pendingAlertCount={pendingAlertCount}
      reimbursementSetCount={reimbursementSetCount}
      onOpenLLMConfig={() => setLlmConfigOpen(true)}
      onOpenOGPreview={() => setOgPreviewOpen(true)}
    >
      {user ? (
        <div style={{ display: "flex", justifyContent: "flex-end", marginBottom: 12 }}><AccountMenu /></div>
      ) : (
        <Alert type="warning" showIcon message="尚未开启登录。任何能访问本地址的人都拥有全部权限。"
          description="部署管理员可按部署文档启用登录。" style={{ marginBottom: 12 }} />
      )}
      <Routes>
        <Route path="/" element={<InvoiceListPage />} />
        <Route path="/upload" element={canWrite ? <UploadPage /> : <Navigate to="/" replace />} />
        <Route path="/reimbursement-sets" element={<ReimbursementSetsPage />} />
        <Route path="/history" element={user?.role === "admin" ? <HistoryPage /> : <Navigate to="/" replace />} />
        <Route path="/users" element={user?.role === "admin"
          ? <UsersPage localAdmin={user.username !== null} onChanged={refreshAuth} /> : <Navigate to="/" replace />} />
        <Route path="/invoices/:id" element={<InvoiceDetailRoute />} />
      </Routes>

      <LLMConfigModal
        open={canConfigure && llmConfigOpen}
        onClose={() => setLlmConfigOpen(false)}
        onConfigured={handleLLMConfigured}
      />

      <CommandPalette
        open={cmdPaletteOpen}
        onClose={() => setCmdPaletteOpen(false)}
        onOpenSettings={() => setLlmConfigOpen(true)}
        onOpenOGPreview={() => setOgPreviewOpen(true)}
        reimbursementSetCount={reimbursementSetCount}
      />

      <OgPreviewModal
        open={ogPreviewOpen}
        onClose={() => setOgPreviewOpen(false)}
      />
    </MainLayout>
  );
}

function AuthGate() {
  const [state, setState] = useState<AuthState | null>(null);
  const [failed, setFailed] = useState(false);
  const location = useLocation();

  const refresh = useCallback(async () => {
    setFailed(false);
    try {
      setState(await getAuthState());
    } catch {
      setFailed(true);
    }
  }, []);

  useEffect(() => {
    const onFocus = () => { void refresh(); };
    void refresh();
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [refresh]);

  if (failed) {
    return <Alert type="error" showIcon message="无法检查登录状态"
      action={<Button onClick={() => void refresh()}>重试</Button>} />;
  }
  if (!state) return <Spin fullscreen />;
  if (state.enabled && !state.user) {
    if (location.pathname !== "/login") {
      return <Navigate to="/login" replace state={{ from: location.pathname + location.search }} />;
    }
    return <LoginPage oidc={state.oidc} oidcFailed={new URLSearchParams(location.search).get("error") === "oidc"}
      onLogin={(user) => setState((current) => current && { ...current, user })} />;
  }
  if (location.pathname === "/login") return <Navigate to={location.state?.from || "/"} replace />;
  return (
    <AuthContext.Provider value={state}>
      <AppContent refreshAuth={refresh} />
    </AuthContext.Provider>
  );
}

function App() {
  return (
    <BrowserRouter>
      <AuthGate />
    </BrowserRouter>
  );
}

export default App;
