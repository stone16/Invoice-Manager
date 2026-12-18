import { useCallback, useEffect, useState } from 'react';
import { Alert, Button, Card, Form, Input, Modal, Popconfirm, Select, Space, Table, Tag, Typography, message } from 'antd';
import { Link } from 'react-router-dom';
import api, { extractApiErrorMessage } from '../services/api';

const root = '/ingestion';
const modes: Record<string, string> = { reimbursed: '历史已报销', confirmed: '待报销', review: '待校对' };
const labels: Record<string, string> = {
  queued: '等待解析', leased: '解析中', posted: '已入账', duplicate: '重复', rejected: '已拒绝',
  waiting: '等待原件入账', reimport: '无可用原件，请重新导入',
  conflict: '同号待裁决', merge: '已归并', expired: '已过期，请重新导入', failed: '未入账，待补录', cancelled: '已取消',
  preview: '待确认', paused: '已暂停', running: '已确认导入', volume: '磁盘余量不足或未知',
  daily: '达到当日额度', staging: '暂存已满', ocr_disabled: '栅格 OCR 未启用', incomplete: '票号、日期或合计缺失或无效',
  exhausted: '自动重试耗尽', invalid: '格式无效或超限',
};
type Batch = { id: string; number: number; status: string; state: string; directory: string | null; created: string };
type Plan = Batch & { count: number; rejected: number; duplicates: number; same_number: number };
type Item = {
  id: number; name: string; invoice_id: number | null; target: number | null; number: string | null;
  status: string; result: string; amount: string; reason: string; stored: boolean; expires: string | null;
  failures: number; next: string | null;
};
type Receipt = Batch & { volume_paused: boolean; admin_active: boolean; counts: Record<string, number>; amount: string; items: Item[]; total: number };
type Index = {
  batches: Batch[]; directories: Record<string, string> | null; backfill: boolean;
  capacity: { daily: number; daily_limit: number; staged: number; staging_limit: number; free: number | null };
};
const fields = {
  invoice_number: '发票号码（8–20 位数字）', issue_date: '开票日期（YYYY-MM-DD）', total_with_tax: '价税合计',
  buyer_name: '购买方', buyer_tax_id: '购买方税号', seller_name: '销售方', seller_tax_id: '销售方税号', item_name: '项目名称',
};
const size = (bytes: number) => (bytes / 1048576).toFixed(2) + ' MiB';
const upload = { headers: { 'Content-Type': 'application/zip' } };

