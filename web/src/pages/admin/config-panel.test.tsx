import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ConfigPanel } from './ConfigPanel'
import type { BlogConfig } from '../../blog/types'

const config = (over: Partial<BlogConfig> = {}): BlogConfig => ({
  timezone: 'America/Sao_Paulo', auto_publish: false, delay_days: 2, publish_hour: 8,
  generate_hour: 6, generate_weekdays: [0, 3], research_enabled: true, news_terms: ['ia'],
  reflection_topics: [], banned_phrases: [], linkedin_enabled: false, text_provider: 'auto', ...over,
})

const paint = (over: Partial<BlogConfig> = {}) => {
  const onSave = vi.fn()
  render(<ConfigPanel config={config(over)} busy={false} onSave={onSave} />)
  return onSave
}

describe('ConfigPanel — provedor de escrita', () => {
  it('nasce no automático, com os três provedores ao lado', () => {
    paint()
    expect(screen.getByRole('button', { name: 'Automático' })).toHaveAttribute('aria-pressed', 'true')
    for (const nome of ['Anthropic', 'Gemini', 'Runware']) {
      expect(screen.getByRole('button', { name: nome })).toHaveAttribute('aria-pressed', 'false')
    }
  })

  it('marca o provedor salvo na configuração', () => {
    paint({ text_provider: 'gemini' })
    expect(screen.getByRole('button', { name: 'Gemini' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: 'Automático' })).toHaveAttribute('aria-pressed', 'false')
  })

  it('salvar manda o provedor escolhido', async () => {
    const onSave = paint()
    await userEvent.click(screen.getByRole('button', { name: 'Runware' }))
    await userEvent.click(screen.getByRole('button', { name: /salvar configuração/i }))
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ text_provider: 'runware' }))
  })
})
