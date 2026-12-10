import { useAuth } from '../services/auth';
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
  invoice_number: [0.676, 0.068, 0.946, 0.104],
  issue_date: [0.676, 0.102, 0.900, 0.138],
  buyer_name: [0.062, 0.256, 0.484, 0.296],
  buyer_tax_id: [0.062, 0.298, 0.484, 0.340],
  seller_name: [0.510, 0.256, 0.936, 0.296],
  seller_tax_id: [0.510, 0.298, 0.936, 0.340],
  item_name: [0.062, 0.464, 0.520, 0.510],
  amount: [0.546, 0.464, 0.700, 0.510],
  tax_amount: [0.796, 0.464, 0.936, 0.510],
  total_with_tax: [0.546, 0.706, 0.742, 0.752],
};

const MONETARY_FIELDS = new Set([
  'reimbursable_amount',
  'total_with_tax',
  'amount',
  'tax_amount',
]);

function fmtPlain(val: number | string | null | undefined): string {
  if (val == null || val === '') return '待补录';
  const n = Number(val);
  if (Number.isNaN(n)) return '待补录';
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
  const { canWrite } = useAuth();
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
  const [editingAmountField, setEditingAmountField] = useState<string | null>(null);
  const [customDiffValues, setCustomDiffValues] = useState<Record<number, string>>({});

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
  const activeInvoiceIdRef = useRef<number>(invoiceId);
  activeInvoiceIdRef.current = invoiceId;
  const fetchSeqRef = useRef(0);
  const pendingSavesRef = useRef<Set<Promise<boolean>>>(new Set());
  const failedFieldsRef = useRef<Set<string>>(new Set());
  const navTimerRef = useRef<number | null>(null);

  const syncDraftFromInvoice = (data: InvoiceDetail) => {
    const reimbStr =
      data.reimbursable_amount != null
        ? Number(data.reimbursable_amount).toFixed(2)
        : data.total_with_tax != null
          ? Number(data.total_with_tax).toFixed(2)
          : '';
    setDraft({
      invoice_number: data.invoice_number || '',
      issue_date: data.issue_date || '',
      seller_name: data.seller_name || '',
      seller_tax_id: data.seller_tax_id || '',
      buyer_name: data.buyer_name || '',
      buyer_tax_id: data.buyer_tax_id || '',
      item_name: data.item_name || '',
      owner: data.owner || '',
      total_with_tax: data.total_with_tax != null ? Number(data.total_with_tax).toFixed(2) : '',
      amount: data.amount != null ? Number(data.amount).toFixed(2) : '',
      tax_amount: data.tax_amount != null ? Number(data.tax_amount).toFixed(2) : '',
      reimbursable_amount: reimbStr,
      reimbursement_note: data.reimbursement_note || '',
    });
  };

  const fetchInvoice = useCallback(async () => {
    if (!Number.isFinite(invoiceId)) return;
    const targetId = invoiceId;
    const reqSeq = ++fetchSeqRef.current;
    setLoading(true);
    try {
      const data = await getInvoice(targetId);
      if (reqSeq !== fetchSeqRef.current || activeInvoiceIdRef.current !== targetId) return;
      setInvoice(data);
      syncDraftFromInvoice(data);
    } catch (error) {
      if (reqSeq !== fetchSeqRef.current || activeInvoiceIdRef.current !== targetId) return;
      message.error('获取发票详情失败');
      console.error(error);
    } finally {
      if (reqSeq === fetchSeqRef.current && activeInvoiceIdRef.current === targetId) {
        setLoading(false);
      }
    }
  }, [invoiceId]);

  useEffect(() => {
    setZoom(1);
    setRotation(0);
    setActiveZone(null);
    setStampDropping(false);
    setEditingAmountField(null);
    setCustomDiffValues({});
    failedFieldsRef.current.clear();
    if (navTimerRef.current !== null) {
      window.clearTimeout(navTimerRef.current);
      navTimerRef.current = null;
    }
    void fetchInvoice();
    return () => {
      if (navTimerRef.current !== null) {
        window.clearTimeout(navTimerRef.current);
        navTimerRef.current = null;
      }
    };
  }, [fetchInvoice]);

  // Load sibling invoice queue for Prev/Next navigation
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const resp = await listInvoices({ page: 1, page_size: 100 });
        if (!cancelled) {
          setSiblingIds(resp.items.map((item) => item.id));
        }
      } catch {
        // Non-blocking
      }
    })();
    return () => {
      cancelled = true;
    };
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
    (field: string, rawValue: string): Promise<boolean> => {
      if (!canWrite || !invoice) return Promise.resolve(true);
      const targetId = invoice.id;
      const currentVal = (invoice as unknown as Record<string, unknown>)[field];

      const run = async (): Promise<boolean> => {
        if (MONETARY_FIELDS.has(field)) {
          const trimmed = rawValue.trim();
          const parsed = trimmed === '' ? null : Number(trimmed);
          if (parsed !== null && (!Number.isFinite(parsed) || Math.abs(parsed) >= 1e10)) {
            failedFieldsRef.current.add(field);
            message.warning(`请输入合法的${ZONE_LABELS[field] || '金额'}`);
            return false;
          }
          const prevNum =
            field === 'reimbursable_amount'
              ? invoice.reimbursable_amount != null
                ? Number(invoice.reimbursable_amount)
                : invoice.total_with_tax != null
                  ? Number(invoice.total_with_tax)
                  : null
              : currentVal != null
                ? Number(currentVal)
                : null;
          if (parsed === prevNum) {
            failedFieldsRef.current.delete(field);
            if (parsed !== null && activeInvoiceIdRef.current === targetId) {
              setDraft((prev) => ({ ...prev, [field]: parsed.toFixed(2) }));
            }
            return true;
          }
          setSavingField(field);
          try {
            const updated = await patchInvoice(targetId, { [field]: parsed });
            if (activeInvoiceIdRef.current !== targetId) return true;
            failedFieldsRef.current.delete(field);
            setInvoice((prev) => (prev && prev.id === targetId ? { ...prev, ...updated } : prev));
            setDraft((prev) => {
              const next: Record<string, string> = {
                ...prev,
                [field]: parsed !== null ? parsed.toFixed(2) : '',
              };
              if (field === 'total_with_tax' && updated.reimbursable_amount == null) {
                next.reimbursable_amount = parsed !== null ? parsed.toFixed(2) : '';
              }
              return next;
            });
            message.success(
              `${field === 'reimbursable_amount' ? '核定实报金额' : ZONE_LABELS[field] || '金额'}已保存`
            );
            window.dispatchEvent(new Event('invoice:refresh-shell'));
            return true;
          } catch (err) {
            if (activeInvoiceIdRef.current === targetId) {
              failedFieldsRef.current.add(field);
              message.error(extractApiErrorMessage(err, '保存金额失败'));
            }
            return false;
          } finally {
            if (activeInvoiceIdRef.current === targetId) {
              setSavingField(null);
            }
          }
        }

        const currentStr = currentVal == null ? '' : String(currentVal);
        if (rawValue === currentStr) {
          failedFieldsRef.current.delete(field);
          return true;
        }
        setSavingField(field);
        try {
          const payload: Record<string, unknown> = {
            [field]: rawValue.trim() === '' ? null : rawValue.trim(),
          };
          const updated = await patchInvoice(targetId, payload);
          if (activeInvoiceIdRef.current !== targetId) return true;
          failedFieldsRef.current.delete(field);
          setInvoice((prev) => (prev && prev.id === targetId ? { ...prev, ...updated } : prev));
          message.success(`${ZONE_LABELS[field] || '字段'}已保存`);
          window.dispatchEvent(new Event('invoice:refresh-shell'));
          return true;
        } catch (err) {
          if (activeInvoiceIdRef.current === targetId) {
            failedFieldsRef.current.add(field);
            message.error(extractApiErrorMessage(err, '保存字段失败'));
          }
          return false;
        } finally {
          if (activeInvoiceIdRef.current === targetId) {
            setSavingField(null);
          }
        }
      };

      const promise = run();
      pendingSavesRef.current.add(promise);
      void promise.finally(() => {
        pendingSavesRef.current.delete(promise);
      });
      return promise;
    },
    [canWrite, invoice]
  );

  const triggerStampAnimation = () => {
    setStampDropping(false);
    window.requestAnimationFrame(() => {
      setStampDropping(true);
    });
  };

  const handleResolveOneDiff = async (
    diffId: number,
    source: 'ocr' | 'llm' | 'custom',
    customValue?: string
  ) => {
    if (!invoice) return;
    if (source === 'custom' && !(customValue || '').trim()) {
      message.warning('请输入要采纳的自定义值');
      return;
    }
    const targetId = invoice.id;
    setResolvingDiffId(diffId);
    try {
      const res = await resolveDiff(
        targetId,
        diffId,
        source,
        source === 'custom' ? customValue?.trim() : undefined
      );
      if (activeInvoiceIdRef.current !== targetId) return;
      if (res.all_resolved) {
        triggerStampAnimation();
        message.success('差异全部裁决完成 · 已加盖「双引擎已核验」印鉴');
      } else {
        const label = source === 'custom' ? '手动输入' : source.toUpperCase();
        message.success(`已采纳 ${label} 值：${res.final_value}`);
      }
      await fetchInvoice();
      window.dispatchEvent(new Event('invoice:refresh-shell'));
    } catch (err) {
      if (activeInvoiceIdRef.current === targetId) {
        message.error(extractApiErrorMessage(err, '解决差异失败'));
      }
    } finally {
      if (activeInvoiceIdRef.current === targetId) {
        setResolvingDiffId(null);
      }
    }
  };

  const handleAcceptAllAI = async () => {
    if (!invoice) return;
    const targetId = invoice.id;
    const unresolved = (invoice.parsing_diffs || []).filter((d) => !d.resolved);
    try {
      for (const d of unresolved) {
        await resolveDiff(targetId, d.id, d.llm_value ? 'llm' : 'ocr');
      }
      if (activeInvoiceIdRef.current !== targetId) return;
      triggerStampAnimation();
      message.success('已全部采纳 AI 视觉校对结果 · 自动加盖核验印鉴');
      await fetchInvoice();
      window.dispatchEvent(new Event('invoice:refresh-shell'));
    } catch (err) {
      if (activeInvoiceIdRef.current === targetId) {
        message.error(extractApiErrorMessage(err, '批量采纳失败'));
      }
    }
  };

  const handleConfirmAndNext = useCallback(async () => {
    if (!invoice || confirming) return;
    if (invoice.status === InvoiceStatus.REIMBURSED) {
      message.warning('已报销发票不可再次确认');
      return;
    }
    const targetId = invoice.id;
    setConfirming(true);
    try {
      // Flush active input blur so in-progress field edits register into pendingSavesRef
      if (document.activeElement instanceof HTMLInputElement) {
        document.activeElement.blur();
        await Promise.resolve();
      }
      while (pendingSavesRef.current.size > 0) {
        const snapshot = Array.from(pendingSavesRef.current);
        const results = await Promise.all(snapshot);
        if (activeInvoiceIdRef.current !== targetId) return;
        if (results.some((ok) => !ok)) {
          message.warning('存在未保存成功的字段，请修正后再确认');
          return;
        }
      }
      if (activeInvoiceIdRef.current !== targetId) return;
      if (failedFieldsRef.current.size > 0) {
        const labels = Array.from(failedFieldsRef.current)
          .map((k) => ZONE_LABELS[k] || k)
          .join('、');
        message.warning(`存在保存失败的字段（${labels}），请修正并重新保存后再确认`);
        return;
      }

      await confirmInvoice(targetId);
      if (activeInvoiceIdRef.current !== targetId) return;
      triggerStampAnimation();
      message.success('已核验确认 · 加盖印鉴');
      await fetchInvoice();
      window.dispatchEvent(new Event('invoice:refresh-shell'));
      if (siblingIds.length > 1 && activeInvoiceIdRef.current === targetId) {
        navTimerRef.current = window.setTimeout(() => {
          navTimerRef.current = null;
          if (activeInvoiceIdRef.current === targetId) {
            stepInvoice(1);
          }
        }, 540);
      }
    } catch (err) {
      if (activeInvoiceIdRef.current === targetId) {
        message.error(extractApiErrorMessage(err, '确认发票失败'));
      }
    } finally {
      if (activeInvoiceIdRef.current === targetId) {
        setConfirming(false);
      }
    }
  }, [invoice, confirming, fetchInvoice, siblingIds.length, stepInvoice]);

  const handleStatusTransition = async (nextStatus: InvoiceStatus, label: string) => {
    if (!invoice) return;
    const targetId = invoice.id;
    try {
      const updated = await patchInvoice(targetId, { status: nextStatus });
      if (activeInvoiceIdRef.current !== targetId) return;
      setInvoice((prev) => (prev && prev.id === targetId ? { ...prev, ...updated } : prev));
      message.success(`已更新状态为「${label}」`);
      window.dispatchEvent(new Event('invoice:refresh-shell'));
    } catch (err) {
      if (activeInvoiceIdRef.current === targetId) {
        message.error(extractApiErrorMessage(err, '状态更新失败'));
      }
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

  const isPendingReviewForShortcut = Boolean(
    invoice &&
      !invoice.duplicate_warning &&
      (invoice.status === InvoiceStatus.UPLOADED ||
        invoice.status === InvoiceStatus.PROCESSING ||
        invoice.status === InvoiceStatus.PENDING ||
        invoice.status === InvoiceStatus.REVIEWING)
  );

  // Keyboard shortcuts: J / K / Alt+Arrow for prev/next, Cmd+Enter for confirm & next
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const isEditingInput =
        target?.tagName === 'INPUT' ||
        target?.tagName === 'TEXTAREA' ||
        target?.isContentEditable;

      if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
        if (!canWrite || !isPendingReviewForShortcut || setModalOpen) return;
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
  }, [stepInvoice, handleConfirmAndNext, isPendingReviewForShortcut, setModalOpen, canWrite]);

  const handleFocusFromPreview = (zoneKey: string) => {
    setActiveZone(zoneKey);
    if (zoneKey === 'total_with_tax' || zoneKey === 'amount' || zoneKey === 'tax_amount') {
      if (!canWrite) return;
      setEditingAmountField(zoneKey);
      window.setTimeout(() => {
        const input = fieldInputRefs.current[zoneKey];
        if (input) {
          input.scrollIntoView({ behavior: 'smooth', block: 'center' });
          input.focus();
          input.select();
        }
      }, 20);
      return;
    }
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

  const hasInlinePreview = ['pdf', 'jpg', 'jpeg', 'png'].includes(invoice.file_type);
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
          {canWrite && (invoice.duplicate_warning ? (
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
          ))}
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
                {canWrite && (
                  <button
                    type="button"
                    className={`${styles.btn} ${styles.btnSm} ${styles.btnDangerSoft}`}
                    onClick={handleDeleteCurrent}
                  >
                    删除此重复票
                  </button>
                )}
              </div>
              <div className={styles.conflictDesc}>{invoice.duplicate_warning}</div>
            </div>
          )}

          {/* Dual-Engine Conflict Resolution Card */}
          {canWrite && unresolvedDiffs.length > 0 && (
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
                  <div className={styles.customDiffRow}>
                    <input
                      type="text"
                      className={`mono ${styles.customDiffInput}`}
                      value={customDiffValues[diff.id] ?? ''}
                      onChange={(e) =>
                        setCustomDiffValues((prev) => ({
                          ...prev,
                          [diff.id]: e.target.value,
                        }))
                      }
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') {
                          e.preventDefault();
                          void handleResolveOneDiff(
                            diff.id,
                            'custom',
                            customDiffValues[diff.id] ?? ''
                          );
                        }
                      }}
                      placeholder="若双引擎均有误，可手动输入正确值..."
                      data-testid={`diff-custom-input-${diff.id}`}
                    />
                    <button
                      type="button"
                      className={`${styles.btn} ${styles.btnSm}`}
                      disabled={
                        resolvingDiffId === diff.id ||
                        !(customDiffValues[diff.id] || '').trim()
                      }
                      onClick={() =>
                        void handleResolveOneDiff(
                          diff.id,
                          'custom',
                          customDiffValues[diff.id] ?? ''
                        )
                      }
                      data-testid={`diff-custom-submit-${diff.id}`}
                    >
                      采纳手填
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
              <span className={styles.headHint}>{canWrite ? "点击金额可原地修改 · 悬停联动右图" : "悬停联动右图"}</span>
            </div>
            <div className={styles.detailCardBody}>
              <div className={styles.amountGrid}>
                {(
                  [
                    {
                      key: 'total_with_tax',
                      label: '价税合计',
                      large: true,
                      raw: invoice.total_with_tax,
                    },
                    {
                      key: 'amount',
                      label: '不含税额',
                      large: false,
                      raw: invoice.amount,
                    },
                    {
                      key: 'tax_amount',
                      label: `税额${invoice.tax_rate ? ` (${invoice.tax_rate})` : ''}`,
                      large: false,
                      raw: invoice.tax_amount,
                    },
                  ] as const
                ).map((item) => {
                  const isEditing = canWrite && editingAmountField === item.key;
                  const parts =
                    item.raw != null && !Number.isNaN(Number(item.raw))
                      ? splitCurrency(item.raw)
                      : null;
                  return (
                    <div
                      key={item.key}
                      className={`${styles.amountBox} ${
                        activeZone === item.key ? styles.zoneActive : ''
                      }`}
                      onMouseEnter={() => setActiveZone(item.key)}
                      onMouseLeave={() => setActiveZone(null)}
                      onClick={() => {
                        if (canWrite && !isEditing) {
                          setEditingAmountField(item.key);
                          window.setTimeout(() => {
                            const el = fieldInputRefs.current[item.key];
                            el?.focus();
                            el?.select();
                          }, 10);
                        }
                      }}
                      data-testid={`amount-box-${item.key}`}
                    >
                      <div className={styles.amountBoxLabelRow}>
                        <span className={styles.amountBoxLabel}>{item.label}</span>
                        {canWrite && <span className={styles.amountEditHint}>点击编辑</span>}
                      </div>
                      {isEditing ? (
                        <div className={styles.amountInlineWrap}>
                          <span className={styles.cur}>¥</span>
                          <input
                            readOnly={!canWrite}
                            ref={(el) => {
                              fieldInputRefs.current[item.key] = el;
                            }}
                            className={`mono ${styles.amountInlineInput}`}
                            type="number"
                            step="0.01"
                            value={draft[item.key] ?? ''}
                            onChange={(e) =>
                              setDraft((prev) => ({ ...prev, [item.key]: e.target.value }))
                            }
                            onFocus={() => setActiveZone(item.key)}
                            onBlur={(e) => {
                              setEditingAmountField(null);
                              setActiveZone(null);
                              void saveFieldPatch(item.key, e.target.value);
                            }}
                            onKeyDown={(e) => {
                              if (e.key === 'Enter') {
                                e.currentTarget.blur();
                              } else if (e.key === 'Escape') {
                                setDraft((prev) => ({
                                  ...prev,
                                  [item.key]:
                                    item.raw != null ? Number(item.raw).toFixed(2) : '',
                                }));
                                setEditingAmountField(null);
                              }
                            }}
                            placeholder="0.00"
                            data-testid={`amount-input-${item.key}`}
                          />
                        </div>
                      ) : item.large ? (
                        <div className={`tabular ${styles.amountBoxValLg}`}>
                          {parts ? (
                            <>
                              <span className={styles.cur}>¥</span>
                              {parts.intPart}
                              <span className={styles.dec}>.{parts.decPart}</span>
                            </>
                          ) : (
                            <span className={styles.amountMissing}>待补录</span>
                          )}
                        </div>
                      ) : (
                        <div className={`tabular ${styles.amountBoxVal}`}>
                          {item.raw != null ? (
                            fmtPlain(item.raw)
                          ) : (
                            <span className={styles.amountMissing}>待补录</span>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>

              {/* Approved Reimbursable Amount (Persisted via PATCH) */}
              <div className={styles.reimbSplitRow}>
                <div className={styles.reimbLeft}>
                  <div className={styles.reimbTitle}>核定实报金额</div>
                  <input
                    className={styles.reimbNoteInput}
                    readOnly={!canWrite}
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
                    placeholder={canWrite ? '默认等于票面金额；差旅超标可直接填写核减备注...' : '无核减备注'}
                    data-testid="reimbursement-note-input"
                  />
                </div>
                <div className={styles.reimbInputWrap}>
                  <span className={`mono ${styles.reimbYen}`}>¥</span>
                  <input
                    className={`mono ${styles.reimbInput}`}
                    readOnly={!canWrite}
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
              {canWrite && (
                <span className={styles.headHint}>
                  {savingField ? '正在保存...' : '点击原地编辑 · 失焦自动保存'}
                </span>
              )}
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
                        readOnly={!canWrite}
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
                      readOnly={!canWrite}
                      className={styles.inlineInput}
                      value={draft.owner || ''}
                      onChange={(e) =>
                        setDraft((prev) => ({ ...prev, owner: e.target.value }))
                      }
                      onBlur={(e) => void saveFieldPatch('owner', e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') e.currentTarget.blur();
                      }}
                      placeholder={canWrite ? '填写归属人...' : '-'}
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
                    ) : canWrite ? (
                      <button
                        type="button"
                        className={styles.setLinkMuted}
                        onClick={() => void handleOpenAddToSet()}
                      >
                        未归集 · 点击归入报销集
                      </button>
                    ) : "未归集"}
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
              <span className={styles.previewTitle}>{hasInlinePreview ? '原件空间对照' : '发票原件'}</span>
              {hasInlinePreview && (
                <span className={styles.spatialChip} data-testid="spatial-status-chip">
                  {activeZone
                    ? `已联动定位：${ZONE_LABELS[activeZone] || activeZone}`
                    : '悬停左侧字段或点击票面联动'}
                </span>
              )}
            </div>

            <div className={styles.previewToolbarRight} style={hasInlinePreview ? undefined : { display: "none" }}>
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
                  {hasInlinePreview ? '双引擎已核验' : '字段已确认'}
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
              ) : hasInlinePreview ? (
                <img
                  src={inlineUrl}
                  alt="发票原件预览"
                  className={styles.imagePreview}
                  data-testid="image-preview"
                />
              ) : (
                <a href={downloadUrl}>下载 {invoice.file_type.toUpperCase()} 原件</a>
              )}

              {/* Spatial Proofreading Bidirectional Hotspot Overlay */}
              {hasInlinePreview && showHotspots && (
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
                    const placeTagAbove = y1 > 0.82;
                    return (
                      <button
                        key={zoneKey}
                        type="button"
                        className={`${styles.hotspotBox} ${isLit ? styles.hotspotLit : ''}`}
                        style={{
                          left: `${(x0 * 100).toFixed(2)}%`,
                          top: `${(y0 * 100).toFixed(2)}%`,
                          width: `${Math.max(4, (x1 - x0) * 100).toFixed(2)}%`,
                          height: `${Math.max(3.6, (y1 - y0) * 100).toFixed(2)}%`,
                        }}
                        onMouseEnter={() => setActiveZone(zoneKey)}
                        onMouseLeave={() => setActiveZone(null)}
                        onClick={() => handleFocusFromPreview(zoneKey)}
                        title={canWrite ? `点击定位并编辑「${label}」` : `点击定位「${label}」`}
                        data-testid={`spatial-zone-${zoneKey}`}
                      >
                        <span
                          className={`${styles.hotspotTag} ${
                            placeTagAbove ? styles.hotspotTagAbove : ''
                          }`}
                        >
                          票面定位 · {label}
                        </span>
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
