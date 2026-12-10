import { useAuth } from "../services/auth";
import { useState, useEffect, useCallback, useRef } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import {
  Alert,
  Button,
  Empty,
  Form,
  Input,
  Modal,
  Popconfirm,
  Space,
  Spin,
  Table,
  Tag,
  Tooltip,
  message,
} from 'antd';
import {
  ArrowDownOutlined,
  ArrowUpOutlined,
  DeleteOutlined,
  EditOutlined,
  FileExcelOutlined,
  FilePdfOutlined,
  FileZipOutlined,
  PlusOutlined,
  ReloadOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import dayjs from 'dayjs';
import {
  ReimbursementExportError,
  createReimbursementSet,
  deleteReimbursementSet,
  exportReimbursementSet,
  extractApiErrorMessage,
  getReimbursementSet,
  listReimbursementSets,
  removeItemFromReimbursementSet,
  reorderReimbursementSetItems,
  updateReimbursementSet,
} from '../services/api';
import type {
  CheckIssue,
  ReimbursementSetDetail,
  ReimbursementSetItem,
  ReimbursementSetSummary,
} from '../types/invoice';
import styles from './ReimbursementSetsPage.module.css';

const formatCurrency = (val: number | string | null | undefined): string => {
  if (val == null || val === '') return '-';
  const num = Number(val);
  if (Number.isNaN(num)) return String(val);
  return '¥' + num.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
};

function ReimbursementSetsPage() {
  const { canWrite } = useAuth();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();

  const [sets, setSets] = useState<ReimbursementSetSummary[]>([]);
  const [loadingList, setLoadingList] = useState(false);
  const [selectedSetId, setSelectedSetId] = useState<number | null>(() => {
    const raw = searchParams.get('setId');
    const parsed = raw ? Number(raw) : NaN;
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
  });
  const [detail, setDetail] = useState<ReimbursementSetDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [exportingFormat, setExportingFormat] = useState<'excel' | 'pdf' | 'zip' | null>(null);

  const selectedSetIdRef = useRef<number | null>(selectedSetId);
  const detailSeqRef = useRef(0);
  selectedSetIdRef.current = selectedSetId;

  const [modalOpen, setModalOpen] = useState(false);
  const [editingSet, setEditingSet] = useState<ReimbursementSetSummary | null>(null);
  const [savingSet, setSavingSet] = useState(false);
  const [form] = Form.useForm();

  const [exportError, setExportError] = useState<ReimbursementExportError | null>(null);

  const fetchDetail = useCallback(async (setId: number) => {
    const reqSeq = ++detailSeqRef.current;
    setLoadingDetail(true);
    try {
      const data = await getReimbursementSet(setId);
      if (reqSeq === detailSeqRef.current && selectedSetIdRef.current === setId) {
        setDetail(data);
      }
    } catch (error) {
      if (reqSeq === detailSeqRef.current && selectedSetIdRef.current === setId) {
        message.error(extractApiErrorMessage(error, '加载报销集详情失败'));
      }
    } finally {
      if (reqSeq === detailSeqRef.current) {
        setLoadingDetail(false);
      }
    }
  }, []);

  const fetchSets = useCallback(
    async (options?: { preferredId?: number | null; preserveCurrent?: boolean }) => {
      setLoadingList(true);
      try {
        const data = await listReimbursementSets();
        setSets(data);
        window.dispatchEvent(new Event('invoice:refresh-shell'));
        if (options?.preserveCurrent) {
          const currentId = selectedSetIdRef.current;
          if (currentId !== null && !data.some((s) => s.id === currentId)) {
            const fallbackId = data.length > 0 ? data[0].id : null;
            selectedSetIdRef.current = fallbackId;
            setSelectedSetId(fallbackId);
            if (fallbackId === null) {
              setDetail(null);
            }
          }
          return;
        }

        const targetId =
          options && 'preferredId' in options ? options.preferredId : selectedSetIdRef.current;
        if (targetId && data.some((s) => s.id === targetId)) {
          selectedSetIdRef.current = targetId;
          setSelectedSetId(targetId);
        } else if (data.length > 0) {
          selectedSetIdRef.current = data[0].id;
          setSelectedSetId(data[0].id);
        } else {
          selectedSetIdRef.current = null;
          setSelectedSetId(null);
          setDetail(null);
        }
      } catch (error) {
        message.error(extractApiErrorMessage(error, '加载报销集列表失败'));
      } finally {
        setLoadingList(false);
      }
    },
    []
  );

  const handleRefresh = async () => {
    const currentId = selectedSetIdRef.current;
    await fetchSets({ preserveCurrent: true });
    if (currentId != null && selectedSetIdRef.current === currentId) {
      await fetchDetail(currentId);
    }
  };

  useEffect(() => {
    void fetchSets();
  }, [fetchSets]);

  useEffect(() => {
    if (selectedSetId != null) {
      setSearchParams({ setId: String(selectedSetId) }, { replace: true });
      void fetchDetail(selectedSetId);
    } else {
      detailSeqRef.current += 1;
      setLoadingDetail(false);
    }
  }, [selectedSetId, fetchDetail, setSearchParams]);

  const openCreateModal = () => {
    setEditingSet(null);
    form.resetFields();
    setModalOpen(true);
  };

  const openEditModal = () => {
    if (!detail) return;
    setEditingSet(detail);
    form.setFieldsValue({
      name: detail.name,
      description: detail.description || '',
    });
    setModalOpen(true);
  };

  const handleSaveModal = async () => {
    try {
      const values = await form.validateFields();
      setSavingSet(true);
      if (editingSet) {
        await updateReimbursementSet(editingSet.id, {
          name: values.name,
          description: values.description || null,
        });
        message.success('报销集已更新');
        setModalOpen(false);
        await fetchSets({ preferredId: editingSet.id });
        if (selectedSetIdRef.current === editingSet.id) {
          await fetchDetail(editingSet.id);
        }
      } else {
        const created = await createReimbursementSet({
          name: values.name,
          description: values.description || undefined,
        });
        message.success('报销集已创建');
        setModalOpen(false);
        await fetchSets({ preferredId: created.id });
        selectedSetIdRef.current = created.id;
        setSelectedSetId(created.id);
        setDetail(created);
      }
    } catch (error) {
      if (error && typeof error === 'object' && 'errorFields' in error) return;
      message.error(extractApiErrorMessage(error, '保存报销集失败'));
    } finally {
      setSavingSet(false);
    }
  };

  const handleDeleteSet = async () => {
    if (!detail) return;
    const sourceSetId = detail.id;
    try {
      await deleteReimbursementSet(sourceSetId);
      message.success('报销集已删除（发票本身未被删除）');
      if (selectedSetIdRef.current === sourceSetId) {
        setDetail(null);
      }
      await fetchSets({ preferredId: null });
    } catch (error) {
      message.error(extractApiErrorMessage(error, '删除报销集失败'));
    }
  };

  const handleRemoveItem = async (invoiceId: number) => {
    if (!detail) return;
    const sourceSetId = detail.id;
    try {
      const updated = await removeItemFromReimbursementSet(sourceSetId, invoiceId);
      if (selectedSetIdRef.current === sourceSetId) {
        detailSeqRef.current += 1;
        setDetail(updated);
      }
      message.success('已移出报销集');
      void fetchSets({ preserveCurrent: true });
    } catch (error) {
      message.error(extractApiErrorMessage(error, '移出失败'));
    }
  };

  const handleMoveItem = async (index: number, direction: -1 | 1) => {
    if (!detail) return;
    const sourceSetId = detail.id;
    const target = index + direction;
    if (target < 0 || target >= detail.items.length) return;
    const nextOrder = detail.items.map((i) => i.invoice_id);
    const [moved] = nextOrder.splice(index, 1);
    nextOrder.splice(target, 0, moved);
    try {
      const updated = await reorderReimbursementSetItems(sourceSetId, nextOrder);
      if (selectedSetIdRef.current === sourceSetId) {
        detailSeqRef.current += 1;
        setDetail(updated);
      }
    } catch (error) {
      message.error(extractApiErrorMessage(error, '调整排序失败'));
    }
  };

  const handleExport = async (format: 'excel' | 'pdf' | 'zip') => {
    if (!detail) return;
    setExportingFormat(format);
    try {
      const filename = await exportReimbursementSet(detail.id, format, detail.name);
      message.success(`导出成功：${filename}`);
    } catch (error) {
      if (error instanceof ReimbursementExportError) {
        setExportError(error);
      } else {
        message.error(extractApiErrorMessage(error, '导出失败'));
      }
    } finally {
      setExportingFormat(null);
    }
  };

  const errorIssues: CheckIssue[] = (detail?.issues || []).filter((i) => i.level === 'error');
  const warningIssues: CheckIssue[] = (detail?.issues || []).filter((i) => i.level !== 'error');

  const columns: ColumnsType<ReimbursementSetItem> = [
    {
      title: '序号',
      key: 'seq',
      width: 52,
      align: 'center',
      render: (_val, _record, index) => <span className="mono">{index + 1}</span>,
    },
    {
      title: '完整 20 位发票号码',
      dataIndex: 'invoice_number',
      key: 'invoice_number',
      width: 214,
      render: (val: string | null, record) => (
        <button
          type="button"
          className={`mono ${styles.linkBtn}`}
          onClick={() => navigate(`/invoices/${record.invoice_id}`)}
        >
          {val || record.file_name}
        </button>
      ),
    },
    {
      title: '开票日期',
      dataIndex: 'issue_date',
      key: 'issue_date',
      width: 104,
      render: (val: string | null) => <span className="mono">{val || '-'}</span>,
    },
    {
      title: '销售方',
      dataIndex: 'seller_name',
      key: 'seller_name',
      ellipsis: { showTitle: true },
      render: (val: string | null) => val || '-',
    },
    {
      title: '票面 / 实报',
      dataIndex: 'total_with_tax',
      key: 'total_with_tax',
      width: 118,
      align: 'right',
      render: (val, record) => {
        const wt = Number(val ?? 0);
        const reimb =
          record.reimbursable_amount != null ? Number(record.reimbursable_amount) : wt;
        const hasDiff = Math.abs(reimb - wt) > 0.01;
        return (
          <div className="tabular">
            <div style={{ fontWeight: 600 }}>{formatCurrency(wt)}</div>
            {hasDiff && (
              <div className={styles.reimbMini}>实报 {formatCurrency(reimb)}</div>
            )}
          </div>
        );
      },
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 72,
      render: (status: string) => <Tag style={{ marginRight: 0 }}>{status}</Tag>,
    },
    {
      title: '操作',
      key: 'actions',
      width: 118,
      align: 'right',
      render: (_, record, index) => canWrite && (
        <Space size={4}>
          <Tooltip title="上移">
            <Button
              size="small"
              icon={<ArrowUpOutlined />}
              disabled={index === 0}
              onClick={() => handleMoveItem(index, -1)}
            />
          </Tooltip>
          <Tooltip title="下移">
            <Button
              size="small"
              icon={<ArrowDownOutlined />}
              disabled={!detail || index === detail.items.length - 1}
              onClick={() => handleMoveItem(index, 1)}
            />
          </Tooltip>
          <Popconfirm
            title="确定将该发票移出当前报销集？"
            onConfirm={() => handleRemoveItem(record.invoice_id)}
            okText="移出"
            cancelText="取消"
          >
            <Button size="small" danger type="link" style={{ paddingInline: 4 }}>
              移出
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const faceTotal = Number(detail?.total_with_tax ?? 0);
  const reimbTotal = Number(detail?.total_reimbursable ?? detail?.total_with_tax ?? 0);
  const diffTotal = Math.max(0, faceTotal - reimbTotal);

  return (
    <div className={styles.pageContainer}>
      <header className={styles.pageHeader}>
        <div className={styles.headerLeft}>
          <h1 className={styles.pageTitle}>报销集</h1>
          <span className={styles.headerMeta}>
            统一查重校验 · 3-Sheet 报销单 Excel · 合并 PDF · 完整 ZIP
          </span>
        </div>
        <Space>
          <Button icon={<ReloadOutlined />} onClick={() => void handleRefresh()}>
            刷新
          </Button>
          {canWrite && (<Button
            type="primary"
            icon={<PlusOutlined />}
            onClick={openCreateModal}
            data-testid="create-reimb-set-btn"
          >
            新建报销集
          </Button>)}
        </Space>
      </header>

      <div className={styles.workspace}>
        {/* Left List */}
        <section className={styles.setListPanel}>
          <div className={styles.panelHeader}>
            <span>已有报销集</span>
            <span className={`mono ${styles.panelCount}`}>{sets.length}</span>
          </div>
          {loadingList ? (
            <div className={styles.centerPad}>
              <Spin />
            </div>
          ) : sets.length === 0 ? (
            <div className={styles.centerPad}>
              <Empty description="暂无报销集" image={Empty.PRESENTED_IMAGE_SIMPLE}>
                {canWrite && (<Button type="primary" onClick={openCreateModal}>
                  新建第一个报销集
                </Button>)}
              </Empty>
            </div>
          ) : (
            <div className={styles.setList}>
              {sets.map((item) => {
                const active = item.id === selectedSetId;
                const itemReimb = item.total_reimbursable ?? item.total_with_tax;
                const hasCut =
                  Math.abs(Number(itemReimb ?? 0) - Number(item.total_with_tax ?? 0)) > 0.01;
                return (
                  <button
                    key={item.id}
                    type="button"
                    className={`${styles.setCard} ${active ? styles.setCardActive : ''}`}
                    onClick={() => setSelectedSetId(item.id)}
                  >
                    <div className={styles.setCardTitle}>
                      <span className={styles.setName}>{item.name}</span>
                      <span className={`tabular ${styles.countPill}`}>{item.item_count} 张</span>
                    </div>
                    <div className={styles.setCardMeta}>
                      <span>{hasCut ? '核定实报' : '价税合计'}</span>
                      <span
                        className={`tabular ${styles.setCardAmount} ${
                          hasCut ? styles.setCardSeal : ''
                        }`}
                      >
                        {formatCurrency(itemReimb)}
                      </span>
                    </div>
                    <div className={styles.setCardTime}>
                      更新于 {dayjs(item.updated_at || item.created_at).format('YYYY-MM-DD HH:mm')}
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </section>

        {/* Right Detail */}
        <section className={styles.detailPanel}>
          {loadingDetail ? (
            <div className={styles.emptyPane}>
              <Spin />
            </div>
          ) : !detail ? (
            <div className={styles.emptyPane}>
              <Empty description="请选择左侧报销集，或在发票工作台勾选发票批量创建报销集" />
            </div>
          ) : (
            <>
              <div className={styles.detailCard}>
                <div className={styles.detailHeader}>
                  <div>
                    <h2 className={styles.detailTitle}>{detail.name}</h2>
                    {detail.description && (
                      <p className={styles.detailDesc}>{detail.description}</p>
                    )}
                  </div>
                  {canWrite && <Space>
                    <Button icon={<EditOutlined />} onClick={openEditModal}>
                      编辑
                    </Button>
                    <Popconfirm
                      title="确认删除此报销集？"
                      description="仅删除报销集分组，不会删除其中的发票原件。"
                      onConfirm={handleDeleteSet}
                      okText="确认删除"
                      cancelText="取消"
                    >
                      <Button danger icon={<DeleteOutlined />}>
                        删除
                      </Button>
                    </Popconfirm>
                  </Space>}
                </div>

                {/* Symmetric 4-Cell Summary Strip */}
                <div className={styles.summaryStrip}>
                  <div className={styles.summaryMetric}>
                    <div className={styles.summaryLabel}>单据张数</div>
                    <div className={`tabular ${styles.summaryValue}`}>{detail.item_count} 张</div>
                  </div>
                  <div className={styles.summaryMetric}>
                    <div className={styles.summaryLabel}>票面价税合计</div>
                    <div className={`tabular ${styles.summaryValue}`}>
                      {formatCurrency(faceTotal)}
                    </div>
                  </div>
                  <div className={styles.summaryMetric}>
                    <div className={styles.summaryLabel}>核定实报合计</div>
                    <div
                      className={`tabular ${styles.summaryValue} ${
                        diffTotal > 0.01 ? styles.valueSeal : ''
                      }`}
                    >
                      {formatCurrency(reimbTotal)}
                    </div>
                  </div>
                  <div className={styles.summaryMetric}>
                    <div className={styles.summaryLabel}>校验状态</div>
                    <div
                      className={`tabular ${styles.summaryValue}`}
                      style={{
                        color:
                          detail.error_count > 0
                            ? 'var(--status-danger-text)'
                            : detail.warning_count > 0
                              ? 'var(--status-warn-text)'
                              : 'var(--status-success-text)',
                      }}
                    >
                      {detail.error_count > 0
                        ? `${detail.error_count} 阻断`
                        : detail.warning_count > 0
                          ? `${detail.warning_count} 预警`
                          : '全部通过'}
                    </div>
                  </div>
                </div>

                <div className={styles.exportBar}>
                  <Button
                    type="primary"
                    icon={<FileExcelOutlined />}
                    loading={exportingFormat === 'excel'}
                    disabled={detail.item_count === 0}
                    onClick={() => handleExport('excel')}
                    data-testid="export-set-excel-btn"
                  >
                    导出报销单 Excel
                  </Button>
                  <Button
                    icon={<FilePdfOutlined />}
                    loading={exportingFormat === 'pdf'}
                    disabled={detail.item_count === 0}
                    onClick={() => handleExport('pdf')}
                    data-testid="export-set-pdf-btn"
                  >
                    导出合并 PDF
                  </Button>
                  <Button
                    icon={<FileZipOutlined />}
                    loading={exportingFormat === 'zip'}
                    disabled={detail.item_count === 0}
                    onClick={() => handleExport('zip')}
                    data-testid="export-set-zip-btn"
                  >
                    打包下载 ZIP
                  </Button>
                  <button
                    type="button"
                    className={styles.backToWorkbenchBtn}
                    onClick={() => navigate('/')}
                  >
                    前往工作台挑票 →
                  </button>
                </div>
              </div>

              {detail.item_count > 0 && errorIssues.length === 0 && warningIssues.length === 0 && (
                <Alert
                  type="success"
                  showIcon
                  message={`校验通过：共 ${detail.item_count} 张发票，未发现重复或异常风险，可直接导出报销资料。`}
                />
              )}

              {errorIssues.length > 0 && (
                <Alert
                  type="error"
                  showIcon
                  message={`发现 ${errorIssues.length} 项阻断性错误（导出将被拦截）`}
                  description={
                    <ul className={styles.issueList}>
                      {errorIssues.map((issue, idx) => (
                        <li key={`${issue.code}-${idx}`} className={styles.issueItem}>
                          <Tag color="error">{issue.code}</Tag>
                          <span>{issue.message}</span>
                          {issue.suggestion && (
                            <span className={styles.issueSuggestion}>（建议：{issue.suggestion}）</span>
                          )}
                        </li>
                      ))}
                    </ul>
                  }
                />
              )}

              {warningIssues.length > 0 && (
                <Alert
                  type="warning"
                  showIcon
                  message={`发现 ${warningIssues.length} 项风险提示（可导出，建议核对后再提交财务）`}
                  description={
                    <ul className={styles.issueList}>
                      {warningIssues.map((issue, idx) => (
                        <li key={`${issue.code}-${idx}`} className={styles.issueItem}>
                          <Tag color="warning">{issue.code}</Tag>
                          <span>{issue.message}</span>
                          {issue.suggestion && (
                            <span className={styles.issueSuggestion}>（建议：{issue.suggestion}）</span>
                          )}
                        </li>
                      ))}
                    </ul>
                  }
                />
              )}

              <div className={styles.tableContainer}>
                <Table
                  rowKey="invoice_id"
                  columns={columns}
                  dataSource={detail.items}
                  tableLayout="fixed"
                  pagination={false}
                  size="small"
                  locale={{ emptyText: '当前报销集暂无发票，请前往「发票工作台」勾选发票后加入' }}
                />
              </div>
            </>
          )}
        </section>
      </div>

      {/* Create / Edit Set Modal */}
      <Modal
        title={editingSet ? '编辑报销集' : '新建报销集'}
        open={modalOpen}
        onOk={handleSaveModal}
        onCancel={() => setModalOpen(false)}
        confirmLoading={savingSet}
        okText="保存"
        cancelText="取消"
      >
        <Form form={form} layout="vertical" style={{ marginTop: 16 }}>
          <Form.Item
            name="name"
            label="报销集名称"
            rules={[{ required: true, message: '请输入报销集名称' }]}
          >
            <Input placeholder="例如：2026-11 华东客户拜访" maxLength={200} />
          </Form.Item>
          <Form.Item name="description" label="备注说明（可选）">
            <Input.TextArea rows={3} placeholder="可填写项目名称、报销周期等说明" maxLength={2000} />
          </Form.Item>
        </Form>
      </Modal>

      {/* Export Error Modal (409 / 413 / 422 parsed from Blob JSON) */}
      <Modal
        title={
          exportError?.status === 409
            ? '导出被拦截：存在阻断性校验冲突'
            : exportError?.status === 413
              ? '导出受限：超过安全上限'
              : exportError?.status === 422
                ? '导出失败：原件文件缺失或损坏'
                : '导出失败'
        }
        open={exportError !== null}
        onOk={() => setExportError(null)}
        onCancel={() => setExportError(null)}
        cancelButtonProps={{ style: { display: 'none' } }}
        okText="我知道了"
        width={620}
      >
        {exportError && (
          <div style={{ marginTop: 12 }}>
            <Alert
              type="error"
              showIcon
              message={exportError.message}
              description={
                exportError.issues.length > 0 ? (
                  <ul className={styles.issueList}>
                    {exportError.issues.map((issue, idx) => (
                      <li key={`${issue.code}-${idx}`} className={styles.issueItem}>
                        <Tag color={issue.level === 'error' ? 'error' : 'warning'}>
                          {issue.code}
                        </Tag>
                        <span>{issue.message}</span>
                      </li>
                    ))}
                  </ul>
                ) : undefined
              }
            />
          </div>
        )}
      </Modal>
    </div>
  );
}

export default ReimbursementSetsPage;
