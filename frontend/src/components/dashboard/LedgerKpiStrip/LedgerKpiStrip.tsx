import type { Statistics } from '../../../types/invoice';
import styles from './LedgerKpiStrip.module.css';

interface LedgerKpiStripProps {
  stats: Statistics | null;
  highlightCategory: string | null;
  onToggleCategory: (category: string) => void;
}

const CAT_COLORS: Record<string, string> = {
  '云服务': 'var(--cat-cloud)',
  '住宿': 'var(--cat-hotel)',
  '交通': 'var(--cat-travel)',
  '餐饮': 'var(--cat-dining)',
  '办公': 'var(--cat-office)',
  '其他': 'var(--status-neutral-dot)',
};

function splitCurrency(val: number | string | null | undefined): { intPart: string; decPart: string } {
  const n = Number(val ?? 0);
  const safe = Number.isNaN(n) ? 0 : n;
  const [intPart, decPart] = safe
    .toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    .split('.');
  return { intPart, decPart };
}

function fmtPlain(val: number | string | null | undefined): string {
  const n = Number(val ?? 0);
  const safe = Number.isNaN(n) ? 0 : n;
  return '¥' + safe.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

export default function LedgerKpiStrip({
  stats,
  highlightCategory,
  onToggleCategory,
}: LedgerKpiStripProps) {
  const totalCount = stats?.total_count ?? stats?.count ?? 0;
  const pendingCount = stats?.pending_count ?? 0;
  const dupCount = stats?.duplicate_count ?? 0;
  const verifiedCount = Math.max(0, totalCount - pendingCount);

  const totalAmount = Number(stats?.total_amount ?? 0);
  const totalTax = Number(stats?.total_tax ?? 0);
  const totalWithTax = Number(stats?.total_with_tax ?? 0);
  const totalReimb = Number(stats?.total_reimbursable ?? totalWithTax);
  const reimbDiff = Math.max(0, totalWithTax - totalReimb);

  const amtParts = splitCurrency(totalAmount);
  const taxParts = splitCurrency(totalTax);
  const wtParts = splitCurrency(totalWithTax);

  // Status bar ratios
  const denomCount = Math.max(1, totalCount);
  const okPct = (verifiedCount / denomCount) * 100;
  const pendPct = (pendingCount / denomCount) * 100;
  const dupPct = Math.min(100, (dupCount / denomCount) * 100);

  // Category breakdown (top 4)
  const categories = (stats?.category_breakdown || []).filter((c) => Number(c.amount) > 0 || c.count > 0);
  const denomCatAmt = Math.max(
    0.01,
    categories.reduce((acc, item) => acc + Math.max(0, Number(item.amount || item.total_with_tax || 0)), 0)
  );

  // Tax rate breakdown
  const taxRates = stats?.tax_rate_breakdown || [];
  const denomTax = Math.max(0.01, totalTax);
  const topRates = taxRates.slice(0, 3);
  const taxSummaryText =
    topRates.length > 0 && totalTax > 0
      ? topRates
          .slice(0, 2)
          .map((t) => `${t.tax_rate} 占 ${Math.round((Number(t.tax_amount) / denomTax) * 100)}%`)
          .join(' · ')
      : '暂无可抵扣进项税额构成';

  const reimbPct = totalWithTax > 0 ? Math.min(100, (totalReimb / totalWithTax) * 100) : 100;

  return (
    <div className={styles.kpiStrip} data-testid="kpi-strip">
      {/* Cell 1: Filtered Count & Status */}
      <div className={styles.kpiCell} data-testid="kpi-cell">
        <div className={styles.kpiHead}>
          <span>当前筛选票据</span>
          <span className={`mono ${styles.kpiUnit}`}>张</span>
        </div>
        <div className={`tabular ${styles.kpiValue}`}>{totalCount}</div>
        <div
          className={`${styles.kpiFoot} ${pendingCount + dupCount > 0 ? styles.footWarn : ''}`}
          title={`${pendingCount} 待校对 · ${dupCount} 重复 · ${verifiedCount} 已核验`}
        >
          {totalCount === 0
            ? '暂未录入发票数据'
            : pendingCount + dupCount > 0
              ? `${pendingCount} 待校对 · ${dupCount} 重复 · ${verifiedCount} 已核验`
              : `筛选范围内 ${verifiedCount} 张已核验通过`}
        </div>
        <div className={styles.microBar} aria-hidden="true">
          {verifiedCount > 0 && (
            <div
              className={styles.microSeg}
              style={{ width: `${okPct}%`, background: 'var(--status-success-dot)' }}
              title={`已核验 ${verifiedCount} 张`}
            />
          )}
          {pendingCount > 0 && (
            <div
              className={styles.microSeg}
              style={{ width: `${pendPct}%`, background: 'var(--status-warn-dot)' }}
              title={`待校对 ${pendingCount} 张`}
            />
          )}
          {dupCount > 0 && (
            <div
              className={styles.microSeg}
              style={{ width: `${Math.max(8, dupPct * 0.4)}%`, background: 'var(--status-danger-dot)' }}
              title={`疑似重复 ${dupCount} 张`}
            />
          )}
        </div>
      </div>

      {/* Cell 2: Amount (Ex-Tax) & Category Breakdown */}
      <div className={styles.kpiCell} data-testid="kpi-cell">
        <div className={styles.kpiHead}>
          <span>不含税金额</span>
          <span className={`mono ${styles.kpiUnit}`}>科目占比</span>
        </div>
        <div className={`tabular ${styles.kpiValue}`}>
          <span className={styles.cur}>¥</span>
          {amtParts.intPart}
          <span className={styles.dec}>.{amtParts.decPart}</span>
        </div>
        <div className={styles.catLegend}>
          {categories.length === 0 ? (
            <span>按货物与服务自动归类</span>
          ) : (
            categories.slice(0, 3).map((cat) => {
              const catVal = Math.max(0, Number(cat.amount || cat.total_with_tax || 0));
              const pct = Math.round((catVal / denomCatAmt) * 100);
              const color = CAT_COLORS[cat.category] || 'var(--cat-cloud)';
              const active = highlightCategory === cat.category;
              return (
                <button
                  key={cat.category}
                  type="button"
                  className={`${styles.catLegendItem} tabular ${active ? styles.catLegendActive : ''}`}
                  onClick={() => onToggleCategory(cat.category)}
                  title={`点击高亮「${cat.category}」科目票据（${cat.count} 张）`}
                  data-testid={`cat-legend-${cat.category}`}
                >
                  <span className={styles.catSwatch} style={{ background: color }} />
                  <span>
                    {cat.category} {pct}%
                  </span>
                </button>
              );
            })
          )}
        </div>
        <div className={styles.microBar}>
          {categories.map((cat) => {
            const catVal = Math.max(0, Number(cat.amount || cat.total_with_tax || 0));
            const pct = Math.max(4, (catVal / denomCatAmt) * 100);
            const color = CAT_COLORS[cat.category] || 'var(--cat-cloud)';
            return (
              <div
                key={cat.category}
                className={styles.microSeg}
                style={{
                  width: `${pct}%`,
                  background: color,
                  opacity: highlightCategory && highlightCategory !== cat.category ? 0.35 : 1,
                }}
                title={`${cat.category} ${Math.round((catVal / denomCatAmt) * 100)}%（点击高亮）`}
                onClick={() => onToggleCategory(cat.category)}
              />
            );
          })}
        </div>
      </div>

      {/* Cell 3: Deductible Tax & Tax Rate Structure */}
      <div className={styles.kpiCell} data-testid="kpi-cell">
        <div className={styles.kpiHead}>
          <span>可抵扣税额</span>
          <span className={`mono ${styles.kpiUnit}`}>税率结构</span>
        </div>
        <div className={`tabular ${styles.kpiValue}`}>
          <span className={styles.cur}>¥</span>
          {taxParts.intPart}
          <span className={styles.dec}>.{taxParts.decPart}</span>
        </div>
        <div className={`tabular ${styles.kpiFoot}`} title={taxSummaryText}>
          {taxSummaryText}
        </div>
        <div className={styles.microBar} aria-hidden="true">
          {topRates.map((tr, i) => {
            const colors = ['var(--cat-cloud)', 'var(--cat-travel)', 'var(--cat-dining)'];
            const pct = totalTax > 0 ? Math.max(4, (Number(tr.tax_amount) / denomTax) * 100) : 0;
            return pct > 0 ? (
              <div
                key={tr.tax_rate}
                className={styles.microSeg}
                style={{ width: `${pct}%`, background: colors[i % colors.length] }}
                title={`${tr.tax_rate} 税额 ${fmtPlain(tr.tax_amount)}`}
              />
            ) : null;
          })}
        </div>
      </div>

      {/* Cell 4: Total With Tax & Approved Reimbursable */}
      <div className={styles.kpiCell} data-testid="kpi-cell">
        <div className={styles.kpiHead}>
          <span>价税合计</span>
          <span className={`mono ${styles.kpiUnit}`}>核定实报</span>
        </div>
        <div className={`tabular ${styles.kpiValue}`}>
          <span className={styles.cur}>¥</span>
          {wtParts.intPart}
          <span className={styles.dec}>.{wtParts.decPart}</span>
        </div>
        <div
          className={`tabular ${styles.kpiFoot} ${reimbDiff > 0.01 ? styles.footSeal : ''}`}
          title={
            reimbDiff > 0.01
              ? `实报 ${fmtPlain(totalReimb)} · 核减 ${fmtPlain(reimbDiff)}`
              : `实报 ${fmtPlain(totalReimb)} · 全额合规`
          }
        >
          {reimbDiff > 0.01
            ? `实报 ${fmtPlain(totalReimb)} · 核减 ${fmtPlain(reimbDiff)}`
            : `实报 ${fmtPlain(totalReimb)} · 全额合规`}
        </div>
        <div className={styles.microBar} aria-hidden="true">
          <div
            className={styles.microSeg}
            style={{ width: `${reimbPct}%`, background: 'var(--action-primary)' }}
            title={`核定实报 ${fmtPlain(totalReimb)}`}
          />
          {reimbDiff > 0.01 && (
            <div
              className={styles.microSeg}
              style={{ width: `${Math.max(4, 100 - reimbPct)}%`, background: 'var(--brand-seal)' }}
              title={`超标核减 ${fmtPlain(reimbDiff)}`}
            />
          )}
        </div>
      </div>
    </div>
  );
}
