/** @vitest-environment jsdom */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { apiSend, isRecord } from '@/lib/api'

import { BestVoice } from './BestVoice'

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return { ...actual, apiSend: vi.fn() }
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

function renderAt(narrowed: number) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <BestVoice
        mix={[{ audio: 'generations/1.wav', weight: 1 }]}
        text="読ませる文です。"
        caption=""
        seed={1}
        narrowed={narrowed}
        onPlay={vi.fn()}
        onStatus={vi.fn()}
        onCreated={vi.fn()}
      />
    </QueryClientProvider>,
  )
  return screen.getByRole('button', { name: '見つけた声 を保存' })
}

it('候補の範囲が狭まるまでは控えめで、狭まったら「この声に決める」を主ボタンにする', () => {
  expect(renderAt(0.1).className).not.toMatch(/\bbg-primary\b/)
  cleanup()
  const ready = renderAt(0.6)
  expect(ready.textContent).toContain('この声に決める')
  expect(ready.className).toMatch(/\bbg-primary\b/)
  expect(screen.getByText('絞り込み 60%')).toBeTruthy()
})

it.each([true, false])(
  '再生前でもこもりのないテイクの種と配合を保存する（試聴 %s）',
  async (listen) => {
    vi.mocked(apiSend)
      .mockResolvedValueOnce({ relative_path: 'bad.wav', band_limited: true })
      .mockResolvedValueOnce({ relative_path: 'clear.wav', band_limited: false })
      .mockResolvedValue({ id: 'p1', name: '決めた声' })
    const save = renderAt(0.6)
    if (listen) {
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '聴く' }))
      })
    }
    fireEvent.click(save)
    fireEvent.change(screen.getByRole('textbox', { name: '見つけた声 の名前' }), {
      target: { value: '決めた声' },
    })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'この声で作る' }))
    })
    // 合成した音声から作り直さない（聞いた声からずれる）
    await waitFor(() => expect(apiSend).toHaveBeenCalledTimes(3))
    const checked = vi.mocked(apiSend).mock.calls[1]![2]
    if (!isRecord(checked) || !isRecord(checked.sampler)) throw new Error('missing sampler')
    const { sampler } = checked
    expect(sampler.rng_seed).not.toBe(1)
    expect(apiSend).toHaveBeenCalledWith('/profiles/mix', 'POST', {
      name: '決めた声',
      caption: '',
      voices: [{ audio: 'generations/1.wav', weight: 1 }],
      rng_seed: sampler.rng_seed,
    })
  },
)
