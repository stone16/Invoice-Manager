import { useState } from 'react';
import { Button, Dropdown, Form, Input, Modal, message } from 'antd';
import { Link } from 'react-router-dom';
import { changePassword, extractApiErrorMessage, logout } from '../services/api';
import { roleLabels, useAuth } from '../services/auth';

export default function AccountMenu() {
  const { user } = useAuth();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [form] = Form.useForm<{ current_password: string; new_password: string }>();

  if (!user) return null;

  async function signOut() {
    try {
      await logout();
      window.location.replace('/login');
    } catch (cause) {
      message.error(extractApiErrorMessage(cause, '登出失败，请重试'));
    }
  }

  async function submit(values: { current_password: string; new_password: string }) {
    setBusy(true);
    try {
      await changePassword(values);
      form.resetFields();
      setOpen(false);
      message.success('密码已修改，其他会话已登出');
    } catch (cause) {
      message.error(extractApiErrorMessage(cause, '无法修改密码'));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <Dropdown trigger={['click']} menu={{ items: [
        ...(user.role === 'admin' ? [
          { key: 'history', label: <Link to="/history">历史导入</Link> },
          { key: 'users', label: <Link to="/users">用户管理</Link> }] : []),
        ...(user.username !== null ? [{ key: 'password', label: '修改密码', onClick: () => setOpen(true) }] : []),
        { key: 'logout', label: '登出', onClick: () => void signOut() },
      ] }}>
        <Button>{user.username ?? '公司账号'} · {roleLabels[user.role]}</Button>
      </Dropdown>
      <Modal
        title="修改密码"
        open={open}
        okText="保存"
        cancelText="取消"
        confirmLoading={busy}
        onCancel={() => { if (!busy) { form.resetFields(); setOpen(false); } }}
        onOk={() => form.submit()}
      >
        <Form form={form} layout="vertical" onFinish={submit} disabled={busy}>
          <Form.Item label="当前密码" name="current_password" rules={[{ required: true }]}>
            <Input.Password autoComplete="current-password" maxLength={128} />
          </Form.Item>
          <Form.Item label="新密码" name="new_password" rules={[{ required: true, min: 12, max: 128 }]}>
            <Input.Password autoComplete="new-password" />
          </Form.Item>
        </Form>
      </Modal>
    </>
  );
}