export default function HistoryPage() {
  const [index, setIndex] = useState<Index>();
  const [batchPage, setBatchPage] = useState(1);
  const [token, setToken] = useState('');
  const [receipt, setReceipt] = useState<Receipt>();
  const [filter, setFilter] = useState('');
  const [page, setPage] = useState(1);
  const [mode, setMode] = useState('review');
  const [directory, setDirectory] = useState('');
  const [file, setFile] = useState<File>();
  const [plan, setPlan] = useState<Plan>();
  const [supplement, setSupplement] = useState<Item>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [revision, refresh] = useState(0);

  const select = useCallback((id: string) => {
    setReceipt(undefined);
    setToken(id);
    setPage(1);
    setFilter('');
  }, []);

  useEffect(() => {
    let active = true;
    api.get<Index>(root, { params: { page: batchPage } }).then(({ data }) => {
      if (active) { setIndex(data); setError(''); }
    }).catch(e => { if (active) setError(extractApiErrorMessage(e, '无法读取批次')); });
    return () => { active = false; };
  }, [batchPage, revision]);

  useEffect(() => {
    if (!token) return;
    let active = true;
    let timer: number;
    const load = async () => {
      try {
        const { data } = await api.get<Receipt>(root + '/' + token, { params: { page, state: filter } });
        if (!active) return;
        setReceipt(data);
        if (data.state === 'running' && data.admin_active && (data.counts.queued || data.counts.leased || data.counts.waiting)) {
          timer = window.setTimeout(load, 4000);
        }
      } catch (e) {
        if (active) { setReceipt(undefined); message.error(extractApiErrorMessage(e, '无法读取回执')); }
      }
    };
    void load();
    return () => { active = false; window.clearTimeout(timer); };
  }, [token, page, filter, revision]);

  async function run(task: () => Promise<void>) {
    setBusy(true);
    try { await task(); }
    catch (e) { message.error(extractApiErrorMessage(e, '操作失败，请刷新后重试')); }
    finally { setBusy(false); refresh(n => n + 1); }
  }

  const source = directory ? null : file;
  const url = root + '/' + token;
  const act = (path: string, action: string, target?: number | null, body?: unknown) => run(async () => {
    await api.post(url + path, body, { params: { action, target } });
    setSupplement(undefined);
    setFilter('');
    setPage(1);
  });
  const cap = index?.capacity;
  const ready = receipt?.state === 'running' && receipt.admin_active;
  const allowConfirm = receipt && ['preview', 'daily', 'volume', 'staging'].includes(receipt.state);
  if (error) return <Alert message={error} type="warning" showIcon action={<Button onClick={() => refresh(n => n + 1)}>重试</Button>} />;
  return <Space direction="vertical" size="large" style={{ width: '100%' }}>
    <Typography.Title level={2} style={{ margin: 0 }}>历史导入</Typography.Title>
    <Card title="预检原件" extra={<Tag>仅本地解析 · 外发关闭</Tag>}>
      <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <span>按旧台账的报销状态分批导入。每批最多 500 项、累计 64 MiB。超过 10 MiB 的 ZIP 请拆包或预先解包到专用目录。</span>
        <Space wrap>
          <Select aria-label="历史报销状态" style={{ width: 150 }} value={mode} onChange={setMode}
            options={Object.entries(modes).map(([value, label]) => ({ value, label }))} />
          <Select aria-label="导入来源" style={{ minWidth: 180 }} value={directory}
            onChange={key => { setDirectory(key); setFile(undefined); }}
            options={[{ value: '', label: '上传 ZIP' }, ...Object.entries(index?.directories ?? {})
              .map(([value, name]) => ({ value, label: '目录 / ' + name }))]} />
          {!directory && <input aria-label="选择 ZIP" type="file" accept=".zip" onChange={e => setFile(e.target.files?.[0])} />}
          <Button type="primary" loading={busy} disabled={!directory && !file} onClick={() => run(async () => {
            const { data } = await api.post<Plan>(root, source, { ...upload, params: { directory: directory || undefined, status: mode } });
            setPlan(data);
            setBatchPage(1);
            select(data.id);
          })}>开始预检</Button>
        </Space>
        {index?.directories === null && <Alert type="warning" message="目录不可用，请检查只读挂载" />}
        {index?.backfill && <Alert type="warning" message="正在等待旧票摘要回填，完成后才能确认" />}
        {cap && <Typography.Text type="secondary">
          今日已预留 {size(cap.daily)} / {size(cap.daily_limit)}　暂存及归并附件 {size(cap.staged)} / {size(cap.staging_limit)}{'　'}
          数据卷可用 {cap.free === null ? '未知，暂停入库' : size(cap.free)}
        </Typography.Text>}
      </Space>
    </Card>
    <Card title="批次与回执" extra={<Button onClick={() => refresh(n => n + 1)}>刷新</Button>}>
      <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <Space wrap>
          <Select aria-label="历史批次" style={{ minWidth: 320 }} placeholder="选择批次" value={token || undefined}
            onChange={select} options={index?.batches.map(b => ({ value: b.id,
              label: '#' + b.number + '　' + modes[b.status] + ' · ' + labels[b.state] + '　' + new Date(b.created).toLocaleString() }))} />
          <Button disabled={batchPage === 1} onClick={() => setBatchPage(n => n - 1)}>上一组</Button>
          <Button disabled={index?.batches.length !== 25} onClick={() => setBatchPage(n => n + 1)}>下一组</Button>
        </Space>
        {receipt && <>
          <Space wrap>
            <Tag color={receipt.status === 'reimbursed' ? 'green' : 'blue'}>{modes[receipt.status]}</Tag>
            <strong>{labels[receipt.state]}</strong>
            {receipt.volume_paused && <Tag color="red">磁盘余量不足或未知，入库暂停</Tag>}
            {!receipt.admin_active && <Tag color="red">发起管理员已失效，任务暂停</Tag>}
            {allowConfirm && <Button type="primary" loading={busy} disabled={index?.backfill || (!receipt.directory && !file)}
              onClick={() => run(async () => {
                await api.post(url + '/confirm', receipt.directory ? null : file, upload);
                setPlan(undefined);
              })}>确认导入</Button>}
            {['running', 'paused'].includes(receipt.state) && (
              <Button disabled={busy || !receipt.admin_active} onClick={() => act('/control', ready ? 'pause' : 'resume')}>{ready ? '暂停' : '续跑'}</Button>
            )}
            {!allowConfirm && <a href={'/api' + url + '?download=true'}>下载回执</a>}
            {receipt.state !== 'cancelled' && <Popconfirm title="取消未完成项并清理暂存？已入账票据保留。" onConfirm={() => act('/control', 'cancel')}>
              <Button disabled={busy}>取消批次</Button>
            </Popconfirm>}
          </Space>
          {allowConfirm ? <Alert type="info" showIcon message={plan?.id === token
            ? `共 ${plan.count} 项，拒绝 ${plan.rejected} 项，预计重复 ${plan.duplicates} 项，初步同号 ${plan.same_number} 项。最终以解析回执为准。`
            : '确认时重新核对原件。ZIP 批次需重新选择同一文件。'} /> : <>
            <Space wrap>
              <strong>新增 {receipt.counts.posted || 0} 张 · ¥{receipt.amount}</strong>
              <Button type={!filter ? 'primary' : 'default'} onClick={() => { setFilter(''); setPage(1); }}>全部</Button>
              {Object.entries(receipt.counts).map(([key, n]) => <Button key={key} type={filter === key ? 'primary' : 'default'}
                onClick={() => { setFilter(key); setPage(1); }}>{labels[key]} {n}</Button>)}
            </Space>
            <Table<Item> rowKey="id" dataSource={receipt.items} size="small" scroll={{ x: 780 }}
              pagination={{ total: receipt.total, pageSize: 25, current: page, onChange: setPage, showSizeChanger: false }}
              columns={[
                { title: '原件', dataIndex: 'name', width: '28%', ellipsis: true },
                { title: '结果', render: (_, row) => <>{labels[row.result]} {row.reason && labels[row.reason] !== labels[row.result] && labels[row.reason]}
                  {row.expires && <div>清理于 {new Date(row.expires).toLocaleString()}</div>}
                  {!!row.failures && row.next && <div>重试 {new Date(row.next).toLocaleString()}</div>}</> },
                { title: '入账状态', dataIndex: 'status' },
                { title: '价税合计', dataIndex: 'amount', align: 'right' },
                { title: '核对', render: (_, row) => {
                  const path = '/items/' + row.id;
                  return <Space wrap>
                    {row.invoice_id && <Link to={'/invoices/' + row.invoice_id}>票据 #{row.invoice_id}</Link>}
                    {row.stored && <a href={'/api' + url + path}>下载原件</a>}
                    {ready && row.result === 'failed' && row.stored && <>
                      {row.reason !== 'ocr_disabled' && <Button disabled={busy} onClick={() => act(path, 'retry')}>重试</Button>}
                      <Button disabled={busy} onClick={() => setSupplement(row)}>补录</Button>
                    </>}
                    {ready && row.result === 'conflict' && <>
                      <Button disabled={busy} onClick={() => act(path, 'recheck')}>重新查号</Button>
                      {row.target && <Link to={'/invoices/' + row.target}>主票 #{row.target}</Link>}
                      {row.target && <Popconfirm title="保留主票及其状态，原件保存为受限附件？" onConfirm={() => act(path, 'merge', row.target)}>
                        <Button disabled={busy}>归并</Button></Popconfirm>}
                      <Popconfirm title={'确认独立入账 ' + row.number + '？'} onConfirm={() => act(path, 'release', row.target)}>
                        <Button disabled={busy}>独立入账</Button></Popconfirm>
                    </>}
                  </Space>;
                } },
              ]} />
          </>}
        </>}
      </Space>
    </Card>
    <Modal title="按原件补录" open={!!supplement} onCancel={() => { if (!busy) setSupplement(undefined); }} footer={null} destroyOnClose>
      <Form layout="vertical" onFinish={values => act('/items/' + supplement?.id, 'supplement', null, values)}>
        {Object.entries(fields).map(([name, label]) => <Form.Item key={name} name={name} label={label} rules={[{ required: true }]}>
          <Input maxLength={name === 'invoice_number' ? 20 : 255} />
        </Form.Item>)}
        <Button type="primary" htmlType="submit" loading={busy}>核对并提交</Button>
      </Form>
    </Modal>
  </Space>;
}
