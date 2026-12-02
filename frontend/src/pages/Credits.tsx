import { Alert, Button, Card, Form, Input, Modal, Popconfirm, Select, Space, Switch, Table, Tag, Tooltip, Typography, message } from 'antd'
import { GiftOutlined } from '@ant-design/icons'
import { useEffect, useState } from 'react'
import dayjs from 'dayjs'
import api, { CredentialItem, CredentialOut, Credit, clearGetCache, cachedGet, getErrorMessage } from '../api/client'
import { useAuth } from '../auth/AuthContext'

const money = (v?: number | null) => (v == null ? '-' : `${Number(v) < 0 ? '-' : ''}$${Math.abs(Number(v)).toFixed(2)}`)

const helpTitle = (text: string, tip: string) => (
  <Tooltip title={tip}>
    <span style={{ borderBottom: '1px dotted #999', cursor: 'help' }}>{text}</span>
  </Tooltip>
)

const statusTag = (status?: string | null) => {
  if (!status) return <Tag>未同步</Tag>
  const normalized = status.toUpperCase()
  if (normalized === 'ENABLED' || normalized === 'ACTIVE') return <Tag color="green">可用</Tag>
  if (normalized === 'DISABLED') return <Tag>已停用</Tag>
  return <Tag>{status}</Tag>
}

const accountKey = (credit: Credit) => credit.account_id?.trim() || `credential:${credit.credential_id}`

