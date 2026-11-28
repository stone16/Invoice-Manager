import { useState, useMemo, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Card,
  Steps,
  Button,
  Space,
  Form,
  Input,
  AutoComplete,
  Switch,
  Tag,
  Alert,
  Result,
  Typography,
  message,
} from 'antd';
import {
  ApiOutlined,
  CheckCircleOutlined,
  EyeOutlined,
  LinkOutlined,
  RocketOutlined,
  UploadOutlined,
  ArrowLeftOutlined,
} from '@ant-design/icons';
import { configureLLM, testLLMConfig } from '../services/api';
import type { ProviderPresetInfo } from '../types/invoice';

const { Text, Title } = Typography;

interface OnboardingGuideProps {
  presets: ProviderPresetInfo[];
  onConfigured: () => Promise<void> | void;
  onSkipOcrOnly: () => void;
  onFinish: () => void;
}

interface OnboardingTestFeedback {
  success: boolean;
  message: string;
  responseTimeMs?: number;
}

export default function OnboardingGuide({
  presets,
  onConfigured,
  onSkipOcrOnly,
  onFinish,
}: OnboardingGuideProps) {
  const navigate = useNavigate();
  const [step, setStep] = useState(0);
  const [selectedPresetId, setSelectedPresetId] = useState<string>(
    presets[0]?.id || 'qwen'
  );
  const [submitting, setSubmitting] = useState(false);
  const [savingDirect, setSavingDirect] = useState(false);
  const [testFeedback, setTestFeedback] = useState<OnboardingTestFeedback | null>(null);
  const [savedSummary, setSavedSummary] = useState<{
    providerName: string;
    model: string;
    supportsVision: boolean;
  } | null>(null);
  const actionSeqRef = useRef<number>(0);
  const [form] = Form.useForm();

  const recommendedPresets = useMemo(
    () => presets.filter((p) => p.recommended),
    [presets]
  );
  const domesticPresets = useMemo(
    () => presets.filter((p) => !p.recommended && p.category === 'domestic'),
    [presets]
  );
  const globalAndCustomPresets = useMemo(
    () =>
      presets.filter(
        (p) => !p.recommended && (p.category === 'global' || p.category === 'custom')
      ),
    [presets]
  );

  const selectedPreset = useMemo(
    () => presets.find((p) => p.id === selectedPresetId) || presets[0] || null,
    [presets, selectedPresetId]
  );

  const goToStepOne = () => {
    if (submitting || savingDirect) return;
    actionSeqRef.current += 1;
    setTestFeedback(null);
    setStep(0);
  };

  const goToStepTwo = (presetId: string) => {
    const preset = presets.find((p) => p.id === presetId);
    actionSeqRef.current += 1;
    setSelectedPresetId(presetId);
    setTestFeedback(null);
    form.setFieldsValue({
      api_key: '',
      base_url: preset?.base_url || '',
      model: preset?.default_model || '',
      supports_vision: Boolean(preset?.supports_vision),
      config_token: '',
    });
    setStep(1);
  };

  const handleModelSelect = (modelId: string) => {
    const matched = selectedPreset?.models.find((m) => m.id === modelId);
    if (matched) {
      form.setFieldValue('supports_vision', matched.vision);
    }
  };

  const handleTestAndSave = async () => {
    if (!selectedPreset || submitting || savingDirect) return;
    const seq = ++actionSeqRef.current;
    try {
      const values = await form.validateFields();
      if (actionSeqRef.current !== seq) return;
      setSubmitting(true);
      setTestFeedback(null);

      const payload = {
        provider: selectedPreset.id,
        api_key: values.api_key.trim(),
        base_url: values.base_url?.trim() || undefined,
        model: values.model?.trim() || undefined,
        supports_vision: Boolean(values.supports_vision),
      };
      const configToken = values.config_token?.trim() || undefined;

      const testResult = await testLLMConfig(payload, configToken);
      if (actionSeqRef.current !== seq) return;
      setTestFeedback({
        success: testResult.success,
        message: testResult.message,
        responseTimeMs: testResult.response_time_ms,
      });

      if (!testResult.success) {
        message.error(testResult.message);
        return;
      }

      const saveResult = await configureLLM(payload, configToken);
      if (actionSeqRef.current !== seq) return;
      if (saveResult.success) {
        message.success(saveResult.message);
        setSavedSummary({
          providerName: selectedPreset.name,
          model: payload.model || selectedPreset.default_model || '-',
          supportsVision: payload.supports_vision,
        });
        await onConfigured();
        if (actionSeqRef.current !== seq) return;
        setStep(2);
      }
    } catch (error: unknown) {
      if (actionSeqRef.current !== seq) return;
      if (error && typeof error === 'object' && 'errorFields' in error) {
        return;
      }
      let detail = '测试或保存配置失败';
      if (error && typeof error === 'object' && 'response' in error) {
        const axiosError = error as { response?: { data?: { detail?: string } } };
        if (axiosError.response?.data?.detail) {
          detail = axiosError.response.data.detail;
        }
      }
      setTestFeedback({ success: false, message: detail });
      message.error(detail);
    } finally {
      if (actionSeqRef.current === seq) {
        setSubmitting(false);
      }
    }
  };

  const handleSaveWithoutTest = async () => {
    if (!selectedPreset || submitting || savingDirect) return;
    const seq = ++actionSeqRef.current;
    try {
      const values = await form.validateFields();
      if (actionSeqRef.current !== seq) return;
      setSavingDirect(true);
      const payload = {
        provider: selectedPreset.id,
        api_key: values.api_key.trim(),
        base_url: values.base_url?.trim() || undefined,
        model: values.model?.trim() || undefined,
        supports_vision: Boolean(values.supports_vision),
      };
      const configToken = values.config_token?.trim() || undefined;
      const saveResult = await configureLLM(payload, configToken);
      if (actionSeqRef.current !== seq) return;
      if (saveResult.success) {
        message.success(saveResult.message);
        setSavedSummary({
          providerName: selectedPreset.name,
          model: payload.model || selectedPreset.default_model || '-',
          supportsVision: payload.supports_vision,
        });
        await onConfigured();
        if (actionSeqRef.current !== seq) return;
        setStep(2);
      }
    } catch (error: unknown) {
      if (actionSeqRef.current !== seq) return;
      if (error && typeof error === 'object' && 'errorFields' in error) {
        return;
      }
      if (error && typeof error === 'object' && 'response' in error) {
        const axiosError = error as { response?: { data?: { detail?: string } } };
        if (axiosError.response?.data?.detail) {
          message.error(axiosError.response.data.detail);
          return;
        }
      }
      message.error('保存配置失败');
    } finally {
      if (actionSeqRef.current === seq) {
        setSavingDirect(false);
      }
    }
  };

  const renderPresetGrid = (items: ProviderPresetInfo[]) => (
    <div
      style={{
        display: 'grid',
        gridTemplateColumns: 'repeat(auto-fill, minmax(260px, 1fr))',
        gap: 10,
      }}
    >
      {items.map((preset) => {
        const isSelected = preset.id === selectedPresetId;
        return (
          <button
            key={preset.id}
            type="button"
            onClick={() => setSelectedPresetId(preset.id)}
            style={{
              textAlign: 'left',
              padding: '10px 12px',
              borderRadius: 6,
              border: isSelected
                ? '1.5px solid var(--red-primary)'
                : '1px solid var(--border)',
              background: isSelected ? '#FFF5F5' : 'var(--background)',
              cursor: 'pointer',
              transition: 'all 150ms ease',
            }}
          >
            <div
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 6,
                marginBottom: 4,
              }}
            >
              <strong style={{ fontSize: 13, color: 'var(--foreground)' }}>
                {preset.name}
              </strong>
              {preset.supports_vision && (
                <Tag color="blue" style={{ margin: 0, fontSize: 11 }}>
                  看图
                </Tag>
              )}
            </div>
            <div style={{ fontSize: 12, color: 'var(--muted-foreground)', lineHeight: 1.4 }}>
              {preset.default_model || '自定义端点 / 模型'}
            </div>
          </button>
        );
      })}
    </div>
  );

  const isCustom = selectedPreset?.category === 'custom';

  return (
    <Card
      data-testid="onboarding-guide"
      style={{
        marginBottom: 24,
        border: '1px solid var(--border)',
        borderRadius: 8,
        boxShadow: 'var(--shadow-sm)',
      }}
      styles={{ body: { padding: '20px 24px' } }}
    >
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          gap: 12,
          marginBottom: 16,
        }}
      >
        <Space align="center">
          <RocketOutlined style={{ color: 'var(--red-primary)', fontSize: 18 }} />
          <div>
            <Title level={5} style={{ margin: 0 }}>
              欢迎使用发票管理系统 · 3 步快速开始
            </Title>
            <Text type="secondary" style={{ fontSize: 13 }}>
              配置视觉大模型可与本地 OCR 双源交叉核对，也可直接跳过先用纯本地 OCR
            </Text>
          </div>
        </Space>

        {step !== 2 && (
          <Button
            onClick={onSkipOcrOnly}
            disabled={submitting || savingDirect}
            data-testid="skip-ocr-only-btn"
          >
            暂不配置，先只用纯本地 OCR
          </Button>
        )}
      </div>

      <Steps
        current={step}
        size="small"
        style={{ marginBottom: 20 }}
        items={[
          { title: '选择模型服务' },
          { title: '填入密钥并测试' },
          { title: '开始上传发票' },
        ]}
      />

      {/* Step 1: Choose Provider */}
      {step === 0 && (
        <div>
          {recommendedPresets.length > 0 && (
            <div style={{ marginBottom: 14 }}>
              <Text strong style={{ display: 'block', marginBottom: 8, fontSize: 13 }}>
                推荐服务
              </Text>
              {renderPresetGrid(recommendedPresets)}
            </div>
          )}

          {domesticPresets.length > 0 && (
            <div style={{ marginBottom: 14 }}>
              <Text strong style={{ display: 'block', marginBottom: 8, fontSize: 13 }}>
                国内常用（无需代理）
              </Text>
              {renderPresetGrid(domesticPresets)}
            </div>
          )}

          {globalAndCustomPresets.length > 0 && (
            <div style={{ marginBottom: 16 }}>
              <Text strong style={{ display: 'block', marginBottom: 8, fontSize: 13 }}>
                海外服务与自定义聚合端点
              </Text>
              {renderPresetGrid(globalAndCustomPresets)}
            </div>
          )}

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
            <Button
              type="primary"
              onClick={() => goToStepTwo(selectedPresetId)}
              data-testid="onboarding-next-btn"
            >
              下一步：配置 {selectedPreset?.name || '模型服务'}
            </Button>
          </div>
        </div>
      )}

      {/* Step 2: Fill API Key, Test & Save */}
      {step === 1 && selectedPreset && (
        <div>
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              marginBottom: 14,
              padding: '8px 12px',
              background: 'var(--surface)',
              borderRadius: 6,
            }}
          >
            <Space>
              <Button
                type="link"
                size="small"
                icon={<ArrowLeftOutlined />}
                onClick={goToStepOne}
                disabled={submitting || savingDirect}
                style={{ padding: 0 }}
              >
                返回重选
              </Button>
              <Text strong>{selectedPreset.name}</Text>
              {selectedPreset.docs_url && (
                <a
                  href={selectedPreset.docs_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  style={{ fontSize: 12 }}
                >
                  获取 API Key <LinkOutlined />
                </a>
              )}
            </Space>
            <Tag color={selectedPreset.supports_vision ? 'blue' : 'default'}>
              {selectedPreset.supports_vision ? '默认支持看图' : '默认纯文本'}
            </Tag>
          </div>

          <Form form={form} layout="vertical">
            <Form.Item
              name="api_key"
              label="API 密钥"
              rules={[{ required: true, message: '请输入 API 密钥' }]}
            >
              <Input.Password
                placeholder="粘贴你的 API Key（如 sk-...）"
                prefix={<ApiOutlined />}
              />
            </Form.Item>

            <div
              style={{
                display: 'grid',
                gridTemplateColumns: 'repeat(auto-fit, minmax(240px, 1fr))',
                gap: 12,
              }}
            >
              <Form.Item
                name="base_url"
                label={isCustom ? 'API 地址 (Base URL)' : 'API 地址 (可按需修改)'}
                rules={
                  isCustom
                    ? [{ required: true, message: '请填写 API Base URL' }]
                    : undefined
                }
              >
                <Input placeholder={selectedPreset.base_url || 'https://api.example.com/v1'} />
              </Form.Item>

              <Form.Item
                name="model"
                label="模型名称"
                rules={
                  isCustom
                    ? [{ required: true, message: '请填写模型 ID' }]
                    : undefined
                }
              >
                <AutoComplete
                  placeholder={selectedPreset.default_model || '例如 vendor/vision-pro'}
                  onSelect={handleModelSelect}
                  options={selectedPreset.models.map((m) => ({
                    label: (
                      <Space>
                        <span>{m.name}</span>
                        {m.vision && <EyeOutlined style={{ color: '#1677ff' }} />}
                      </Space>
                    ),
                    value: m.id,
                  }))}
                />
              </Form.Item>
            </div>

            <Form.Item
              name="supports_vision"
              label="启用视觉看图识别（Vision）"
              valuePropName="checked"
              style={{ marginBottom: 12 }}
            >
              <Switch checkedChildren="开启看图" unCheckedChildren="关闭" />
            </Form.Item>

            <Form.Item
              name="config_token"
              label="管理员令牌 (可选)"
              tooltip="如后端设置了 LLM_CONFIG_TOKEN，请在此输入"
              style={{ marginBottom: 12 }}
            >
              <Input.Password
                placeholder="如未设置管理员令牌可留空"
                data-testid="onboarding-config-token-input"
              />
            </Form.Item>

            {testFeedback && (
              <Alert
                type={testFeedback.success ? 'success' : 'error'}
                showIcon
                style={{ marginBottom: 14 }}
                message={
                  testFeedback.responseTimeMs != null
                    ? `${testFeedback.message} (${testFeedback.responseTimeMs}ms)`
                    : testFeedback.message
                }
              />
            )}

            <div style={{ display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8 }}>
              <Button onClick={goToStepOne} disabled={submitting || savingDirect}>
                上一步
              </Button>
              <Space>
                <Button
                  onClick={handleSaveWithoutTest}
                  loading={savingDirect}
                  disabled={submitting}
                >
                  跳过测试直接保存
                </Button>
                <Button
                  type="primary"
                  onClick={handleTestAndSave}
                  loading={submitting}
                  disabled={savingDirect}
                  data-testid="onboarding-test-save-btn"
                >
                  测试并保存
                </Button>
              </Space>
            </div>
          </Form>
        </div>
      )}

      {/* Step 3: Done */}
      {step === 2 && (
        <Result
          status="success"
          icon={<CheckCircleOutlined style={{ color: 'var(--success)' }} />}
          title="模型服务已就绪"
          subTitle={
            savedSummary
              ? `已启用 ${savedSummary.providerName}（模型：${savedSummary.model}，视觉看图：${savedSummary.supportsVision ? '已开启' : '未开启'}）`
              : '现在可以上传发票体验 OCR + LLM 双源比对'
          }
          style={{ padding: '12px 0' }}
          extra={[
            <Button
              key="upload"
              type="primary"
              icon={<UploadOutlined />}
              onClick={() => {
                onFinish();
                navigate('/upload');
              }}
            >
              前往上传发票
            </Button>,
            <Button key="close" onClick={onFinish}>
              留在发票列表
            </Button>,
          ]}
        />
      )}
    </Card>
  );
}
