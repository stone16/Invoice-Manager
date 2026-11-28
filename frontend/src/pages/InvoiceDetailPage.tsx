import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { Modal, Select, Spin, message } from 'antd';
import {
  getInvoice,
  getInvoiceFileUrl,
  listInvoices,
  patchInvoice,
  resolveDiff,
  confirmInvoice,
  reprocessInvoice,
  deleteInvoice,
  listReimbursementSets,
  addItemsToReimbursementSet,
  extractApiErrorMessage,
} from '../services/api';
import { useTheme } from '../contexts/ThemeContext';
import type {
  FieldBBoxes,
  InvoiceDetail,
  ReimbursementSetSummary,
} from '../types/invoice';
import { InvoiceStatus } from '../types/invoice';
import styles from './InvoiceDetailPage.module.css';

const ZONE_LABELS: Record<string, string> = {
  invoice_number: '发票号码',
  issue_date: '开票日期',
  buyer_name: '购方名称',
  buyer_tax_id: '购方税号',
  seller_name: '销方名称',
  seller_tax_id: '销方税号',
  item_name: '货物与服务',
  amount: '不含税额',
  tax_amount: '税额',
  total_with_tax: '价税合计',
};

// Standard Chinese e-invoice fallback normalized bounding boxes [x0, y0, x1, y1]
const STANDARD_EINVOICE_BBOXES: FieldBBoxes = {
  invoice_number: [0.64, 0.06, 0.95, 0.12],
  issue_date: [0.64, 0.12, 0.92, 0.17],
  buyer_name: [0.06, 0.22, 0.48, 0.29],
  buyer_tax_id: [0.06, 0.29, 0.48, 0.36],
  seller_name: [0.52, 0.22, 0.94, 0.29],
  seller_tax_id: [0.52, 0.29, 0.94, 0.36],
  item_name: [0.06, 0.44, 0.48, 0.59],
  amount: [0.56, 0.44, 0.72, 0.56],
  tax_amount: [0.80, 0.44, 0.94, 0.56],
  total_with_tax: [0.52, 0.70, 0.84, 0.78],
};

