# 映射与示例

所有编号均为合成值。OA_TENANT_ID 为登录企业 UUID。OA_OIDC_BINDINGS 采用 JSON 字典，键为 issuer|tenant_id|sub，值为管理员确认的 CRM 用户数字 ID。禁止按姓名自动绑定。角色、客户范围、底价权限在 CRM 复核。

| 配置 | 约定 |
|---|---|
| OA_TASK_SOURCE | urn:tongxu:demo:crm，demo 为来源登记企业编码，区别于登录企业 UUID |
| OA_TASK_SCOPE | sales，单一登记范围 |
| OA_TASK_ASSIGNEES | CRM 数字用户 ID 到 OA person_ref，未配置时使用 crm-user-加原数字 ID，OA 须登记映射。无经办人使用 unassigned，禁止绑定真实员工 |
| route_key / object_ref.kind / action_code | crm.followup / crm_task / followup |
| task_id / object_ref.id | 均为 CRM 任务 ID 字符串。首批仅关联客户的 followup 任务，不批量回灌历史 |
| revision / object_ref.version | 从 1 递增，当前原单即任务，两字段对同次导出变更同步递增 |
| pending / doing / done / cancelled | open / in_progress / done / cancelled |
| due_at / result_ref | 截止时间可空，终态结果引用 task-任务号-r修订号，关联已保存的事件记录 |

审批模板以 CRM process_code 为键，代码模式需额外指定真实 template_ref。OA 节点 UUID 由 OA 登记。以下仅说明配置形状。

```json
{
  "sample-template": {"kind":"sample","template_ref":"00000000-0000-4000-8000-000000000001","template_version":1,"mode":"whole","stages":[]},
  "inquiry-template": {"kind":"inquiry","template_ref":"00000000-0000-4000-8000-000000000002","template_version":1,"mode":"staged","stages":["sample","quotation"]}
}
```

放入 OA_APPROVAL_EVIDENCE_TEMPLATES。sample 用于打样，quotation 用于正式报价。登记某类业务后，该类未登记模板或缺少冻结证据的旧记录暂停放行，切换前需清点在途单。未登记业务继续原逻辑。

OA_DESIGN_BINDINGS 以 inquiry-5-v2 或 sample-原单ID-v版本 为键。值取样例 snapshot 中的 request_source、request_id、design_id、design_version、round_no、unit、file_sha256。仅由受控配置提供。附件按上传顺序比对内容 SHA-256。snapshot.round_no 是实物轮次，evidence.round_no 是 CRM 提交轮次。金额口径仅人民币。
