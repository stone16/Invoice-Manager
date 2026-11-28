import { useState, useEffect, useCallback } from 'react';
import { BrowserRouter, Routes, Route, useLocation } from 'react-router-dom';
import { message } from 'antd';
import UploadPage from './pages/UploadPage';
import InvoiceListPage from './pages/InvoiceListPage';
import InvoiceDetailPage from './pages/InvoiceDetailPage';
import ReimbursementSetsPage from './pages/ReimbursementSetsPage';
import LLMConfigModal from './components/LLMConfigModal';
import OnboardingGuide from './components/OnboardingGuide';
import { MainLayout } from './components/layout';
import { getLLMStatus, listInvoices } from './services/api';
import type { LLMStatusResponse } from './types/invoice';

const ONBOARDING_DISMISSED_KEY = 'invoice_onboarding_dismissed';

function readOnboardingDismissed(): boolean {
  try {
    return window.localStorage.getItem(ONBOARDING_DISMISSED_KEY) === 'true';
  } catch {
    return false;
  }
}

function AppContent() {
  const location = useLocation();
  const [llmConfigOpen, setLlmConfigOpen] = useState(false);
  const [llmConfigured, setLlmConfigured] = useState<boolean | null>(null);
  const [llmStatus, setLlmStatus] = useState<LLMStatusResponse | null>(null);
  const [backendConnected, setBackendConnected] = useState(false);
  const [onboardingDismissed, setOnboardingDismissed] = useState<boolean>(() =>
    readOnboardingDismissed()
  );
  const [onboardingActive, setOnboardingActive] = useState(false);
  const [showLlmPromo, setShowLlmPromo] = useState(false);

  const refreshBootstrapState = useCallback(async () => {
    try {
      const [status, invoicesResp] = await Promise.all([
        getLLMStatus(),
        listInvoices({ page: 1, page_size: 1 }),
      ]);
      setBackendConnected(true);
      setLlmStatus(status);
      setLlmConfigured(status.is_configured);

      const dismissed = readOnboardingDismissed();
      setOnboardingDismissed(dismissed);
      // Show lightweight promo banner only when user already has invoices (not in first-time onboarding)
      // and hasn't dismissed onboarding/OCR-only preference
      const willShowOnboarding =
        !status.is_configured && invoicesResp.total === 0 && !dismissed;
      setOnboardingActive(willShowOnboarding);
      setShowLlmPromo(!status.is_configured && !willShowOnboarding && !dismissed);
    } catch (error) {
      console.error('Failed to check initial backend status:', error);
      setBackendConnected(false);
      setLlmConfigured(false);
    }
  }, []);

  useEffect(() => {
    void refreshBootstrapState();
  }, [refreshBootstrapState]);

  const handleLLMConfigured = async (closeOnboarding: boolean) => {
    try {
      const status = await getLLMStatus();
      setLlmStatus(status);
      setLlmConfigured(status.is_configured);
      if (status.is_configured) {
        setShowLlmPromo(false);
        if (closeOnboarding) {
          setOnboardingActive(false);
        }
      }
    } catch {
      setLlmConfigured(true);
      setShowLlmPromo(false);
      if (closeOnboarding) {
        setOnboardingActive(false);
      }
    }
  };

  const handleSkipOcrOnly = () => {
    try {
      window.localStorage.setItem(ONBOARDING_DISMISSED_KEY, 'true');
    } catch {
      // Ignore storage failures in restricted browsers
    }
    setOnboardingDismissed(true);
    setOnboardingActive(false);
    setShowLlmPromo(false);
    message.info('已切换为纯本地 OCR 模式，可随时在左侧「设置」中配置模型服务');
  };

  const shouldShowOnboarding =
    location.pathname === '/' &&
    backendConnected &&
    llmStatus !== null &&
    onboardingActive &&
    !onboardingDismissed;

  return (
    <MainLayout
      llmConfigured={llmConfigured}
      showLlmPromo={showLlmPromo && !shouldShowOnboarding}
      onOpenLLMConfig={() => setLlmConfigOpen(true)}
      onCloseLLMPromo={() => setShowLlmPromo(false)}
    >
      {shouldShowOnboarding && (
        <OnboardingGuide
          presets={llmStatus.presets || []}
          onConfigured={() => handleLLMConfigured(false)}
          onSkipOcrOnly={handleSkipOcrOnly}
          onFinish={() => setOnboardingActive(false)}
        />
      )}

      <Routes>
        <Route path="/" element={<InvoiceListPage />} />
        <Route path="/upload" element={<UploadPage />} />
        <Route path="/reimbursement-sets" element={<ReimbursementSetsPage />} />
        <Route path="/invoices/:id" element={<InvoiceDetailPage />} />
      </Routes>

      <LLMConfigModal
        open={llmConfigOpen}
        onClose={() => setLlmConfigOpen(false)}
        onConfigured={() => handleLLMConfigured(true)}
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
