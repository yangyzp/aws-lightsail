import { Alert, Button, Card, Col, Form, Input, InputNumber, Modal, Row, Select, Space, Statistic, Switch, Table, Tag, Tooltip, Typography, message } from 'antd'
import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import api, { cachedGet, clearGetCache, CredentialItem, CredentialOut, RegionTrafficSetting, TrafficSummary, getErrorMessage } from '../api/client'
import { useAuth } from '../auth/AuthContext'
import { regionLabel } from '../utils/region'

export default function TrafficPage() {
  const { user } = useAuth()
  const [data, setData] = useState<TrafficSummary | null>(null)
  const [creds, setCreds] = useState<CredentialItem[]>([])
  const [filterCred, setFilterCred] = useState<number | 'all'>('all')
  const [loading, setLoading] = useState(false)
  const [syncing, setSyncing] = useState(false)
  const [regionSettings, setRegionSettings] = useState<RegionTrafficSetting[]>([])
  const [regionModal, setRegionModal] = useState<{ region: string; credential_id: number; account_label?: string | null } | null>(null)
  const [regionForm] = Form.useForm()

  const load = async (force = false) => {
    setLoading(true)
    try {
      const params = filterCred === 'all' ? {} : { credential_id: filterCred }
      const res = await cachedGet<TrafficSummary>('/traffic/summary', { params }, force)
      setData(res.data)
    } catch (err) {
      message.error(getErrorMessage(err))
    } finally {
      setLoading(false)
    }
  }

  const loadRegionSettings = async () => {
    try {
      const res = await cachedGet<RegionTrafficSetting[]>('/traffic/region-settings')
      setRegionSettings(res.data || [])
    } catch {
      /* ignore */
    }
  }

  useEffect(() => {
    if (user?.has_credentials) {
      void (async () => {
        try {
          const res = await api.get<CredentialOut>('/credentials')
          setCreds(res.data.items || [])
        } catch {
          /* ignore */
        }
      })()
      void load()
      void loadRegionSettings()
    }
  }, [user?.has_credentials, filterCred])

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

  const totalAll = (data?.by_region || []).reduce((s, r) => s + r.total_gb, 0)
  const autoStopCount = (data?.instances || []).filter((i) => i.over_limit && i.auto_stop_on_limit).length

  return (
    <Space direction="vertical" size="large" style={{ width: '100%' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <Typography.Title level={3} style={{ margin: 0 }}>
          流量监控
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
                label: `${c.account_label || '凭证'} #${c.id}`,
              })),
            ]}
          />
          <Button
            type="primary"
            loading={syncing}
            onClick={async () => {
              setSyncing(true)
              try {
                const res = await api.post('/traffic/sync')
                message.success(res.data.message || '同步完成')
                clearGetCache('/traffic')
                await load(true)
              } catch (err) {
                message.error(getErrorMessage(err))
              } finally {
                setSyncing(false)
              }
            }}
          >
            立即同步
          </Button>
          <Button onClick={() => void load(true)} loading={loading}>
            刷新
          </Button>
        </Space>
      </div>

      <Alert
        type="warning"
        showIcon
        message={data?.note || '流量基于 Lightsail 指标估算，与账单可能存在差异'}
        description={
          <>
            统计月份（UTC）：{data?.year_month || '-'}。免费额度与预计剩余均按 UTC 自然月外推（北京时间每月 1 日 08:00 起算）。默认仅告警；仅当实例勾选「超限自动关机」时才会 stop。
            {autoStopCount > 0 ? ` 当前有 ${autoStopCount} 台超限且已开启自动关机。` : ''}
          </>
        }
      />

      <Row gutter={[16, 16]}>
        <Col xs={24} sm={6}>
          <Card>
            <Statistic title="预计月底免费流量" value={Number((data?.projected_free_gb || 0).toFixed(2))} suffix="GB" />
          </Card>
        </Col>
        <Col xs={24} sm={6}>
          <Card>
            <Statistic title="全部地区总流量" value={Number(totalAll.toFixed(2))} suffix="GB" />
          </Card>
        </Col>
        <Col xs={24} sm={6}>
          <Card>
            <Statistic
              title={
                <Tooltip title="本月有流量记录的实例数，含本月已删除的实例">
                  <span>本月记录实例数</span>
                </Tooltip>
              }
              value={data?.instances.length || 0}
            />
          </Card>
        </Col>
        <Col xs={24} sm={6}>
          <Card>
            <Statistic
              title="超限实例"
              value={(data?.instances || []).filter((i) => i.over_limit).length}
              valueStyle={{
                color: (data?.instances || []).some((i) => i.over_limit) ? '#cf1322' : undefined,
              }}
            />
          </Card>
        </Col>
      </Row>

      <Card title="按地区汇总（同区多机相加）">
        <Table
          rowKey={(r) => `${r.credential_id}/${r.region}`}
          loading={loading}
          dataSource={data?.by_region || []}
          pagination={false}
          columns={[
            { title: '地区', dataIndex: 'region', width: 200, render: (v: string) => <span style={{ whiteSpace: 'nowrap' }}>{regionLabel(v)}</span> },
            {
              title: 'AWS 账号',
              dataIndex: 'account_label',
              render: (v: string | null, row) => v || `#${row.credential_id}`,
            },
            {
              title: (
                <Tooltip title="本月有流量记录的实例数，含本月已删除的实例">
                  <span>本月记录实例数</span>
                </Tooltip>
              ),
              dataIndex: 'instance_count',
              width: 130,
            },
            {
              title: (
                <Tooltip title="实时从 Lightsail 查询的现存实例数（60 秒缓存）">
                  <span>现存实例数</span>
                </Tooltip>
              ),
              dataIndex: 'live_instance_count',
              width: 110,
              render: (v: number | null | undefined) => (v == null ? '-' : v),
            },
            {
              title: '预计月底免费流量 (GB)',
              dataIndex: 'projected_free_gb',
              render: (v: number) => <b>{v}</b>,
            },
            {
              title: (
                <Tooltip title="本月已累计的 NetworkIn + NetworkOut">
                  <span>已用流量 (GB)</span>
                </Tooltip>
              ),
              dataIndex: 'total_gb',
              render: (v: number) => <b>{v}</b>,
            },
            {
              title: (
                <Tooltip title="按 UTC 自然月外推（北京时间每月 1 日 08:00 起算）：用本月平均速度推算月底用量，再与预计月底免费额度相减；负数表示按当前速度会超标">
                  <span>预计月底剩余流量 (GB)</span>
                </Tooltip>
              ),
              dataIndex: 'projected_remaining_gb',
              width: 190,
              render: (v: number) => (
                <b style={{ color: v < 0 ? '#cf1322' : undefined }}>{v}</b>
              ),
            },
            {
              title: '限额策略',
              width: 100,
              render: (_, row) => {
                const setting = regionSettings.find(
                  (s) => s.credential_id === row.credential_id && s.region === row.region,
                )
                return setting?.auto_stop_on_limit ? <Tag color="orange">开启</Tag> : <Tag>关闭</Tag>
              },
            },
            {
              title: '操作',
              width: 80,
              render: (_, row) => (
                <Button
                  size="small"
                  onClick={() => {
                    const setting = regionSettings.find(
                      (s) => s.credential_id === row.credential_id && s.region === row.region,
                    )
                    setRegionModal({ region: row.region, credential_id: row.credential_id, account_label: row.account_label })
                    regionForm.setFieldsValue({
                      monthly_limit_gb: setting?.monthly_limit_gb,
                      auto_stop_on_limit: !!setting?.auto_stop_on_limit,
                      note: setting?.note,
                    })
                  }}
                >
                  限额
                </Button>
              ),
            },
          ]}
        />
      </Card>

      <Card
        style={{ marginTop: 16 }}
        title={
          <Tooltip title="把同一地区不同 AWS 账号的流量和免费额度合并，再按本月平均速度外推到月底">
            <span>流量预估表（同区域跨账号汇总）</span>
          </Tooltip>
        }
      >
        <Table
          rowKey="region"
          loading={loading}
          dataSource={data?.region_forecast || []}
          pagination={false}
          columns={[
            {
              title: '地区',
              dataIndex: 'region',
              width: 220,
              render: (v: string, row) => (
                <Tooltip title={`${row.account_count} 个 AWS 账号合并计算`}>
                  <span style={{ whiteSpace: 'nowrap' }}>{regionLabel(v)}</span>
                </Tooltip>
              ),
            },
            {
              title: '现存实例数',
              dataIndex: 'live_instance_count',
              width: 110,
              render: (v: number | null | undefined) => (v == null ? '-' : v),
            },
            {
              title: '预计月底免费流量 (GB)',
              dataIndex: 'projected_free_gb',
              render: (v: number) => <b>{v}</b>,
            },
            {
              title: '已用流量 (GB)',
              dataIndex: 'total_gb',
              render: (v: number) => <b>{v}</b>,
            },
            {
              title: (
                <Tooltip title="按 UTC 自然月外推（北京时间每月 1 日 08:00 起算）：把同一地区各账号的已用与额度合并后，按本月平均速度推算月底用量，再与合并额度相减；负数表示按当前速度会超标">
                  <span>预计月底剩余流量 (GB)</span>
                </Tooltip>
              ),
              dataIndex: 'projected_remaining_gb',
              width: 200,
              render: (v: number) => (
                <b style={{ color: v < 0 ? '#cf1322' : undefined }}>{v}</b>
              ),
            },
          ]}
        />
      </Card>

      <Modal
        title={regionModal ? `地区限额与超限策略 - ${regionLabel(regionModal.region)} (${regionModal.account_label || `#${regionModal.credential_id}`})` : '地区限额'}
        open={!!regionModal}
        onCancel={() => setRegionModal(null)}
        onOk={async () => {
          if (!regionModal) return
          const values = await regionForm.validateFields()
          try {
            await api.patch(`/traffic/region-settings/${regionModal.region}`, values, {
              params: { credential_id: regionModal.credential_id },
            })
            message.success('已保存')
            setRegionModal(null)
            clearGetCache('/traffic/region-settings')
            await loadRegionSettings()
          } catch (err) {
            message.error(getErrorMessage(err))
          }
        }}
      >
        <Form form={regionForm} layout="vertical">
          <Form.Item name="monthly_limit_gb" label="地区月流量限额（GB）">
            <InputNumber min={0} step={1} style={{ width: '100%' }} placeholder="例如 3600" />
          </Form.Item>
          <Form.Item
            name="auto_stop_on_limit"
            label="地区超限后自动关机"
            valuePropName="checked"
            extra="启用后，采集任务发现该凭证该地区总流量超过限额时，会关闭该地区全部运行中实例。"
          >
            <Switch checkedChildren="开启" unCheckedChildren="仅告警" />
          </Form.Item>
          <Form.Item name="note" label="备注">
            <Input.TextArea rows={2} />
          </Form.Item>
        </Form>
      </Modal>

      <Card title="按实例明细">
        <Table
          rowKey={(r) => `${r.credential_id}/${r.region}/${r.name}`}
          loading={loading}
          dataSource={data?.instances || []}
          columns={[
            {
              title: '账号',
              width: 120,
              render: (_, r) => r.account_label || (r.credential_id ? `#${r.credential_id}` : '-'),
            },
            { title: '地区', dataIndex: 'region', width: 200, render: (v: string) => <span style={{ whiteSpace: 'nowrap' }}>{regionLabel(v)}</span> },
            { title: '实例', dataIndex: 'name' },
            { title: '入站 GB', dataIndex: 'in_gb', width: 90 },
            { title: '出站 GB', dataIndex: 'out_gb', width: 90 },
            { title: '合计 GB', dataIndex: 'total_gb', width: 90 },
            {
              title: '限额 GB',
              dataIndex: 'limit_gb',
              width: 90,
              render: (v) => (v == null ? '-' : v),
            },
            {
              title: '超限',
              dataIndex: 'over_limit',
              width: 80,
              render: (v: boolean) =>
                v ? <Tag color="red">超限</Tag> : <Tag color="green">正常</Tag>,
            },
            {
              title: '自动关机',
              dataIndex: 'auto_stop_on_limit',
              width: 90,
              render: (v: boolean) => (v ? <Tag color="orange">开</Tag> : <Tag>关</Tag>),
            },
          ]}
        />
      </Card>
    </Space>
  )
}
