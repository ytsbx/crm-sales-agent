import { api } from './client'

/** 公共配置（/meta/config）：决定界面露不露某些能力入口。 */
export interface MetaConfig {
  trade_mode: string
  default_currency: string
  /** 草稿确认是否当场推聚水潭（2026-12-11 起，默认关；开了才露店铺选择） */
  order_push_on_confirm?: boolean
}

export function getMetaConfig() {
  return api.get<MetaConfig>('/meta/config')
}
