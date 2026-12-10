import { useCallback, useEffect, useState } from 'react';
import { Alert, Button, Card, Form, Input, Modal, Select, Space, Switch, Table, Tag, Typography, message } from 'antd';
import { createUser, extractApiErrorMessage, listUsers, resetUserPassword, updateUser } from '../services/api';
import type { ManagedUser, Role } from '../services/api';
import { roleLabels } from '../services/auth';

const roleOptions = Object.entries(roleLabels).map(([value, label]) => ({ value, label }));

type UserForm = { username: string; password: string; role: Role; is_active: boolean };
type Dialog = { mode: 'create' } | { mode: 'edit' | 'password'; user: ManagedUser };

export default function UsersPage({ localAdmin, onChanged }: { localAdmin: boolean; onChanged: () => void }) {
  const [users, setUsers] = useState<ManagedUser[]>([]);
  const [dialog, setDialog] = useState<Dialog | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [form] = Form.useForm<UserForm>();

  const refresh = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      setUsers(await listUsers());
    } catch (cause) {
      setError(extractApiErrorMessage(cause, '无法读取账号'));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void refresh(); }, [refresh]);

  function open(next: Dialog) {
    form.resetFields();
    if (next.mode !== 'create') {
      form.setFieldsValue({ role: next.user.role, is_active: next.user.is_active });
    } else {
      form.setFieldValue('role', 'viewer');
    }
    setError('');
    setDialog(next);
  }

  async function submit(values: UserForm) {
    if (!dialog) return;
    setBusy(true);
    setError('');
    try {
      if (dialog.mode === 'create') {
        await createUser({ username: values.username, role: values.role, password: values.password });
      } else if (dialog.mode === 'edit') {
        await updateUser(dialog.user.id, { role: dialog.user.username === null ? dialog.user.role : values.role, is_active: values.is_active });
      } else {
        await resetUserPassword(dialog.user.id, values.password);
      }
      message.success('账号已更新');
      form.resetFields();
      setDialog(null);
      onChanged();
      await refresh();
    } catch (cause) {
      setError(extractApiErrorMessage(cause, '无法保存账号'));
    } finally {
      setBusy(false);
    }
  }

  const editingSso = dialog?.mode === 'edit' && dialog.user.username === null;

  return (
    <Card>
      <Space direction="vertical" style={{ width: '100%' }} size="middle">
        <Typography.Title level={2}>用户管理</Typography.Title>
        <Typography.Paragraph>所有启用的账号访问同一本账。记账员可编辑账本，只读账号可查看和导出。</Typography.Paragraph>
        {error && !dialog && <Alert type="error" message={error} showIcon />}
        <Space>
          {localAdmin && <Button type="primary" onClick={() => open({ mode: 'create' })}>新建账号</Button>}
          <Button onClick={() => void refresh()} loading={loading}>刷新</Button>
        </Space>
        <Table<ManagedUser> rowKey="id" dataSource={users} loading={loading} scroll={{ x: 540 }} columns={[
          { title: '账号', render: (_, user) => user.username ?? (
            <Space direction="vertical" size={0}>
              <Space>{user.display_name || '公司账号'}<Tag>SSO</Tag></Space>
              <Typography.Text type="secondary">{user.issuer_host} · …{user.subject_suffix}</Typography.Text>
            </Space>
          ) },
          { title: '角色', render: (_, user) => roleLabels[user.role] },
          { title: '状态', render: (_, user) => user.is_active ? '启用' : '禁用' },
          { title: '最近登录', render: (_, user) => user.last_login_at ? new Date(user.last_login_at).toLocaleString() : '尚未登录' },
          { title: '操作', render: (_, user) => (
            <Space>
              {(localAdmin || user.username === null) && (
                <Button size="small" onClick={() => open({ mode: 'edit', user })}>
                  {user.username === null ? '更改启用状态' : '编辑'}
                </Button>
              )}
              {localAdmin && user.username !== null && (
                <Button size="small" onClick={() => open({ mode: 'password', user })}>重置密码</Button>
              )}
            </Space>
          ) },
        ]} />
      </Space>
      <Modal
        open={!!dialog}
        title={dialog?.mode === 'create' ? '新建账号' : dialog?.mode === 'edit' ? '编辑账号' : '重置密码'}
        okText="保存"
        cancelText="取消"
        confirmLoading={busy}
        onCancel={() => { if (!busy) { setDialog(null); setError(''); form.resetFields(); } }}
        onOk={() => form.submit()}
      >
        {error && <Alert type="error" message={error} showIcon />}
        <Form form={form} layout="vertical" onFinish={submit} disabled={busy} preserve={false}>
          {dialog?.mode === 'create' && (
            <Form.Item label="用户名" name="username" rules={[
              { required: true, pattern: /^[a-zA-Z0-9._-]{3,64}$/, message: '使用 3–64 位字母、数字、点、下划线或短横线' },
            ]}>
              <Input autoComplete="off" maxLength={64} />
            </Form.Item>
          )}
          {dialog?.mode !== 'password' && !editingSso && (
            <Form.Item label="角色" name="role" rules={[{ required: true }]}>
              <Select options={roleOptions} />
            </Form.Item>
          )}
          {editingSso && <Typography.Paragraph>角色由公司账号的组决定。</Typography.Paragraph>}
          {dialog?.mode === 'edit' && (
            <Form.Item label="启用账号" name="is_active" valuePropName="checked">
              <Switch />
            </Form.Item>
          )}
          {dialog?.mode !== 'edit' && (
            <Form.Item label="新密码" name="password" rules={[{ required: true, min: 12, max: 128 }]}>
              <Input.Password autoComplete="new-password" />
            </Form.Item>
          )}
        </Form>
      </Modal>
    </Card>
  );
}
