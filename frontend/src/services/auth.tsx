import { createContext, useContext } from 'react';
import type { AuthState, Role } from './api';

export const roleLabels: Record<Role, string> = {
  admin: '管理员',
  bookkeeper: '记账员',
  viewer: '只读',
};

export const AuthContext = createContext<AuthState | null>(null);

export function useAuth() {
  const state = useContext(AuthContext);
  const user = state?.user;
  const legacy = !state?.enabled;
  return {
    user,
    canWrite: legacy || user?.role === 'admin' || user?.role === 'bookkeeper',
    canConfigure: legacy || user?.role === 'admin',
  };
}