function fmtPlain(val: number | string | null | undefined): string {
  const n = Number(val ?? 0);
  if (Number.isNaN(n)) return '¥0.00';
  return '¥' + n.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function splitCurrency(val: number | string | null | undefined): { intPart: string; decPart: string } {
  const n = Number(val ?? 0);
  const safe = Number.isNaN(n) ? 0 : n;
  const [intPart, decPart] = safe
    .toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    .split('.');
  return { intPart, decPart };
}

function getStatusPillInfo(inv: InvoiceDetail): { label: string; cls: string } {
  if (inv.duplicate_warning) return { label: '重复异常', cls: styles.stDup };
  switch (inv.status) {
    case InvoiceStatus.REIMBURSED:
      return { label: '已报销', cls: styles.stReimbursed };
    case InvoiceStatus.CONFIRMED:
    case InvoiceStatus.NOT_REIMBURSED:
      return { label: '待报销', cls: styles.stConfirmed };
    case InvoiceStatus.UPLOADED:
    case InvoiceStatus.PROCESSING:
      return { label: inv.status, cls: styles.stPending };
    default:
      return { label: '待校对', cls: styles.stReview };
  }
}

export default function InvoiceDetailPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const { isDark } = useTheme();

  const [loading, setLoading] = useState(true);
  const [reprocessing, setReprocessing] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [resolvingDiffId, setResolvingDiffId] = useState<number | null>(null);
  const [invoice, setInvoice] = useState<InvoiceDetail | null>(null);
  const [siblingIds, setSiblingIds] = useState<number[]>([]);

  // Inline editable local form state
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [savingField, setSavingField] = useState<string | null>(null);

  // Spatial proofreading & document viewer controls
  const [activeZone, setActiveZone] = useState<string | null>(null);
  const [showHotspots, setShowHotspots] = useState(true);
  const [zoom, setZoom] = useState(1);
  const [rotation, setRotation] = useState(0);
  const [paperInvert, setPaperInvert] = useState(false);
  const [stampDropping, setStampDropping] = useState(false);

  // Add to reimbursement set modal
  const [setModalOpen, setSetModalOpen] = useState(false);
  const [reimbSets, setReimbSets] = useState<ReimbursementSetSummary[]>([]);
  const [targetSetId, setTargetSetId] = useState<number | undefined>();
  const [assigningSet, setAssigningSet] = useState(false);

  const fieldInputRefs = useRef<Record<string, HTMLInputElement | null>>({});

  const invoiceId = id ? Number(id) : NaN;

  const syncDraftFromInvoice = (data: InvoiceDetail) => {
    const wt = data.total_with_tax != null ? Number(data.total_with_tax) : 0;
    const reimb =
      data.reimbursable_amount != null ? Number(data.reimbursable_amount) : wt;
    setDraft({
      invoice_number: data.invoice_number || '',
      issue_date: data.issue_date || '',
      seller_name: data.seller_name || '',
      seller_tax_id: data.seller_tax_id || '',
      buyer_name: data.buyer_name || '',
      buyer_tax_id: data.buyer_tax_id || '',
      item_name: data.item_name || '',
      owner: data.owner || '',
      reimbursable_amount: reimb ? reimb.toFixed(2) : '',
      reimbursement_note: data.reimbursement_note || '',
    });
  };

  const fetchInvoice = useCallback(async () => {
    if (!Number.isFinite(invoiceId)) return;
    setLoading(true);
    try {
      const data = await getInvoice(invoiceId);
      setInvoice(data);
      syncDraftFromInvoice(data);
    } catch (error) {
      message.error('获取发票详情失败');
      console.error(error);
    } finally {
      setLoading(false);
    }
  }, [invoiceId]);

  useEffect(() => {
    setZoom(1);
    setRotation(0);
    setActiveZone(null);
    setStampDropping(false);
    void fetchInvoice();
  }, [fetchInvoice]);

  // Load sibling invoice queue for Prev/Next navigation
  useEffect(() => {
    void (async () => {
      try {
        const resp = await listInvoices({ page: 1, page_size: 100 });
        setSiblingIds(resp.items.map((item) => item.id));
      } catch {
        // Non-blocking
      }
    })();
  }, [invoiceId]);

  const currentIndex = useMemo(
    () => siblingIds.findIndex((sid) => sid === invoiceId),
    [siblingIds, invoiceId]
  );

  const stepInvoice = useCallback(
    (delta: -1 | 1) => {
      if (siblingIds.length <= 1 || currentIndex < 0) return;
      const nextIdx = (currentIndex + delta + siblingIds.length) % siblingIds.length;
      navigate(`/invoices/${siblingIds[nextIdx]}`);
    },
    [siblingIds, currentIndex, navigate]
  );

  const saveFieldPatch = useCallback(
    async (field: string, rawValue: string) => {
      if (!invoice) return;
      const currentVal = (invoice as unknown as Record<string, unknown>)[field];
      const currentStr = currentVal == null ? '' : String(currentVal);
      if (field === 'reimbursable_amount') {
        const parsed = rawValue.trim() === '' ? null : Number(rawValue);
        if (parsed !== null && Number.isNaN(parsed)) {
          message.warning('请输入合法的实报金额');
          return;
        }
        const prevReimb =
          invoice.reimbursable_amount != null
            ? Number(invoice.reimbursable_amount)
            : invoice.total_with_tax != null
              ? Number(invoice.total_with_tax)
              : null;
        if (parsed === prevReimb) return;
        setSavingField(field);
        try {
          const updated = await patchInvoice(invoice.id, {
            reimbursable_amount: parsed,
          });
          setInvoice((prev) => (prev ? { ...prev, ...updated } : prev));
          message.success('核定实报金额已保存');
          window.dispatchEvent(new Event('invoice:refresh-shell'));
        } catch (err) {
          message.error(extractApiErrorMessage(err, '保存实报金额失败'));
        } finally {
          setSavingField(null);
        }
        return;
      }

      if (rawValue === currentStr) return;
      setSavingField(field);
      try {
        const payload: Record<string, unknown> = {
          [field]: rawValue.trim() === '' ? null : rawValue.trim(),
        };
        const updated = await patchInvoice(invoice.id, payload);
        setInvoice((prev) => (prev ? { ...prev, ...updated } : prev));
        message.success(`${ZONE_LABELS[field] || '字段'}已保存`);
        window.dispatchEvent(new Event('invoice:refresh-shell'));
      } catch (err) {
        message.error(extractApiErrorMessage(err, '保存字段失败'));
      } finally {
        setSavingField(null);
      }
    },
    [invoice]
  );

  const triggerStampAnimation = () => {
    setStampDropping(false);
    window.requestAnimationFrame(() => {
      setStampDropping(true);
    });
  };

  const handleResolveOneDiff = async (diffId: number, source: 'ocr' | 'llm') => {
    if (!invoice) return;
    setResolvingDiffId(diffId);
    try {
      const res = await resolveDiff(invoice.id, diffId, source);
      if (res.all_resolved) {
        triggerStampAnimation();
        message.success('差异全部裁决完成 · 已加盖「双引擎已核验」印鉴');
      } else {
        message.success(`已采纳 ${source.toUpperCase()} 值：${res.final_value}`);
      }
      await fetchInvoice();
      window.dispatchEvent(new Event('invoice:refresh-shell'));
    } catch (err) {
      message.error(extractApiErrorMessage(err, '解决差异失败'));
    } finally {
      setResolvingDiffId(null);
    }
  };

  const handleAcceptAllAI = async () => {
    if (!invoice) return;
    const unresolved = (invoice.parsing_diffs || []).filter((d) => !d.resolved);
    for (const d of unresolved) {
      await resolveDiff(invoice.id, d.id, d.llm_value ? 'llm' : 'ocr');
    }
    triggerStampAnimation();
    message.success('已全部采纳 AI 视觉校对结果 · 自动加盖核验印鉴');
    await fetchInvoice();
    window.dispatchEvent(new Event('invoice:refresh-shell'));
  };

  const handleConfirmAndNext = useCallback(async () => {
    if (!invoice || confirming) return;
    setConfirming(true);
    try {
      await confirmInvoice(invoice.id);
      triggerStampAnimation();
      message.success('已核验确认 · 加盖印鉴');
      await fetchInvoice();
      window.dispatchEvent(new Event('invoice:refresh-shell'));
      if (siblingIds.length > 1) {
        window.setTimeout(() => stepInvoice(1), 540);
      }
    } catch (err) {
      message.error(extractApiErrorMessage(err, '确认发票失败'));
    } finally {
      setConfirming(false);
    }
  }, [invoice, confirming, fetchInvoice, siblingIds.length, stepInvoice]);

  const handleStatusTransition = async (nextStatus: InvoiceStatus, label: string) => {
    if (!invoice) return;
    try {
      const updated = await patchInvoice(invoice.id, { status: nextStatus });
      setInvoice((prev) => (prev ? { ...prev, ...updated } : prev));
      message.success(`已更新状态为「${label}」`);
      window.dispatchEvent(new Event('invoice:refresh-shell'));
    } catch (err) {
      message.error(extractApiErrorMessage(err, '状态更新失败'));
    }
  };

  const handleReprocess = async () => {
    if (!invoice) return;
    setReprocessing(true);
    try {
      await reprocessInvoice(invoice.id);
      message.success('重新解析完成');
      await fetchInvoice();
    } catch (err) {
      message.error(extractApiErrorMessage(err, '重新解析失败'));
    } finally {
      setReprocessing(false);
    }
  };

  const handleDeleteCurrent = () => {
    if (!invoice) return;
    Modal.confirm({
      title: '确认删除此发票',
      content: `将永久删除「${invoice.invoice_number || invoice.file_name}」，是否继续？`,
      okText: '确认删除',
      okType: 'danger',
      cancelText: '取消',
      onOk: async () => {
        try {
          await deleteInvoice(invoice.id);
          message.success('发票已删除');
          window.dispatchEvent(new Event('invoice:refresh-shell'));
          navigate('/');
        } catch (err) {
          message.error(extractApiErrorMessage(err, '删除失败'));
        }
      },
    });
  };

  const handleOpenAddToSet = async () => {
    try {
      const sets = await listReimbursementSets();
      setReimbSets(sets);
      setTargetSetId(sets[0]?.id);
      setSetModalOpen(true);
    } catch (err) {
      message.error(extractApiErrorMessage(err, '加载报销集失败'));
    }
  };

  const handleConfirmAssignSet = async () => {
    if (!invoice || !targetSetId) return;
    setAssigningSet(true);
    try {
      const updated = await addItemsToReimbursementSet(targetSetId, [invoice.id]);
      message.success(`已归入报销集「${updated.name}」`);
      setSetModalOpen(false);
      await fetchInvoice();
      window.dispatchEvent(new Event('invoice:refresh-shell'));
    } catch (err) {
      message.error(extractApiErrorMessage(err, '归入报销集失败'));
    } finally {
      setAssigningSet(false);
    }
  };

  // Keyboard shortcuts: J / K / Alt+Arrow for prev/next, Cmd+Enter for confirm & next
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const isEditingInput =
        target?.tagName === 'INPUT' ||
        target?.tagName === 'TEXTAREA' ||
        target?.isContentEditable;

      if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
        e.preventDefault();
        void handleConfirmAndNext();
        return;
      }

      if (!isEditingInput) {
        if (e.key.toLowerCase() === 'j' || (e.altKey && e.key === 'ArrowRight')) {
          e.preventDefault();
          stepInvoice(1);
        } else if (e.key.toLowerCase() === 'k' || (e.altKey && e.key === 'ArrowLeft')) {
          e.preventDefault();
          stepInvoice(-1);
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [stepInvoice, handleConfirmAndNext]);

  const handleFocusFromPreview = (zoneKey: string) => {
    setActiveZone(zoneKey);
    const input = fieldInputRefs.current[zoneKey];
    if (input) {
      input.scrollIntoView({ behavior: 'smooth', block: 'center' });
      input.focus();
      input.select();
    }
  };

  const activeBBoxes = useMemo<FieldBBoxes>(() => {
    const fromBackend = invoice?.field_bboxes;
    if (fromBackend && Object.keys(fromBackend).length > 0) {
      return { ...STANDARD_EINVOICE_BBOXES, ...fromBackend };
    }
    return STANDARD_EINVOICE_BBOXES;
  }, [invoice?.field_bboxes]);

  if (loading) {
    return (
      <div className={styles.loadingWrap}>
        <Spin size="large" />
      </div>
    );
  }

  if (!invoice) {
    return (
      <div className={styles.loadingWrap}>
        <div>未找到该发票记录</div>
      </div>
    );
  }

  const statusPill = getStatusPillInfo(invoice);
  const unresolvedDiffs = (invoice.parsing_diffs || []).filter((d) => !d.resolved);
  const isVerified =
    invoice.status === InvoiceStatus.CONFIRMED ||
    invoice.status === InvoiceStatus.REIMBURSED ||
    invoice.status === InvoiceStatus.NOT_REIMBURSED;
  const isPendingReview =
    invoice.status === InvoiceStatus.UPLOADED ||
    invoice.status === InvoiceStatus.PROCESSING ||
    invoice.status === InvoiceStatus.PENDING ||
    invoice.status === InvoiceStatus.REVIEWING;

  const wtParts = splitCurrency(invoice.total_with_tax);
  const inlineUrl = getInvoiceFileUrl(invoice.id, { inline: true });
  const downloadUrl = getInvoiceFileUrl(invoice.id, { download: true });

  return (
    <div className={styles.pageContainer} data-testid="invoice-detail-page">
      {/* Sticky 56px Top Proofreading Bar */}
      <header className={styles.topbar} data-testid="detail-topbar">
        <div className={styles.topbarLeft}>
          <button
            type="button"
            className={`${styles.btn} ${styles.btnSm}`}
            onClick={() => navigate('/')}
            data-testid="detail-back-btn"
          >
            ← 返回列表
          </button>
          <span className={`mono ${styles.topNumber}`} data-testid="detail-invoice-number">
            {invoice.invoice_number || `发票 #${invoice.id}`}
          </span>
          <span className={`${styles.statusPill} ${statusPill.cls}`}>
            <span className={styles.sDot} />
            {statusPill.label}
          </span>
          {currentIndex >= 0 && (
            <span className={`tabular ${styles.topIndex}`}>
              第 {currentIndex + 1} / {siblingIds.length} 张
            </span>
          )}
          <div className={styles.stepBtns}>
            <button
              type="button"
              className={`${styles.btn} ${styles.btnSm}`}
              disabled={siblingIds.length <= 1}
              onClick={() => stepInvoice(-1)}
              title="上一张 (快捷键 K)"
              data-testid="detail-prev-btn"
            >
              ← 上一张
            </button>
            <button
              type="button"
              className={`${styles.btn} ${styles.btnSm}`}
              disabled={siblingIds.length <= 1}
              onClick={() => stepInvoice(1)}
              title="下一张 (快捷键 J)"
              data-testid="detail-next-btn"
            >
              下一张 →
            </button>
          </div>
        </div>

        {/* Dynamic Status Actions — ZERO disabled placeholder buttons */}
        <div className={styles.topbarActions}>
          {invoice.duplicate_warning ? (
            <>
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm}`}
                onClick={() => void handleReprocess()}
                disabled={reprocessing}
              >
                重新解析
              </button>
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm} ${styles.btnDangerSoft}`}
                onClick={handleDeleteCurrent}
              >
                删除重复票
              </button>
            </>
          ) : isPendingReview ? (
            <>
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm}`}
                onClick={() => void handleReprocess()}
                disabled={reprocessing}
              >
                {reprocessing ? '解析中...' : '重新解析'}
              </button>
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm} ${styles.btnPrimary}`}
                onClick={() => void handleConfirmAndNext()}
                disabled={confirming}
                data-testid="confirm-and-next-btn"
              >
                {confirming ? '核验中...' : '确认并下一张 (⌘↵)'}
              </button>
            </>
          ) : invoice.status === InvoiceStatus.REIMBURSED ? (
            <>
              <span className={styles.archivedBadge}>✓ 已归档</span>
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm}`}
                onClick={() => void handleStatusTransition(InvoiceStatus.REVIEWING, '待审核')}
              >
                撤回待校对
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm}`}
                onClick={() => void handleOpenAddToSet()}
              >
                归入报销集
              </button>
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm} ${styles.btnPrimary}`}
                onClick={() => void handleStatusTransition(InvoiceStatus.REIMBURSED, '已报销')}
                data-testid="mark-reimbursed-btn"
              >
                标记已报销
              </button>
            </>
          )}
        </div>
      </header>

      {/* Split-Screen Golden Layout: 496px Left Structured Proofreading + Flex Right Sticky Preview */}
      <div className={styles.splitBody}>
        {/* Left Structured Panel */}
        <div className={styles.leftPanel}>
          {/* Duplicate Warning Banner */}
          {invoice.duplicate_warning && (
            <div className={`${styles.conflictBox} ${styles.conflictDanger}`}>
              <div className={styles.conflictHead}>
                <strong>⚠ 检测到重复票据风险</strong>
                <button
                  type="button"
                  className={`${styles.btn} ${styles.btnSm} ${styles.btnDangerSoft}`}
                  onClick={handleDeleteCurrent}
                >
                  删除此重复票
                </button>
              </div>
              <div className={styles.conflictDesc}>{invoice.duplicate_warning}</div>
            </div>
          )}

          {/* Dual-Engine Conflict Resolution Card */}
          {unresolvedDiffs.length > 0 && (
            <div className={styles.conflictBox} data-testid="conflict-resolution-box">
              <div className={styles.conflictHead}>
                <strong>● 双引擎发现 {unresolvedDiffs.length} 处字段差异（悬停可联动定位）</strong>
                <button
                  type="button"
                  className={`${styles.btn} ${styles.btnSm} ${styles.btnPrimary}`}
                  onClick={() => void handleAcceptAllAI()}
                  data-testid="accept-all-ai-btn"
                >
                  全部采纳 AI
                </button>
              </div>

              {unresolvedDiffs.map((diff) => (
                <div
                  key={diff.id}
                  className={styles.conflictItem}
                  onMouseEnter={() => setActiveZone(diff.field_name)}
                  onMouseLeave={() => setActiveZone(null)}
                >
                  <div className={styles.conflictItemHead}>
                    <span>{ZONE_LABELS[diff.field_name] || diff.field_name}</span>
                    <span className={styles.conflictHint}>点击下方胶囊一键裁决</span>
                  </div>
                  <div className={styles.engineCompareGrid}>
                    <button
                      type="button"
                      className={styles.engineCapsule}
                      disabled={resolvingDiffId === diff.id}
                      onClick={() => void handleResolveOneDiff(diff.id, 'ocr')}
                    >
                      <span className={styles.engineCapHead}>
                        <span>本地 OCR</span>
                        <span className="mono">备选</span>
                      </span>
                      <span className={`mono ${styles.engineCapVal}`}>
                        {diff.ocr_value || '-'}
                      </span>
                    </button>
                    <button
                      type="button"
                      className={`${styles.engineCapsule} ${styles.engineCapsuleAi}`}
                      disabled={resolvingDiffId === diff.id}
                      onClick={() => void handleResolveOneDiff(diff.id, 'llm')}
                    >
                      <span className={styles.engineCapHead}>
                        <span className={styles.aiTag}>AI 视觉推荐</span>
                        <span className="mono">采纳</span>
                      </span>
                      <span className={`mono ${styles.engineCapVal}`}>
                        {diff.llm_value || '-'}
                      </span>
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}

          {/* Amount & Reimbursable Determination Card */}
          <div className={styles.detailCard}>
            <div className={styles.detailCardHead}>
              <span>金额与报销核定</span>
              <span className={styles.headHint}>悬停联动右图</span>
            </div>
            <div className={styles.detailCardBody}>
              <div className={styles.amountGrid}>
                <div
                  className={`${styles.amountBox} ${
                    activeZone === 'total_with_tax' ? styles.zoneActive : ''
                  }`}
                  onMouseEnter={() => setActiveZone('total_with_tax')}
                  onMouseLeave={() => setActiveZone(null)}
                >
                  <div className={styles.amountBoxLabel}>价税合计</div>
                  <div className={`tabular ${styles.amountBoxValLg}`}>
                    <span className={styles.cur}>¥</span>
                    {wtParts.intPart}
                    <span className={styles.dec}>.{wtParts.decPart}</span>
                  </div>
                </div>
                <div
                  className={`${styles.amountBox} ${
                    activeZone === 'amount' ? styles.zoneActive : ''
                  }`}
                  onMouseEnter={() => setActiveZone('amount')}
                  onMouseLeave={() => setActiveZone(null)}
                >
                  <div className={styles.amountBoxLabel}>不含税额</div>
                  <div className={`tabular ${styles.amountBoxVal}`}>
                    {fmtPlain(invoice.amount)}
                  </div>
                </div>
                <div
                  className={`${styles.amountBox} ${
                    activeZone === 'tax_amount' ? styles.zoneActive : ''
                  }`}
                  onMouseEnter={() => setActiveZone('tax_amount')}
                  onMouseLeave={() => setActiveZone(null)}
                >
                  <div className={styles.amountBoxLabel}>
                    税额{invoice.tax_rate ? ` (${invoice.tax_rate})` : ''}
                  </div>
                  <div className={`tabular ${styles.amountBoxVal}`}>
                    {fmtPlain(invoice.tax_amount)}
                  </div>
                </div>
              </div>

              {/* Approved Reimbursable Amount (Persisted via PATCH) */}
              <div className={styles.reimbSplitRow}>
                <div className={styles.reimbLeft}>
                  <div className={styles.reimbTitle}>核定实报金额</div>
                  <input
                    className={styles.reimbNoteInput}
                    type="text"
                    value={draft.reimbursement_note || ''}
                    onChange={(e) =>
                      setDraft((prev) => ({ ...prev, reimbursement_note: e.target.value }))
                    }
                    onBlur={(e) => void saveFieldPatch('reimbursement_note', e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.currentTarget.blur();
                      }
                    }}
                    placeholder="默认等于票面金额；差旅超标可直接填写核减备注..."
                    data-testid="reimbursement-note-input"
                  />
                </div>
                <div className={styles.reimbInputWrap}>
                  <span className={`mono ${styles.reimbYen}`}>¥</span>
                  <input
                    className={`mono ${styles.reimbInput}`}
                    type="number"
                    step="0.01"
                    value={draft.reimbursable_amount || ''}
                    onChange={(e) =>
                      setDraft((prev) => ({ ...prev, reimbursable_amount: e.target.value }))
                    }
                    onBlur={(e) => void saveFieldPatch('reimbursable_amount', e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.currentTarget.blur();
                      }
                    }}
                    data-testid="reimbursable-amount-input"
                  />
                </div>
              </div>
            </div>
          </div>

          {/* Core Invoice Fields Card (Fixed 84px nowrap labels, click inline edit, spatial linked) */}
          <div className={styles.detailCard}>
            <div className={styles.detailCardHead}>
              <span>票面与购销信息</span>
              <span className={styles.headHint}>
                {savingField ? '正在保存...' : '点击原地编辑 · 失焦自动保存'}
              </span>
            </div>
            <div className={styles.detailCardBody}>
              <div className={styles.kvList}>
                {(
                  [
                    { key: 'invoice_number', label: '发票号码', mono: true, copyable: true },
                    { key: 'issue_date', label: '开票日期', mono: true },
                    { key: 'seller_name', label: '销方名称', bold: true },
                    { key: 'seller_tax_id', label: '销方税号', mono: true },
                    { key: 'buyer_name', label: '购方名称' },
                    { key: 'buyer_tax_id', label: '购方税号', mono: true },
                    { key: 'item_name', label: '货物与服务' },
                  ] as Array<{
                    key: string;
                    label: string;
                    mono?: boolean;
                    bold?: boolean;
                    copyable?: boolean;
                  }>
                ).map((row) => (
                  <div
                    key={row.key}
                    className={`${styles.kvRow} ${
                      activeZone === row.key ? styles.zoneActive : ''
                    }`}
                    onMouseEnter={() => setActiveZone(row.key)}
                    onMouseLeave={() => setActiveZone(null)}
                    data-testid={`field-row-${row.key}`}
                  >
                    <span className={styles.kvLabel}>{row.label}</span>
                    <div className={styles.kvVal}>
                      <input
                        ref={(el) => {
                          fieldInputRefs.current[row.key] = el;
                        }}
                        className={`${styles.inlineInput} ${row.mono ? 'mono' : ''} ${
                          row.bold ? styles.boldInput : ''
                        }`}
                        value={draft[row.key] || ''}
                        onFocus={() => setActiveZone(row.key)}
                        onBlur={(e) => {
                          setActiveZone(null);
                          void saveFieldPatch(row.key, e.target.value);
                        }}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') e.currentTarget.blur();
                        }}
                        onChange={(e) =>
                          setDraft((prev) => ({ ...prev, [row.key]: e.target.value }))
                        }
                        placeholder="-"
                        data-testid={`field-input-${row.key}`}
                      />
                      {row.copyable && draft[row.key] && (
                        <button
                          type="button"
                          className={`${styles.btn} ${styles.btnSm} ${styles.btnGhost}`}
                          onClick={() => {
                            void navigator.clipboard?.writeText(draft[row.key]);
                            message.success('已复制发票号码');
                          }}
                        >
                          复制
                        </button>
                      )}
                    </div>
                  </div>
                ))}

                <div className={styles.kvRow}>
                  <span className={styles.kvLabel}>归属人</span>
                  <div className={styles.kvVal}>
                    <input
                      className={styles.inlineInput}
                      value={draft.owner || ''}
                      onChange={(e) =>
                        setDraft((prev) => ({ ...prev, owner: e.target.value }))
                      }
                      onBlur={(e) => void saveFieldPatch('owner', e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') e.currentTarget.blur();
                      }}
                      placeholder="填写归属人..."
                    />
                  </div>
                </div>

                <div className={styles.kvRow}>
                  <span className={styles.kvLabel}>所属报销集</span>
                  <div className={styles.kvVal}>
                    {invoice.reimbursement_set_name ? (
                      <button
                        type="button"
                        className={styles.setLinkBtn}
                        onClick={() =>
                          navigate(`/reimbursement-sets?setId=${invoice.reimbursement_set_id}`)
                        }
                      >
                        {invoice.reimbursement_set_name} →
                      </button>
                    ) : (
                      <button
                        type="button"
                        className={styles.setLinkMuted}
                        onClick={() => void handleOpenAddToSet()}
                      >
                        未归集 · 点击归入报销集
                      </button>
                    )}
                  </div>
                </div>
              </div>
            </div>
          </div>

          {/* Structured Line-Items Mini Table */}
          <div className={styles.detailCard}>
            <div className={styles.detailCardHead}>
              <span>货物或应税劳务明细</span>
              <span className={`mono ${styles.headHint}`}>{invoice.file_name}</span>
            </div>
            <div className={styles.itemsTableWrap}>
              <table className={styles.itemsTable}>
                <thead>
                  <tr>
                    <th>项目名称</th>
                    <th>规格</th>
                    <th className={styles.numCol}>数量</th>
                    <th className={styles.numCol}>金额</th>
                    <th className={styles.numCol}>税率</th>
                    <th className={styles.numCol}>税额</th>
                  </tr>
                </thead>
                <tbody>
                  <tr>
                    <td className={styles.itemNameCell}>{invoice.item_name || '-'}</td>
                    <td>{invoice.specification || '-'}</td>
                    <td className={`tabular ${styles.numCol}`}>
                      {invoice.quantity != null ? invoice.quantity : '-'}
                    </td>
                    <td className={`tabular ${styles.numCol}`}>
                      {invoice.amount != null ? fmtPlain(invoice.amount) : '-'}
                    </td>
                    <td className={`mono ${styles.numCol}`}>{invoice.tax_rate || '-'}</td>
                    <td className={`tabular ${styles.numCol}`}>
                      {invoice.tax_amount != null ? fmtPlain(invoice.tax_amount) : '-'}
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>

        {/* Right Sticky Full-Height Original File Spatial Previewer */}
        <div className={styles.rightPanel} data-testid="spatial-preview-panel">
          <div className={styles.previewToolbar}>
            <div className={styles.previewToolbarLeft}>
              <span className={styles.previewTitle}>原件空间对照</span>
              <span className={styles.spatialChip} data-testid="spatial-status-chip">
                {activeZone
                  ? `已联动定位：${ZONE_LABELS[activeZone] || activeZone}`
                  : '悬停左侧字段或点击票面联动'}
              </span>
            </div>

            <div className={styles.previewToolbarRight}>
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm} ${
                  showHotspots ? styles.btnActiveSoft : ''
                }`}
                onClick={() => setShowHotspots((prev) => !prev)}
                title="开启/关闭票面空间定位热区"
              >
                热区
              </button>
              {isDark && (
                <button
                  type="button"
                  className={`${styles.btn} ${styles.btnSm} ${
                    paperInvert ? styles.btnActiveSoft : ''
                  }`}
                  onClick={() => setPaperInvert((prev) => !prev)}
                  title="暗房模式下切换原件护眼反色 / 纸面本色"
                  data-testid="paper-invert-btn"
                >
                  {paperInvert ? '纸面本色' : '护眼反色'}
                </button>
              )}
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm}`}
                onClick={() => setZoom((z) => Math.max(0.6, +(z - 0.12).toFixed(2)))}
                title="缩小"
              >
                −
              </button>
              <span className={`mono ${styles.zoomLabel}`}>{Math.round(zoom * 100)}%</span>
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm}`}
                onClick={() => setZoom((z) => Math.min(1.6, +(z + 0.12).toFixed(2)))}
                title="放大"
              >
                +
              </button>
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm}`}
                onClick={() => setRotation((r) => (r + 90) % 360)}
                title="顺时针旋转 90°"
              >
                ↻ 旋转
              </button>
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm}`}
                onClick={() => {
                  setZoom(1);
                  setRotation(0);
                }}
                title="适应宽度"
              >
                适应
              </button>
              <a
                href={inlineUrl}
                target="_blank"
                rel="noopener noreferrer"
                className={`${styles.btn} ${styles.btnSm}`}
              >
                新窗
              </a>
              <a
                href={downloadUrl}
                download
                className={`${styles.btn} ${styles.btnSm}`}
                data-testid="download-original-btn"
              >
                下载
              </a>
            </div>
          </div>

          <div className={styles.previewStage}>
            <div
              className={`${styles.docViewport} ${paperInvert ? styles.docInverted : ''}`}
              style={{
                transform: `scale(${zoom}) rotate(${rotation}deg)`,
              }}
            >
              {/* Verified Seal Stamp Drop Overlay */}
              {isVerified && (
                <div
                  className={`${styles.verifiedStamp} ${
                    stampDropping ? styles.stampDropping : ''
                  }`}
                  data-testid="verified-seal-stamp"
                >
                  双引擎已核验
                </div>
              )}

              {/* Real Original File Rendering (?inline=1) */}
              {invoice.file_type === 'pdf' ? (
                <iframe
                  src={`${inlineUrl}#toolbar=0&navpanes=0&view=FitH`}
                  className={styles.pdfFrame}
                  title="发票原件 PDF 预览"
                  data-testid="pdf-preview-iframe"
                />
              ) : (
                <img
                  src={inlineUrl}
                  alt="发票原件预览"
                  className={styles.imagePreview}
                  data-testid="image-preview"
                />
              )}

              {/* Spatial Proofreading Bidirectional Hotspot Overlay */}
              {showHotspots && (
                <div
                  className={styles.hotspotLayer}
                  aria-label="原件字段空间联动定位层"
                  data-testid="spatial-hotspot-layer"
                >
                  {Object.entries(activeBBoxes).map(([zoneKey, box]) => {
                    if (!box || box.length !== 4) return null;
                    const [x0, y0, x1, y1] = box;
                    const isLit = activeZone === zoneKey;
                    const label = ZONE_LABELS[zoneKey] || zoneKey;
                    return (
                      <button
                        key={zoneKey}
                        type="button"
                        className={`${styles.hotspotBox} ${isLit ? styles.hotspotLit : ''}`}
                        style={{
                          left: `${(x0 * 100).toFixed(2)}%`,
                          top: `${(y0 * 100).toFixed(2)}%`,
                          width: `${Math.max(4, (x1 - x0) * 100).toFixed(2)}%`,
                          height: `${Math.max(3, (y1 - y0) * 100).toFixed(2)}%`,
                        }}
                        onMouseEnter={() => setActiveZone(zoneKey)}
                        onMouseLeave={() => setActiveZone(null)}
                        onClick={() => handleFocusFromPreview(zoneKey)}
                        title={`点击定位并编辑「${label}」`}
                        data-testid={`spatial-zone-${zoneKey}`}
                      >
                        <span className={styles.hotspotTag}>票面定位 · {label}</span>
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
          </div>
        </div>
      </div>

      {/* Assign to Reimbursement Set Modal */}
      <Modal
        title="归入报销集"
        open={setModalOpen}
        onOk={handleConfirmAssignSet}
        onCancel={() => setSetModalOpen(false)}
        confirmLoading={assigningSet}
        okText="确认归入"
        cancelText="取消"
        okButtonProps={{ disabled: reimbSets.length === 0 }}
      >
        {reimbSets.length === 0 ? (
          <div style={{ padding: '16px 0', color: 'var(--text-muted)' }}>
            暂无已有报销集，请先前往「报销集」页面新建。
          </div>
        ) : (
          <div style={{ marginTop: 12 }}>
            <Select
              style={{ width: '100%' }}
              value={targetSetId}
              onChange={(val) => setTargetSetId(val)}
              options={reimbSets.map((s) => ({
                label: `${s.name}（${s.item_count} 张）`,
                value: s.id,
              }))}
            />
          </div>
        )}
      </Modal>
    </div>
  );
}
