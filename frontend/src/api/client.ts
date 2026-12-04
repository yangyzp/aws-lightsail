import axios, { AxiosError } from 'axios'

const api = axios.create({
  baseURL: '/api',
  timeout: 120000,
})

const getCache = new Map<string, { expiresAt: number; data: unknown }>()

const TEN_MINUTES = 10 * 60 * 1000
const ONE_HOUR = 60 * 60 * 1000
const ONE_DAY = 24 * 60 * 60 * 1000

/**
 * 实例列表由后端缓存 24 小时（流量列仍每次现读数据库），前端缓存 60 分钟；
 * 实例详情不走前端缓存（直接请求后端，后端命中元数据缓存后毫秒级返回）；
 * EC2/凭证/配额 24 小时；流量汇总 60 分钟（与采集间隔一致），其余 10 分钟。
 * 手动刷新/增删操作会 force 绕过或清理缓存。
 */
function cacheTtl(url: string) {
  if (url === '/instances') return ONE_HOUR
  if (url === '/ec2/instances' || url.startsWith('/ec2/instances/')) return ONE_DAY
  if (url === '/credentials/credits' || url.startsWith('/credentials/credits/')) return ONE_DAY
  if (url === '/credentials' || url === '/credentials/') return ONE_DAY
  if (url.startsWith('/traffic/summary')) return ONE_HOUR
  if (url.startsWith('/lightsail/quotas')) return ONE_DAY
  return TEN_MINUTES
}

function cacheKey(url: string, params?: Record<string, unknown>) {
  return `${url}?${JSON.stringify(params || {})}`
}

export async function cachedGet<T>(
  url: string,
  config?: { params?: Record<string, unknown> },
  force = false,
): Promise<{ data: T }> {
  const key = cacheKey(url, config?.params)
  const cached = getCache.get(key)
  if (!force && cached && cached.expiresAt > Date.now()) return { data: cached.data as T }
  const res = await api.get<T>(url, config)
  getCache.set(key, { data: res.data, expiresAt: Date.now() + cacheTtl(url) })
  return { data: res.data }
}

export function clearGetCache(prefix?: string) {
  for (const key of getCache.keys()) {
    if (!prefix || key.startsWith(`${prefix}?`)) getCache.delete(key)
  }
}

api.interceptors.request.use((config) => {
  const token = localStorage.getItem('token')
  if (token) {
    config.headers.Authorization = `Bearer ${token}`
  }
  return config
})

api.interceptors.response.use(
  (res) => res,
  (error: AxiosError<{ detail?: string | { msg: string }[] }>) => {
    if (error.response?.status === 401) {
      const path = window.location.pathname
      if (path !== '/login') {
        localStorage.removeItem('token')
        localStorage.removeItem('user')
        window.location.href = '/login'
      }
    }
    return Promise.reject(error)
  },
)

export function getErrorMessage(err: unknown, fallback = '请求失败'): string {
  if (axios.isAxiosError(err)) {
    const detail = err.response?.data?.detail
    if (typeof detail === 'string') return detail
    if (Array.isArray(detail)) return detail.map((d) => d.msg).join('; ')
    return err.message || fallback
  }
  if (err instanceof Error) return err.message
  return fallback
}

export interface User {
  id: number
  username: string
  is_admin: boolean
  monthly_limit_gb: number | null
  auto_stop_on_limit_default?: boolean
  created_at: string
  has_credentials: boolean
  credential_count?: number
}

export interface CredentialItem {
  id: number
  access_key_masked: string
  account_label?: string | null
  is_default: boolean
  last_validated_at?: string | null
  created_at?: string | null
  /** Lightsail 每 Region 最大 vCPU，如 20 */
  vcpu_quota?: number | null
  /** 社区档位标签：5V / 8V / 32V */
  vcpu_tier?: string | null
  static_ip_quota?: number | null
  used_vcpu?: number | null
  used_instance_count?: number | null
  remaining_vcpu?: number | null
  quota_region?: string | null
  quota_message?: string | null
  quota_checked_at?: string | null
  account_id?: string | null
}

