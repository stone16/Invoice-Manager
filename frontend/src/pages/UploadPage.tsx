import { useAuth } from '../services/auth';
import { useState, useEffect, useRef, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import { Switch, message } from 'antd';
import {
  uploadInvoices,
  getInvoice,
  listReimbursementSets,
  addItemsToReimbursementSet,
  patchInvoice,
  seedDemoInvoices,
  extractApiErrorMessage,
} from '../services/api';
import type { ReimbursementSetSummary } from '../types/invoice';
import { InvoiceStatus } from '../types/invoice';
import styles from './UploadPage.module.css';

interface QueueItem {
  uid: string;
  file?: File;
  fileName: string;
  ext: 'PDF' | 'IMG';
  sizeText: string;
  stage: 1 | 2 | 3 | 4;
  state: 'staged' | 'running' | 'done' | 'warn' | 'error';
  summary: string;
  invoiceId: number | null;
  duplicateWarning?: string | null;
  ownerPreset?: string;
  setPresetId?: number | null;
}

const STEP_LABELS = ['上传原件', '本地 OCR', 'AI 双重比对', '查重入库'] as const;
const UPLOAD_BATCH_SIZE = 20;

function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function fmtMoney(val: number | string | null | undefined): string {
  const num = Number(val ?? 0);
  if (Number.isNaN(num)) return '¥0.00';
  return '¥' + num.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

export default function UploadPage() {
  const { canConfigure } = useAuth();
  const navigate = useNavigate();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const pollTimersRef = useRef<Map<string, number>>(new Map());
  const uploadingUidsRef = useRef<Set<string>>(new Set());
  const isMountedRef = useRef(true);

  const [queue, setQueue] = useState<QueueItem[]>([]);
  const [dragOver, setDragOver] = useState(false);
  const [manualStageMode, setManualStageMode] = useState(false);
  const [defaultOwner, setDefaultOwner] = useState('');
  const [defaultSetId, setDefaultSetId] = useState<number | ''>('');
  const [reimbSets, setReimbSets] = useState<ReimbursementSetSummary[]>([]);
  const [seedingDemo, setSeedingDemo] = useState(false);

  useEffect(() => {
    isMountedRef.current = true;
    void (async () => {
      try {
        const sets = await listReimbursementSets();
        if (isMountedRef.current) {
          setReimbSets(sets);
        }
      } catch {
        // Non-blocking
      }
    })();

    return () => {
      isMountedRef.current = false;
      pollTimersRef.current.forEach((timerId) => window.clearTimeout(timerId));
      pollTimersRef.current.clear();
    };
  }, []);

  const updateItem = useCallback((uid: string, patch: Partial<QueueItem>) => {
    if (!isMountedRef.current) return;
    setQueue((prev) => prev.map((it) => (it.uid === uid ? { ...it, ...patch } : it)));
  }, []);

  const startPollingInvoice = useCallback(
    (uid: string, invoiceId: number, initialDupWarn?: string | null) => {
      if (!isMountedRef.current) return;
      const prevTimer = pollTimersRef.current.get(uid);
      if (prevTimer) {
        window.clearTimeout(prevTimer);
      }
      let attempts = 0;
      const poll = async () => {
        if (!isMountedRef.current) return;
        attempts += 1;
        try {
          const detail = await getInvoice(invoiceId);
          if (!isMountedRef.current) return;
          const dupWarn = detail.duplicate_warning || initialDupWarn;

          if (detail.status === InvoiceStatus.UPLOADED) {
            updateItem(uid, {
              stage: 2,
              state: 'running',
              summary: '已入库，正在启动 PDF 矢量文本提取与本地 OCR...',
              duplicateWarning: dupWarn,
            });
          } else if (detail.status === InvoiceStatus.PROCESSING) {
            updateItem(uid, {
              stage: 3,
              state: 'running',
              summary: '正在执行双引擎结构化解析与交叉核验...',
              duplicateWarning: dupWarn,
            });
          } else {
            // Terminal parsed status (PENDING / REVIEWING / CONFIRMED / REIMBURSED / NOT_REIMBURSED)
            const unresolved = (detail.parsing_diffs || []).filter((d) => !d.resolved).length;
            const seller = detail.seller_name || detail.file_name;
            const totalStr = detail.total_with_tax != null ? fmtMoney(detail.total_with_tax) : '金额待补录';
            let state: QueueItem['state'] = 'done';
            let summary = `${seller} · ${totalStr} · 解析与查重完成`;

            if (dupWarn) {
              state = 'warn';
              summary = `⚠ ${dupWarn}`;
            } else if (unresolved > 0) {
              state = 'warn';
              summary = `${seller} · ${totalStr} · 检测到 ${unresolved} 项双引擎差异待校对`;
            } else if (detail.status === InvoiceStatus.REVIEWING) {
              state = 'warn';
              summary = `${seller} · ${totalStr} · 部分必填字段待人工核验`;
            }

            updateItem(uid, {
              stage: 4,
              state,
              summary,
              duplicateWarning: dupWarn,
            });
            window.dispatchEvent(new Event('invoice:refresh-shell'));
            pollTimersRef.current.delete(uid);
            return;
          }

          if (attempts >= 45) {
            updateItem(uid, {
              stage: 3,
              state: 'warn',
              summary: '后台仍在解析中，可直接点击右侧「校对此票 →」查看进度',
            });
            pollTimersRef.current.delete(uid);
            return;
          }

          if (!isMountedRef.current) return;
          const timer = window.setTimeout(() => void poll(), 900);
          pollTimersRef.current.set(uid, timer);
        } catch {
          if (!isMountedRef.current) return;
          if (attempts >= 5) {
            updateItem(uid, {
              state: 'error',
              summary: '轮询解析状态失败，请点击单文件重试',
            });
            pollTimersRef.current.delete(uid);
          } else {
            const timer = window.setTimeout(() => void poll(), 1200);
            pollTimersRef.current.set(uid, timer);
          }
        }
      };

      const timer = window.setTimeout(() => void poll(), 500);
      pollTimersRef.current.set(uid, timer);
    },
    [updateItem]
  );

  const uploadItemBatch = useCallback(
    async (items: QueueItem[]) => {
      const uploadable = items.filter(
        (it) => Boolean(it.file) && !it.invoiceId && !uploadingUidsRef.current.has(it.uid)
      );
      if (!uploadable.length) return;

      // Reserve all items synchronously before awaiting the first chunk to prevent duplicate re-triggering
      const reservedUids = new Set(uploadable.map((it) => it.uid));
      reservedUids.forEach((uid) => uploadingUidsRef.current.add(uid));
      setQueue((prev) =>
        prev.map((it) =>
          reservedUids.has(it.uid)
            ? {
                ...it,
                stage: 1,
                state: 'running',
                summary:
                  uploadable.length > UPLOAD_BATCH_SIZE
                    ? '已进入批量上传队列，等待分批上传...'
                    : uploadable.length > 1
                      ? `正在批量上传原件（本批 ${uploadable.length} 个文件）...`
                      : '正在上传原件至本地票据库...',
              }
            : it
        )
      );

      for (let offset = 0; offset < uploadable.length; offset += UPLOAD_BATCH_SIZE) {
        const chunk = uploadable.slice(offset, offset + UPLOAD_BATCH_SIZE);
        if (offset > 0) {
          chunk.forEach((it) => {
            updateItem(it.uid, {
              stage: 1,
              state: 'running',
              summary:
                chunk.length > 1
                  ? `正在批量上传原件（本批 ${chunk.length} 个文件）...`
                  : '正在上传原件至本地票据库...',
            });
          });
        }

        try {
          const responses = await uploadInvoices(chunk.map((it) => it.file!));
          if (!isMountedRef.current) return;
          const setsToAttach = new Map<number, number[]>();

          chunk.forEach((item, idx) => {
            const res = responses[idx];
            if (!res || res.status !== 'success' || !res.id) {
              updateItem(item.uid, {
                stage: 1,
                state: 'error',
                summary: res?.message || '上传失败，请检查文件格式与大小',
              });
              return;
            }

            if (item.ownerPreset && item.ownerPreset.trim()) {
              void patchInvoice(res.id, { owner: item.ownerPreset.trim() }).catch(() => {});
            }
            if (item.setPresetId) {
              const bucket = setsToAttach.get(item.setPresetId) || [];
              bucket.push(res.id);
              setsToAttach.set(item.setPresetId, bucket);
            }

            updateItem(item.uid, {
              invoiceId: res.id,
              stage: 2,
              state: 'running',
              duplicateWarning: res.duplicate_warning,
              summary: res.duplicate_warning
                ? `上传完成（${res.duplicate_warning}），正在解析字段...`
                : '上传完成，正在执行本地 OCR 与文本层提取...',
            });

            startPollingInvoice(item.uid, res.id, res.duplicate_warning);
          });

          setsToAttach.forEach((invIds, setId) => {
            void addItemsToReimbursementSet(setId, invIds).catch(() => {});
          });
        } catch (err) {
          if (!isMountedRef.current) return;
          const errMsg = extractApiErrorMessage(err, '上传失败，请点击单文件重试');
          chunk.forEach((item) => {
            updateItem(item.uid, {
              stage: 1,
              state: 'error',
              summary: errMsg,
            });
          });
        } finally {
          chunk.forEach((item) => uploadingUidsRef.current.delete(item.uid));
        }
      }
    },
    [updateItem, startPollingInvoice]
  );

  const uploadSingleItem = useCallback(
    async (item: QueueItem) => {
      // If already uploaded and assigned an invoiceId (e.g., polling failed), resume polling instead of re-uploading a duplicate
      if (item.invoiceId) {
        updateItem(item.uid, {
          stage: Math.max(2, item.stage) as 1 | 2 | 3 | 4,
          state: 'running',
          summary: '正在重新查询解析状态...',
        });
        startPollingInvoice(item.uid, item.invoiceId, item.duplicateWarning);
        return;
      }

      if (!item.file) return;
      await uploadItemBatch([item]);
    },
    [updateItem, startPollingInvoice, uploadItemBatch]
  );

  const enqueueFiles = useCallback(
    (fileList: FileList | File[]) => {
      const incoming = Array.from(fileList);
      if (!incoming.length) return;

      const validItems: QueueItem[] = [];
      for (const file of incoming) {
        const extRaw = (file.name.split('.').pop() || '').toLowerCase();
        if (!['pdf', 'jpg', 'jpeg', 'png'].includes(extRaw)) {
          message.error(`不支持的文件格式：${file.name}（仅支持 PDF / JPG / PNG）`);
          continue;
        }
        if (file.size > 10 * 1024 * 1024) {
          message.error(`文件超过 10MB 上限：${file.name}`);
          continue;
        }
        const uid = `q_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
        validItems.push({
          uid,
          file,
          fileName: file.name,
          ext: extRaw === 'pdf' ? 'PDF' : 'IMG',
          sizeText: formatFileSize(file.size),
          stage: 1,
          state: manualStageMode ? 'staged' : 'running',
          summary: manualStageMode ? '已暂存，点击「开始上传队列」后启动解析' : '准备上传原件...',
          invoiceId: null,
          ownerPreset: defaultOwner,
          setPresetId: defaultSetId === '' ? null : defaultSetId,
        });
      }

      if (!validItems.length) return;
      setQueue((prev) => [...validItems, ...prev]);

      if (!manualStageMode) {
        void uploadItemBatch(validItems);
      }
    },
    [manualStageMode, defaultOwner, defaultSetId, uploadItemBatch]
  );

  const handleStartStaged = () => {
    const staged = queue.filter((q) => q.state === 'staged');
    if (staged.length > 0) {
      void uploadItemBatch(staged);
    }
  };

  const handleRemoveItem = (uid: string) => {
    const t = pollTimersRef.current.get(uid);
    if (t) {
      window.clearTimeout(t);
      pollTimersRef.current.delete(uid);
    }
    setQueue((prev) => prev.filter((it) => it.uid !== uid));
  };

  const handleSeedDemo = async () => {
    setSeedingDemo(true);
    try {
      const res = await seedDemoInvoices();
      message.success(res.message);
      window.dispatchEvent(new Event('invoice:refresh-shell'));
      if (res.invoice_ids.length > 0) {
        const loaded: QueueItem[] = [];
        for (const id of res.invoice_ids) {
          try {
            const inv = await getInvoice(id);
            const hasDup = Boolean(inv.duplicate_warning);
            const unresolved = (inv.parsing_diffs || []).filter((d) => !d.resolved).length;
            loaded.push({
              uid: `demo_${id}`,
              fileName: inv.file_name,
              ext: inv.file_type === 'pdf' ? 'PDF' : 'IMG',
              sizeText: '合成演示',
              stage: 4,
              state: hasDup || unresolved > 0 ? 'warn' : 'done',
              summary: hasDup
                ? `⚠ ${inv.duplicate_warning}`
                : unresolved > 0
                  ? `${inv.seller_name} · ${fmtMoney(inv.total_with_tax)} · 检测到 ${unresolved} 项双引擎差异待校对`
                  : `${inv.seller_name} · ${fmtMoney(inv.total_with_tax)} · 双引擎校验一致`,
              invoiceId: id,
              duplicateWarning: inv.duplicate_warning,
            });
          } catch {
            // Skip individual fetch failure
          }
        }
        setQueue((prev) => {
          const existingIds = new Set(prev.map((x) => x.invoiceId).filter(Boolean));
          return [...loaded.filter((x) => !existingIds.has(x.invoiceId)), ...prev];
        });
      }
    } catch (err) {
      message.error(extractApiErrorMessage(err, '载入合成演示票失败'));
    } finally {
      setSeedingDemo(false);
    }
  };

  const handleStartContinuousProofread = () => {
    const firstPending =
      queue.find((q) => q.invoiceId && q.state === 'warn') ||
      queue.find((q) => q.invoiceId);
    if (firstPending?.invoiceId) {
      navigate(`/invoices/${firstPending.invoiceId}`);
    } else {
      navigate('/');
    }
  };

  const stagedCount = queue.filter((q) => q.state === 'staged').length;
  const doneCount = queue.filter((q) => q.state === 'done' || q.state === 'warn').length;
  const runCount = queue.filter((q) => q.state === 'running').length;
  const errCount = queue.filter((q) => q.state === 'error').length;

  return (
    <div className={styles.pageContainer}>
      <header className={styles.pageHeader}>
        <div className={styles.headerLeft}>
          <h1 className={styles.pageTitle}>上传与实时解析</h1>
        </div>
        <div className={styles.headerActions}>
          {canConfigure && (
            <button
              type="button"
              className={styles.btn}
              onClick={() => void handleSeedDemo()}
              disabled={seedingDemo}
              data-testid="upload-demo-seed-btn"
            >
              {seedingDemo ? '载入中...' : '载入 5 张合成演示票'}
            </button>
          )}
          <button
            type="button"
            className={`${styles.btn} ${styles.btnPrimary}`}
            onClick={handleStartContinuousProofread}
            data-testid="start-proofread-btn"
          >
            开始连续校对 →
          </button>
        </div>
      </header>

      <div className={styles.uploadGrid}>
        {/* Left Dropzone Card */}
        <div className={`${styles.cardBox} ${styles.dropzoneCard}`}>
          <div
            className={`${styles.dropzoneArea} ${dragOver ? styles.dropzoneDragOver : ''}`}
            onClick={() => fileInputRef.current?.click()}
            onDragEnter={(e) => {
              e.preventDefault();
              setDragOver(true);
            }}
            onDragOver={(e) => {
              e.preventDefault();
              setDragOver(true);
            }}
            onDragLeave={(e) => {
              e.preventDefault();
              setDragOver(false);
            }}
            onDrop={(e) => {
              e.preventDefault();
              setDragOver(false);
              enqueueFiles(e.dataTransfer.files);
            }}
            role="button"
            tabIndex={0}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                fileInputRef.current?.click();
              }
            }}
            data-testid="upload-dropzone"
          >
            <input
              ref={fileInputRef}
              type="file"
              multiple
              accept=".pdf,.jpg,.jpeg,.png"
              style={{ display: 'none' }}
              onChange={(e) => {
                if (e.target.files) {
                  enqueueFiles(e.target.files);
                  e.target.value = '';
                }
              }}
              data-testid="upload-file-input"
            />
            <div className={styles.dropzoneIcon}>
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                <polyline points="17 8 12 3 7 8" />
                <line x1="12" y1="3" x2="12" y2="15" />
              </svg>
            </div>
            <div className={styles.dropTitle}>点击或拖拽发票文件到此处</div>
            <div className={styles.dropSub}>
              支持数电 PDF、电子专/普票、行程单图片 · 单文件 ≤ 10MB
            </div>
          </div>

          <div className={styles.stageToggleRow}>
            <div>
              <div className={styles.stageToggleLabel}>先暂存后手动开始</div>
              <div className={styles.stageToggleDesc}>关闭时拖入即刻自动上传并实时轮询解析</div>
            </div>
            <Switch
              size="small"
              checked={manualStageMode}
              onChange={setManualStageMode}
              data-testid="manual-stage-switch"
            />
          </div>

          {stagedCount > 0 && (
            <button
              type="button"
              className={`${styles.btn} ${styles.btnPrimary}`}
              style={{ width: '100%' }}
              onClick={handleStartStaged}
              data-testid="start-staged-upload-btn"
            >
              开始上传队列（{stagedCount} 个暂存文件）
            </button>
          )}

          <div className={styles.presetFields}>
            <div className={styles.fieldMini}>
              <label htmlFor="upload-owner-input">默认归属人</label>
              <input
                id="upload-owner-input"
                className={styles.inputBox}
                type="text"
                value={defaultOwner}
                onChange={(e) => setDefaultOwner(e.target.value)}
                placeholder="可选，如：林澈"
              />
            </div>
            <div className={styles.fieldMini}>
              <label htmlFor="upload-set-select">归入报销集</label>
              <select
                id="upload-set-select"
                className={styles.selectBox}
                value={defaultSetId}
                onChange={(e) =>
                  setDefaultSetId(e.target.value ? Number(e.target.value) : '')
                }
              >
                <option value="">暂不归集</option>
                {reimbSets.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div className={styles.strategyNote}>
            <strong>双引擎策略：</strong>
            优先无损读取 PDF 矢量文本层并提取字段坐标框，叠加 AI 交叉比对抬头、税额与 20 位全电票号自动查重。
          </div>
        </div>

        {/* Right Live Queue Card */}
        <div className={styles.cardBox} data-testid="upload-queue-card">
          <div className={styles.queueHeader}>
            <div className={styles.queueHeaderLeft}>
              <span className={styles.queueTitle}>实时解析队列</span>
              <span className={`tabular ${styles.queueStats}`}>
                {queue.length} 个文件 · {doneCount} 已完成 · {runCount} 解析中
                {errCount > 0 ? ` · ${errCount} 失败` : ''}
              </span>
            </div>
            <button
              type="button"
              className={`${styles.btn} ${styles.btnSm} ${styles.btnGhost}`}
              onClick={() => navigate('/')}
            >
              返回工作台
            </button>
          </div>

          {queue.length === 0 ? (
            <div className={styles.emptyQueue}>
              <div className={styles.emptyQueueTitle}>等待拖入发票文件</div>
              <div className={styles.emptyQueueSub}>
                拖入 PDF / JPG / PNG 后，此处将实时展示「上传 → 本地 OCR → AI 比对 → 查重入库」四阶段流水线，解析完成可直接点击「校对此票 →」
              </div>
            </div>
          ) : (
            <div className={styles.queueList}>
              {queue.map((item) => (
                <div
                  key={item.uid}
                  className={styles.queueItem}
                  data-testid={`queue-item-${item.uid}`}
                >
                  <div className={styles.queueItemTop}>
                    <div className={styles.queueFile}>
                      <div
                        className={`${styles.fileExt} ${
                          item.ext === 'PDF' ? styles.fileExtPdf : styles.fileExtImg
                        }`}
                      >
                        {item.ext}
                      </div>
                      <div className={styles.fileInfo}>
                        <div className={styles.fileName} title={item.fileName}>
                          {item.fileName}
                        </div>
                        <div className={`mono ${styles.fileSize}`}>{item.sizeText}</div>
                      </div>
                    </div>

                    <div className={styles.queueActions}>
                      {item.state === 'staged' && (
                        <>
                          <button
                            type="button"
                            className={`${styles.btn} ${styles.btnSm} ${styles.btnPrimary}`}
                            onClick={() => void uploadSingleItem(item)}
                          >
                            上传
                          </button>
                          <button
                            type="button"
                            className={`${styles.btn} ${styles.btnSm}`}
                            onClick={() => handleRemoveItem(item.uid)}
                          >
                            移除
                          </button>
                        </>
                      )}
                      {item.state === 'running' && (
                        <span className={`${styles.statusPill} ${styles.stPending}`}>
                          <span className={styles.sDot} />
                          解析中
                        </span>
                      )}
                      {item.state === 'error' && (
                        <>
                          <button
                            type="button"
                            className={`${styles.btn} ${styles.btnSm} ${styles.btnDangerSoft}`}
                            onClick={() => void uploadSingleItem(item)}
                          >
                            ↻ 重试
                          </button>
                          <button
                            type="button"
                            className={`${styles.btn} ${styles.btnSm}`}
                            onClick={() => handleRemoveItem(item.uid)}
                          >
                            移除
                          </button>
                        </>
                      )}
                      {(item.state === 'done' || item.state === 'warn') && item.invoiceId && (
                        <button
                          type="button"
                          className={`${styles.btn} ${styles.btnSm}`}
                          onClick={() => navigate(`/invoices/${item.invoiceId}`)}
                          data-testid={`queue-proofread-${item.invoiceId}`}
                        >
                          校对此票 →
                        </button>
                      )}
                    </div>
                  </div>

                  {/* 4-Stage Pipeline Bars */}
                  <div className={styles.stageSteps}>
                    {STEP_LABELS.map((label, idx) => {
                      const stepNum = (idx + 1) as 1 | 2 | 3 | 4;
                      let barCls = '';
                      let lblCls = '';
                      if (item.state === 'error' && stepNum === item.stage) {
                        barCls = styles.barError;
                        lblCls = styles.lblError;
                      } else if (item.state === 'warn' && stepNum === 4) {
                        barCls = styles.barWarn;
                      } else if (
                        item.state !== 'staged' &&
                        (stepNum < item.stage ||
                          (stepNum === item.stage &&
                            (item.state === 'done' || item.state === 'warn')))
                      ) {
                        barCls = styles.barDone;
                      } else if (stepNum === item.stage && item.state === 'running') {
                        barCls = styles.barActive;
                        lblCls = styles.lblActive;
                      }
                      return (
                        <div key={label} className={styles.stageStep}>
                          <div className={`${styles.stageBar} ${barCls}`} />
                          <div className={`${styles.stageLabel} ${lblCls}`}>{label}</div>
                        </div>
                      );
                    })}
                  </div>

                  {/* Summary / Duplicate Alert Strip */}
                  <div
                    className={`${styles.summaryStrip} ${
                      item.state === 'error'
                        ? styles.summaryError
                        : item.state === 'warn'
                          ? styles.summaryWarn
                          : ''
                    }`}
                  >
                    {item.summary}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
