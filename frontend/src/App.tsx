import { useState, useEffect, useCallback } from 'react';
import { BrowserRouter, Routes, Route, useParams } from 'react-router-dom';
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

function AppContent() {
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
    const handleOpenSettings = () => setLlmConfigOpen(true);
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
  }, [refreshShellState]);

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
      <Routes>
        <Route path="/" element={<InvoiceListPage />} />
        <Route path="/upload" element={<UploadPage />} />
        <Route path="/reimbursement-sets" element={<ReimbursementSetsPage />} />
        <Route path="/invoices/:id" element={<InvoiceDetailRoute />} />
      </Routes>

      <LLMConfigModal
        open={llmConfigOpen}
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

function App() {
  return (
    <BrowserRouter>
      <AppContent />
    </BrowserRouter>
  );
}

export default App;
