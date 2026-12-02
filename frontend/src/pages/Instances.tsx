import {
  Alert,
  Button,
  Collapse,
  Form,
  Input,
  InputNumber,
  Popconfirm,
  Progress,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
  Modal,
  Card,
  Select,
  Switch,
} from 'antd'
import { useEffect, useMemo, useRef, useState } from 'react'
import dayjs from 'dayjs'
import { regionLabel, regionName } from '../utils/region'
import { Link, useNavigate } from 'react-router-dom'
import api, {
  cachedGet,
  clearGetCache,
  CredentialItem,
  CredentialOut,
  Instance,
  LightsailQuota,
  LightsailQuotaList,
  LightsailQuotaRequest,
  LightsailQuotaRequestList,
  getErrorMessage,
} from '../api/client'
import { useAuth } from '../auth/AuthContext'

const stateColor: Record<string, string> = {
  running: 'green',
  stopped: 'default',
  pending: 'processing',
  stopping: 'orange',
  starting: 'processing',
}

export default function InstancesPage() {
  const { user } = useAuth()
  const navigate = useNavigate()
  const [data, setData] = useState<Instance[]>([])
  const [creds, setCreds] = useState<CredentialItem[]>([])
  const [filterCred, setFilterCred] = useState<number | 'all'>('all')
  const [loading, setLoading] = useState(false)
  const [acting, setActing] = useState<string | null>(null)
  const [limitModal, setLimitModal] = useState<Instance | null>(null)
  const [limitForm] = Form.useForm()
  const [quotas, setQuotas] = useState<LightsailQuota[]>([])
  const [quotaErrors, setQuotaErrors] = useState<string[]>([])
  const [quotaLoading, setQuotaLoading] = useState(false)
  const [quotaOpen, setQuotaOpen] = useState(false)
  const [quotaFetchedAt, setQuotaFetchedAt] = useState<string | null>(null)
  const [quotaLoaded, setQuotaLoaded] = useState(false)
  const quotaRequested = useRef(false)
  const [requests, setRequests] = useState<LightsailQuotaRequest[]>([])
  const [quotaTarget, setQuotaTarget] = useState<{
    credential_id: number
    region: string
    account_label?: string | null
    current: number | null
  } | null>(null)
  const [quotaForm] = Form.useForm()
  const [quotaSubmitting, setQuotaSubmitting] = useState(false)
  const [quotaResult, setQuotaResult] = useState<LightsailQuotaRequest | null>(null)

  const loadCreds = async () => {
    try {
      const res = await api.get<CredentialOut>('/credentials')
      setCreds(res.data.items || [])
    } catch {
      /* ignore */
    }
  }

  const loadQuotas = async (refresh = false, regions: string[] = []) => {
    if (regions.length === 0) {
      setQuotas([])
      setQuotaErrors([])
      setQuotaFetchedAt(null)
      setQuotaLoaded(true)
      return
    }
    setQuotaLoading(true)
    try {
      // 只查有实例的区域；配额独立于实例列表，只有首次进入或点“刷新配额”时才请求。
      const params: Record<string, unknown> = { regions: regions.join(',') }
      if (refresh) params.refresh = true
      const res = await api.get<LightsailQuotaList>('/lightsail/quotas', { params })
      setQuotas(res.data.items || [])
      setQuotaErrors(res.data.errors || [])
      setQuotaFetchedAt(res.data.scanned_at || new Date().toISOString())
      setQuotaLoaded(true)
    } catch (err) {
      setQuotaErrors([getErrorMessage(err)])
    } finally {
      setQuotaLoading(false)
    }
  }

  const loadRequests = async (regions: string[]) => {
    if (regions.length === 0) {
      setRequests([])
      return
    }
    try {
      const res = await api.get<LightsailQuotaRequestList>('/lightsail/quotas/requests', {
        params: { regions: regions.join(',') },
      })
      setRequests(res.data.items || [])
    } catch {
      /* 提额申请状态查询失败不阻塞配额表 */
    }
  }

  const load = async (force = false) => {
    setLoading(true)
    try {
      // 始终请求全部凭证的结果：切换凭证时在本地过滤，可以复用同一份缓存，
      // 避免为「单个凭证」重新扫描所有地区（AWS 实例列表本身不快）。
      const res = await cachedGet<Instance[]>('/instances', { params: force ? { refresh: true } : {} }, force)
      if (force) clearGetCache('/instances')
      const all = res.data
      setData(
        filterCred === 'all'
          ? all
          : all.filter((it) => it.credential_id === filterCred),
      )
    } catch (err) {
      message.error(getErrorMessage(err))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    if (user?.has_credentials) {
      void loadCreds()
      void load()
    }
  }, [user?.has_credentials, filterCred])

  const activeRegions = useMemo(
    () => Array.from(new Set(data.map((it) => it.region))).sort(),
    [data],
  )

  useEffect(() => {
    // 等实例列表拿到后才知道“已开通区域”，只查这些区域；切换凭证筛选不重新查配额。
    if (!user?.has_credentials || quotaLoaded || quotaRequested.current || data.length === 0) return
    quotaRequested.current = true
    void loadQuotas(false, activeRegions)
    void loadRequests(activeRegions)
  }, [user?.has_credentials, quotaLoaded, data.length, activeRegions])

  const quotaRows = useMemo(() => {
    const usage = new Map<string, number>()
    const pairs = new Map<
      string,
      { credential_id: number; account_label?: string | null; region: string }
    >()
    for (const it of data) {
      if (!it.credential_id) continue
      const key = `${it.credential_id}|${it.region}`
      usage.set(key, (usage.get(key) || 0) + (it.vcpu_count ?? 0))
      if (!pairs.has(key)) {
        pairs.set(key, {
          credential_id: it.credential_id,
          account_label: it.account_label,
          region: it.region,
        })
      }
    }
    const quotaMap = new Map(quotas.map((q) => [`${q.credential_id}|${q.region}`, q]))
    const requestMap = new Map<string, LightsailQuotaRequest>()
    for (const req of requests) {
      const key = `${req.credential_id}|${req.region}`
      const prev = requestMap.get(key)
      if (!prev || String(req.last_updated_at || '') >= String(prev.last_updated_at || '')) {
        requestMap.set(key, req)
      }
    }
    return [...pairs.entries()]
      .map(([key, pair]) => {
        const q = quotaMap.get(key)
        return {
          ...pair,
          quota: q?.quota ?? null,
          adjustable: q?.adjustable ?? null,
          error: q?.error ?? null,
          fetched_at: q?.fetched_at ?? null,
          used: usage.get(key) ?? 0,
          pending: !q,
          request: requestMap.get(key) ?? null,
        }
      })
      .filter((row) => filterCred === 'all' || row.credential_id === filterCred)
      .sort((a, b) => a.region.localeCompare(b.region))
  }, [data, quotas, requests, filterCred])

  const quotaSummary = quotaRows
    .filter((q) => q.used > 0)
    .slice(0, 4)
    .map((q) => `${regionName(q.region)} ${q.used}/${q.quota != null ? q.quota : '?'}`)
    .join(' · ')

  const requestStatusText = (status?: string | null) => {
    const labels: Record<string, string> = {
      PENDING: '待处理',
      CASE_OPENED: '审核中（人工）',
      APPROVED: '已批准',
      DENIED: '已拒绝',
      CASE_CLOSED: '工单已关闭',
      NOT_APPROVED: '未批准',
      INVALID_REQUEST: '无效请求',
    }
    return (status && labels[status]) || status || '未知'
  }

  const isRequestActive = (req?: LightsailQuotaRequest | null) =>
    !!req && ['PENDING', 'CASE_OPENED'].includes(req.status || '')

  const openQuotaRequest = (row: {
    credential_id: number
    region: string
    account_label?: string | null
    quota: number | null
  }) => {
    setQuotaResult(null)
    setQuotaTarget({
      credential_id: row.credential_id,
      region: row.region,
      account_label: row.account_label,
      current: row.quota,
    })
    quotaForm.setFieldsValue({
      desired_value: row.quota ? Math.max(row.quota + 1, Math.ceil(row.quota * 2)) : 20,
    })
  }

  const submitQuotaRequest = async () => {
    if (!quotaTarget) return
    try {
      const values = await quotaForm.validateFields()
      const desired = Number(values.desired_value)
      if (quotaTarget.current != null && desired <= quotaTarget.current) {
        message.error(`申请值必须大于当前配额 ${quotaTarget.current} vCPU`)
        return
      }
      setQuotaSubmitting(true)
      const res = await api.post<LightsailQuotaRequest>('/lightsail/quotas/request', {
        credential_id: quotaTarget.credential_id,
        region: quotaTarget.region,
        desired_value: desired,
      })
      setQuotaResult(res.data)
      setRequests((prev) => [...prev.filter((r) => r.id !== res.data.id), res.data])
      message.success('提额申请已提交')
    } catch (err) {
      if ((err as { errorFields?: unknown }).errorFields) return
      message.error(getErrorMessage(err))
    } finally {
      setQuotaSubmitting(false)
    }
  }

  const runAction = async (inst: Instance, action: string) => {
    const key = `${inst.credential_id}/${inst.region}/${inst.name}:${action}`
    setActing(key)
    try {
      const q = { credential_id: inst.credential_id || undefined }
      if (action === 'delete') {
        const res = await api.delete(`/instances/${inst.region}/${inst.name}`, { params: q })
        message.success(res.data.message || '已删除')
      } else if (action === 'change-ip') {
        const res = await api.post(`/instances/${inst.region}/${inst.name}/change-ip`, null, {
          params: q,
        })
        message.success(
          `换 IP 成功：${res.data.old_ip || '-'} → ${res.data.new_ip || res.data.static_ip_name}`,
        )
      } else {
        const res = await api.post(`/instances/${inst.region}/${inst.name}/${action}`, null, {
          params: q,
        })
        message.success(res.data.message || '操作已提交')
      }
      setTimeout(() => void load(true), 1500)
    } catch (err) {
      message.error(getErrorMessage(err))
    } finally {
      setActing(null)
    }
  }

  if (!user?.has_credentials) {
    return (
      <Alert
        type="info"
        showIcon
        message="请先绑定 AWS 凭证"
        description={<Link to="/credentials">前往绑定</Link>}
      />
    )
  }

  return (
    <Space direction="vertical" size="large" style={{ width: '100%' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: 12 }}>
        <Typography.Title level={3} style={{ margin: 0 }}>
          Lightsail 实例列表
        </Typography.Title>
        <Space wrap>
          <Select
            style={{ minWidth: 200 }}
            value={filterCred}
            onChange={setFilterCred}
            options={[
              { value: 'all', label: '全部凭证' },
              ...creds.map((c) => ({
                value: c.id,
                label: `${c.account_label || '凭证'} #${c.id}${c.is_default ? ' (默认)' : ''}`,
              })),
            ]}
          />
          <Button type="primary" onClick={() => navigate('/create')}>
            开通实例
          </Button>
          <Button onClick={() => void load(true)} loading={loading}>
            刷新
          </Button>
        </Space>
      </div>

      <Collapse
        activeKey={quotaOpen ? ['quota'] : []}
        onChange={(keys) => {
          const list = Array.isArray(keys) ? keys : [keys]
          setQuotaOpen(list.includes('quota'))
        }}
        items={[
          {
            key: 'quota',
            label: (
              <Space size={8} wrap>
                <span>Lightsail 实例配额（vCPU / 区域）</span>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {quotaSummary || '暂无使用中的区域'}
                </Typography.Text>
              </Space>
            ),
            extra: (
              <Space size={8} onClick={(e) => e.stopPropagation()}>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {quotaFetchedAt ? `配额更新于 ${dayjs(quotaFetchedAt).format('MM-DD HH:mm')}` : ''}
                </Typography.Text>
                <Button
                  size="small"
                  loading={quotaLoading}
                  onClick={() => {
                    void loadQuotas(true, activeRegions)
                    void loadRequests(activeRegions)
                  }}
                >
                  刷新配额
                </Button>
              </Space>
            ),
            children: (
              <Space direction="vertical" size="small" style={{ width: '100%' }}>
                {quotaErrors.length > 0 && (
                  <Alert
                    type="warning"
                    showIcon
                    message="部分区域配额查询失败"
                    description={quotaErrors.slice(0, 5).join('；')}
                  />
                )}
                <Table
                  size="small"
                  rowKey={(r) => `${r.credential_id}/${r.region}`}
                  dataSource={quotaRows}
                  pagination={false}
                  scroll={{ x: 980, y: 320 }}
                  locale={{ emptyText: '暂无已开通实例的区域' }}
                  columns={[
                    {
                      title: '地区',
                      dataIndex: 'region',
                      width: 220,
                      render: (v: string) => (
                        <span style={{ whiteSpace: 'nowrap' }}>{regionLabel(v)}</span>
                      ),
                    },
                    ...(filterCred === 'all'
                      ? [{ title: '账号', dataIndex: 'account_label', width: 200 }]
                      : []),
                    {
                      title: '配额（vCPU）',
                      dataIndex: 'quota',
                      width: 110,
                      render: (v: number | null, r) =>
                        v != null ? (
                          v
                        ) : (
                          <Tooltip
                            title={
                              r.error
                                ? r.error
                                : r.pending
                                  ? '尚未查询，点「刷新配额」获取'
                                  : 'AWS 未返回配额'
                            }
                          >
                            <span>-</span>
                          </Tooltip>
                        ),
                    },
                    {
                      title: '已用（vCPU）',
                      dataIndex: 'used',
                      width: 110,
                    },
                    {
                      title: '剩余（vCPU）',
                      key: 'remaining',
                      width: 110,
                      render: (_: unknown, r) =>
                        r.quota != null ? Math.max(0, r.quota - (r.used || 0)) : '-',
                    },
                    {
                      title: '使用率',
                      key: 'usage',
                      width: 150,
                      render: (_: unknown, r) => {
                        if (r.pending || r.quota == null || r.quota <= 0) return '-'
                        const percent = Math.min(100, Math.round(((r.used || 0) / r.quota) * 1000) / 10)
                        return (
                          <Progress
                            percent={percent}
                            size="small"
                            status={
                              percent >= 100 ? 'exception' : percent >= 80 ? 'normal' : 'active'
                            }
                          />
                        )
                      },
                    },
                    {
                      title: '说明',
                      key: 'note',
                      render: (_: unknown, r) => {
                        if (r.request) {
                          const status = r.request.status || ''
                          const color =
                            status === 'APPROVED'
                              ? 'green'
                              : ['DENIED', 'NOT_APPROVED', 'INVALID_REQUEST'].includes(status)
                                ? 'red'
                                : status === 'CASE_OPENED'
                                  ? 'blue'
                                  : 'processing'
                          return (
                            <Tooltip
                              title={`申请 ${r.request.id || ''} · ${requestStatusText(status)}${
                                r.request.case_id ? ` · Case ${r.request.case_id}` : ''
                              }`}
                            >
                              <Tag color={color}>{requestStatusText(status)}</Tag>
                            </Tooltip>
                          )
                        }
                        if (r.error) {
                          return (
                            <Tooltip title={r.error}>
                              <Typography.Text type="danger">查询失败</Typography.Text>
                            </Tooltip>
                          )
                        }
                        if (r.pending) {
                          return (
                            <Typography.Text type="secondary">点「刷新配额」获取</Typography.Text>
                          )
                        }
                        return (
                          <Typography.Text type="secondary">
                            {r.adjustable ? '可申请提升' : '固定配额'}
                          </Typography.Text>
                        )
                      },
                    },
                    {
                      title: '操作',
                      key: 'action',
                      width: 110,
                      render: (_: unknown, r) => (
                        <Button
                          size="small"
                          disabled={
                            !r.adjustable || r.pending || !!r.error || isRequestActive(r.request)
                          }
                          onClick={() => openQuotaRequest(r)}
                        >
                          {isRequestActive(r.request) ? '审核中' : '申请提额'}
                        </Button>
                      ),
                    },
                  ]}
                />
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  数据来自 AWS Service Quotas（Lightsail / Instances，单位 vCPU，按区域独立），只显示当前有实例的区域；
                  缓存 30 天，点“刷新配额”强制更新。已用 = 当前实例套餐 vCPU 之和。
                </Typography.Text>
              </Space>
            ),
          },
        ]}
      />

      <Modal
        open={!!quotaTarget}
        title="申请提高 Lightsail 配额"
        okText={quotaResult ? '完成' : '提交申请'}
        cancelText={quotaResult ? '关闭' : '取消'}
        confirmLoading={quotaSubmitting}
        onOk={() => {
          if (quotaResult) {
            setQuotaTarget(null)
            return
          }
          void submitQuotaRequest()
        }}
        onCancel={() => setQuotaTarget(null)}
      >
        {quotaTarget && (
          <Space direction="vertical" size="middle" style={{ width: '100%' }}>
            <Typography.Text>
              {quotaTarget.account_label || `凭证 #${quotaTarget.credential_id}`} ·{' '}
              {regionLabel(quotaTarget.region)}
            </Typography.Text>
            <Typography.Text type="secondary">
              当前配额：{quotaTarget.current != null ? `${quotaTarget.current} vCPU` : '未知'}
              （AWS Instances 配额按 vCPU 计算，账号级别、每区域独立）
            </Typography.Text>
            {quotaResult ? (
              <Alert
                type={
                  quotaResult.status === 'APPROVED'
                    ? 'success'
                    : ['DENIED', 'NOT_APPROVED', 'INVALID_REQUEST'].includes(
                          quotaResult.status || '',
                        )
                      ? 'error'
                      : 'info'
                }
                showIcon
                message={`申请已提交：${requestStatusText(quotaResult.status)}`}
                description={`申请值 ${quotaResult.desired_value ?? '-'} vCPU；请求 ID ${
                  quotaResult.id || '-'
                }${quotaResult.case_id ? `；Support Case ${quotaResult.case_id}` : ''}。审批通过后点「刷新配额」查看新额度。`}
              />
            ) : (
              <Form form={quotaForm} layout="vertical">
                <Form.Item
                  label="申请提高到（vCPU）"
                  name="desired_value"
                  rules={[
                    { required: true, message: '请输入目标配额' },
                    {
                      validator: (_, value) =>
                        quotaTarget.current != null && Number(value) <= quotaTarget.current
                          ? Promise.reject(
                              new Error(`必须大于当前配额 ${quotaTarget.current} vCPU`),
                            )
                          : Promise.resolve(),
                    },
                  ]}
                >
                  <InputNumber min={1} step={1} style={{ width: '100%' }} />
                </Form.Item>
                <Alert
                  type="info"
                  showIcon
                  message="提交后由 AWS 审核"
                  description="幅度较小的申请通常自动批准；较大幅度可能转 AWS Support 人工评估。审核结果会显示在上方配额表的“说明”列。"
                />
              </Form>
            )}
          </Space>
        )}
      </Modal>

      <Card>
        <Table
          rowKey={(r) => `${r.credential_id}/${r.region}/${r.name}`}
          loading={loading}
          dataSource={data}
          scroll={{ x: 1400 }}
          columns={[
            {
              title: '名称',
              width: 180,
              dataIndex: 'name',
              render: (name: string, row) => (
                <Link
                  style={{ whiteSpace: 'nowrap' }}
                  to={`/instances/${row.region}/${name}?credential_id=${row.credential_id || ''}`}
                >
                  {name}
                </Link>
              ),
            },
            {
              title: 'AWS 账号',
              width: 190,
              render: (_, row) => (
                <span style={{ whiteSpace: 'nowrap' }}>
                  {row.account_label || (row.credential_id ? `#${row.credential_id}` : '-')}
                </span>
              ),
            },
            { title: '地区', dataIndex: 'region', width: 210, render: (v: string) => <span style={{ whiteSpace: 'nowrap' }}>{regionLabel(v)}</span> },
            {
              title: '状态',
              dataIndex: 'state',
              width: 110,
              render: (s: string) => <Tag style={{ whiteSpace: 'nowrap' }} color={stateColor[s] || 'default'}>{s}</Tag>,
            },
            {
              title: '公网 IP',
              dataIndex: 'public_ip',
              width: 190,
              render: (ip: string, row) => (
                <span style={{ whiteSpace: 'nowrap' }}>
                  {ip || '-'}
                  {row.is_static_ip ? <Tag style={{ marginLeft: 6 }}>静态</Tag> : null}
                </span>
              ),
            },
            {
              title: '当月流量',
              width: 130,
              render: (_, row) => {
                const t = row.traffic
                if (!t) return '-'
                return (
                  <span style={{ color: t.over_limit ? '#cf1322' : undefined }}>
                    {t.total_gb} GB
                    {t.over_limit ? ' 超限' : ''}
                  </span>
                )
              },
            },
            {
              title: '超限关机',
              width: 90,
              render: (_, row) =>
                row.auto_stop_on_limit ? <Tag color="orange">开</Tag> : <Tag>关</Tag>,
            },
            {
              title: '操作',
              width: 340,
              fixed: 'right',
              render: (_, row) => {
                const busy = (action: string) =>
                  acting === `${row.credential_id}/${row.region}/${row.name}:${action}`
                return (
                  <Space wrap size="small">
                    <Button
                      size="small"
                      disabled={row.state === 'running'}
                      loading={busy('start')}
                      onClick={() => void runAction(row, 'start')}
                    >
                      开机
                    </Button>
                    <Button
                      size="small"
                      disabled={row.state === 'stopped'}
                      loading={busy('stop')}
                      onClick={() => void runAction(row, 'stop')}
                    >
                      关机
                    </Button>
                    <Popconfirm
                      title="确认一键更换静态 IP？"
                      description="将分配新静态 IP，并释放旧静态 IP。"
                      onConfirm={() => void runAction(row, 'change-ip')}
                    >
                      <Button size="small" loading={busy('change-ip')}>
                        换 IP
                      </Button>
                    </Popconfirm>
                    <Button
                      size="small"
                      onClick={() => {
                        setLimitModal(row)
                        limitForm.setFieldsValue({
                          monthly_limit_gb: row.monthly_limit_gb,
                          auto_stop_on_limit: !!row.auto_stop_on_limit,
                          note: row.note,
                        })
                      }}
                    >
                      限额
                    </Button>
                    <Popconfirm
                      title="确认删除实例？"
                      description="将删除实例并释放关联静态 IP，不可恢复。"
                      onConfirm={() => void runAction(row, 'delete')}
                    >
                      <Button size="small" danger loading={busy('delete')}>
                        删除
                      </Button>
                    </Popconfirm>
                  </Space>
                )
              },
            },
          ]}
        />
      </Card>

      <Modal
        title={limitModal ? `限额与超限策略 - ${limitModal.name}` : '设置'}
        open={!!limitModal}
        onCancel={() => setLimitModal(null)}
        onOk={async () => {
          if (!limitModal) return
          const values = await limitForm.validateFields()
          try {
            await api.patch(
              `/instances/${limitModal.region}/${limitModal.name}/settings`,
              values,
              { params: { credential_id: limitModal.credential_id || undefined } },
            )
            message.success('已保存')
            setLimitModal(null)
            void load()
          } catch (err) {
            message.error(getErrorMessage(err))
          }
        }}
      >
        <Form form={limitForm} layout="vertical">
          <Form.Item
            name="monthly_limit_gb"
            label="月流量限额（GB）"
            tooltip="基于 NetworkIn+Out 估算。清空表示不单独限制。"
          >
            <InputNumber min={0} step={1} style={{ width: '100%' }} placeholder="例如 1024" />
          </Form.Item>
          <Form.Item
            name="auto_stop_on_limit"
            label="超限后自动关机"
            valuePropName="checked"
            extra="默认关闭：仅告警。勾选后，采集任务发现超限且实例运行中时会自动 stop。"
          >
            <Switch checkedChildren="开启" unCheckedChildren="仅告警" />
          </Form.Item>
          <Form.Item name="note" label="备注">
            <Input.TextArea rows={2} />
          </Form.Item>
        </Form>
      </Modal>
    </Space>
  )
}
