import { useAuth } from "../services/auth";
import { useState, useEffect, useRef, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import { listInvoices } from '../services/api';
import { useTheme } from '../contexts/ThemeContext';
import type { Invoice } from '../types/invoice';
import styles from './CommandPalette.module.css';

interface CommandPaletteProps {
  open: boolean;
  onClose: () => void;
  onOpenSettings: () => void;
  onOpenOGPreview: () => void;
  reimbursementSetCount: number;
}

interface PaletteEntry {
  id: string;
  group: string;
  label: string;
  hint: string;
  searchText: string;
  run: () => void;
}

function fmtMoney(val: number | string | null | undefined): string {
  const num = Number(val ?? 0);
  if (Number.isNaN(num)) return '¥0.00';
  return '¥' + num.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

export default function CommandPalette({
  open,
  onClose,
  onOpenSettings,
  onOpenOGPreview,
  reimbursementSetCount,
}: CommandPaletteProps) {
  const { canWrite, canConfigure } = useAuth();
  const navigate = useNavigate();
  const { isDark, toggleTheme } = useTheme();
  const [query, setQuery] = useState('');
  const [activeIdx, setActiveIdx] = useState(0);
  const [invoices, setInvoices] = useState<Invoice[]>([]);
  const [loading, setLoading] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) return;
    setQuery('');
    setActiveIdx(0);
    const timer = window.setTimeout(() => {
      inputRef.current?.focus();
    }, 20);
    return () => window.clearTimeout(timer);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    const fetchItems = async () => {
      setLoading(true);
      try {
        const resp = await listInvoices({
          page: 1,
          page_size: 12,
          q: query.trim() || undefined,
        });
        if (!cancelled) {
          setInvoices(resp.items);
        }
      } catch {
        if (!cancelled) {
          setInvoices([]);
        }
      } finally {
        if (!cancelled) {
          setLoading(false);
        }
      }
    };
    const debounce = window.setTimeout(() => {
      void fetchItems();
    }, 120);
    return () => {
      cancelled = true;
      window.clearTimeout(debounce);
    };
  }, [open, query]);

  const entries = useMemo<PaletteEntry[]>(() => {
    const q = query.trim().toLowerCase();
    const systemCommands: PaletteEntry[] = [
      {
        id: 'cmd-upload',
        group: '快捷动作',
        label: '上传并实时解析发票',
        hint: '跳转上传队列',
        searchText: 'upload 上传 解析 队列 导入',
        run: () => {
          onClose();
          navigate('/upload');
        },
      },
      {
        id: 'cmd-theme',
        group: '快捷动作',
        label: isDark ? '切换主题：暖纸日间 · 印鉴账本' : '切换主题：深墨夜间 · 暗房审票',
        hint: 'Theme',
        searchText: 'theme dark light 暗房 日间 夜间 主题',
        run: () => {
          onClose();
          toggleTheme();
        },
      },
      {
        id: 'cmd-settings',
        group: '快捷动作',
        label: '打开识别引擎与模型设置中心',
        hint: 'LLM / OCR',
        searchText: 'settings llm ocr api key 设置 引擎 模型 deepseek qwen',
        run: () => {
          onClose();
          onOpenSettings();
        },
      },
      {
        id: 'cmd-og',
        group: '快捷动作',
        label: '预览 GitHub 开源名片 (OG 1280×640)',
        hint: 'Social Card',
        searchText: 'og social preview card 开源 名片 github',
        run: () => {
          onClose();
          onOpenOGPreview();
        },
      },
      {
        id: 'cmd-sets',
        group: '快捷动作',
        label: '查看报销集与导出打包',
        hint: `${reimbursementSetCount} 个集合`,
        searchText: 'reimbursement set 报销集 打包 导出 excel pdf zip',
        run: () => {
          onClose();
          navigate('/reimbursement-sets');
        },
      },
      {
        id: 'cmd-workbench',
        group: '快捷动作',
        label: '返回发票工作台首页',
        hint: '工作台',
        searchText: 'home list workbench 首页 发票 列表 工作台',
        run: () => {
          onClose();
          navigate('/');
        },
      },
      {
        id: 'cmd-filter-review',
        group: '快捷动作',
        label: '筛选全部待校对发票',
        hint: '待校对',
        searchText: 'pending review 待校对 待审核',
        run: () => {
          onClose();
          navigate('/?tab=pending');
        },
      },
    ];
    const permittedCommands = systemCommands.filter((command) =>
      (command.id !== "cmd-upload" || canWrite) && (command.id !== "cmd-settings" || canConfigure)
    );

    const matchedSystem = q
      ? permittedCommands.filter((c) =>
          `${c.label} ${c.hint} ${c.searchText}`.toLowerCase().includes(q)
        )
      : permittedCommands;

    const invoiceEntries: PaletteEntry[] = invoices.map((inv) => ({
      id: `inv-${inv.id}`,
      group: '直达发票空间校对',
      label: `${inv.seller_name || inv.file_name} · ${fmtMoney(inv.total_with_tax)}`,
      hint: inv.invoice_number || `#${inv.id}`,
      searchText: `${inv.invoice_number || ''} ${inv.seller_name || ''} ${inv.buyer_name || ''} ${inv.item_name || ''}`.toLowerCase(),
      run: () => {
        onClose();
        navigate(`/invoices/${inv.id}`);
      },
    }));

    return [...matchedSystem, ...invoiceEntries];
  }, [query, invoices, isDark, canWrite, canConfigure, onClose, navigate, toggleTheme, onOpenSettings, onOpenOGPreview, reimbursementSetCount]);

  useEffect(() => {
    if (activeIdx >= entries.length) {
      setActiveIdx(0);
    }
  }, [entries.length, activeIdx]);

  useEffect(() => {
    if (!open) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        onClose();
      } else if (e.key === 'ArrowDown') {
        e.preventDefault();
        setActiveIdx((prev) => (entries.length ? (prev + 1) % entries.length : 0));
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        setActiveIdx((prev) =>
          entries.length ? (prev - 1 + entries.length) % entries.length : 0
        );
      } else if (e.key === 'Enter') {
        if (e.isComposing || e.keyCode === 229) return;
        e.preventDefault();
        entries[activeIdx]?.run();
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [open, entries, activeIdx, onClose]);

  if (!open) return null;

  let lastGroup = '';

  return (
    <div
      className={styles.backdrop}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      data-testid="command-palette-backdrop"
    >
      <div
        className={styles.modal}
        role="dialog"
        aria-modal="true"
        aria-label="快捷命令面板"
        data-testid="command-palette"
      >
        <div className={styles.inputRow}>
          <svg
            width="16"
            height="16"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            className={styles.searchIcon}
          >
            <circle cx="11" cy="11" r="8" />
            <line x1="21" y1="21" x2="16.65" y2="16.65" />
          </svg>
          <input
            ref={inputRef}
            className={styles.input}
            type="text"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setActiveIdx(0);
            }}
            placeholder="搜索 20 位票号、销售方，或输入命令（暗房 / 上传 / 设置 / OG）..."
            data-testid="command-palette-input"
          />
          <span className={styles.kbd}>ESC</span>
        </div>

        <div className={styles.results}>
          {entries.length === 0 ? (
            <div className={styles.empty}>
              {loading ? '正在检索发票与命令...' : '未找到匹配的命令或发票'}
            </div>
          ) : (
            entries.map((item, idx) => {
              const showGroup = item.group !== lastGroup;
              lastGroup = item.group;
              return (
                <div key={item.id}>
                  {showGroup && <div className={styles.groupLabel}>{item.group}</div>}
                  <button
                    type="button"
                    className={`${styles.item} ${idx === activeIdx ? styles.itemActive : ''}`}
                    onMouseEnter={() => setActiveIdx(idx)}
                    onClick={item.run}
                    data-testid={`cmd-item-${item.id}`}
                  >
                    <span className={styles.itemLabel}>{item.label}</span>
                    <span className={`mono ${styles.itemHint}`}>{item.hint}</span>
                  </button>
                </div>
              );
            })
          )}
        </div>

        <div className={styles.footer}>
          <span>↑↓ 选择 · ↵ 执行 · ⌘K 快速唤起</span>
          <span className="mono">Invoice Manager Command Palette</span>
        </div>
      </div>
    </div>
  );
}
