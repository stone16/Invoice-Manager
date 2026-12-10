export enum InvoiceStatus {
  UPLOADED = '已上传',      // File uploaded, waiting for OCR processing
  PROCESSING = '解析中',    // OCR/LLM processing in progress
  PENDING = '待处理',       // Processing complete, no conflicts
  REVIEWING = '待审核',     // Has conflicts or missing fields, needs manual review
  CONFIRMED = '已确认',     // Manually reviewed and confirmed
  REIMBURSED = '已报销',    // Reimbursement completed
  NOT_REIMBURSED = '未报销', // Not yet reimbursed
}

export type FieldBBoxes = Record<string, [number, number, number, number]>;

export interface Invoice {
  id: number;
  file_name: string;
  file_type: string;
  invoice_number: string | null;
  issue_date: string | null;
  buyer_name: string | null;
  buyer_tax_id: string | null;
  seller_name: string | null;
  seller_tax_id: string | null;
  item_name: string | null;
  total_with_tax: number | null;
  specification: string | null;
  unit: string | null;
  quantity: number | null;
  unit_price: number | null;
  amount: number | null;
  tax_rate: string | null;
  tax_amount: number | null;
  reimbursable_amount?: number | null;
  reimbursement_note?: string | null;
  field_bboxes?: FieldBBoxes | null;
  category?: string | null;
  reimbursement_set_id?: number | null;
  reimbursement_set_name?: string | null;
  unresolved_diff_count?: number;
  status: InvoiceStatus;
  owner: string | null;
  duplicate_warning?: string | null;
  created_at: string;
  updated_at: string;
}

export interface OcrResult {
  id: number;
  invoice_id: number;
  raw_text: string | null;
  invoice_number: string | null;
  issue_date: string | null;
  buyer_name: string | null;
  buyer_tax_id: string | null;
  seller_name: string | null;
  seller_tax_id: string | null;
  item_name: string | null;
  total_with_tax: string | null;
  specification: string | null;
  unit: string | null;
  quantity: string | null;
  unit_price: string | null;
  amount: string | null;
  tax_rate: string | null;
  tax_amount: string | null;
  created_at: string;
}

export interface LlmResult {
  id: number;
  invoice_id: number;
  invoice_number: string | null;
  issue_date: string | null;
  buyer_name: string | null;
  buyer_tax_id: string | null;
  seller_name: string | null;
  seller_tax_id: string | null;
  item_name: string | null;
  total_with_tax: string | null;
  specification: string | null;
  unit: string | null;
  quantity: string | null;
  unit_price: string | null;
  amount: string | null;
  tax_rate: string | null;
  tax_amount: string | null;
  created_at: string;
}

export interface ParsingDiff {
  id: number;
  invoice_id: number;
  field_name: string;
  ocr_value: string | null;
  llm_value: string | null;
  final_value: string | null;
  source: string | null;
  resolved: number;
}

export interface InvoiceDetail extends Invoice {
  ocr_result: OcrResult | null;
  llm_result: LlmResult | null;
  parsing_diffs: ParsingDiff[];
}

export interface InvoiceListResponse {
  items: Invoice[];
  total: number;
  page: number;
  page_size: number;
}

export interface CategoryBreakdownItem {
  category: string;
  count: number;
  amount: number | string;
  total_with_tax: number | string;
}

export interface TaxRateBreakdownItem {
  tax_rate: string;
  count: number;
  tax_amount: number | string;
}

export interface Statistics {
  count: number;
  total_count: number;
  pending_count: number;
  confirmed_count: number;
  reimbursed_count: number;
  duplicate_count: number;
  total_amount: number | string;
  total_tax: number | string;
  total_with_tax: number | string;
  total_reimbursable: number | string;
  status_breakdown: Record<string, number>;
  category_breakdown: CategoryBreakdownItem[];
  tax_rate_breakdown: TaxRateBreakdownItem[];
  buyers: string[];
  owners: string[];
  global_counts: {
    all?: number;
    pending?: number;
    duplicate?: number;
    confirmed?: number;
    reimbursed?: number;
  };
}

export interface UploadResponse {
  id: number;
  file_name: string;
  status: string;
  message: string;
  duplicate_warning?: string | null;
  invoice_ids?: number[] | null;
  duplicate_warnings?: Record<number, string> | null;
}

export interface CheckIssue {
  level: 'error' | 'warning' | string;
  code: string;
  seqs: number[];
  message: string;
  suggestion?: string;
}

export interface ReimbursementSetSummary {
  id: number;
  name: string;
  description: string | null;
  item_count: number;
  total_amount: number | string;
  total_tax: number | string;
  total_with_tax: number | string;
  total_reimbursable?: number | string;
  created_at: string;
  updated_at: string;
}

export interface ReimbursementSetItem {
  position: number;
  invoice_id: number;
  file_name: string;
  file_type: string;
  invoice_number: string | null;
  issue_date: string | null;
  buyer_name: string | null;
  buyer_tax_id: string | null;
  seller_name: string | null;
  seller_tax_id: string | null;
  item_name: string | null;
  amount: number | string | null;
  tax_amount: number | string | null;
  total_with_tax: number | string | null;
  reimbursable_amount?: number | string | null;
  reimbursement_note?: string | null;
  status: InvoiceStatus;
}

export interface ReimbursementSetDetail extends ReimbursementSetSummary {
  items: ReimbursementSetItem[];
  issues: CheckIssue[];
  error_count: number;
  warning_count: number;
}

// LLM Configuration Types
export interface PresetModelInfo {
  id: string;
  name: string;
  vision: boolean;
}

export interface ProviderPresetInfo {
  id: string;
  name: string;
  category: 'recommended' | 'domestic' | 'global' | 'custom' | string;
  protocol: 'openai_compatible' | 'anthropic' | string;
  base_url: string;
  docs_url: string;
  default_model: string;
  models: PresetModelInfo[];
  supports_vision: boolean;
  recommended: boolean;
  description?: string;
}

export interface LLMProviderInfo {
  name: string;
  display_name: string;
  is_configured: boolean;
  model: string | null;
  base_url: string | null;
  category?: string | null;
  supports_vision?: boolean | null;
  docs_url?: string | null;
}

export interface LLMStatusResponse {
  is_configured: boolean;
  active_provider: string | null;
  active_provider_display: string | null;
  active_model?: string | null;
  active_base_url?: string | null;
  supports_vision?: boolean;
  configured_providers: string[];
  available_providers: LLMProviderInfo[];
  presets?: ProviderPresetInfo[];
}

export interface LLMConfigRequest {
  provider: string;
  api_key: string;
  model?: string;
  base_url?: string;
  supports_vision?: boolean;
}

export interface LLMConfigTestRequest {
  provider: string;
  api_key: string;
  model?: string;
  base_url?: string;
  supports_vision?: boolean;
}

export interface LLMConfigResponse {
  success: boolean;
  message: string;
  provider: string | null;
}

export interface LLMTestResponse {
  success: boolean;
  provider: string;
  provider_display: string;
  message: string;
  response: string;
}

// Model Registry Types
export interface ModelInfo {
  id: string;
  name: string;
  vision: boolean;
  context_length?: number;
  pricing?: {
    prompt?: string;
    completion?: string;
  };
}

export interface ModelsResponse {
  models: ModelInfo[];
  source: 'openrouter' | 'fallback';
}
