import axios from 'axios';
import type {
  Invoice,
  InvoiceDetail,
  InvoiceListResponse,
  Statistics,
  UploadResponse,
  LLMStatusResponse,
  LLMConfigRequest,
  LLMConfigTestRequest,
  LLMConfigResponse,
  LLMTestResponse,
  ModelsResponse,
  CheckIssue,
  ReimbursementSetSummary,
  ReimbursementSetDetail,
} from '../types/invoice';

const api = axios.create({
  baseURL: '/api',
  headers: {
    'X-Requested-With': 'invoice-manager',
    'Content-Type': 'application/json',
  },
});

api.interceptors.response.use(undefined, (error) => {
  if (
    error.response?.status === 401 &&
    error.response.headers["x-auth-required"] === "session" &&
    window.location.pathname !== "/login"
  ) {
    window.location.replace("/login");
  }
  return Promise.reject(error);
});

export type Role = "admin" | "bookkeeper" | "viewer";
export interface SessionUser { id: number; username: string | null; role: Role }
export interface AuthState { enabled: boolean; oidc: boolean; user: SessionUser | null }
export interface ManagedUser extends SessionUser { display_name: string | null; is_active: boolean; last_login_at: string | null; issuer_host: string | null; subject_suffix: string | null }

export const getAuthState = async () => (await api.get<AuthState>("/auth/state")).data;
export const login = async (data: { username: string; password: string }) =>
  (await api.post<SessionUser>("/auth/login", data)).data;
export const logout = () => api.post("/auth/logout");
export const changePassword = (data: { current_password: string; new_password: string }) =>
  api.post("/auth/password", data);
export const listUsers = async () => (await api.get<ManagedUser[]>("/users")).data;
export const createUser = (data: { username: string; password: string; role: Role }) =>
  api.post("/users", data);
export const updateUser = (id: number, data: { role: Role; is_active: boolean }) =>
  api.patch(`/users/${id}`, data);
export const resetUserPassword = (id: number, password: string) =>
  api.post(`/users/${id}/password`, { password });

// Health check
export const healthCheck = async () => {
  const response = await api.get('/health');
  return response.data;
};

// Upload invoices
const invoiceUploadExtensions = ['pdf', 'ofd', 'xml', 'zip', 'jpg', 'jpeg', 'png'];
export const invoiceUploadAccept = invoiceUploadExtensions.map((ext) => `.${ext}`).join(',');
export const invoiceUploadFormats = invoiceUploadExtensions
  .filter((ext) => ext !== 'jpeg')
  .map((ext) => ext.toUpperCase())
  .join(' / ');

export function isInvoiceUploadFile(file: File): boolean {
  const dot = file.name.lastIndexOf('.');
  return dot >= 0 && invoiceUploadExtensions.includes(file.name.slice(dot + 1).toLowerCase());
}

export const uploadInvoices = async (files: File[]): Promise<UploadResponse[]> => {
  const formData = new FormData();
  files.forEach((file) => {
    formData.append('files', file);
  });

  const response = await api.post('/invoices/upload', formData, {
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  });
  return response.data;
};

// List invoices
export interface ListParams {
  hide_history?: boolean;
  page?: number;
  page_size?: number;
  q?: string;
  status?: string;
  status_group?: string;
  owner?: string;
  buyer_name?: string;
  category?: string;
  duplicate_only?: boolean;
  start_date?: string;
  end_date?: string;
  date_from?: string;
  date_to?: string;
}

export const listInvoices = async (params: ListParams = {}): Promise<InvoiceListResponse> => {
  const response = await api.get('/invoices', { params });
  return response.data;
};

// Get invoice detail
export const getInvoice = async (id: number): Promise<InvoiceDetail> => {
  const response = await api.get(`/invoices/${id}`);
  return response.data;
};

// Get invoice file URL (inline preview by default; pass { download: true } for attachment)
export const getInvoiceFileUrl = (
  id: number,
  options?: { inline?: boolean; download?: boolean }
): string => {
  if (options?.download) {
    return `/api/invoices/${id}/file?download=1`;
  }
  return `/api/invoices/${id}/file?inline=1`;
};

// Update invoice (PUT)
export const updateInvoice = async (
  id: number,
  data: Partial<Invoice>
): Promise<Invoice> => {
  const response = await api.put(`/invoices/${id}`, data);
  return response.data;
};

// Patch invoice (PATCH)
export const patchInvoice = async (
  id: number,
  data: Partial<Invoice>
): Promise<Invoice> => {
  const response = await api.patch(`/invoices/${id}`, data);
  return response.data;
};

// Demo seed helpers
export const seedDemoInvoices = async (): Promise<{
  seeded: boolean;
  count: number;
  invoice_ids: number[];
  message: string;
}> => {
  const response = await api.post('/invoices/demo-seed');
  return response.data;
};

export const clearDemoInvoices = async (): Promise<{
  deleted_count: number;
  message: string;
}> => {
  const response = await api.delete('/invoices/demo-seed');
  return response.data;
};