export default function CreditsPage() {
  const { user } = useAuth()
  const [credentials, setCredentials] = useState<CredentialItem[]>([])
  const [credits, setCredits] = useState<Credit[]>([])
  const [loading, setLoading] = useState(true)
  const [syncing, setSyncing] = useState(false)
  const [accountFilter, setAccountFilter] = useState('all')
  const [showUsed, setShowUsed] = useState(false)
  const [redeemOpen, setRedeemOpen] = useState(false)
  const [redeeming, setRedeeming] = useState(false)
  const [redeemForm] = Form.useForm()

  const load = async (force = false, indicateLoading = true, refreshCost = false) => {
    if (refreshCost) clearGetCache('/credentials/credits')
    if (indicateLoading) setLoading(true)
    try {
      const [credRes, creditRes] = await Promise.all([
        cachedGet<CredentialOut>('/credentials'),
        cachedGet<Credit[]>('/credentials/credits', refreshCost ? { params: { refresh: true } } : undefined, force),
      ])
      setCredentials(credRes.data.items || [])
      setCredits(creditRes.data || [])
    } catch (err) {
      message.error(getErrorMessage(err))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { void load() }, [user?.has_credentials])

  useEffect(() => {
    if (accountFilter === 'all') return
    const base = showUsed ? credits : credits.filter((credit) => Number(credit.remaining_amount || 0) > 0)
    if (!base.some((credit) => accountKey(credit) === accountFilter)) setAccountFilter('all')
  }, [accountFilter, credits, showUsed])

  const syncAws = async () => {
    setSyncing(true)
    try {
      const res = await api.post<{ synced: number; errors: { error?: string }[] }>('/credentials/credits/sync')
      clearGetCache('/credentials/credits')
      await load(true, false, true)
      const errors = res.data.errors || []
      if (errors.length) {
        message.warning(`已同步 ${res.data.synced} 张抵扣券，${errors.length} 个账号同步失败：${errors[0]?.error || '未知错误'}`)
      } else {
        message.success(`已从 AWS 同步 ${res.data.synced} 张抵扣券`)
      }
    } catch (err) {
      message.error(getErrorMessage(err))
    } finally {
      setSyncing(false)
    }
  }

  const accountLabels = new Map<string, string>()
  const accountCounts = new Map<string, number>()
  const baseCredits = showUsed ? credits : credits.filter((credit) => Number(credit.remaining_amount || 0) > 0)
  baseCredits.forEach((credit) => {
    const key = accountKey(credit)
    accountCounts.set(key, (accountCounts.get(key) || 0) + 1)
    if (!accountLabels.has(key)) {
      accountLabels.set(key, credit.account_label || credit.account_id || `凭证 #${credit.credential_id}`)
    }
  })
  const accountOptions = [
    { value: 'all', label: `全部账号（${baseCredits.length} 张）` },
    ...[...accountLabels.entries()]
      .sort((a, b) => a[1].localeCompare(b[1], 'zh-CN'))
      .map(([value, label]) => ({ value, label: `${label}（${accountCounts.get(value) || 0} 张）` })),
  ]
  const visibleCredits = accountFilter === 'all' ? baseCredits : baseCredits.filter((credit) => accountKey(credit) === accountFilter)

  const lastSynced = visibleCredits.reduce<string | null>((latest, credit) => {
    if (!credit.synced_at) return latest
    if (!latest || dayjs(credit.synced_at).isAfter(dayjs(latest))) return credit.synced_at
    return latest
  }, null)

  if (!user?.has_credentials) {
    return <Alert type="info" showIcon message="请先绑定 AWS 凭证" />
  }

  return (
    <Space direction="vertical" size="large" style={{ width: '100%' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <Typography.Title level={3} style={{ margin: 0 }}>服务抵扣券</Typography.Title>
        <Space>
          <Space size={6}>
            <Typography.Text type="secondary">显示已用完</Typography.Text>
            <Switch size="small" checked={showUsed} onChange={setShowUsed} />
          </Space>
          <Select
            style={{ width: 240 }}
            value={accountFilter}
            onChange={setAccountFilter}
            options={accountOptions}
            placeholder="全部账号"
          />
          <Button type="primary" onClick={() => void syncAws()} loading={syncing}>同步 AWS</Button>
          <Button onClick={() => void load(true, true, true)} loading={loading}>刷新</Button>
        </Space>
      </div>
      <Alert
        type="info"
        showIcon
        message="余额以 AWS 为准：点击“同步 AWS”通过账单接口刷新，不再按月自动估算扣减"
        description="截至上次结算已用 = 只统计已出账账单的累计抵扣金额（下方标明结算到的账单月份）；当前剩余是 AWS 已结算后的余额；预计已用和预计剩余含未出账（在途）费用；预计月费用 = 该账号本月预计总费用（实例费 + 流量超额费估算），按到期顺序由各券承担，合计不足时缺口记到第一张仍有余额的券上（不按余额截断）；预计抵扣后 = 当前剩余 − 预计月费用，负数表示需要补充。"
      />
      <Card
        title={`已录入抵扣券（${visibleCredits.length}）`}
        extra={lastSynced ? `最近同步：${dayjs(lastSynced).format('YYYY-MM-DD HH:mm')}` : '尚未与 AWS 同步'}
        loading={loading}
      >
        <Button
          type="primary"
          icon={<GiftOutlined />}
          onClick={() => {
            const preferred = accountFilter === 'all'
              ? credentials[0]?.id
              : credentials.find((c) => (c.account_id?.trim() || `credential:${c.id}`) === accountFilter)?.id
            redeemForm.resetFields()
            redeemForm.setFieldsValue({ credential_id: preferred ?? credentials[0]?.id })
            setRedeemOpen(true)
          }}
          style={{ marginBottom: 16 }}
        >添加抵扣券</Button>
        <Table
          rowKey="id"
          dataSource={visibleCredits}
          pagination={false}
          scroll={{ x: 1810 }}
          columns={[
            { title: 'AWS 账号', width: 180, render: (_: unknown, r: Credit) => r.account_label || r.account_id },
            {
              title: '抵扣券',
              width: 300,
              render: (_: unknown, r: Credit) => (
                <div>
                  <div>{r.name || r.credit_id}</div>
                  {(r.aws_credit_id || r.applicable_products?.length) && (
                    <div style={{ fontSize: 12, color: '#888' }}>
                      {r.aws_credit_id ? `ID ${r.aws_credit_id}` : ''}
                      {r.aws_credit_id && r.applicable_products?.length ? ' · ' : ''}
                      {r.applicable_products?.length ? (
                        <Tooltip title={r.applicable_products.join('、')}>适用服务 {r.applicable_products.length} 项</Tooltip>
                      ) : null}
                    </div>
                  )}
                </div>
              ),
            },
            { title: '总金额', width: 100, dataIndex: 'total_amount', render: (v: number) => money(v) },
            {
              title: helpTitle('截至上次结算已用', '只统计已经出账（isEstimatedBill=false）的账单；下方标明已结算到的账单月份'),
              width: 150,
              dataIndex: 'settled_used',
              render: (v: number | null, r: Credit) => (
                <div>
                  <div>{money(v ?? r.used_amount)}</div>
                  <div style={{ fontSize: 12, color: '#8c8c8c' }}>
                    {r.settled_through ? `结算至 ${r.settled_through}` : '暂无结算明细'}
                  </div>
                </div>
              ),
            },
            {
              title: helpTitle('当前剩余', 'AWS 已出账账单结算后的剩余余额（remainingAmount）'),
              width: 110,
              dataIndex: 'remaining_amount',
              render: (v: number) => money(v),
            },
            {
              title: helpTitle('预计已用', '含本月尚未出账（在途）费用的预计已用金额（总金额 − 预计剩余）'),
              width: 110,
              dataIndex: 'estimated_used',
              render: (v: number | null) => money(v),
            },
            {
              title: helpTitle('预计剩余', '含本月尚未出账（在途）费用的预计余额（estimatedAmount）'),
              width: 110,
              dataIndex: 'estimated_remaining',
              render: (v: number | null) => money(v),
            },
            { title: '状态', width: 90, dataIndex: 'status', render: (v: string | null) => statusTag(v) },
            {
              title: <Tooltip title="该账号本月预计总费用 = 实例费（按实际存续时段折算，含本月内已删除的实例）+ 流量超额费（按账号+区域+套餐分池、额度按存续小时折算的保守估算）；先到期的券优先承担，所有券合计不足时缺口记到第一张仍有余额的券上，因此该券可能显示完整的月费用"><span>预计月费用</span></Tooltip>,
              width: 110,
              dataIndex: 'estimated_monthly_cost',
              render: (v: number) => money(v),
            },
            {
              title: helpTitle('预计抵扣后', '预计抵扣后 = 当前剩余 − 预计月费用；负数表示这张券（连同同账号其它券）不足以覆盖本月费用，需要补充'),
              width: 110,
              dataIndex: 'estimated_remaining_after_cost',
              render: (v: number) => (
                <span style={{ color: v < 0 ? '#cf1322' : undefined }}>{money(v)}</span>
              ),
            },
            { title: '到期时间', width: 110, dataIndex: 'expires_at', render: (v: string | null) => v ? dayjs(v).format('YYYY-MM-DD') : '-' },
            {
              title: '操作',
              width: 100,
              render: (_: unknown, r: Credit) => (
                <Space>
                  <Popconfirm title="确认删除抵扣券？" onConfirm={async () => { try { await api.delete(`/credentials/credits/${r.id}`); clearGetCache('/credentials/credits'); await load(true) } catch (err) { message.error(getErrorMessage(err)) } }}>
                    <Button size="small" danger>删除</Button>
                  </Popconfirm>
                </Space>
              ),
            },
          ]}
        />
      </Card>
      <Modal
        title="添加抵扣券"
        open={redeemOpen}
        confirmLoading={redeeming}
        okText="添加"
        onCancel={() => setRedeemOpen(false)}
        onOk={async () => {
          setRedeeming(true)
          try {
            const values = await redeemForm.validateFields()
            const res = await api.post<{ message: string; synced: number; errors: { error?: string }[] }>(
              '/credentials/credits/redeem',
              { ...values, promo_code: values.promo_code.trim() },
            )
            const errors = res.data.errors || []
            if (res.data.synced > 0) {
              message.success(`添加成功，已同步 ${res.data.synced} 张抵扣券`)
            } else if (errors.length) {
              message.warning(`添加成功，但同步券列表失败：${errors[0]?.error || '未知错误'}，请稍后点“同步 AWS”`)
            } else {
              message.success('添加成功。AWS 入账可能有延迟，若列表暂未显示，请稍后点“同步 AWS”')
            }
            setRedeemOpen(false)
            clearGetCache('/credentials/credits')
            void load(true, false, true)
          } catch (err) {
            if ((err as { errorFields?: unknown }).errorFields) return
            message.error(getErrorMessage(err))
          } finally {
            setRedeeming(false)
          }
        }}
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 16 }}
          message="只需填写抵扣券代码：金额、到期时间和适用服务都由 AWS 券自身决定"
          description="添加时会向 AWS 兑换该代码并自动同步；如果券已经在账号里，直接点「同步 AWS」即可，无需重复添加。"
        />
        <Form form={redeemForm} layout="vertical">
          <Form.Item name="credential_id" label="AWS 账号" rules={[{ required: true, message: '请选择账号' }]}>
            <Select options={credentials.map((c) => ({ value: c.id, label: c.account_label || `#${c.id}` }))} />
          </Form.Item>
          <Form.Item
            name="promo_code"
            label="抵扣券代码"
            rules={[{ required: true, whitespace: true, message: '请输入抵扣券代码' }]}
          >
            <Input placeholder="粘贴 AWS 抵扣券代码" autoComplete="off" maxLength={256} />
          </Form.Item>
        </Form>
      </Modal>
    </Space>
  )
}
