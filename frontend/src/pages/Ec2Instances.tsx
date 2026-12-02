import {
  Alert,
  Button,
  Card,
  Col,
  Input,
  Popconfirm,
  Row,
  Select,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import { ReloadOutlined, SearchOutlined } from '@ant-design/icons'
import dayjs from 'dayjs'
import { regionLabel } from '../utils/region'
import { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import api, {
  cachedGet,
  clearGetCache,
  CredentialItem,
  CredentialOut,
  Ec2Instance,
  Ec2InstanceList,
  getErrorMessage,
} from '../api/client'
import { useAuth } from '../auth/AuthContext'

const stateColor: Record<string, string> = {
  running: 'green',
  stopped: 'default',
  pending: 'processing',
  starting: 'processing',
  stopping: 'orange',
  'shutting-down': 'orange',
  terminated: 'red',
  rebooting: 'processing',
}

const stateText: Record<string, string> = {
  running: '运行中',
  stopped: '已停止',
  pending: '创建中',
  starting: '启动中',
  stopping: '停止中',
  'shutting-down': '终止中',
  terminated: '已终止',
  rebooting: '重启中',
}

function permissionHint(errors: string[]) {
  return errors.some(
    (e) =>
      e.includes('UnauthorizedOperation') ||
      e.includes('not authorized') ||
      e.includes('AuthFailure') ||
      e.includes('AccessDenied'),
  )
}

export default function Ec2InstancesPage() {
  const { user } = useAuth()
  const [items, setItems] = useState<Ec2Instance[]>([])
  const [errors, setErrors] = useState<string[]>([])
  const [scannedRegions, setScannedRegions] = useState(0)
  const [creds, setCreds] = useState<CredentialItem[]>([])
  const [filterCred, setFilterCred] = useState<number | 'all'>('all')
  const [filterRegion, setFilterRegion] = useState<string>('all')
  const [keyword, setKeyword] = useState('')
  const [loading, setLoading] = useState(false)
  const [acting, setActing] = useState<string | null>(null)

  const loadCreds = async () => {
    try {
      const res = await api.get<CredentialOut>('/credentials')
      setCreds(res.data.items || [])
    } catch {
      /* ignore */
    }
  }

  const load = async (force = false) => {
    setLoading(true)
    try {
      // 与 Lightsail 列表一致：只请求全部凭证，切换凭证在本地过滤，复用缓存。
      const res = await cachedGet<Ec2InstanceList>('/ec2/instances', { params: force ? { refresh: true } : {} }, force)
      if (force) clearGetCache('/ec2/instances')
      const all = res.data
      const allItems = all.items || []
      setItems(
        filterCred === 'all'
          ? allItems
          : allItems.filter((it) => it.credential_id === filterCred),
      )
      setErrors(
        filterCred === 'all'
          ? all.errors || []
          : (all.errors || []).filter(
              (e) => e.startsWith(`凭证#${filterCred}/`) || e.startsWith(`凭证#${filterCred}:`),
            ),
      )
      setScannedRegions(all.scanned_regions || 0)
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
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user?.has_credentials, filterCred])

  const regions = useMemo(
    () => Array.from(new Set(items.map((it) => it.region))).sort(),
    [items],
  )

  useEffect(() => {
    if (filterRegion !== 'all' && !regions.includes(filterRegion)) {
      setFilterRegion('all')
    }
  }, [regions, filterRegion])

  const filtered = useMemo(() => {
    const kw = keyword.trim().toLowerCase()
    return items.filter((it) => {
      if (filterRegion !== 'all' && it.region !== filterRegion) return false
      if (!kw) return true
      return [it.name, it.instance_id, it.public_ip, it.private_ip, it.instance_type]
        .filter(Boolean)
        .some((v) => String(v).toLowerCase().includes(kw))
    })
  }, [items, filterRegion, keyword])

  const runningCount = items.filter((it) => it.state === 'running').length
  const stoppedCount = items.filter((it) => it.state === 'stopped').length

  const removeInstance = async (row: Ec2Instance) => {
    const key = `${row.credential_id}/${row.region}/${row.instance_id}`
    setActing(key)
    try {
      const res = await api.delete(`/ec2/instances/${row.region}/${row.instance_id}`, {
        params: { credential_id: row.credential_id || undefined },
      })
      message.success(res.data.message || '终止请求已提交')
      clearGetCache('/ec2/instances')
      await load(true)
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
        <div>
          <Typography.Title level={3} style={{ margin: 0 }}>
            EC2 实例
          </Typography.Title>
          <Typography.Text type="secondary">
            跨 {scannedRegions || '-'} 个 AWS 区域读取 EC2 实例，共 {items.length} 台。本页仅支持查看与终止（删除）。
          </Typography.Text>
        </div>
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
          <Select
            style={{ minWidth: 160 }}
            value={filterRegion}
            onChange={setFilterRegion}
            showSearch
            options={[
              { value: 'all', label: '全部地区' },
              ...regions.map((r) => ({ value: r, label: regionLabel(r) })),
            ]}
          />
          <Button icon={<ReloadOutlined />} onClick={() => void load(true)} loading={loading}>
            刷新
          </Button>
        </Space>
      </div>

      <Row gutter={[12, 12]}>
        <Col xs={12} sm={12} md={6}>
          <Card size="small">
            <Statistic title="EC2 实例总数" value={items.length} />
          </Card>
        </Col>
        <Col xs={12} sm={12} md={6}>
          <Card size="small">
            <Statistic title="运行中" value={runningCount} valueStyle={{ color: '#3f8600' }} />
          </Card>
        </Col>
        <Col xs={12} sm={12} md={6}>
          <Card size="small">
            <Statistic title="已停止" value={stoppedCount} />
          </Card>
        </Col>
        <Col xs={12} sm={12} md={6}>
          <Card size="small">
            <Statistic title="已扫描区域" value={scannedRegions} />
          </Card>
        </Col>
      </Row>

      {errors.length > 0 && (
        <Alert
          type={items.length ? 'warning' : 'error'}
          showIcon
          message={`有 ${errors.length} 项区域/凭证数据获取失败`}
          description={
            <div>
              <ul style={{ margin: 0, paddingLeft: 18 }}>
                {errors.slice(0, 8).map((err) => (
                  <li key={err}>{err}</li>
                ))}
              </ul>
              {errors.length > 8 && (
                <Typography.Text type="secondary">其余 {errors.length - 8} 项已省略</Typography.Text>
              )}
              {permissionHint(errors) && (
                <Typography.Paragraph type="secondary" style={{ margin: '8px 0 0' }}>
                  需要的 IAM 权限：ec2:DescribeRegions、ec2:DescribeInstances、
                  ec2:DescribeInstanceAttribute、ec2:TerminateInstances。
                </Typography.Paragraph>
              )}
            </div>
          }
        />
      )}

      <Card>
        <div style={{ marginBottom: 12, display: 'flex', justifyContent: 'space-between', gap: 12 }}>
          <Input
            allowClear
            prefix={<SearchOutlined />}
            placeholder="按名称 / 实例 ID / IP / 类型搜索"
            value={keyword}
            onChange={(e) => setKeyword(e.target.value)}
            style={{ maxWidth: 380 }}
          />
          <Typography.Text type="secondary">
            实例数据来自 AWS EC2 API，页面缓存 10 分钟
          </Typography.Text>
        </div>
        <Table
          rowKey={(r) => `${r.credential_id}/${r.region}/${r.instance_id}`}
          loading={loading}
          dataSource={filtered}
          scroll={{ x: 1500 }}
          locale={{
            emptyText: loading ? '正在读取…' : '未发现 EC2 实例',
          }}
          pagination={{ defaultPageSize: 20, showSizeChanger: true, showTotal: (t) => `共 ${t} 台` }}
          columns={[
            {
              title: '名称 / 实例 ID',
              width: 250,
              render: (_, row) => (
                <div>
                  <div style={{ fontWeight: 500, whiteSpace: 'nowrap' }}>
                    {row.name || <span style={{ color: '#999' }}>（无名称）</span>}
                  </div>
                  <Typography.Text
                    type="secondary"
                    style={{ fontSize: 12, whiteSpace: 'nowrap' }}
                    copyable={{ text: row.instance_id }}
                  >
                    {row.instance_id}
                  </Typography.Text>
                </div>
              ),
            },
            {
              title: '地区',
              dataIndex: 'region',
              width: 200,
              render: (v: string) => <span style={{ whiteSpace: 'nowrap' }}>{regionLabel(v)}</span>,
            },
            {
              title: '状态',
              dataIndex: 'state',
              width: 110,
              render: (s: string) => (
                <Tag style={{ whiteSpace: 'nowrap' }} color={stateColor[s] || 'default'}>
                  {stateText[s] || s}
                </Tag>
              ),
            },
            {
              title: '平台',
              dataIndex: 'platform',
              width: 100,
              render: (p: string) =>
                p === 'windows' ? <Tag color="blue">Windows</Tag> : <Tag>Linux</Tag>,
            },
            {
              title: '实例类型',
              dataIndex: 'instance_type',
              width: 130,
              render: (v: string) => <span style={{ whiteSpace: 'nowrap' }}>{v || '-'}</span>,
            },
            {
              title: '公网 IP',
              dataIndex: 'public_ip',
              width: 170,
              render: (ip: string) =>
                ip ? (
                  <Typography.Text copyable={{ text: ip }} style={{ whiteSpace: 'nowrap' }}>
                    {ip}
                  </Typography.Text>
                ) : (
                  '-'
                ),
            },
            {
              title: '私网 IP',
              dataIndex: 'private_ip',
              width: 170,
              render: (ip: string) =>
                ip ? (
                  <Typography.Text copyable={{ text: ip }} style={{ whiteSpace: 'nowrap' }}>
                    {ip}
                  </Typography.Text>
                ) : (
                  '-'
                ),
            },
            {
              title: '可用区',
              dataIndex: 'availability_zone',
              width: 150,
              render: (v: string) => <span style={{ whiteSpace: 'nowrap' }}>{v || '-'}</span>,
            },
            {
              title: '启动时间',
              dataIndex: 'launch_time',
              width: 170,
              render: (v: string) =>
                v ? <span style={{ whiteSpace: 'nowrap' }}>{dayjs(v).format('YYYY-MM-DD HH:mm')}</span> : '-',
            },
            {
              title: 'AWS 账号',
              width: 170,
              render: (_, row) => (
                <span style={{ whiteSpace: 'nowrap' }}>
                  {row.account_label || (row.credential_id ? `#${row.credential_id}` : '-')}
                </span>
              ),
            },
            {
              title: '操作',
              width: 110,
              fixed: 'right',
              render: (_, row) => {
                const busy = acting === `${row.credential_id}/${row.region}/${row.instance_id}`
                return (
                  <Popconfirm
                    title="确认终止该 EC2 实例？"
                    description={
                      <div style={{ maxWidth: 300 }}>
                        <div>
                          实例：{row.name || row.instance_id}（{row.instance_id}）
                        </div>
                        <div>
                          地区：{regionLabel(row.region)}，类型：{row.instance_type || '-'}
                        </div>
                        <div>终止后不可恢复，实例存储（Instance Store）数据将丢失。</div>
                      </div>
                    }
                    okText="终止实例"
                    okButtonProps={{ danger: true }}
                    cancelText="取消"
                    onConfirm={() => void removeInstance(row)}
                  >
                    <Button size="small" danger loading={busy}>
                      删除
                    </Button>
                  </Popconfirm>
                )
              },
            },
          ]}
        />
      </Card>
    </Space>
  )
}