// Batch update
export const batchUpdateInvoices = async (
  invoiceIds: number[],
  status?: string,
  owner?: string
): Promise<{ message: string; updated_count: number }> => {
  const response = await api.post('/invoices/batch-update', {
    invoice_ids: invoiceIds,
    status,
    owner,
  });
  return response.data;
};

// Delete invoice
export const deleteInvoice = async (id: number): Promise<void> => {
  await api.delete(`/invoices/${id}`);
};

// Batch delete invoices
export const batchDeleteInvoices = async (
  invoiceIds: number[]
): Promise<{ message: string; deleted_count: number }> => {
  const response = await api.post('/invoices/batch-delete', {
    invoice_ids: invoiceIds,
  });
  return response.data;
};

// Get statistics (backward-compatible signature)
export const getStatistics = async (
  invoiceIds?: number[],
  status?: string,
  owner?: string
): Promise<Statistics> => {
  const params: Record<string, string> = {};
  if (invoiceIds && invoiceIds.length > 0) {
    params.invoice_ids = invoiceIds.join(',');
  }
  if (status) {
    params.status = status;
  }
  if (owner) {
    params.owner = owner;
  }

  const response = await api.get('/invoices/statistics', { params });
  return response.data;
};

// Get full filtered statistics
export const getFilteredStatistics = async (
  params: Omit<ListParams, 'page' | 'page_size'> & { invoice_ids?: number[] } = {}
): Promise<Statistics> => {
  const query: Record<string, string | boolean> = {};
  if (params.invoice_ids && params.invoice_ids.length > 0) {
    query.invoice_ids = params.invoice_ids.join(',');
  }
  if (params.hide_history) query.hide_history = true;
  if (params.q) query.q = params.q;
  if (params.status) query.status = params.status;
  if (params.status_group) query.status_group = params.status_group;
  if (params.owner) query.owner = params.owner;
  if (params.buyer_name) query.buyer_name = params.buyer_name;
  if (params.category) query.category = params.category;
  if (params.duplicate_only) query.duplicate_only = true;
  if (params.start_date) query.start_date = params.start_date;
  if (params.end_date) query.end_date = params.end_date;

  const response = await api.get('/invoices/statistics', { params: query });
  return response.data;
};

// Resolve parsing diff
export const resolveDiff = async (
  invoiceId: number,
  diffId: number,
  source: 'ocr' | 'llm' | 'custom',
  customValue?: string
): Promise<{ message: string; field_name: string; final_value: string; all_resolved: boolean }> => {
  const response = await api.post(`/invoices/${invoiceId}/diffs/${diffId}/resolve`, {
    source,
    custom_value: customValue,
  });
  return response.data;
};

// Confirm invoice
export const confirmInvoice = async (
  invoiceId: number
): Promise<{ message: string; resolved_count: number }> => {
  const response = await api.post(`/invoices/${invoiceId}/confirm`);
  return response.data;
};

// Re-process invoice (run OCR/LLM again)
export const reprocessInvoice = async (
  invoiceId: number
): Promise<{ message: string; invoice_id: number }> => {
  const response = await api.post(`/invoices/${invoiceId}/process`);
  return response.data;
};

// Batch reprocess invoices (clear old results and re-run OCR/LLM)
export const batchReprocessInvoices = async (
  invoiceIds: number[]
): Promise<{ message: string; count: number }> => {
  const response = await api.post('/invoices/batch-reprocess', {
    invoice_ids: invoiceIds,
  });
  return response.data;
};

// LLM Configuration APIs

export const getLLMStatus = async (): Promise<LLMStatusResponse> => {
  const response = await api.get('/settings/llm/status');
  return response.data;
};

export const configureLLM = async (
  config: LLMConfigRequest,
  configToken?: string
): Promise<LLMConfigResponse> => {
  const response = await api.post('/settings/llm/configure', config, {
    headers: configToken ? { 'X-LLM-Config-Token': configToken } : undefined,
  });
  return response.data;
};

export const disableLLM = async (configToken?: string): Promise<LLMConfigResponse> => {
  const response = await api.post(
    '/settings/llm/disable',
    {},
    {
      headers: configToken ? { 'X-LLM-Config-Token': configToken } : undefined,
    }
  );
  return response.data;
};

export const testLLMConnection = async (): Promise<LLMTestResponse> => {
  const response = await api.post('/settings/llm/test');
  return response.data;
};

export const testLLMConfig = async (
  config: LLMConfigTestRequest,
  configToken?: string
): Promise<{ success: boolean; message: string; response_time_ms?: number }> => {
  const response = await api.post('/settings/llm/test-config', config, {
    headers: configToken ? { 'X-LLM-Config-Token': configToken } : undefined,
  });
  return response.data;
};

export const getAvailableModels = async (
  provider?: string,
  visionOnly: boolean = false
): Promise<ModelsResponse> => {
  const params: Record<string, string | boolean> = {};
  if (provider) {
    params.provider = provider;
  }
  if (visionOnly) {
    params.vision_only = true;
  }
  const response = await api.get('/settings/models', { params });
  return response.data;
};

// Reimbursement Sets APIs

export class ReimbursementExportError extends Error {
  status: number;
  code?: string;
  issues: CheckIssue[];

