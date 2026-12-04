import type { QueryClient } from '@tanstack/react-query'

export function refreshAgentActionQueries(client: QueryClient, toolName?: string) {
  const keys = ['customers', 'tasks', 'followups']
  if (toolName === 'create_quote_draft' || toolName === 'create_quote_version') {
    keys.push('quotes', 'quote-versions', 'quote-version', 'quote-version-comparison',
      'customer-quotes', 'opportunity-quote-count', 'opportunity', 'opportunities', 'timeline')
  }
  for (const key of keys) void client.invalidateQueries({ queryKey: [key] })
}
