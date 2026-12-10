import { useState } from 'react';
import { Alert, Button, Card, Form, Input, Typography } from 'antd';
import { extractApiErrorMessage, login } from '../services/api';
import type { SessionUser } from '../services/api';

export default function LoginPage({ oidc, oidcFailed, onLogin }: {
  oidc: boolean; oidcFailed: boolean; onLogin: (user: SessionUser) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(oidcFailed ? '公司账号登录失败，请重试或联系管理员。' : '');

  async function submit(values: { username: string; password: string }) {
    setBusy(true);
    setError('');
    try {
      onLogin(await login(values));
    } catch (cause) {
      setError(extractApiErrorMessage(cause, '登录失败，请重试'));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main style={{ minHeight: '100dvh', display: 'grid', placeItems: 'center', padding: 24 }}>
      <Card style={{ width: 'min(100%, 400px)' }}>
        <Typography.Title level={2}>登录发票管理系统</Typography.Title>
        <Typography.Paragraph>使用部署管理员提供的账号打开共享账本。</Typography.Paragraph>
        {error && <Alert type="error" message={error} showIcon />}
        <Form layout="vertical" onFinish={submit} disabled={busy}>
          <Form.Item label="用户名" name="username" rules={[{ required: true }]}>
            <Input autoComplete="username" autoFocus maxLength={64} />
          </Form.Item>
          <Form.Item label="密码" name="password" rules={[{ required: true }]}>
            <Input.Password autoComplete="current-password" maxLength={128} />
          </Form.Item>
          <Button type="primary" htmlType="submit" loading={busy} block>登录</Button>
        </Form>
        {oidc && <Button href="/api/auth/oidc/login" disabled={busy} style={{ marginTop: 12 }} block>
          用公司账号登录
        </Button>}
      </Card>
    </main>
  );
}
