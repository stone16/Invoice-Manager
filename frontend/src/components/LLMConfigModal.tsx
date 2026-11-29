import { useState, useEffect, useMemo, useRef } from 'react';
import { Spin, Switch, message } from 'antd';
import {
  getLLMStatus,
  configureLLM,
  disableLLM,
  testLLMConfig,
} from '../services/api';
import type {
  LLMStatusResponse,
  ProviderPresetInfo,
} from '../types/invoice';
import styles from './LLMConfigModal.module.css';

interface LLMConfigModalProps {
  open: boolean;
  onClose: () => void;
  onConfigured?: () => Promise<void> | void;
}

interface TestFeedback {
  state: 'idle' | 'testing' | 'success' | 'error';
  message: string;
  responseTimeMs?: number;
}

const OFFLINE_ID = 'ocr_only';

export default function LLMConfigModal({
  open,
  onClose,
  onConfigured,
}: LLMConfigModalProps) {
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState<LLMStatusResponse | null>(null);

  const [selectedProvider, setSelectedProvider] = useState<string>(OFFLINE_ID);
  const [apiKey, setApiKey] = useState('');
  const [model, setModel] = useState('');
  const [baseUrl, setBaseUrl] = useState('');
  const [supportsVision, setSupportsVision] = useState(true);
  const [configToken, setConfigToken] = useState('');
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [testFeedback, setTestFeedback] = useState<TestFeedback>({
    state: 'idle',
    message: '配置更改仅在点击「保存并启用」后生效',
  });

  const testSeqRef = useRef(0);

  const presets: ProviderPresetInfo[] = useMemo(() => status?.presets || [], [status]);
  const recommendedPresets = useMemo(
    () => presets.filter((p) => p.recommended),
    [presets]
  );
  const domesticPresets = useMemo(
    () => presets.filter((p) => !p.recommended && p.category === 'domestic'),
    [presets]
  );
  const intlPresets = useMemo(
    () =>
      presets.filter(
        (p) => !p.recommended && (p.category === 'global' || p.category === 'custom')
      ),
    [presets]
  );

  const selectedPreset = useMemo(
    () => presets.find((p) => p.id === selectedProvider) || null,
    [presets, selectedProvider]
  );

  const applyProviderSelection = (providerId: string, statusData: LLMStatusResponse) => {
    testSeqRef.current += 1;
    setSelectedProvider(providerId);
    setApiKey('');
    setConfigToken('');
    setTestFeedback({
      state: 'idle',
      message: '各服务商模型与密钥状态完全隔离',
    });

    if (providerId === OFFLINE_ID) {
      setModel('');
      setBaseUrl('');
      setSupportsVision(false);
      setShowAdvanced(false);
      return;
    }

    const preset = (statusData.presets || []).find((p) => p.id === providerId);
    const saved = statusData.available_providers.find((p) => p.name === providerId);
    const isActive = statusData.is_configured && statusData.active_provider === providerId;

    const nextModel = isActive
      ? (statusData.active_model ?? preset?.default_model ?? '')
      : saved?.is_configured
        ? (saved.model ?? preset?.default_model ?? '')
        : (preset?.default_model ?? '');

    const nextBase = isActive
      ? (statusData.active_base_url ?? preset?.base_url ?? '')
      : saved?.is_configured
        ? (saved.base_url ?? preset?.base_url ?? '')
        : (preset?.base_url ?? '');

    const matchedModel = (preset?.models || []).find((m) => m.id === nextModel);
    const nextVision = isActive
      ? Boolean(statusData.supports_vision)
      : matchedModel
        ? matchedModel.vision
        : Boolean(preset?.supports_vision);

    setModel(nextModel);
    setBaseUrl(nextBase);
    setSupportsVision(nextVision);
    setShowAdvanced(preset?.category === 'custom');
  };

  const fetchStatus = async (preferredProvider?: string) => {
    setLoading(true);
    try {
      const data = await getLLMStatus();
      setStatus(data);
      const target =
        preferredProvider ||
        (data.is_configured && data.active_provider ? data.active_provider : OFFLINE_ID);
      applyProviderSelection(target, data);
    } catch (error) {
      console.error('Failed to fetch LLM status:', error);
      message.error('加载引擎配置状态失败');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open) {
      void fetchStatus();
    } else {
      testSeqRef.current += 1;
    }
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  const handleSelectCard = (providerId: string) => {
    if (!status) return;
    applyProviderSelection(providerId, status);
  };

  const handlePickModelChip = (modelId: string, isVision: boolean) => {
    setModel(modelId);
    setSupportsVision(isVision);
    setTestFeedback({ state: 'idle', message: '已切换推荐模型，点击「测试连接」验证' });
  };

  const isSelectedConfigured = Boolean(
    selectedProvider !== OFFLINE_ID && status?.configured_providers.includes(selectedProvider)
  );

  const handleTestConnection = async () => {
    if (selectedProvider === OFFLINE_ID) return;
    const trimmedKey = apiKey.trim();
    if (!trimmedKey && !isSelectedConfigured) {
      setTestFeedback({ state: 'error', message: '请先输入 API 密钥' });
      return;
    }
    if (selectedPreset?.category === 'custom' && !baseUrl.trim()) {
      setTestFeedback({ state: 'error', message: '自定义服务请先填写 API 地址 (Base URL)' });
      return;
    }

    const seq = ++testSeqRef.current;
    setTestFeedback({ state: 'testing', message: '正在测试模型连通性...' });
    try {
      const res = await testLLMConfig(
        {
          provider: selectedProvider,
          api_key: trimmedKey,
          model: model.trim() || undefined,
          base_url: baseUrl.trim() || undefined,
          supports_vision: supportsVision,
        },
        configToken.trim() || undefined
      );
      if (testSeqRef.current !== seq) return;
      setTestFeedback({
        state: res.success ? 'success' : 'error',
        message: res.message,
        responseTimeMs: res.response_time_ms,
      });
    } catch (error: unknown) {
      if (testSeqRef.current !== seq) return;
      let detail = '连接测试失败';
      if (error && typeof error === 'object' && 'response' in error) {
        const ax = error as { response?: { data?: { detail?: string } } };
        if (ax.response?.data?.detail) detail = ax.response.data.detail;
      }
      setTestFeedback({ state: 'error', message: detail });
    }
  };

  const handleSave = async () => {
    setSaving(true);
    try {
      if (selectedProvider === OFFLINE_ID) {
        const res = await disableLLM(configToken.trim() || undefined);
        message.success(res.message);
        await onConfigured?.();
        onClose();
        return;
      }

      const trimmedKey = apiKey.trim();
      if (!trimmedKey && !isSelectedConfigured) {
        setTestFeedback({ state: 'error', message: '保存前请输入 API 密钥' });
        setSaving(false);
        return;
      }
      if (selectedPreset?.category === 'custom' && !baseUrl.trim()) {
        setTestFeedback({ state: 'error', message: '自定义服务必须填写 API Base URL' });
        setSaving(false);
        return;
      }
      if (selectedPreset?.category === 'custom' && !model.trim()) {
        setTestFeedback({ state: 'error', message: '自定义服务必须填写模型 ID' });
        setSaving(false);
        return;
      }

      const res = await configureLLM(
        {
          provider: selectedProvider,
          api_key: trimmedKey,
          model: model.trim() || undefined,
          base_url: baseUrl.trim() || undefined,
          supports_vision: supportsVision,
        },
        configToken.trim() || undefined
      );
      if (res.success) {
        message.success(res.message);
        await onConfigured?.();
        onClose();
      }
    } catch (error: unknown) {
      let detail = '保存配置失败';
      if (error && typeof error === 'object' && 'response' in error) {
        const ax = error as { response?: { data?: { detail?: string } } };
        if (ax.response?.data?.detail) detail = ax.response.data.detail;
      }
      setTestFeedback({ state: 'error', message: detail });
      message.error(detail);
    } finally {
      setSaving(false);
    }
  };

  if (!open) return null;

  const activeProviderId = status?.is_configured ? status.active_provider : OFFLINE_ID;

  const renderProviderCard = (p: ProviderPresetInfo) => {
    const isSelected = p.id === selectedProvider;
    const isActive = p.id === activeProviderId;
    const isConfigured = Boolean(status?.configured_providers.includes(p.id));
    return (
      <button
        key={p.id}
        type="button"
        className={`${styles.providerCard} ${isSelected ? styles.providerCardSelected : ''}`}
        onClick={() => handleSelectCard(p.id)}
        data-testid={`provider-card-${p.id}`}
      >
        <div className={styles.providerCardTop}>
          <span className={styles.providerName}>{p.name}</span>
          <div className={styles.cardBadges}>
            {isActive && <span className={`${styles.miniTag} ${styles.miniTagActive}`}>使用中</span>}
            {!isActive && isConfigured && (
              <span className={`${styles.miniTag} ${styles.miniTagSaved}`}>
                <span className={styles.savedDot} />
                已配置
              </span>
            )}
            {p.supports_vision && (
              <span className={`${styles.miniTag} ${styles.miniTagVision}`}>视觉</span>
            )}
          </div>
        </div>
        <div className={styles.providerDesc} title={p.description || p.default_model}>
          {p.description || p.default_model || '自定义端点与模型'}
        </div>
      </button>
    );
  };

  return (
    <div
      className={styles.backdrop}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      data-testid="settings-modal-backdrop"
    >
      <div
        className={styles.modal}
        role="dialog"
        aria-modal="true"
        aria-label="识别引擎与模型配置"
        data-testid="settings-modal"
      >
        {/* Fixed Header */}
        <div className={styles.header}>
          <div>
            <div className={styles.headerTitle}>识别引擎与模型配置</div>
            <div className={styles.headerSub}>
              内置免费本地 OCR；接入 LLM 后自动交叉校验抬头、税额与明细差异
            </div>
          </div>
          <button
            type="button"
            className={styles.closeBtn}
            onClick={onClose}
            aria-label="关闭设置弹窗"
          >
            ✕
          </button>
        </div>

        {/* Scrollable Body (never clips Footer) */}
        <div className={styles.body} data-testid="settings-modal-body">
          {loading ? (
            <div className={styles.loadingWrap}>
              <Spin size="large" />
            </div>
          ) : (
            <>
              {/* Recommended group — strictly hidden when recommendedPresets.length === 0 */}
              {recommendedPresets.length > 0 && (
                <div>
                  <div className={styles.groupTitle}>
                    <span>推荐通道</span>
                  </div>
                  <div className={styles.providerGrid}>
                    {recommendedPresets.map(renderProviderCard)}
                  </div>
                </div>
              )}

              {/* Domestic Providers */}
              <div>
                <div className={styles.groupTitle}>
                  <span>国内直连常用</span>
                  <span className={styles.groupMeta}>低延迟 · 人民币结算</span>
                </div>
                <div className={styles.providerGrid}>
                  {domesticPresets.map(renderProviderCard)}
                </div>
              </div>

              {/* International & OpenAI-Compatible */}
              <div>
                <div className={styles.groupTitle}>
                  <span>海外与 OpenAI 兼容聚合</span>
                  <span className={styles.groupMeta}>兼容 Ollama / 自定义网关</span>
                </div>
                <div className={styles.providerGrid}>
                  {intlPresets.map(renderProviderCard)}
                </div>
              </div>

              {/* Zero-cost Local Offline OCR Card */}
              <div>
                <div className={styles.groupTitle}>
                  <span>零成本离线方案</span>
                </div>
                <button
                  type="button"
                  className={`${styles.providerCard} ${styles.offlineCard} ${
                    selectedProvider === OFFLINE_ID ? styles.providerCardSelected : ''
                  }`}
                  onClick={() => handleSelectCard(OFFLINE_ID)}
                  data-testid="provider-card-ocr_only"
                >
                  <div className={styles.providerCardTop}>
                    <span className={styles.providerName}>纯本地 OCR 模式（免费离线）</span>
                    <div className={styles.cardBadges}>
                      {activeProviderId === OFFLINE_ID && (
                        <span className={`${styles.miniTag} ${styles.miniTagActive}`}>使用中</span>
                      )}
                      <span className={`${styles.miniTag} ${styles.miniTagFree}`}>免费</span>
                    </div>
                  </div>
                  <div className={styles.providerDesc}>
                    零外网传输、零 API Key，PDF 矢量文本层 + 本地 OCR 直接提取，适合 NAS 完全离线运行
                  </div>
                </button>
              </div>

              {/* Active Configuration Panel */}
              <div className={styles.configPanel} data-testid="provider-config-panel">
                {selectedProvider === OFFLINE_ID ? (
                  <div className={styles.offlineInfo}>
                    <div className={styles.offlineTitle}>纯本地 OCR 离线模式</div>
                    <div className={styles.offlineText}>
                      不向任何外部模型发送发票数据；直接读取数电 PDF 矢量文本层并对扫描件启用 PaddleOCR。点击下方「保存并启用」即可持久化该模式。
                    </div>
                    <div className={styles.offlineTokenBox}>
                      <label htmlFor="offline-config-token-input" className={styles.formLabel}>
                        <span>管理员令牌（可选，LLM_CONFIG_TOKEN）</span>
                        <span className={styles.mutedLabel}>服务端开启令牌保护时填写</span>
                      </label>
                      <input
                        id="offline-config-token-input"
                        className={`mono ${styles.inputText}`}
                        type="password"
                        value={configToken}
                        onChange={(e) => setConfigToken(e.target.value)}
                        placeholder="未配置 LLM_CONFIG_TOKEN 时可留空"
                        data-testid="offline-config-token-input"
                      />
                    </div>
                  </div>
                ) : (
                  selectedPreset && (
                    <>
                      <div className={styles.configPanelHead}>
                        <span className={styles.configPanelTitle}>
                          {selectedPreset.name} 参数配置
                        </span>
                        <div className={styles.configPanelMeta}>
                          {selectedPreset.docs_url && (
                            <a
                              href={selectedPreset.docs_url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className={styles.docsLink}
                            >
                              获取 API Key ↗
                            </a>
                          )}
                        </div>
                      </div>

                      <div className={styles.formGrid2}>
                        <div>
                          <label className={styles.formLabel}>
                            <span>API 密钥</span>
                            {isSelectedConfigured ? (
                              <span className={styles.mutedLabel}>已保存 · 留空保持不变</span>
                            ) : (
                              <span className={styles.requiredTag}>必填</span>
                            )}
                          </label>
                          <input
                            className={`mono ${styles.inputText}`}
                            type="password"
                            value={apiKey}
                            onChange={(e) => {
                              setApiKey(e.target.value);
                              setTestFeedback({
                                state: 'idle',
                                message: '点击「测试连接」验证密钥与模型可用性',
                              });
                            }}
                            placeholder={
                              isSelectedConfigured
                                ? '已保存，留空保持不变'
                                : `粘贴 ${selectedPreset.name} API Key...`
                            }
                            data-testid="api-key-input"
                          />
                        </div>

                        <div>
                          <label className={styles.formLabel}>
                            <span>识别模型</span>
                            <span className={styles.mutedLabel}>
                              {selectedPreset.category === 'custom' ? '必填' : '推荐已预填'}
                            </span>
                          </label>
                          <input
                            className={`mono ${styles.inputText}`}
                            type="text"
                            value={model}
                            onChange={(e) => setModel(e.target.value)}
                            placeholder={selectedPreset.default_model || '例如 vendor/vision-pro'}
                            data-testid="model-input"
                          />
                          {selectedPreset.models.length > 0 && (
                            <div className={styles.modelChips}>
                              {selectedPreset.models.slice(0, 4).map((m) => (
                                <button
                                  key={m.id}
                                  type="button"
                                  className={`mono ${styles.modelChip} ${
                                    model === m.id ? styles.modelChipActive : ''
                                  }`}
                                  onClick={() => handlePickModelChip(m.id, m.vision)}
                                >
                                  {m.id}
                                </button>
                              ))}
                            </div>
                          )}
                        </div>
                      </div>

                      <div className={styles.visionRow}>
                        <div>
                          <div className={styles.visionLabel}>启用视觉看图识别（Vision）</div>
                          <div className={styles.visionSub}>
                            开启后将发票图像送入多模态模型交叉核验；纯文本模型建议关闭
                          </div>
                        </div>
                        <Switch
                          checked={supportsVision}
                          onChange={(checked) => setSupportsVision(checked)}
                          checkedChildren="开启看图"
                          unCheckedChildren="仅文本"
                          data-testid="supports-vision-switch"
                        />
                      </div>

                      <button
                        type="button"
                        className={styles.advancedToggle}
                        onClick={() => setShowAdvanced((prev) => !prev)}
                        data-testid="toggle-advanced-btn"
                      >
                        {showAdvanced
                          ? '▾ 收起高级选项'
                          : '▸ 高级选项（自定义 Base URL / 管理员令牌 LLM_CONFIG_TOKEN）'}
                      </button>

                      {showAdvanced && (
                        <div className={styles.formGrid2}>
                          <div>
                            <label className={styles.formLabel}>
                              <span>自定义 API 地址 (Base URL)</span>
                            </label>
                            <input
                              className={`mono ${styles.inputText}`}
                              type="text"
                              value={baseUrl}
                              onChange={(e) => setBaseUrl(e.target.value)}
                              placeholder={selectedPreset.base_url || 'https://api.example.com/v1'}
                              data-testid="base-url-input"
                            />
                          </div>
                          <div>
                            <label className={styles.formLabel}>
                              <span>管理员令牌 (可选)</span>
                            </label>
                            <input
                              className={`mono ${styles.inputText}`}
                              type="password"
                              value={configToken}
                              onChange={(e) => setConfigToken(e.target.value)}
                              placeholder="LLM_CONFIG_TOKEN"
                              data-testid="config-token-input"
                            />
                          </div>
                        </div>
                      )}
                    </>
                  )
                )}
              </div>
            </>
          )}
        </div>

        {/* Fixed Footer (always visible in viewport) */}
        <div className={styles.footer} data-testid="settings-modal-footer">
          <div className={styles.feedbackSlot} data-testid="test-result-slot">
            {testFeedback.state === 'testing' && (
              <span className={styles.fbInfo}>◌ {testFeedback.message}</span>
            )}
            {testFeedback.state === 'success' && (
              <span className={styles.fbSuccess}>
                ✓ {testFeedback.message}
                {testFeedback.responseTimeMs != null ? ` · ${testFeedback.responseTimeMs}ms` : ''}
              </span>
            )}
            {testFeedback.state === 'error' && (
              <span className={styles.fbError}>
                ✕ {testFeedback.message}
                {testFeedback.responseTimeMs != null ? ` · ${testFeedback.responseTimeMs}ms` : ''}
              </span>
            )}
            {testFeedback.state === 'idle' && (
              <span className={styles.fbMuted}>{testFeedback.message}</span>
            )}
          </div>

          <div className={styles.footerActions}>
            <button type="button" className={styles.btn} onClick={onClose}>
              取消
            </button>
            {selectedProvider !== OFFLINE_ID && (
              <button
                type="button"
                className={styles.btn}
                onClick={() => void handleTestConnection()}
                disabled={testFeedback.state === 'testing' || loading}
                data-testid="test-config-btn"
              >
                {testFeedback.state === 'testing' ? '测试中...' : '测试连接'}
              </button>
            )}
            <button
              type="button"
              className={`${styles.btn} ${styles.btnPrimary}`}
              onClick={() => void handleSave()}
              disabled={saving || loading}
              data-testid="save-config-btn"
            >
              {saving ? '保存中...' : '保存并启用'}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
