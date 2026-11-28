import React from 'react';
import ReactDOM from 'react-dom/client';
import { ConfigProvider, theme as antdTheme } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import App from './App';
import { ThemeProvider, useTheme } from './contexts/ThemeContext';

import './styles/variables.css';
import './styles/global.css';
import './styles/antd-overrides.css';

const SANS_STACK =
  "'PingFang SC', 'Hiragino Sans GB', 'HarmonyOS Sans SC', 'Microsoft YaHei', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif";

function ThemedRoot() {
  const { isDark } = useTheme();

  return (
    <ConfigProvider
      locale={zhCN}
      theme={{
        algorithm: isDark ? antdTheme.darkAlgorithm : antdTheme.defaultAlgorithm,
        token: isDark
          ? {
              colorPrimary: '#F3F2ED',
              colorLink: '#F78177',
              colorLinkHover: '#FF9E96',
              colorBgBase: '#0F1012',
              colorBgLayout: '#0F1012',
              colorBgContainer: '#17181C',
              colorBgElevated: '#1D1F25',
              colorBorder: '#272930',
              colorBorderSecondary: '#202229',
              colorText: '#F3F2ED',
              colorTextSecondary: '#BDBAB1',
              colorTextTertiary: '#959288',
              colorTextPlaceholder: '#959288',
              colorSuccess: '#34D399',
              colorWarning: '#FBBF24',
              colorError: '#F87171',
              colorInfo: '#60A5FA',
              borderRadius: 7,
              borderRadiusLG: 11,
              fontFamily: SANS_STACK,
              fontSize: 13,
              controlHeight: 34,
            }
          : {
              colorPrimary: '#171715',
              colorLink: '#C2271D',
              colorLinkHover: '#A41E15',
              colorBgBase: '#FFFFFF',
              colorBgLayout: '#F5F4F0',
              colorBgContainer: '#FFFFFF',
              colorBgElevated: '#FFFFFF',
              colorBorder: '#E4E1D8',
              colorBorderSecondary: '#ECE9E1',
              colorText: '#171715',
              colorTextSecondary: '#4F4D46',
              colorTextTertiary: '#6D6A61',
              colorTextPlaceholder: '#6D6A61',
              colorSuccess: '#16A34A',
              colorWarning: '#D97706',
              colorError: '#DC2626',
              colorInfo: '#2563EB',
              borderRadius: 7,
              borderRadiusLG: 11,
              fontFamily: SANS_STACK,
              fontSize: 13,
              controlHeight: 34,
            },
        components: {
          Button: {
            primaryShadow: 'none',
            defaultShadow: 'none',
            primaryColor: isDark ? '#141412' : '#FFFFFF',
          },
          Table: {
            headerBg: isDark ? '#1B1D22' : '#F4F3EE',
            headerColor: isDark ? '#BDBAB1' : '#4F4D46',
            rowHoverBg: isDark ? '#1D1F25' : '#F9F8F4',
            rowSelectedBg: isDark ? '#2B1818' : '#FDF2F1',
            rowSelectedHoverBg: isDark ? '#351D1D' : '#FCE8E6',
            borderColor: isDark ? '#202229' : '#ECE9E1',
            cellPaddingBlock: 10,
            cellPaddingInline: 10,
          },
          Input: {
            activeBorderColor: isDark ? '#F3F2ED' : '#171715',
            activeShadow: isDark
              ? '0 0 0 2px rgba(242, 100, 87, 0.22)'
              : '0 0 0 2px rgba(194, 39, 29, 0.14)',
          },
          Select: {
            activeBorderColor: isDark ? '#F3F2ED' : '#171715',
          },
          Modal: {
            borderRadiusLG: 14,
            headerBg: isDark ? '#17181C' : '#FFFFFF',
            contentBg: isDark ? '#17181C' : '#FFFFFF',
          },
          Checkbox: {
            colorPrimary: isDark ? '#F26457' : '#C2271D',
            colorPrimaryHover: isDark ? '#FF7B6F' : '#A41E15',
            colorBgContainer: isDark ? '#1E2026' : '#FFFFFF',
            colorBorder: isDark ? '#3E414C' : '#CCC7BA',
          },
        },
      }}
    >
      <App />
    </ConfigProvider>
  );
}

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <ThemeProvider>
      <ThemedRoot />
    </ThemeProvider>
  </React.StrictMode>
);
