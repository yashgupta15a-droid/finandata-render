import * as SecureStore from 'expo-secure-store';

const BASE_URL = (process.env.EXPO_PUBLIC_API_BASE_URL || '').replace(/\/$/, '');
const TOKEN_KEY = 'finandata.mobile.session';

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) { super(message); this.status = status; }
}

export async function getToken() { return SecureStore.getItemAsync(TOKEN_KEY); }
export async function saveToken(token: string) { await SecureStore.setItemAsync(TOKEN_KEY, token); }
export async function clearToken() { await SecureStore.deleteItemAsync(TOKEN_KEY); }

export async function api<T = any>(path: string, options: { method?: string; body?: any; auth?: boolean } = {}): Promise<T> {
  if (!BASE_URL) throw new ApiError('Set EXPO_PUBLIC_API_BASE_URL to your Finandata Render HTTPS URL.', 0);
  const token = await getToken();
  const headers: Record<string, string> = { Accept: 'application/json' };
  if (options.body !== undefined) headers['Content-Type'] = 'application/json';
  if (options.auth !== false && token) headers.Authorization = `Bearer ${token}`;
  if (['POST', 'PUT', 'PATCH', 'DELETE'].includes((options.method || 'GET').toUpperCase())) headers['X-FinData-Request'] = '1';
  const response = await fetch(`${BASE_URL}${path}`, {
    method: options.method || 'GET', headers,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
  });
  const raw = await response.text();
  let payload: any = {};
  try { payload = raw ? JSON.parse(raw) : {}; } catch { payload = { detail: raw }; }
  if (!response.ok) {
    if (response.status === 401 && options.auth !== false) await clearToken();
    throw new ApiError(payload.detail || payload.message || `Request failed (${response.status})`, response.status);
  }
  return payload as T;
}

export async function login(username: string, password: string) {
  const result = await api<{access_token: string}>('/api/mobile/session', {
    method: 'POST', auth: false, body: { username, password, device_name: 'Finandata Mobile' },
  });
  await saveToken(result.access_token);
  return result;
}

export const money = (value: any) => value == null ? '—' : `₹${Number(value).toLocaleString('en-IN', { maximumFractionDigits: 2 })}`;
export const number = (value: any, digits = 2) => value == null ? '—' : Number(value).toLocaleString('en-IN', { maximumFractionDigits: digits });
