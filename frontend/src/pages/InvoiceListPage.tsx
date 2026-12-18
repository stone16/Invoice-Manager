import { useAuth } from '../services/auth';
import { useState, useEffect, useCallback, useRef } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import {
  Checkbox,
  Dropdown,
  Form,
  Input,
  Modal,
  Select,
  Spin,
  message,
} from 'antd';
import type { MenuProps } from 'antd';
import {
  listInvoices,
  getFilteredStatistics,
  batchUpdateInvoices,
  batchDeleteInvoices,
  batchReprocessInvoices,
  listReimbursementSets,
  createReimbursementSet,
  addItemsToReimbursementSet,
  uploadInvoices,
  invoiceUploadFormats,
  isInvoiceUploadFile,
  seedDemoInvoices,
  extractApiErrorMessage,
} from '../services/api';
import type {
  Invoice,
  ReimbursementSetSummary,
  Statistics,
} from '../types/invoice';
import { InvoiceStatus } from '../types/invoice';
import LedgerKpiStrip from '../components/dashboard/LedgerKpiStrip/LedgerKpiStrip';
import styles from './InvoiceListPage.module.css';

type FilterTab = 'all' | 'pending' | 'duplicate' | 'confirmed' | 'reimbursed';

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

function getStatusDisplay(inv: Invoice): { label: string; cls: string } {
  if (inv.duplicate_warning) {
    return { label: '重复异常', cls: styles.stDup };
  }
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

function inferTypeChip(inv: Invoice): { label: string; special: boolean } {
  const item = inv.item_name || '';
  const seller = inv.seller_name || '';
  if (/铁路|客票|旅客运输/.test(item + seller)) {
    return { label: '电子行程', special: false };
  }
  if (inv.tax_rate && ['6%', '9%', '13%'].includes(inv.tax_rate) && /信息技术|办公|服务|软件|云/.test(item)) {
    return { label: '专票', special: true };
  }
  return { label: '普票', special: false };
}

export default function InvoiceListPage() {
  const { user, canWrite, canConfigure } = useAuth();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();

  const [loading, setLoading] = useState(false);
  const [invoices, setInvoices] = useState<Invoice[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize] = useState(20);
  const [stats, setStats] = useState<Statistics | null>(null);

  // Filters & view state
  const [activeTab, setActiveTab] = useState<FilterTab>(() => {
    const t = searchParams.get('tab');
    if (t === 'pending' || t === 'duplicate' || t === 'confirmed' || t === 'reimbursed') {
      return t;
    }
    return 'all';
  });
  const [searchValue, setSearchValue] = useState('');
  const [debouncedQuery, setDebouncedQuery] = useState('');
  const [hideHistory, setHideHistory] = useState(false);
  const effectiveHideHistory = hideHistory && user?.role === 'admin';
  const [ownerFilter, setOwnerFilter] = useState('');
  const [multiEntityMode, setMultiEntityMode] = useState(false);
  const [highlightCategory, setHighlightCategory] = useState<string | null>(null);
  const [selectedIds, setSelectedIds] = useState<number[]>([]);

  // Drag overlay state
  const [dragActive, setDragActive] = useState(false);
  const dragDepthRef = useRef(0);
  const requestSeqRef = useRef(0);
  const [seedingDemo, setSeedingDemo] = useState(false);

  // Batch reimbursement set modals
  const [createSetModalOpen, setCreateSetModalOpen] = useState(false);
  const [addToSetModalOpen, setAddToSetModalOpen] = useState(false);
  const [existingSets, setExistingSets] = useState<ReimbursementSetSummary[]>([]);
  const [targetSetId, setTargetSetId] = useState<number | undefined>();
  const [submittingSet, setSubmittingSet] = useState(false);
  const [createSetForm] = Form.useForm();

  // Sync ?tab= from CommandPalette navigation
  useEffect(() => {
    const t = searchParams.get('tab');
    if (t === 'pending' || t === 'duplicate' || t === 'confirmed' || t === 'reimbursed') {
      setActiveTab(t);
      setPage(1);
    }
  }, [searchParams]);

  // Debounce keyword search
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedQuery(searchValue.trim());
      setPage(1);
    }, 180);
    return () => window.clearTimeout(timer);
  }, [searchValue]);

  const buildFilterParams = useCallback(() => {
    const params: {
      q?: string;
      status_group?: string;
      duplicate_only?: boolean;
      hide_history?: boolean;
      owner?: string;
    } = {};
    if (effectiveHideHistory) params.hide_history = true;
    if (debouncedQuery) params.q = debouncedQuery;
    if (ownerFilter) params.owner = ownerFilter;
    if (activeTab === 'duplicate') {
      params.duplicate_only = true;
    } else if (activeTab !== 'all') {
      params.status_group = activeTab;
    }
    return params;
  }, [debouncedQuery, ownerFilter, activeTab, effectiveHideHistory]);

  const fetchWorkbench = useCallback(async () => {
    const reqSeq = ++requestSeqRef.current;
    const isLatest = () => reqSeq === requestSeqRef.current;
    setLoading(true);
    try {
      const filters = buildFilterParams();
      const [listResp, statsResp] = await Promise.all([
        listInvoices({ page, page_size: pageSize, ...filters }),
        getFilteredStatistics(filters),
      ]);
      if (!isLatest()) return;
      setInvoices(listResp.items);
      setTotal(listResp.total);
      setStats(statsResp);
      window.dispatchEvent(new Event('invoice:refresh-shell'));
    } catch (error) {
      if (!isLatest()) return;
      message.error('获取发票台账失败');
      console.error(error);
    } finally {
      if (isLatest()) {
        setLoading(false);
      }
    }
  }, [page, pageSize, buildFilterParams]);

  useEffect(() => {
    void fetchWorkbench();
  }, [fetchWorkbench]);

  const handleSelectTab = (tab: FilterTab) => {
    setActiveTab(tab);
    setPage(1);
    setSelectedIds([]);
    if (searchParams.has('tab')) {
      setSearchParams({}, { replace: true });
    }
  };

  const handleResetFilters = () => {
    setSearchValue('');
    setDebouncedQuery('');
    setOwnerFilter('');
    setHideHistory(false);
    setHighlightCategory(null);
    setActiveTab('all');
    setPage(1);
  };

  const handleToggleCategory = (cat: string) => {
    setHighlightCategory((prev) => (prev === cat ? null : cat));
  };

  // Selection helpers
  const pageIds = invoices.map((i) => i.id);
  const allPageSelected =
    pageIds.length > 0 && pageIds.every((id) => selectedIds.includes(id));
  const somePageSelected =
    pageIds.some((id) => selectedIds.includes(id)) && !allPageSelected;

  const toggleSelectAllPage = (checked: boolean) => {
    if (checked) {
      setSelectedIds(Array.from(new Set([...selectedIds, ...pageIds])));
    } else {
      setSelectedIds(selectedIds.filter((id) => !pageIds.includes(id)));
    }
  };

  const toggleRow = (id: number, checked: boolean) => {
    setSelectedIds((prev) =>
      checked ? (prev.includes(id) ? prev : [...prev, id]) : prev.filter((x) => x !== id)
    );
  };

  const selectedInvoices = invoices.filter((i) => selectedIds.includes(i.id));
  const selectedTotalWithTax = selectedInvoices.reduce(
    (sum, i) => sum + Number(i.total_with_tax ?? 0),
    0
  );

  // Batch actions
  const handleBatchUpdateStatus = async (status: InvoiceStatus, label: string) => {
    if (!selectedIds.length) return;
    try {
      await batchUpdateInvoices(selectedIds, status);
      message.success(`已将 ${selectedIds.length} 张发票标记为「${label}」`);
      setSelectedIds([]);
      await fetchWorkbench();
    } catch {
      message.error('批量更新失败');
    }
  };

  const handleBatchReprocess = () => {
    if (!selectedIds.length) return;
    Modal.confirm({
      title: '确认重新解析所选发票',
      content: `将安排重新解析选中的 ${selectedIds.length} 张发票。每张发票解析成功后才会替换旧结果。`,
      okText: '确认重新解析',
      cancelText: '取消',
      onOk: async () => {
        try {
          const res = await batchReprocessInvoices(selectedIds);
          message.success(res.message);
          setSelectedIds([]);
          await fetchWorkbench();
        } catch {
          message.error('批量重新解析失败');
        }
      },
    });
  };

  const handleBatchDelete = () => {
    if (!selectedIds.length) return;
    Modal.confirm({
      title: '确认批量删除',
      content: `确定要删除选中的 ${selectedIds.length} 张发票吗？此操作不可恢复。`,
      okText: '确认删除',
      okType: 'danger',
      cancelText: '取消',
      onOk: async () => {
        try {
          const res = await batchDeleteInvoices(selectedIds);
          message.success(res.message);
          setSelectedIds([]);
          await fetchWorkbench();
        } catch {
          message.error('批量删除失败');
        }
      },
    });
  };

  const handleExport = (format: 'excel' | 'csv', onlySelected = false) => {
    const params = new URLSearchParams();
    if (onlySelected && selectedIds.length > 0) {
      params.append('invoice_ids', selectedIds.join(','));
    }
    if (debouncedQuery) params.append('q', debouncedQuery);
    if (ownerFilter) params.append('owner', ownerFilter);
    if (effectiveHideHistory) params.append('hide_history', 'true');
    const qs = params.toString();
    window.open(`/api/invoices/export/${format}${qs ? `?${qs}` : ''}`, '_blank');
  };

  const handleOpenCreateSet = () => {
    if (!selectedIds.length) return;
    createSetForm.resetFields();
    setCreateSetModalOpen(true);
  };

  const handleConfirmCreateSet = async () => {
    try {
      const values = await createSetForm.validateFields();
      setSubmittingSet(true);
      const created = await createReimbursementSet({
        name: values.name,
        description: values.description || undefined,
        invoice_ids: selectedIds,
      });
      message.success(`已创建报销集「${created.name}」（共 ${created.item_count} 张）`);
      setCreateSetModalOpen(false);
      setSelectedIds([]);
      navigate(`/reimbursement-sets?setId=${created.id}`);
    } catch (error) {
      if (error && typeof error === 'object' && 'errorFields' in error) return;
      message.error(extractApiErrorMessage(error, '新建报销集失败'));
    } finally {
      setSubmittingSet(false);
    }
  };

  const handleOpenAddToSet = async () => {
    if (!selectedIds.length) return;
    try {
      const sets = await listReimbursementSets();
      setExistingSets(sets);
      setTargetSetId(sets[0]?.id);
      setAddToSetModalOpen(true);
    } catch (error) {
      message.error(extractApiErrorMessage(error, '获取报销集列表失败'));
    }
  };

  const handleConfirmAddToSet = async () => {
    if (!targetSetId) {
      message.warning('请选择目标报销集');
      return;
    }
    setSubmittingSet(true);
    try {
      const updated = await addItemsToReimbursementSet(targetSetId, selectedIds);
      message.success(`已加入报销集「${updated.name}」（当前共 ${updated.item_count} 张）`);
      setAddToSetModalOpen(false);
      setSelectedIds([]);
      navigate(`/reimbursement-sets?setId=${updated.id}`);
    } catch (error) {
      message.error(extractApiErrorMessage(error, '加入报销集失败'));
    } finally {
      setSubmittingSet(false);
    }
  };

  // One-click demo seed for empty workbench
  const handleSeedDemo = async () => {
    setSeedingDemo(true);
    try {
      const res = await seedDemoInvoices();
      message.success(res.message);
      await fetchWorkbench();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '载入演示发票失败'));
    } finally {
      setSeedingDemo(false);
    }
  };

  // Global workbench drag-and-drop upload
  const handleDragEnter = (e: React.DragEvent) => {
    e.preventDefault();
    if (!canWrite) return;
    dragDepthRef.current += 1;
    if (e.dataTransfer.types.includes('Files')) {
      setDragActive(true);
    }
  };

  const handleDragOver = (e: React.DragEvent) => {
    e.preventDefault();
  };

  const handleDragLeave = (e: React.DragEvent) => {
    e.preventDefault();
    if (!canWrite) return;
    dragDepthRef.current -= 1;
    if (dragDepthRef.current <= 0) {
      dragDepthRef.current = 0;
      setDragActive(false);
    }
  };

  const handleDrop = async (e: React.DragEvent) => {
    e.preventDefault();
    dragDepthRef.current = 0;
    setDragActive(false);
    if (!canWrite) return;
    const entries = Array.from(e.dataTransfer.files || [])
      .map((file, index) => ({ file, position: index + 1 }))
      .filter(({ file }) => isInvoiceUploadFile(file));
    if (!entries.length) {
      message.warning(`请拖入 ${invoiceUploadFormats} 格式的发票文件`);
      return;
    }
    try {
      const resp = await uploadInvoices(entries.map(({ file }) => file));
      const rejected = resp
        .map((result, index) => ({ result, position: entries[index].position }))
        .filter(({ result }) => result.status !== 'success');
      const ok = resp.length - rejected.length;
      if (rejected.length > 0) {
        message.error({
          content: (
            <div style={{ textAlign: 'left' }}>
              <div>{rejected.length} 个文件上传失败</div>
              <ul style={{ margin: 0, paddingInlineStart: '1.25em', maxHeight: '40vh', overflowY: 'auto' }}>
                {rejected.map(({ result, position }) => (
                  <li key={position}>第 {position} 个文件：{result.message}</li>
                ))}
              </ul>
            </div>
          ),
        });
      }
      if (ok > 0) {
        message.success(`已上传 ${ok} 个文件，后台正在自动解析`);
        await fetchWorkbench();
      }
    } catch {
      message.error('拖拽上传失败，请重试');
    }
  };

  const exportMenuItems: MenuProps['items'] = [
    {
      key: 'excel',
      label: '导出财务明细 Excel (.xlsx)',
      onClick: () => handleExport('excel', false),
    },
    {
      key: 'csv',
      label: '导出台账数据 CSV (.csv)',
      onClick: () => handleExport('csv', false),
    },
    { type: 'divider' },
    {
      key: 'sets',
      label: '前往报销集打包原件 ZIP / 合并 PDF →',
      onClick: () => navigate('/reimbursement-sets'),
    },
  ];

  const primaryBuyer = stats?.buyers?.[0];
  const entityPillText = multiEntityMode
    ? '主体：全部公司抬头'
    : primaryBuyer
      ? `主体：${primaryBuyer.length > 14 ? primaryBuyer.slice(0, 14) + '…' : primaryBuyer}`
      : '主体：默认单主体';

  const gCounts = stats?.global_counts || {};
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const displayStart = total === 0 ? 0 : (page - 1) * pageSize + 1;
  const displayEnd = total === 0 ? 0 : Math.min(page * pageSize, total);
  const isPureEmpty =
    !loading &&
    total === 0 &&
    activeTab === 'all' &&
    !debouncedQuery &&
    !ownerFilter &&
    !effectiveHideHistory &&
    (gCounts.all ?? 0) === 0;

  return (
    <div
      className={styles.pageContainer}
      onDragEnter={handleDragEnter}
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
    >
      {/* Full-page drag-and-drop upload overlay */}
      {canWrite && dragActive && (
        <div className={styles.dropOverlay}>
          <div className={styles.dropOverlayBox}>
            <div className={styles.dropOverlayTitle}>松手即上传并自动解析</div>
            <div className={styles.dropOverlaySub}>支持批量拖入 {invoiceUploadFormats} 原件</div>
          </div>
        </div>
      )}

      {/* Compact 48px Single-Line Header */}
      <header className={styles.pageHeader}>
        <div className={styles.headerLeftCluster}>
          <h1 className={styles.pageTitle}>发票工作台</h1>
          <button
            type="button"
            className={`${styles.entityPill} ${multiEntityMode ? styles.entityPillMulti : ''}`}
            onClick={() => setMultiEntityMode((prev) => !prev)}
            title="点击切换单主体简洁视图（隐藏重复购方列）/ 多主体抬头列视图"
            data-testid="entity-switcher-pill"
          >
            <span>{entityPillText}</span>
            <span className={styles.entityTag}>{multiEntityMode ? '多主体列' : '单主体'}</span>
          </button>
        </div>

        <div className={styles.headerActions}>
          <button
            type="button"
            className={styles.cmdTrigger}
            onClick={() => window.dispatchEvent(new Event('invoice:open-cmd'))}
            title="打开快捷命令面板 (⌘K)"
            data-testid="cmd-trigger-btn"
          >
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
              <circle cx="11" cy="11" r="8" />
              <line x1="21" y1="21" x2="16.65" y2="16.65" />
            </svg>
            <span>快捷命令</span>
            <span className={styles.kbd}>⌘K</span>
          </button>

          <Dropdown menu={{ items: exportMenuItems }} trigger={['click']} placement="bottomRight">
            <button type="button" className={styles.btn} data-testid="export-dropdown-btn">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                <polyline points="7 10 12 15 17 10" />
                <line x1="12" y1="15" x2="12" y2="3" />
              </svg>
              <span>导出 ▾</span>
            </button>
          </Dropdown>

          {canWrite && (
            <button
              type="button"
              className={`${styles.btn} ${styles.btnPrimary}`}
              onClick={() => navigate('/upload')}
              data-testid="upload-cta-btn"
            >
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <line x1="12" y1="5" x2="12" y2="19" />
                <line x1="5" y1="12" x2="19" y2="12" />
              </svg>
              <span>上传发票</span>
            </button>
          )}
        </div>
      </header>

      {/* H6: Strict 4-Cell Symmetric KPI Ledger Strip */}
      <LedgerKpiStrip
        stats={stats}
        highlightCategory={highlightCategory}
        onToggleCategory={handleToggleCategory}
      />

      {/* H15: In-Place Morphing Toolbar (Filters <-> Contextual Batch Bar, ZERO position:fixed occlusion) */}
      <div className={styles.toolbarShell} data-testid="toolbar-shell">
        {selectedIds.length === 0 ? (
          <div className={styles.toolbarRow} data-testid="normal-toolbar">
            <div className={styles.segmented} role="tablist" aria-label="状态快捷视图">
              <button
                type="button"
                className={`${styles.segBtn} ${activeTab === 'all' ? styles.segBtnActive : ''}`}
                onClick={() => handleSelectTab('all')}
                data-testid="tab-all"
              >
                全部 <span className={`tabular ${styles.segCount}`}>{gCounts.all ?? total}</span>
              </button>
              <button
                type="button"
                className={`${styles.segBtn} ${activeTab === 'pending' ? styles.segBtnActive : ''}`}
                onClick={() => handleSelectTab('pending')}
                data-testid="tab-pending"
              >
                待校对{' '}
                <span className={`tabular ${styles.segCount} ${styles.segWarn}`}>
                  {gCounts.pending ?? 0}
                </span>
              </button>
              <button
                type="button"
                className={`${styles.segBtn} ${activeTab === 'duplicate' ? styles.segBtnActive : ''}`}
                onClick={() => handleSelectTab('duplicate')}
                data-testid="tab-duplicate"
              >
                重复异常{' '}
                <span className={`tabular ${styles.segCount} ${styles.segAlert}`}>
                  {gCounts.duplicate ?? 0}
                </span>
              </button>
              <button
                type="button"
                className={`${styles.segBtn} ${activeTab === 'confirmed' ? styles.segBtnActive : ''}`}
                onClick={() => handleSelectTab('confirmed')}
                data-testid="tab-confirmed"
              >
                待报销{' '}
                <span className={`tabular ${styles.segCount}`}>{gCounts.confirmed ?? 0}</span>
              </button>
              <button
                type="button"
                className={`${styles.segBtn} ${activeTab === 'reimbursed' ? styles.segBtnActive : ''}`}
                onClick={() => handleSelectTab('reimbursed')}
                data-testid="tab-reimbursed"
              >
                已报销{' '}
                <span className={`tabular ${styles.segCount}`}>{gCounts.reimbursed ?? 0}</span>
              </button>
            </div>

            <div className={styles.filterGroup}>
              {user?.role === 'admin' && (
                <Checkbox checked={hideHistory} onChange={e => { setHideHistory(e.target.checked); setPage(1); }}>
                  隐藏历史导入
                </Checkbox>
              )}
              <div className={styles.inputWrap}>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <circle cx="11" cy="11" r="8" />
                  <line x1="21" y1="21" x2="16.65" y2="16.65" />
                </svg>
                <input
                  className={styles.searchInput}
                  type="text"
                  value={searchValue}
                  onChange={(e) => setSearchValue(e.target.value)}
                  placeholder="搜票号、销方或项目..."
                  data-testid="workbench-search-input"
                />
              </div>

              <select
                className={styles.selectBox}
                value={ownerFilter}
                onChange={(e) => {
                  setOwnerFilter(e.target.value);
                  setPage(1);
                }}
                aria-label="按归属人筛选"
                data-testid="owner-filter-select"
              >
                <option value="">全部归属人</option>
                {(stats?.owners || []).map((o) => (
                  <option key={o} value={o}>
                    {o}
                  </option>
                ))}
              </select>

              <button
                type="button"
                className={styles.btn}
                onClick={handleResetFilters}
                data-testid="reset-filters-btn"
              >
                重置
              </button>
            </div>
          </div>
        ) : (
          <div className={styles.batchInlineBar} data-testid="batch-inline-bar">
            <div className={styles.batchSummaryLeft}>
              <Checkbox
                checked={allPageSelected}
                indeterminate={somePageSelected}
                onChange={(e) => toggleSelectAllPage(e.target.checked)}
              />
              <span className={`tabular ${styles.batchSummaryText}`}>
                已选 {selectedIds.length} 张 · 价税合计 {fmtPlain(selectedTotalWithTax)}
              </span>
            </div>

            <div className={styles.batchInlineActions}>
              {canWrite && (
                <button
                  type="button"
                  className={`${styles.batchBtn} ${styles.batchBtnSeal}`}
                  onClick={handleOpenCreateSet}
                  data-testid="batch-create-set-btn"
                >
                  新建报销集
                </button>
              )}
              {canWrite && (
                <button
                  type="button"
                  className={styles.batchBtn}
                  onClick={() => void handleOpenAddToSet()}
                  data-testid="batch-add-to-set-btn"
                >
                  加入报销集
                </button>
              )}
              {canWrite && (
                <button
                  type="button"
                  className={styles.batchBtn}
                  onClick={() => void handleBatchUpdateStatus(InvoiceStatus.CONFIRMED, '待报销')}
                >
                  批量确认
                </button>
              )}
              {canWrite && (
                <button
                  type="button"
                  className={styles.batchBtn}
                  onClick={() => void handleBatchUpdateStatus(InvoiceStatus.REIMBURSED, '已报销')}
                >
                  标记已报销
                </button>
              )}
              <button
                type="button"
                className={styles.batchBtn}
                onClick={() => handleExport('excel', true)}
              >
                导出选中
              </button>
              {canWrite && (
                <button
                  type="button"
                  className={styles.batchBtn}
                  onClick={handleBatchReprocess}
                >
                  重新解析
                </button>
              )}
              {canWrite && (
                <button
                  type="button"
                  className={`${styles.batchBtn} ${styles.batchBtnDanger}`}
                  onClick={handleBatchDelete}
                >
                  删除
                </button>
              )}
              <button
                type="button"
                className={styles.batchBtn}
                onClick={() => setSelectedIds([])}
              >
                取消
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Empty Onboarding Workbench vs Zero-Truncation Ledger Table */}
      {isPureEmpty ? (
        <div className={styles.emptyCard} data-testid="empty-workbench">
          <div className={styles.emptyTitle}>开始整理你的第一本电子票据台账</div>
          <div className={styles.emptySub}>
            拖入数电 PDF 或图片发票，自动完成本地 OCR + AI 双引擎校对、20 位全电票号查重与报销单打包导出
          </div>
          <div className={styles.emptySteps}>
            <div className={styles.emptyStep}>
              <span className={`mono ${styles.emptyStepNum}`}>01</span>
              <div>
                <div className={styles.emptyStepTitle}>拖拽上传原件</div>
                <div className={styles.emptyStepDesc}>支持批量 PDF / JPG / PNG 无损向量提取</div>
              </div>
            </div>
            <div className={styles.emptyStep}>
              <span className={`mono ${styles.emptyStepNum}`}>02</span>
              <div>
                <div className={styles.emptyStepTitle}>空间联动校对</div>
                <div className={styles.emptyStepDesc}>字段与原件双向定位，差异一键裁决</div>
              </div>
            </div>
            <div className={styles.emptyStep}>
              <span className={`mono ${styles.emptyStepNum}`}>03</span>
              <div>
                <div className={styles.emptyStepTitle}>归集报销导出</div>
                <div className={styles.emptyStepDesc}>3-Sheet Excel、合并 PDF 与原件 ZIP</div>
              </div>
            </div>
          </div>
          <div className={styles.emptyActions}>
            {canWrite && (
              <button
                type="button"
                className={`${styles.btn} ${styles.btnPrimary}`}
                onClick={() => navigate('/upload')}
              >
                + 上传第一张发票
              </button>
            )}
            {canConfigure && (
              <button
                type="button"
                className={styles.btn}
                onClick={() => void handleSeedDemo()}
                disabled={seedingDemo}
                data-testid="seed-demo-btn"
              >
                {seedingDemo ? '正在生成演示数据...' : '一键载入 5 张合成演示发票'}
              </button>
            )}
          </div>
        </div>
      ) : (
        <div
          className={`${styles.tableCard} ${multiEntityMode ? styles.multiEntity : ''}`}
          data-testid="ledger-table-card"
        >
          <Spin spinning={loading}>
            <table className={styles.ledgerTable}>
              <colgroup>
                <col style={{ width: 38 }} />
                <col style={{ width: 228 }} />
                <col style={{ width: 'auto' }} />
                {multiEntityMode && <col style={{ width: 158 }} />}
                <col style={{ width: 146 }} />
                <col style={{ width: 178 }} />
                <col style={{ width: 74 }} />
                <col style={{ width: 72 }} />
              </colgroup>
              <thead>
                <tr>
                  <th>
                    <Checkbox
                      checked={allPageSelected}
                      indeterminate={somePageSelected}
                      onChange={(e) => toggleSelectAllPage(e.target.checked)}
                      aria-label="全选当前页"
                      data-testid="select-all-checkbox"
                    />
                  </th>
                  <th>完整 20 位发票号码 / 日期</th>
                  <th>销售方 / 货物或服务摘要</th>
                  {multiEntityMode && <th data-testid="col-buyer-header">购买方抬头</th>}
                  <th className={styles.numCol}>价税合计 / 实报</th>
                  <th>状态与报销集</th>
                  <th>归属人</th>
                  <th className={styles.numCol}>操作</th>
                </tr>
              </thead>
              <tbody>
                {invoices.length === 0 ? (
                  <tr>
                    <td colSpan={multiEntityMode ? 8 : 7} className={styles.emptyTableRow}>
                      未找到匹配的发票记录，可调整筛选条件或点击「重置」
                    </td>
                  </tr>
                ) : (
                  invoices.map((inv) => {
                    const checked = selectedIds.includes(inv.id);
                    const statusInfo = getStatusDisplay(inv);
                    const typeChip = inferTypeChip(inv);
                    const hasTotal = inv.total_with_tax != null && !Number.isNaN(Number(inv.total_with_tax));
                    const wt = hasTotal ? Number(inv.total_with_tax) : 0;
                    const reimb =
                      inv.reimbursable_amount != null ? Number(inv.reimbursable_amount) : wt;
                    const hasReimbDiff =
                      hasTotal &&
                      inv.reimbursable_amount != null &&
                      Math.abs(reimb - wt) > 0.01;
                    const wtParts = hasTotal ? splitCurrency(wt) : null;
                    const hasTax = inv.tax_amount != null && !Number.isNaN(Number(inv.tax_amount));
                    const isCatHit = Boolean(
                      highlightCategory && inv.category === highlightCategory
                    );

                    return (
                      <tr
                        key={inv.id}
                        className={`${checked ? styles.rowSelected : ''} ${isCatHit ? styles.rowCatHighlight : ''}`}
                        onClick={() => navigate(`/invoices/${inv.id}`)}
                        data-testid={`invoice-row-${inv.id}`}
                        data-category={inv.category || '其他'}
                      >
                        <td onClick={(e) => e.stopPropagation()}>
                          <Checkbox
                            checked={checked}
                            onChange={(e) => toggleRow(inv.id, e.target.checked)}
                            aria-label={`选择发票 ${inv.invoice_number || inv.id}`}
                          />
                        </td>
                        <td>
                          <div className={`mono ${styles.invNumFull}`}>
                            {inv.invoice_number || `#${inv.id}（待识别）`}
                          </div>
                          <div className={styles.invMetaLine}>
                            <span
                              className={`${styles.typeChip} ${typeChip.special ? styles.typeChipSpecial : ''}`}
                            >
                              {typeChip.label}
                            </span>
                            <span className="mono">{inv.issue_date || '-'}</span>
                          </div>
                        </td>
                        <td>
                          <div className={styles.cellMain} title={inv.seller_name || inv.file_name}>
                            {inv.seller_name || inv.file_name}
                          </div>
                          <div className={styles.cellSub} title={inv.item_name || ''}>
                            {inv.item_name || '暂无项目摘要'}
                          </div>
                        </td>
                        {multiEntityMode && (
                          <td>
                            <div className={styles.cellMain} title={inv.buyer_name || ''}>
                              {inv.buyer_name || '-'}
                            </div>
                            <div className={`mono ${styles.cellSub}`}>{inv.buyer_tax_id || '-'}</div>
                          </td>
                        )}
                        <td className={styles.numCol}>
                          {wtParts ? (
                            <div className={`tabular ${styles.amountMain}`}>
                              <span className={styles.amountCur}>¥</span>
                              {wtParts.intPart}
                              <span className={styles.amountDec}>.{wtParts.decPart}</span>
                            </div>
                          ) : (
                            <div className={styles.amountMissing}>待补录</div>
                          )}
                          {hasReimbDiff ? (
                            <div className={`tabular ${styles.amountReimbBadge}`}>
                              实报 {fmtPlain(reimb)}
                            </div>
                          ) : (
                            <div className={`tabular ${styles.cellSub}`}>
                              税额 {hasTax ? fmtPlain(inv.tax_amount) : '–'}
                              {inv.tax_rate ? ` (${inv.tax_rate})` : ''}
                            </div>
                          )}
                        </td>
                        <td>
                          <span className={`${styles.statusPill} ${statusInfo.cls}`}>
                            <span className={styles.sDot} />
                            {statusInfo.label}
                          </span>
                          {inv.duplicate_warning ? (
                            <div className={`${styles.complianceHint} ${styles.complianceDanger}`}>
                              ⚠ 疑似同票号重复
                            </div>
                          ) : (inv.unresolved_diff_count ?? 0) > 0 ? (
                            <div className={styles.complianceHint}>
                              ● {inv.unresolved_diff_count} 项双引擎差异待决
                            </div>
                          ) : inv.reimbursement_set_name ? (
                            <div className={styles.setFull}>{inv.reimbursement_set_name}</div>
                          ) : (
                            <div className={styles.setUnassigned}>未归入报销集</div>
                          )}
                        </td>
                        <td>
                          <div className={styles.ownerText}>{inv.owner || '-'}</div>
                        </td>
                        <td className={styles.numCol} onClick={(e) => e.stopPropagation()}>
                          <button
                            type="button"
                            className={`${styles.btn} ${styles.btnSm}`}
                            onClick={() => navigate(`/invoices/${inv.id}`)}
                            data-testid={`proofread-btn-${inv.id}`}
                          >
                            {canWrite ? '校对' : '查看'}
                          </button>
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </Spin>

          <div className={styles.tableFooter} data-testid="table-footer">
            <span className="tabular">
              显示 {displayStart}–{displayEnd} 条，共 {total} 条 · 完整展示 20 位全电票号
            </span>
            <div className={styles.paginationControls}>
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm}`}
                disabled={page <= 1}
                onClick={() => setPage((p) => Math.max(1, p - 1))}
              >
                上一页
              </button>
              <span className={`mono ${styles.pageIndicator}`}>
                {page} / {totalPages}
              </span>
              <button
                type="button"
                className={`${styles.btn} ${styles.btnSm}`}
                disabled={page >= totalPages}
                onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
              >
                下一页
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Create Reimbursement Set Modal */}
      <Modal
        title={`新建报销集（已选 ${selectedIds.length} 张发票）`}
        open={createSetModalOpen}
        onOk={handleConfirmCreateSet}
        onCancel={() => setCreateSetModalOpen(false)}
        confirmLoading={submittingSet}
        okText="创建并查看"
        cancelText="取消"
      >
        <Form form={createSetForm} layout="vertical" style={{ marginTop: 12 }}>
          <Form.Item
            name="name"
            label="报销集名称"
            rules={[{ required: true, message: '请输入报销集名称' }]}
          >
            <Input placeholder="例如：2026-11 华东客户拜访" maxLength={200} />
          </Form.Item>
          <Form.Item name="description" label="备注说明（可选）">
            <Input.TextArea rows={3} placeholder="可填写差旅项目或报销周期说明" maxLength={2000} />
          </Form.Item>
        </Form>
      </Modal>

      {/* Add to Existing Reimbursement Set Modal */}
      <Modal
        title={`加入已有报销集（已选 ${selectedIds.length} 张发票）`}
        open={addToSetModalOpen}
        onOk={handleConfirmAddToSet}
        onCancel={() => setAddToSetModalOpen(false)}
        confirmLoading={submittingSet}
        okText="确认加入"
        cancelText="取消"
        okButtonProps={{ disabled: existingSets.length === 0 }}
      >
        {existingSets.length === 0 ? (
          <div style={{ padding: '16px 0', color: 'var(--text-muted)' }}>
            暂无已有报销集，请点击「新建报销集」。
          </div>
        ) : (
          <div style={{ marginTop: 12 }}>
            <div style={{ marginBottom: 8, fontSize: 12, color: 'var(--text-secondary)' }}>
              选择目标报销集（一票一集，冲突会自动拦截）：
            </div>
            <Select
              style={{ width: '100%' }}
              value={targetSetId}
              onChange={(val) => setTargetSetId(val)}
              options={existingSets.map((s) => ({
                label: `${s.name}（当前 ${s.item_count} 张，合计 ${fmtPlain(s.total_with_tax)}）`,
                value: s.id,
              }))}
            />
          </div>
        )}
      </Modal>
    </div>
  );
}
