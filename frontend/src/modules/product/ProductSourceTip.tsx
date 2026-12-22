import HelpTip from '../../shared/components/HelpTip'

export default function ProductSourceTip() {
  return <HelpTip
    forLabel="聚水潭维护字段"
    text="请在聚水潭维护商品编码、名称、规格、商品图、商品重量、启停状态、基本售价、成本价和库存。普通商品的颜色、单位、单件净重和聚水潭备注也从聚水潭同步。已有商品图不能覆盖。普通商品缺图时可按权限补传到聚水潭。CRM 展示图仅在本地显示。"
  />
}
