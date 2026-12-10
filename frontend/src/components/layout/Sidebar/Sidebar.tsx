import { useAuth } from "../../../services/auth";
import { Link, useLocation } from 'react-router-dom';
import { Tooltip } from 'antd';
import { useTheme } from '../../../contexts/ThemeContext';
import type { LLMStatusResponse } from '../../../types/invoice';
import styles from './Sidebar.module.css';

interface SidebarProps {
  llmStatus: LLMStatusResponse | null;
  pendingAlertCount: number;
  reimbursementSetCount: number;
  collapsed: boolean;
  onToggleCollapse: () => void;
  onOpenLLMConfig: () => void;
  onOpenOGPreview: () => void;
}

export default function Sidebar({
  llmStatus,
  pendingAlertCount,
  reimbursementSetCount,
  collapsed,
  onToggleCollapse,
  onOpenLLMConfig,
  onOpenOGPreview,
}: SidebarProps) {
  const { canWrite, canConfigure } = useAuth();
  const location = useLocation();
  const { isDark, toggleTheme } = useTheme();

  const isWorkbenchActive =
    location.pathname === '/' || location.pathname.startsWith('/invoices/');
  const isUploadActive = location.pathname === '/upload';
  const isSetsActive = location.pathname.startsWith('/reimbursement-sets');

  const isConfigured = Boolean(llmStatus?.is_configured);
  const providerDisplay = llmStatus?.active_provider_display || llmStatus?.active_provider || '';
  const activeModel = llmStatus?.active_model || '';

  return (
    <aside
      className={`${styles.sidebar} ${collapsed ? styles.collapsed : ''}`}
      aria-label="主导航栏"
    >
      <div className={styles.topSection}>
        {/* Brand Seal */}
        <Link to="/" className={styles.brand} title="Invoice Manager · 印鉴账本票据台">
          <div className={styles.brandSeal} aria-hidden="true">
            <svg
              width="16"
              height="16"
              viewBox="0 0 24 24"
              fill="none"
              stroke="#FFFFFF"
              strokeWidth="2.1"
              strokeLinecap="round"
              strokeLinejoin="round"
            >
              <path d="M4 2v20l3-2 3 2 2-2 2 2 3-2 3 2V2l-3 2-3-2-2 2-2-2-3 2-3-2z" />
              <path d="M8 9h8M8 13h5" />
            </svg>
          </div>
          {!collapsed && (
            <div className={styles.brandText}>
              <span className={styles.brandTitle}>Invoice Manager</span>
              <span className={styles.brandSub}>印鉴账本 · 票据台</span>
            </div>
          )}
        </Link>

        {/* Workspace Navigation */}
        {!collapsed && <div className={styles.navGroupLabel}>工作区</div>}
        <nav className={styles.navList}>
          <Tooltip title={collapsed ? '发票工作台' : undefined} placement="right">
            <Link
              to="/"
              className={`${styles.navItem} ${isWorkbenchActive ? styles.active : ''}`}
              data-testid="nav-workbench"
            >
              <span className={styles.navItemLeft}>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <rect x="3" y="4" width="18" height="16" rx="2" />
                  <path d="M3 10h18M9 20V10" />
                </svg>
                {!collapsed && <span>发票工作台</span>}
              </span>
              {!collapsed && pendingAlertCount > 0 && (
                <span className={`${styles.navBadge} tabular`}>{pendingAlertCount}</span>
              )}
            </Link>
          </Tooltip>

          {canWrite && <Tooltip title={collapsed ? '上传与解析' : undefined} placement="right">
            <Link
              to="/upload"
              className={`${styles.navItem} ${isUploadActive ? styles.active : ''}`}
              data-testid="nav-upload"
            >
              <span className={styles.navItemLeft}>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                  <polyline points="17 8 12 3 7 8" />
                  <line x1="12" y1="3" x2="12" y2="15" />
                </svg>
                {!collapsed && <span>上传与解析</span>}
              </span>
            </Link>
          </Tooltip>}

          <Tooltip title={collapsed ? '报销集' : undefined} placement="right">
            <Link
              to="/reimbursement-sets"
              className={`${styles.navItem} ${isSetsActive ? styles.active : ''}`}
              data-testid="nav-reimbursement-sets"
            >
              <span className={styles.navItemLeft}>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z" />
                </svg>
                {!collapsed && <span>报销集</span>}
              </span>
              {!collapsed && reimbursementSetCount > 0 && (
                <span className={`${styles.navBadge} ${styles.neutral} tabular`}>
                  {reimbursementSetCount}
                </span>
              )}
            </Link>
          </Tooltip>
        </nav>

        {/* System Navigation */}
        {canConfigure && !collapsed && (
          <div className={styles.navGroupLabel} style={{ marginTop: 12 }}>
            系统
          </div>
        )}
        {canConfigure && <nav className={styles.navList}>
          <Tooltip title={collapsed ? '引擎与设置' : undefined} placement="right">
            <button
              type="button"
              className={styles.navItem}
              onClick={onOpenLLMConfig}
              data-testid="nav-settings"
            >
              <span className={styles.navItemLeft}>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <circle cx="12" cy="12" r="3" />
                  <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09c-.66 0-1.25.4-1.51 1z" />
                </svg>
                {!collapsed && <span>引擎与设置</span>}
              </span>
            </button>
          </Tooltip>
        </nav>}
      </div>

      {/* Footer: AI Engine Status Capsule + Theme / OG / Collapse */}
      <div className={styles.sidebarFooter}>
        <Tooltip
          title={
            !canConfigure ? (providerDisplay || '纯本地 OCR') : isConfigured
              ? `${providerDisplay}${activeModel ? ` (${activeModel})` : ''} · 点击切换`
              : '当前使用纯本地 OCR 模式 · 点击配置 AI 视觉增强'
          }
          placement="right"
        >
          <button
            type="button"
            className={styles.enginePill}
            onClick={onOpenLLMConfig}
            disabled={!canConfigure}
            data-testid="engine-status-pill"
          >
            {collapsed ? (
              <span className={`${styles.dot} ${isConfigured ? styles.dotOk : styles.dotOcr}`} />
            ) : (
              <>
                <div className={styles.enginePillTop}>
                  <span className={styles.engineDotWrap}>
                    <span
                      className={`${styles.dot} ${isConfigured ? styles.dotOk : styles.dotOcr}`}
                    />
                    <span className={styles.engineName}>
                      {isConfigured ? `${providerDisplay}` : '纯本地 OCR'}
                    </span>
                  </span>
                  <span className={styles.engineSwitchHint}>
                    {canConfigure && (isConfigured ? '切换' : '增强 →')}
                  </span>
                </div>
                <div className={styles.enginePillSub}>
                  <span className={`mono ${styles.engineModel}`}>
                    {isConfigured ? activeModel || '已连接' : 'local-ocr'}
                  </span>
                  <span>{isConfigured ? '双引擎' : '离线可用'}</span>
                </div>
              </>
            )}
          </button>
        </Tooltip>

        {!collapsed ? (
          <div className={styles.sidebarTools}>
            <button
              type="button"
              className={styles.sidebarToolBtn}
              onClick={toggleTheme}
              title="切换暖纸日间 / 深墨暗房审票主题"
              data-testid="theme-toggle-btn"
            >
              {isDark ? (
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <circle cx="12" cy="12" r="5" />
                  <line x1="12" y1="1" x2="12" y2="3" />
                  <line x1="12" y1="21" x2="12" y2="23" />
                  <line x1="4.22" y1="4.22" x2="5.64" y2="5.64" />
                  <line x1="18.36" y1="18.36" x2="19.78" y2="19.78" />
                  <line x1="1" y1="12" x2="3" y2="12" />
                  <line x1="21" y1="12" x2="23" y2="12" />
                  <line x1="4.22" y1="19.78" x2="5.64" y2="18.36" />
                  <line x1="18.36" y1="5.64" x2="19.78" y2="4.22" />
                </svg>
              ) : (
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" />
                </svg>
              )}
              <span>{isDark ? '暖纸日间' : '暗房模式'}</span>
            </button>

            <button
              type="button"
              className={styles.sidebarToolBtn}
              onClick={onOpenOGPreview}
              title="预览 1280×640 GitHub 开源名片 (OG)"
              data-testid="og-preview-btn"
            >
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <rect x="3" y="5" width="18" height="14" rx="2" />
                <path d="M8 10h8M8 14h5" />
              </svg>
              <span>开源名片</span>
            </button>

            <button
              type="button"
              className={styles.collapseBtn}
              onClick={onToggleCollapse}
              title="折叠侧栏"
              aria-label="折叠侧栏"
              data-testid="sidebar-collapse-btn"
            >
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <polyline points="15 18 9 12 15 6" />
              </svg>
            </button>
          </div>
        ) : (
          <div className={styles.collapsedTools}>
            <Tooltip title={isDark ? '切换暖纸日间' : '切换暗房模式'} placement="right">
              <button
                type="button"
                className={styles.sidebarToolBtn}
                onClick={toggleTheme}
                data-testid="theme-toggle-btn"
              >
                {isDark ? (
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <circle cx="12" cy="12" r="5" />
                    <line x1="12" y1="1" x2="12" y2="3" />
                    <line x1="12" y1="21" x2="12" y2="23" />
                  </svg>
                ) : (
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" />
                  </svg>
                )}
              </button>
            </Tooltip>
            <Tooltip title="展开侧栏" placement="right">
              <button
                type="button"
                className={styles.sidebarToolBtn}
                onClick={onToggleCollapse}
                aria-label="展开侧栏"
                data-testid="sidebar-collapse-btn"
              >
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <polyline points="9 18 15 12 9 6" />
                </svg>
              </button>
            </Tooltip>
          </div>
        )}
      </div>
    </aside>
  );
}
