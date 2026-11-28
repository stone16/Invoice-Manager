import { useState, useEffect } from 'react';
import { useTheme } from '../contexts/ThemeContext';
import styles from './OgPreviewModal.module.css';

interface OgPreviewModalProps {
  open: boolean;
  onClose: () => void;
}

export default function OgPreviewModal({ open, onClose }: OgPreviewModalProps) {
  const { isDark } = useTheme();
  const [cardDark, setCardDark] = useState(isDark);

  useEffect(() => {
    if (open) {
      setCardDark(isDark);
    }
  }, [open, isDark]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  if (!open) return null;

  return (
    <div
      className={styles.backdrop}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      data-testid="og-preview-backdrop"
    >
      <div
        className={styles.modal}
        role="dialog"
        aria-modal="true"
        aria-label="GitHub 开源名片预览 (1280×640)"
        data-testid="og-preview-modal"
      >
        <div className={styles.header}>
          <div>
            <div className={styles.headerTitle}>
              开源名片预览 · GitHub Social Preview (1280×640)
            </div>
            <div className={styles.headerSub}>
              站外第一触点与产品 UI 同源「印鉴账本」设计语言，支持暖纸日间 / 暗房夜间双版
            </div>
          </div>
          <div className={styles.headerActions}>
            <button
              type="button"
              className={styles.actionBtn}
              onClick={() => setCardDark((prev) => !prev)}
              data-testid="og-theme-toggle"
            >
              {cardDark ? '切换暖纸版 OG' : '切换暗房版 OG'}
            </button>
            <button
              type="button"
              className={styles.closeBtn}
              onClick={onClose}
              aria-label="关闭"
            >
              ✕
            </button>
          </div>
        </div>

        <div className={styles.stage}>
          <div
            className={`${styles.canvas} ${cardDark ? styles.canvasDark : ''}`}
            data-testid="og-canvas"
          >
            <div className={styles.left}>
              <div className={styles.badge}>
                <span className={styles.badgeDot} />
                <span>Open Source · Docker / NAS 自部署</span>
              </div>

              <div className={styles.brandRow}>
                <div className={styles.brandSeal} aria-hidden="true">
                  <svg
                    width="22"
                    height="22"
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
                <div className={styles.h1}>Invoice Manager</div>
              </div>

              <div className={styles.sub}>
                面向个人、财务与 NAS 玩家的<strong>开源智能票据工作台</strong>。
                <br />
                本地 OCR + AI 双引擎交叉校对，空间联动核验，自动去重，一键打包报销单。
              </div>

              <div className={styles.pills}>
                <span className={styles.pill}>PDF 矢量无损提取</span>
                <span className={styles.pill}>原件 ↔ 字段空间联动</span>
                <span className={styles.pill}>20 位票号自动查重</span>
                <span className={styles.pill}>国内模型直连 / 纯离线</span>
              </div>

              <div className={`mono ${styles.repoLine}`}>
                github.com/stone16/Invoice-Manager · MIT License
              </div>
            </div>

            <div className={styles.mockWindow}>
              <div className={styles.mockTopbar}>
                <div className={styles.mockDots}>
                  <span style={{ background: '#E5483B' }} />
                  <span style={{ background: '#EAB308' }} />
                  <span style={{ background: '#22C55E' }} />
                  <span className={`mono ${styles.mockTitle}`}>空间对照校对</span>
                </div>
                <span className={styles.mockVerified}>双引擎已核验</span>
              </div>

              <div className={styles.mockBody}>
                <div className={styles.mockKpiGrid}>
                  <div className={styles.mockKpiBox}>
                    <div className={styles.mockKpiLabel}>本月价税合计</div>
                    <div className={`tabular ${styles.mockKpiVal}`}>
                      ¥8,794<span className={styles.mockKpiDec}>.00</span>
                    </div>
                  </div>
                  <div className={styles.mockRiskBox}>
                    <div className={styles.mockRiskLabel}>智能风控拦截</div>
                    <div className={styles.mockRiskVal}>1 重复 · 2 差异已定位</div>
                  </div>
                </div>

                <div className={styles.mockPaper}>
                  <div className={styles.mockPaperHead}>
                    <span>电子发票（增值税专用发票）</span>
                    <span className="mono">26310000008800000101</span>
                  </div>
                  <div className={styles.mockPaperMid}>
                    <span>云杉网络技术（杭州）有限公司</span>
                    <span className={`mono ${styles.mockPaperHighlight}`}>¥3,400.00</span>
                  </div>
                  <div className={styles.mockPaperFoot}>
                    *信息技术服务*企业级对象存储与算力资源年包 · 税率 6%
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
