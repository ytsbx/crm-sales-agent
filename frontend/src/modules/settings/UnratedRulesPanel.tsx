import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Input, Switch, Toast } from '@douyinfe/semi-ui'
import { listTaskRules, saveUnratedRules } from '../../shared/api/settings'


export default function UnratedRulesPanel() {
  const client = useQueryClient()
  const tasks = useQuery({ queryKey: ['task-rules'], queryFn: listTaskRules })
  const [draft, setDraft] = useState<{
    reminderDays: string; reminderEnabled: boolean
  } | null>(null)
  const reminder = tasks.data?.find((row) => row.code === 'customer_unrated_silent')
  const current = draft ?? {
    reminderDays: reminder?.trigger_config?.days == null ? '' : String(reminder.trigger_config.days),
    reminderEnabled: reminder?.status === 'active',
  }
  const { reminderDays, reminderEnabled } = current
  const mutation = useMutation({
    mutationFn: saveUnratedRules,
    onSuccess: async () => {
      Toast.success('未分级规则已保存')
      await client.invalidateQueries({ queryKey: ['task-rules'] })
      setDraft(null)
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const save = () => {
    const readDays = (raw: string, enabled: boolean, label: string) => {
      if (!raw.trim() && !enabled) return null
      // 开了开关却没填天数：原来只报「天数须为 1～36500 的整数」，用户看不出
      // 病根在哪（他刚点的是开关，不是天数）。这里把病根直说（2026-11-19）。
      if (!raw.trim()) throw new Error(`「${label}」已启用，请填写 1 至 36500 之间的整数天数`)
      const value = Number(raw)
      if (!Number.isInteger(value) || value < 1 || value > 36500) throw new Error(`${label}天数须为 1～36500 的整数`)
      return value
    }
    try {
      mutation.mutate({
        reminder_days: readDays(reminderDays, reminderEnabled, '跟进提醒'), reminder_enabled: reminderEnabled,
        recycle_days: null, recycle_enabled: false,
      })
    } catch (error) { Toast.warning((error as Error).message) }
  }
  // 跟业务规则页其它 5 块统一：白底描边卡 + 主色竖条标题（见 index.css 的 .rule-block）
  return <div className="rule-block">
    <div className="rule-block-title">未分级客户规则</div>
    <div style={{ color: 'var(--crm-text-2)', fontSize: 12, lineHeight: 1.65, marginBottom: 14 }}>
      新客户默认未分级。填写天数并开启提醒后保存即可
    </div>
    {/* 两条规则原来并排挤在一行：输入框、单位「天」、开关、保存按钮全连成一条，
        读者要靠位置猜"这个开关是管哪条的"。改成两行，一行一条规则，
        名称固定 200px 宽，输入和开关从同一列开始对齐；
        保存按钮单独一行靠右 —— 它是这一块的总操作，不该挤在规则中间。 */}
    <div style={{ display: 'grid', gap: 10 }}>
      <div className="unrated-rule-row">
        <span className="unrated-rule-name">未联系提醒</span>
        <Input aria-label="未分级跟进提醒天数" placeholder="未设置天数" value={reminderDays} disabled={mutation.isPending} onChange={(value) => setDraft({ ...current, reminderDays: value })} style={{ width: 130, flex: '0 0 130px' }} />
        <span style={{ fontSize: 13, color: 'var(--crm-text-2)' }}>天</span>
        <Switch
          aria-label="启用未分级跟进提醒"
          checked={reminderEnabled}
          disabled={mutation.isPending}
          onChange={(value) => {
            // 没填天数就打开开关，等于给自己埋一个"保存必失败"的坑。
            // 这里先拦住并说清原因，比让他点完保存再看红字强（2026-11-19）。
            if (value && !reminderDays.trim()) {
              Toast.warning('先填「未联系提醒」的天数，再打开开关')
              return
            }
            setDraft({ ...current, reminderEnabled: value })
          }}
        />
        <span className="unrated-rule-note">开启后，超过这个天数没联系的未分级客户会进提醒</span>
      </div>
      <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 4 }}>
        <Button onClick={save} loading={mutation.isPending} disabled={tasks.isPending || tasks.isError}>保存未分级规则</Button>
      </div>
    </div>
    {(tasks.isError) && <div role="alert">规则加载失败，请刷新后重试</div>}
  </div>
}