export interface CredentialOut {
  has_credentials: boolean
  items: CredentialItem[]
  id?: number | null
  access_key_masked?: string | null
  account_label?: string | null
  last_validated_at?: string | null
}

export interface InstanceTraffic {
  in_gb: number
  out_gb: number
  total_gb: number
  limit_gb: number | null
  over_limit: boolean
  year_month?: string | null
}

export interface Instance {
  name: string
  region: string
  availability_zone?: string | null
  state: string
  public_ip?: string | null
  private_ip?: string | null
  blueprint_id?: string | null
  blueprint_name?: string | null
  bundle_id?: string | null
  vcpu_count?: number | null
  is_static_ip: boolean
  static_ip_name?: string | null
  created_at?: string | null
  traffic?: InstanceTraffic | null
  monthly_limit_gb?: number | null
  auto_stop_on_limit?: boolean
  note?: string | null
  credential_id?: number | null
  account_label?: string | null
}

/** AWS Service Quotas 的 Lightsail「Instances」配额，单位是 vCPU（每区域） */
export interface LightsailQuota {
  credential_id: number
  account_label?: string | null
  region: string
  quota?: number | null
  unit?: string
  adjustable?: boolean | null
  quota_code?: string | null
  fetched_at?: string | null
  error?: string | null
}

export interface LightsailQuotaList {
  items: LightsailQuota[]
  errors: string[]
  scanned_at?: string | null
}

export interface LightsailQuotaRequest {
  credential_id: number
  account_label?: string | null
  region: string
  id?: string | null
  status?: string | null
  desired_value?: number | null
  current_value?: number | null
  case_id?: string | null
  quota_name?: string | null
  quota_code?: string | null
  created_at?: string | null
  last_updated_at?: string | null
  error?: string | null
}

export interface LightsailQuotaRequestList {
  items: LightsailQuotaRequest[]
  errors: string[]
}

export interface Ec2Instance {
  instance_id: string
  name?: string | null
  region: string
  state: string
  instance_type?: string | null
  public_ip?: string | null
  private_ip?: string | null
  availability_zone?: string | null
  launch_time?: string | null
  platform?: string | null
  platform_details?: string | null
  key_name?: string | null
  image_id?: string | null
  vpc_id?: string | null
  subnet_id?: string | null
  architecture?: string | null
  security_groups: string[]
  tags: Record<string, string>
  credential_id?: number | null
  account_label?: string | null
}

export interface Ec2InstanceList {
  items: Ec2Instance[]
  errors: string[]
  scanned_regions: number
  credential_count: number
}

export interface TrafficSummary {
  year_month: string
  instances: {
    region: string
    name: string
    credential_id?: number | null
    account_label?: string | null
    in_gb: number
    out_gb: number
    total_gb: number
    limit_gb: number | null
    over_limit: boolean
    auto_stop_on_limit?: boolean
    year_month: string
  }[]
  by_region: {
    region: string
    credential_id?: number | null
    account_label?: string | null
    total_gb: number
    instance_count: number
    live_instance_count?: number | null
    free_gb: number
    projected_free_gb: number
    projected_used_gb: number
    projected_remaining_gb: number
  }[]
  region_forecast: {
    region: string
    account_count: number
    instance_count: number
    live_instance_count?: number | null
    projected_free_gb: number
    total_gb: number
    projected_used_gb: number
    projected_remaining_gb: number
  }[]
  free_gb: number
  projected_free_gb: number
  note: string
}

export interface RegionTrafficSetting {
  region: string
  credential_id: number
  account_label?: string | null
  monthly_limit_gb: number | null
  auto_stop_on_limit: boolean
  note?: string | null
}

export interface Credit {
  id: number
  credential_id: number
  account_id: string
  account_label?: string | null
  credit_id: string
  name?: string | null
  aws_credit_id?: string | null
  total_amount: number
  remaining_amount: number
  used_amount: number
  estimated_remaining?: number | null
  estimated_used?: number | null
  settled_used?: number | null
  settled_through?: string | null
  status?: string | null
  applicable_products?: string[]
  synced_at?: string | null
  expires_at?: string | null
  note?: string | null
  estimated_monthly_cost: number
  estimated_remaining_after_cost: number
  forecast_year_month: string
}

export default api
