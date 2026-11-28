import { useState, useEffect, useRef, useMemo } from 'react';
import {
  Modal,
  Form,
  Select,
  Input,
  Button,
  Space,
  message,
  Alert,
  Spin,
  Tag,
  Divider,
  Tooltip,
  AutoComplete,
  Switch,
  Typography,
} from 'antd';
import {
  SettingOutlined,
  CheckCircleOutlined,
  ExclamationCircleOutlined,
  ApiOutlined,
  EyeOutlined,
  LinkOutlined,
} from '@ant-design/icons';
import { getLLMStatus, configureLLM, testLLMConfig, getAvailableModels } from '../services/api';
import type {
  LLMStatusResponse,
  ModelInfo,
  ProviderPresetInfo,
} from '../types/invoice';

const { Text } = Typography;

interface LLMConfigModalProps {
  open: boolean;
  onClose: () => void;
  onConfigured?: () => void;
}

interface TestFeedback {
  success: boolean;
  message: string;
  responseTimeMs?: number;
}

function LLMConfigModal({ open, onClose, onConfigured }: LLMConfigModalProps) {
  const [loading, setLoading] = useState(true);
  const [testingConfig, setTestingConfig] = useState(false);
  const [configuring, setConfiguring] = useState(false);
  const [status, setStatus] = useState<LLMStatusResponse | null>(null);
  const [selectedProvider, setSelectedProvider] = useState<string>('');
  const [models, setModels] = useState<ModelInfo[]>([]);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [modelsSource, setModelsSource] = useState<'openrouter' | 'fallback'>('fallback');
  const [testFeedback, setTestFeedback] = useState<TestFeedback | null>(null);
  const modelsRequestSeqRef = useRef<number>(0);
  const testRequestSeqRef = useRef<number>(0);
  const [form] = Form.useForm();

  const presets: ProviderPresetInfo[] = useMemo(() => status?.presets || [], [status]);

  const recommendedPresets = useMemo(
    () => presets.filter((p) => p.recommended),
    [presets]
  );

  const selectedPreset = useMemo(
    () => presets.find((p) => p.id === selectedProvider) || null,
    [presets, selectedProvider]
  );

  const groupedSelectOptions = useMemo(() => {
    const groups: Array<{
      label: string;
      options: Array<{ label: string; value: string }>;
    }> = [];

    // Recommended group is ONLY rendered when at least one preset has recommended=true
    if (recommendedPresets.length > 0) {
      groups.push({
        label: '推荐',
        options: recommendedPresets.map((p) => ({ label: p.name, value: p.id })),
      });
    }

    const domestic = presets.filter((p) => !p.recommended && p.category === 'domestic');
    if (domestic.length > 0) {
      groups.push({
        label: '国内常用',
        options: domestic.map((p) => ({ label: p.name, value: p.id })),
      });
    }

    const global = presets.filter((p) => !p.recommended && p.category === 'global');
    if (global.length > 0) {
      groups.push({
        label: '海外服务',
        options: global.map((p) => ({ label: p.name, value: p.id })),
      });
    }

    const custom = presets.filter((p) => !p.recommended && p.category === 'custom');
    if (custom.length > 0) {
      groups.push({
        label: '自定义',
        options: custom.map((p) => ({ label: p.name, value: p.id })),
      });
    }

    return groups;
  }, [presets, recommendedPresets]);

  const enrichModelsAsync = async (providerId: string, presetModels: ModelInfo[]) => {
    const reqId = ++modelsRequestSeqRef.current;
    setModels(presetModels);
    setModelsSource('fallback');
    setModelsLoading(true);
    try {
      const response = await getAvailableModels(providerId, false);
      // Guard against stale async callbacks from an earlier request
      if (modelsRequestSeqRef.current !== reqId) {
        return;
      }
      if (response.models && response.models.length > 0) {
        setModels(response.models);
        setModelsSource(response.source);
      }
    } catch (error) {
      if (modelsRequestSeqRef.current === reqId) {
        setModels(presetModels);
        setModelsSource('fallback');
      }
      console.error('Failed to fetch models:', error);
    } finally {
      if (modelsRequestSeqRef.current === reqId) {
        setModelsLoading(false);
      }
    }
  };

  const applyPresetToForm = (providerId: string, statusData: LLMStatusResponse) => {
    testRequestSeqRef.current += 1;
    setTestingConfig(false);
    setSelectedProvider(providerId);
    setTestFeedback(null);

    const preset = (statusData.presets || []).find((p) => p.id === providerId);
    const savedProvider = statusData.available_providers.find((p) => p.name === providerId);
    const isActive = statusData.is_configured && statusData.active_provider === providerId;

    const nextModel = isActive
      ? (statusData.active_model ?? preset?.default_model ?? '')
      : savedProvider?.is_configured
        ? (savedProvider.model ?? preset?.default_model ?? '')
        : (preset?.default_model ?? '');

    const nextBaseUrl = isActive
      ? (statusData.active_base_url ?? preset?.base_url ?? '')
      : savedProvider?.is_configured
        ? (savedProvider.base_url ?? preset?.base_url ?? '')
        : (preset?.base_url ?? '');

    const matchedPresetModel = (preset?.models || []).find((m) => m.id === nextModel);
    const nextSupportsVision = isActive
      ? Boolean(statusData.supports_vision)
      : matchedPresetModel
        ? matchedPresetModel.vision
        : Boolean(preset?.supports_vision);

    // Unconditionally reset all form fields for the chosen provider (prevents model/base_url bleed)
    form.setFieldsValue({
      provider: providerId,
      model: nextModel,
      base_url: nextBaseUrl,
      supports_vision: nextSupportsVision,
      api_key: '',
      config_token: '',
    });

    const staticModels: ModelInfo[] = (preset?.models || []).map((m) => ({
      id: m.id,
      name: m.name,
      vision: m.vision,
    }));
    void enrichModelsAsync(providerId, staticModels);
  };

  const fetchStatus = async (preferredProvider?: string) => {
    setLoading(true);
    try {
      const data = await getLLMStatus();
      setStatus(data);
      const targetProvider =
        preferredProvider ||
        (data.is_configured && data.active_provider) ||
        data.presets?.[0]?.id ||
        'qwen';
      applyPresetToForm(targetProvider, data);
    } catch (error) {
      console.error('Failed to fetch LLM status:', error);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open) {
      modelsRequestSeqRef.current += 1;
      testRequestSeqRef.current += 1;
      setTestingConfig(false);
      setTestFeedback(null);
      form.resetFields();
      void fetchStatus();
    } else {
      modelsRequestSeqRef.current += 1;
      testRequestSeqRef.current += 1;
      setTestingConfig(false);
    }
  }, [open]);

  const handleProviderChange = (providerId: string) => {
    if (!status) return;
    applyPresetToForm(providerId, status);
  };

  const handleModelSelect = (modelId: string) => {
    const matched = models.find((m) => m.id === modelId);
    if (matched) {
      form.setFieldValue('supports_vision', matched.vision);
    }
  };

  const handleConfigure = async () => {
    try {
      const values = await form.validateFields();
      setConfiguring(true);

      const config = {
        provider: values.provider,
        api_key: values.api_key.trim(),
        model: values.model?.trim() || undefined,
        base_url: values.base_url?.trim() || undefined,
        supports_vision: Boolean(values.supports_vision),
      };

      const configToken = values.config_token?.trim();
      const result = await configureLLM(config, configToken || undefined);
      if (result.success) {
        message.success(result.message);
        await fetchStatus(result.provider || values.provider);
        onConfigured?.();
      }
    } catch (error: unknown) {
      if (error && typeof error === 'object' && 'response' in error) {
        const axiosError = error as { response?: { data?: { detail?: string } } };
        if (axiosError.response?.data?.detail) {
          message.error(axiosError.response.data.detail);
          return;
        }
      }
      if (error && typeof error === 'object' && 'errorFields' in error) {
        return;
      }
      message.error('配置失败');
    } finally {
      setConfiguring(false);
    }
  };

  const handleTestConfig = async () => {
    const values = form.getFieldsValue();
    if (!values.provider) {
      message.warning('请先选择模型服务商');
      return;
    }
    if (!values.api_key?.trim()) {
      message.warning('请先输入 API 密钥');
      return;
    }
    if (selectedPreset?.category === 'custom' && !values.base_url?.trim()) {
      message.warning('自定义服务请先填写 API 地址 (Base URL)');
      return;
    }

    const reqId = ++testRequestSeqRef.current;
    setTestingConfig(true);
    setTestFeedback(null);
    try {
      const configToken = values.config_token?.trim() || undefined;
      const result = await testLLMConfig(
        {
          provider: values.provider,
          api_key: values.api_key.trim(),
          model: values.model?.trim() || undefined,
          base_url: values.base_url?.trim() || undefined,
          supports_vision: Boolean(values.supports_vision),
        },
        configToken
      );
      if (testRequestSeqRef.current !== reqId) {
        return;
      }
      setTestFeedback({
        success: result.success,
        message: result.message,
        responseTimeMs: result.response_time_ms,
      });
      if (result.success) {
        message.success(
          result.response_time_ms != null
            ? `${result.message} (${result.response_time_ms}ms)`
            : result.message
        );
      } else {
        message.error(result.message);
      }
    } catch (error: unknown) {
      if (testRequestSeqRef.current !== reqId) {
        return;
      }
      let detail = '配置测试失败';
      if (error && typeof error === 'object' && 'response' in error) {
        const axiosError = error as { response?: { data?: { detail?: string } } };
        if (axiosError.response?.data?.detail) {
          detail = axiosError.response.data.detail;
        }
      }
      setTestFeedback({ success: false, message: detail });
      message.error(detail);
    } finally {
      if (testRequestSeqRef.current === reqId) {
        setTestingConfig(false);
      }
    }
  };

  const isCustomProvider = selectedPreset?.category === 'custom';

  return (
    <Modal
      title={
        <Space>
          <SettingOutlined />
          <span>模型服务配置</span>
        </Space>
      }
      open={open}
      onCancel={onClose}
      footer={null}
      width={640}
      destroyOnClose={false}
    >
      {loading ? (
        <div style={{ textAlign: 'center', padding: 40 }}>
          <Spin size="large" />
        </div>
      ) : (
        <>
          {/* Current Status Banner */}
          {status?.is_configured ? (
            <Alert
              message={
                <Space wrap>
                  <CheckCircleOutlined />
                  <span>当前使用: {status.active_provider_display}</span>
                  {status.active_model && <Tag color="blue">{status.active_model}</Tag>}
                  <Tag color={status.supports_vision ? 'green' : 'default'}>
                    {status.supports_vision ? '视觉看图：已开启' : '视觉看图：未开启'}
                  </Tag>
                </Space>
              }
              type="success"
              showIcon={false}
              style={{ marginBottom: 16 }}
            />
          ) : (
            <Alert
              message="未配置模型服务（当前为纯本地 OCR 模式）"
              description="模型服务为可选增强能力，可进行发票视觉识别与 OCR 双源比对。不配置也可正常使用纯本地 OCR。"
              type="warning"
              showIcon
              icon={<ExclamationCircleOutlined />}
              style={{ marginBottom: 16 }}
            />
          )}

          {/* Recommended Preset Card — ONLY rendered when recommended presets exist */}
          {recommendedPresets.length > 0 && (
            <div style={{ marginBottom: 16 }}>
              {recommendedPresets.map((preset) => (
                <Alert
                  key={preset.id}
                  type="info"
                  message={
                    <Space>
                      <Tag color="red">推荐</Tag>
                      <strong>{preset.name}</strong>
                      {preset.docs_url && (
                        <a href={preset.docs_url} target="_blank" rel="noopener noreferrer">
                          获取 Key <LinkOutlined />
                        </a>
                      )}
                    </Space>
                  }
                  description={preset.description}
                  style={{ marginBottom: 8 }}
                />
              ))}
            </div>
          )}

          {/* Configured Providers Summary */}
          {status && status.configured_providers.length > 0 && (
            <div style={{ marginBottom: 12 }}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                已保存密钥的服务商：
              </Text>
              <Space wrap size={[6, 6]} style={{ marginLeft: 8 }}>
                {status.available_providers
                  .filter((p) => p.is_configured)
                  .map((p) => (
                    <Tag
                      key={p.name}
                      color={status.active_provider === p.name ? 'blue' : 'success'}
                      style={{ cursor: 'pointer' }}
                      onClick={() => handleProviderChange(p.name)}
                    >
                      {p.display_name}
                      {p.model ? ` · ${p.model}` : ''}
                    </Tag>
                  ))}
              </Space>
            </div>
          )}

          <Divider style={{ margin: '12px 0 16px' }} />

          <Form
            form={form}
            layout="vertical"
            onValuesChange={() => {
              testRequestSeqRef.current += 1;
              setTestingConfig(false);
              setTestFeedback(null);
            }}
          >
            <Form.Item
              name="provider"
              label="选择模型服务商"
              rules={[{ required: true, message: '请选择模型服务商' }]}
              extra={selectedPreset?.description || undefined}
            >
              <Select
                placeholder="选择模型服务商"
                onChange={handleProviderChange}
                options={groupedSelectOptions}
                virtual={false}
                listHeight={460}
                data-testid="provider-select"
              />
            </Form.Item>

            <Form.Item
              name="api_key"
              label={
                <Space>
                  <span>API 密钥</span>
                  {selectedPreset?.docs_url && (
                    <a
                      href={selectedPreset.docs_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      style={{ fontSize: 12 }}
                    >
                      获取 Key <LinkOutlined />
                    </a>
                  )}
                </Space>
              }
              rules={[{ required: true, message: '请输入 API 密钥' }]}
            >
              <Input.Password
                placeholder="输入 API 密钥（如 sk-...）"
                prefix={<ApiOutlined />}
                data-testid="api-key-input"
              />
            </Form.Item>

            <Form.Item
              name="base_url"
              label={isCustomProvider ? 'API 地址 (Base URL)' : 'API 地址 (Base URL，可选覆盖)'}
              tooltip="OpenAI 兼容接口通常以 /v1 结尾；代理或聚合网关请填写完整地址"
              rules={
                isCustomProvider
                  ? [{ required: true, message: '请填写自定义 API Base URL' }]
                  : undefined
              }
            >
              <Input
                placeholder={selectedPreset?.base_url || '例如: https://api.example.com/v1'}
                data-testid="base-url-input"
              />
            </Form.Item>

            <Form.Item
              name="model"
              label={
                <Space>
                  <span>模型名称</span>
                  {modelsSource === 'openrouter' && (
                    <Tag color="blue" style={{ fontSize: 11 }}>
                      实时目录
                    </Tag>
                  )}
                </Space>
              }
              rules={
                isCustomProvider
                  ? [{ required: true, message: '请填写模型 ID（如 vendor/vision-pro）' }]
                  : undefined
              }
            >
              <AutoComplete
                placeholder={
                  modelsLoading
                    ? '加载模型列表...'
                    : isCustomProvider
                      ? '输入模型 ID，例如 vendor/vision-pro'
                      : '选择或输入模型名称'
                }
                allowClear
                onSelect={handleModelSelect}
                options={models.map((m) => ({
                  label: (
                    <Space>
                      <span>{m.name || m.id}</span>
                      {m.vision && (
                        <Tooltip title="支持视觉看图识别">
                          <EyeOutlined style={{ color: '#1677ff' }} />
                        </Tooltip>
                      )}
                    </Space>
                  ),
                  value: m.id,
                }))}
                filterOption={(input, option) =>
                  (option?.value as string)?.toLowerCase().includes(input.toLowerCase())
                }
                data-testid="model-input"
              />
            </Form.Item>

            <Form.Item
              name="supports_vision"
              label="启用视觉看图识别（Vision）"
              valuePropName="checked"
              extra="开启后直接将发票图像交由模型视觉解析并与 OCR 双源比对；纯文本模型（如 DeepSeek）建议关闭，多模态模型或聚合网关自定义模型（如 vendor/model）请按需开启。"
            >
              <Switch
                checkedChildren="开启看图"
                unCheckedChildren="仅文本/关闭"
                data-testid="supports-vision-switch"
              />
            </Form.Item>

            <Form.Item
              name="config_token"
              label="管理员令牌 (可选)"
              tooltip="如后端设置了 LLM_CONFIG_TOKEN，请在此输入"
            >
              <Input.Password placeholder="如未设置管理员令牌可留空" />
            </Form.Item>

            {testFeedback && (
              <Alert
                type={testFeedback.success ? 'success' : 'error'}
                showIcon
                style={{ marginBottom: 16 }}
                message={
                  testFeedback.responseTimeMs != null
                    ? `${testFeedback.message} (${testFeedback.responseTimeMs}ms)`
                    : testFeedback.message
                }
              />
            )}

            <Form.Item style={{ marginBottom: 0, marginTop: 20 }}>
              <Space style={{ width: '100%', justifyContent: 'flex-end' }}>
                <Button onClick={onClose}>取消</Button>
                <Button
                  onClick={handleTestConfig}
                  loading={testingConfig}
                  data-testid="test-config-btn"
                >
                  测试连通性
                </Button>
                <Button
                  type="primary"
                  onClick={handleConfigure}
                  loading={configuring}
                  data-testid="save-config-btn"
                >
                  保存配置
                </Button>
              </Space>
            </Form.Item>
          </Form>
        </>
      )}
    </Modal>
  );
}

export default LLMConfigModal;
