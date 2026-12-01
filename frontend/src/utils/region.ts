// AWS 区域中文名映射。用于所有需要展示 region 的页面/表格/下拉框。
const REGION_NAMES: Record<string, string> = {
  'us-east-1': '美国东部（弗吉尼亚北部）',
  'us-east-2': '美国东部（俄亥俄）',
  'us-west-1': '美国西部（加利福尼亚北部）',
  'us-west-2': '美国西部（俄勒冈）',
  'ca-central-1': '加拿大（中部）',
  'ca-west-1': '加拿大（卡尔加里）',
  'sa-east-1': '巴西（圣保罗）',
  'eu-west-1': '爱尔兰',
  'eu-west-2': '英国（伦敦）',
  'eu-west-3': '法国（巴黎）',
  'eu-central-1': '德国（法兰克福）',
  'eu-central-2': '瑞士（苏黎世）',
  'eu-north-1': '瑞典（斯德哥尔摩）',
  'eu-south-1': '意大利（米兰）',
  'eu-south-2': '西班牙（马德里）',
  'ap-south-1': '印度（孟买）',
  'ap-south-2': '印度（海得拉巴）',
  'ap-northeast-1': '日本',
  'ap-northeast-2': '韩国',
  'ap-northeast-3': '日本（大阪）',
  'ap-southeast-1': '新加坡',
  'ap-southeast-2': '澳大利亚（悉尼）',
  'ap-southeast-3': '印度尼西亚（雅加达）',
  'ap-southeast-4': '澳大利亚（墨尔本）',
  'ap-southeast-5': '马来西亚',
  'ap-southeast-7': '泰国',
  'ap-east-1': '中国香港',
  'ap-east-2': '中国台北',
  'me-south-1': '巴林',
  'me-central-1': '阿联酋',
  'af-south-1': '南非（开普敦）',
  'il-central-1': '以色列',
  'mx-central-1': '墨西哥',
  'cn-north-1': '中国（北京）',
  'cn-northwest-1': '中国（宁夏）',
  'us-gov-west-1': '美国 GovCloud（西部）',
  'us-gov-east-1': '美国 GovCloud（东部）',
}

function lookup(code: string): string | undefined {
  return REGION_NAMES[code.trim().toLowerCase()]
}

/** 只返回中文区域名；未知区域退回原始 code。 */
export function regionName(code?: string | null): string {
  if (!code) return ''
  return lookup(code) || code
}

/** 返回「中文名（region-code）」；未知区域只显示原始 code。 */
export function regionLabel(code?: string | null): string {
  if (!code) return '-'
  const name = lookup(code)
  return name ? `${name}（${code}）` : code
}