  constructor(message: string, status: number, code?: string, issues: CheckIssue[] = []) {
    super(message);
    this.name = 'ReimbursementExportError';
    this.status = status;
    this.code = code;
    this.issues = issues;
  }
}

export const extractApiErrorMessage = (error: unknown, fallback: string): string => {
  if (axios.isAxiosError(error)) {
    const detail = error.response?.data?.detail;
    if (typeof detail === 'string' && detail.trim()) {
      return detail;
    }
    if (detail && typeof detail === 'object' && typeof detail.message === 'string') {
      return detail.message;
    }
  }
  if (error instanceof Error && error.message) {
    return error.message;
  }
  return fallback;
};

export const listReimbursementSets = async (): Promise<ReimbursementSetSummary[]> => {
  const response = await api.get('/reimbursement-sets');
  return response.data;
};

export const createReimbursementSet = async (payload: {
  name: string;
  description?: string;
  invoice_ids?: number[];
}): Promise<ReimbursementSetDetail> => {
  const response = await api.post('/reimbursement-sets', payload);
  return response.data;
};

export const getReimbursementSet = async (id: number): Promise<ReimbursementSetDetail> => {
  const response = await api.get(`/reimbursement-sets/${id}`);
  return response.data;
};

export const updateReimbursementSet = async (
  id: number,
  payload: { name?: string; description?: string | null }
): Promise<ReimbursementSetSummary> => {
  const response = await api.patch(`/reimbursement-sets/${id}`, payload);
  return response.data;
};

export const deleteReimbursementSet = async (id: number): Promise<void> => {
  await api.delete(`/reimbursement-sets/${id}`);
};

export const addItemsToReimbursementSet = async (
  id: number,
  invoiceIds: number[]
): Promise<ReimbursementSetDetail> => {
  const response = await api.post(`/reimbursement-sets/${id}/items`, {
    invoice_ids: invoiceIds,
  });
  return response.data;
};

export const removeItemFromReimbursementSet = async (
  id: number,
  invoiceId: number
): Promise<ReimbursementSetDetail> => {
  const response = await api.delete(`/reimbursement-sets/${id}/items/${invoiceId}`);
  return response.data;
};

export const reorderReimbursementSetItems = async (
  id: number,
  invoiceIds: number[]
): Promise<ReimbursementSetDetail> => {
  const response = await api.put(`/reimbursement-sets/${id}/items/order`, {
    invoice_ids: invoiceIds,
  });
  return response.data;
};

const _parseDownloadFilename = (disposition: string | undefined, fallback: string): string => {
  if (!disposition) return fallback;
  const utf8Match = disposition.match(/filename\*=UTF-8''([^;\n]+)/i);
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1].trim());
    } catch {
      return utf8Match[1].trim();
    }
  }
  const plainMatch = disposition.match(/filename="?([^";\n]+)"?/i);
  if (plainMatch?.[1]) {
    return plainMatch[1].trim();
  }
  return fallback;
};

export const exportReimbursementSet = async (
  id: number,
  format: 'excel' | 'pdf' | 'zip',
  setName?: string
): Promise<string> => {
  const extMap: Record<'excel' | 'pdf' | 'zip', string> = {
    excel: 'xlsx',
    pdf: 'pdf',
    zip: 'zip',
  };
  const fallbackName = `${setName || `reimbursement_set_${id}`}.${extMap[format]}`;

  try {
    const response = await api.get(`/reimbursement-sets/${id}/export/${format}`, {
      responseType: 'blob',
    });
    const filename = _parseDownloadFilename(response.headers['content-disposition'], fallbackName);
    const blob = response.data instanceof Blob ? response.data : new Blob([response.data]);
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => {
      window.URL.revokeObjectURL(url);
    }, 1000);
    return filename;
  } catch (error) {
    if (axios.isAxiosError(error) && error.response) {
      const status = error.response.status;
      const data = error.response.data;
      let messageText = `导出失败（HTTP ${status}）`;
      let code: string | undefined;
      let issues: CheckIssue[] = [];

      if (data instanceof Blob) {
        try {
          const text = await data.text();
          const parsed = JSON.parse(text);
          const detail = parsed?.detail;
          if (typeof detail === 'string') {
            messageText = detail;
          } else if (detail && typeof detail === 'object') {
            if (typeof detail.message === 'string') messageText = detail.message;
            if (typeof detail.code === 'string') code = detail.code;
            if (Array.isArray(detail.issues)) issues = detail.issues;
          }
        } catch {
          // Non-JSON error body; keep fallback status message
        }
      } else if (data?.detail) {
        const detail = data.detail;
        if (typeof detail === 'string') {
          messageText = detail;
        } else if (typeof detail === 'object') {
          if (typeof detail.message === 'string') messageText = detail.message;
          if (typeof detail.code === 'string') code = detail.code;
          if (Array.isArray(detail.issues)) issues = detail.issues;
        }
      }

      throw new ReimbursementExportError(messageText, status, code, issues);
    }
    throw new ReimbursementExportError('导出失败，请检查网络连接后重试', 0);
  }
};

export default api;
