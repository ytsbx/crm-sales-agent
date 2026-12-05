import { Button, Modal, Tooltip } from '@douyinfe/semi-ui'
import type { AgentToolRow } from '../../shared/api/agent'
import { groupAgentTools } from './capabilityGroups'
import { capabilityDescription } from './capabilityDescriptions'
import './AgentCapabilityDialog.css'

const RISK_TEXT: Record<string, string> = { L2: '需确认', L3: '需确认并审批' }

export default function AgentCapabilityDialog({ visible, onClose, tools, loading, error, onRetry }: {
  visible: boolean
  onClose: () => void
  tools: AgentToolRow[]
  loading: boolean
  error: boolean
  onRetry: () => void
}) {
  const groups = groupAgentTools(tools)
  return (
    <Modal title="AI 能帮你做什么" visible={visible} onCancel={onClose} width={900} centered
      className="agent-capability-dialog"
      footer={groups.length > 0 ? (
        <p className="agent-capability-footer">仅展示你有权限使用的操作。需要确认的操作会先征求你的同意</p>
      ) : null}
    >
      {groups.length > 0 ? (
        <div className="agent-capability-directory">
          {groups.map((group) => (
            <section className="agent-capability-group" key={group.title} aria-label={group.title}>
              <h3>{group.title}</h3>
              <ul className="agent-capability-operations">
                {group.tools.map((tool) => (
                  <Tooltip key={tool.name} content={capabilityDescription(tool.name)} position="top" arrowPointAtCenter className="agent-capability-tooltip">
                    <li tabIndex={0} data-risk={tool.risk_level} data-tool={tool.name}>
                      <span className="agent-capability-operation-name">{tool.label}</span>
                      {tool.risk_level !== 'L1' && (
                        <span className="agent-capability-risk">{RISK_TEXT[tool.risk_level] ?? '查看操作说明'}</span>
                      )}
                    </li>
                  </Tooltip>
                ))}
              </ul>
              {group.tools.some((tool) => tool.name === 'list_my_followup_customers') && (
                <p className="agent-capability-group-note">待跟进名单仅包含工作台筛选出的客户</p>
              )}
            </section>
          ))}
        </div>
      ) : <div className="agent-capability-empty" role="status">
        {loading ? '正在加载可用操作…' : error ? <>读取失败 <Button theme="borderless" onClick={onRetry}>重试</Button></> : '当前账号暂无可用操作'}
      </div>}
    </Modal>
  )
}
