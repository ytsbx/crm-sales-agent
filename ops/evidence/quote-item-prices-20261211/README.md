# 报价明细图片与三价展示：本地隔离验收

- desktop.png：1366×900，真实 QuoteItemPrices 组件，基本售价 100、客户专属价 90.1234、成本价 58.1234；数据与产品图片均为本地替身。
- mobile.png：390×844，价格完整显示，不拆开四位单价；DOM 校验价格区域 scrollWidth=clientWidth=236，每项金额 scrollWidth=clientWidth=132。
- 浏览器行为：专属价商品数量 1→10，参考专属价 90.1234→85.1234，手填报价 77.7777 不变；换普通商品后报价自动 100.0000，显示暂无图片及当前数量无适用专属价；换缺价商品报价空、基本/成本标未维护。
- frontend-tests.log：真实 TS 组件服务端渲染，7 项回归。backend-tests.log：图片选项、价格脱敏及正式报价成本门禁相关 107 项隔离回归。没有生产数据库写入。
- preview-fixture.tsx/html：浏览器验收用临时入口归档，不进入主应用。复跑时复制回 frontend/src/app/selftest/QuoteItemPricesCheck.tsx 与 frontend/quote-item-check.html，在独立本地 Vite 启动后打开该 HTML；测试将 api.get 替换为内存响应，不请求业务 API。?preview=1 隐藏测试控制按钮。验收后移除临时入口。
- 现货行未手填报价时，界面根据原统一查价接口展示适用价，保存仍交原后端按当前条件核价；手填与历史报价原样提交，不因异步查价重写。未增加成本修改入口，未改客户专属价有效期、数量区间、公海排除及成本/审批规则。
