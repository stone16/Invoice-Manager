import { ReactNode, useState } from 'react';
import Sidebar from './Sidebar';
import type { LLMStatusResponse } from '../../types/invoice';
import styles from './MainLayout.module.css';

interface MainLayoutProps {
  children: ReactNode;
  llmStatus: LLMStatusResponse | null;
  pendingAlertCount: number;
  reimbursementSetCount: number;
  onOpenLLMConfig: () => void;
  onOpenOGPreview: () => void;
}

export default function MainLayout({
  children,
  llmStatus,
  pendingAlertCount,
  reimbursementSetCount,
  onOpenLLMConfig,
  onOpenOGPreview,
}: MainLayoutProps) {
  const [collapsed, setCollapsed] = useState(false);

  return (
    <div className={styles.layoutContainer}>
      <Sidebar
        llmStatus={llmStatus}
        pendingAlertCount={pendingAlertCount}
        reimbursementSetCount={reimbursementSetCount}
        collapsed={collapsed}
        onToggleCollapse={() => setCollapsed((prev) => !prev)}
        onOpenLLMConfig={onOpenLLMConfig}
        onOpenOGPreview={onOpenOGPreview}
      />

      <main
        className={`${styles.mainContent} ${collapsed ? styles.mainCollapsed : ''}`}
      >
        <div className={styles.contentWrapper}>{children}</div>
      </main>
    </div>
  );
}
